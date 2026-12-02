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

"""Regression test for the project member budget sync deadlock on the main loop's default executor.

The bridge ``ensure_project_member_runtime_ready_sync`` blocks its calling thread while the main loop runs the
member sync. When the callers fill the default executor and the sync's provider call also needs that executor, no
call can progress until the bridge deadline. These tests run more concurrent bridge calls than a small default
executor has threads and require every call, plus unrelated default-executor work, to finish well inside the
(patched) bridge deadline.
"""

from __future__ import annotations

import asyncio
import functools
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from codemie.core.event_loop import get_main_event_loop, set_main_event_loop
from codemie.enterprise.litellm import project_member_sync_executor as executor_module
from codemie.enterprise.litellm.budget_provider_adapter import LiteLLMBudgetEnforcementProvider
from codemie.enterprise.litellm.project_member_runtime_sync import ensure_project_member_runtime_ready_sync
from codemie.enterprise.litellm.project_member_sync_executor import shutdown_project_member_sync_executor
from codemie.rest_api.routers.utils import run_in_assistant_chat_executor
from codemie.service.budget import member_sync_inflight
from codemie.service.budget.budget_models import ProjectMemberBudgetAssignment
from codemie.service.budget.budget_resolution_service import clear_budget_resolution_cache

# Imported at module level: the sync imports it lazily, and a first import inside the timed section takes seconds.
from codemie.service.settings.settings import SettingsService
from tests.enterprise.litellm.runtime_sync_helpers import (
    BUDGET_CATEGORY,
    BUDGET_ID,
    PROJECT_NAME,
    RUNTIME_SYNC_MODULE,
    SessionTracker,
    member_kwargs,
    orm_budget,
    project_context,
)

DEFAULT_EXECUTOR_THREADS = 2
CONCURRENT_BRIDGE_CALLS = 4
# Well below the patched bridge deadline, so a circular wait shows up as a test timeout, not as bridge errors.
TEST_DEADLINE_SECONDS = 5.0
PATCHED_BRIDGE_DEADLINE_SECONDS = 10.0

_USER_IDS = [f"user-{index}" for index in range(CONCURRENT_BRIDGE_CALLS)]


def _allocation_for(user_id: str) -> ProjectMemberBudgetAssignment:
    return ProjectMemberBudgetAssignment(
        id=f"allocation-{user_id}",
        project_name=PROJECT_NAME,
        budget_category=BUDGET_CATEGORY.value,
        project_budget_id=BUDGET_ID,
        user_id=user_id,
        allocation_mode="equal",
        allocated_soft_budget=40.0,
        allocated_max_budget=50.0,
    )


class _ImmediateLiteLLMService:
    """Stands in for the LiteLLM service: answers every member sync at once and records who was synced."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.synced_users: list[str] = []

    def sync_project_member_budget_assignment(self, **kwargs: Any) -> SimpleNamespace:
        with self._lock:
            self.synced_users.append(kwargs["user_id"])
        return SimpleNamespace(
            budget_id=f"member-budget-{kwargs['user_id']}",
            provider_member_ref=f"member-ref-{kwargs['user_id']}",
            budget_reset_at="2026-04-22T10:00:00Z",
            metadata={},
        )


def _unrelated_work() -> str:
    return "unrelated"


@asynccontextmanager
async def _main_loop_with_small_default_executor(
    resolve: Callable[..., Awaitable[Any]],
) -> AsyncIterator[tuple[_ImmediateLiteLLMService, AsyncMock]]:
    """Register the running loop as main, give it a 2-thread default executor and stub everything but the bridge.

    Every member needs a provider sync (empty provider metadata, distinct users). The provider is the real LiteLLM
    adapter over a service stub that answers at once, so the only way to hang is the executor routing itself.
    Teardown never waits on the small executor: in a deadlocked run its threads stay blocked in the bridge.
    """
    loop = asyncio.get_running_loop()
    previous_main_loop = get_main_event_loop()
    # asyncio has no public getter for the default executor; restore the private attribute afterwards (test only).
    previous_default_executor = loop._default_executor
    small_executor = ThreadPoolExecutor(max_workers=DEFAULT_EXECUTOR_THREADS, thread_name_prefix="small-default")
    service = _ImmediateLiteLLMService()
    tracker = SessionTracker()
    clear_budget_resolution_cache()
    member_sync_inflight._inflight.clear()

    with ExitStack() as stack:
        stack.enter_context(patch.object(executor_module, "_executor", None))
        stack.enter_context(patch.object(executor_module, "_single_member_executor", None))
        stack.enter_context(
            patch(f"{RUNTIME_SYNC_MODULE}.RUNTIME_SYNC_TIMEOUT_SECONDS", PATCHED_BRIDGE_DEADLINE_SECONDS)
        )
        stack.enter_context(patch(f"{RUNTIME_SYNC_MODULE}.get_async_session", new=tracker))
        stack.enter_context(patch.object(SettingsService, "get_enforce_member_spend_limits", return_value=True))
        stack.enter_context(patch(f"{RUNTIME_SYNC_MODULE}.budget_resolution_service.resolve", new=resolve))
        stack.enter_context(
            patch(
                f"{RUNTIME_SYNC_MODULE}.project_member_budget_assignment_repository.get_active_by_project_category_user",
                new=AsyncMock(side_effect=lambda _session, **kwargs: _allocation_for(kwargs["user_id"])),
            )
        )
        stack.enter_context(
            patch(f"{RUNTIME_SYNC_MODULE}.budget_repository.get_by_id", new=AsyncMock(return_value=orm_budget()))
        )
        mock_update = stack.enter_context(
            patch(
                f"{RUNTIME_SYNC_MODULE}.project_member_budget_assignment_repository.update_provider_metadata",
                new=AsyncMock(),
            )
        )
        stack.enter_context(
            patch(
                f"{RUNTIME_SYNC_MODULE}.get_active_provider",
                return_value=LiteLLMBudgetEnforcementProvider(service=service),
            )
        )

        set_main_event_loop(loop)
        loop.set_default_executor(small_executor)
        try:
            yield service, mock_update
        finally:
            loop._default_executor = previous_default_executor
            small_executor.shutdown(wait=False, cancel_futures=True)
            # Let cancelled executor futures reach their awaiting tasks before the loop is torn down.
            await asyncio.sleep(0.05)
            await shutdown_project_member_sync_executor()
            set_main_event_loop(previous_main_loop)
            member_sync_inflight._inflight.clear()
            clear_budget_resolution_cache()


async def _resolve_needing_sync(_session, **_kwargs):
    return project_context(member_provider_metadata={})


async def _resolve_after_default_executor_work(_session, **_kwargs):
    await asyncio.get_running_loop().run_in_executor(None, _unrelated_work)
    return project_context(member_provider_metadata={})


def _assert_every_member_synced(results: list[Any], service: _ImmediateLiteLLMService, mock_update: AsyncMock) -> None:
    *bridge_results, unrelated_result = results
    errors = [result for result in bridge_results if isinstance(result, BaseException)]
    assert errors == []
    assert bridge_results == [None] * CONCURRENT_BRIDGE_CALLS
    assert unrelated_result == "unrelated"
    assert sorted(service.synced_users) == sorted(_USER_IDS)
    assert mock_update.await_count == CONCURRENT_BRIDGE_CALLS


@pytest.mark.asyncio
async def test_concurrent_bridge_calls_on_a_full_default_executor_all_complete():
    loop = asyncio.get_running_loop()
    async with _main_loop_with_small_default_executor(_resolve_needing_sync) as (service, mock_update):
        bridge_calls = [
            loop.run_in_executor(None, functools.partial(ensure_project_member_runtime_ready_sync, **member_kwargs(u)))
            for u in _USER_IDS
        ]
        unrelated = loop.run_in_executor(None, _unrelated_work)

        results = await asyncio.wait_for(
            asyncio.gather(*bridge_calls, unrelated, return_exceptions=True), TEST_DEADLINE_SECONDS
        )

    _assert_every_member_synced(results, service, mock_update)


@pytest.mark.asyncio
async def test_concurrent_bridge_calls_from_the_chat_route_pool_complete_when_the_sync_uses_the_default_executor():
    loop = asyncio.get_running_loop()
    async with _main_loop_with_small_default_executor(_resolve_after_default_executor_work) as (service, mock_update):
        bridge_calls = [
            run_in_assistant_chat_executor(
                functools.partial(ensure_project_member_runtime_ready_sync, **member_kwargs(u))
            )
            for u in _USER_IDS
        ]
        unrelated = loop.run_in_executor(None, _unrelated_work)

        results = await asyncio.wait_for(
            asyncio.gather(*bridge_calls, unrelated, return_exceptions=True), TEST_DEADLINE_SECONDS
        )

    _assert_every_member_synced(results, service, mock_update)
