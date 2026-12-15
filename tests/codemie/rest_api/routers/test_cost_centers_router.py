# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from decimal import Decimal

import pytest
from fastapi.routing import APIRoute

from codemie.configs.customer_config import CustomerConfig
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.cost_center import CostCenterCreateRequest

from codemie.repository.project_budget_repository import (
    ProjectAssignedBudgetSummaryRow,
)
from codemie.rest_api.routers.cost_centers import (
    create_cost_center,
    get_cost_center_detail,
    list_cost_centers,
    router,
)
from codemie.rest_api.security.user import User
from codemie.service.budget.budget_enums import BudgetCategory, SyncStatus
from codemie.service.spend.coverage import SpendResult
from codemie.service.budget.cost_center_budget_summary import (
    CostCenterAssignedBudgetSummary,
    CostCenterBudgetSummary,
)


def _super_admin() -> User:
    return User(id="admin-1", username="admin", email="admin@example.com", is_admin=True)


class TestCostCenterRouter:
    @patch("codemie.rest_api.routers.cost_centers.get_session")
    @patch("codemie.rest_api.routers.cost_centers.application_repository")
    @patch("codemie.rest_api.routers.cost_centers.cost_center_service")
    def test_create_cost_center(
        self,
        mock_cost_center_service,
        mock_application_repository,
        mock_get_session,
    ):
        mock_session = MagicMock()
        mock_get_session.return_value.__enter__.return_value = mock_session
        mock_application_repository.count_active_projects_by_cost_center_id.return_value = 0
        cost_center = SimpleNamespace(
            id=uuid4(),
            name="epm-cdme",
            description="Core platform",
            created_by="admin-1",
            date=datetime(2026, 3, 19, tzinfo=UTC),
        )
        mock_cost_center_service.create.return_value = cost_center

        response = create_cost_center(
            payload=CostCenterCreateRequest(name="epm-cdme", description="Core platform"),
            user=_super_admin(),
            _=None,
        )

        mock_cost_center_service.create.assert_called_once()
        assert response.name == "epm-cdme"
        assert response.project_count == 0

    @patch("codemie.rest_api.routers.cost_centers.lookup_creator_names", new=AsyncMock(return_value={}))
    @patch("codemie.rest_api.routers.cost_centers.get_session")
    @patch("codemie.rest_api.routers.cost_centers.application_repository")
    @patch("codemie.rest_api.routers.cost_centers.cost_center_service")
    def test_list_cost_centers(
        self,
        mock_cost_center_service,
        mock_application_repository,
        mock_get_session,
    ):
        mock_session = MagicMock()
        mock_get_session.return_value.__enter__.return_value = mock_session
        mock_application_repository.count_active_projects_by_cost_center_id.return_value = 0
        cost_center = SimpleNamespace(
            id=uuid4(),
            name="epm-cdme",
            description="Core platform",
            created_by="admin-1",
            date=datetime(2026, 3, 19, tzinfo=UTC),
        )
        mock_cost_center_service.list_paginated.return_value = ([cost_center], 1)

        import asyncio

        response = asyncio.run(list_cost_centers(search="epm", page=0, per_page=20, user=_super_admin(), _=None))

        assert response.pagination.total == 1
        assert response.data[0].name == "epm-cdme"

    @patch("codemie.rest_api.routers.cost_centers.lookup_creator_names", new=AsyncMock(return_value={}))
    @patch("codemie.rest_api.routers.cost_centers.get_session")
    @patch("codemie.rest_api.routers.cost_centers.application_repository")
    @patch("codemie.rest_api.routers.cost_centers.cost_center_service")
    def test_get_cost_center_detail(
        self,
        mock_cost_center_service,
        mock_application_repository,
        mock_get_session,
    ):
        mock_session = MagicMock()
        mock_get_session.return_value.__enter__.return_value = mock_session
        cost_center_id = uuid4()
        cost_center = SimpleNamespace(
            id=cost_center_id,
            name="epm-cdme",
            description="Core platform",
            created_by="admin-1",
            date=datetime(2026, 3, 19, tzinfo=UTC),
        )
        project = SimpleNamespace(
            name="data-pipeline",
            display_name=None,
            description="Analytics pipeline",
            project_type="shared",
            created_by="user-1",
            date=datetime(2026, 3, 19, tzinfo=UTC),
            cost_center_id=cost_center_id,
        )
        mock_cost_center_service.get_for_read_or_404.return_value = cost_center
        mock_application_repository.list_projects_by_cost_center_id.return_value = [project]
        mock_application_repository.get_project_member_counts_bulk.return_value = {"data-pipeline": (3, 1)}
        mock_application_repository.count_active_projects_by_cost_center_id.return_value = 1

        import asyncio

        response = asyncio.run(get_cost_center_detail(cost_center_id=cost_center_id, user=_super_admin(), _=None))

        assert response.id == cost_center_id
        assert response.project_count == 1
        assert response.projects[0].cost_center_name == "epm-cdme"


class TestCostCenterBudgetRollup:
    @patch("codemie.rest_api.routers.cost_centers.get_cost_center_budget_summary")
    @patch("codemie.rest_api.routers.cost_centers.get_async_session")
    @patch("codemie.rest_api.routers.cost_centers.application_repository")
    @patch("codemie.rest_api.routers.cost_centers.get_session")
    @patch("codemie.rest_api.routers.cost_centers.cost_center_service")
    def test_get_cost_center_budget_rollup_sums_linked_projects(
        self,
        mock_cost_center_service,
        mock_get_session,
        mock_application_repository,
        mock_get_async_session,
        mock_get_cost_center_budget_summary,
    ):
        import asyncio

        from codemie.rest_api.routers.cost_centers import get_cost_center_budget_rollup

        cost_center_id = uuid4()
        mock_get_session.return_value.__enter__.return_value = MagicMock()
        mock_cost_center_service.get_for_read_or_404.return_value = SimpleNamespace(id=cost_center_id, name="epm-cdme")
        mock_get_async_session.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
        mock_get_async_session.return_value.__aexit__ = AsyncMock(return_value=False)
        mock_application_repository.aget_project_names_by_cost_center_name = AsyncMock(
            return_value=["proj-a", "proj-b"]
        )
        expected = CostCenterBudgetSummary(
            current_spending=15.0,
            budget_limit=60.0,
            total_percent=25.0,
            budgets=[
                CostCenterAssignedBudgetSummary(
                    budget_category=BudgetCategory.PLATFORM,
                    soft_budget=25.0,
                    max_budget=50.0,
                    member_count=3,
                    allocated_member_budget_total=25.0,
                )
            ],
        )
        mock_get_cost_center_budget_summary.return_value = expected

        response = asyncio.run(
            get_cost_center_budget_rollup(cost_center_id=cost_center_id, user=_super_admin(), _=None)
        )

        mock_application_repository.aget_project_names_by_cost_center_name.assert_awaited_once_with(
            mock_get_async_session.return_value.__aenter__.return_value, "epm-cdme"
        )
        mock_get_cost_center_budget_summary.assert_called_once()
        assert response.budget_limit == 60.0
        assert response.budgets[0].budget_category == BudgetCategory.PLATFORM

    @patch("codemie.rest_api.routers.cost_centers.get_cost_center_budget_summary")
    @patch("codemie.rest_api.routers.cost_centers.get_async_session")
    @patch("codemie.rest_api.routers.cost_centers.application_repository")
    @patch("codemie.rest_api.routers.cost_centers.get_session")
    @patch("codemie.rest_api.routers.cost_centers.cost_center_service")
    def test_get_cost_center_budget_rollup_zero_for_no_linked_projects(
        self,
        mock_cost_center_service,
        mock_get_session,
        mock_application_repository,
        mock_get_async_session,
        mock_get_cost_center_budget_summary,
    ):
        import asyncio

        from codemie.rest_api.routers.cost_centers import get_cost_center_budget_rollup

        cost_center_id = uuid4()
        mock_get_session.return_value.__enter__.return_value = MagicMock()
        mock_cost_center_service.get_for_read_or_404.return_value = SimpleNamespace(id=cost_center_id, name="epm-cdme")
        mock_get_async_session.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
        mock_get_async_session.return_value.__aexit__ = AsyncMock(return_value=False)
        mock_application_repository.aget_project_names_by_cost_center_name = AsyncMock(return_value=[])
        zero_summary = CostCenterBudgetSummary(current_spending=0.0, budget_limit=None, total_percent=0.0, budgets=[])
        mock_get_cost_center_budget_summary.return_value = zero_summary

        response = asyncio.run(
            get_cost_center_budget_rollup(cost_center_id=cost_center_id, user=_super_admin(), _=None)
        )

        assert response.budgets == []
        assert response.budget_limit is None

    @patch("codemie.rest_api.routers.cost_centers.get_async_session")
    @patch("codemie.rest_api.routers.cost_centers.application_repository")
    @patch("codemie.rest_api.routers.cost_centers.get_session")
    @patch("codemie.rest_api.routers.cost_centers.cost_center_service")
    def test_get_cost_center_budget_rollup_rejects_when_budget_management_disabled_but_cost_centers_enabled(
        self,
        mock_cost_center_service,
        mock_get_session,
        mock_application_repository,
        mock_get_async_session,
    ):
        """AC2: costCenters being enabled is no longer sufficient — budgetManagement is its own
        gate, enforced by get_cost_center_budget_summary()'s own chokepoint (not mocked here)."""
        import asyncio

        from codemie.rest_api.routers.cost_centers import get_cost_center_budget_rollup

        cost_center_id = uuid4()
        mock_get_session.return_value.__enter__.return_value = MagicMock()
        mock_cost_center_service.get_for_read_or_404.return_value = SimpleNamespace(id=cost_center_id, name="epm-cdme")
        mock_get_async_session.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
        mock_get_async_session.return_value.__aexit__ = AsyncMock(return_value=False)
        mock_application_repository.aget_project_names_by_cost_center_name = AsyncMock(return_value=["proj-a"])

        def _is_feature_enabled(self, feature_key: str) -> bool:
            return feature_key == "costCenters"

        with patch.object(CustomerConfig, "is_feature_enabled", _is_feature_enabled):
            with pytest.raises(ExtendedHTTPException) as exc:
                asyncio.run(get_cost_center_budget_rollup(cost_center_id=cost_center_id, user=_super_admin(), _=None))

        assert exc.value.code == 403


def _route_dependency_calls() -> dict[tuple[str, str], set[str]]:
    return {
        (route.path, method): {dependency.call.__name__ for dependency in route.dependant.dependencies}
        for route in router.routes
        if isinstance(route, APIRoute)
        for method in route.methods or []
    }


def test_cost_center_read_routes_admit_auditor():
    calls_by_route = _route_dependency_calls()
    read_routes = [
        ("/v1/admin/cost-centers", "GET"),
        ("/v1/admin/cost-centers/{costCenterId}", "GET"),
        ("/v1/admin/cost-centers/{costCenterId}/budget-rollup", "GET"),
        ("/v1/admin/cost-centers/{costCenterId}/project-budgets", "GET"),
    ]

    for route_key in read_routes:
        calls = calls_by_route[route_key]
        # EPMCDME-17380: auditors get read-only access to cost centers
        assert "admin_or_maintainer_or_auditor_access" in calls, route_key
        assert "admin_access_only" not in calls, route_key


def test_cost_center_write_routes_stay_admin_only():
    calls_by_route = _route_dependency_calls()
    write_routes = [
        ("/v1/admin/cost-centers", "POST"),
        ("/v1/admin/cost-centers/{costCenterId}", "PATCH"),
        ("/v1/admin/cost-centers/{costCenterId}", "DELETE"),
    ]

    for route_key in write_routes:
        calls = calls_by_route[route_key]
        assert "admin_access_only" in calls, route_key
        assert "admin_or_maintainer_or_auditor_access" not in calls, route_key


class TestCostCenterProjectBudgets:
    @patch("codemie.rest_api.routers.cost_centers.get_async_session")
    @patch("codemie.rest_api.routers.cost_centers.application_repository")
    @patch("codemie.rest_api.routers.cost_centers.get_session")
    @patch("codemie.rest_api.routers.cost_centers.cost_center_service", autospec=True)
    def test_each_project_gets_its_own_budget_figures_and_reset_period(
        self,
        mock_cost_center_service,
        mock_get_session,
        mock_application_repository,
        mock_get_async_session,
    ):
        import asyncio
        import json

        from codemie.rest_api.routers.cost_centers import get_cost_center_project_budgets

        def row(project_name, max_budget, duration, spend, member_count=1, category=BudgetCategory.PLATFORM.value):
            return ProjectAssignedBudgetSummaryRow(
                project_name=project_name,
                budget_id=f"budget-{project_name}-{category}",
                name=f"{category} budget",
                budget_category=category,
                soft_budget=max_budget / 2,
                max_budget=max_budget,
                budget_duration=duration,
                budget_reset_at=None,
                provider_sync_status=SyncStatus.OK.value,
                member_count=member_count,
                allocated_member_budget_total=max_budget / 2,
            ), SpendResult(figure=Decimal(str(spend)))

        # Different reset durations: the old rollup-for-everyone logic dropped one project's rows.
        assigned = {
            "alpha": [
                row("alpha", 600.0, "30d", 412.5, member_count=4),
                row("alpha", 250.0, "30d", 96.2, member_count=2, category=BudgetCategory.CLI.value),
            ],
            "beta": [row("beta", 300.0, "7d", 87.4, member_count=1)],
        }

        cost_center_id = uuid4()
        mock_get_session.return_value.__enter__.return_value = MagicMock()
        mock_cost_center_service.get_for_read_or_404.return_value = SimpleNamespace(id=cost_center_id, name="epm-cdme")
        mock_get_async_session.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
        mock_get_async_session.return_value.__aexit__ = AsyncMock(return_value=False)
        mock_application_repository.aget_project_names_by_cost_center_name = AsyncMock(
            return_value=["alpha", "beta", "gamma"]
        )

        spend_mock = AsyncMock(return_value=(assigned, {}))
        with patch("codemie.service.budget.cost_center_budget_summary.project_budget_spend", new=spend_mock):
            response = asyncio.run(
                get_cost_center_project_budgets(cost_center_id=cost_center_id, user=_super_admin(), _=None)
            )

        assert [entry.project_name for entry in response] == ["alpha", "beta", "gamma"]
        alpha, beta, gamma = response
        assert (alpha.budget_state, beta.budget_state, gamma.budget_state) == ("assigned", "assigned", "unassigned")
        assert alpha.budget_limit == 850.0
        assert alpha.current_spending == 508.7
        # Member counts come straight from each project's own rows — no second query.
        assert {b.budget_category.value: b.member_count for b in alpha.budgets} == {"platform": 4, "cli": 2}
        assert beta.budget_limit == 300.0
        assert beta.current_spending == 87.4
        assert [b.member_count for b in beta.budgets] == [1]
        assert gamma.budget_limit is None
        assert gamma.budgets == []
        # One ledger read for every project, not one per project.
        spend_mock.assert_awaited_once_with(["alpha", "beta", "gamma"])
        dumped = json.dumps([entry.model_dump(mode="json") for entry in response])
        for forbidden in ("budget_reset_at", "next_reset_at"):
            assert forbidden not in dumped
        # Each project's own reset period is exposed per budget; unassigned projects carry none.
        assert [b.budget_duration for b in alpha.budgets] == ["30d", "30d"]
        assert [b.budget_duration for b in beta.budgets] == ["7d"]
        assert "budget_duration" not in gamma.model_dump()

    @patch("codemie.rest_api.routers.cost_centers.get_cost_center_budget_summary")
    @patch("codemie.rest_api.routers.cost_centers.get_async_session")
    @patch("codemie.rest_api.routers.cost_centers.application_repository")
    @patch("codemie.rest_api.routers.cost_centers.get_session")
    @patch("codemie.rest_api.routers.cost_centers.cost_center_service", autospec=True)
    def test_returns_empty_list_for_cost_center_without_projects(
        self,
        mock_cost_center_service,
        mock_get_session,
        mock_application_repository,
        mock_get_async_session,
        mock_get_cost_center_budget_summary,
    ):
        import asyncio

        from codemie.rest_api.routers.cost_centers import get_cost_center_project_budgets

        cost_center_id = uuid4()
        mock_get_session.return_value.__enter__.return_value = MagicMock()
        mock_cost_center_service.get_for_read_or_404.return_value = SimpleNamespace(id=cost_center_id, name="epm-cdme")
        mock_get_async_session.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
        mock_get_async_session.return_value.__aexit__ = AsyncMock(return_value=False)
        mock_application_repository.aget_project_names_by_cost_center_name = AsyncMock(return_value=[])
        mock_get_cost_center_budget_summary.side_effect = AssertionError("helper must not run")

        response = asyncio.run(
            get_cost_center_project_budgets(cost_center_id=cost_center_id, user=_super_admin(), _=None)
        )

        assert response == []
        mock_get_cost_center_budget_summary.assert_not_called()

    @patch("codemie.rest_api.routers.cost_centers.get_cost_center_budget_summary")
    @patch("codemie.rest_api.routers.cost_centers.application_repository")
    @patch("codemie.rest_api.routers.cost_centers.get_session")
    @patch("codemie.rest_api.routers.cost_centers.cost_center_service", autospec=True)
    def test_access_check_runs_before_project_lookup(
        self,
        mock_cost_center_service,
        mock_get_session,
        mock_application_repository,
        mock_get_cost_center_budget_summary,
    ):
        import asyncio

        from codemie.core.exceptions import ExtendedHTTPException
        from codemie.rest_api.routers.cost_centers import get_cost_center_project_budgets

        mock_get_session.return_value.__enter__.return_value = MagicMock()
        mock_cost_center_service.get_for_read_or_404.side_effect = ExtendedHTTPException(code=404, message="not found")
        mock_application_repository.aget_project_names_by_cost_center_name = AsyncMock(return_value=["alpha"])

        with pytest.raises(ExtendedHTTPException):
            asyncio.run(get_cost_center_project_budgets(cost_center_id=uuid4(), user=_super_admin(), _=None))

        mock_application_repository.aget_project_names_by_cost_center_name.assert_not_awaited()
        mock_get_cost_center_budget_summary.assert_not_called()


class TestCostCenterProjectBudgetsWithRealHelper:
    @patch("codemie.rest_api.routers.cost_centers.get_async_session")
    @patch("codemie.rest_api.routers.cost_centers.application_repository")
    @patch("codemie.rest_api.routers.cost_centers.get_session")
    @patch("codemie.rest_api.routers.cost_centers.cost_center_service", autospec=True)
    def test_unsynced_assignment_stays_assigned_and_no_assignment_is_unassigned(
        self,
        mock_cost_center_service,
        mock_get_session,
        mock_application_repository,
        mock_get_async_session,
    ):
        import asyncio

        from codemie.rest_api.routers.cost_centers import get_cost_center_project_budgets

        def assignment_row(project_name: str, sync_status: str) -> ProjectAssignedBudgetSummaryRow:
            return ProjectAssignedBudgetSummaryRow(
                project_name=project_name,
                budget_id=f"budget-{project_name}",
                name="platform budget",
                budget_category=BudgetCategory.PLATFORM.value,
                soft_budget=25.0,
                max_budget=50.0,
                budget_duration="monthly",
                budget_reset_at=None,
                provider_sync_status=sync_status,
                member_count=3,
                allocated_member_budget_total=25.0,
            )

        assignments = {
            "assigned-ok": [assignment_row("assigned-ok", SyncStatus.OK.value)],
            "filtered-only": [assignment_row("filtered-only", SyncStatus.PENDING.value)],
        }

        cost_center_id = uuid4()
        mock_get_session.return_value.__enter__.return_value = MagicMock()
        mock_cost_center_service.get_for_read_or_404.return_value = SimpleNamespace(id=cost_center_id, name="epm-cdme")
        mock_get_async_session.return_value.__aenter__ = AsyncMock(return_value=MagicMock())
        mock_get_async_session.return_value.__aexit__ = AsyncMock(return_value=False)
        mock_application_repository.aget_project_names_by_cost_center_name = AsyncMock(
            return_value=["assigned-ok", "filtered-only", "unassigned"]
        )

        with (
            patch(
                "codemie.service.budget.cost_center_budget_summary.project_budget_spend",
                new=AsyncMock(
                    return_value=(
                        {n: [(r, SpendResult(figure=Decimal("15"))) for r in rs] for n, rs in assignments.items()},
                        {},
                    )
                ),
            ),
        ):
            response = asyncio.run(
                get_cost_center_project_budgets(cost_center_id=cost_center_id, user=_super_admin(), _=None)
            )

        assert [entry.project_name for entry in response] == ["assigned-ok", "filtered-only", "unassigned"]
        # filtered-only has an assignment whose sync is pending: still assigned (its figures are unavailable),
        # unlike a project with no assignment at all.
        assert [entry.budget_state for entry in response] == ["assigned", "assigned", "unassigned"]
        assert response[0].budget_limit == 50.0
        assert len(response[0].budgets) == 1
        assert [(b.unsynced_count, b.max_budget) for b in response[1].budgets] == [(1, 0.0)]
        assert response[1].budget_limit == 0.0
        assert response[2].budgets == []
        assert response[2].total_percent is None
