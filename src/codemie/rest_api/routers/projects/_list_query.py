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

"""Query parameters of ``GET /v1/projects`` as one dependency.

The HTTP parameters stay flat; this class groups them into the repository's filter and paging objects.
No ``from __future__ import annotations`` here: FastAPI resolves a dependency class's annotations without this
module's globals, so they must be real objects.
"""

from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Query
from pydantic import BeforeValidator

from codemie.repository.application_repository import ProjectListFilters, ProjectListPage
from codemie.rest_api.security.user import User
from codemie.service.budget.budget_enums import BudgetCategory
from codemie.service.project import cli_analytics_policy


def _drop_blank_query_values(values: list[str] | None) -> list[str] | None:
    """Drop empty repeated query values so `?param=` means no filter."""
    if values is None:
        return None
    kept = [value for value in values if value.strip()]
    return kept or None


@dataclass
class ProjectListQuery:
    """The query parameters of the project list, in the order the OpenAPI document lists them."""

    search: Annotated[
        str | None,
        Query(
            description=(
                "Search by display name (falling back to technical name when unset) or "
                "description (substring match, visibility-filtered)"
            ),
        ),
    ] = None
    page: Annotated[int, Query(ge=0, description="Page number (0-indexed)")] = 0
    per_page: Annotated[int, Query(ge=10, le=100, description="Items per page (10-100)")] = 20
    include_counters: Annotated[
        bool,
        Query(
            description=(
                "Include per-project resource counters (assistants, workflows, integrations, datasources, skills)"
            ),
        ),
    ] = True
    include_spending: Annotated[bool, Query(description="Include compact spending summary for manageable projects")] = (
        False
    )
    include_budgets: Annotated[
        bool, Query(description="Include compact assigned budget summaries for project rows")
    ] = False
    has_assigned_budgets: Annotated[
        bool, Query(description="Return only projects with at least one active assigned project budget")
    ] = False
    cli_analytics_enabled: Annotated[
        bool | None,
        Query(
            description=(
                "Filter by the CLI analytics setting: true returns only projects with it enabled, false only "
                "projects with it disabled. Limited to projects whose setting the requester may see "
                "(global admins and maintainers, and project admins of their own projects). Omit for no filter."
            ),
        ),
    ] = None
    budget_category: Annotated[
        BudgetCategory | None,
        Query(
            description=(
                "Select which projects are listed: those with an active budget in this category. "
                "Does not affect the budget rows returned for each listed project."
            )
        ),
    ] = None
    sort_by: Annotated[
        Literal["name", "created_at"] | None,
        Query(description="Sort field; ignored when search is active (relevance ordering takes precedence)"),
    ] = None
    sort_order: Annotated[Literal["asc", "desc"], Query(description="Sort direction")] = "asc"
    cost_center_ids: Annotated[
        list[UUID] | None,
        Query(description="Return projects assigned to any of these cost centers"),
        BeforeValidator(_drop_blank_query_values),
    ] = None

    @property
    def budget_category_value(self) -> str | None:
        return self.budget_category.value if self.budget_category is not None else None

    def filters(self, user: User) -> ProjectListFilters:
        return ProjectListFilters(
            search=self.search,
            has_assigned_budgets=self.has_assigned_budgets,
            budget_category=self.budget_category_value,
            cost_center_ids=self.cost_center_ids,
            cli_analytics=cli_analytics_policy.list_filter(user, self.cli_analytics_enabled),
        )

    def paging(self) -> ProjectListPage:
        return ProjectListPage(
            page=self.page,
            per_page=self.per_page,
            sort_by=self.sort_by,
            sort_order=self.sort_order,
            include_counters=self.include_counters,
        )
