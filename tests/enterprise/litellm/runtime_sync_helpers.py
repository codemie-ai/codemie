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

"""Shared fixtures-as-functions for the project member runtime sync tests."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

from codemie.service.budget.budget_enums import BudgetCategory, BudgetScope
from codemie.service.budget.budget_models import Budget
from codemie.service.budget.budget_resolution_service import ResolvedBudgetContext

RUNTIME_SYNC_MODULE = "codemie.enterprise.litellm.project_member_runtime_sync"
BRIDGE_MODULE = "codemie.enterprise.litellm.project_member_sync_bridge"

USER_ID = "user-1"
USER_EMAIL = "user-1@example.com"
PROJECT_NAME = "project-a"
BUDGET_CATEGORY = BudgetCategory.CLI
BUDGET_ID = "budget-1"
ALLOCATION_ID = "allocation-1"


def project_context(
    *,
    member_provider_metadata: dict | None = None,
    budget_id: str | None = BUDGET_ID,
) -> ResolvedBudgetContext:
    return ResolvedBudgetContext(
        scope=BudgetScope.PROJECT,
        project_name=PROJECT_NAME,
        budget_category=BUDGET_CATEGORY,
        budget_id=budget_id,
        member_allocation_id=ALLOCATION_ID,
        provider_metadata={},
        member_provider_metadata=member_provider_metadata or {},
    )


def member_kwargs(user_id: str = USER_ID) -> dict:
    return {
        "user_id": user_id,
        "username": f"{user_id}@example.com",
        "project_name": PROJECT_NAME,
        "budget_category": BUDGET_CATEGORY,
    }


def orm_budget() -> Budget:
    return Budget(
        budget_id=BUDGET_ID,
        name="Project budget",
        soft_budget=80.0,
        max_budget=100.0,
        budget_duration="30d",
        budget_category=BUDGET_CATEGORY.value,
        budget_reset_at="2026-04-22T10:00:00Z",
    )


class SessionTracker:
    """Stands in for get_async_session: hands out a fresh session per entry and counts the open ones."""

    def __init__(self) -> None:
        self.open = 0
        self.sessions: list[AsyncMock] = []

    @asynccontextmanager
    async def __call__(self):
        session = AsyncMock()
        self.sessions.append(session)
        self.open += 1
        try:
            yield session
        finally:
            self.open -= 1
