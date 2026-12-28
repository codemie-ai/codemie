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

"""Platform-admin cohort API (EPMCDME-19240).

The admin dependency is attached at router level so no route, including ones added later,
can skip it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from codemie.clients.postgres import get_async_session
from codemie.configs import config
from codemie.configs.customer_config import customer_config
from codemie.core.exceptions import ExtendedHTTPException, NotFoundException
from codemie.repository.user_enrichment_repository import COHORT_ATTRIBUTES, user_enrichment_repository
from codemie.rest_api.security.authentication import admin_access_only, authenticate
from codemie.service.cohort import cohort_service
from codemie.service.llm.model_access_context import COHORT_FEATURE

router = APIRouter(
    prefix="/v1/admin",
    tags=["Cohorts"],
    dependencies=[Depends(authenticate), Depends(admin_access_only)],
)

DISTINCT_VALUES_LIMIT = 50
COHORT_NOT_FOUND = "Cohort not found"


def _attribute_filters(
    country: Annotated[list[str] | None, Query()] = None,
    job_title: Annotated[list[str] | None, Query()] = None,
    primary_skill: Annotated[list[str] | None, Query()] = None,
    job_title_group: Annotated[list[str] | None, Query()] = None,
) -> dict[str, list[str]]:
    """The enrichment attribute query filters, keeping only the attributes that have values."""
    filters = {
        "country": country,
        "job_title": job_title,
        "primary_skill": primary_skill,
        "job_title_group": job_title_group,
    }
    return {attribute: values for attribute, values in filters.items() if values}


@dataclass
class Paging:
    page: int
    per_page: int


def _paging(
    page: Annotated[int, Query(ge=0)] = 0,
    per_page: Annotated[int, Query(ge=1, le=100)] = 20,
) -> Paging:
    return Paging(page=page, per_page=per_page)


# Sub-dependency query params follow the endpoint's own, so filters then paging keeps the documented order.
AttributeFilters = Annotated[dict[str, list[str]], Depends(_attribute_filters)]
PagingParams = Annotated[Paging, Depends(_paging)]


class EnrichmentUserItem(BaseModel):
    """Only what the user picker needs; other enrichment columns are not exposed.

    Every platform user is listed; the enrichment fields are empty for a user Enrichment has no row for.
    """

    email: str
    name: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    country: str | None = None
    job_title: str | None = None
    primary_skill: str | None = None
    job_title_group: str | None = None
    in_cohort: bool = False


class EnrichmentUserListResponse(BaseModel):
    """in_cohort_total counts the matching users who are members of the requested cohort."""

    items: list[EnrichmentUserItem]
    total: int
    in_cohort_total: int = 0
    page: int
    per_page: int


class EnrichmentValuesResponse(BaseModel):
    attribute: str
    values: list[str]


@router.get("/enrichment-users")
async def list_enrichment_users(
    filters: AttributeFilters,
    paging: PagingParams,
    q: Annotated[str | None, Query(max_length=200)] = None,
    cohort_id: Annotated[str | None, Query()] = None,
) -> EnrichmentUserListResponse:
    """Users to choose from. With cohort_id, that cohort's members are marked and come first."""
    if not _cohorts_enabled():
        return EnrichmentUserListResponse(items=[], total=0, page=paging.page, per_page=paging.per_page)
    async with get_async_session() as session:
        if cohort_id:
            found = await user_enrichment_repository.search_users_for_cohort(
                session, cohort_id, q, filters, paging.page, paging.per_page
            )
            rows, total, member_total = found.rows, found.total, found.member_total
        else:
            rows, total = await user_enrichment_repository.search_users(
                session, q, filters, paging.page, paging.per_page
            )
            member_total = 0
    return EnrichmentUserListResponse(
        items=[EnrichmentUserItem.model_validate(row, from_attributes=True) for row in rows],
        total=total,
        in_cohort_total=member_total,
        page=paging.page,
        per_page=paging.per_page,
    )


@router.get("/enrichment-values")
async def list_enrichment_values(
    attribute: Annotated[str, Query()],
    q: Annotated[str | None, Query(max_length=200)] = None,
) -> EnrichmentValuesResponse:
    if attribute not in COHORT_ATTRIBUTES:
        raise ExtendedHTTPException(
            code=status.HTTP_400_BAD_REQUEST,
            message="Unsupported attribute",
            details=f"attribute must be one of: {', '.join(COHORT_ATTRIBUTES)}",
        )
    if not _cohorts_enabled():
        return EnrichmentValuesResponse(attribute=attribute, values=[])
    async with get_async_session() as session:
        values = await user_enrichment_repository.distinct_values(session, attribute, q, DISTINCT_VALUES_LIMIT)
    return EnrichmentValuesResponse(attribute=attribute, values=values)


class _CohortSelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filters: dict[str, list[str]] = Field(default_factory=dict)
    exceptions: list[str] = Field(default_factory=list, max_length=config.COHORT_MAX_SELECTION)
    chosen_ids: list[str] = Field(default_factory=list, max_length=config.COHORT_MAX_SELECTION)

    @field_validator("filters")
    @classmethod
    def _bound_filter_values(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        if sum(len(v) for v in value.values()) > config.COHORT_MAX_SELECTION:
            raise ValueError(f"filters may hold at most {config.COHORT_MAX_SELECTION} values in total")
        return value

    def selection(self) -> cohort_service.CohortSelection:
        return cohort_service.CohortSelection(self.filters, self.exceptions, self.chosen_ids)


class CreateCohortRequest(_CohortSelectionRequest):
    """Selection rule only: filters minus exceptions plus chosen ids. No user list is accepted."""

    name: str = Field(min_length=1, max_length=200)


class EditCohortRequest(_CohortSelectionRequest):
    """Changes to the current members: users matching the filters are added, exceptions are removed and chosen ids
    are added. Without a name the cohort keeps its name."""

    name: str | None = Field(default=None, min_length=1, max_length=200)


ENFORCEMENT_DISABLED_NOTICE = "Cohort model enforcement is disabled on this deployment"


def _cohorts_enabled() -> bool:
    return customer_config.is_feature_enabled(COHORT_FEATURE)


def _enforcement_fields() -> dict[str, bool | str | None]:
    """AC13: tell admins whether the cohort limit is applied while features:cohortsEnabled is off."""
    enabled = _cohorts_enabled()
    return {
        "model_enforcement_enabled": enabled,
        "model_enforcement_notice": None if enabled else ENFORCEMENT_DISABLED_NOTICE,
    }


COHORTS_OFF_MESSAGE = "Cohorts are switched off on this deployment"


def _require_cohorts_enabled() -> None:
    """AC13 gate for the writes: with features:cohortsEnabled off no cohort is read or changed (501)."""
    if not _cohorts_enabled():
        raise ExtendedHTTPException(
            code=status.HTTP_501_NOT_IMPLEMENTED, message=COHORTS_OFF_MESSAGE, details=ENFORCEMENT_DISABLED_NOTICE
        )


def _disabled_fields() -> dict[str, bool | str]:
    """AC13: with features:cohortsEnabled off the cohort reads return nothing and read nothing."""
    return {"model_enforcement_enabled": False, "model_enforcement_notice": ENFORCEMENT_DISABLED_NOTICE}


class CohortStatusResponse(BaseModel):
    id: str
    name: str
    status: str
    failure_reason: str | None = None
    member_count: int = 0
    model_enforcement_enabled: bool = True
    model_enforcement_notice: str | None = None


def _refused_request(error: cohort_service.CohortValidationError) -> ExtendedHTTPException:
    if isinstance(error, cohort_service.DuplicateCohortNameError):
        return ExtendedHTTPException(
            code=status.HTTP_409_CONFLICT, message="Cohort name already in use", details=str(error)
        )
    return ExtendedHTTPException(code=status.HTTP_400_BAD_REQUEST, message="Invalid cohort request", details=str(error))


@router.post("/cohorts", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(_require_cohorts_enabled)])
async def create_cohort(request: CreateCohortRequest, background_tasks: BackgroundTasks) -> CohortStatusResponse:
    """Validate, store the cohort as Creating and build its members in the background."""
    selection = request.selection()
    async with get_async_session() as session:
        try:
            cohort = await cohort_service.create_cohort(session, request.name, selection)
        except cohort_service.CohortValidationError as e:
            raise _refused_request(e) from e
        # Read the ORM object before the session closes: once detached, its attributes cannot load.
        response = CohortStatusResponse(
            id=cohort.id,
            name=cohort.name,
            status=cohort.status,
            failure_reason=cohort.failure_reason,
            member_count=cohort.member_count,
            **_enforcement_fields(),
        )
    background_tasks.add_task(cohort_service.run_creation, response.id, selection)
    return response


@router.patch("/cohorts/{cohort_id}", dependencies=[Depends(_require_cohorts_enabled)])
async def edit_cohort(cohort_id: str, request: EditCohortRequest) -> CohortStatusResponse:
    """Change a Ready custom cohort's name and members at once; its models stay. Predefined: 400."""
    async with get_async_session() as session:
        try:
            saved = await cohort_service.edit_cohort(session, cohort_id, request.selection(), name=request.name)
        except NotFoundException as e:
            raise ExtendedHTTPException(code=status.HTTP_404_NOT_FOUND, message=COHORT_NOT_FOUND, details=str(e)) from e
        except cohort_service.CohortValidationError as e:
            raise _refused_request(e) from e
    return CohortStatusResponse(**vars(saved), **_enforcement_fields())


class UserCohortResponseItem(BaseModel):
    id: str
    name: str
    type: Literal["custom", "predefined"]
    models: list[str] | None = None
    default_model: str | None = None


class UserCohortsResponse(BaseModel):
    items: list[UserCohortResponseItem]
    model_enforcement_enabled: bool = True
    model_enforcement_notice: str | None = None


class SetModelsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    models: list[str]
    # Optional here so a missing default gets the service's 400 message rather than a 422.
    default_model: str | None = None


class CohortModelsResponse(BaseModel):
    id: str
    models: list[str]
    default_model: str
    model_enforcement_enabled: bool = True
    model_enforcement_notice: str | None = None


# Declared before /cohorts/{cohort_id} so "by-user" is not read as a cohort id.
@router.get("/cohorts/by-user")
async def cohorts_by_user(email: Annotated[str, Query(min_length=1, max_length=320)]) -> UserCohortsResponse:
    """Cohorts that contain the email, each with its allowed model list and default (null when none assigned)."""
    if not _cohorts_enabled():
        return UserCohortsResponse(items=[], **_disabled_fields())
    async with get_async_session() as session:
        items = await cohort_service.cohorts_for_user(session, email)
    return UserCohortsResponse(items=[UserCohortResponseItem(**vars(i)) for i in items], **_enforcement_fields())


@router.put("/cohorts/{cohort_id}/models", dependencies=[Depends(_require_cohorts_enabled)])
async def set_cohort_models(cohort_id: str, request: SetModelsRequest) -> CohortModelsResponse:
    """Replace the cohort's allowed models and default model (catalog names; a model is stored as its deployment
    name, a router as its own name). Not enforced here."""
    async with get_async_session() as session:
        try:
            saved = await cohort_service.set_models(session, cohort_id, request.models, request.default_model)
        except NotFoundException as e:
            raise ExtendedHTTPException(code=status.HTTP_404_NOT_FOUND, message=COHORT_NOT_FOUND, details=str(e)) from e
        except cohort_service.CohortValidationError as e:
            raise ExtendedHTTPException(
                code=status.HTTP_400_BAD_REQUEST, message="Invalid models request", details=str(e)
            ) from e
    return CohortModelsResponse(
        id=cohort_id, models=saved.models, default_model=saved.default_model, **_enforcement_fields()
    )


@router.delete(
    "/cohorts/{cohort_id}/models",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(_require_cohorts_enabled)],
)
async def clear_cohort_models(cohort_id: str) -> None:
    """Remove the cohort's model assignment and its default (also clears an orphaned predefined one)."""
    async with get_async_session() as session:
        try:
            await cohort_service.clear_models(session, cohort_id)
        except NotFoundException as e:
            raise ExtendedHTTPException(code=status.HTTP_404_NOT_FOUND, message=COHORT_NOT_FOUND, details=str(e)) from e


@router.delete(
    "/cohorts/{cohort_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(_require_cohorts_enabled)]
)
async def delete_cohort(cohort_id: str) -> None:
    """Delete a custom cohort in any status, with its members and model assignment. Predefined: 400."""
    async with get_async_session() as session:
        try:
            await cohort_service.delete_cohort(session, cohort_id)
        except NotFoundException as e:
            raise ExtendedHTTPException(code=status.HTTP_404_NOT_FOUND, message=COHORT_NOT_FOUND, details=str(e)) from e
        except cohort_service.CohortValidationError as e:
            raise ExtendedHTTPException(
                code=status.HTTP_400_BAD_REQUEST, message="Cohort cannot be deleted", details=str(e)
            ) from e


class CohortListEntry(BaseModel):
    id: str
    name: str
    type: Literal["custom", "predefined"]
    attributes: dict[str, str | None]
    member_count: int
    models: list[str] | None = None
    status: str | None = None
    failure_reason: str | None = None
    mixed_values: dict[str, list[str]] = Field(default_factory=dict)
    default_model: str | None = None


class CohortDetailResponse(CohortListEntry):
    model_enforcement_enabled: bool = True
    model_enforcement_notice: str | None = None


@router.get("/cohorts/{cohort_id}")
async def get_cohort(cohort_id: str) -> CohortDetailResponse:
    """One custom or predefined cohort in its list shape; also polled for a custom cohort's creation status.

    With Cohorts switched off no cohort is read: 404 saying Cohorts is off."""
    if not _cohorts_enabled():
        raise ExtendedHTTPException(
            code=status.HTTP_404_NOT_FOUND, message=COHORTS_OFF_MESSAGE, details=ENFORCEMENT_DISABLED_NOTICE
        )
    async with get_async_session() as session:
        try:
            item = await cohort_service.get_cohort(session, cohort_id)
        except NotFoundException as e:
            raise ExtendedHTTPException(code=status.HTTP_404_NOT_FOUND, message=COHORT_NOT_FOUND, details=str(e)) from e
    return CohortDetailResponse(**vars(item), **_enforcement_fields())


class OrphanedAssignmentEntry(BaseModel):
    id: str
    attribute: str
    value: str
    models: list[str]
    default_model: str | None = None


class CohortListResponse(BaseModel):
    items: list[CohortListEntry]
    total: int
    page: int
    per_page: int
    orphaned: list[OrphanedAssignmentEntry]
    model_enforcement_enabled: bool = True
    model_enforcement_notice: str | None = None


class CohortMemberEntry(BaseModel):
    email: str
    first_name: str | None = None
    last_name: str | None = None
    country: str | None = None
    job_title: str | None = None
    primary_skill: str | None = None
    job_title_group: str | None = None


class CohortMembersResponse(BaseModel):
    items: list[CohortMemberEntry]
    total: int
    page: int
    per_page: int
    model_enforcement_enabled: bool = True
    model_enforcement_notice: str | None = None


@router.get("/cohorts")
async def list_cohorts(
    filters: AttributeFilters,
    paging: PagingParams,
    type: Annotated[list[Literal["custom", "predefined"]] | None, Query()] = None,  # noqa: A002 - public name
    q: Annotated[str | None, Query(max_length=200)] = None,
) -> CohortListResponse:
    """Predefined and custom cohorts merged, ordered by (name, id), zero-based paged; q searches the name."""
    if not _cohorts_enabled():
        return CohortListResponse(
            items=[], total=0, page=paging.page, per_page=paging.per_page, orphaned=[], **_disabled_fields()
        )
    async with get_async_session() as session:
        result = await cohort_service.list_cohorts(
            session,
            types=type,
            filters=filters,
            q=q,
            page=paging.page,
            per_page=paging.per_page,
        )
    return CohortListResponse(
        items=[CohortListEntry(**vars(item)) for item in result.items],
        total=result.total,
        page=paging.page,
        per_page=paging.per_page,
        orphaned=[OrphanedAssignmentEntry(**vars(o)) for o in result.orphaned],
        **_enforcement_fields(),
    )


@router.get("/cohorts/{cohort_id}/members")
async def list_cohort_members(
    cohort_id: str,
    q: Annotated[str | None, Query(max_length=200)] = None,
    page: Annotated[int, Query(ge=0)] = 0,
    per_page: Annotated[int, Query(ge=1, le=100)] = 20,
) -> CohortMembersResponse:
    """Members of a custom (snapshot) or predefined (live) cohort; a Failed or Creating cohort has none."""
    if not _cohorts_enabled():
        return CohortMembersResponse(items=[], total=0, page=page, per_page=per_page, **_disabled_fields())
    async with get_async_session() as session:
        try:
            result = await cohort_service.list_members(session, cohort_id, text=q, page=page, per_page=per_page)
        except NotFoundException as e:
            raise ExtendedHTTPException(code=status.HTTP_404_NOT_FOUND, message=COHORT_NOT_FOUND, details=str(e)) from e
    return CohortMembersResponse(
        items=[CohortMemberEntry(**vars(item)) for item in result.items],
        total=result.total,
        page=page,
        per_page=per_page,
        **_enforcement_fields(),
    )
