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

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from codemie.clients.postgres import get_async_session, get_session
from codemie.repository.application_repository import application_repository
from codemie.rest_api.models.cost_center import (
    CostCenterCreateRequest,
    CostCenterDetailResponse,
    CostCenterResponse,
    CostCenterUpdateRequest,
    LinkedProjectResponse,
    PaginatedCostCenterListResponse,
    PaginationInfo,
)
from codemie.rest_api.security.authentication import (
    admin_access_only,
    admin_or_maintainer_or_auditor_access,
    authenticate,
)
from codemie.rest_api.security.user import User
from codemie.service.budget.cost_center_budget_summary import (
    CostCenterBudgetSummary,
    get_cost_center_budget_summary,
    get_project_budget_summaries,
)
from codemie.service.budget.budget_enums import BudgetCategory
from codemie.service.cost_center_service import cost_center_service
from codemie.service.user.creator_names import lookup_creator_names


class LinkedProjectBudgetItem(BaseModel):
    """One budget category of a project. The reset period is exposed per project (each project has exactly one);
    it is never aggregated across projects, and no reset date is returned."""

    budget_category: BudgetCategory
    budget_duration: str | None = None
    soft_budget: float
    max_budget: float
    member_count: int
    allocated_member_budget_total: float
    current_spending: float | None = None
    spend_unavailable: bool = False
    spend_partial: bool = False
    spend_missing_amount: float | None = None
    excluded_count: int = 0
    unsynced_count: int = 0


class LinkedProjectBudgetSummary(BaseModel):
    project_name: str
    budget_state: Literal["assigned", "unassigned"]
    current_spending: float | None = None
    budget_limit: float | None = None
    total_percent: float | None = None
    spend_unavailable: bool = False
    spend_partial: bool = False
    spend_missing_amount: float | None = None
    budgets: list[LinkedProjectBudgetItem]


router = APIRouter(
    tags=["Cost Centers"],
    prefix="/v1/admin/cost-centers",
    dependencies=[],
)


def _serialize_cost_centers(session, cost_centers):
    project_counts = {
        cost_center.id: application_repository.count_active_projects_by_cost_center_id(session, cost_center.id)
        for cost_center in cost_centers
    }
    return [
        CostCenterResponse(
            id=cost_center.id,
            name=cost_center.name,
            description=cost_center.description,
            created_by=cost_center.created_by,
            created_at=cost_center.date,
            project_count=project_counts[cost_center.id],
        )
        for cost_center in cost_centers
    ]


@router.post("", response_model=CostCenterResponse, status_code=201)
def create_cost_center(
    payload: CostCenterCreateRequest,
    user: User = Depends(authenticate),
    _: None = Depends(admin_access_only),
):
    with get_session() as session:
        cost_center = cost_center_service.create(
            session,
            user=user,
            name=payload.name,
            description=payload.description,
        )
        session.commit()
        session.refresh(cost_center)
        return _serialize_cost_centers(session, [cost_center])[0]


@router.get("", response_model=PaginatedCostCenterListResponse)
async def list_cost_centers(
    search: str | None = Query(default=None),
    page: int = Query(default=0, ge=0),
    per_page: int = Query(default=20, ge=10, le=100),
    user: User = Depends(authenticate),
    _: None = Depends(admin_or_maintainer_or_auditor_access),
):
    def _load_page() -> tuple[list[CostCenterResponse], int]:
        with get_session() as session:
            cost_centers, total = cost_center_service.list_paginated(
                session,
                user=user,
                search=search,
                page=page,
                per_page=per_page,
            )
            return _serialize_cost_centers(session, cost_centers), total

    data, total = await run_in_threadpool(_load_page)
    creator_names = await lookup_creator_names((item.created_by for item in data), exact_ids=True)
    return PaginatedCostCenterListResponse(
        data=[item.model_copy(update={"created_by_name": creator_names.get(item.created_by)}) for item in data],
        pagination=PaginationInfo(total=total, page=page, per_page=per_page),
    )


@router.get("/{costCenterId}", response_model=CostCenterDetailResponse)
# The path segment is camelCase for API compatibility; the handler argument stays snake_case via Path(alias=...),
# so Sonar S8411 (path parameter missing from signature) is a false positive here.
async def get_cost_center_detail(  # NOSONAR
    cost_center_id: UUID = Path(alias="costCenterId"),
    user: User = Depends(authenticate),
    _: None = Depends(admin_or_maintainer_or_auditor_access),
):
    def _load_detail() -> CostCenterDetailResponse:
        with get_session() as session:
            cost_center = cost_center_service.get_for_read_or_404(session, user=user, cost_center_id=cost_center_id)
            projects = application_repository.list_projects_by_cost_center_id(session, cost_center.id)
            member_counts = application_repository.get_project_member_counts_bulk(
                session, [project.name for project in projects]
            )
            linked_projects = [
                LinkedProjectResponse(
                    name=project.name,
                    display_name=project.display_name,
                    description=project.description,
                    project_type=project.project_type,
                    created_by=project.created_by,
                    created_at=project.date,
                    user_count=member_counts.get(project.name, (0, 0))[0],
                    admin_count=member_counts.get(project.name, (0, 0))[1],
                    cost_center_id=project.cost_center_id,
                    cost_center_name=cost_center.name,
                )
                for project in projects
            ]
            response = _serialize_cost_centers(session, [cost_center])[0]
            return CostCenterDetailResponse(**response.model_dump(), projects=linked_projects)

    response = await run_in_threadpool(_load_detail)
    # One batched lookup for the cost center's creator and every linked project's creator.
    creator_names = await lookup_creator_names(
        [response.created_by, *(project.created_by for project in response.projects)], exact_ids=True
    )
    return response.model_copy(
        update={
            "created_by_name": creator_names.get(response.created_by),
            "projects": [
                project.model_copy(update={"created_by_name": creator_names.get(project.created_by)})
                for project in response.projects
            ],
        }
    )


@router.get("/{costCenterId}/budget-rollup", response_model=CostCenterBudgetSummary)
async def get_cost_center_budget_rollup(
    cost_center_id: UUID = Path(alias="costCenterId"),
    user: User = Depends(authenticate),
    _: None = Depends(admin_or_maintainer_or_auditor_access),
):
    def _resolve_cost_center_name() -> str:
        with get_session() as session:
            return cost_center_service.get_for_read_or_404(session, user=user, cost_center_id=cost_center_id).name

    cost_center_name = await run_in_threadpool(_resolve_cost_center_name)

    async with get_async_session() as async_session:
        project_names = await application_repository.aget_project_names_by_cost_center_name(
            async_session, cost_center_name
        )
    return await get_cost_center_budget_summary(project_names)


@router.get("/{costCenterId}/project-budgets", response_model=list[LinkedProjectBudgetSummary])
async def get_cost_center_project_budgets(
    cost_center_id: Annotated[UUID, Path(alias="costCenterId")],
    user: Annotated[User, Depends(authenticate)],
    _: Annotated[None, Depends(admin_or_maintainer_or_auditor_access)],
) -> list[LinkedProjectBudgetSummary]:
    def _resolve_cost_center_name() -> str:
        with get_session() as session:
            return cost_center_service.get_for_read_or_404(session, user=user, cost_center_id=cost_center_id).name

    cost_center_name = await run_in_threadpool(_resolve_cost_center_name)

    async with get_async_session() as async_session:
        project_names = await application_repository.aget_project_names_by_cost_center_name(
            async_session, cost_center_name
        )
    summaries = await get_project_budget_summaries(project_names)
    return [
        LinkedProjectBudgetSummary(
            project_name=name,
            budget_state="assigned" if assigned else "unassigned",
            **summary.model_dump(),
        )
        for name, (assigned, summary) in summaries.items()
    ]


@router.patch("/{costCenterId}", response_model=CostCenterResponse)
def update_cost_center(
    payload: CostCenterUpdateRequest,
    cost_center_id: UUID = Path(alias="costCenterId"),
    user: User = Depends(authenticate),
    _: None = Depends(admin_access_only),
):
    with get_session() as session:
        cost_center = cost_center_service.update(
            session,
            user=user,
            cost_center_id=cost_center_id,
            description=payload.description,
        )
        session.commit()
        session.refresh(cost_center)
        return _serialize_cost_centers(session, [cost_center])[0]


@router.delete("/{costCenterId}", status_code=204)
def delete_cost_center(
    cost_center_id: UUID = Path(alias="costCenterId"),
    user: User = Depends(authenticate),
    _: None = Depends(admin_access_only),
):
    with get_session() as session:
        cost_center_service.delete(session, user=user, cost_center_id=cost_center_id)
        session.commit()
