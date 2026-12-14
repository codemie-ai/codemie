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
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.project_budget import BulkMemberOverrideClearItem
from codemie.service.budget.budget_enums import AllocationMode, SyncStatus
from codemie.service.budget import project_budget_service
from codemie.service.budget.bulk_member_override import BulkMemberOverrideClearRunner
from codemie.service.budget.project_budget_service import ProjectBudgetService
from codemie.service.budget.provider import BudgetProviderMemberState
from codemie.service.settings.settings import SettingsService

SERVICE_MODULE = "codemie.service.budget.project_budget_service"


@pytest.fixture(autouse=True)
def enforce_member_spend_limits():
    with patch.object(SettingsService, "get_enforce_member_spend_limits", return_value=True):
        yield


def _budget():
    return SimpleNamespace(
        budget_id="b-1",
        name="b-1-name",
        budget_type="project",
        budget_category="cli",
        budget_duration="30d",
        budget_reset_at=None,
        max_budget=100.0,
        soft_budget=50.0,
        created_by="creator",
    )


def _member(user_id, override_budget_id=None):
    return SimpleNamespace(
        id=f"alloc-{user_id}",
        user_id=user_id,
        project_name="proj-a",
        budget_category="cli",
        allocation_mode=AllocationMode.EQUAL.value,
        allocated_max_budget=0.0,
        allocated_soft_budget=0.0,
        effective_budget_id="b-1:shared",
        shared_budget_id="b-1:shared",
        override_budget_id=override_budget_id,
        provider_metadata={},
    )


def _member_state():
    return BudgetProviderMemberState(
        provider="litellm",
        provider_member_ref="ref",
        provider_budget_id="pb",
        sync_status=SyncStatus.OK,
    )


@contextmanager
def _rebalance_harness(sync_outcomes):
    service = ProjectBudgetService()
    members = [_member("u-a"), _member("u-b")]
    provider = SimpleNamespace(sync_member_allocations=AsyncMock(return_value=sync_outcomes))
    assignment = SimpleNamespace(project_name="proj-a", budget_category="cli")
    with (
        patch.object(service, "get_project_budget", new=AsyncMock(return_value=(_budget(), assignment, members))),
        patch(f"{SERVICE_MODULE}.get_active_provider", return_value=provider),
        patch(
            f"{SERVICE_MODULE}.project_member_budget_assignment_repository.get_active_by_budget_id",
            new=AsyncMock(return_value=members),
        ),
        patch(
            f"{SERVICE_MODULE}.project_member_budget_assignment_repository.update_allocation",
            new=AsyncMock(
                side_effect=lambda session, allocation_id, **_: next(m for m in members if m.id == allocation_id)
            ),
        ),
        patch(
            f"{SERVICE_MODULE}.project_member_budget_assignment_repository.update_provider_metadata", new=AsyncMock()
        ),
        patch(
            f"{SERVICE_MODULE}.project_budget_assignment_repository.get_active_by_budget_id",
            new=AsyncMock(return_value=None),
        ),
        patch.object(service, "_persist_child_budget_provider_state", new=AsyncMock()),
        patch.object(service, "_invalidate_resolution_cache_for_project"),
        patch(f"{SERVICE_MODULE}.activity_event_repository.async_insert", new=AsyncMock()),
    ):
        yield service


@contextmanager
def _write_harness():
    service = ProjectBudgetService()
    allocation = _member("u-a", override_budget_id="b-1:user:u-a")
    cleared = _member("u-a")
    with (
        patch(
            f"{SERVICE_MODULE}.project_member_budget_assignment_repository.clear_member_override",
            new=AsyncMock(return_value=allocation),
        ),
        patch(f"{SERVICE_MODULE}.budget_repository.get_by_id", new=AsyncMock(return_value=None)),
        patch(f"{SERVICE_MODULE}.budget_repository.detach_budget", new=AsyncMock()) as detach,
        patch(
            f"{SERVICE_MODULE}.project_member_budget_assignment_repository.update_member_budget_routing",
            new=AsyncMock(return_value=cleared),
        ) as routing,
        patch.object(
            service,
            "get_project_budget",
            new=AsyncMock(return_value=(_budget(), SimpleNamespace(project_name="proj-a"), [])),
        ) as get_project_budget,
        patch.object(
            service, "_ensure_shared_child_budget", new=AsyncMock(return_value=SimpleNamespace(budget_id="b-1:shared"))
        ) as ensure_shared,
        patch(f"{SERVICE_MODULE}.get_active_provider", new=MagicMock()) as get_provider,
    ):
        yield SimpleNamespace(
            service=service,
            cleared=cleared,
            detach=detach,
            routing=routing,
            get_project_budget=get_project_budget,
            ensure_shared=ensure_shared,
            get_provider=get_provider,
        )


class TestWriteClearedOverride:
    @pytest.mark.asyncio
    async def test_write_cleared_override_reuses_shared(self):
        shared = project_budget_service.SharedChildForClear(
            budget=_budget(),
            assignment=None,
            shared_budget=SimpleNamespace(budget_id="b-1:shared-given"),
            correct_max=12.0,
            correct_soft=6.0,
        )
        with _write_harness() as h:
            result = await h.service._write_cleared_override(
                AsyncMock(), budget_id="b-1", user_id="u-a", actor_id="actor-1", shared=shared
            )

        h.get_project_budget.assert_not_awaited()
        h.ensure_shared.assert_not_awaited()
        assert result.shared is shared
        assert h.routing.await_args.kwargs["effective_budget_id"] == "b-1:shared-given"

    @pytest.mark.asyncio
    async def test_write_cleared_override_makes_no_provider_call(self):
        with _write_harness() as h:
            result = await h.service._write_cleared_override(
                AsyncMock(), budget_id="b-1", user_id="u-a", actor_id="actor-1"
            )

        h.get_provider.assert_not_called()
        h.detach.assert_awaited_once()
        assert result.allocation is h.cleared
        assert result.previous_override_budget_id == "b-1:user:u-a"
        assert result.shared.shared_budget.budget_id == "b-1:shared"


RUNNER_MODULE = "codemie.service.budget.bulk_member_override"
ACTOR = SimpleNamespace(id="actor-1", email="actor-1@example.com", name=None)


def _clear_item(budget_id, user_id):
    return BulkMemberOverrideClearItem(budget_id=budget_id, user_id=user_id)


def _project_budget(budget_id):
    return SimpleNamespace(budget_id=budget_id, name=f"{budget_id}-name")


@contextmanager
def _clear_harness(loaded, override_ids=None):
    service = ProjectBudgetService()
    session = AsyncMock()
    calls = []
    override_ids = override_ids or {}

    async def _get_project_budget(session_arg, budget_id):
        value = loaded[budget_id]
        if isinstance(value, Exception):
            raise value
        return value

    async def _write(session_arg, *, budget_id, user_id, actor_id, shared=None):
        calls.append(("write", budget_id, user_id))
        return project_budget_service.ClearedOverride(
            allocation=SimpleNamespace(user_id=user_id),
            shared=shared or SimpleNamespace(budget_id=budget_id, made_by=user_id),
            previous_override_budget_id=override_ids.get(user_id, f"ovr-{user_id}"),
        )

    async def _record(session_arg, *, budget_id, user_id, shared, actor):
        calls.append(("record", budget_id, user_id))

    async def _rebalance(session_arg, budget_id, actor):
        calls.append(("rebalance", budget_id))

    async def _delete(*, override_budget_id):
        calls.append(("delete", override_budget_id))

    async def _flush():
        calls.append(("flush",))

    session.flush = AsyncMock(side_effect=_flush)
    write = AsyncMock(side_effect=_write)
    record = AsyncMock(side_effect=_record)
    rebalance = AsyncMock(side_effect=_rebalance)
    provider = SimpleNamespace(
        delete_override_budget=AsyncMock(side_effect=_delete),
        sync_member_allocation=AsyncMock(),
        sync_member_allocations=AsyncMock(),
    )
    with (
        patch.object(service, "get_project_budget", new=AsyncMock(side_effect=_get_project_budget)),
        patch.object(service, "_write_cleared_override", new=write),
        patch.object(service, "_record_cleared_override", new=record),
        patch.object(service, "rebalance_project_budget", new=rebalance),
        patch(f"{RUNNER_MODULE}.get_active_provider", return_value=provider),
    ):
        yield SimpleNamespace(
            service=service,
            session=session,
            calls=calls,
            write=write,
            record=record,
            rebalance=rebalance,
            provider=provider,
        )


def _two_budgets():
    assignment = SimpleNamespace(project_name="proj-a")
    return {
        "b-1": (_project_budget("b-1"), assignment, [_member("u-a"), _member("u-b")]),
        "b-2": (_project_budget("b-2"), assignment, [_member("u-c")]),
    }


class TestBulkMemberOverrideClearRunner:
    @pytest.mark.asyncio
    async def test_one_rebalance_per_budget_no_member_sync(self):
        items = [_clear_item("b-1", "u-a"), _clear_item("b-2", "u-c"), _clear_item("b-1", "u-b")]
        with _clear_harness(_two_budgets()) as h:
            results, override_ids = await h.service.bulk_clear_member_overrides(
                h.session, list(enumerate(items)), ACTOR
            )

        assert [results[i].status for i in range(3)] == ["ok", "ok", "ok"]
        assert [call.args[1] for call in h.rebalance.await_args_list] == ["b-1", "b-2"]
        h.provider.sync_member_allocation.assert_not_awaited()
        h.provider.sync_member_allocations.assert_not_awaited()
        writes = {call.kwargs["user_id"]: call.kwargs for call in h.write.await_args_list}
        assert writes["u-a"]["shared"] is None
        assert writes["u-c"]["shared"] is None
        assert writes["u-b"]["shared"].made_by == "u-a"
        assert override_ids == ["ovr-u-a", "ovr-u-c", "ovr-u-b"]

    @pytest.mark.asyncio
    async def test_unknown_budget_items_fail_404_others_ok(self):
        loaded = _two_budgets()
        loaded["b-3"] = ExtendedHTTPException(code=404, message="Project budget not found: b-3")
        items = [_clear_item("b-3", "u-x"), _clear_item("b-1", "u-a"), _clear_item("b-3", "u-y")]
        with _clear_harness(loaded) as h:
            results, override_ids = await h.service.bulk_clear_member_overrides(
                h.session, list(enumerate(items)), ACTOR
            )

        assert [results[i].status for i in range(3)] == ["failed", "ok", "failed"]
        assert results[0].code == 404
        assert results[0].message == "Project budget not found: b-3"
        assert [results[0].budget_id, results[0].user_id] == ["b-3", "u-x"]
        assert [call.args[1] for call in h.rebalance.await_args_list] == ["b-1"]

    @pytest.mark.asyncio
    async def test_non_member_fails_404(self):
        items = [_clear_item("b-1", "u-a"), _clear_item("b-1", "u-z")]
        with _clear_harness(_two_budgets()) as h:
            results, override_ids = await h.service.bulk_clear_member_overrides(
                h.session, list(enumerate(items)), ACTOR
            )

        assert results[0].status == "ok"
        assert results[1].status == "failed"
        assert results[1].code == 404
        assert results[1].message == "Member allocation not found for user 'u-z'"
        assert [call.kwargs["user_id"] for call in h.write.await_args_list] == ["u-a"]

    @pytest.mark.asyncio
    async def test_returns_only_members_with_override_budget(self):
        items = [_clear_item("b-1", "u-a"), _clear_item("b-1", "u-b")]
        with _clear_harness(_two_budgets(), override_ids={"u-b": None}) as h:
            results, override_ids = await h.service.bulk_clear_member_overrides(
                h.session, list(enumerate(items)), ACTOR
            )

        assert [results[0].status, results[1].status] == ["ok", "ok"]
        assert override_ids == ["ovr-u-a"]

    @pytest.mark.asyncio
    async def test_duplicate_pair_second_ok_without_write_or_event(self):
        items = [_clear_item("b-1", "u-a"), _clear_item("b-1", "u-a")]
        with _clear_harness(_two_budgets()) as h:
            results, override_ids = await h.service.bulk_clear_member_overrides(
                h.session, list(enumerate(items)), ACTOR
            )

        assert [results[0].status, results[1].status] == ["ok", "ok"]
        h.write.assert_awaited_once()
        h.record.assert_awaited_once()
        assert override_ids == ["ovr-u-a"]

    @pytest.mark.asyncio
    async def test_run_deletes_no_override_budget(self):
        items = [_clear_item("b-1", "u-a"), _clear_item("b-2", "u-c")]
        with _clear_harness(_two_budgets()) as h:
            _results, override_ids = await h.service.bulk_clear_member_overrides(
                h.session, list(enumerate(items)), ACTOR
            )

        h.provider.delete_override_budget.assert_not_awaited()
        assert override_ids == ["ovr-u-a", "ovr-u-c"]
        kinds = [call[0] for call in h.calls]
        assert kinds == ["write", "write", "flush", "rebalance", "rebalance", "record", "record"]

    @pytest.mark.asyncio
    async def test_sync_failed_member_reported_ok_and_override_budget_returned(self):
        items = [_clear_item("b-1", "u-a"), _clear_item("b-1", "u-b")]
        with _rebalance_harness([_member_state(), Exception("boom")]) as service:
            write = AsyncMock(
                side_effect=lambda session_arg, *, budget_id, user_id, actor_id, shared=None: (
                    project_budget_service.ClearedOverride(
                        allocation=SimpleNamespace(user_id=user_id),
                        shared=shared or SimpleNamespace(budget_id=budget_id),
                        previous_override_budget_id=f"ovr-{user_id}",
                    )
                )
            )
            provider = SimpleNamespace(delete_override_budget=AsyncMock())
            with (
                patch.object(service, "_write_cleared_override", new=write),
                patch.object(service, "_record_cleared_override", new=AsyncMock()),
                patch(f"{RUNNER_MODULE}.get_active_provider", return_value=provider),
            ):
                results, override_ids = await service.bulk_clear_member_overrides(
                    AsyncMock(), list(enumerate(items)), ACTOR
                )

        assert [(results[i].status, results[i].code) for i in range(2)] == [("ok", None), ("ok", None)]
        assert override_ids == ["ovr-u-a", "ovr-u-b"]
        provider.delete_override_budget.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_results_keyed_by_input_index(self):
        items = [_clear_item("b-2", "u-c"), _clear_item("b-1", "u-z"), _clear_item("b-1", "u-a")]
        indexed = [(7, items[0]), (3, items[1]), (5, items[2])]
        with _clear_harness(_two_budgets()) as h:
            results, override_ids = await h.service.bulk_clear_member_overrides(h.session, indexed, ACTOR)

        assert set(results) == {3, 5, 7}
        assert (results[7].user_id, results[7].status) == ("u-c", "ok")
        assert (results[3].user_id, results[3].status) == ("u-z", "failed")
        assert (results[5].user_id, results[5].status) == ("u-a", "ok")


class TestDeleteOverrideBudgets:
    @pytest.mark.asyncio
    async def test_caps_concurrent_deletes_at_sync_workers(self):
        running = 0
        peak = 0
        deleted = []

        async def _delete(*, override_budget_id):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0)
            deleted.append(override_budget_id)
            running -= 1

        provider = SimpleNamespace(delete_override_budget=_delete)
        ids = [f"b-1:user:u-{n}" for n in range(5)]
        with (
            patch(f"{RUNNER_MODULE}.get_active_provider", return_value=provider),
            patch.object(config, "LITELLM_PROJECT_MEMBER_SYNC_WORKERS", 2),
        ):
            await BulkMemberOverrideClearRunner.delete_override_budgets(ids)

        assert peak == 2
        assert sorted(deleted) == sorted(ids)

    @pytest.mark.asyncio
    async def test_failed_delete_is_logged_and_others_still_deleted(self):
        deleted = []

        async def _delete(*, override_budget_id):
            if override_budget_id == "b-1:user:u-1":
                raise RuntimeError("provider down")
            await asyncio.sleep(0)
            deleted.append(override_budget_id)

        provider = SimpleNamespace(provider_name="litellm", delete_override_budget=_delete)
        ids = ["b-1:user:u-0", "b-1:user:u-1", "b-1:user:u-2"]
        with (
            patch(f"{RUNNER_MODULE}.get_active_provider", return_value=provider),
            patch(f"{RUNNER_MODULE}.logger") as logger,
        ):
            await BulkMemberOverrideClearRunner.delete_override_budgets(ids)

        assert sorted(deleted) == ["b-1:user:u-0", "b-1:user:u-2"]
        logger.warning.assert_called_once_with(
            "budget_event=bulk_override_budget_delete_failed component=bulk_member_override "
            "provider='litellm' override_budget_id='b-1:user:u-1' error=RuntimeError"
        )

    @pytest.mark.asyncio
    async def test_provider_lookup_failure_is_logged_not_raised(self):
        with (
            patch(f"{RUNNER_MODULE}.get_active_provider", side_effect=RuntimeError("no provider")),
            patch(f"{RUNNER_MODULE}.logger") as logger,
        ):
            await BulkMemberOverrideClearRunner.delete_override_budgets(["b-1:user:u-0"])

        logger.warning.assert_called_once_with(
            "budget_event=bulk_override_budget_delete_failed component=bulk_member_override "
            "provider='unknown' override_budget_ids=['b-1:user:u-0'] error=RuntimeError"
        )
