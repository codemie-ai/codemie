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

from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import extended_http_exception_handler
from codemie.rest_api.models.project_budget import (
    BulkMemberOverrideClearItem,
    BulkMemberOverrideClearRequest,
    BulkMemberOverrideItem,
    BulkMemberOverrideRequest,
    BulkMemberOverrideResult,
    OverrideMemberAllocationRequest,
    ProjectBudgetResponse,
)
from codemie.configs.customer_config import CustomerConfig
from codemie.rest_api.routers.project_budget_router import (
    _build_project_budget_group_response,
    _build_project_budget_response,
    _can_manage_project_budget_members,
    _ensure_can_manage_project_budget_members,
    bulk_clear_member_overrides,
    bulk_override_member_allocations,
    clear_member_override,
    group_router,
    list_project_budgets,
    list_project_budget_members,
    override_member_allocation,
    router,
)
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from tests.codemie.rest_api.routers.project_budget_helpers import (
    admin_user,
    auditor_user,
    maintainer_user,
    mock_session_ctx,
    project_admin_user,
    regular_user,
)


def _zero_limit_budget() -> SimpleNamespace:
    return SimpleNamespace(
        budget_id="proj-budget-1",
        budget_category="platform",
        budget_type="project",
        name="Platform Budget",
        description=None,
        soft_budget=0.24,
        max_budget=0.30,
        budget_duration="30d",
        budget_reset_at=None,
        is_active=True,
        provider_metadata={},
        created_by="admin-1",
        created_at=None,
        updated_at=None,
    )


def _member_rows(count: int, max_budget: float, mode: str = "equal", start: int = 0) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(
            user_id=f"user-{start + i:03d}",
            allocation_mode=mode,
            allocated_soft_budget=max(max_budget, 0.0),
            allocated_max_budget=max_budget,
            sync_status="ok",
            provider_metadata={},
        )
        for i in range(count)
    ]


@pytest.mark.parametrize(
    ("enforce_limit", "allocations", "expected"),
    [
        (True, _member_rows(70, 0.0), 70),
        (False, _member_rows(70, 0.0), 0),
        (True, _member_rows(1, 0.0, mode="fixed") + _member_rows(2, 0.5, start=1), 0),
        (True, _member_rows(1, -0.31) + _member_rows(64, 0.02, start=1), 1),
    ],
)
def test_build_project_budget_response_counts_zero_limit_members(enforce_limit, allocations, expected):
    assignment = SimpleNamespace(project_name="proj-a", allocation_mode="equal")

    with patch(
        "codemie.rest_api.routers.project_budget_router.SettingsService.get_enforce_member_spend_limits",
        return_value=enforce_limit,
    ):
        result = _build_project_budget_response(_zero_limit_budget(), assignment, allocations)

    assert result.zero_limit_member_count == expected


def test_build_project_budget_group_response_counts_zero_limit_members_per_category():
    group = SimpleNamespace(
        id="group-1",
        project_name="proj-a",
        name="Budget",
        budget_duration="30d",
        description=None,
        created_by="admin-1",
        created_at=None,
        updated_at=None,
        deleted_at=None,
    )
    budget = _zero_limit_budget()
    budget.notification_owner_email = None
    budget.soft_limit_notify_once = False
    budget.soft_limit_notification_enabled = False
    result = SimpleNamespace(
        group=group,
        categories=[SimpleNamespace(budget=budget, assignment=None, allocations=_member_rows(3, 0.0))],
        total_amount=0.30,
    )

    with patch(
        "codemie.rest_api.routers.project_budget_router.SettingsService.get_enforce_member_spend_limits",
        return_value=True,
    ):
        response = _build_project_budget_group_response(result)

    assert response.categories[0].zero_limit_member_count == 3


def test_build_project_budget_response_includes_member_budget_id():
    budget = SimpleNamespace(
        budget_id="proj-budget-1",
        budget_category="cli",
        budget_type="project",
        name="CLI Budget",
        description=None,
        soft_budget=20.0,
        max_budget=25.0,
        budget_duration="30d",
        budget_reset_at="2026-04-22T10:00:00Z",
        is_active=True,
        provider_metadata={"provider": "litellm", "sync_status": "ok"},
        created_by="admin-1",
        created_at=datetime(2026, 4, 23, tzinfo=UTC),
        updated_at=None,
    )
    assignment = SimpleNamespace(project_name="proj-a", allocation_mode="equal")
    allocation = SimpleNamespace(
        user_id="user-1",
        allocation_mode="equal",
        allocated_soft_budget=20.0,
        allocated_max_budget=25.0,
        sync_status="ok",
        provider_metadata={"raw": {"provider_budget_id": "member-budget-1"}},
    )

    with patch(
        "codemie.rest_api.routers.project_budget_router.SettingsService.get_enforce_member_spend_limits",
        return_value=True,
    ):
        result = _build_project_budget_response(budget, assignment, [allocation])

    assert result.member_allocations[0].budget_id == "member-budget-1"


def test_build_project_budget_response_uses_full_budget_when_enforcement_disabled():
    budget = SimpleNamespace(
        budget_id="proj-budget-1",
        budget_category="cli",
        budget_type="project",
        name="CLI Budget",
        description=None,
        soft_budget=0.0,
        max_budget=100.0,
        budget_duration="30d",
        budget_reset_at=None,
        is_active=True,
        provider_metadata={},
        created_by="admin-1",
        created_at=None,
        updated_at=None,
    )
    assignment = SimpleNamespace(project_name="proj-a", allocation_mode="equal")
    allocations = [
        SimpleNamespace(
            user_id="user-1",
            allocation_mode="equal",
            allocated_soft_budget=20.0,
            allocated_max_budget=50.0,
            sync_status="ok",
            provider_metadata={},
        ),
        SimpleNamespace(
            user_id="user-2",
            allocation_mode="equal",
            allocated_soft_budget=20.0,
            allocated_max_budget=50.0,
            sync_status="ok",
            provider_metadata={},
        ),
    ]

    with patch(
        "codemie.rest_api.routers.project_budget_router.SettingsService.get_enforce_member_spend_limits",
        return_value=False,
    ):
        result = _build_project_budget_response(budget, assignment, allocations)

    assert result.member_allocations[0].allocated_max_budget == 100.0
    assert result.member_allocations[1].allocated_max_budget == 100.0
    assert result.allocated_member_budget_total == 200.0


def test_build_project_budget_response_uses_allocated_budget_when_enforcement_enabled():
    budget = SimpleNamespace(
        budget_id="proj-budget-1",
        budget_category="cli",
        budget_type="project",
        name="CLI Budget",
        description=None,
        soft_budget=0.0,
        max_budget=100.0,
        budget_duration="30d",
        budget_reset_at=None,
        is_active=True,
        provider_metadata={},
        created_by="admin-1",
        created_at=None,
        updated_at=None,
    )
    assignment = SimpleNamespace(project_name="proj-a", allocation_mode="equal")
    allocations = [
        SimpleNamespace(
            user_id="user-1",
            allocation_mode="equal",
            allocated_soft_budget=20.0,
            allocated_max_budget=50.0,
            sync_status="ok",
            provider_metadata={},
        ),
        SimpleNamespace(
            user_id="user-2",
            allocation_mode="equal",
            allocated_soft_budget=20.0,
            allocated_max_budget=50.0,
            sync_status="ok",
            provider_metadata={},
        ),
    ]

    with patch(
        "codemie.rest_api.routers.project_budget_router.SettingsService.get_enforce_member_spend_limits",
        return_value=True,
    ):
        result = _build_project_budget_response(budget, assignment, allocations)

    assert result.member_allocations[0].allocated_max_budget == 50.0
    assert result.member_allocations[1].allocated_max_budget == 50.0
    assert result.allocated_member_budget_total == 100.0


@pytest.mark.asyncio
async def test_list_project_budget_members_returns_nullable_budget_id():
    session = AsyncMock()
    allocation = SimpleNamespace(
        user_id="user-1",
        allocation_mode="equal",
        allocated_soft_budget=20.0,
        allocated_max_budget=25.0,
        sync_status="ok",
        provider_metadata={"raw": {"provider_budget_id": "member-budget-1"}},
    )

    with (
        patch(
            "codemie.rest_api.routers.project_budget_router.get_async_session",
            return_value=mock_session_ctx(session),
        ),
        patch(
            "codemie.rest_api.routers.project_budget_router.project_budget_service.get_project_budget",
            new=AsyncMock(
                return_value=(SimpleNamespace(max_budget=25.0), SimpleNamespace(project_name="proj-a"), [allocation])
            ),
        ),
        patch(
            "codemie.rest_api.routers.project_budget_router.SettingsService.get_enforce_member_spend_limits",
            return_value=True,
        ),
    ):
        result = await list_project_budget_members("proj-budget-1", user=admin_user())

    assert result.data[0].budget_id == "member-budget-1"


@pytest.mark.asyncio
async def test_list_project_budget_members_returns_effective_budget_when_enforcement_disabled():
    session = AsyncMock()
    budget = SimpleNamespace(max_budget=100.0)
    assignment = SimpleNamespace(project_name="proj-a")
    allocation = SimpleNamespace(
        user_id="user-1",
        allocation_mode="equal",
        allocated_soft_budget=20.0,
        allocated_max_budget=50.0,
        sync_status="ok",
        provider_metadata={},
    )

    with (
        patch(
            "codemie.rest_api.routers.project_budget_router.get_async_session",
            return_value=mock_session_ctx(session),
        ),
        patch(
            "codemie.rest_api.routers.project_budget_router.project_budget_service.get_project_budget",
            new=AsyncMock(return_value=(budget, assignment, [allocation])),
        ),
        patch(
            "codemie.rest_api.routers.project_budget_router.SettingsService.get_enforce_member_spend_limits",
            return_value=False,
        ),
    ):
        result = await list_project_budget_members("proj-budget-1", user=admin_user())

    assert result.data[0].allocated_max_budget == 100.0


def _fixed_override_budget() -> SimpleNamespace:
    return SimpleNamespace(
        budget_id="proj-budget-1",
        budget_category="cli",
        budget_type="project",
        name="CLI Budget",
        description=None,
        soft_budget=0.0,
        max_budget=100.0,
        budget_duration="30d",
        budget_reset_at=None,
        is_active=True,
        provider_metadata={},
        created_by="admin-1",
        created_at=None,
        updated_at=None,
    )


def _fixed_override_allocations() -> list[SimpleNamespace]:
    rows = [
        ("user-1", "fixed", 10.0, 30.0),
        ("user-2", "fixed", 0.0, 0.0),
        ("user-3", "equal", 20.0, 70.0),
    ]
    return [
        SimpleNamespace(
            user_id=user_id,
            allocation_mode=allocation_mode,
            allocated_soft_budget=soft_budget,
            allocated_max_budget=max_budget,
            sync_status="ok",
            provider_metadata={},
        )
        for user_id, allocation_mode, soft_budget, max_budget in rows
    ]


@pytest.mark.parametrize(
    ("enforce_limit", "expected_max", "expected_total"),
    [
        (False, [30.0, 0.0, 100.0], 130.0),
        (True, [30.0, 0.0, 70.0], 100.0),
    ],
)
def test_build_project_budget_response_fixed_override(enforce_limit, expected_max, expected_total):
    assignment = SimpleNamespace(project_name="proj-a", allocation_mode="equal")

    with patch(
        "codemie.rest_api.routers.project_budget_router.SettingsService.get_enforce_member_spend_limits",
        return_value=enforce_limit,
    ):
        result = _build_project_budget_response(_fixed_override_budget(), assignment, _fixed_override_allocations())

    assert [m.allocated_max_budget for m in result.member_allocations] == expected_max
    assert result.allocated_member_budget_total == expected_total
    assert [m.allocated_soft_budget for m in result.member_allocations] == [10.0, 0.0, 20.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enforce_limit", "expected_max"),
    [
        (False, [30.0, 0.0, 100.0]),
        (True, [30.0, 0.0, 70.0]),
    ],
)
async def test_list_project_budget_members_fixed_override(enforce_limit, expected_max):
    session = AsyncMock()
    assignment = SimpleNamespace(project_name="proj-a")

    with (
        patch(
            "codemie.rest_api.routers.project_budget_router.get_async_session",
            return_value=mock_session_ctx(session),
        ),
        patch(
            "codemie.rest_api.routers.project_budget_router.project_budget_service.get_project_budget",
            new=AsyncMock(return_value=(_fixed_override_budget(), assignment, _fixed_override_allocations())),
        ),
        patch(
            "codemie.rest_api.routers.project_budget_router.SettingsService.get_enforce_member_spend_limits",
            return_value=enforce_limit,
        ),
    ):
        result = await list_project_budget_members("proj-budget-1", user=admin_user())

    assert [m.allocated_max_budget for m in result.data] == expected_max


def test_build_project_budget_response_fixed_override_without_assignment():
    with patch(
        "codemie.rest_api.routers.project_budget_router.SettingsService.get_enforce_member_spend_limits",
        return_value=False,
    ):
        result = _build_project_budget_response(_fixed_override_budget(), None, _fixed_override_allocations())

    assert [m.allocated_max_budget for m in result.member_allocations] == [30.0, 0.0, 100.0]
    assert result.allocated_member_budget_total == 130.0


@pytest.mark.asyncio
async def test_project_admin_can_list_budgets_for_owned_project():
    session = AsyncMock()
    budget = SimpleNamespace(budget_id="proj-budget-1")
    response = ProjectBudgetResponse(
        budget_id="proj-budget-1",
        project_name="proj-a",
        budget_category="cli",
        budget_type="project",
        name="CLI Budget",
        description=None,
        soft_budget=20.0,
        max_budget=25.0,
        budget_duration="30d",
        allocation_mode="equal",
        is_active=True,
        budget_reset_at=None,
        member_count=1,
        allocated_member_budget_total=25.0,
        provider="litellm",
        provider_sync_status="ok",
        provider_last_synced_at=None,
        created_by="admin-1",
        created_at=None,
        updated_at=None,
        member_allocations=[],
    )

    with (
        patch(
            "codemie.rest_api.routers.project_budget_router.get_async_session",
            return_value=mock_session_ctx(session),
        ),
        patch(
            "codemie.rest_api.routers.project_budget_router.project_budget_service.list_project_budgets",
            new=AsyncMock(return_value=([budget], 1)),
        ),
        patch(
            "codemie.rest_api.routers.project_budget_router._load_and_build_response",
            new=AsyncMock(return_value=response),
        ),
    ):
        result = await list_project_budgets(
            project_name="proj-a",
            category=None,
            page=0,
            per_page=20,
            user=project_admin_user(["proj-a"]),
        )

    assert result.total == 1
    assert result.items[0].budget_id == "proj-budget-1"


@pytest.mark.asyncio
async def test_project_admin_cannot_list_budgets_for_other_project():
    with pytest.raises(ExtendedHTTPException) as exc_info:
        await list_project_budgets(
            project_name="proj-b",
            category=None,
            page=0,
            per_page=20,
            user=project_admin_user(["proj-a"]),
        )

    assert exc_info.value.code == 403


@pytest.mark.asyncio
async def test_project_admin_can_read_budget_members_for_owned_project():
    session = AsyncMock()
    assignment = SimpleNamespace(project_name="proj-a")
    allocation = SimpleNamespace(
        user_id="user-1",
        allocation_mode="equal",
        allocated_soft_budget=20.0,
        allocated_max_budget=25.0,
        sync_status="ok",
        provider_metadata={},
    )

    with (
        patch(
            "codemie.rest_api.routers.project_budget_router.get_async_session",
            return_value=mock_session_ctx(session),
        ),
        patch(
            "codemie.rest_api.routers.project_budget_router.project_budget_service.get_project_budget",
            new=AsyncMock(return_value=(SimpleNamespace(max_budget=25.0), assignment, [allocation])),
        ),
        patch(
            "codemie.rest_api.routers.project_budget_router.SettingsService.get_enforce_member_spend_limits",
            return_value=True,
        ),
    ):
        result = await list_project_budget_members(
            "proj-budget-1",
            user=project_admin_user(["proj-a"]),
        )

    assert result.data[0].user_id == "user-1"


def test_project_budget_write_routes_keep_maintainer_dependency():
    write_route_paths = {
        "/v1/admin/project-budgets",
        "/v1/admin/project-budgets/{budget_id}",
        "/v1/admin/project-budgets/{budget_id}/reset",
        "/v1/admin/project-budgets/{budget_id}/rebalance",
    }

    write_routes = [
        route
        for route in router.routes
        if isinstance(route, APIRoute) and route.path in write_route_paths and "GET" not in (route.methods or set())
    ]
    assert {route.path for route in write_routes} == write_route_paths
    for route in write_routes:
        dependency_calls = {dependency.call.__name__ for dependency in route.dependant.dependencies}
        assert "maintainer_access_only" in dependency_calls


def test_project_budget_member_override_routes_drop_maintainer_dependency():
    """EPMCDME-15234: member override routes are gated in the endpoint body by project write access."""
    member_route_paths = {
        "/v1/admin/project-budgets/{budget_id}/members/{user_id}",
        "/v1/admin/project-budgets/{budget_id}/members/{user_id}/override",
    }

    member_routes = [
        route
        for route in router.routes
        if isinstance(route, APIRoute) and route.path in member_route_paths and "GET" not in (route.methods or set())
    ]
    assert len(member_routes) == len(member_route_paths)
    for route in member_routes:
        dependency_calls = {dependency.call.__name__ for dependency in route.dependant.dependencies}
        assert "maintainer_access_only" not in dependency_calls


@pytest.mark.asyncio
async def test_project_budget_write_routes_deny_pure_auditor():
    """EPMCDME-10930 spec 5.2: pure-auditor 403 on POST/PUT/DELETE /v1/project-budgets.

    Every non-member write route in this router is gated by maintainer_access_only. This walks
    the actual wired dependency (not a copy) for each of those routes and confirms it rejects a
    pure auditor (is_admin=False, is_maintainer=False, is_auditor=True), tying the
    auditor-write-rejection guarantee directly to this router's routes rather than only to the
    generic guard-function test in test_authentication_auditor.py.

    The member override routes (EPMCDME-15234) are gated in the endpoint body by project write
    access instead; auditor denial there is covered by
    test_member_override_endpoints_deny_without_project_write_access.
    """
    write_route_paths = {
        "/v1/admin/project-budgets",
        "/v1/admin/project-budgets/{budget_id}",
        "/v1/admin/project-budgets/{budget_id}/reset",
        "/v1/admin/project-budgets/{budget_id}/rebalance",
    }

    request = AsyncMock()
    request.state.user = auditor_user()

    write_routes = [
        route
        for route in router.routes
        if isinstance(route, APIRoute) and route.path in write_route_paths and "GET" not in (route.methods or set())
    ]
    assert len(write_routes) >= len(write_route_paths)

    checked_routes = 0
    for route in write_routes:
        for dependency in route.dependant.dependencies:
            if dependency.call.__name__ != "maintainer_access_only":
                continue
            checked_routes += 1
            with pytest.raises(ExtendedHTTPException) as exc_info:
                await dependency.call(request)
            assert exc_info.value.code == 403

    assert checked_routes == len(write_routes)


# ---------------------------------------------------------------------------
# Task 2: project admin group update access
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_group_project_admin_own_project_categories_only_succeeds():
    """Project admin can update categories for a group in their own project."""
    from codemie.rest_api.models.project_budget import (
        ProjectBudgetGroupUpdateRequest,
        CategoryBudgetSpecUpdate,
    )
    from codemie.rest_api.routers.project_budget_router import update_project_budget_group
    from unittest.mock import AsyncMock, patch
    from contextlib import asynccontextmanager

    user = project_admin_user(["project-alpha"])
    group_id = "group-1"
    payload = ProjectBudgetGroupUpdateRequest(
        categories={"platform": CategoryBudgetSpecUpdate(pct=60.0), "cli": CategoryBudgetSpecUpdate(pct=40.0)}
    )

    group = SimpleNamespace(
        id=group_id,
        project_name="project-alpha",
        deleted_at=None,
        budget_duration="30d",
        created_by="creator-1",
        created_at=None,
        updated_at=None,
    )
    full_result = SimpleNamespace(group=group, categories=[], total_amount=100.0, budget_duration="30d")
    full_result.group.name = "Test Group"
    full_result.group.description = None

    mock_session = AsyncMock()

    @asynccontextmanager
    async def _session_ctx():
        yield mock_session

    with (
        patch("codemie.rest_api.routers.project_budget_router.get_async_session", return_value=_session_ctx()),
        patch(
            "codemie.rest_api.routers.project_budget_router.project_budget_service.update_project_budget_group",
            new_callable=AsyncMock,
            return_value=full_result,
        ),
        patch(
            "codemie.rest_api.routers.project_budget_router.project_budget_service.get_project_budget_group",
            new_callable=AsyncMock,
            return_value=full_result,
        ),
        patch(
            "codemie.rest_api.routers.project_budget_router._require_budgeting_enabled",
        ),
    ):
        result = await update_project_budget_group(group_id=group_id, payload=payload, user=user)

    assert result is not None


@pytest.mark.asyncio
async def test_update_group_project_admin_non_categories_field_raises_403():
    """Project admin is rejected when payload contains non-categories fields."""
    from codemie.rest_api.models.project_budget import ProjectBudgetGroupUpdateRequest
    from codemie.rest_api.routers.project_budget_router import update_project_budget_group

    from unittest.mock import AsyncMock, patch
    from contextlib import asynccontextmanager

    user = project_admin_user(["project-alpha"])
    payload = ProjectBudgetGroupUpdateRequest(name="new-name")

    group = SimpleNamespace(id="group-1", project_name="project-alpha", deleted_at=None)
    full_result = SimpleNamespace(group=group, categories=[], total_amount=100.0, budget_duration="30d")
    full_result.group.name = "Test Group"
    full_result.group.description = None

    mock_session = AsyncMock()

    @asynccontextmanager
    async def _session_ctx():
        yield mock_session

    with (
        patch("codemie.rest_api.routers.project_budget_router.get_async_session", return_value=_session_ctx()),
        patch(
            "codemie.rest_api.routers.project_budget_router.project_budget_service.get_project_budget_group",
            new_callable=AsyncMock,
            return_value=full_result,
        ),
        patch(
            "codemie.rest_api.routers.project_budget_router._require_budgeting_enabled",
        ),
        pytest.raises(ExtendedHTTPException) as exc_info,
    ):
        await update_project_budget_group(group_id="group-1", payload=payload, user=user)
    assert exc_info.value.code == 403


# ---------------------------------------------------------------------------
# group update write access
# ---------------------------------------------------------------------------


def test_ensure_allowed_budget_group_update_fields_allows_categories_for_project_admin():
    from codemie.rest_api.models.project_budget import (
        ProjectBudgetGroupUpdateRequest,
        CategoryBudgetSpecUpdate,
    )
    from codemie.rest_api.routers.project_budget_router import _ensure_allowed_budget_group_update_fields

    payload = ProjectBudgetGroupUpdateRequest(categories={"platform": CategoryBudgetSpecUpdate(pct=100.0)})
    _ensure_allowed_budget_group_update_fields(project_admin_user(["project-alpha"]), payload)


@pytest.mark.parametrize(
    "field,value", [("name", "x"), ("total_amount", 5.0), ("budget_duration", "30d"), ("description", "d")]
)
def test_ensure_allowed_budget_group_update_fields_rejects_restricted_fields(field, value):
    from codemie.rest_api.models.project_budget import ProjectBudgetGroupUpdateRequest
    from codemie.rest_api.routers.project_budget_router import _ensure_allowed_budget_group_update_fields

    payload = ProjectBudgetGroupUpdateRequest(**{field: value})
    with pytest.raises(ExtendedHTTPException) as exc_info:
        _ensure_allowed_budget_group_update_fields(project_admin_user(["project-alpha"]), payload)
    assert exc_info.value.code == 403


def test_ensure_allowed_budget_group_update_fields_allows_any_field_for_maintainer():
    from codemie.rest_api.models.project_budget import ProjectBudgetGroupUpdateRequest
    from codemie.rest_api.routers.project_budget_router import _ensure_allowed_budget_group_update_fields

    payload = ProjectBudgetGroupUpdateRequest(name="new-name", total_amount=10.0)
    _ensure_allowed_budget_group_update_fields(maintainer_user(), payload)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_factory,allowed",
    [
        (maintainer_user, True),
        (admin_user, True),
        (lambda: project_admin_user(["project-alpha"]), True),
        (lambda: project_admin_user(["project-beta"]), False),
        (regular_user, False),
    ],
    ids=["maintainer", "admin", "project_admin_own", "project_admin_other", "regular_user"],
)
async def test_update_group_write_access(user_factory, allowed):
    """Only maintainers, admins, and the group project's own admins may update it."""
    from codemie.rest_api.models.project_budget import (
        ProjectBudgetGroupUpdateRequest,
        CategoryBudgetSpecUpdate,
    )
    from codemie.rest_api.routers.project_budget_router import update_project_budget_group
    from unittest.mock import AsyncMock, patch as _patch
    from contextlib import asynccontextmanager

    payload = ProjectBudgetGroupUpdateRequest(categories={"platform": CategoryBudgetSpecUpdate(pct=100.0)})
    group = SimpleNamespace(id="group-1", project_name="project-alpha", deleted_at=None)
    full_result = SimpleNamespace(group=group, categories=[], total_amount=100.0)

    mock_session = AsyncMock()

    @asynccontextmanager
    async def _session_ctx():
        yield mock_session

    patches = (
        _patch("codemie.rest_api.routers.project_budget_router.get_async_session", return_value=_session_ctx()),
        _patch(
            "codemie.rest_api.routers.project_budget_router.project_budget_service.get_project_budget_group",
            new_callable=AsyncMock,
            return_value=full_result,
        ),
        _patch(
            "codemie.rest_api.routers.project_budget_router.project_budget_service.update_project_budget_group",
            new_callable=AsyncMock,
        ),
        _patch("codemie.rest_api.routers.project_budget_router._require_budgeting_enabled"),
        _patch("codemie.rest_api.routers.project_budget_router._build_project_budget_group_response"),
    )

    if allowed:
        with ExitStack() as stack:
            for pat in patches:
                stack.enter_context(pat)
            assert (
                await update_project_budget_group(group_id="group-1", payload=payload, user=user_factory()) is not None
            )
        return

    with ExitStack() as stack:
        for pat in patches:
            stack.enter_context(pat)
        with pytest.raises(ExtendedHTTPException) as exc_info:
            await update_project_budget_group(group_id="group-1", payload=payload, user=user_factory())
    assert exc_info.value.code == 403


# ---------------------------------------------------------------------------
# member override write access (EPMCDME-15234)
# ---------------------------------------------------------------------------

_ROUTER_PATH = "codemie.rest_api.routers.project_budget_router"
_SERVICE_PATH = f"{_ROUTER_PATH}.project_budget_service"
_ACTIVE_ASSIGNMENT_LOOKUP_PATH = (
    "codemie.service.budget.project_budget_service.project_budget_assignment_repository.get_active_by_budget_id"
)
_BUDGET_ID = "proj-budget-1"
_MEMBER_ID = "member-1"
_OVERRIDE_PAYLOAD = {"allocated_max_budget": 10.0, "allocated_soft_budget": 8.0}
_DENIED_DETAILS = "You do not have permission to manage member budgets for 'P'."
_NOT_FOUND_MESSAGE = f"Project budget not found: {_BUDGET_ID}"


@dataclass(frozen=True)
class _MemberEndpoint:
    service_method: str
    invoke: Callable[[User, str], Awaitable[Any]]
    http_method: str
    http_path: str
    http_json: dict | None = None


_OVERRIDE = _MemberEndpoint(
    service_method="override_member_allocation",
    invoke=lambda user, user_id: override_member_allocation(
        budget_id=_BUDGET_ID,
        user_id=user_id,
        payload=OverrideMemberAllocationRequest(**_OVERRIDE_PAYLOAD),
        user=user,
    ),
    http_method="PATCH",
    http_path=f"/v1/admin/project-budgets/{_BUDGET_ID}/members/{_MEMBER_ID}",
    http_json=_OVERRIDE_PAYLOAD,
)
_CLEAR = _MemberEndpoint(
    service_method="clear_member_override",
    invoke=lambda user, user_id: clear_member_override(budget_id=_BUDGET_ID, user_id=user_id, user=user),
    http_method="DELETE",
    http_path=f"/v1/admin/project-budgets/{_BUDGET_ID}/members/{_MEMBER_ID}/override",
)
_MEMBER_ENDPOINTS = pytest.mark.parametrize("endpoint", [_OVERRIDE, _CLEAR], ids=["override", "clear"])

_ALLOWED_USERS = pytest.mark.parametrize(
    "user_factory",
    [lambda: project_admin_user(["P"]), maintainer_user],
    ids=["project-admin-of-p", "maintainer"],
)
_DENIED_USERS = pytest.mark.parametrize(
    "user_factory",
    [lambda: project_admin_user(["Q"]), admin_user, auditor_user, regular_user],
    ids=["project-admin-of-q", "plain-admin", "auditor", "regular-user"],
)


def _budget_lookup() -> AsyncMock:
    budget = SimpleNamespace(
        budget_id=_BUDGET_ID,
        budget_category="cli",
        budget_type="project",
        name="CLI Budget",
        description=None,
        soft_budget=20.0,
        max_budget=25.0,
        budget_duration="30d",
        budget_reset_at=None,
        is_active=True,
        provider_metadata={},
        created_by="admin-1",
        created_at=datetime(2026, 4, 23, tzinfo=UTC),
        updated_at=None,
    )
    assignment = SimpleNamespace(project_name="P", allocation_mode="equal")
    return AsyncMock(return_value=(budget, assignment, []))


def _patch_member_endpoint(
    endpoint: _MemberEndpoint,
    service_mock: AsyncMock,
    *,
    budget_exists: bool = True,
    budget_lookup: AsyncMock | None = None,
):
    active_assignment = SimpleNamespace(project_name="P") if budget_exists else None
    stack = ExitStack()
    stack.enter_context(
        patch(f"{_ROUTER_PATH}.get_async_session", side_effect=lambda: mock_session_ctx(AsyncMock())),
    )
    stack.enter_context(
        patch(_ACTIVE_ASSIGNMENT_LOOKUP_PATH, new=AsyncMock(return_value=active_assignment)),
    )
    stack.enter_context(patch(f"{_SERVICE_PATH}.get_project_budget", new=budget_lookup or _budget_lookup()))
    stack.enter_context(patch(f"{_SERVICE_PATH}.{endpoint.service_method}", new=service_mock))
    stack.enter_context(
        patch(f"{_ROUTER_PATH}.SettingsService.get_enforce_member_spend_limits", return_value=True),
    )
    return stack


async def _call_member_endpoint(
    endpoint: _MemberEndpoint,
    user: User,
    service_mock: AsyncMock,
    *,
    user_id: str = _MEMBER_ID,
    budget_exists: bool = True,
    budget_lookup: AsyncMock | None = None,
):
    with _patch_member_endpoint(endpoint, service_mock, budget_exists=budget_exists, budget_lookup=budget_lookup):
        return await endpoint.invoke(user, user_id)


@pytest.mark.parametrize(
    ("user_factory", "expected"),
    [
        (maintainer_user, True),
        (lambda: project_admin_user(["P"]), True),
        (lambda: project_admin_user(["Q"]), False),
        (admin_user, False),
        (auditor_user, False),
        (lambda: auditor_user(["P"]), True),
        (regular_user, False),
    ],
    ids=[
        "maintainer",
        "project-admin-of-p",
        "project-admin-of-q",
        "plain-admin",
        "auditor",
        "auditor-project-admin-of-p",
        "regular-user",
    ],
)
def test_can_manage_project_budget_members(user_factory, expected):
    assert _can_manage_project_budget_members(user_factory(), "P") is expected


def test_ensure_can_manage_project_budget_members_raises_403():
    user = project_admin_user(["Q"])
    with (
        patch(f"{_ROUTER_PATH}.logger") as mock_logger,
        pytest.raises(ExtendedHTTPException) as exc_info,
    ):
        _ensure_can_manage_project_budget_members(user, "P", _BUDGET_ID)

    assert exc_info.value.code == 403
    assert exc_info.value.message == "Access denied"
    assert exc_info.value.details == _DENIED_DETAILS
    mock_logger.warning.assert_called_once_with(
        f"access_denied_project_budget_members_manage: actor_user_id={user.id}, resource=P, "
        f"budget_id={_BUDGET_ID}, domain=project_budget"
    )


@pytest.mark.asyncio
@_MEMBER_ENDPOINTS
@_ALLOWED_USERS
async def test_member_override_endpoints_allow_project_admin_and_maintainer(endpoint, user_factory):
    user = user_factory()
    service_mock = AsyncMock()

    result = await _call_member_endpoint(endpoint, user, service_mock)

    assert result.budget_id == _BUDGET_ID
    service_mock.assert_awaited_once()
    assert service_mock.await_args.kwargs["actor"] is user


@pytest.mark.asyncio
@_MEMBER_ENDPOINTS
async def test_member_override_endpoints_allow_project_admin_targeting_self(endpoint):
    user = project_admin_user(["P"])
    service_mock = AsyncMock()

    await _call_member_endpoint(endpoint, user, service_mock, user_id=user.id)

    service_mock.assert_awaited_once()
    assert service_mock.await_args.kwargs["user_id"] == user.id


@pytest.mark.asyncio
@_MEMBER_ENDPOINTS
@_DENIED_USERS
async def test_member_override_endpoints_deny_without_project_write_access(endpoint, user_factory):
    service_mock = AsyncMock()

    with pytest.raises(ExtendedHTTPException) as exc_info:
        await _call_member_endpoint(endpoint, user_factory(), service_mock)

    assert exc_info.value.code == 403
    assert exc_info.value.message == "Access denied"
    assert exc_info.value.details == _DENIED_DETAILS
    service_mock.assert_not_awaited()


@pytest.mark.asyncio
@_MEMBER_ENDPOINTS
@pytest.mark.parametrize(
    "user_factory",
    [maintainer_user, lambda: project_admin_user(["P"]), lambda: project_admin_user(["Q"]), admin_user, regular_user],
    ids=["maintainer", "project-admin-of-p", "project-admin-of-q", "plain-admin", "regular-user"],
)
async def test_member_override_endpoints_return_404_without_active_project_assignment(endpoint, user_factory):
    """Unknown budgets and non-project budgets both lack an active project assignment."""
    service_mock = AsyncMock()

    with pytest.raises(ExtendedHTTPException) as exc_info:
        await _call_member_endpoint(endpoint, user_factory(), service_mock, budget_exists=False)

    assert exc_info.value.code == 404
    assert exc_info.value.message == _NOT_FOUND_MESSAGE
    service_mock.assert_not_awaited()


@pytest.mark.asyncio
@_MEMBER_ENDPOINTS
async def test_member_override_endpoints_load_full_budget_once_per_request(endpoint):
    budget_lookup = _budget_lookup()

    await _call_member_endpoint(endpoint, maintainer_user(), AsyncMock(), budget_lookup=budget_lookup)

    budget_lookup.assert_awaited_once()


@pytest.fixture
def send_member_request():
    """Send a member override request through the real router wiring and error handler.

    `router` now carries the budgetManagement router-level guard (EPMCDME-14536); these
    pre-existing tests exercise member-override authorization, not the feature gate, so pin
    the flag "on" for the duration of the request.
    """
    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(ExtendedHTTPException, extended_http_exception_handler)
    client = TestClient(app)

    def send(endpoint: _MemberEndpoint, user: User):
        app.dependency_overrides[authenticate] = lambda: user
        with patch.object(CustomerConfig, "is_feature_enabled", return_value=True):
            return client.request(endpoint.http_method, endpoint.http_path, json=endpoint.http_json)

    return send


@_MEMBER_ENDPOINTS
@_ALLOWED_USERS
def test_member_override_http_returns_refreshed_budget(send_member_request, endpoint, user_factory):
    service_mock = AsyncMock()

    with _patch_member_endpoint(endpoint, service_mock):
        response = send_member_request(endpoint, user_factory())

    assert response.status_code == 200
    assert response.json()["budget_id"] == _BUDGET_ID
    assert response.json()["project_name"] == "P"
    service_mock.assert_awaited_once()


@_MEMBER_ENDPOINTS
@_DENIED_USERS
def test_member_override_http_returns_403_without_project_write_access(send_member_request, endpoint, user_factory):
    service_mock = AsyncMock()

    with _patch_member_endpoint(endpoint, service_mock):
        response = send_member_request(endpoint, user_factory())

    assert response.status_code == 403
    assert response.json()["error"]["message"] == "Access denied"
    assert response.json()["error"]["details"] == _DENIED_DETAILS
    service_mock.assert_not_awaited()


@_MEMBER_ENDPOINTS
def test_member_override_http_returns_404_for_unknown_budget(send_member_request, endpoint):
    service_mock = AsyncMock()

    with _patch_member_endpoint(endpoint, service_mock, budget_exists=False):
        response = send_member_request(endpoint, project_admin_user(["P"]))

    assert response.status_code == 404
    assert response.json()["error"]["message"] == _NOT_FOUND_MESSAGE
    service_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# budgetManagement router-level guard (EPMCDME-14536, AR-10/AR-12)
# ---------------------------------------------------------------------------


@pytest.fixture
def budget_management_app():
    """A fresh app per test mounting both `router` and `group_router`, with the real
    exception handler so ExtendedHTTPException turns into the real HTTP status code."""
    app = FastAPI()
    app.include_router(router)
    app.include_router(group_router)
    app.add_exception_handler(ExtendedHTTPException, extended_http_exception_handler)
    return TestClient(app)


def test_router_endpoint_rejects_when_budget_management_disabled(budget_management_app):
    client = budget_management_app
    client.app.dependency_overrides[authenticate] = lambda: admin_user()

    with patch.object(CustomerConfig, "is_feature_enabled", return_value=False):
        response = client.get("/v1/admin/project-budgets")

    assert response.status_code == 403


def test_group_router_endpoint_rejects_when_budget_management_disabled(budget_management_app):
    """AR-10: `group_router` is a separate `APIRouter` object — must be independently covered."""
    client = budget_management_app
    client.app.dependency_overrides[authenticate] = lambda: admin_user()

    with patch.object(CustomerConfig, "is_feature_enabled", return_value=False):
        response = client.get("/v1/admin/project-budget-groups", params={"project_name": "P"})

    assert response.status_code == 403


def test_router_endpoint_requires_auth_before_budget_management_check(budget_management_app):
    """AR-12: no `authenticate` override — the real auth stack must answer 401, never 403."""
    client = budget_management_app

    with patch.object(CustomerConfig, "is_feature_enabled", return_value=False):
        response = client.get("/v1/admin/project-budgets")

    assert response.status_code == 401


# ---------------------------------------------------------------------------
# bulk member override
# ---------------------------------------------------------------------------

_BULK_PATH = "/v1/admin/project-budgets/member-overrides/bulk"


def _bulk_item(budget_id="b-1", user_id="u-1", max_budget=10.0, soft_budget=5.0):
    return BulkMemberOverrideItem(
        budget_id=budget_id,
        user_id=user_id,
        allocated_max_budget=max_budget,
        allocated_soft_budget=soft_budget,
    )


def _bulk_ok(item):
    return BulkMemberOverrideResult(budget_id=item.budget_id, user_id=item.user_id, status="ok")


def _bulk_failed(item, code=400, message="bad"):
    return BulkMemberOverrideResult(
        budget_id=item.budget_id, user_id=item.user_id, status="failed", code=code, message=message
    )


def _bulk_budget_lookup() -> AsyncMock:
    async def _lookup(session, budget_id):
        budget = SimpleNamespace(
            budget_id=budget_id,
            budget_category="cli",
            budget_type="project",
            name="CLI Budget",
            description=None,
            soft_budget=20.0,
            max_budget=25.0,
            budget_duration="30d",
            budget_reset_at=None,
            is_active=True,
            provider_metadata={},
            created_by="admin-1",
            created_at=datetime(2026, 4, 23, tzinfo=UTC),
            updated_at=None,
        )
        return budget, SimpleNamespace(project_name="P", allocation_mode="equal"), []

    return AsyncMock(side_effect=_lookup)


def _bulk_project_lookup(mapping: dict[str, str | Exception] | None = None) -> AsyncMock:
    mapping = mapping or {}

    async def _lookup(session, budget_id):
        value = mapping.get(budget_id, "P")
        if isinstance(value, Exception):
            raise value
        return value

    return AsyncMock(side_effect=_lookup)


def _patch_bulk(session, service_mock, project_lookup=None, budget_lookup=None):
    stack = ExitStack()
    stack.enter_context(patch(f"{_ROUTER_PATH}.get_async_session", side_effect=lambda: mock_session_ctx(session)))
    stack.enter_context(
        patch(f"{_SERVICE_PATH}.get_project_budget_project_name", new=project_lookup or _bulk_project_lookup())
    )
    stack.enter_context(patch(f"{_SERVICE_PATH}.bulk_override_member_allocations", new=service_mock))
    stack.enter_context(patch(f"{_SERVICE_PATH}.get_project_budget", new=budget_lookup or _bulk_budget_lookup()))
    stack.enter_context(patch(f"{_ROUTER_PATH}.SettingsService.get_enforce_member_spend_limits", return_value=True))
    return stack


@pytest.mark.asyncio
async def test_bulk_returns_results_in_input_order_and_touched_budgets():
    items = [_bulk_item("b-1", "u-1"), _bulk_item("b-3", "u-9"), _bulk_item("b-2", "u-2"), _bulk_item("b-1", "u-3")]
    service_mock = AsyncMock(
        return_value={0: _bulk_ok(items[0]), 1: _bulk_failed(items[1]), 2: _bulk_ok(items[2]), 3: _bulk_ok(items[3])}
    )
    budget_lookup = _bulk_budget_lookup()

    with _patch_bulk(AsyncMock(), service_mock, budget_lookup=budget_lookup):
        response = await bulk_override_member_allocations(BulkMemberOverrideRequest(items=items), maintainer_user())

    assert [(r.budget_id, r.user_id, r.status) for r in response.results] == [
        ("b-1", "u-1", "ok"),
        ("b-3", "u-9", "failed"),
        ("b-2", "u-2", "ok"),
        ("b-1", "u-3", "ok"),
    ]
    assert [b.budget_id for b in response.budgets] == ["b-1", "b-2"]
    assert [call.args[1] for call in budget_lookup.await_args_list] == ["b-1", "b-2"]
    pairs = service_mock.await_args.args[1]
    assert [(index, item.user_id) for index, item in pairs] == [(0, "u-1"), (1, "u-9"), (2, "u-2"), (3, "u-3")]
    assert service_mock.await_args.args[2].id == maintainer_user().id


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_code", [400, 404])
async def test_bulk_budgets_follow_first_appearance_when_first_item_fails(failure_code):
    items = [_bulk_item("b-1", "u-1"), _bulk_item("b-2", "u-2"), _bulk_item("b-1", "u-3"), _bulk_item("b-3", "u-4")]
    service_mock = AsyncMock(
        return_value={
            0: _bulk_failed(items[0], code=failure_code),
            1: _bulk_ok(items[1]),
            2: _bulk_ok(items[2]),
            3: _bulk_failed(items[3]),
        }
    )
    budget_lookup = _bulk_budget_lookup()

    with _patch_bulk(AsyncMock(), service_mock, budget_lookup=budget_lookup):
        response = await bulk_override_member_allocations(BulkMemberOverrideRequest(items=items), maintainer_user())

    assert [(r.budget_id, r.user_id, r.status) for r in response.results] == [
        ("b-1", "u-1", "failed"),
        ("b-2", "u-2", "ok"),
        ("b-1", "u-3", "ok"),
        ("b-3", "u-4", "failed"),
    ]
    assert response.results[0].code == failure_code
    assert [b.budget_id for b in response.budgets] == ["b-1", "b-2"]
    assert [call.args[1] for call in budget_lookup.await_args_list] == ["b-1", "b-2"]


@pytest.mark.asyncio
async def test_bulk_permission_denied_returns_403_and_service_not_called():
    items = [_bulk_item("b-1", "u-1"), _bulk_item("b-2", "u-2")]
    service_mock = AsyncMock()
    session = AsyncMock()
    project_lookup = _bulk_project_lookup({"b-1": "P", "b-2": "Q"})

    with _patch_bulk(session, service_mock, project_lookup=project_lookup):
        with pytest.raises(ExtendedHTTPException) as exc_info:
            await bulk_override_member_allocations(BulkMemberOverrideRequest(items=items), project_admin_user(["P"]))

    assert exc_info.value.code == 403
    service_mock.assert_not_awaited()
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_bulk_missing_budget_items_failed_404_others_processed():
    items = [_bulk_item("gone", "u-1"), _bulk_item("b-1", "u-2"), _bulk_item("gone", "u-3")]
    service_mock = AsyncMock(return_value={1: _bulk_ok(items[1])})
    project_lookup = _bulk_project_lookup(
        {"gone": ExtendedHTTPException(code=404, message="Project budget not found: gone")}
    )

    with _patch_bulk(AsyncMock(), service_mock, project_lookup=project_lookup):
        response = await bulk_override_member_allocations(BulkMemberOverrideRequest(items=items), maintainer_user())

    assert [(r.user_id, r.status, r.code) for r in response.results] == [
        ("u-1", "failed", 404),
        ("u-2", "ok", None),
        ("u-3", "failed", 404),
    ]
    assert response.results[0].message == "Project budget not found: gone"
    pairs = service_mock.await_args.args[1]
    assert [(index, item.user_id) for index, item in pairs] == [(1, "u-2")]
    assert [b.budget_id for b in response.budgets] == ["b-1"]


@pytest.mark.asyncio
async def test_bulk_all_failed_returns_200_empty_budgets():
    items = [_bulk_item("b-1", "u-1"), _bulk_item("b-1", "u-2")]
    service_mock = AsyncMock(return_value={0: _bulk_failed(items[0]), 1: _bulk_failed(items[1], 404, "missing")})
    budget_lookup = _bulk_budget_lookup()

    with _patch_bulk(AsyncMock(), service_mock, budget_lookup=budget_lookup):
        response = await bulk_override_member_allocations(BulkMemberOverrideRequest(items=items), maintainer_user())

    assert [r.status for r in response.results] == ["failed", "failed"]
    assert response.budgets == []
    budget_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_bulk_commits_once():
    items = [_bulk_item("b-1", "u-1"), _bulk_item("b-2", "u-2")]
    service_mock = AsyncMock(return_value={0: _bulk_ok(items[0]), 1: _bulk_ok(items[1])})
    session = AsyncMock()

    with _patch_bulk(session, service_mock):
        await bulk_override_member_allocations(BulkMemberOverrideRequest(items=items), maintainer_user())

    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()


@pytest.fixture
def send_bulk_request():
    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(ExtendedHTTPException, extended_http_exception_handler)
    client = TestClient(app)

    def send(body: dict, user: User | None = None):
        app.dependency_overrides[authenticate] = lambda: user or maintainer_user()
        with patch.object(CustomerConfig, "is_feature_enabled", return_value=True):
            return client.post(_BULK_PATH, json=body)

    return send


def _bulk_body(count: int = 1, **overrides) -> dict:
    item = {"budget_id": "b-1", "user_id": "u-1", "allocated_max_budget": 10.0, "allocated_soft_budget": 5.0}
    item.update(overrides)
    return {"items": [{**item, "user_id": f"u-{i}"} for i in range(count)]}


def test_bulk_http_returns_results_and_budgets(send_bulk_request):
    item = _bulk_item("b-1", "u-0")
    service_mock = AsyncMock(return_value={0: _bulk_ok(item)})

    with _patch_bulk(AsyncMock(), service_mock):
        response = send_bulk_request(_bulk_body())

    assert response.status_code == 200
    assert response.json()["results"] == [{"budget_id": "b-1", "user_id": "u-0", "status": "ok"}]
    assert [b["budget_id"] for b in response.json()["budgets"]] == ["b-1"]


@pytest.mark.parametrize(
    "body",
    [
        {"items": []},
        _bulk_body(1001),
        _bulk_body(1, allocated_max_budget=-1.0),
        _bulk_body(1, allocated_soft_budget=-1.0),
    ],
    ids=["zero-items", "over-1000-items", "negative-max", "negative-soft"],
)
def test_bulk_422_for_zero_items_over_1000_and_negative_amounts(send_bulk_request, body):
    service_mock = AsyncMock()

    with _patch_bulk(AsyncMock(), service_mock):
        response = send_bulk_request(body)

    assert response.status_code == 422
    service_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# bulk member override clear
# ---------------------------------------------------------------------------


def _clear_item(budget_id="b-1", user_id="u-1"):
    return BulkMemberOverrideClearItem(budget_id=budget_id, user_id=user_id)


def _patch_bulk_clear(session, service_mock, project_lookup=None, budget_lookup=None, delete_mock=None):
    stack = ExitStack()
    stack.enter_context(
        patch(
            f"{_ROUTER_PATH}.BulkMemberOverrideClearRunner.delete_override_budgets",
            new=delete_mock or AsyncMock(),
        )
    )
    stack.enter_context(patch(f"{_ROUTER_PATH}.get_async_session", side_effect=lambda: mock_session_ctx(session)))
    stack.enter_context(
        patch(f"{_SERVICE_PATH}.get_project_budget_project_name", new=project_lookup or _bulk_project_lookup())
    )
    stack.enter_context(patch(f"{_SERVICE_PATH}.bulk_clear_member_overrides", new=service_mock))
    stack.enter_context(patch(f"{_SERVICE_PATH}.get_project_budget", new=budget_lookup or _bulk_budget_lookup()))
    stack.enter_context(patch(f"{_ROUTER_PATH}.SettingsService.get_enforce_member_spend_limits", return_value=True))
    return stack


@pytest.mark.asyncio
async def test_bulk_clear_forbidden_for_non_admin():
    items = [_clear_item("b-1", "u-1"), _clear_item("b-2", "u-2")]
    service_mock = AsyncMock()
    session = AsyncMock()
    project_lookup = _bulk_project_lookup({"b-1": "P", "b-2": "Q"})

    with _patch_bulk_clear(session, service_mock, project_lookup=project_lookup):
        with pytest.raises(ExtendedHTTPException) as exc_info:
            await bulk_clear_member_overrides(BulkMemberOverrideClearRequest(items=items), project_admin_user(["P"]))

    assert exc_info.value.code == 403
    service_mock.assert_not_awaited()
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_bulk_clear_unknown_budget_is_per_item_404():
    items = [_clear_item("gone", "u-1"), _clear_item("b-1", "u-2")]
    service_mock = AsyncMock(return_value=({1: _bulk_ok(items[1])}, []))
    project_lookup = _bulk_project_lookup(
        {"gone": ExtendedHTTPException(code=404, message="Project budget not found: gone")}
    )

    with _patch_bulk_clear(AsyncMock(), service_mock, project_lookup=project_lookup):
        response = await bulk_clear_member_overrides(BulkMemberOverrideClearRequest(items=items), maintainer_user())

    assert [(r.user_id, r.status, r.code) for r in response.results] == [("u-1", "failed", 404), ("u-2", "ok", None)]
    assert response.results[0].message == "Project budget not found: gone"
    pairs = service_mock.await_args.args[1]
    assert [(index, item.user_id) for index, item in pairs] == [(1, "u-2")]


@pytest.mark.asyncio
async def test_bulk_clear_results_in_input_order_and_budgets_only_with_ok():
    items = [_clear_item("b-1", "u-1"), _clear_item("b-3", "u-9"), _clear_item("b-2", "u-2"), _clear_item("b-1", "u-3")]
    service_mock = AsyncMock(
        return_value=(
            {0: _bulk_ok(items[0]), 1: _bulk_failed(items[1]), 2: _bulk_ok(items[2]), 3: _bulk_ok(items[3])},
            [],
        )
    )
    budget_lookup = _bulk_budget_lookup()
    session = AsyncMock()

    with _patch_bulk_clear(session, service_mock, budget_lookup=budget_lookup):
        response = await bulk_clear_member_overrides(BulkMemberOverrideClearRequest(items=items), maintainer_user())

    assert [(r.budget_id, r.user_id, r.status) for r in response.results] == [
        ("b-1", "u-1", "ok"),
        ("b-3", "u-9", "failed"),
        ("b-2", "u-2", "ok"),
        ("b-1", "u-3", "ok"),
    ]
    assert [b.budget_id for b in response.budgets] == ["b-1", "b-2"]
    assert [call.args[1] for call in budget_lookup.await_args_list] == ["b-1", "b-2"]
    assert service_mock.await_args.args[2].id == maintainer_user().id
    session.commit.assert_awaited_once()


def test_bulk_clear_http_delete_with_json_body():
    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(ExtendedHTTPException, extended_http_exception_handler)
    app.dependency_overrides[authenticate] = maintainer_user
    service_mock = AsyncMock(return_value=({0: _bulk_ok(_clear_item("b-1", "u-0"))}, []))

    with (
        _patch_bulk_clear(AsyncMock(), service_mock),
        patch.object(CustomerConfig, "is_feature_enabled", return_value=True),
    ):
        response = TestClient(app).request(
            "DELETE", _BULK_PATH, json={"items": [{"budget_id": "b-1", "user_id": "u-0"}]}
        )

    assert response.status_code == 200
    assert response.json()["results"] == [{"budget_id": "b-1", "user_id": "u-0", "status": "ok"}]
    assert [b["budget_id"] for b in response.json()["budgets"]] == ["b-1"]


@pytest.mark.asyncio
async def test_bulk_clear_deletes_override_budgets_after_commit_before_response():
    items = [_clear_item("b-1", "u-1"), _clear_item("b-1", "u-2")]
    calls = []
    session = AsyncMock()
    session.commit = AsyncMock(side_effect=lambda: calls.append("commit"))
    service_mock = AsyncMock(return_value=({0: _bulk_ok(items[0]), 1: _bulk_ok(items[1])}, ["ovr-1", "ovr-2"]))
    delete_mock = AsyncMock(side_effect=lambda ids: calls.append(("delete", list(ids))))
    lookup = _bulk_budget_lookup()

    async def _budget_lookup(*args):
        calls.append("budget")
        return await lookup(*args)

    budget_lookup = AsyncMock(side_effect=_budget_lookup)

    with _patch_bulk_clear(session, service_mock, budget_lookup=budget_lookup, delete_mock=delete_mock):
        await bulk_clear_member_overrides(BulkMemberOverrideClearRequest(items=items), maintainer_user())

    assert calls == ["commit", ("delete", ["ovr-1", "ovr-2"]), "budget"]


@pytest.mark.asyncio
async def test_bulk_clear_failed_commit_deletes_no_override_budget():
    items = [_clear_item("b-1", "u-1")]
    session = AsyncMock()
    session.commit = AsyncMock(side_effect=RuntimeError("commit failed"))
    service_mock = AsyncMock(return_value=({0: _bulk_ok(items[0])}, ["ovr-1"]))
    delete_mock = AsyncMock()

    with _patch_bulk_clear(session, service_mock, delete_mock=delete_mock):
        with pytest.raises(RuntimeError, match="commit failed"):
            await bulk_clear_member_overrides(BulkMemberOverrideClearRequest(items=items), maintainer_user())

    delete_mock.assert_not_awaited()


def test_bulk_clear_failed_after_commit_delete_still_returns_committed_results():
    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(ExtendedHTTPException, extended_http_exception_handler)
    app.dependency_overrides[authenticate] = maintainer_user
    service_mock = AsyncMock(return_value=({0: _bulk_ok(_clear_item("b-1", "u-0"))}, ["ovr-0"]))
    delete_mock = AsyncMock(side_effect=RuntimeError("provider down"))

    with (
        _patch_bulk_clear(AsyncMock(), service_mock, delete_mock=delete_mock),
        patch.object(CustomerConfig, "is_feature_enabled", return_value=True),
        patch(f"{_ROUTER_PATH}.logger") as logger,
    ):
        response = TestClient(app, raise_server_exceptions=False).request(
            "DELETE", _BULK_PATH, json={"items": [{"budget_id": "b-1", "user_id": "u-0"}]}
        )

    assert response.status_code == 200
    assert response.json()["results"] == [{"budget_id": "b-1", "user_id": "u-0", "status": "ok"}]
    assert [b["budget_id"] for b in response.json()["budgets"]] == ["b-1"]
    logger.warning.assert_called_once_with(
        "budget_event=bulk_override_after_commit_failed component=project_budget_router error=RuntimeError"
    )
