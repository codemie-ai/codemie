# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.core.exceptions import ExtendedHTTPException, ValidationException
from codemie.repository.project_budget_repository import project_member_budget_assignment_repository
from codemie.rest_api.models.project_budget import (
    BulkMemberOverrideClearItem,
    BulkMemberOverrideItem,
    BulkMemberOverrideResult,
)
from codemie.service.budget.budget_enums import AllocationMode
from codemie.service.budget.budget_models import (
    Budget,
    ProjectBudgetAssignment,
    ProjectMemberBudgetAssignment,
)
from codemie.service.budget.provider_registry import get_active_provider

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User
    from codemie.service.budget.project_budget_service import ClearedOverride, ProjectBudgetService

IndexedItems = list[tuple[int, BulkMemberOverrideItem]]
IndexedClearItems = list[tuple[int, BulkMemberOverrideClearItem]]
LoadedBudgets = dict[str, tuple[Budget, ProjectBudgetAssignment | None]]


class MemberItem(Protocol):
    budget_id: str
    user_id: str


class ValidatedBudget(NamedTuple):
    budget_id: str
    budget: Budget
    assignment: ProjectBudgetAssignment | None
    allocations: list[ProjectMemberBudgetAssignment]
    valid_items: list[tuple[int, Any]]


def _failed_result(item: MemberItem, code: int, message: str) -> BulkMemberOverrideResult:
    return BulkMemberOverrideResult(
        budget_id=item.budget_id,
        user_id=item.user_id,
        status="failed",
        code=code,
        message=message,
    )


def _ok_result(item: MemberItem) -> BulkMemberOverrideResult:
    return BulkMemberOverrideResult(budget_id=item.budget_id, user_id=item.user_id, status="ok")


def _validate_budget_items(
    budget_items: list[tuple[int, Any]],
    member_ids: set[str],
    failed: dict[int, BulkMemberOverrideResult],
    validate_item: Callable[[Any], str | None] | None,
) -> list[tuple[int, Any]]:
    """Return the valid items of one budget; item validation (400) runs before the membership check (404)."""
    valid_items: list[tuple[int, Any]] = []
    for index, item in budget_items:
        error = validate_item(item) if validate_item is not None else None
        if error is not None:
            failed[index] = _failed_result(item, 400, error)
        elif item.user_id not in member_ids:
            failed[index] = _failed_result(item, 404, f"Member allocation not found for user '{item.user_id}'")
        else:
            valid_items.append((index, item))
    return valid_items


async def validate_items_by_budget(
    service: ProjectBudgetService,
    session: AsyncSession,
    items: list[tuple[int, Any]],
    failed: dict[int, BulkMemberOverrideResult],
    validate_item: Callable[[Any], str | None] | None = None,
) -> list[ValidatedBudget]:
    """Group items by budget, load each budget once and keep the valid items; failures go into ``failed``."""
    by_budget: dict[str, list[tuple[int, Any]]] = {}
    for index, item in items:
        by_budget.setdefault(item.budget_id, []).append((index, item))

    validated: list[ValidatedBudget] = []
    for budget_id, budget_items in by_budget.items():
        try:
            budget, assignment, allocations = await service.get_project_budget(session, budget_id)
        except ExtendedHTTPException as exc:
            for index, item in budget_items:
                failed[index] = _failed_result(item, exc.code, exc.message)
            continue
        valid_items = _validate_budget_items(budget_items, {a.user_id for a in allocations}, failed, validate_item)
        if valid_items:
            validated.append(ValidatedBudget(budget_id, budget, assignment, allocations, valid_items))
    return validated


class BulkMemberOverrideRunner:
    """Applies member overrides across budgets with one rebalance per touched budget."""

    def __init__(self, service: ProjectBudgetService) -> None:
        self._service = service

    def _validate_amounts(self, item: BulkMemberOverrideItem) -> str | None:
        try:
            self._service._validate_member_amounts(item.allocated_max_budget, item.allocated_soft_budget)
        except ValidationException as exc:
            return str(exc)
        return None

    def _validate_fixed_overrides(
        self,
        budget: Budget,
        allocations: list[ProjectMemberBudgetAssignment],
        valid_items: IndexedItems,
    ) -> str | None:
        copies = [
            SimpleNamespace(
                user_id=a.user_id,
                allocation_mode=a.allocation_mode,
                allocated_max_budget=a.allocated_max_budget,
                allocated_soft_budget=a.allocated_soft_budget,
            )
            for a in allocations
        ]
        copy_by_user = {copy.user_id: copy for copy in copies}
        for _index, item in valid_items:
            copy = copy_by_user[item.user_id]
            copy.allocation_mode = AllocationMode.FIXED.value
            copy.allocated_max_budget = item.allocated_max_budget
            copy.allocated_soft_budget = item.allocated_soft_budget
        try:
            self._service._equal_amounts_with_fixed_overrides(copies, budget.max_budget, budget.soft_budget)
        except ValidationException as exc:
            return str(exc)
        return None

    async def check(
        self,
        session: AsyncSession,
        items: IndexedItems,
    ) -> tuple[dict[int, BulkMemberOverrideResult], IndexedItems, LoadedBudgets]:
        """Validate items without writing; return failed results, accepted items and loaded budgets."""
        failed: dict[int, BulkMemberOverrideResult] = {}
        accepted: IndexedItems = []
        loaded: LoadedBudgets = {}
        validated = await validate_items_by_budget(self._service, session, items, failed, self._validate_amounts)
        for budget_id, budget, assignment, allocations, valid_items in validated:
            error = self._validate_fixed_overrides(budget, allocations, valid_items)
            if error is not None:
                for index, item in valid_items:
                    failed[index] = _failed_result(item, 400, error)
                continue
            accepted.extend(valid_items)
            loaded[budget_id] = (budget, assignment)
        accepted.sort(key=lambda pair: pair[0])
        return failed, accepted, loaded

    async def _write_override(
        self,
        session: AsyncSession,
        *,
        budget: Budget,
        assignment: ProjectBudgetAssignment | None,
        item: BulkMemberOverrideItem,
        actor_id: str,
    ) -> None:
        allocation = await self._service._write_member_override(
            session,
            budget=budget,
            assignment=assignment,
            budget_id=item.budget_id,
            user_id=item.user_id,
            allocated_max_budget=item.allocated_max_budget,
            allocated_soft_budget=item.allocated_soft_budget,
            override_reason=item.override_reason,
            actor_id=actor_id,
        )
        if allocation is None:
            raise ExtendedHTTPException(code=404, message=f"Member allocation not found for user '{item.user_id}'")

    async def _recheck_budget(self, session: AsyncSession, budget_id: str, budget: Budget) -> None:
        allocations = await project_member_budget_assignment_repository.get_active_by_budget_id(
            session, budget_id, populate_existing=True
        )
        await session.refresh(budget)
        try:
            self._service._equal_amounts_with_fixed_overrides(allocations, budget.max_budget, budget.soft_budget)
        except ValidationException as exc:
            raise ExtendedHTTPException(code=400, message=str(exc)) from exc

    async def _record_override(
        self,
        session: AsyncSession,
        *,
        budget: Budget,
        assignment: ProjectBudgetAssignment | None,
        item: BulkMemberOverrideItem,
        actor: User,
    ) -> None:
        await self._service._record_member_override(
            session,
            budget=budget,
            assignment=assignment,
            budget_id=item.budget_id,
            user_id=item.user_id,
            allocated_max_budget=item.allocated_max_budget,
            allocated_soft_budget=item.allocated_soft_budget,
            actor=actor,
        )

    async def run(
        self,
        session: AsyncSession,
        items: IndexedItems,
        actor: User,
    ) -> dict[int, BulkMemberOverrideResult]:
        results, accepted, loaded = await self.check(session, items)
        if not accepted:
            return results

        for _index, item in accepted:
            budget, assignment = loaded[item.budget_id]
            await self._write_override(session, budget=budget, assignment=assignment, item=item, actor_id=actor.id)

        await session.flush()
        for budget_id, (budget, _assignment) in loaded.items():
            await self._recheck_budget(session, budget_id, budget)

        for budget_id in loaded:
            await self._service.rebalance_project_budget(session, budget_id, actor)

        for index, item in accepted:
            budget, assignment = loaded[item.budget_id]
            await self._record_override(session, budget=budget, assignment=assignment, item=item, actor=actor)
            results[index] = BulkMemberOverrideResult(budget_id=item.budget_id, user_id=item.user_id, status="ok")
        return results


WrittenClears = list[tuple[int, BulkMemberOverrideClearItem, "ClearedOverride"]]
BulkClearOutcome = tuple[dict[int, BulkMemberOverrideResult], list[str]]


class BulkMemberOverrideClearRunner:
    """Clears member overrides across budgets with one rebalance per touched budget and no per-member sync."""

    def __init__(self, service: ProjectBudgetService) -> None:
        self._service = service

    async def _write_budget_clears(
        self,
        session: AsyncSession,
        validated: ValidatedBudget,
        actor_id: str,
        results: dict[int, BulkMemberOverrideResult],
    ) -> WrittenClears:
        written: WrittenClears = []
        cleared_user_ids: set[str] = set()
        shared = None
        for index, item in validated.valid_items:
            if item.user_id in cleared_user_ids:
                results[index] = _ok_result(item)
                continue
            cleared = await self._service._write_cleared_override(
                session, budget_id=validated.budget_id, user_id=item.user_id, actor_id=actor_id, shared=shared
            )
            shared = cleared.shared
            cleared_user_ids.add(item.user_id)
            written.append((index, item, cleared))
        return written

    @staticmethod
    async def delete_override_budgets(override_budget_ids: list[str]) -> None:
        if not override_budget_ids:
            return
        try:
            provider = get_active_provider()
        except Exception as exc:
            logger.warning(
                f"budget_event=bulk_override_budget_delete_failed component=bulk_member_override "
                f"provider='unknown' override_budget_ids={override_budget_ids!r} error={type(exc).__name__}"
            )
            return
        semaphore = asyncio.Semaphore(config.LITELLM_PROJECT_MEMBER_SYNC_WORKERS)

        async def delete(override_budget_id: str) -> None:
            async with semaphore:
                await provider.delete_override_budget(override_budget_id=override_budget_id)

        outcomes = await asyncio.gather(
            *(delete(override_budget_id) for override_budget_id in override_budget_ids), return_exceptions=True
        )
        for override_budget_id, outcome in zip(override_budget_ids, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                logger.warning(
                    f"budget_event=bulk_override_budget_delete_failed component=bulk_member_override "
                    f"provider={getattr(provider, 'provider_name', 'unknown')!r} "
                    f"override_budget_id={override_budget_id!r} error={type(outcome).__name__}"
                )

    async def run(
        self,
        session: AsyncSession,
        items: IndexedClearItems,
        actor: User,
    ) -> BulkClearOutcome:
        """Return the results and the previous override budget ids to delete once the clears are committed."""
        results: dict[int, BulkMemberOverrideResult] = {}
        validated = await validate_items_by_budget(self._service, session, items, results)
        if not validated:
            return results, []

        written_by_budget: dict[str, WrittenClears] = {}
        for budget in validated:
            written_by_budget[budget.budget_id] = await self._write_budget_clears(session, budget, actor.id, results)
        await session.flush()

        for budget_id in written_by_budget:
            await self._service.rebalance_project_budget(session, budget_id, actor)

        all_written = sorted(
            (entry for written in written_by_budget.values() for entry in written), key=lambda entry: entry[0]
        )
        for index, item, cleared in all_written:
            await self._service._record_cleared_override(
                session, budget_id=item.budget_id, user_id=item.user_id, shared=cleared.shared, actor=actor
            )
            results[index] = _ok_result(item)
        override_budget_ids = [
            cleared.previous_override_budget_id
            for _index, _item, cleared in all_written
            if cleared.previous_override_budget_id
        ]
        return results, override_budget_ids
