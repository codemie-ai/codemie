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
import gc
import threading
import time
from contextlib import ExitStack, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.core import event_loop
from codemie.core.event_loop import get_main_event_loop, set_main_event_loop
from codemie.core.thread_context import ContextThread
from codemie.enterprise.litellm.budget_provider_adapter import LiteLLMBudgetEnforcementProvider
from codemie.enterprise.litellm.project_member_runtime_sync import (
    RUNTIME_SYNC_TIMEOUT_SECONDS,
    _ensure_project_member_runtime_ready_once,
    ensure_project_member_runtime_ready,
    ensure_project_member_runtime_ready_sync,
    resync_project_member_allocations,
)
from codemie.repository.project_budget_repository import MemberAllocationColumnUpdates
from codemie.service.budget.budget_enums import BudgetScope, SyncStatus
from codemie.service.budget.budget_models import ProjectMemberBudgetAssignment, build_shared_project_budget_id
from codemie.service.budget.budget_resolution_service import (
    ResolvedBudgetContext,
    _resolution_cache,
    clear_budget_resolution_cache,
)
from codemie.service.budget import member_sync_inflight
from codemie.service.budget.project_budget_service import project_budget_service
from codemie.service.budget.provider import BudgetProviderMemberState
from tests.enterprise.litellm.runtime_sync_helpers import (
    ALLOCATION_ID,
    BRIDGE_MODULE,
    BUDGET_CATEGORY,
    BUDGET_ID,
    PROJECT_NAME,
    RUNTIME_SYNC_MODULE,
    USER_EMAIL,
    USER_ID,
    SessionTracker,
    member_kwargs,
    orm_budget,
    project_context,
)


@pytest.fixture(autouse=True)
def clear_runtime_cache():
    clear_budget_resolution_cache()
    yield
    clear_budget_resolution_cache()


@pytest.fixture(autouse=True)
def mock_recompute_equal_shares():
    """Keep enforcement toggle tests off the DB-backed equal-share recompute."""
    with patch(
        "codemie.service.budget.project_budget_service.project_budget_service.recompute_equal_shares",
        new=AsyncMock(),
    ) as mock_recompute:
        yield mock_recompute


@asynccontextmanager
async def _mock_session_ctx(session):
    yield session


@pytest.mark.asyncio
async def test_syncs_member_allocation_and_persists_runtime_metadata():
    session = AsyncMock()
    resolved = project_context(member_provider_metadata={})
    allocation = SimpleNamespace(id=ALLOCATION_ID, allocated_max_budget=50.0)
    budget = SimpleNamespace(
        budget_id=BUDGET_ID, budget_duration="30d", budget_reset_at="2026-04-22T10:00:00Z", max_budget=100.0
    )
    provider_state = BudgetProviderMemberState(
        provider="litellm",
        provider_member_ref="member-ref-1",
        provider_budget_id="member-budget-1",
        budget_reset_at="2026-04-22T10:00:00Z",
        sync_status=SyncStatus.OK,
        metadata={"team_id": "team-1"},
    )
    provider = SimpleNamespace(sync_member_allocation=AsyncMock(return_value=provider_state))
    cache_key = (PROJECT_NAME, BUDGET_CATEGORY.value, USER_ID)
    _resolution_cache[cache_key] = resolved

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            side_effect=lambda: _mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=True,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(return_value=allocation),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(return_value=budget),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.update_provider_metadata",
            new=AsyncMock(),
        ) as mock_update_provider_metadata,
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
            return_value=provider,
        ),
    ):
        await ensure_project_member_runtime_ready(
            user_id=USER_ID,
            username=USER_EMAIL,
            project_name=PROJECT_NAME,
            budget_category=BUDGET_CATEGORY,
        )

    provider.sync_member_allocation.assert_awaited_once_with(
        allocation=allocation, budget=budget, effective_max_budget=50.0
    )
    mock_update_provider_metadata.assert_awaited_once()
    update_call = mock_update_provider_metadata.await_args.kwargs
    assert update_call["allocation_id"] == ALLOCATION_ID
    assert update_call["sync_status"] == SyncStatus.OK
    assert update_call["columns"].budget_reset_at == "2026-04-22T10:00:00Z"
    persisted_metadata = update_call["provider_metadata"]
    assert persisted_metadata["provider"] == "litellm"
    assert persisted_metadata["sync_status"] == SyncStatus.OK
    assert persisted_metadata["raw"]["team_id"] == "team-1"
    assert persisted_metadata["raw"]["provider_member_ref"] == "member-ref-1"
    assert persisted_metadata["raw"]["provider_budget_id"] == "member-budget-1"
    assert "last_synced_at" in persisted_metadata
    assert cache_key not in _resolution_cache
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_skips_sync_when_member_provider_ref_already_exists():
    session = AsyncMock()
    resolved = project_context(
        member_provider_metadata={
            "provider_member_ref": "existing-ref",
            "provider_budget_id": "member-budget-1",
            "enforce_limit": True,
        }
    )

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            return_value=_mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=True,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(),
        ) as mock_get_allocation,
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
        ) as mock_get_active_provider,
    ):
        await ensure_project_member_runtime_ready(
            user_id=USER_ID,
            username=USER_EMAIL,
            project_name=PROJECT_NAME,
            budget_category=BUDGET_CATEGORY,
        )

    mock_get_allocation.assert_not_called()
    mock_get_active_provider.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_skips_sync_when_member_provider_ref_exists_in_raw_metadata():
    session = AsyncMock()
    resolved = project_context(
        member_provider_metadata={
            "raw": {
                "provider_member_ref": "existing-ref",
                "provider_budget_id": "member-budget-1",
                "enforce_limit": True,
            }
        }
    )

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            return_value=_mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=True,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(),
        ) as mock_get_allocation,
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
        ) as mock_get_active_provider,
    ):
        await ensure_project_member_runtime_ready(
            user_id=USER_ID,
            username=USER_EMAIL,
            project_name=PROJECT_NAME,
            budget_category=BUDGET_CATEGORY,
        )

    mock_get_allocation.assert_not_called()
    mock_get_active_provider.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_resyncs_when_provider_member_ref_exists_but_budget_id_is_missing():
    session = AsyncMock()
    resolved = project_context(member_provider_metadata={"provider_member_ref": "existing-ref"})
    allocation = SimpleNamespace(id=ALLOCATION_ID, allocated_max_budget=50.0)
    budget = SimpleNamespace(
        budget_id=BUDGET_ID, budget_duration="30d", budget_reset_at="2026-04-22T10:00:00Z", max_budget=100.0
    )
    provider_state = BudgetProviderMemberState(
        provider="litellm",
        provider_member_ref="existing-ref",
        provider_budget_id="member-budget-1",
        budget_reset_at="2026-04-22T10:00:00Z",
        sync_status=SyncStatus.OK,
        metadata={},
    )
    provider = SimpleNamespace(sync_member_allocation=AsyncMock(return_value=provider_state))

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            side_effect=lambda: _mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=True,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(return_value=allocation),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(return_value=budget),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.update_provider_metadata",
            new=AsyncMock(),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
            return_value=provider,
        ),
    ):
        await ensure_project_member_runtime_ready(
            user_id=USER_ID,
            username=USER_EMAIL,
            project_name=PROJECT_NAME,
            budget_category=BUDGET_CATEGORY,
        )

    provider.sync_member_allocation.assert_awaited_once_with(
        allocation=allocation, budget=budget, effective_max_budget=50.0
    )


@pytest.mark.asyncio
async def test_skips_sync_when_resolved_scope_is_not_project():
    session = AsyncMock()
    resolved = ResolvedBudgetContext(
        scope=BudgetScope.GLOBAL,
        project_name=None,
        budget_category=BUDGET_CATEGORY,
        budget_id=None,
    )

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            return_value=_mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=True,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
        ) as mock_get_active_provider,
    ):
        await ensure_project_member_runtime_ready(
            user_id=USER_ID,
            username=USER_EMAIL,
            project_name=PROJECT_NAME,
            budget_category=BUDGET_CATEGORY,
        )

    mock_get_active_provider.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_raises_runtime_error_when_allocation_is_missing():
    session = AsyncMock()
    resolved = project_context(member_provider_metadata={})

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            return_value=_mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=True,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(),
        ) as mock_budget_get,
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
        ) as mock_get_active_provider,
    ):
        with pytest.raises(RuntimeError, match="allocation missing"):
            await ensure_project_member_runtime_ready(
                user_id=USER_ID,
                username=USER_EMAIL,
                project_name=PROJECT_NAME,
                budget_category=BUDGET_CATEGORY,
            )

    mock_budget_get.assert_not_called()
    mock_get_active_provider.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_raises_runtime_error_when_resolved_budget_id_is_missing():
    session = AsyncMock()
    resolved = project_context(member_provider_metadata={}, budget_id=None)
    allocation = SimpleNamespace(id=ALLOCATION_ID)

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            return_value=_mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=True,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(return_value=allocation),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(),
        ) as mock_budget_get,
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
        ) as mock_get_active_provider,
    ):
        with pytest.raises(RuntimeError, match="missing budget_id"):
            await ensure_project_member_runtime_ready(
                user_id=USER_ID,
                username=USER_EMAIL,
                project_name=PROJECT_NAME,
                budget_category=BUDGET_CATEGORY,
            )

    mock_budget_get.assert_not_called()
    mock_get_active_provider.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_raises_runtime_error_when_budget_is_missing():
    session = AsyncMock()
    resolved = project_context(member_provider_metadata={})
    allocation = SimpleNamespace(id=ALLOCATION_ID)

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            return_value=_mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=True,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(return_value=allocation),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
        ) as mock_get_active_provider,
    ):
        with pytest.raises(RuntimeError, match="Budget not found"):
            await ensure_project_member_runtime_ready(
                user_id=USER_ID,
                username=USER_EMAIL,
                project_name=PROJECT_NAME,
                budget_category=BUDGET_CATEGORY,
            )

    mock_get_active_provider.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_raises_runtime_error_when_provider_sync_raises():
    session = AsyncMock()
    resolved = project_context(member_provider_metadata={})
    allocation = SimpleNamespace(id=ALLOCATION_ID, allocated_max_budget=50.0)
    budget = SimpleNamespace(budget_id=BUDGET_ID, max_budget=100.0)
    provider = SimpleNamespace(sync_member_allocation=AsyncMock(side_effect=RuntimeError("provider boom")))

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            return_value=_mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=True,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(return_value=allocation),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(return_value=budget),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.update_provider_metadata",
            new=AsyncMock(),
        ) as mock_update_provider_metadata,
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
            return_value=provider,
        ),
    ):
        with pytest.raises(RuntimeError, match="provider boom"):
            await ensure_project_member_runtime_ready(
                user_id=USER_ID,
                username=USER_EMAIL,
                project_name=PROJECT_NAME,
                budget_category=BUDGET_CATEGORY,
            )

    mock_update_provider_metadata.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_raises_runtime_error_when_provider_sync_status_is_not_ok_or_noop():
    session = AsyncMock()
    resolved = project_context(member_provider_metadata={})
    allocation = SimpleNamespace(id=ALLOCATION_ID, allocated_max_budget=50.0)
    budget = SimpleNamespace(budget_id=BUDGET_ID, max_budget=100.0)
    provider_state = BudgetProviderMemberState(
        provider="litellm",
        provider_member_ref="member-ref-1",
        sync_status=SyncStatus.FAILED,
        metadata={},
    )
    provider = SimpleNamespace(sync_member_allocation=AsyncMock(return_value=provider_state))

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            return_value=_mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=True,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(return_value=allocation),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(return_value=budget),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.update_provider_metadata",
            new=AsyncMock(),
        ) as mock_update_provider_metadata,
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
            return_value=provider,
        ),
    ):
        with pytest.raises(RuntimeError, match="unexpected sync_status"):
            await ensure_project_member_runtime_ready(
                user_id=USER_ID,
                username=USER_EMAIL,
                project_name=PROJECT_NAME,
                budget_category=BUDGET_CATEGORY,
            )

    mock_update_provider_metadata.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_runtime_sync_proceeds_when_enforcement_disabled():
    """With enforcement OFF, sync should still run for tracking."""
    session = AsyncMock()
    resolved = project_context(member_provider_metadata={})
    allocation = SimpleNamespace(id=ALLOCATION_ID, allocated_max_budget=50.0)
    budget = SimpleNamespace(
        budget_id=BUDGET_ID, budget_duration="30d", budget_reset_at="2026-04-22T10:00:00Z", max_budget=100.0
    )
    provider_state = BudgetProviderMemberState(
        provider="litellm",
        provider_member_ref="member-ref-1",
        provider_budget_id="member-budget-1",
        budget_reset_at="2026-04-22T10:00:00Z",
        sync_status=SyncStatus.OK,
        metadata={},
    )
    provider = SimpleNamespace(sync_member_allocation=AsyncMock(return_value=provider_state))

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            side_effect=lambda: _mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=False,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(return_value=allocation),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(return_value=budget),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.update_provider_metadata",
            new=AsyncMock(),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
            return_value=provider,
        ),
    ):
        await ensure_project_member_runtime_ready(
            user_id=USER_ID,
            username=USER_EMAIL,
            project_name=PROJECT_NAME,
            budget_category=BUDGET_CATEGORY,
        )

    provider.sync_member_allocation.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_sync_passes_full_project_budget_when_enforcement_disabled():
    """With enforcement OFF, effective_max_budget should equal budget.max_budget."""
    session = AsyncMock()
    resolved = project_context(member_provider_metadata={})
    allocation = SimpleNamespace(id=ALLOCATION_ID, allocated_max_budget=50.0)
    budget = SimpleNamespace(
        budget_id=BUDGET_ID, budget_duration="30d", budget_reset_at="2026-04-22T10:00:00Z", max_budget=200.0
    )
    provider_state = BudgetProviderMemberState(
        provider="litellm",
        provider_member_ref="member-ref-1",
        provider_budget_id="member-budget-1",
        budget_reset_at="2026-04-22T10:00:00Z",
        sync_status=SyncStatus.OK,
        metadata={},
    )
    provider = SimpleNamespace(sync_member_allocation=AsyncMock(return_value=provider_state))

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            side_effect=lambda: _mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=False,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(return_value=allocation),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(return_value=budget),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.update_provider_metadata",
            new=AsyncMock(),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
            return_value=provider,
        ),
    ):
        await ensure_project_member_runtime_ready(
            user_id=USER_ID,
            username=USER_EMAIL,
            project_name=PROJECT_NAME,
            budget_category=BUDGET_CATEGORY,
        )

    provider.sync_member_allocation.assert_awaited_once_with(
        allocation=allocation, budget=budget, effective_max_budget=200.0
    )


# ---------------------------------------------------------------------------
# No DB session is held across the provider call
# ---------------------------------------------------------------------------


def _orm_allocation() -> ProjectMemberBudgetAssignment:
    return ProjectMemberBudgetAssignment(
        id=ALLOCATION_ID,
        project_name=PROJECT_NAME,
        budget_category=BUDGET_CATEGORY.value,
        project_budget_id=BUDGET_ID,
        user_id=USER_ID,
        allocation_mode="equal",
        allocated_soft_budget=40.0,
        allocated_max_budget=50.0,
    )


def _provider_without_open_sessions(tracker: SessionTracker, service: MagicMock) -> tuple[SimpleNamespace, list]:
    """Wrap the real LiteLLM adapter so it reads every allocation/budget attribute it needs, recording open sessions."""
    adapter = LiteLLMBudgetEnforcementProvider(service=service)
    open_at_call: list[int] = []

    async def sync_member_allocation(**kwargs):
        open_at_call.append(tracker.open)
        return await adapter.sync_member_allocation(**kwargs)

    return SimpleNamespace(sync_member_allocation=sync_member_allocation), open_at_call


def _session_split_patches(tracker: SessionTracker, resolved, allocation, budget, provider) -> list:
    return [
        patch(f"{RUNTIME_SYNC_MODULE}.get_async_session", new=tracker),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=True,
        ),
        patch(f"{RUNTIME_SYNC_MODULE}.budget_resolution_service.resolve", new=AsyncMock(return_value=resolved)),
        patch(
            f"{RUNTIME_SYNC_MODULE}.project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(return_value=allocation),
        ),
        patch(f"{RUNTIME_SYNC_MODULE}.budget_repository.get_by_id", new=AsyncMock(return_value=budget)),
        patch(f"{RUNTIME_SYNC_MODULE}.get_active_provider", return_value=provider),
    ]


@pytest.mark.asyncio
async def test_runtime_sync_holds_no_session_across_the_provider_call():
    tracker = SessionTracker()
    resolved = project_context(member_provider_metadata={})
    allocation = _orm_allocation()
    budget = orm_budget()
    expected_budget_id = build_shared_project_budget_id(BUDGET_ID)
    service = MagicMock()
    service.sync_project_member_budget_assignment.return_value = SimpleNamespace(
        budget_id="member-budget-1",
        provider_member_ref="member-ref-1",
        budget_reset_at="2026-04-22T10:00:00Z",
        metadata={},
    )
    provider, open_at_call = _provider_without_open_sessions(tracker, service)
    cache_key = (PROJECT_NAME, BUDGET_CATEGORY.value, USER_ID)
    _resolution_cache[cache_key] = resolved

    with ExitStack() as stack:
        for item in _session_split_patches(tracker, resolved, allocation, budget, provider):
            stack.enter_context(item)
        mock_update = stack.enter_context(
            patch(
                f"{RUNTIME_SYNC_MODULE}.project_member_budget_assignment_repository.update_provider_metadata",
                new=AsyncMock(),
            )
        )
        await _ensure_project_member_runtime_ready_once(**member_kwargs())

    assert open_at_call == [0]
    service.sync_project_member_budget_assignment.assert_called_once_with(
        project_budget_id=BUDGET_ID,
        project_name=PROJECT_NAME,
        budget_category=BUDGET_CATEGORY.value,
        user_id=USER_ID,
        allocated_max_budget=50.0,
        allocated_soft_budget=40.0,
        budget_duration="30d",
        budget_reset_at="2026-04-22T10:00:00Z",
        effective_budget_id=expected_budget_id,
    )
    assert len(tracker.sessions) == 2
    read_session, write_session = tracker.sessions
    read_session.commit.assert_not_awaited()
    mock_update.assert_awaited_once()
    assert mock_update.await_args.args == (write_session,)
    update_call = mock_update.await_args.kwargs
    assert update_call["allocation_id"] == ALLOCATION_ID
    assert update_call["columns"] == MemberAllocationColumnUpdates(
        budget_reset_at="2026-04-22T10:00:00Z", effective_budget_id=expected_budget_id
    )
    assert update_call["sync_status"] == SyncStatus.OK
    assert update_call["provider_metadata"]["raw"]["provider_budget_id"] == "member-budget-1"
    write_session.commit.assert_awaited_once()
    assert cache_key not in _resolution_cache
    assert tracker.open == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_result", "error_match"),
    [
        (RuntimeError("provider boom"), "provider boom"),
        (None, "unexpected sync_status"),
    ],
)
async def test_runtime_sync_failure_after_session_split_writes_nothing(provider_result, error_match):
    tracker = SessionTracker()
    service = MagicMock()
    if isinstance(provider_result, Exception):
        service.sync_project_member_budget_assignment.side_effect = provider_result
    else:
        service.sync_project_member_budget_assignment.return_value = provider_result
    provider, open_at_call = _provider_without_open_sessions(tracker, service)

    with ExitStack() as stack:
        for item in _session_split_patches(
            tracker, project_context(member_provider_metadata={}), _orm_allocation(), orm_budget(), provider
        ):
            stack.enter_context(item)
        mock_update = stack.enter_context(
            patch(
                f"{RUNTIME_SYNC_MODULE}.project_member_budget_assignment_repository.update_provider_metadata",
                new=AsyncMock(),
            )
        )
        with pytest.raises(RuntimeError, match=error_match):
            await _ensure_project_member_runtime_ready_once(**member_kwargs())

    assert open_at_call == [0]
    assert len(tracker.sessions) == 1
    tracker.sessions[0].commit.assert_not_awaited()
    mock_update.assert_not_awaited()
    assert tracker.open == 0


def test_sync_wrapper_uses_asyncio_run_when_no_running_event_loop():
    with (
        patch(
            "codemie.enterprise.litellm.project_member_sync_bridge.asyncio.get_running_loop",
            side_effect=RuntimeError("no running loop"),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_sync_bridge.asyncio.run",
            return_value=None,
        ) as mock_run,
    ):
        ensure_project_member_runtime_ready_sync(
            user_id=USER_ID,
            username=USER_EMAIL,
            project_name=PROJECT_NAME,
            budget_category=BUDGET_CATEGORY,
        )

    mock_run.assert_called_once()
    scheduled_coro = mock_run.call_args.args[0]
    assert asyncio.iscoroutine(scheduled_coro)
    scheduled_coro.close()


def test_sync_wrapper_uses_helper_thread_when_loop_exists():
    mock_loop = MagicMock()

    with (
        patch(
            "codemie.enterprise.litellm.project_member_sync_bridge.asyncio.get_running_loop",
            return_value=mock_loop,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_sync_bridge.ContextThread",
        ) as mock_thread,
        patch(
            "codemie.enterprise.litellm.project_member_sync_bridge.asyncio.run",
            return_value=None,
        ) as mock_run,
    ):
        mock_thread.return_value.start.side_effect = lambda: mock_thread.call_args.kwargs["target"]()
        mock_thread.return_value.is_alive.return_value = False
        ensure_project_member_runtime_ready_sync(
            user_id=USER_ID,
            username=USER_EMAIL,
            project_name=PROJECT_NAME,
            budget_category=BUDGET_CATEGORY,
        )

    mock_thread.assert_called_once()
    mock_thread.return_value.start.assert_called_once()
    mock_thread.return_value.join.assert_called_once_with(timeout=RUNTIME_SYNC_TIMEOUT_SECONDS)
    mock_run.assert_called_once()
    scheduled_coro = mock_run.call_args.args[0]
    assert asyncio.iscoroutine(scheduled_coro)
    scheduled_coro.close()


def test_sync_wrapper_propagates_exception_from_helper_thread():
    mock_loop = MagicMock()

    with (
        patch(
            "codemie.enterprise.litellm.project_member_sync_bridge.asyncio.get_running_loop",
            return_value=mock_loop,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.ensure_project_member_runtime_ready",
            new=AsyncMock(side_effect=RuntimeError("thread boom")),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_sync_bridge.ContextThread",
        ) as mock_thread,
    ):
        mock_thread.return_value.start.side_effect = lambda: mock_thread.call_args.kwargs["target"]()
        mock_thread.return_value.is_alive.return_value = False
        with pytest.raises(RuntimeError, match="thread boom"):
            ensure_project_member_runtime_ready_sync(
                user_id=USER_ID,
                username=USER_EMAIL,
                project_name=PROJECT_NAME,
                budget_category=BUDGET_CATEGORY,
            )

    mock_thread.assert_called_once()
    mock_thread.return_value.start.assert_called_once()
    mock_thread.return_value.join.assert_called_once_with(timeout=RUNTIME_SYNC_TIMEOUT_SECONDS)


def test_runtime_sync_deadline_is_thirty_seconds():
    assert RUNTIME_SYNC_TIMEOUT_SECONDS == 30.0


@pytest.fixture
def restore_main_loop():
    previous_loop = get_main_event_loop()
    yield
    set_main_event_loop(previous_loop)


def _logged_events(mock_logger) -> list[str]:
    messages = [
        str(call.args[0])
        for method in ("info", "warning", "error")
        for call in getattr(mock_logger, method).call_args_list
    ]
    return [message for message in messages if "budget_event=runtime_member_sync_abandoned" in message]


@pytest.mark.asyncio
async def test_sync_wrapper_main_loop_timeout_raises_and_leaves_the_sync_running(restore_main_loop):
    loop = asyncio.get_running_loop()
    set_main_event_loop(loop)
    release = asyncio.Event()
    final_step_reached = asyncio.Event()

    async def blocked_sync(**_kwargs):
        await release.wait()
        # Stand-in for the provider metadata write that must still happen after the bridge gave up.
        final_step_reached.set()

    adopted_before = set(event_loop._background_futures)
    try:
        with (
            patch(f"{RUNTIME_SYNC_MODULE}.RUNTIME_SYNC_TIMEOUT_SECONDS", 0.2),
            patch(f"{RUNTIME_SYNC_MODULE}.ensure_project_member_runtime_ready", new=blocked_sync),
            patch(f"{BRIDGE_MODULE}.logger") as mock_logger,
        ):
            started = time.monotonic()
            with pytest.raises(RuntimeError) as exc_info:
                await asyncio.wait_for(
                    asyncio.to_thread(
                        ensure_project_member_runtime_ready_sync,
                        user_id=USER_ID,
                        username=USER_EMAIL,
                        project_name=PROJECT_NAME,
                        budget_category=BUDGET_CATEGORY,
                    ),
                    timeout=5,
                )
            elapsed = time.monotonic() - started

            message = str(exc_info.value)
            assert elapsed < 1.0
            assert PROJECT_NAME in message
            assert str(BUDGET_CATEGORY.value) in message
            assert USER_ID in message

            adopted = set(event_loop._background_futures) - adopted_before
            assert len(adopted) == 1
            abandoned_future = next(iter(adopted))
            assert not abandoned_future.cancelled()
            assert not abandoned_future.done()
            abandoned_logs = _logged_events(mock_logger)
            assert len(abandoned_logs) == 1
            assert "budget_event=runtime_member_sync_abandoned " in abandoned_logs[0]
            assert PROJECT_NAME in abandoned_logs[0] and USER_ID in abandoned_logs[0]

            release.set()
            await asyncio.wait_for(final_step_reached.wait(), timeout=1)
            for _ in range(50):
                if abandoned_future.done() and abandoned_future not in event_loop._background_futures:
                    break
                await asyncio.sleep(0.01)

            assert abandoned_future.done() and not abandoned_future.cancelled()
            assert abandoned_future not in event_loop._background_futures
            completed_logs = [
                log
                for log in _logged_events(mock_logger)
                if "budget_event=runtime_member_sync_abandoned_completed" in log
            ]
            assert len(completed_logs) == 1
            assert PROJECT_NAME in completed_logs[0] and USER_ID in completed_logs[0]
    finally:
        release.set()


def test_sync_wrapper_fallback_raises_when_helper_thread_outlives_the_deadline():
    with (
        patch(
            f"{BRIDGE_MODULE}.asyncio.get_running_loop",
            side_effect=RuntimeError("no running loop"),
        ),
        patch(f"{BRIDGE_MODULE}.get_main_event_loop", return_value=None),
        patch(f"{RUNTIME_SYNC_MODULE}.ensure_project_member_runtime_ready", new=MagicMock()),
        patch(f"{BRIDGE_MODULE}.ContextThread") as mock_thread,
    ):
        mock_thread.return_value.is_alive.return_value = True
        with pytest.raises(RuntimeError) as exc_info:
            ensure_project_member_runtime_ready_sync(
                user_id=USER_ID,
                username=USER_EMAIL,
                project_name=PROJECT_NAME,
                budget_category=BUDGET_CATEGORY,
            )

    mock_thread.return_value.join.assert_called_once_with(timeout=RUNTIME_SYNC_TIMEOUT_SECONDS)
    message = str(exc_info.value)
    assert PROJECT_NAME in message
    assert str(BUDGET_CATEGORY.value) in message
    assert USER_ID in message


# ---------------------------------------------------------------------------
# Tests for single-flight per member on the main loop
# ---------------------------------------------------------------------------

_ONCE = f"{RUNTIME_SYNC_MODULE}._ensure_project_member_runtime_ready_once"


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.fixture
def clear_inflight():
    member_sync_inflight._inflight.clear()
    yield
    member_sync_inflight._inflight.clear()


@pytest.mark.asyncio
async def test_single_flight_concurrent_calls_for_one_member_share_one_sync(restore_main_loop, clear_inflight):
    set_main_event_loop(asyncio.get_running_loop())
    release = asyncio.Event()
    calls: list[dict] = []

    async def gated_once(**kwargs):
        calls.append(kwargs)
        await release.wait()

    try:
        with patch(_ONCE, new=gated_once):
            first = asyncio.create_task(ensure_project_member_runtime_ready(**member_kwargs()))
            second = asyncio.create_task(ensure_project_member_runtime_ready(**member_kwargs()))
            await _settle()
            assert len(member_sync_inflight._inflight) == 1
            release.set()
            await asyncio.wait_for(asyncio.gather(first, second), timeout=1)

        assert calls == [member_kwargs()]
        assert member_sync_inflight._inflight == {}
    finally:
        release.set()


@pytest.mark.asyncio
async def test_single_flight_different_users_each_run_their_own_sync(restore_main_loop, clear_inflight):
    set_main_event_loop(asyncio.get_running_loop())
    release = asyncio.Event()
    calls: list[str] = []

    async def gated_once(**kwargs):
        calls.append(kwargs["user_id"])
        await release.wait()

    try:
        with patch(_ONCE, new=gated_once):
            first = asyncio.create_task(ensure_project_member_runtime_ready(**member_kwargs("user-1")))
            second = asyncio.create_task(ensure_project_member_runtime_ready(**member_kwargs("user-2")))
            await _settle()
            assert set(member_sync_inflight._inflight) == {
                (PROJECT_NAME, BUDGET_CATEGORY.value, "user-1"),
                (PROJECT_NAME, BUDGET_CATEGORY.value, "user-2"),
            }
            release.set()
            await asyncio.wait_for(asyncio.gather(first, second), timeout=1)

        assert sorted(calls) == ["user-1", "user-2"]
        assert member_sync_inflight._inflight == {}
    finally:
        release.set()


@pytest.mark.asyncio
async def test_single_flight_cancelled_waiter_leaves_the_shared_sync_running(restore_main_loop, clear_inflight):
    set_main_event_loop(asyncio.get_running_loop())
    release = asyncio.Event()
    finished = asyncio.Event()

    async def gated_once(**_kwargs):
        await release.wait()
        # Stand-in for the provider metadata write that must still happen after a waiter went away.
        finished.set()

    try:
        with patch(_ONCE, new=gated_once):
            first = asyncio.create_task(ensure_project_member_runtime_ready(**member_kwargs()))
            second = asyncio.create_task(ensure_project_member_runtime_ready(**member_kwargs()))
            await _settle()
            shared = member_sync_inflight._inflight[(PROJECT_NAME, BUDGET_CATEGORY.value, USER_ID)]

            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert not shared.cancelled()
            assert not shared.done()

            release.set()
            await asyncio.wait_for(second, timeout=1)

        assert finished.is_set()
        assert shared.done() and not shared.cancelled()
        assert member_sync_inflight._inflight == {}
    finally:
        release.set()


@pytest.mark.asyncio
async def test_single_flight_failure_reaches_every_waiter_and_next_call_retries(restore_main_loop, clear_inflight):
    set_main_event_loop(asyncio.get_running_loop())
    release = asyncio.Event()
    calls: list[str] = []

    async def failing_once(**kwargs):
        calls.append(kwargs["user_id"])
        await release.wait()
        raise RuntimeError("provider member sync failed")

    try:
        with patch(_ONCE, new=failing_once):
            first = asyncio.create_task(ensure_project_member_runtime_ready(**member_kwargs()))
            second = asyncio.create_task(ensure_project_member_runtime_ready(**member_kwargs()))
            await _settle()
            release.set()
            results = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), timeout=1)

            assert [type(result) for result in results] == [RuntimeError, RuntimeError]
            assert calls == [USER_ID]
            assert member_sync_inflight._inflight == {}

            with pytest.raises(RuntimeError, match="provider member sync failed"):
                await asyncio.wait_for(ensure_project_member_runtime_ready(**member_kwargs()), timeout=1)
            assert calls == [USER_ID, USER_ID]
            assert member_sync_inflight._inflight == {}
    finally:
        release.set()


@pytest.mark.asyncio
async def test_async_caller_of_a_stalled_sync_fails_closed_at_the_deadline(restore_main_loop, clear_inflight):
    """An async caller (the LLM proxy path) gets a bounded failure; the stalled shared sync keeps running."""
    set_main_event_loop(asyncio.get_running_loop())
    release = asyncio.Event()
    finished = asyncio.Event()
    deadline = 0.1

    async def stalled_once(**_kwargs):
        await release.wait()
        finished.set()

    try:
        with (
            patch(_ONCE, new=stalled_once),
            patch(f"{RUNTIME_SYNC_MODULE}.RUNTIME_SYNC_TIMEOUT_SECONDS", deadline),
        ):
            first = asyncio.create_task(ensure_project_member_runtime_ready(**member_kwargs()))
            await _settle()
            joiner = asyncio.create_task(ensure_project_member_runtime_ready(**member_kwargs()))
            results = await asyncio.wait_for(asyncio.gather(first, joiner, return_exceptions=True), timeout=2)

            assert [type(result) for result in results] == [member_sync_inflight.MemberSyncWaitTimeoutError] * 2
            assert all(isinstance(result, RuntimeError) for result in results)
            shared = member_sync_inflight._inflight[(PROJECT_NAME, BUDGET_CATEGORY.value, USER_ID)]
            assert not shared.done()

            release.set()
            await asyncio.wait_for(shared, timeout=1)

        assert finished.is_set()
        assert not shared.cancelled()
        assert member_sync_inflight._inflight == {}
    finally:
        release.set()


@pytest.mark.asyncio
async def test_async_caller_sees_the_syncs_own_timeout_error_unwrapped(restore_main_loop, clear_inflight):
    set_main_event_loop(asyncio.get_running_loop())

    async def db_connect_timeout(**_kwargs):
        raise TimeoutError("db connect timed out")

    with patch(_ONCE, new=db_connect_timeout):
        with pytest.raises(TimeoutError, match="db connect timed out"):
            await asyncio.wait_for(ensure_project_member_runtime_ready(**member_kwargs()), timeout=1)

    assert member_sync_inflight._inflight == {}


@pytest.mark.asyncio
async def test_single_flight_failure_after_every_waiter_cancelled_is_not_reported_unretrieved(
    restore_main_loop, clear_inflight
):
    loop = asyncio.get_running_loop()
    set_main_event_loop(loop)
    release = asyncio.Event()
    failed = asyncio.Event()
    reported: list[dict] = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: reported.append(context))

    async def failing_once(**_kwargs):
        await release.wait()
        failed.set()
        raise RuntimeError("provider member sync failed")

    try:
        with patch(_ONCE, new=failing_once):
            waiter = asyncio.create_task(ensure_project_member_runtime_ready(**member_kwargs()))
            await _settle()
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            del waiter

            release.set()
            await asyncio.wait_for(failed.wait(), timeout=1)
            await _settle()

        assert member_sync_inflight._inflight == {}
        gc.collect()
        await _settle()
        assert reported == []
    finally:
        release.set()
        loop.set_exception_handler(previous_handler)


@pytest.mark.asyncio
@pytest.mark.parametrize("main_loop_kind", ["unregistered", "other_loop"])
async def test_single_flight_is_not_used_off_the_main_loop(restore_main_loop, clear_inflight, main_loop_kind):
    other_loop = asyncio.new_event_loop()
    set_main_event_loop(other_loop if main_loop_kind == "other_loop" else None)
    release = asyncio.Event()
    calls: list[str] = []

    async def gated_once(**kwargs):
        calls.append(kwargs["user_id"])
        await release.wait()

    try:
        with patch(_ONCE, new=gated_once):
            first = asyncio.create_task(ensure_project_member_runtime_ready(**member_kwargs()))
            second = asyncio.create_task(ensure_project_member_runtime_ready(**member_kwargs()))
            await _settle()
            assert member_sync_inflight._inflight == {}
            release.set()
            await asyncio.wait_for(asyncio.gather(first, second), timeout=1)

        assert calls == [USER_ID, USER_ID]
        assert member_sync_inflight._inflight == {}
    finally:
        release.set()
        other_loop.close()


@pytest.mark.asyncio
async def test_single_flight_starts_a_new_sync_when_the_registered_one_already_finished(
    restore_main_loop, clear_inflight
):
    loop = asyncio.get_running_loop()
    set_main_event_loop(loop)
    finished = loop.create_future()
    finished.set_result(None)
    member_sync_inflight._inflight[(PROJECT_NAME, BUDGET_CATEGORY.value, USER_ID)] = finished
    calls: list[str] = []

    async def recording_once(**kwargs):
        calls.append(kwargs["user_id"])

    with patch(_ONCE, new=recording_once):
        await asyncio.wait_for(ensure_project_member_runtime_ready(**member_kwargs()), timeout=1)

    assert calls == [USER_ID]


def _clear_resolution_cache() -> None:
    clear_budget_resolution_cache()


def _invalidate_this_project() -> None:
    project_budget_service._invalidate_resolution_cache_for_project(PROJECT_NAME, BUDGET_CATEGORY.value)


def _invalidate_another_project() -> None:
    project_budget_service._invalidate_resolution_cache_for_project("project-b", BUDGET_CATEGORY.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change_budget_state", "expected_syncs"),
    [(_clear_resolution_cache, 2), (_invalidate_this_project, 2), (_invalidate_another_project, 1)],
    ids=["cache_cleared", "project_invalidated", "other_project_invalidated"],
)
async def test_single_flight_caller_after_a_budget_change_starts_a_fresh_sync(
    restore_main_loop, clear_inflight, change_budget_state, expected_syncs
):
    set_main_event_loop(asyncio.get_running_loop())
    release = asyncio.Event()
    calls: list[str] = []

    async def gated_once(**kwargs):
        calls.append(kwargs["user_id"])
        await release.wait()

    try:
        with patch(_ONCE, new=gated_once):
            first = asyncio.create_task(ensure_project_member_runtime_ready(**member_kwargs()))
            await _settle()
            change_budget_state()
            second = asyncio.create_task(ensure_project_member_runtime_ready(**member_kwargs()))
            await _settle()
            assert calls == [USER_ID] * expected_syncs
            release.set()
            await asyncio.wait_for(asyncio.gather(first, second), timeout=1)

        assert member_sync_inflight._inflight == {}
    finally:
        release.set()


@pytest.mark.asyncio
async def test_sync_wrapper_reraises_the_syncs_own_timeout_error(restore_main_loop):
    set_main_event_loop(asyncio.get_running_loop())

    async def timing_out_sync(**_kwargs):
        raise TimeoutError("db connect timed out")

    adopted_before = set(event_loop._background_futures)
    with (
        patch(f"{RUNTIME_SYNC_MODULE}.ensure_project_member_runtime_ready", new=timing_out_sync),
        patch(f"{BRIDGE_MODULE}.logger") as mock_logger,
    ):
        with pytest.raises(TimeoutError, match="db connect timed out"):
            await asyncio.wait_for(
                asyncio.to_thread(ensure_project_member_runtime_ready_sync, **member_kwargs()), timeout=5
            )

    assert _logged_events(mock_logger) == []
    assert set(event_loop._background_futures) - adopted_before == set()


def test_sync_wrapper_fallback_timeout_logs_the_abandoned_sync_and_its_late_outcome():
    release = threading.Event()
    workers: list[threading.Thread] = []
    real_thread = ContextThread

    def recording_thread(*args, **kwargs):
        worker = real_thread(*args, **kwargs)
        workers.append(worker)
        return worker

    async def slow_failing_sync(**_kwargs):
        while not release.is_set():
            await asyncio.sleep(0.01)
        raise RuntimeError("late boom")

    with (
        patch(f"{BRIDGE_MODULE}.get_main_event_loop", return_value=None),
        patch(f"{RUNTIME_SYNC_MODULE}.RUNTIME_SYNC_TIMEOUT_SECONDS", 0.1),
        patch(f"{RUNTIME_SYNC_MODULE}.ensure_project_member_runtime_ready", new=slow_failing_sync),
        patch(f"{BRIDGE_MODULE}.ContextThread", side_effect=recording_thread),
        patch(f"{BRIDGE_MODULE}.logger") as mock_logger,
    ):
        try:
            with pytest.raises(RuntimeError, match="timed out"):
                ensure_project_member_runtime_ready_sync(**member_kwargs())
            abandoned_logs = _logged_events(mock_logger)
            assert len(abandoned_logs) == 1
            assert "budget_event=runtime_member_sync_abandoned " in abandoned_logs[0]
            assert USER_ID in abandoned_logs[0]
        finally:
            release.set()
            for worker in workers:
                worker.join(timeout=5)

    completed_logs = [log for log in _logged_events(mock_logger) if "runtime_member_sync_abandoned_completed" in log]
    assert len(completed_logs) == 1
    assert "late boom" in completed_logs[0]
    assert USER_ID in completed_logs[0]


# ---------------------------------------------------------------------------
# Tests for resync_project_member_allocations
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resync_skips_allocations_without_provider_member_ref():
    """Unsynced allocations (no provider_member_ref) are skipped."""
    session = AsyncMock()
    allocation_no_ref = SimpleNamespace(
        id="alloc-1",
        user_id="user-1",
        project_budget_id="budget-1",
        allocated_max_budget=50.0,
        provider_metadata={},
    )

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            return_value=_mock_session_ctx(session),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project",
            new=AsyncMock(return_value=[allocation_no_ref]),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(),
        ) as mock_budget_get,
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
        ) as mock_get_provider,
    ):
        await resync_project_member_allocations(project_name=PROJECT_NAME, enforce_limit=True)

    mock_budget_get.assert_not_called()
    mock_get_provider.assert_called_once()
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_resync_updates_synced_allocations_with_enforcement_on():
    """Synced allocations get max_budget = allocation.allocated_max_budget when enforce=True."""
    session = AsyncMock()
    allocation = SimpleNamespace(
        id="alloc-1",
        user_id="user-1",
        project_budget_id=BUDGET_ID,
        allocated_max_budget=50.0,
        provider_metadata={"raw": {"provider_member_ref": "member-ref-1"}},
    )
    budget = SimpleNamespace(budget_id=BUDGET_ID, max_budget=200.0, budget_reset_at="2026-04-22T10:00:00Z")
    provider_state = BudgetProviderMemberState(
        provider="litellm",
        provider_member_ref="member-ref-1",
        provider_budget_id="member-budget-1",
        budget_reset_at="2026-04-22T10:00:00Z",
        sync_status=SyncStatus.OK,
        metadata={},
    )
    provider = SimpleNamespace(sync_member_allocation=AsyncMock(return_value=provider_state))

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            return_value=_mock_session_ctx(session),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project",
            new=AsyncMock(return_value=[allocation]),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(return_value=budget),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.update_provider_metadata",
            new=AsyncMock(),
        ) as mock_update,
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
            return_value=provider,
        ),
    ):
        await resync_project_member_allocations(project_name=PROJECT_NAME, enforce_limit=True)

    provider.sync_member_allocation.assert_awaited_once_with(
        allocation=allocation, budget=budget, effective_max_budget=50.0
    )
    mock_update.assert_awaited_once()
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_resync_updates_synced_allocations_with_enforcement_off():
    """Synced allocations get max_budget = budget.max_budget when enforce=False."""
    session = AsyncMock()
    allocation = SimpleNamespace(
        id="alloc-1",
        user_id="user-1",
        project_budget_id=BUDGET_ID,
        allocated_max_budget=50.0,
        provider_metadata={"raw": {"provider_member_ref": "member-ref-1"}},
    )
    budget = SimpleNamespace(budget_id=BUDGET_ID, max_budget=200.0, budget_reset_at="2026-04-22T10:00:00Z")
    provider_state = BudgetProviderMemberState(
        provider="litellm",
        provider_member_ref="member-ref-1",
        provider_budget_id="member-budget-1",
        budget_reset_at="2026-04-22T10:00:00Z",
        sync_status=SyncStatus.OK,
        metadata={},
    )
    provider = SimpleNamespace(sync_member_allocation=AsyncMock(return_value=provider_state))

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            return_value=_mock_session_ctx(session),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project",
            new=AsyncMock(return_value=[allocation]),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(return_value=budget),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.update_provider_metadata",
            new=AsyncMock(),
        ) as mock_update,
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
            return_value=provider,
        ),
    ):
        await resync_project_member_allocations(project_name=PROJECT_NAME, enforce_limit=False)

    provider.sync_member_allocation.assert_awaited_once_with(
        allocation=allocation, budget=budget, effective_max_budget=200.0
    )
    mock_update.assert_awaited_once()
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_resyncs_when_stored_enforce_limit_is_missing():
    """Old provider metadata without enforce_limit must not short-circuit — self-heals on first request."""
    session = AsyncMock()
    resolved = project_context(
        member_provider_metadata={
            "raw": {"provider_member_ref": "existing-ref", "provider_budget_id": "member-budget-1"}
        }
    )
    allocation = SimpleNamespace(id=ALLOCATION_ID, allocated_max_budget=50.0)
    budget = SimpleNamespace(
        budget_id=BUDGET_ID, budget_duration="30d", budget_reset_at="2026-04-22T10:00:00Z", max_budget=100.0
    )
    provider_state = BudgetProviderMemberState(
        provider="litellm",
        provider_member_ref="existing-ref",
        provider_budget_id="member-budget-1",
        budget_reset_at="2026-04-22T10:00:00Z",
        sync_status=SyncStatus.OK,
        metadata={},
    )
    provider = SimpleNamespace(sync_member_allocation=AsyncMock(return_value=provider_state))

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            side_effect=lambda: _mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=False,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(return_value=allocation),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(return_value=budget),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.update_provider_metadata",
            new=AsyncMock(),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
            return_value=provider,
        ),
    ):
        await ensure_project_member_runtime_ready(
            user_id=USER_ID,
            username=USER_EMAIL,
            project_name=PROJECT_NAME,
            budget_category=BUDGET_CATEGORY,
        )

    provider.sync_member_allocation.assert_awaited_once_with(
        allocation=allocation, budget=budget, effective_max_budget=100.0
    )
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_resyncs_when_enforce_limit_flag_changed():
    """Stored enforce_limit=True but current is False — flag was toggled, must resync with full budget."""
    session = AsyncMock()
    resolved = project_context(
        member_provider_metadata={
            "raw": {
                "provider_member_ref": "existing-ref",
                "provider_budget_id": "member-budget-1",
                "enforce_limit": True,
            }
        }
    )
    allocation = SimpleNamespace(id=ALLOCATION_ID, allocated_max_budget=50.0)
    budget = SimpleNamespace(
        budget_id=BUDGET_ID, budget_duration="30d", budget_reset_at="2026-04-22T10:00:00Z", max_budget=100.0
    )
    provider_state = BudgetProviderMemberState(
        provider="litellm",
        provider_member_ref="existing-ref",
        provider_budget_id="member-budget-1",
        budget_reset_at="2026-04-22T10:00:00Z",
        sync_status=SyncStatus.OK,
        metadata={},
    )
    provider = SimpleNamespace(sync_member_allocation=AsyncMock(return_value=provider_state))

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            side_effect=lambda: _mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=False,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(return_value=allocation),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(return_value=budget),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.update_provider_metadata",
            new=AsyncMock(),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
            return_value=provider,
        ),
    ):
        await ensure_project_member_runtime_ready(
            user_id=USER_ID,
            username=USER_EMAIL,
            project_name=PROJECT_NAME,
            budget_category=BUDGET_CATEGORY,
        )

    provider.sync_member_allocation.assert_awaited_once_with(
        allocation=allocation, budget=budget, effective_max_budget=100.0
    )
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_skips_sync_when_enforce_limit_matches_stored():
    """Early-exit fires when IDs match AND stored enforce_limit equals current flag."""
    session = AsyncMock()
    resolved = project_context(
        member_provider_metadata={
            "raw": {
                "provider_member_ref": "existing-ref",
                "provider_budget_id": "member-budget-1",
                "enforce_limit": False,
            }
        }
    )

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            return_value=_mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=False,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(),
        ) as mock_get_allocation,
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
        ) as mock_get_active_provider,
    ):
        await ensure_project_member_runtime_ready(
            user_id=USER_ID,
            username=USER_EMAIL,
            project_name=PROJECT_NAME,
            budget_category=BUDGET_CATEGORY,
        )

    mock_get_allocation.assert_not_called()
    mock_get_active_provider.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_enforce_limit_stored_in_metadata_after_sync():
    """enforce_limit flag value is persisted in raw provider metadata after a successful sync."""
    session = AsyncMock()
    resolved = project_context(member_provider_metadata={})
    allocation = SimpleNamespace(id=ALLOCATION_ID, allocated_max_budget=50.0)
    budget = SimpleNamespace(
        budget_id=BUDGET_ID, budget_duration="30d", budget_reset_at="2026-04-22T10:00:00Z", max_budget=100.0
    )
    provider_state = BudgetProviderMemberState(
        provider="litellm",
        provider_member_ref="member-ref-1",
        provider_budget_id="member-budget-1",
        budget_reset_at="2026-04-22T10:00:00Z",
        sync_status=SyncStatus.OK,
        metadata={},
    )
    provider = SimpleNamespace(sync_member_allocation=AsyncMock(return_value=provider_state))

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            side_effect=lambda: _mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=False,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(return_value=allocation),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(return_value=budget),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.update_provider_metadata",
            new=AsyncMock(),
        ) as mock_update,
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
            return_value=provider,
        ),
    ):
        await ensure_project_member_runtime_ready(
            user_id=USER_ID,
            username=USER_EMAIL,
            project_name=PROJECT_NAME,
            budget_category=BUDGET_CATEGORY,
        )

    persisted_metadata = mock_update.await_args.kwargs["provider_metadata"]
    assert persisted_metadata["raw"]["enforce_limit"] is False


def _resync_patches(session, allocation, budget, provider):
    return (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            return_value=_mock_session_ctx(session),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project",
            new=AsyncMock(return_value=[allocation]),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(return_value=budget),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.update_provider_metadata",
            new=AsyncMock(),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
            return_value=provider,
        ),
    )


def _legacy_remainder_allocation():
    return SimpleNamespace(
        id="alloc-1",
        user_id="user-1",
        project_budget_id=BUDGET_ID,
        allocated_max_budget=-0.31,
        provider_metadata={"raw": {"provider_member_ref": "member-ref-1"}},
    )


def _ok_provider():
    return SimpleNamespace(
        sync_member_allocation=AsyncMock(
            return_value=BudgetProviderMemberState(
                provider="litellm",
                provider_member_ref="member-ref-1",
                provider_budget_id="member-budget-1",
                budget_reset_at=None,
                sync_status=SyncStatus.OK,
                metadata={},
            )
        )
    )


@pytest.mark.asyncio
async def test_resync_recomputes_equal_shares_before_push_when_enforcement_on(mock_recompute_equal_shares):
    session = AsyncMock()
    allocation = _legacy_remainder_allocation()
    budget = SimpleNamespace(budget_id=BUDGET_ID, max_budget=0.99, budget_reset_at=None)
    provider = _ok_provider()

    async def _heal(_session, _project_name):
        allocation.allocated_max_budget = 0.01

    mock_recompute_equal_shares.side_effect = _heal
    with ExitStack() as stack:
        for item in _resync_patches(session, allocation, budget, provider):
            stack.enter_context(item)
        await resync_project_member_allocations(project_name=PROJECT_NAME, enforce_limit=True)

    mock_recompute_equal_shares.assert_awaited_once_with(session, PROJECT_NAME)
    provider.sync_member_allocation.assert_awaited_once_with(
        allocation=allocation, budget=budget, effective_max_budget=0.01
    )


@pytest.mark.asyncio
async def test_resync_does_not_recompute_equal_shares_when_enforcement_off(mock_recompute_equal_shares):
    session = AsyncMock()
    allocation = _legacy_remainder_allocation()
    budget = SimpleNamespace(budget_id=BUDGET_ID, max_budget=0.99, budget_reset_at=None)
    provider = _ok_provider()

    with ExitStack() as stack:
        for item in _resync_patches(session, allocation, budget, provider):
            stack.enter_context(item)
        await resync_project_member_allocations(project_name=PROJECT_NAME, enforce_limit=False)

    mock_recompute_equal_shares.assert_not_awaited()
    provider.sync_member_allocation.assert_awaited_once_with(
        allocation=allocation, budget=budget, effective_max_budget=0.99
    )


OVERRIDE_BUDGET_ID = f"{BUDGET_ID}:user:{USER_ID}"


def _override_allocation():
    return SimpleNamespace(
        id=ALLOCATION_ID,
        user_id=USER_ID,
        project_budget_id=BUDGET_ID,
        allocation_mode="fixed",
        allocated_max_budget=500.0,
        provider_metadata={
            "raw": {"provider_member_ref": "member-ref-1", "provider_budget_id": OVERRIDE_BUDGET_ID},
        },
    )


@pytest.mark.asyncio
async def test_runtime_sync_keeps_override_cap_when_enforcement_disabled():
    """An override written by rebalance (no stored enforce_limit) must not be widened to the project max."""
    session = AsyncMock()
    resolved = ResolvedBudgetContext(
        scope=BudgetScope.PROJECT,
        project_name=PROJECT_NAME,
        budget_category=BUDGET_CATEGORY,
        budget_id=BUDGET_ID,
        effective_budget_id=OVERRIDE_BUDGET_ID,
        override_budget_id=OVERRIDE_BUDGET_ID,
        member_allocation_id=ALLOCATION_ID,
        member_provider_metadata=_override_allocation().provider_metadata,
    )
    allocation = _override_allocation()
    budget = SimpleNamespace(budget_id=BUDGET_ID, budget_duration="30d", budget_reset_at=None, max_budget=5000.0)
    provider = _ok_provider()

    with (
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_async_session",
            side_effect=lambda: _mock_session_ctx(session),
        ),
        patch(
            "codemie.service.settings.settings.SettingsService.get_enforce_member_spend_limits",
            return_value=False,
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_resolution_service.resolve",
            new=AsyncMock(return_value=resolved),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.get_active_by_project_category_user",
            new=AsyncMock(return_value=allocation),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.budget_repository.get_by_id",
            new=AsyncMock(return_value=budget),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync"
            ".project_member_budget_assignment_repository.update_provider_metadata",
            new=AsyncMock(),
        ),
        patch(
            "codemie.enterprise.litellm.project_member_runtime_sync.get_active_provider",
            return_value=provider,
        ),
    ):
        await ensure_project_member_runtime_ready(
            user_id=USER_ID,
            username=USER_EMAIL,
            project_name=PROJECT_NAME,
            budget_category=BUDGET_CATEGORY,
        )

    provider.sync_member_allocation.assert_awaited_once_with(
        allocation=allocation, budget=budget, effective_max_budget=500.0
    )


@pytest.mark.asyncio
async def test_resync_keeps_override_cap_when_enforcement_turned_off():
    session = AsyncMock()
    allocation = _override_allocation()
    budget = SimpleNamespace(budget_id=BUDGET_ID, max_budget=5000.0, budget_reset_at=None)
    provider = _ok_provider()

    with ExitStack() as stack:
        for item in _resync_patches(session, allocation, budget, provider):
            stack.enter_context(item)
        await resync_project_member_allocations(project_name=PROJECT_NAME, enforce_limit=False)

    provider.sync_member_allocation.assert_awaited_once_with(
        allocation=allocation, budget=budget, effective_max_budget=500.0
    )


@pytest.mark.asyncio
async def test_resync_stops_sharing_the_projects_in_flight_syncs(clear_inflight):
    loop = asyncio.get_running_loop()
    this_project = loop.create_future()
    other_project = loop.create_future()
    other_key = ("project-b", BUDGET_CATEGORY.value, USER_ID)
    member_sync_inflight._inflight[(PROJECT_NAME, BUDGET_CATEGORY.value, USER_ID)] = this_project
    member_sync_inflight._inflight[other_key] = other_project
    budget = SimpleNamespace(budget_id=BUDGET_ID, max_budget=0.99, budget_reset_at=None)

    try:
        with ExitStack() as stack:
            for item in _resync_patches(AsyncMock(), _legacy_remainder_allocation(), budget, _ok_provider()):
                stack.enter_context(item)
            await resync_project_member_allocations(project_name=PROJECT_NAME, enforce_limit=False)

        assert member_sync_inflight._inflight == {other_key: other_project}
    finally:
        this_project.cancel()
        other_project.cancel()
