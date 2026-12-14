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

"""Project budget service: lifecycle for project-scoped category budgets."""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from codemie.configs import config, logger
from codemie.core.exceptions import ExtendedHTTPException, ValidationException
from codemie.enterprise.litellm.budget_provider_adapter import PROJECT_KEY_ALIAS_PREFIX
from codemie.repository.budget_repository import budget_repository
from codemie.repository.project_enrichment_repository import project_enrichment_repository
from codemie.repository.project_budget_repository import (
    MemberAllocationColumnUpdates,
    project_budget_assignment_repository,
    project_budget_group_repository,
    project_member_budget_assignment_repository,
)
from codemie.service.budget.budget_audit import (
    group_category_audit_spec,
    group_update_attributes,
    project_budget_update_attributes,
    round_amount,
)
from codemie.service.budget.budget_enums import (
    AllocationMode,
    BudgetCategory,
    BudgetType,
    SyncStatus,
)
from codemie.service.budget.budget_models import (
    Budget,
    ProjectBudgetAssignment,
    ProjectBudgetGroup,
    EqualMemberShare,
    ProjectMemberBudgetAssignment,
    build_override_project_budget_id,
    build_shared_project_budget_id,
    build_shared_project_budget_row,
    child_budget_name,
    member_effective_max_budget,
    shared_project_budget_amounts,
)
from codemie.service.activity.activity_models import (
    ActivityDomain,
    ActivityEntityType,
    ActivityEventCreate,
    BudgetManagementEvent,
)
from codemie.service.activity.activity_repository import activity_event_repository
from codemie.service.budget.bulk_member_override import (
    BulkClearOutcome,
    BulkMemberOverrideClearRunner,
    BulkMemberOverrideRunner,
)
from codemie.service.budget.member_sync_inflight import forget_member_syncs
from codemie.service.budget.provider import (
    BudgetEnforcementProvider,
    BudgetProviderMemberState,
    BudgetProviderState,
    MemberSyncItem,
)
from codemie.service.budget.provider_registry import get_active_provider, is_sync_current

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User
    from codemie.rest_api.models.project_budget import (
        BulkMemberOverrideClearItem,
        BulkMemberOverrideItem,
        BulkMemberOverrideResult,
        CategoryBudgetSpec,
        CategoryBudgetSpecUpdate,
        ProjectBudgetCreateRequest,
        ProjectBudgetGroupCreateRequest,
        ProjectBudgetGroupUpdateRequest,
        ProjectBudgetUpdateRequest,
    )

_DURATION_RE = re.compile(r"^\d+[smhd]$")
_CENT = Decimal("0.01")
PCT_SUM_TOLERANCE = 0.5
DEFAULT_SOFT_LIMIT_PCT = 80.0
# Set once when a child budget row is created; an upsert never rewrites them.
_CHILD_BUDGET_INSERT_ONLY_FIELDS = frozenset({"budget_id", "created_by"})

_LEGACY_CARRY_PRIORITY: list[BudgetCategory] = [
    BudgetCategory.PLATFORM,
    BudgetCategory.CLI,
    BudgetCategory.PREMIUM_MODELS,
]


@dataclass
class ProjectBudgetGroupCategoryResult:
    """One category's budget + assignment + member allocations within a group."""

    budget: Budget
    assignment: ProjectBudgetAssignment
    allocations: list[ProjectMemberBudgetAssignment] = field(default_factory=list)


@dataclass
class ProjectBudgetGroupFullResult:
    """Full result returned by group-level service operations."""

    group: ProjectBudgetGroup
    categories: list[ProjectBudgetGroupCategoryResult] = field(default_factory=list)

    @property
    def total_amount(self) -> float:
        return sum(c.budget.max_budget for c in self.categories)


@dataclass(frozen=True)
class SharedChildForClear:
    """A project budget's shared child row and the equal amounts a cleared member returns to."""

    budget: Budget
    assignment: ProjectBudgetAssignment | None
    shared_budget: Budget
    correct_max: float
    correct_soft: float


@dataclass(frozen=True)
class ClearedOverride:
    """A member routed back to the shared budget; the provider override budget is not deleted yet."""

    allocation: ProjectMemberBudgetAssignment
    shared: SharedChildForClear
    previous_override_budget_id: str | None


class ProjectBudgetService:
    """Service for project-category budget CRUD and provider synchronisation."""

    # ==================== Validation ====================

    @staticmethod
    def _validate_duration(budget_duration: str) -> None:
        if not _DURATION_RE.match(budget_duration):
            raise ValidationException(f"budget_duration must match r'^\\d+[smhd]$', got {budget_duration!r}")

    @staticmethod
    def _validate_constraints(
        soft_budget: float,
        max_budget: float,
        budget_duration: str,
        budget_category: str,
    ) -> None:
        if max_budget <= 0:
            raise ValidationException("max_budget must be > 0")
        if soft_budget < 0:
            raise ValidationException("soft_budget must be >= 0")
        if soft_budget > max_budget:
            raise ValidationException("soft_budget must be <= max_budget")
        ProjectBudgetService._validate_duration(budget_duration)
        valid_categories = {c.value for c in BudgetCategory}
        if budget_category not in valid_categories:
            raise ValidationException(f"budget_category must be one of {sorted(valid_categories)}")

    # ==================== Project membership ====================

    @staticmethod
    async def _get_active_member_user_ids(
        session: AsyncSession,
        project_name: str,
    ) -> list[str]:
        """Return user_ids of active (non-deleted) members of project_name, sorted."""
        from codemie.rest_api.models.user_management import UserDB, UserProject

        stmt = (
            select(UserProject.user_id)
            .join(UserDB, UserProject.user_id == UserDB.id)
            .where(
                UserProject.project_name == project_name,
                UserDB.is_active.is_(True),
                UserDB.deleted_at.is_(None),
            )
            .order_by(UserProject.user_id)
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    # ==================== Allocation ====================

    @staticmethod
    def _build_provider_metadata(
        *,
        provider: str,
        sync_status: str,
        provider_budget_ref: str | None = None,
        provider_member_ref: str | None = None,
        provider_budget_id: str | None = None,
        raw: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raw_metadata = dict(raw or {})
        if provider_member_ref is not None:
            raw_metadata["provider_member_ref"] = provider_member_ref
        if provider_budget_id is not None:
            raw_metadata["provider_budget_id"] = provider_budget_id
        metadata = {
            "provider": provider,
            "last_synced_at": datetime.now(tz=timezone.utc).isoformat(),
            "sync_status": sync_status,
            "raw": raw_metadata,
        }
        if provider_budget_ref is not None:
            metadata["provider_budget_ref"] = provider_budget_ref
        return metadata

    @staticmethod
    def _metadata_value(metadata: dict[str, Any], key: str) -> Any:
        if key in metadata:
            return metadata[key]
        raw = metadata.get("raw")
        if isinstance(raw, dict):
            return raw.get(key)
        return None

    @staticmethod
    def _allocate_equal(
        user_ids: list[str],
        max_budget: float,
        soft_budget: float,
        budget_id: str,
        project_name: str,
        budget_category: str,
        allocation_mode: str,
        assigned_by: str,
    ) -> list[ProjectMemberBudgetAssignment]:
        """Distribute max_budget and soft_budget equally across user_ids.

        Every member gets the same share, floored to cents, so the total never
        exceeds the budget; leftover cents stay unallocated. The soft share is
        capped at the max share.
        """
        n = len(user_ids)
        if n == 0:
            return []

        share_max = ProjectBudgetService._equal_share(Decimal(str(max_budget)), n)
        share_soft = min(ProjectBudgetService._equal_share(Decimal(str(soft_budget)), n), share_max)

        rows: list[ProjectMemberBudgetAssignment] = []
        for uid in user_ids:
            rows.append(
                ProjectMemberBudgetAssignment(
                    project_name=project_name,
                    budget_category=budget_category,
                    project_budget_id=budget_id,
                    user_id=uid,
                    allocation_mode=allocation_mode,
                    allocated_soft_budget=float(share_soft),
                    allocated_max_budget=float(share_max),
                    assigned_by=assigned_by,
                    sync_status=SyncStatus.PENDING,
                )
            )
        return rows

    @staticmethod
    def _equal_share(amount: Decimal, count: int) -> Decimal:
        """Return the per-member share of amount floored to cents, never negative."""
        if count <= 0:
            return Decimal("0")
        return max((amount / count).quantize(_CENT, rounding=ROUND_DOWN), Decimal("0"))

    @staticmethod
    def _log_zero_equal_share(
        project_name: str, budget_id: str, max_amounts: Iterable[float], enforce_limit: bool
    ) -> None:
        """Warn when enforced equal shares floor to zero, so those members cannot spend."""
        if not enforce_limit:
            return
        zero_count = sum(1 for amount in max_amounts if amount <= 0)
        if zero_count:
            logger.warning(
                f"budget_event=member_share_below_minimum component=project_budget_service "
                f"project_name={project_name!r} budget_id={budget_id!r} zero_limit_member_count={zero_count}"
            )

    @staticmethod
    def _validate_member_amounts(allocated_max_budget: float, allocated_soft_budget: float) -> None:
        if allocated_max_budget < 0:
            raise ValidationException("allocated_max_budget must be >= 0")
        if allocated_soft_budget < 0:
            raise ValidationException("allocated_soft_budget must be >= 0")
        if allocated_soft_budget > allocated_max_budget:
            raise ValidationException("allocated_soft_budget must be <= allocated_max_budget")

    @staticmethod
    def _equal_amounts_with_fixed_overrides(
        allocations: list[ProjectMemberBudgetAssignment],
        max_budget: float,
        soft_budget: float,
    ) -> dict[str, tuple[float, float]]:
        fixed = [a for a in allocations if a.allocation_mode == AllocationMode.FIXED.value]
        equal = sorted(
            [a for a in allocations if a.allocation_mode != AllocationMode.FIXED.value],
            key=lambda a: a.user_id,
        )

        fixed_max = sum(Decimal(str(a.allocated_max_budget)) for a in fixed)
        fixed_soft = sum(Decimal(str(a.allocated_soft_budget)) for a in fixed)
        dec_max = Decimal(str(max_budget))
        dec_soft = Decimal(str(soft_budget))
        exceeded_messages = []
        if fixed_soft > dec_soft:
            exceeded_messages.append("Personal soft limits of project members cannot exceed the project soft limit.")
        if fixed_max > dec_max:
            exceeded_messages.append("Personal hard limits of project members cannot exceed the project hard limit.")
        if exceeded_messages:
            raise ValidationException(" ".join(exceeded_messages))

        result = {a.user_id: (a.allocated_max_budget, a.allocated_soft_budget) for a in fixed}
        if not equal:
            return result

        share_max = ProjectBudgetService._equal_share(dec_max - fixed_max, len(equal))
        share_soft = min(ProjectBudgetService._equal_share(dec_soft - fixed_soft, len(equal)), share_max)
        for allocation in equal:
            result[allocation.user_id] = (float(share_max), float(share_soft))
        return result

    @staticmethod
    async def _ensure_project_budget_eligible(session: AsyncSession, project_name: str) -> None:
        from codemie.core.models import Application

        app_stmt = select(Application).where(
            Application.name == project_name,
            Application.deleted_at.is_(None),
        )

        app_result = await session.execute(app_stmt)
        app = app_result.scalars().first()

        if app is None:
            raise ExtendedHTTPException(code=404, message=f"Project '{project_name}' not found or has been deleted")
        if app.project_type == Application.ProjectType.PERSONAL:
            logger.warning(f"personal_project_budget_create_blocked: project={project_name!r}")
            raise ExtendedHTTPException(code=403, message="Cannot create a budget for a personal project")

    @staticmethod
    async def _ensure_project_is_active(session: AsyncSession, project_name: str) -> None:
        is_active = await project_enrichment_repository.get_is_active_for_project(session, project_name)
        if is_active is None:
            raise ExtendedHTTPException(
                code=422,
                message=(
                    f"Cannot create budget for project '{project_name}': "
                    "no enrichment record found for this project or its cost center"
                ),
            )
        if not is_active:
            raise ExtendedHTTPException(
                code=422,
                message=(
                    f"Cannot create budget for project '{project_name}': "
                    "the project or its cost center is marked inactive"
                ),
            )

    @staticmethod
    def _validate_allocation_mode(allocation_mode: str) -> None:
        if allocation_mode not in {mode.value for mode in AllocationMode}:
            raise ExtendedHTTPException(
                code=400,
                message=f"allocation_mode must be one of {sorted(mode.value for mode in AllocationMode)}",
            )

    @staticmethod
    def _invalidate_resolution_cache_for_project(project_name: str, budget_category: str) -> None:
        from codemie.service.budget.budget_resolution_service import _resolution_cache

        for key in list(_resolution_cache.keys()):
            if key[0] == project_name and key[1] == budget_category:
                _resolution_cache.pop(key, None)
        # Member syncs already running read the old budget state; later callers start a fresh one.
        forget_member_syncs(project_name, budget_category)

    @staticmethod
    def _effective_member_budget_id(
        project_budget_id: str,
        allocation: ProjectMemberBudgetAssignment,
    ) -> str:
        effective_budget_id = getattr(allocation, "effective_budget_id", None)
        if effective_budget_id:
            return effective_budget_id

        override_budget_id = getattr(allocation, "override_budget_id", None)
        if override_budget_id:
            return override_budget_id

        shared_budget_id = getattr(allocation, "shared_budget_id", None)
        if shared_budget_id:
            return shared_budget_id

        if getattr(allocation, "allocation_mode", None) == AllocationMode.FIXED.value:
            return build_override_project_budget_id(project_budget_id, allocation.user_id)
        return build_shared_project_budget_id(project_budget_id)

    async def _upsert_child_budget(
        self,
        session: AsyncSession,
        *,
        child_budget_id: str,
        main_budget: Budget,
        project_name: str,
        actor_id: str,
        budget_origin_type: str,
        soft_budget: float,
        max_budget: float,
        owner_user_id: str | None = None,
    ) -> Budget:
        return await self._upsert_budget_row(
            session,
            {
                "budget_id": child_budget_id,
                "created_by": actor_id,
                "budget_type": BudgetType.PROJECT.value,
                "budget_origin_type": budget_origin_type,
                "parent_budget_id": main_budget.budget_id,
                "owner_user_id": owner_user_id,
                "project_name": project_name,
                "name": child_budget_name(
                    main_budget,
                    "shared" if owner_user_id is None else f"user:{owner_user_id[:8]}",
                ),
                "description": main_budget.description,
                "soft_budget": soft_budget,
                "max_budget": max_budget,
                "budget_duration": main_budget.budget_duration,
                "budget_category": main_budget.budget_category,
                "detached_at": None,
                "deleted_at": None,
            },
        )

    @staticmethod
    async def _upsert_budget_row(session: AsyncSession, row: dict[str, Any]) -> Budget:
        """Insert the child budget row, or update every column but its id and creator."""
        budget_id = row["budget_id"]
        existing = await budget_repository.get_by_id(session, budget_id)
        action = "create" if existing is None else "update"
        log_fields = (
            f"budget_id={budget_id!r} parent_budget_id={row['parent_budget_id']!r} "
            f"project_name={row['project_name']!r} budget_category={row['budget_category']!r} "
            f"origin_type={row['budget_origin_type']!r} owner_user_id={row['owner_user_id']!r} action={action}"
        )
        logger.debug(f"budget_event=project_child_budget_upsert_started component=project_budget_service {log_fields}")
        if existing is None:
            budget = await budget_repository.insert(session, Budget(**row))
        else:
            fields = {key: value for key, value in row.items() if key not in _CHILD_BUDGET_INSERT_ONLY_FIELDS}
            budget = await budget_repository.update(session, budget_id, fields)
        logger.debug(
            f"budget_event=project_child_budget_upsert_completed component=project_budget_service {log_fields}"
        )
        return budget

    async def _resolve_shared_child_budget_amounts(
        self,
        session: AsyncSession,
        *,
        budget: Budget,
        fallback_allocation: "ProjectMemberBudgetAssignment",
    ) -> tuple[float, float]:
        """Return (max_budget, soft_budget) from the shared child budget.

        Falls back to the allocation's current values when the shared child does not exist yet.
        """
        shared_child = await budget_repository.get_by_id(session, build_shared_project_budget_id(budget.budget_id))
        if shared_child is None:
            return fallback_allocation.allocated_max_budget, fallback_allocation.allocated_soft_budget
        return shared_child.max_budget, shared_child.soft_budget

    async def _ensure_shared_child_budget(
        self,
        session: AsyncSession,
        *,
        main_budget: Budget,
        project_name: str,
        actor_id: str | None,
        per_member_soft_budget: float,
        per_member_max_budget: float,
    ) -> Budget:
        return await self._upsert_budget_row(
            session,
            build_shared_project_budget_row(
                main_budget,
                project_name=project_name,
                actor_id=actor_id,
                soft_budget=per_member_soft_budget,
                max_budget=per_member_max_budget,
            ),
        )

    async def _ensure_override_child_budget(
        self,
        session: AsyncSession,
        *,
        main_budget: Budget,
        project_name: str,
        user_id: str,
        actor_id: str,
        allocated_soft_budget: float,
        allocated_max_budget: float,
    ) -> Budget:
        return await self._upsert_child_budget(
            session,
            child_budget_id=build_override_project_budget_id(main_budget.budget_id, user_id),
            main_budget=main_budget,
            project_name=project_name,
            actor_id=actor_id,
            budget_origin_type="member_override",
            soft_budget=allocated_soft_budget,
            max_budget=allocated_max_budget,
            owner_user_id=user_id,
        )

    async def _persist_child_budget_provider_state(
        self,
        session: AsyncSession,
        *,
        budget_id: str | None,
        member_state,
    ) -> None:
        if not budget_id:
            return
        child_budget = await budget_repository.get_by_id(session, budget_id)
        if child_budget is None:
            return
        await budget_repository.update(
            session,
            budget_id,
            {
                "budget_reset_at": member_state.budget_reset_at,
                "provider_metadata": self._build_provider_metadata(
                    provider=member_state.provider,
                    provider_budget_ref=budget_id,
                    sync_status=member_state.sync_status,
                    raw=member_state.metadata,
                ),
            },
        )

    async def _sync_member_allocation(
        self,
        session: AsyncSession,
        *,
        allocation: ProjectMemberBudgetAssignment,
        budget: Budget,
        provider: BudgetEnforcementProvider,
        effective_max_budget: float | None = None,
    ) -> BudgetProviderMemberState:
        """Sync one member and persist provider metadata in the caller's transaction."""
        member_state = await provider.sync_member_allocation(
            allocation=allocation, budget=budget, effective_max_budget=effective_max_budget
        )
        await project_member_budget_assignment_repository.update_provider_metadata(
            session,
            allocation_id=allocation.id,
            provider_metadata=self._build_provider_metadata(
                provider=member_state.provider,
                provider_member_ref=member_state.provider_member_ref,
                provider_budget_id=member_state.provider_budget_id,
                sync_status=member_state.sync_status,
                raw=member_state.metadata,
            ),
            sync_status=member_state.sync_status,
            columns=MemberAllocationColumnUpdates(budget_reset_at=member_state.budget_reset_at),
        )
        return member_state

    @staticmethod
    def _member_sync_item(
        allocation: ProjectMemberBudgetAssignment,
        budget: Budget,
        effective_max_budget: float | None,
    ) -> MemberSyncItem:
        return MemberSyncItem(
            allocation_id=str(allocation.id),
            project_budget_id=getattr(budget, "budget_id", None),
            project_name=getattr(allocation, "project_name", None),
            budget_category=getattr(allocation, "budget_category", None),
            user_id=getattr(allocation, "user_id", None),
            allocation_mode=getattr(allocation, "allocation_mode", None),
            effective_budget_id=getattr(allocation, "effective_budget_id", None),
            override_budget_id=getattr(allocation, "override_budget_id", None),
            shared_budget_id=getattr(allocation, "shared_budget_id", None),
            allocated_max_budget=getattr(allocation, "allocated_max_budget", None),
            allocated_soft_budget=getattr(allocation, "allocated_soft_budget", None),
            budget_duration=getattr(budget, "budget_duration", None),
            budget_reset_at=getattr(budget, "budget_reset_at", None),
            effective_max_budget=effective_max_budget,
        )

    async def _sync_created_member_allocations(
        self,
        *,
        session: AsyncSession,
        provider,
        budget: Budget,
        allocations: list[ProjectMemberBudgetAssignment],
        enforce_limit: bool,
    ) -> None:
        prepared: list[dict] = []
        for alloc in allocations:
            provider_name = getattr(provider, "provider_name", "unknown")
            project_name = getattr(alloc, "project_name", None)
            budget_id = getattr(budget, "budget_id", None)
            budget_category = getattr(alloc, "budget_category", None)
            allocation_id = getattr(alloc, "id", None)
            user_id = getattr(alloc, "user_id", None)
            allocation_mode = getattr(alloc, "allocation_mode", None)
            item: MemberSyncItem | None = None
            prepare_exc: Exception | None = None
            effective_budget_id = None
            try:
                effective_budget_id = self._effective_member_budget_id(budget_id, alloc) if budget_id else None
                logger.debug(
                    f"budget_event=provider_member_budget_sync_started component=project_budget_service "
                    f"provider={provider_name!r} project_name={project_name!r} "
                    f"budget_id={budget_id!r} effective_budget_id={effective_budget_id!r} "
                    f"budget_category={budget_category!r} allocation_id={allocation_id!r} "
                    f"user_id={user_id!r} allocation_mode={allocation_mode!r} "
                    f"allocated_max_budget={getattr(alloc, 'allocated_max_budget', None)!r} "
                    f"allocated_soft_budget={getattr(alloc, 'allocated_soft_budget', None)!r}"
                )
                effective_max_budget = member_effective_max_budget(alloc, budget, enforce_limit)
                item = self._member_sync_item(alloc, budget, effective_max_budget)
            except Exception as exc:
                prepare_exc = exc
            prepared.append(
                {
                    "alloc": alloc,
                    "provider_name": provider_name,
                    "project_name": project_name,
                    "budget_id": budget_id,
                    "budget_category": budget_category,
                    "allocation_id": allocation_id,
                    "user_id": user_id,
                    "effective_budget_id": effective_budget_id,
                    "item": item,
                    "prepare_exc": prepare_exc,
                }
            )

        items = [entry["item"] for entry in prepared if entry["item"] is not None]
        try:
            results = await provider.sync_member_allocations(items)
        except Exception as exc:
            results = [exc] * len(items)
        result_iter = iter(results)

        for entry in prepared:
            outcome = entry["prepare_exc"] if entry["item"] is None else next(result_iter)
            if isinstance(outcome, Exception):
                logger.warning(
                    f"budget_event=provider_member_budget_sync_failed component=project_budget_service "
                    f"provider={entry['provider_name']!r} project_name={entry['project_name']!r} "
                    f"budget_id={entry['budget_id']!r} budget_category={entry['budget_category']!r} "
                    f"allocation_id={entry['allocation_id']!r} user_id={entry['user_id']!r} error={outcome}"
                )
                await self._mark_member_sync_failed(session, entry["alloc"])
                continue

            member_state = outcome
            try:
                await self._persist_child_budget_provider_state(
                    session,
                    budget_id=entry["effective_budget_id"],
                    member_state=member_state,
                )
                await project_member_budget_assignment_repository.update_provider_metadata(
                    session,
                    allocation_id=entry["alloc"].id,
                    provider_metadata={
                        **self._build_provider_metadata(
                            provider=member_state.provider,
                            provider_member_ref=member_state.provider_member_ref,
                            provider_budget_id=member_state.provider_budget_id,
                            sync_status=member_state.sync_status,
                            raw=member_state.metadata,
                        )
                    },
                    sync_status=member_state.sync_status,
                    columns=MemberAllocationColumnUpdates(budget_reset_at=member_state.budget_reset_at),
                )
                logger.debug(
                    f"budget_event=provider_member_budget_sync_completed component=project_budget_service "
                    f"provider={member_state.provider!r} project_name={entry['project_name']!r} "
                    f"budget_id={entry['budget_id']!r} effective_budget_id={entry['effective_budget_id']!r} "
                    f"budget_category={entry['budget_category']!r} allocation_id={entry['allocation_id']!r} "
                    f"user_id={entry['user_id']!r} provider_member_ref={member_state.provider_member_ref!r} "
                    f"provider_budget_id={member_state.provider_budget_id!r} "
                    f"sync_status={member_state.sync_status!r} budget_reset_at={member_state.budget_reset_at!r}"
                )
            except Exception as exc:
                logger.warning(
                    f"budget_event=provider_member_budget_sync_failed component=project_budget_service "
                    f"provider={entry['provider_name']!r} project_name={entry['project_name']!r} "
                    f"budget_id={entry['budget_id']!r} budget_category={entry['budget_category']!r} "
                    f"allocation_id={entry['allocation_id']!r} user_id={entry['user_id']!r} error={exc}"
                )
                await self._mark_member_sync_failed(session, entry["alloc"])

    @staticmethod
    async def _mark_member_sync_failed(session: AsyncSession, alloc: ProjectMemberBudgetAssignment) -> None:
        # The marker makes the next update push this member again; its provider references stay for that push.
        await project_member_budget_assignment_repository.update_provider_metadata(
            session,
            allocation_id=alloc.id,
            provider_metadata={**(alloc.provider_metadata or {}), "sync_status": SyncStatus.FAILED},
            sync_status=SyncStatus.FAILED,
        )

    async def _sync_created_project_budget(
        self,
        *,
        session: AsyncSession,
        provider,
        created_budget: Budget,
        budget_id: str,
        project_name: str,
        budget_category: BudgetCategory,
        soft_budget: float,
        max_budget: float,
        budget_duration: str,
        models: list[str] | None,
        allocations: list[ProjectMemberBudgetAssignment],
        enforce_limit: bool,
    ) -> Budget:
        try:
            provider_name = getattr(provider, "provider_name", "unknown")
            logger.debug(
                f"budget_event=provider_project_budget_sync_started component=project_budget_service "
                f"provider={provider_name!r} operation=create project_name={project_name!r} "
                f"budget_id={budget_id!r} budget_category={budget_category.value!r} "
                f"max_budget={max_budget!r} soft_budget={soft_budget!r} "
                f"budget_duration={budget_duration!r} model_count={len(models or [])}"
            )
            provider_state = await provider.ensure_project_budget(
                project_name=project_name,
                budget_category=budget_category,
                budget_id=budget_id,
                max_budget=Decimal(str(max_budget)),
                budget_duration=budget_duration,
                models=models,
            )
            if provider_state.sync_status not in {SyncStatus.OK, SyncStatus.NOOP}:
                raise RuntimeError(f"Project budget enforcement provider sync failed: {provider_state.sync_status}")
            logger.debug(
                f"budget_event=provider_project_budget_sync_completed component=project_budget_service "
                f"provider={provider_state.provider!r} operation=create project_name={project_name!r} "
                f"budget_id={budget_id!r} budget_category={budget_category.value!r} "
                f"provider_budget_ref={provider_state.provider_budget_ref!r} "
                f"sync_status={provider_state.sync_status!r} budget_reset_at={provider_state.budget_reset_at!r}"
            )
        except Exception as exc:
            logger.error(
                f"budget_event=provider_project_budget_sync_failed component=project_budget_service "
                f"provider={getattr(provider, 'provider_name', 'unknown')!r} operation=create "
                f"project_name={project_name!r} budget_id={budget_id!r} "
                f"budget_category={budget_category.value!r} error={exc}",
                exc_info=True,
            )
            await session.rollback()
            raise ExtendedHTTPException(
                code=502,
                message="Failed to sync project budget with enforcement provider",
            ) from exc

        _ = created_budget
        updated_budget = await budget_repository.update(
            session,
            budget_id,
            {
                "provider_metadata": {
                    **self._build_provider_metadata(
                        provider=provider_state.provider,
                        provider_budget_ref=provider_state.provider_budget_ref,
                        sync_status=provider_state.sync_status,
                        raw=provider_state.metadata,
                    )
                },
                "budget_reset_at": provider_state.budget_reset_at,
            },
        )
        await self._sync_created_member_allocations(
            session=session,
            provider=provider,
            budget=updated_budget,
            allocations=allocations,
            enforce_limit=enforce_limit,
        )
        return updated_budget

    @staticmethod
    def _changed_project_budget_fields(data: "ProjectBudgetUpdateRequest") -> dict[str, Any]:
        changed_fields: dict[str, Any] = {}
        if data.name is not None:
            changed_fields["name"] = data.name
        if data.description is not None:
            changed_fields["description"] = data.description
        if data.soft_budget is not None:
            changed_fields["soft_budget"] = data.soft_budget
        if data.max_budget is not None:
            changed_fields["max_budget"] = data.max_budget
        if data.budget_duration is not None:
            changed_fields["budget_duration"] = data.budget_duration
        return changed_fields

    @classmethod
    def _previous_models_snapshot(cls, budget: Budget) -> dict[str, Any]:
        raw = cls._metadata_value(budget.provider_metadata or {}, "raw")
        if isinstance(raw, dict) and "models" in raw:
            return {"models": raw["models"]}
        return {}

    @staticmethod
    def _effective_project_budget_values(
        budget: Budget,
        data: "ProjectBudgetUpdateRequest",
        provider: BudgetEnforcementProvider,
    ) -> tuple[float, float, str, bool]:
        eff_soft = data.soft_budget if data.soft_budget is not None else budget.soft_budget
        eff_max = data.max_budget if data.max_budget is not None else budget.max_budget
        eff_duration = data.budget_duration if data.budget_duration is not None else budget.budget_duration
        # A stored sync that no longer holds must be retried even when the amounts are resent unchanged.
        amounts_changed = (
            Decimal(str(eff_max)) != Decimal(str(budget.max_budget))
            or Decimal(str(eff_soft)) != Decimal(str(budget.soft_budget))
            or eff_duration != budget.budget_duration
            or not is_sync_current(budget.provider_metadata, provider)
        )
        return eff_soft, eff_max, eff_duration, amounts_changed

    @staticmethod
    async def _legacy_carry_alias(
        session: AsyncSession,
        project_name: str,
        budget_category: str,
    ) -> str | None:
        """Return the legacy key alias when this category is the highest-priority carry
        target for the project, otherwise ``None``.

        Scans all active budgets for the project to find one with a legacy
        ``provider_budget_ref`` (no ``PROJECT_KEY_ALIAS_PREFIX``).  If found, walks
        ``_LEGACY_CARRY_PRIORITY`` against the active categories and returns the alias
        only for the first (highest-priority) match — so spend is carried exactly once
        regardless of which budget triggered the update.
        """
        assignments = await project_budget_assignment_repository.get_active_for_project(session, project_name)
        if not assignments:
            return None

        active_categories = {a.budget_category for a in assignments}

        carry_target: BudgetCategory | None = None
        for candidate in _LEGACY_CARRY_PRIORITY:
            if candidate.value in active_categories:
                carry_target = candidate
                break

        if carry_target is None or carry_target.value != budget_category:
            return None

        budgets = await budget_repository.get_by_ids(session, [a.budget_id for a in assignments])
        for b in budgets.values():
            ref = (b.provider_metadata or {}).get("provider_budget_ref")
            if ref and not ref.startswith(PROJECT_KEY_ALIAS_PREFIX):
                return ref
        return None

    async def _sync_updated_project_budget(
        self,
        *,
        session: AsyncSession,
        budget: Budget,
        budget_id: str,
        eff_soft: float,
        eff_max: float,
        eff_duration: str,
        models: list[str] | None,
    ) -> tuple[Budget, ProjectBudgetAssignment | None, object]:
        from codemie.service.budget.provider import BudgetProviderState

        assignment = await project_budget_assignment_repository.get_active_by_budget_id(session, budget_id)
        provider = get_active_provider()
        provider_meta = budget.provider_metadata or {}
        budget_reset_at = budget.budget_reset_at
        if eff_duration != budget.budget_duration:
            budget_reset_at = None
        budget_state = BudgetProviderState(
            provider=provider_meta.get("provider", ""),
            provider_budget_ref=self._metadata_value(provider_meta, "provider_budget_ref"),
            budget_reset_at=budget_reset_at,
            sync_status=provider_meta.get("sync_status", SyncStatus.OK),
        )
        project_name = assignment.project_name if assignment else ""
        carry_alias = await self._legacy_carry_alias(
            session=session,
            project_name=project_name,
            budget_category=budget.budget_category,
        )
        try:
            logger.debug(
                f"budget_event=provider_project_budget_sync_started component=project_budget_service "
                f"provider={provider.provider_name!r} operation=update "
                f"project_name={project_name!r} budget_id={budget_id!r} "
                f"budget_category={budget.budget_category!r} provider_budget_ref={budget_state.provider_budget_ref!r} "
                f"max_budget={eff_max!r} soft_budget={eff_soft!r} budget_duration={eff_duration!r} "
                f"model_count={len(models or [])}"
            )
            new_provider_state = await provider.update_project_budget(
                budget_state=budget_state,
                project_name=project_name,
                budget_category=BudgetCategory(budget.budget_category),
                budget_id=budget_id,
                max_budget=Decimal(str(eff_max)),
                budget_duration=eff_duration,
                models=models,
                legacy_key_alias=carry_alias,
            )
            budget = await budget_repository.update(
                session,
                budget_id,
                {
                    "provider_metadata": {
                        **self._build_provider_metadata(
                            provider=new_provider_state.provider,
                            provider_budget_ref=new_provider_state.provider_budget_ref,
                            sync_status=new_provider_state.sync_status,
                            raw=new_provider_state.metadata,
                        )
                    },
                    "budget_reset_at": new_provider_state.budget_reset_at,
                },
            )
            logger.debug(
                f"budget_event=provider_project_budget_sync_completed component=project_budget_service "
                f"provider={new_provider_state.provider!r} operation=update "
                f"project_name={project_name!r} budget_id={budget_id!r} "
                f"budget_category={budget.budget_category!r} "
                f"provider_budget_ref={new_provider_state.provider_budget_ref!r} "
                f"sync_status={new_provider_state.sync_status!r} "
                f"budget_reset_at={new_provider_state.budget_reset_at!r}"
            )
        except Exception as exc:
            logger.warning(
                f"budget_event=provider_project_budget_sync_failed component=project_budget_service "
                f"provider={getattr(provider, 'provider_name', 'unknown')!r} operation=update "
                f"project_name={project_name!r} budget_id={budget_id!r} "
                f"budget_category={budget.budget_category!r} error={exc}"
            )
            # The failed status makes the next update push this budget again, even with unchanged amounts.
            budget = await budget_repository.update(
                session, budget_id, {"provider_metadata": {**provider_meta, "sync_status": SyncStatus.FAILED}}
            )
        return budget, assignment, provider

    # ==================== Create ====================

    async def create_project_budget(
        self,
        session: AsyncSession,
        data: "ProjectBudgetCreateRequest",
        actor: User,
    ) -> Budget:
        """12-step project budget creation flow.

        1. Validate request constraints.
        2. Validate project exists and is not deleted.
        3. Validate no active assignment for (project_name, budget_category).
        4. Insert Budget(budget_type=project).
        5. Insert ProjectBudgetAssignment.
        6. Resolve active project members.
        7. Insert ProjectMemberBudgetAssignment rows.
        8. Call provider.ensure_project_budget → store provider state.
        9. Update Budget.provider_metadata.
        10. Call provider.sync_member_allocation for each member.
        11. Store member provider state in each allocation.
        12. Flush; caller commits.
        """
        from sqlalchemy.exc import IntegrityError

        logger.debug(
            f"budget_event=project_budget_create_started component=project_budget_service "
            f"project_name={data.project_name!r} requested_budget_id={data.budget_id!r} "
            f"budget_category={data.budget_category.value!r} allocation_mode={data.allocation_mode!r} "
            f"max_budget={data.max_budget!r} soft_budget={data.soft_budget!r} "
            f"budget_duration={data.budget_duration!r} actor_id={actor.id!r} actor_name={actor.username!r}"
        )
        try:
            self._validate_constraints(
                soft_budget=data.soft_budget,
                max_budget=data.max_budget,
                budget_duration=data.budget_duration,
                budget_category=data.budget_category.value,
            )
        except ValidationException as exc:
            raise ExtendedHTTPException(code=400, message=str(exc)) from exc

        self._validate_allocation_mode(data.allocation_mode)
        await self._ensure_project_budget_eligible(session, data.project_name)
        if config.BUDGET_STOP_ENABLED:
            await self._ensure_project_is_active(session, data.project_name)

        # Append a UUID suffix so the stored budget_id is always unique,
        # allowing the same human-readable prefix to be reused after deletion.
        budget_id = f"{data.budget_id}-{uuid.uuid4().hex}"
        logger.debug(
            f"budget_event=project_budget_id_generated component=project_budget_service "
            f"project_name={data.project_name!r} requested_budget_id={data.budget_id!r} "
            f"budget_id={budget_id!r} budget_category={data.budget_category.value!r}"
        )

        # Validate name uniqueness — skip soft-deleted budgets (partial DB index handles the rest).
        existing_by_name = await budget_repository.get_by_name(session, data.name)
        if existing_by_name is not None and existing_by_name.deleted_at is None:
            raise ExtendedHTTPException(code=409, message=f"Budget name '{data.name}' already in use")

        # Step 3: validate no active assignment for this (project, category)
        existing_assignment = await project_budget_assignment_repository.get_active_by_project_category(
            session, data.project_name, data.budget_category.value
        )
        if existing_assignment is not None:
            logger.debug(
                f"budget_event=project_budget_create_rejected component=project_budget_service "
                f"project_name={data.project_name!r} budget_category={data.budget_category.value!r} "
                f"existing_budget_id={existing_assignment.budget_id!r} reason=active_assignment_exists"
            )
            raise ExtendedHTTPException(
                code=409,
                message=(
                    f"An active project budget for project '{data.project_name}' "
                    f"and category '{data.budget_category.value}' already exists"
                ),
            )

        # Step 4: insert Budget(budget_type=project)
        budget = Budget(
            budget_id=budget_id,
            budget_type=BudgetType.PROJECT.value,
            project_name=data.project_name,
            name=data.name,
            description=data.description,
            soft_budget=data.soft_budget,
            max_budget=data.max_budget,
            budget_duration=data.budget_duration,
            budget_category=data.budget_category.value,
            created_by=actor.id,
        )
        try:
            budget = await budget_repository.insert(session, budget)
        except IntegrityError:
            await session.rollback()
            raise ExtendedHTTPException(code=409, message=f"Budget '{budget_id}' already exists")

        # Step 5: insert ProjectBudgetAssignment
        assignment = ProjectBudgetAssignment(
            project_name=data.project_name,
            budget_category=data.budget_category.value,
            budget_id=budget_id,
            allocation_mode=data.allocation_mode,
            assigned_by=actor.id,
        )
        assignment = await project_budget_assignment_repository.insert(session, assignment)

        self._invalidate_resolution_cache_for_project(data.project_name, data.budget_category.value)

        # Step 6: resolve active project members
        member_user_ids = await self._get_active_member_user_ids(session, data.project_name)
        logger.debug(
            f"budget_event=project_budget_members_resolved component=project_budget_service "
            f"project_name={data.project_name!r} budget_id={budget_id!r} "
            f"budget_category={data.budget_category.value!r} member_count={len(member_user_ids)}"
        )

        # Step 7: create member allocation rows
        allocation_rows = self._allocate_equal(
            user_ids=member_user_ids,
            max_budget=data.max_budget,
            soft_budget=data.soft_budget,
            budget_id=budget_id,
            project_name=data.project_name,
            budget_category=data.budget_category.value,
            allocation_mode=data.allocation_mode,
            assigned_by=actor.id,
        )
        logger.debug(
            f"budget_event=project_budget_allocations_built component=project_budget_service "
            f"project_name={data.project_name!r} budget_id={budget_id!r} "
            f"budget_category={data.budget_category.value!r} allocation_count={len(allocation_rows)} "
            f"allocation_mode={data.allocation_mode!r}"
        )
        from codemie.service.settings.settings import SettingsService

        enforce_limit = SettingsService.get_enforce_member_spend_limits(data.project_name)
        self._log_zero_equal_share(
            data.project_name, budget_id, (row.allocated_max_budget for row in allocation_rows), enforce_limit
        )
        shared_soft, shared_max = shared_project_budget_amounts(
            budget, allocation_rows[0] if allocation_rows else None, enforce_limit
        )
        shared_budget = await self._ensure_shared_child_budget(
            session,
            main_budget=budget,
            project_name=data.project_name,
            actor_id=actor.id,
            per_member_soft_budget=shared_soft,
            per_member_max_budget=shared_max,
        )
        logger.debug(
            f"budget_event=project_shared_child_budget_selected component=project_budget_service "
            f"project_name={data.project_name!r} budget_id={budget_id!r} "
            f"shared_budget_id={shared_budget.budget_id!r} budget_category={data.budget_category.value!r}"
        )
        for row in allocation_rows:
            row.shared_budget_id = shared_budget.budget_id
            row.effective_budget_id = shared_budget.budget_id
        allocations = await project_member_budget_assignment_repository.insert_many(session, allocation_rows)

        provider = get_active_provider()
        budget = await self._sync_created_project_budget(
            session=session,
            provider=provider,
            created_budget=budget,
            budget_id=budget_id,
            project_name=data.project_name,
            budget_category=data.budget_category,
            soft_budget=data.soft_budget,
            max_budget=data.max_budget,
            budget_duration=data.budget_duration,
            models=data.models,
            allocations=allocations,
            enforce_limit=enforce_limit,
        )

        member_count = len(allocations)
        logger.info(
            f"budget_event=project_budget_create_completed component=project_budget_service "
            f"project_name={data.project_name!r} budget_id={budget_id!r} "
            f"budget_category={data.budget_category.value!r} member_count={member_count} "
            f"actor_id={actor.id!r} actor_name={actor.username or actor.id!r}"
        )
        await activity_event_repository.async_insert(
            ActivityEventCreate(
                domain=ActivityDomain.BUDGET_MANAGEMENT,
                event_type=BudgetManagementEvent.PROJECT_BUDGET_CREATED,
                entity_type=ActivityEntityType.PROJECT_BUDGET_GROUP,
                entity_id=budget.budget_id,
                entity_label=budget.name,
                actor_id=actor.id,
                attributes={"project_name": data.project_name},
                project_name=data.project_name,
                actor_email=actor.email,
                actor_display_name=actor.name or None,
            ),
            session,
        )
        return budget

    # ==================== Read ====================

    async def get_project_budget(
        self,
        session: AsyncSession,
        budget_id: str,
    ) -> tuple[Budget, ProjectBudgetAssignment, list[ProjectMemberBudgetAssignment]]:
        """Fetch project budget with its assignment and member allocations. 404 if not found."""
        budget = await budget_repository.get_by_id(session, budget_id)
        if budget is None or budget.budget_type != BudgetType.PROJECT.value:
            raise ExtendedHTTPException(code=404, message=f"Project budget not found: {budget_id}")
        assignment = await self._get_active_assignment_or_404(session, budget_id)
        allocations = await project_member_budget_assignment_repository.get_active_by_budget_id(session, budget_id)
        return budget, assignment, allocations

    async def get_project_budget_project_name(self, session: AsyncSession, budget_id: str) -> str:
        """Return the project that owns an active project budget. 404 if not found."""
        assignment = await self._get_active_assignment_or_404(session, budget_id)
        return assignment.project_name

    async def _get_active_assignment_or_404(self, session: AsyncSession, budget_id: str) -> ProjectBudgetAssignment:
        assignment = await project_budget_assignment_repository.get_active_by_budget_id(session, budget_id)
        if assignment is None:
            raise ExtendedHTTPException(code=404, message=f"Project budget not found: {budget_id}")
        return assignment

    async def list_project_budgets(
        self,
        session: AsyncSession,
        page: int,
        per_page: int,
        project_name: str | None = None,
        category: str | None = None,
        allowed_projects: list[str] | None = None,
    ) -> tuple[list[Budget], int]:
        """List project budgets with optional filters and pagination."""
        from sqlalchemy import func as sa_func

        base_stmt = (
            select(Budget)
            .join(ProjectBudgetAssignment, ProjectBudgetAssignment.budget_id == Budget.budget_id)
            .where(
                Budget.budget_type == BudgetType.PROJECT.value,
                ProjectBudgetAssignment.deleted_at.is_(None),
            )
        )
        if allowed_projects is not None:
            if not allowed_projects:
                return [], 0
            base_stmt = base_stmt.where(ProjectBudgetAssignment.project_name.in_(allowed_projects))
        if project_name is not None:
            base_stmt = base_stmt.where(ProjectBudgetAssignment.project_name == project_name)
        if category is not None:
            base_stmt = base_stmt.where(Budget.budget_category == category)

        count_stmt = select(sa_func.count()).select_from(base_stmt.subquery())
        total = int((await session.execute(count_stmt)).scalar_one())

        data_stmt = base_stmt.order_by(Budget.created_at.desc()).offset(page * per_page).limit(per_page)
        result = await session.execute(data_stmt)
        return list(result.scalars().all()), total

    # ==================== Update ====================

    async def _persist_resynced_member_state(
        self,
        session: AsyncSession,
        budget: Budget,
        updated: ProjectMemberBudgetAssignment,
        member_state: BudgetProviderMemberState,
    ) -> None:
        """Persist the provider state of one re-synced member allocation in the caller's transaction."""
        await project_member_budget_assignment_repository.update_provider_metadata(
            session,
            allocation_id=updated.id,
            provider_metadata=self._build_provider_metadata(
                provider=member_state.provider,
                provider_member_ref=member_state.provider_member_ref,
                provider_budget_id=member_state.provider_budget_id,
                sync_status=member_state.sync_status,
                raw=member_state.metadata,
            ),
            sync_status=member_state.sync_status,
            columns=MemberAllocationColumnUpdates(budget_reset_at=member_state.budget_reset_at),
        )
        await self._persist_child_budget_provider_state(
            session,
            budget_id=self._effective_member_budget_id(budget.budget_id, updated),
            member_state=member_state,
        )

    @staticmethod
    def _log_resync_member_failure(
        provider: BudgetEnforcementProvider,
        budget_id: str,
        alloc: ProjectMemberBudgetAssignment,
        exc: Exception,
    ) -> None:
        logger.warning(
            f"budget_event=provider_member_budget_sync_failed component=project_budget_service "
            f"provider={getattr(provider, 'provider_name', 'unknown')!r} "
            f"project_name={alloc.project_name!r} budget_id={budget_id!r} "
            f"budget_category={alloc.budget_category!r} allocation_id={alloc.id!r} "
            f"user_id={alloc.user_id!r} error={exc}"
        )

    async def _prepare_resync_member(
        self,
        session: AsyncSession,
        *,
        budget_id: str,
        budget: Budget,
        alloc: ProjectMemberBudgetAssignment,
        new_amounts: tuple[float, float] | None,
        effective_max_budget: float | None,
        provider: BudgetEnforcementProvider,
    ) -> tuple[ProjectMemberBudgetAssignment, MemberSyncItem, tuple[float, float]] | None:
        """Update one member allocation and build its provider batch item; None skips the member."""
        if new_amounts is None:
            return None
        new_max, new_soft = new_amounts

        try:
            updated = await project_member_budget_assignment_repository.update_allocation(
                session,
                allocation_id=alloc.id,
                allocated_max_budget=new_max,
                allocated_soft_budget=new_soft,
            )

            if updated is None:
                return None

            if updated.allocation_mode == AllocationMode.FIXED.value:
                await self._ensure_override_child_budget(
                    session,
                    main_budget=budget,
                    project_name=updated.project_name,
                    user_id=updated.user_id,
                    actor_id=getattr(budget, "created_by", "system"),
                    allocated_soft_budget=updated.allocated_soft_budget,
                    allocated_max_budget=updated.allocated_max_budget,
                )
                item = self._member_sync_item(updated, budget, None)
                return updated, item, (updated.allocated_max_budget, updated.allocated_soft_budget)
            item = self._member_sync_item(updated, budget, effective_max_budget)
            return (
                updated,
                item,
                (
                    effective_max_budget if effective_max_budget is not None else updated.allocated_max_budget,
                    updated.allocated_soft_budget,
                ),
            )
        except Exception as exc:
            self._log_resync_member_failure(provider, budget_id, alloc, exc)
            await self._mark_member_sync_failed(session, alloc)
            return None

    @staticmethod
    async def _member_sync_failed(session: AsyncSession, budget_id: str) -> bool:
        allocations = await project_member_budget_assignment_repository.get_active_by_budget_id(session, budget_id)
        return any(allocation.sync_status == SyncStatus.FAILED for allocation in allocations)

    async def _ensure_shared_child_budget_after_resync(
        self,
        session: AsyncSession,
        *,
        budget_id: str,
        budget: Budget,
        shared_sample: tuple[float, float] | None,
    ) -> None:
        if shared_sample is None:
            return
        assignment = await project_budget_assignment_repository.get_active_by_budget_id(session, budget_id)
        if assignment is None:
            return
        await self._ensure_shared_child_budget(
            session,
            main_budget=budget,
            project_name=assignment.project_name,
            actor_id=getattr(budget, "created_by", "system"),
            per_member_soft_budget=shared_sample[1],
            per_member_max_budget=shared_sample[0],
        )

    async def _resync_member_allocations(
        self,
        session: AsyncSession,
        budget_id: str,
        budget: Budget,
        eff_max: float,
        eff_soft: float,
        provider: BudgetEnforcementProvider,
    ) -> None:
        """Re-compute allocations and sync only budgets/customers that actually require provider changes."""
        allocations = await project_member_budget_assignment_repository.get_active_by_budget_id(session, budget_id)
        if not allocations:
            return
        try:
            new_alloc_map = self._equal_amounts_with_fixed_overrides(allocations, eff_max, eff_soft)
        except ValidationException as exc:
            raise ExtendedHTTPException(code=400, message=str(exc)) from exc
        from codemie.service.settings.settings import SettingsService

        enforce_limit = SettingsService.get_enforce_member_spend_limits(allocations[0].project_name)
        self._log_zero_equal_share(
            allocations[0].project_name,
            budget_id,
            (
                new_alloc_map[a.user_id][0]
                for a in allocations
                if a.allocation_mode != AllocationMode.FIXED.value and a.user_id in new_alloc_map
            ),
            enforce_limit,
        )
        prepared: list[
            tuple[ProjectMemberBudgetAssignment, ProjectMemberBudgetAssignment, MemberSyncItem, tuple[float, float]]
        ] = []
        for alloc in allocations:
            prepared_member = await self._prepare_resync_member(
                session,
                budget_id=budget_id,
                budget=budget,
                alloc=alloc,
                new_amounts=new_alloc_map.get(alloc.user_id),
                effective_max_budget=None if enforce_limit else eff_max,
                provider=provider,
            )
            if prepared_member is not None:
                prepared.append((alloc, *prepared_member))

        try:
            outcomes = await provider.sync_member_allocations([item for _, _, item, _ in prepared])
        except Exception as exc:
            outcomes = [exc] * len(prepared)

        shared_sample = await self._persist_resync_outcomes(session, budget_id, budget, provider, prepared, outcomes)
        if shared_sample is not None:
            # Samples are (max, soft); the shared row takes them only through the one amount rule.
            shared_soft, shared_max = shared_project_budget_amounts(
                budget, EqualMemberShare(shared_sample[1], shared_sample[0]), enforce_limit
            )
            shared_sample = (shared_max, shared_soft)
        await self._ensure_shared_child_budget_after_resync(
            session,
            budget_id=budget_id,
            budget=budget,
            shared_sample=shared_sample,
        )

    async def _persist_resync_outcomes(  # noqa: PLR0913
        self,
        session: AsyncSession,
        budget_id: str,
        budget: Budget,
        provider: BudgetEnforcementProvider,
        prepared: list[
            tuple[ProjectMemberBudgetAssignment, ProjectMemberBudgetAssignment, MemberSyncItem, tuple[float, float]]
        ],
        outcomes: list[Any],
    ) -> tuple[float, float] | None:
        """Persist each synced member state, log failures, and return the first non-FIXED member's amounts."""
        shared_sample: tuple[float, float] | None = None
        for (alloc, updated, _item, amounts), outcome in zip(prepared, outcomes, strict=True):
            if isinstance(outcome, Exception):
                self._log_resync_member_failure(provider, budget_id, alloc, outcome)
                await self._mark_member_sync_failed(session, alloc)
                continue
            try:
                await self._persist_resynced_member_state(session, budget, updated, outcome)
            except Exception as exc:
                self._log_resync_member_failure(provider, budget_id, alloc, exc)
                await self._mark_member_sync_failed(session, alloc)
                continue
            if updated.allocation_mode != AllocationMode.FIXED.value:
                shared_sample = shared_sample or amounts
        return shared_sample

    async def recompute_equal_shares(self, session: AsyncSession, project_name: str) -> None:
        """Recompute and persist equal member shares for every project budget, without provider calls.

        Used when member spend limits start being enforced, so rows saved by older split rules
        are healed before they are pushed to the provider. The caller commits.
        """
        allocations = await project_member_budget_assignment_repository.get_active_by_project(
            session, project_name=project_name
        )
        allocations_by_budget: dict[str, list[ProjectMemberBudgetAssignment]] = {}
        for allocation in allocations:
            allocations_by_budget.setdefault(allocation.project_budget_id, []).append(allocation)

        for budget_id, budget_allocations in allocations_by_budget.items():
            budget = await budget_repository.get_by_id(session, budget_id)
            if budget is None:
                continue
            try:
                new_alloc_map = self._equal_amounts_with_fixed_overrides(
                    budget_allocations, budget.max_budget, budget.soft_budget
                )
            except ValidationException:
                logger.warning(
                    f"budget_event=member_share_recompute_skipped component=project_budget_service "
                    f"project_name={project_name!r} budget_id={budget_id!r} reason=fixed_overrides_exceed_budget"
                )
                continue

            equal_allocations = [a for a in budget_allocations if a.allocation_mode != AllocationMode.FIXED.value]
            for allocation in equal_allocations:
                new_max, new_soft = new_alloc_map[allocation.user_id]
                if (allocation.allocated_max_budget, allocation.allocated_soft_budget) != (new_max, new_soft):
                    await project_member_budget_assignment_repository.update_allocation(
                        session,
                        allocation_id=allocation.id,
                        allocated_max_budget=new_max,
                        allocated_soft_budget=new_soft,
                    )
                    allocation.allocated_max_budget = new_max
                    allocation.allocated_soft_budget = new_soft
            if equal_allocations:
                await self._ensure_shared_child_budget_after_resync(
                    session,
                    budget_id=budget_id,
                    budget=budget,
                    shared_sample=new_alloc_map[equal_allocations[0].user_id],
                )
            self._log_zero_equal_share(
                project_name,
                budget_id,
                (new_alloc_map[a.user_id][0] for a in equal_allocations),
                enforce_limit=True,
            )

    async def update_project_budget(
        self,
        session: AsyncSession,
        budget_id: str,
        data: "ProjectBudgetUpdateRequest",
        actor: User,
    ) -> Budget:
        """Update a project budget and sync changed amounts with the provider."""
        budget = await budget_repository.get_by_id(session, budget_id)
        if budget is None or budget.budget_type != BudgetType.PROJECT.value:
            raise ExtendedHTTPException(code=404, message=f"Project budget not found: {budget_id}")

        changed_fields = self._changed_project_budget_fields(data)
        eff_soft, eff_max, eff_duration, amounts_changed = self._effective_project_budget_values(
            budget, data, get_active_provider()
        )
        amounts_changed = amounts_changed or await self._member_sync_failed(session, budget_id)
        if amounts_changed or data.models is not None:
            try:
                self._validate_constraints(
                    soft_budget=eff_soft,
                    max_budget=eff_max,
                    budget_duration=eff_duration,
                    budget_category=budget.budget_category,
                )
            except ValidationException as exc:
                raise ExtendedHTTPException(code=400, message=str(exc)) from exc

        previous_values = {field: getattr(budget, field, None) for field in changed_fields}
        if data.models is not None:
            previous_values.update(self._previous_models_snapshot(budget))
        if changed_fields:
            budget = await budget_repository.update(session, budget_id, changed_fields)

        _assignment = None
        if amounts_changed or data.models is not None:
            budget, _assignment, provider = await self._sync_updated_project_budget(
                session=session,
                budget=budget,
                budget_id=budget_id,
                eff_soft=eff_soft,
                eff_max=eff_max,
                eff_duration=eff_duration,
                models=data.models,
            )
            if amounts_changed:
                await self._resync_member_allocations(
                    session=session,
                    budget_id=budget_id,
                    budget=budget,
                    eff_max=eff_max,
                    eff_soft=eff_soft,
                    provider=provider,
                )
        else:
            _assignment = await project_budget_assignment_repository.get_active_by_budget_id(session, budget_id)

        if _assignment is None:
            _assignment = await project_budget_assignment_repository.get_active_by_budget_id(session, budget_id)
        project_name = _assignment.project_name if _assignment else None
        change_attributes = project_budget_update_attributes(
            previous_values, changed_fields, new_models=data.models, project_name=project_name
        )
        logger.info(
            f"budget_event=project_budget_update_completed component=project_budget_service "
            f"project_name={project_name!r} budget_id={budget_id!r} "
            f"budget_category={budget.budget_category!r} updated_fields={change_attributes['updated_fields']!r} "
            f"actor_id={actor.id!r}"
        )
        if change_attributes["updated_fields"]:
            await activity_event_repository.async_insert(
                ActivityEventCreate(
                    domain=ActivityDomain.BUDGET_MANAGEMENT,
                    event_type=BudgetManagementEvent.PROJECT_BUDGET_UPDATED,
                    entity_type=ActivityEntityType.PROJECT_BUDGET_GROUP,
                    entity_id=budget_id,
                    entity_label=budget.name,
                    actor_id=actor.id,
                    attributes=change_attributes,
                    project_name=project_name,
                    actor_email=actor.email,
                    actor_display_name=actor.name or None,
                ),
                session,
            )
        return budget

    async def rebalance_project_budget(
        self,
        session: AsyncSession,
        budget_id: str,
        actor: User,
    ) -> Budget:
        """Recalculate member allocations and sync them through the active provider."""
        budget, assignment, _allocations = await self.get_project_budget(session, budget_id)
        provider = get_active_provider()
        await self._resync_member_allocations(
            session=session,
            budget_id=budget_id,
            budget=budget,
            eff_max=budget.max_budget,
            eff_soft=budget.soft_budget,
            provider=provider,
        )

        # Invalidate resolution cache entries for all (project, category) entries after rebalance.
        if assignment is not None:
            self._invalidate_resolution_cache_for_project(assignment.project_name, assignment.budget_category)

        logger.info(
            f"budget_event=project_budget_rebalance_completed component=project_budget_service "
            f"project_name={assignment.project_name if assignment else None!r} budget_id={budget_id!r} "
            f"budget_category={budget.budget_category!r} actor_id={actor.id!r}"
        )
        await activity_event_repository.async_insert(
            ActivityEventCreate(
                domain=ActivityDomain.BUDGET_MANAGEMENT,
                event_type=BudgetManagementEvent.PROJECT_BUDGET_REBALANCED,
                entity_type=ActivityEntityType.BUDGET,
                entity_id=budget_id,
                entity_label=budget.name,
                actor_id=actor.id,
                attributes={
                    "budget_category": budget.budget_category,
                    "project_name": assignment.project_name if assignment else None,
                },
                project_name=assignment.project_name if assignment else None,
                actor_email=actor.email,
                actor_display_name=actor.name or None,
            ),
            session,
        )
        return budget

    async def reset_project_budget(
        self,
        session: AsyncSession,
        budget_id: str,
        actor: User,
    ) -> Budget:
        """Reset project and member enforcement state through the active provider."""
        from codemie.service.budget.provider import BudgetProviderState

        budget, assignment, allocations = await self.get_project_budget(session, budget_id)
        provider = get_active_provider()
        provider_meta = budget.provider_metadata or {}
        budget_state = BudgetProviderState(
            provider=provider_meta.get("provider", ""),
            provider_budget_ref=self._metadata_value(provider_meta, "provider_budget_ref"),
            budget_reset_at=budget.budget_reset_at,
            sync_status=provider_meta.get("sync_status", SyncStatus.OK),
        )
        existing_raw = self._metadata_value(provider_meta, "raw")
        existing_models = existing_raw.get("models") if isinstance(existing_raw, dict) else None
        state = await provider.reset_project_budget_spend(
            budget_state=budget_state,
            project_name=assignment.project_name,
            budget_category=BudgetCategory(budget.budget_category),
            budget_id=budget_id,
            changed_by=actor.id,
            models=existing_models or None,
        )
        update_fields = {
            "budget_reset_at": state.budget_reset_at,
            "provider_metadata": self._build_provider_metadata(
                provider=state.provider,
                provider_budget_ref=state.provider_budget_ref,
                sync_status=state.sync_status,
                raw=state.metadata,
            ),
        }
        if state.sync_status == SyncStatus.OK:
            update_fields["spend_reset_at"] = datetime.now(timezone.utc)
        budget = await budget_repository.update(session, budget_id, update_fields)
        from codemie.service.settings.settings import SettingsService

        enforce_limit = SettingsService.get_enforce_member_spend_limits(assignment.project_name)
        for allocation in allocations:
            member_state = await provider.sync_member_allocation(
                allocation=allocation,
                budget=budget,
                effective_max_budget=member_effective_max_budget(allocation, budget, enforce_limit),
            )
            if not member_state.provider_member_ref:
                logger.warning(
                    f"budget_event=project_member_spend_reset_skipped_no_ref component=project_budget_service "
                    f"budget_id={budget_id!r} allocation_id={allocation.id!r} user_id={allocation.user_id!r}"
                )
                continue
            try:
                await provider.reset_project_member_spending(
                    user_id=member_state.provider_member_ref,
                    budget_id=self._effective_member_budget_id(budget.budget_id, allocation),
                )
            except Exception as exc:
                logger.warning(
                    f"budget_event=project_member_spend_reset_failed component=project_budget_service "
                    f"budget_id={budget_id!r} allocation_id={allocation.id!r} "
                    f"user_id={allocation.user_id!r} error={exc!r}"
                )
                member_state.sync_status = SyncStatus.FAILED
            try:
                await self._persist_child_budget_provider_state(
                    session,
                    budget_id=self._effective_member_budget_id(budget.budget_id, allocation),
                    member_state=member_state,
                )
                await project_member_budget_assignment_repository.update_provider_metadata(
                    session,
                    allocation_id=allocation.id,
                    provider_metadata=self._build_provider_metadata(
                        provider=member_state.provider,
                        provider_member_ref=member_state.provider_member_ref,
                        provider_budget_id=member_state.provider_budget_id,
                        sync_status=member_state.sync_status,
                        raw=member_state.metadata,
                    ),
                    sync_status=member_state.sync_status,
                    columns=MemberAllocationColumnUpdates(budget_reset_at=member_state.budget_reset_at),
                )
            except Exception as exc:
                logger.warning(
                    f"budget_event=project_member_persist_failed component=project_budget_service "
                    f"budget_id={budget_id!r} allocation_id={allocation.id!r} "
                    f"user_id={allocation.user_id!r} error={exc!r}"
                )
        logger.info(
            f"budget_event=project_budget_reset_completed component=project_budget_service "
            f"project_name={assignment.project_name!r} budget_id={budget_id!r} "
            f"budget_category={budget.budget_category!r} allocation_count={len(allocations)} "
            f"actor_id={actor.id!r}"
        )
        await activity_event_repository.async_insert(
            ActivityEventCreate(
                domain=ActivityDomain.BUDGET_MANAGEMENT,
                event_type=BudgetManagementEvent.PROJECT_BUDGET_RESET,
                entity_type=ActivityEntityType.BUDGET,
                entity_id=budget_id,
                entity_label=budget.name,
                actor_id=actor.id,
                attributes={
                    "budget_category": budget.budget_category,
                    "project_name": assignment.project_name,
                },
                project_name=assignment.project_name,
                actor_email=actor.email,
                actor_display_name=actor.name or None,
            ),
            session,
        )
        return budget

    async def override_member_allocation(
        self,
        session: AsyncSession,
        budget_id: str,
        user_id: str,
        allocated_max_budget: float,
        allocated_soft_budget: float,
        override_reason: str | None,
        actor: User,
    ) -> ProjectMemberBudgetAssignment:
        """Set a fixed member allocation override and rebalance remaining members."""
        budget, assignment, _allocations = await self.get_project_budget(session, budget_id)
        try:
            self._validate_member_amounts(allocated_max_budget, allocated_soft_budget)
        except ValidationException as exc:
            raise ExtendedHTTPException(code=400, message=str(exc)) from exc
        allocation = await self._write_member_override(
            session,
            budget=budget,
            assignment=assignment,
            budget_id=budget_id,
            user_id=user_id,
            allocated_max_budget=allocated_max_budget,
            allocated_soft_budget=allocated_soft_budget,
            override_reason=override_reason,
            actor_id=actor.id,
        )
        await self.rebalance_project_budget(session, budget_id, actor)
        if allocation is None:
            raise ExtendedHTTPException(code=404, message=f"Member allocation not found for user '{user_id}'")
        await self._record_member_override(
            session,
            budget=budget,
            assignment=assignment,
            budget_id=budget_id,
            user_id=user_id,
            allocated_max_budget=allocated_max_budget,
            allocated_soft_budget=allocated_soft_budget,
            actor=actor,
        )
        return allocation

    async def _write_member_override(  # noqa: PLR0913
        self,
        session: AsyncSession,
        *,
        budget: Budget,
        assignment: ProjectBudgetAssignment | None,
        budget_id: str,
        user_id: str,
        allocated_max_budget: float,
        allocated_soft_budget: float,
        override_reason: str | None,
        actor_id: str,
    ) -> ProjectMemberBudgetAssignment | None:
        """Store a fixed override and route the member to its override child budget; no rebalance or provider sync."""
        allocation = await project_member_budget_assignment_repository.update_member_override(
            session,
            budget_id=budget_id,
            user_id=user_id,
            allocated_max_budget=allocated_max_budget,
            allocated_soft_budget=allocated_soft_budget,
            override_reason=override_reason,
            assigned_by=actor_id,
        )
        if allocation is None:
            raise ExtendedHTTPException(code=404, message=f"Member allocation not found for user '{user_id}'")
        override_budget = await self._ensure_override_child_budget(
            session,
            main_budget=budget,
            project_name=assignment.project_name if assignment else "",
            user_id=user_id,
            actor_id=actor_id,
            allocated_soft_budget=allocated_soft_budget,
            allocated_max_budget=allocated_max_budget,
        )
        return await project_member_budget_assignment_repository.update_member_budget_routing(
            session,
            allocation_id=allocation.id,
            shared_budget_id=allocation.shared_budget_id or build_shared_project_budget_id(budget_id),
            override_budget_id=override_budget.budget_id,
            effective_budget_id=override_budget.budget_id,
            allocation_mode=AllocationMode.FIXED.value,
            override_reason=override_reason,
        )

    @staticmethod
    async def _record_member_override(  # noqa: PLR0913
        session: AsyncSession,
        *,
        budget: Budget,
        assignment: ProjectBudgetAssignment | None,
        budget_id: str,
        user_id: str,
        allocated_max_budget: float,
        allocated_soft_budget: float,
        actor: User,
    ) -> None:
        """Insert the override activity event and log its completion."""
        await activity_event_repository.async_insert(
            ActivityEventCreate(
                domain=ActivityDomain.BUDGET_MANAGEMENT,
                event_type=BudgetManagementEvent.MEMBER_ALLOCATION_OVERRIDDEN,
                entity_type=ActivityEntityType.PROJECT_BUDGET_GROUP,
                entity_id=budget_id,
                entity_label=budget.name,
                actor_id=actor.id,
                attributes={
                    "user_id": user_id,
                    "allocated_max_budget": allocated_max_budget,
                    "allocated_soft_budget": allocated_soft_budget,
                },
                project_name=assignment.project_name if assignment else None,
                actor_email=actor.email,
                actor_display_name=actor.name or None,
            ),
            session,
        )
        logger.info(
            f"budget_event=member_allocation_override_completed component=project_budget_service "
            f"project_name={assignment.project_name if assignment else None!r} budget_id={budget_id!r} "
            f"budget_category={budget.budget_category!r} user_id={user_id!r} "
            f"allocated_max_budget={allocated_max_budget!r} allocated_soft_budget={allocated_soft_budget!r} "
            f"actor_id={actor.id!r} domain=budget_management"
        )

    async def bulk_override_member_allocations(
        self,
        session: AsyncSession,
        items: list[tuple[int, BulkMemberOverrideItem]],
        actor: User,
    ) -> dict[int, BulkMemberOverrideResult]:
        """Apply member overrides across budgets with one rebalance per touched budget."""
        return await BulkMemberOverrideRunner(self).run(session, items, actor)

    async def bulk_clear_member_overrides(
        self,
        session: AsyncSession,
        items: list[tuple[int, BulkMemberOverrideClearItem]],
        actor: User,
    ) -> BulkClearOutcome:
        """Clear member overrides with one rebalance per touched budget; the caller deletes the override budgets."""
        return await BulkMemberOverrideClearRunner(self).run(session, items, actor)

    async def _shared_child_for_clear(
        self,
        session: AsyncSession,
        *,
        budget_id: str,
        actor_id: str,
        fallback_allocation: ProjectMemberBudgetAssignment,
    ) -> SharedChildForClear:
        budget, assignment, _allocations = await self.get_project_budget(session, budget_id)
        correct_max, correct_soft = await self._resolve_shared_child_budget_amounts(
            session, budget=budget, fallback_allocation=fallback_allocation
        )
        from codemie.service.settings.settings import SettingsService

        project_name = assignment.project_name if assignment else ""
        # Unenforced equal members share the whole project budget; the shared child row can still
        # hold a per-member share from a time enforcement was on.
        correct_soft, correct_max = shared_project_budget_amounts(
            budget,
            EqualMemberShare(correct_soft, correct_max),
            SettingsService.get_enforce_member_spend_limits(project_name),
        )
        shared_budget = await self._ensure_shared_child_budget(
            session,
            main_budget=budget,
            project_name=project_name,
            actor_id=actor_id,
            per_member_soft_budget=correct_soft,
            per_member_max_budget=correct_max,
        )
        return SharedChildForClear(
            budget=budget,
            assignment=assignment,
            shared_budget=shared_budget,
            correct_max=correct_max,
            correct_soft=correct_soft,
        )

    async def _write_cleared_override(
        self,
        session: AsyncSession,
        *,
        budget_id: str,
        user_id: str,
        actor_id: str,
        shared: SharedChildForClear | None = None,
    ) -> ClearedOverride:
        """Route a member back to the shared budget in the database; the caller deletes the provider budget."""
        allocation = await project_member_budget_assignment_repository.clear_member_override(
            session,
            budget_id,
            user_id,
        )
        if allocation is None:
            budget = await budget_repository.get_by_id(session, budget_id)
            if budget is None or budget.budget_type != BudgetType.PROJECT.value:
                raise ExtendedHTTPException(code=404, message=f"Project budget not found: {budget_id}")
            raise ExtendedHTTPException(code=404, message=f"Member allocation not found for user '{user_id}'")
        if shared is None:
            shared = await self._shared_child_for_clear(
                session, budget_id=budget_id, actor_id=actor_id, fallback_allocation=allocation
            )
        previous_override_budget_id = allocation.override_budget_id
        if previous_override_budget_id:
            await budget_repository.detach_budget(session, previous_override_budget_id)
        allocation = await project_member_budget_assignment_repository.update_member_budget_routing(
            session,
            allocation_id=allocation.id,
            shared_budget_id=shared.shared_budget.budget_id,
            override_budget_id=None,
            effective_budget_id=shared.shared_budget.budget_id,
            allocation_mode=AllocationMode.EQUAL.value,
            override_reason=None,
        )
        return ClearedOverride(
            allocation=allocation,
            shared=shared,
            previous_override_budget_id=previous_override_budget_id,
        )

    async def _record_cleared_override(
        self,
        session: AsyncSession,
        *,
        budget_id: str,
        user_id: str,
        shared: SharedChildForClear,
        actor: User,
    ) -> None:
        budget, assignment = shared.budget, shared.assignment
        correct_max, correct_soft = shared.correct_max, shared.correct_soft
        await activity_event_repository.async_insert(
            ActivityEventCreate(
                domain=ActivityDomain.BUDGET_MANAGEMENT,
                event_type=BudgetManagementEvent.MEMBER_ALLOCATION_OVERRIDE_CLEARED,
                entity_type=ActivityEntityType.PROJECT_BUDGET_GROUP,
                entity_id=budget_id,
                entity_label=budget.name,
                actor_id=actor.id,
                attributes={"user_id": user_id},
                project_name=assignment.project_name if assignment else None,
                actor_email=actor.email,
                actor_display_name=actor.name or None,
            ),
            session,
        )
        logger.info(
            f"budget_event=member_allocation_override_cleared component=project_budget_service "
            f"project_name={assignment.project_name if assignment else None!r} budget_id={budget_id!r} "
            f"budget_category={budget.budget_category!r} user_id={user_id!r} "
            f"restored_max_budget={correct_max!r} restored_soft_budget={correct_soft!r} "
            f"actor_id={actor.id!r} domain=budget_management"
        )

    async def clear_member_override(
        self,
        session: AsyncSession,
        budget_id: str,
        user_id: str,
        actor: User,
    ) -> ProjectMemberBudgetAssignment:
        """Clear a fixed member override and rebalance the category."""
        cleared = await self._write_cleared_override(session, budget_id=budget_id, user_id=user_id, actor_id=actor.id)
        budget = cleared.shared.budget
        provider = get_active_provider()
        if cleared.previous_override_budget_id:
            await provider.delete_override_budget(override_budget_id=cleared.previous_override_budget_id)
        member_state = await self._sync_member_allocation(
            session=session,
            provider=provider,
            allocation=cleared.allocation,
            budget=budget,
            effective_max_budget=cleared.shared.correct_max,
        )
        await self._persist_child_budget_provider_state(
            session,
            budget_id=self._effective_member_budget_id(budget.budget_id, cleared.allocation),
            member_state=member_state,
        )
        await self.rebalance_project_budget(session, budget_id, actor)
        await self._record_cleared_override(
            session, budget_id=budget_id, user_id=user_id, shared=cleared.shared, actor=actor
        )
        return cleared.allocation

    # ==================== Delete ====================

    async def _delete_provider_member_allocations(
        self,
        provider: BudgetEnforcementProvider,
        *,
        allocations: list[ProjectMemberBudgetAssignment],
        budget_id: str,
    ) -> None:
        for alloc in allocations:
            try:
                await provider.delete_member_allocation(allocation=alloc)
            except Exception as exc:
                logger.warning(
                    f"budget_event=provider_member_budget_delete_failed component=project_budget_service "
                    f"provider={getattr(provider, 'provider_name', 'unknown')!r} "
                    f"project_name={alloc.project_name!r} budget_id={budget_id!r} "
                    f"budget_category={alloc.budget_category!r} allocation_id={alloc.id!r} "
                    f"user_id={alloc.user_id!r} error={exc}"
                )

    async def _delete_provider_project_budget(
        self,
        provider: BudgetEnforcementProvider,
        *,
        budget: Budget,
        budget_id: str,
        assignment: ProjectBudgetAssignment | None,
        provider_meta: dict[str, Any],
        child_budgets: list[Budget] | None = None,
    ) -> None:
        budget_state = BudgetProviderState(
            provider=provider_meta.get("provider", ""),
            provider_budget_ref=self._metadata_value(provider_meta, "provider_budget_ref"),
            budget_reset_at=budget.budget_reset_at,
            sync_status=provider_meta.get("sync_status", SyncStatus.OK),
        )
        try:
            await provider.delete_project_budget(
                budget_state=budget_state,
                project_name=assignment.project_name if assignment else None,
            )
        except Exception as exc:
            logger.warning(
                f"budget_event=provider_project_budget_delete_failed component=project_budget_service "
                f"provider={getattr(provider, 'provider_name', 'unknown')!r} operation=delete "
                f"project_name={assignment.project_name if assignment else None!r} budget_id={budget_id!r} "
                f"budget_category={budget.budget_category!r} error={exc}"
            )

        shared_budget_id = build_shared_project_budget_id(budget_id)
        child_budget_ids = [child.budget_id for child in child_budgets or []]
        if shared_budget_id not in child_budget_ids:
            child_budget_ids.append(shared_budget_id)

        for child_budget_id in child_budget_ids:
            try:
                await provider.delete_override_budget(override_budget_id=child_budget_id)
            except Exception as exc:
                logger.warning(
                    f"budget_event=provider_child_budget_delete_failed component=project_budget_service "
                    f"provider={getattr(provider, 'provider_name', 'unknown')!r} "
                    f"budget_id={budget_id!r} child_budget_id={child_budget_id!r} error={exc}"
                )

    async def _soft_delete_project_budget_rows(
        self,
        session: AsyncSession,
        *,
        budget_id: str,
        assignment: ProjectBudgetAssignment | None,
        allocations: list[ProjectMemberBudgetAssignment],
        child_budgets: list[Budget],
        provider_meta: dict[str, Any],
    ) -> None:
        await project_member_budget_assignment_repository.soft_delete_all_by_budget_id(session, budget_id)

        if assignment is not None:
            await project_budget_assignment_repository.soft_delete(session, assignment.id)

        from codemie.service.budget.budget_resolution_service import _resolution_cache

        if assignment is not None:
            for alloc in allocations:
                key = (assignment.project_name, assignment.budget_category, alloc.user_id)
                _resolution_cache.pop(key, None)

        now = datetime.now(tz=timezone.utc)
        for child_budget in child_budgets:
            await budget_repository.update(
                session,
                child_budget.budget_id,
                {
                    "deleted_at": now,
                    "detached_at": now,
                    "provider_metadata": {
                        **(child_budget.provider_metadata or {}),
                        "sync_status": "deleted",
                        "deleted_at": now.isoformat(),
                    },
                },
            )
        await budget_repository.update(
            session,
            budget_id,
            {
                "deleted_at": now,
                "provider_metadata": {
                    **provider_meta,
                    "sync_status": "deleted",
                    "deleted_at": now.isoformat(),
                },
            },
        )

    async def delete_project_budget(
        self,
        session: AsyncSession,
        budget_id: str,
        actor: User,
    ) -> None:
        """Delete a project budget by soft-deleting active assignment/allocation rows."""
        budget = await budget_repository.get_by_id(session, budget_id)
        if budget is None or budget.budget_type != BudgetType.PROJECT.value:
            raise ExtendedHTTPException(code=404, message=f"Project budget not found: {budget_id}")

        assignment = await project_budget_assignment_repository.get_active_by_budget_id(session, budget_id)
        allocations = await project_member_budget_assignment_repository.get_active_by_budget_id(session, budget_id)
        child_budgets = await budget_repository.list_active_child_budgets(session, parent_budget_id=budget_id)

        provider = get_active_provider()
        await self._delete_provider_member_allocations(provider, allocations=allocations, budget_id=budget_id)

        provider_meta = budget.provider_metadata or {}
        await self._delete_provider_project_budget(
            provider,
            budget=budget,
            budget_id=budget_id,
            assignment=assignment,
            provider_meta=provider_meta,
            child_budgets=child_budgets,
        )
        await self._soft_delete_project_budget_rows(
            session,
            budget_id=budget_id,
            assignment=assignment,
            allocations=allocations,
            child_budgets=child_budgets,
            provider_meta=provider_meta,
        )
        logger.info(
            f"budget_event=project_budget_delete_completed component=project_budget_service "
            f"project_name={assignment.project_name if assignment else None!r} budget_id={budget_id!r} "
            f"budget_category={budget.budget_category!r} allocation_count={len(allocations)} "
            f"child_budget_count={len(child_budgets)} actor_id={actor.id!r}"
        )
        await activity_event_repository.async_insert(
            ActivityEventCreate(
                domain=ActivityDomain.BUDGET_MANAGEMENT,
                event_type=BudgetManagementEvent.PROJECT_BUDGET_DELETED,
                entity_type=ActivityEntityType.PROJECT_BUDGET_GROUP,
                entity_id=budget_id,
                entity_label=budget.name,
                actor_id=actor.id,
                project_name=assignment.project_name if assignment else None,
                actor_email=actor.email,
                actor_display_name=actor.name or None,
                attributes={
                    "project_name": assignment.project_name if assignment else None,
                    "budget_category": budget.budget_category,
                    "soft_budget": budget.soft_budget,
                    "max_budget": budget.max_budget,
                    "budget_duration": budget.budget_duration,
                    "allocation_count": len(allocations),
                    "child_budget_count": len(child_budgets),
                },
            ),
            session,
        )

    # ==================== Group-level helpers ====================

    @staticmethod
    def _validate_group_categories(categories: dict, total_amount: float) -> None:
        valid = {c.value for c in BudgetCategory}
        for key in categories:
            if key not in valid:
                raise ExtendedHTTPException(
                    code=400,
                    message=f"Invalid budget category: {key!r}. Must be one of {sorted(valid)}",
                )
        platform_key = BudgetCategory.PLATFORM.value
        if platform_key not in categories:
            raise ExtendedHTTPException(code=400, message="'platform' category is required")
        for key, spec in categories.items():
            if not math.isfinite(spec.pct) or spec.pct < 0:
                raise ExtendedHTTPException(
                    code=400,
                    message=f"Category '{key}' pct must be >= 0 and finite, got {spec.pct}",
                )
            if spec.pct > 100:
                raise ExtendedHTTPException(
                    code=400,
                    message=f"Category '{key}' pct must be <= 100, got {spec.pct}",
                )
        platform_pct = categories[platform_key].pct
        if platform_pct <= 0:
            raise ExtendedHTTPException(
                code=400,
                message=f"Category 'platform' hard limit must be greater than 0, got pct {platform_pct}",
            )
        total_pct = sum(s.pct for s in categories.values())
        if abs(total_pct - 100.0) > PCT_SUM_TOLERANCE:
            raise ExtendedHTTPException(
                code=400,
                message=f"Category percentages must sum to 100, got {total_pct:.4f}",
            )
        if total_amount <= 0:
            raise ExtendedHTTPException(code=400, message="total_amount must be > 0")

    async def check_group_request(
        self,
        session: AsyncSession,
        project_name: str,
        data: "ProjectBudgetGroupCreateRequest | ProjectBudgetGroupUpdateRequest",
    ) -> None:
        """Reject a group request that its write would fail, before anything is written.

        Read-only. Checks duration, categories, per-budget constraints and each existing
        category's active member fixed limits against the planned limits (400), and that every
        category the group would add is free outside it (409).
        """
        current = None
        if data.categories is not None:
            group = await project_budget_group_repository.get_active_by_project(session, project_name)
            current = await self._load_group_full_result(session, group) if group is not None else None
            if current is None and (data.total_amount is None or data.budget_duration is None):
                raise ExtendedHTTPException(
                    code=404, message=f"Active budget group not found for project: {project_name}"
                )
        self._check_group_plan(data, current)
        await self._check_added_categories_free(session, project_name, data, current)

    async def _check_added_categories_free(
        self,
        session: AsyncSession,
        project_name: str,
        data: "ProjectBudgetGroupCreateRequest | ProjectBudgetGroupUpdateRequest",
        current: ProjectBudgetGroupFullResult | None,
    ) -> None:
        """Raise 409 when a category the group would add already has a budget outside it.

        The added budget's name and its project category are unique among active budgets, so a taken one
        would fail the write only after the caller's earlier writes are stored.
        """
        if data.categories is None:
            return
        in_group = {result.assignment.budget_category for result in current.categories} if current else set()
        for category, spec in data.categories.items():
            if spec.pct <= 0 or category in in_group:
                continue
            name = self._group_budget_name(project_name, category)
            if await budget_repository.get_active_by_name(session, name) is not None:
                raise ExtendedHTTPException(code=409, message=f"Budget name '{name}' already in use")
            assignment = await project_budget_assignment_repository.get_active_by_project_category(
                session, project_name, category
            )
            if assignment is not None:
                raise ExtendedHTTPException(
                    code=409,
                    message=(
                        f"An active project budget for project '{project_name}' "
                        f"and category '{category}' already exists"
                    ),
                )

    @staticmethod
    def _group_budget_name(project_name: str, category: str) -> str:
        return f"{project_name}/{category}"

    def _check_group_plan(
        self,
        data: "ProjectBudgetGroupCreateRequest | ProjectBudgetGroupUpdateRequest",
        current: ProjectBudgetGroupFullResult | None,
    ) -> None:
        """Plan the request's category limits; whatever it omits comes from the active group `current`."""
        try:
            if data.budget_duration is not None:
                self._validate_duration(data.budget_duration)
            if data.categories is None:
                return
            eff_total = data.total_amount if data.total_amount is not None else current.total_amount
            eff_duration = data.budget_duration if data.budget_duration is not None else current.group.budget_duration
            self._validate_group_categories(data.categories, eff_total)
            existing_by_cat = {r.assignment.budget_category: r for r in current.categories} if current else {}
            for cat_key, cat_spec in data.categories.items():
                if cat_spec.pct > 0:
                    self._check_category_plan(cat_key, cat_spec, eff_total, eff_duration, existing_by_cat.get(cat_key))
        except ValidationException as exc:
            raise ExtendedHTTPException(code=400, message=str(exc)) from exc

    def _check_category_plan(
        self,
        cat_key: str,
        cat_spec: CategoryBudgetSpec | CategoryBudgetSpecUpdate,
        eff_total: float,
        eff_duration: str,
        existing: ProjectBudgetGroupCategoryResult | None,
    ) -> None:
        amount = self.category_amount(eff_total, cat_spec.pct)
        soft_amount = self._resolve_soft_amount(cat_spec, amount)
        self._validate_constraints(soft_amount, amount, eff_duration, cat_key)
        if existing is not None:
            self._equal_amounts_with_fixed_overrides(existing.allocations, amount, soft_amount)

    @staticmethod
    def category_amount(total_amount: float, pct: float) -> float:
        return float(Decimal(str(total_amount)) * Decimal(str(pct)) / Decimal("100"))

    async def _load_group_full_result(
        self,
        session: AsyncSession,
        group: ProjectBudgetGroup,
    ) -> ProjectBudgetGroupFullResult:
        assignments = await project_budget_assignment_repository.get_active_by_group_id(session, group.id)
        categories: list[ProjectBudgetGroupCategoryResult] = []
        for assignment in assignments:
            budget = await budget_repository.get_by_id(session, assignment.budget_id)
            if budget is None or budget.deleted_at is not None:
                continue
            allocations = await project_member_budget_assignment_repository.get_active_by_budget_id(
                session, assignment.budget_id
            )
            categories.append(
                ProjectBudgetGroupCategoryResult(budget=budget, assignment=assignment, allocations=allocations)
            )
        return ProjectBudgetGroupFullResult(group=group, categories=categories)

    async def create_project_budget_group(
        self,
        session: AsyncSession,
        data: "ProjectBudgetGroupCreateRequest",
        actor: User,
    ) -> ProjectBudgetGroupFullResult:
        """Create a budget group with per-category budgets for a project.

        Atomically inserts the group, one Budget + one ProjectBudgetAssignment per
        included category, member allocations, and triggers provider sync for each.
        """
        self._check_group_plan(data, None)

        await self._ensure_project_budget_eligible(session, data.project_name)

        existing = await project_budget_group_repository.get_active_by_project(session, data.project_name)
        if existing is not None:
            raise ExtendedHTTPException(
                code=409,
                message=(
                    f"An active budget group for project '{data.project_name}' already exists (group_id={existing.id})"
                ),
            )

        group = ProjectBudgetGroup(
            project_name=data.project_name,
            name=data.name,
            budget_duration=data.budget_duration,
            description=data.description,
            created_by=actor.id,
        )
        group = await project_budget_group_repository.insert(session, group)

        from codemie.service.settings.settings import SettingsService

        enforce_limit = SettingsService.get_enforce_member_spend_limits(data.project_name)
        provider = get_active_provider()
        member_user_ids = await self._get_active_member_user_ids(session, data.project_name)

        results: list[ProjectBudgetGroupCategoryResult] = []
        for cat_key, cat_spec in data.categories.items():
            # Skip budget creation for zero-allocation categories
            if cat_spec.pct <= 0:
                continue

            amount = self.category_amount(data.total_amount, cat_spec.pct)
            soft_amount = self._resolve_soft_amount(cat_spec, amount)
            budget_id = f"{data.project_name}-{cat_key}-{uuid.uuid4().hex[:8]}"

            budget = Budget(
                budget_id=budget_id,
                budget_type=BudgetType.PROJECT.value,
                project_name=data.project_name,
                name=self._group_budget_name(data.project_name, cat_key),
                soft_budget=soft_amount,
                max_budget=amount,
                budget_duration=data.budget_duration,
                budget_category=cat_key,
                created_by=actor.id,
                notification_owner_email=getattr(data, "notification_owner_email", None),
                soft_limit_notify_once=getattr(data, "soft_limit_notify_once", False),
                soft_limit_notification_enabled=getattr(data, "soft_limit_notification_enabled", False),
            )
            budget = await budget_repository.insert(session, budget)

            assignment = ProjectBudgetAssignment(
                project_name=data.project_name,
                budget_category=cat_key,
                budget_id=budget_id,
                group_id=group.id,
                allocation_mode=AllocationMode.EQUAL.value,
                assigned_by=actor.id,
            )
            assignment = await project_budget_assignment_repository.insert(session, assignment)
            self._invalidate_resolution_cache_for_project(data.project_name, cat_key)

            allocation_rows = self._allocate_equal(
                user_ids=member_user_ids,
                max_budget=amount,
                soft_budget=soft_amount,
                budget_id=budget_id,
                project_name=data.project_name,
                budget_category=cat_key,
                allocation_mode=AllocationMode.EQUAL.value,
                assigned_by=actor.id,
            )
            self._log_zero_equal_share(
                data.project_name, budget_id, (row.allocated_max_budget for row in allocation_rows), enforce_limit
            )
            if allocation_rows:
                shared_soft, shared_max = shared_project_budget_amounts(budget, allocation_rows[0], enforce_limit)
                shared_budget = await self._ensure_shared_child_budget(
                    session,
                    main_budget=budget,
                    project_name=data.project_name,
                    actor_id=actor.id,
                    per_member_soft_budget=shared_soft,
                    per_member_max_budget=shared_max,
                )
                for row in allocation_rows:
                    row.shared_budget_id = shared_budget.budget_id
                    row.effective_budget_id = shared_budget.budget_id
            allocations = await project_member_budget_assignment_repository.insert_many(session, allocation_rows)

            budget = await self._sync_created_project_budget(
                session=session,
                provider=provider,
                created_budget=budget,
                budget_id=budget_id,
                project_name=data.project_name,
                budget_category=BudgetCategory(cat_key),
                soft_budget=soft_amount,
                max_budget=amount,
                budget_duration=data.budget_duration,
                models=None,
                allocations=allocations,
                enforce_limit=enforce_limit,
            )
            results.append(
                ProjectBudgetGroupCategoryResult(budget=budget, assignment=assignment, allocations=allocations)
            )

        logger.info(
            f"budget_event=project_budget_group_create_completed component=project_budget_service "
            f"project_name={data.project_name!r} group_id={group.id!r} "
            f"category_count={len(results)} actor_id={actor.id!r}"
        )
        await activity_event_repository.async_insert(
            ActivityEventCreate(
                domain=ActivityDomain.BUDGET_MANAGEMENT,
                event_type=BudgetManagementEvent.PROJECT_BUDGET_GROUP_CREATED,
                entity_type=ActivityEntityType.PROJECT_BUDGET_GROUP,
                entity_id=group.id,
                entity_label=group.name,
                actor_id=actor.id,
                attributes={"project_name": data.project_name},
                project_name=data.project_name,
                actor_email=actor.email,
                actor_display_name=actor.name or None,
            ),
            session,
        )
        return ProjectBudgetGroupFullResult(group=group, categories=results)

    async def get_project_budget_group(
        self,
        session: AsyncSession,
        group_id: str,
    ) -> ProjectBudgetGroupFullResult:
        group = await project_budget_group_repository.get_by_id(session, group_id)
        if group is None or group.deleted_at is not None:
            raise ExtendedHTTPException(code=404, message=f"Project budget group not found: {group_id}")
        return await self._load_group_full_result(session, group)

    async def list_project_budget_groups(
        self,
        session: AsyncSession,
        project_name: str,
    ) -> list[ProjectBudgetGroupFullResult]:
        groups = await project_budget_group_repository.list_by_project(session, project_name)
        return [await self._load_group_full_result(session, g) for g in groups]

    @staticmethod
    def _collect_updated_group_fields(data: "ProjectBudgetGroupUpdateRequest") -> list[str]:
        return sorted(
            f
            for f in (
                "name",
                "description",
                "budget_duration",
                "total_amount",
                "categories",
                "notification_owner_email",
                "soft_limit_notify_once",
                "soft_limit_notification_enabled",
            )
            if getattr(data, f, None) is not None
        )

    @staticmethod
    async def _emit_group_updated_event(
        session: AsyncSession,
        group: ProjectBudgetGroup,
        actor: User,
        attributes: dict[str, Any],
    ) -> None:
        if not attributes["updated_fields"]:
            return
        await activity_event_repository.async_insert(
            ActivityEventCreate(
                domain=ActivityDomain.BUDGET_MANAGEMENT,
                event_type=BudgetManagementEvent.PROJECT_BUDGET_GROUP_UPDATED,
                entity_type=ActivityEntityType.PROJECT_BUDGET_GROUP,
                entity_id=group.id,
                entity_label=group.name,
                actor_id=actor.id,
                attributes={"project_name": group.project_name, **attributes},
                project_name=group.project_name,
                actor_email=actor.email,
                actor_display_name=actor.name or None,
            ),
            session,
        )

    @staticmethod
    def _has_group_notification_update(data: "ProjectBudgetGroupUpdateRequest") -> bool:
        return (
            getattr(data, "notification_owner_email", None) is not None
            or getattr(data, "soft_limit_notify_once", None) is not None
            or getattr(data, "soft_limit_notification_enabled", None) is not None
        )

    async def _apply_group_notification_updates(
        self,
        session: AsyncSession,
        data: "ProjectBudgetGroupUpdateRequest",
        current_result: ProjectBudgetGroupFullResult,
    ) -> None:
        notif_fields: dict = {}
        if data.notification_owner_email is not None:
            notif_fields["notification_owner_email"] = data.notification_owner_email
            notif_fields["soft_limit_notified_at"] = None  # reset dedup on owner change
        if data.soft_limit_notify_once is not None:
            notif_fields["soft_limit_notify_once"] = data.soft_limit_notify_once
        if data.soft_limit_notification_enabled is not None:
            notif_fields["soft_limit_notification_enabled"] = data.soft_limit_notification_enabled
            notif_fields["soft_limit_notified_at"] = None  # reset dedup so next crossing fires
        for cat_result in current_result.categories:
            await budget_repository.update(session, cat_result.budget.budget_id, notif_fields)

    @staticmethod
    def _effective_group_notification_settings(
        data: "ProjectBudgetGroupUpdateRequest",
        first_budget: Budget | None,
    ) -> tuple[str | None, bool, bool]:
        if getattr(data, "notification_owner_email", None) is not None:
            notif_email: str | None = data.notification_owner_email
        elif first_budget is not None:
            notif_email = first_budget.notification_owner_email
        else:
            notif_email = None

        if getattr(data, "soft_limit_notify_once", None) is not None:
            notify_once: bool = data.soft_limit_notify_once
        elif first_budget is not None:
            notify_once = first_budget.soft_limit_notify_once
        else:
            notify_once = False

        if getattr(data, "soft_limit_notification_enabled", None) is not None:
            notification_enabled: bool = data.soft_limit_notification_enabled
        elif first_budget is not None:
            notification_enabled = first_budget.soft_limit_notification_enabled
        else:
            notification_enabled = False

        return notif_email, notify_once, notification_enabled

    async def update_project_budget_group(
        self,
        session: AsyncSession,
        group_id: str,
        data: "ProjectBudgetGroupUpdateRequest",
        actor: User,
    ) -> ProjectBudgetGroupFullResult:
        """Update a group in-place: total amount, duration, or category distribution.

        Categories not included in the payload are left unchanged.
        A category with pct=0 is soft-deleted from the group.
        """
        group = await project_budget_group_repository.get_by_id(session, group_id)
        if group is None or group.deleted_at is not None:
            raise ExtendedHTTPException(code=404, message=f"Project budget group not found: {group_id}")

        await self.check_group_request(session, group.project_name, data)
        updated_fields = self._collect_updated_group_fields(data)
        previous_values: dict[str, Any] = {
            "name": group.name,
            "budget_duration": group.budget_duration,
            "description": group.description,
        }
        await self._update_group_scalar_fields(session, group_id, data)

        has_notification_update = self._has_group_notification_update(data)
        if data.categories is None and data.total_amount is None and not has_notification_update:
            logger.info(
                f"budget_event=project_budget_group_update_completed component=project_budget_service "
                f"project_name={group.project_name!r} group_id={group_id!r} "
                f"updated_fields={updated_fields!r} actor_id={actor.id!r} domain=budget_management"
            )
            await self._emit_group_updated_event(session, group, actor, group_update_attributes(data, previous_values))
            return await self._load_group_full_result(session, group)

        current_result = await self._load_group_full_result(session, group)
        current_by_cat: dict[str, ProjectBudgetGroupCategoryResult] = {
            r.assignment.budget_category: r for r in current_result.categories
        }

        first_budget = current_result.categories[0].budget if current_result.categories else None
        previous_values["total_amount"] = round_amount(current_result.total_amount)
        if first_budget is not None:
            previous_values["notification_owner_email"] = first_budget.notification_owner_email
            previous_values["soft_limit_notify_once"] = first_budget.soft_limit_notify_once
            previous_values["soft_limit_notification_enabled"] = first_budget.soft_limit_notification_enabled

        if has_notification_update:
            await self._apply_group_notification_updates(session, data, current_result)

        eff_notif_email, eff_notify_once, eff_notification_enabled = self._effective_group_notification_settings(
            data, first_budget
        )
        eff_total = data.total_amount if data.total_amount is not None else current_result.total_amount
        eff_duration = data.budget_duration if data.budget_duration is not None else group.budget_duration

        if data.categories is None and data.total_amount is None:
            # Notification-only update — return after applying the bulk update above.
            logger.info(
                f"budget_event=project_budget_group_update_completed component=project_budget_service "
                f"project_name={group.project_name!r} group_id={group_id!r} "
                f"updated_fields={updated_fields!r} actor_id={actor.id!r} domain=budget_management"
            )
            await self._emit_group_updated_event(session, group, actor, group_update_attributes(data, previous_values))
            return await self._load_group_full_result(session, group)

        new_categories = None
        if data.categories is not None:
            previous_values["categories"] = self._group_categories_audit_snapshot(
                data.categories, current_by_cat, current_result.total_amount
            )
            new_categories = self._requested_group_categories_audit(data.categories, eff_total)
            await self._update_group_categories(
                session,
                group,
                data.categories,
                current_by_cat,
                eff_total,
                eff_duration,
                actor,
                notification_owner_email=eff_notif_email,
                soft_limit_notify_once=eff_notify_once,
                soft_limit_notification_enabled=eff_notification_enabled,
            )

        await session.refresh(group)
        logger.info(
            f"budget_event=project_budget_group_update_completed component=project_budget_service "
            f"project_name={group.project_name!r} group_id={group_id!r} "
            f"updated_fields={updated_fields!r} actor_id={actor.id!r} domain=budget_management"
        )
        result = await self._load_group_full_result(session, group)
        await self._emit_group_updated_event(
            session,
            group,
            actor,
            group_update_attributes(
                data,
                previous_values,
                new_total_amount=result.total_amount if new_categories is not None else None,
                new_categories=new_categories,
            ),
        )
        return result

    @staticmethod
    def _group_categories_audit_snapshot(
        categories: dict[str, Any],
        current_by_cat: dict[str, ProjectBudgetGroupCategoryResult],
        current_total: float,
    ) -> dict[str, dict[str, float] | None]:
        snapshot: dict[str, dict[str, float] | None] = {}
        for cat_key in categories:
            current = current_by_cat.get(cat_key)
            if current is None or not current_total:
                snapshot[cat_key] = None
                continue
            pct = current.budget.max_budget / current_total * 100
            snapshot[cat_key] = group_category_audit_spec(pct, current.budget.soft_budget)
        return snapshot

    def _requested_group_categories_audit(
        self,
        categories: dict[str, Any],
        eff_total: float,
    ) -> dict[str, dict[str, float] | None]:
        requested: dict[str, dict[str, float] | None] = {}
        for cat_key, cat_spec in categories.items():
            if cat_spec.pct <= 0:
                requested[cat_key] = None
                continue
            amount = float(Decimal(str(eff_total)) * Decimal(str(cat_spec.pct)) / Decimal("100"))
            requested[cat_key] = group_category_audit_spec(cat_spec.pct, self._resolve_soft_amount(cat_spec, amount))
        return requested

    async def _update_group_scalar_fields(
        self,
        session: AsyncSession,
        group_id: str,
        data: "ProjectBudgetGroupUpdateRequest",
    ) -> None:
        """Apply name, description, and budget_duration field updates to a group."""
        updates = {}

        if data.budget_duration is not None:
            updates["budget_duration"] = data.budget_duration

        if data.name is not None:
            updates["name"] = data.name

        if data.description is not None:
            updates["description"] = data.description

        if updates:
            await project_budget_group_repository.update(session, group_id, updates)

    async def _update_group_categories(
        self,
        session: AsyncSession,
        group: "ProjectBudgetGroup",
        categories: dict,
        current_by_cat: dict,
        eff_total: float,
        eff_duration: str,
        actor: User,
        notification_owner_email: str | None = None,
        soft_limit_notify_once: bool = False,
        soft_limit_notification_enabled: bool = False,
    ) -> None:
        """Process per-category updates: delete (pct=0), update existing, or create new."""
        from codemie.service.settings.settings import SettingsService

        enforce_limit = SettingsService.get_enforce_member_spend_limits(group.project_name)
        provider = get_active_provider()
        member_user_ids = await self._get_active_member_user_ids(session, group.project_name)

        for cat_key, cat_spec in categories.items():
            amount = self.category_amount(eff_total, cat_spec.pct)
            soft_amount = self._resolve_soft_amount(cat_spec, amount)

            if cat_spec.pct <= 0:
                if cat_key in current_by_cat:
                    await self.delete_project_budget(session, current_by_cat[cat_key].budget.budget_id, actor)
                continue

            if cat_key in current_by_cat:
                await self._update_existing_group_category(
                    session, current_by_cat[cat_key], amount, soft_amount, eff_duration, actor
                )
            else:
                await self._create_new_group_category(
                    session,
                    group,
                    cat_key,
                    amount,
                    soft_amount,
                    eff_duration,
                    member_user_ids,
                    provider,
                    actor.id,
                    enforce_limit=enforce_limit,
                    notification_owner_email=notification_owner_email,
                    soft_limit_notify_once=soft_limit_notify_once,
                    soft_limit_notification_enabled=soft_limit_notification_enabled,
                )

    @staticmethod
    def _resolve_soft_amount(cat_spec: Any, amount: float) -> float:
        """Return the soft budget amount from a category spec."""
        if cat_spec.soft_budget is not None:
            return cat_spec.soft_budget
        return float(Decimal(str(amount)) * Decimal(str(DEFAULT_SOFT_LIMIT_PCT)) / Decimal("100"))

    async def _update_existing_group_category(
        self,
        session: AsyncSession,
        existing_cat: "ProjectBudgetGroupCategoryResult",
        amount: float,
        soft_amount: float,
        eff_duration: str,
        actor: User,
    ) -> None:
        """Update hard/soft limits on an existing group category budget."""
        await self.update_project_budget(
            session,
            budget_id=existing_cat.budget.budget_id,
            data=_SimpleUpdateRequest(
                max_budget=amount,
                soft_budget=soft_amount,
                budget_duration=(eff_duration if eff_duration != existing_cat.budget.budget_duration else None),
            ),
            actor=actor,
        )

    async def _create_new_group_category(
        self,
        session: AsyncSession,
        group: "ProjectBudgetGroup",
        cat_key: str,
        amount: float,
        soft_amount: float,
        eff_duration: str,
        member_user_ids: list[str],
        provider: Any,
        actor_id: str,
        enforce_limit: bool = True,
        notification_owner_email: str | None = None,
        soft_limit_notify_once: bool = False,
        soft_limit_notification_enabled: bool = False,
    ) -> None:
        """Create a brand-new budget + assignment for a category added to an existing group."""
        budget_id = f"{group.project_name}-{cat_key}-{uuid.uuid4().hex[:8]}"
        budget = Budget(
            budget_id=budget_id,
            budget_type=BudgetType.PROJECT.value,
            project_name=group.project_name,
            name=self._group_budget_name(group.project_name, cat_key),
            soft_budget=soft_amount,
            max_budget=amount,
            budget_duration=eff_duration,
            budget_category=cat_key,
            created_by=actor_id,
            notification_owner_email=notification_owner_email,
            soft_limit_notify_once=soft_limit_notify_once,
            soft_limit_notification_enabled=soft_limit_notification_enabled,
        )
        budget = await budget_repository.insert(session, budget)
        assignment = ProjectBudgetAssignment(
            project_name=group.project_name,
            budget_category=cat_key,
            budget_id=budget_id,
            group_id=group.id,
            allocation_mode=AllocationMode.EQUAL.value,
            assigned_by=actor_id,
        )
        await project_budget_assignment_repository.insert(session, assignment)
        self._invalidate_resolution_cache_for_project(group.project_name, cat_key)
        allocation_rows = self._allocate_equal(
            user_ids=member_user_ids,
            max_budget=amount,
            soft_budget=soft_amount,
            budget_id=budget_id,
            project_name=group.project_name,
            budget_category=cat_key,
            allocation_mode=AllocationMode.EQUAL.value,
            assigned_by=actor_id,
        )
        self._log_zero_equal_share(
            group.project_name, budget_id, (row.allocated_max_budget for row in allocation_rows), enforce_limit
        )
        if allocation_rows:
            shared_soft, shared_max = shared_project_budget_amounts(budget, allocation_rows[0], enforce_limit)
            shared_budget = await self._ensure_shared_child_budget(
                session,
                main_budget=budget,
                project_name=group.project_name,
                actor_id=actor_id,
                per_member_soft_budget=shared_soft,
                per_member_max_budget=shared_max,
            )
            for row in allocation_rows:
                row.shared_budget_id = shared_budget.budget_id
                row.effective_budget_id = shared_budget.budget_id
        allocations = await project_member_budget_assignment_repository.insert_many(session, allocation_rows)
        await self._sync_created_project_budget(
            session=session,
            provider=provider,
            created_budget=budget,
            budget_id=budget_id,
            project_name=group.project_name,
            budget_category=BudgetCategory(cat_key),
            soft_budget=soft_amount,
            max_budget=amount,
            budget_duration=eff_duration,
            models=None,
            allocations=allocations,
            enforce_limit=enforce_limit,
        )

    async def delete_project_budget_group(
        self,
        session: AsyncSession,
        group_id: str,
        actor: User,
    ) -> None:
        """Soft-delete a group and all its active category budgets."""
        group = await project_budget_group_repository.get_by_id(session, group_id)
        if group is None or group.deleted_at is not None:
            raise ExtendedHTTPException(code=404, message=f"Project budget group not found: {group_id}")

        assignments = await project_budget_assignment_repository.get_active_by_group_id(session, group_id)
        for assignment in assignments:
            await self.delete_project_budget(session, budget_id=assignment.budget_id, actor=actor)

        await project_budget_group_repository.soft_delete(session, group_id)
        logger.info(
            f"budget_event=project_budget_group_delete_completed component=project_budget_service "
            f"project_name={group.project_name!r} group_id={group_id!r} "
            f"category_count={len(assignments)} actor_id={actor.id!r}"
        )
        await activity_event_repository.async_insert(
            ActivityEventCreate(
                domain=ActivityDomain.BUDGET_MANAGEMENT,
                event_type=BudgetManagementEvent.PROJECT_BUDGET_GROUP_DELETED,
                entity_type=ActivityEntityType.PROJECT_BUDGET_GROUP,
                entity_id=group_id,
                entity_label=group.name,
                actor_id=actor.id,
                project_name=group.project_name,
                actor_email=actor.email,
                actor_display_name=actor.name or None,
                attributes={
                    "project_name": group.project_name,
                    "name": group.name,
                    "budget_duration": group.budget_duration,
                    "category_count": len(assignments),
                    "deleted_budget_ids": sorted(assignment.budget_id for assignment in assignments),
                },
            ),
            session,
        )

    async def reset_project_budget_group(
        self,
        session: AsyncSession,
        group_id: str,
        actor: User,
    ) -> ProjectBudgetGroupFullResult:
        """Reset all category budgets in a group."""
        group = await project_budget_group_repository.get_by_id(session, group_id)
        if group is None or group.deleted_at is not None:
            raise ExtendedHTTPException(code=404, message=f"Project budget group not found: {group_id}")

        assignments = await project_budget_assignment_repository.get_active_by_group_id(session, group_id)
        for assignment in assignments:
            await self.reset_project_budget(session, budget_id=assignment.budget_id, actor=actor)

        logger.info(
            f"budget_event=project_budget_group_reset_completed component=project_budget_service "
            f"project_name={group.project_name!r} group_id={group_id!r} "
            f"category_count={len(assignments)} actor_id={actor.id!r}"
        )
        await activity_event_repository.async_insert(
            ActivityEventCreate(
                domain=ActivityDomain.BUDGET_MANAGEMENT,
                event_type=BudgetManagementEvent.PROJECT_BUDGET_GROUP_RESET,
                entity_type=ActivityEntityType.PROJECT_BUDGET_GROUP,
                entity_id=group_id,
                entity_label=group.name,
                actor_id=actor.id,
                attributes={
                    "project_name": group.project_name,
                    "category_count": len(assignments),
                },
                project_name=group.project_name,
                actor_email=actor.email,
                actor_display_name=actor.name or None,
            ),
            session,
        )
        return await self._load_group_full_result(session, group)

    async def rebalance_project_budget_group(
        self,
        session: AsyncSession,
        group_id: str,
        actor: User,
    ) -> ProjectBudgetGroupFullResult:
        """Rebalance member allocations for all category budgets in a group."""
        group = await project_budget_group_repository.get_by_id(session, group_id)
        if group is None or group.deleted_at is not None:
            raise ExtendedHTTPException(code=404, message=f"Project budget group not found: {group_id}")

        assignments = await project_budget_assignment_repository.get_active_by_group_id(session, group_id)
        for assignment in assignments:
            await self.rebalance_project_budget(session, budget_id=assignment.budget_id, actor=actor)

        logger.info(
            f"budget_event=project_budget_group_rebalance_completed component=project_budget_service "
            f"project_name={group.project_name!r} group_id={group_id!r} "
            f"category_count={len(assignments)} actor_id={actor.id!r}"
        )
        await activity_event_repository.async_insert(
            ActivityEventCreate(
                domain=ActivityDomain.BUDGET_MANAGEMENT,
                event_type=BudgetManagementEvent.PROJECT_BUDGET_GROUP_REBALANCED,
                entity_type=ActivityEntityType.PROJECT_BUDGET_GROUP,
                entity_id=group_id,
                entity_label=group.name,
                actor_id=actor.id,
                attributes={
                    "project_name": group.project_name,
                    "category_count": len(assignments),
                },
                project_name=group.project_name,
                actor_email=actor.email,
                actor_display_name=actor.name or None,
            ),
            session,
        )
        return await self._load_group_full_result(session, group)


class _SimpleUpdateRequest:
    """Minimal shim so group-level update can call update_project_budget."""

    def __init__(
        self,
        max_budget: float | None = None,
        soft_budget: float | None = None,
        budget_duration: str | None = None,
    ) -> None:
        self.name = None
        self.description = None
        self.max_budget = max_budget
        self.soft_budget = soft_budget
        self.budget_duration = budget_duration
        self.models = None


project_budget_service = ProjectBudgetService()
