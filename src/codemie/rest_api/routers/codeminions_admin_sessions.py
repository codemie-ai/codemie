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

"""Admin endpoints for CodeMinions access, sessions, bulk actions, and isolated events/approvals.

Three routers live here:
- ``access_router`` (``/v1/admin/codeminions``): auth-first multi-role ``GET /access``.
- ``router`` (``/v1/admin/codeminions/sessions``): auth-first multi-role paged sessions, single stop/revoke,
  and bulk preview/execute/status/retry.
- ``events_approvals_router`` (``/v1/admin/codeminions/sessions``): structurally isolated flag-first,
  global-admin-only ``/{session_id}/events`` and ``/{session_id}/approvals``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.codeminions import ApprovalState
from codemie.rest_api.models.codeminions_admin import (
    AdminAccessResponse,
    AdminOutcome,
    AdminSessionActionRequest,
    AdminSessionActionResponse,
    AdminSessionItem,
    AdminSessionListResponse,
    BulkExecuteRequest,
    BulkOperationListResponse,
    BulkOperationResponse,
    BulkPreviewRequest,
    BulkPreviewResponse,
    BulkRetryRequest,
)
from codemie.rest_api.routers.codeminions_admin_errors import map_codeminions_admin_http_error
from codemie.rest_api.security.codeminions_admin_access import (
    AdminAccessContext,
    require_codeminions_admin_read,
    require_codeminions_admin_write,
    require_codeminions_fresh_global_admin,
)
from codemie.rest_api.security.codeminions_gate import require_codeminions_enabled
from codemie.service.codeminions import wiring
from codemie.service.codeminions.approvals import ApprovalService, ApprovalView
from codemie.service.codeminions.channel.outbox import STOP_KIND
from codemie.service.codeminions.runtime import CodeMinionsRuntime, codeminions_runtime
from codemie.service.codeminions.sessions.admin_actions import AdminSessionActions
from codemie.service.codeminions.sessions.admin_audit import emit_codeminions_admin_audit
from codemie.service.codeminions.sessions.admin_queries import AdminQueryService
from codemie.service.codeminions.sessions.errors import BulkOperationNotFound
from codemie.service.codeminions.sessions.messages import EventPage, SessionMessages
from codemie.service.codeminions.sessions.service import (
    CodeMinionsSessionError,
    CodeMinionsSessionService,
    CodeMinionsUnavailable,
)
from codemie.service.codeminions.sessions.user_kinds import ADMIN_STATUS_VALUES

_VALID_STATUSES = frozenset(ADMIN_STATUS_VALUES)

access_router = APIRouter(
    tags=["CodeMinions"],
    prefix="/v1/admin/codeminions",
)

events_approvals_router = APIRouter(
    tags=["CodeMinions"],
    prefix="/v1/admin/codeminions/sessions",
    dependencies=[
        Depends(require_codeminions_enabled),
        Depends(require_codeminions_fresh_global_admin),
    ],
)

router = APIRouter(
    tags=["CodeMinions"],
    prefix="/v1/admin/codeminions/sessions",
)


def session_service(
    runtime: Annotated[CodeMinionsRuntime | None, Depends(codeminions_runtime)],
) -> CodeMinionsSessionService:
    """Overridable in tests through ``app.dependency_overrides``."""
    return wiring.session_service(runtime)


def approval_service(
    runtime: Annotated[CodeMinionsRuntime | None, Depends(codeminions_runtime)],
) -> ApprovalService:
    """Carries the notice hook: a decision writes its ``session.approval`` row and resumes the session.

    Overridable in tests through ``app.dependency_overrides``."""
    return wiring.approval_service(runtime)


ApprovalServiceDep = Annotated[ApprovalService, Depends(approval_service)]


def session_messages(
    runtime: Annotated[CodeMinionsRuntime | None, Depends(codeminions_runtime)],
) -> SessionMessages:
    """Overridable in tests through ``app.dependency_overrides``."""
    return wiring.session_messages(runtime)


SessionMessagesDep = Annotated[SessionMessages, Depends(session_messages)]


def admin_queries_service(
    runtime: Annotated[CodeMinionsRuntime | None, Depends(codeminions_runtime)],
) -> AdminQueryService:
    """Overridable in tests through ``app.dependency_overrides``."""
    return wiring.admin_queries(runtime)


AdminQueriesDep = Annotated[AdminQueryService, Depends(admin_queries_service)]


def admin_actions_service(
    runtime: Annotated[CodeMinionsRuntime | None, Depends(codeminions_runtime)],
) -> AdminSessionActions:
    """Overridable in tests through ``app.dependency_overrides``."""
    return wiring.admin_actions(runtime)


AdminActionsDep = Annotated[AdminSessionActions, Depends(admin_actions_service)]

AdminReadDep = Annotated[AdminAccessContext, Depends(require_codeminions_admin_read)]
AdminWriteDep = Annotated[AdminAccessContext, Depends(require_codeminions_admin_write)]


def _http_error(exc: CodeMinionsSessionError) -> ExtendedHTTPException:
    return map_codeminions_admin_http_error(exc)


def _validate_statuses(statuses: list[str] | None) -> None:
    if not statuses:
        return
    invalid = [s for s in statuses if s not in _VALID_STATUSES]
    if invalid:
        raise ExtendedHTTPException(
            code=422,
            message="Invalid status filter",
            details={"code": "invalid_status"},
        )


# ---------------------------------------------------------------------------
# Access route
# ---------------------------------------------------------------------------


@access_router.get("/access")
def get_access(access: AdminReadDep, queries: AdminQueriesDep) -> AdminAccessResponse:
    return queries.get_access(access)


# ---------------------------------------------------------------------------
# Auth-first sessions and bulk routes (/bulk/* declared before /{session_id})
# ---------------------------------------------------------------------------


@router.get("")
def list_sessions(  # noqa: PLR0913
    access: AdminReadDep,
    queries: AdminQueriesDep,
    page: Annotated[int, Query(ge=0)] = 0,
    per_page: Annotated[int, Query(ge=1, le=100)] = 20,
    project: str | None = None,
    unassigned: bool | None = None,
    initiator: str | None = None,
    codeminion: str | None = None,
    status: Annotated[list[str] | None, Query()] = None,
    revoked: bool | None = None,
    started_from: datetime | None = None,
    started_to: datetime | None = None,
    session_id: str | None = None,
) -> AdminSessionListResponse:
    _validate_statuses(status)
    return queries.list_sessions(
        access,
        page=page,
        per_page=per_page,
        project=project,
        unassigned=unassigned,
        initiator=initiator,
        codeminion=codeminion,
        statuses=status,
        revoked=revoked,
        started_from=started_from,
        started_to=started_to,
        session_id=session_id,
    )


@router.get("/bulk")
async def list_bulk_operations(
    access: AdminWriteDep,
    actions: AdminActionsDep,
    active: bool = True,
) -> BulkOperationListResponse:
    try:
        return await actions.list_bulk_operations(access, active_only=active)
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc


@router.post("/bulk/preview")
async def preview_bulk(
    access: AdminWriteDep,
    actions: AdminActionsDep,
    body: BulkPreviewRequest,
) -> BulkPreviewResponse:
    if body.scope == "selected" and not body.session_ids:
        raise ExtendedHTTPException(
            code=422,
            message="session_ids is required when scope is 'selected'",
            details={"code": "invalid_bulk_request"},
        )
    if body.scope != "filtered" and body.excluded_session_ids:
        raise ExtendedHTTPException(
            code=422,
            message="excluded_session_ids is only supported when scope is 'filtered'",
            details={"code": "invalid_bulk_request"},
        )
    if body.filters is not None:
        _validate_statuses(body.filters.statuses)
    try:
        return await actions.preview_bulk(
            access,
            action=body.action,
            scope=body.scope,
            session_ids=body.session_ids,
            excluded_session_ids=body.excluded_session_ids,
            filters=body.filters,
        )
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc


@router.post("/bulk/execute")
async def execute_bulk(
    access: AdminWriteDep,
    actions: AdminActionsDep,
    body: BulkExecuteRequest,
    page: Annotated[int, Query(ge=0)] = 0,
    per_page: Annotated[int, Query(ge=1, le=100)] = 100,
) -> BulkOperationResponse:
    try:
        return await actions.execute_bulk(
            access,
            operation_id=body.operation_id,
            reason=body.reason,
            page=page,
            per_page=per_page,
        )
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc


@router.get("/bulk/{operation_id}")
async def get_bulk_status(
    operation_id: str,
    access: AdminWriteDep,
    actions: AdminActionsDep,
    page: Annotated[int, Query(ge=0)] = 0,
    per_page: Annotated[int, Query(ge=1, le=100)] = 100,
    outcome: AdminOutcome | None = None,
) -> BulkOperationResponse:
    try:
        return await actions.get_bulk_status(
            access,
            operation_id=operation_id,
            page=page,
            per_page=per_page,
            outcome=outcome,
        )
    except BulkOperationNotFound as exc:
        emit_codeminions_admin_audit(
            actor_user_id=access.user_id,
            actor_email=access.actor_email,
            actor_display_name=access.actor_display_name,
            action="bulk.status",
            target_type="bulk_operation",
            target_id=operation_id,
            outcome="denied",
            reason="not_accessible",
        )
        raise _http_error(exc) from exc
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc


@router.post("/bulk/{operation_id}/retry")
async def retry_bulk(
    operation_id: str,
    access: AdminWriteDep,
    actions: AdminActionsDep,
    body: BulkRetryRequest | None = None,
    page: Annotated[int, Query(ge=0)] = 0,
    per_page: Annotated[int, Query(ge=1, le=100)] = 100,
) -> BulkOperationResponse:
    try:
        return await actions.retry_bulk(
            access,
            operation_id=operation_id,
            reason=body.reason if body else None,
            page=page,
            per_page=per_page,
        )
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc


@router.get("/{session_id}")
def get_session(
    session_id: str,
    access: AdminReadDep,
    queries: AdminQueriesDep,
) -> AdminSessionItem:
    item = queries.get_session(access, session_id)
    if item is None:
        emit_codeminions_admin_audit(
            actor_user_id=access.user_id,
            actor_email=access.actor_email,
            actor_display_name=access.actor_display_name,
            action="session.get",
            target_type="session",
            target_id=session_id,
            outcome="denied",
            reason="not_accessible",
        )
        raise ExtendedHTTPException(code=404, message="Session not found", details={"code": "not_found"})
    return item


@router.post("/{session_id}/stop")
async def stop_session(
    session_id: str,
    access: AdminWriteDep,
    actions: AdminActionsDep,
    body: AdminSessionActionRequest | None = None,
) -> AdminSessionActionResponse:
    reason = body.reason if body else None
    try:
        return await actions.stop(access, session_id, reason=reason)
    except CodeMinionsUnavailable as exc:
        emit_codeminions_admin_audit(
            actor_user_id=access.user_id,
            actor_email=access.actor_email,
            actor_display_name=access.actor_display_name,
            action=STOP_KIND,
            target_type="session",
            target_id=session_id,
            outcome="failed",
            reason="provider_unavailable",
        )
        raise _http_error(exc) from exc
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc


@router.post("/{session_id}/revoke")
async def revoke_session(
    session_id: str,
    access: AdminWriteDep,
    actions: AdminActionsDep,
    body: AdminSessionActionRequest | None = None,
) -> AdminSessionActionResponse:
    reason = body.reason if body else None
    try:
        return await actions.revoke(access, session_id, reason=reason)
    except CodeMinionsUnavailable as exc:
        emit_codeminions_admin_audit(
            actor_user_id=access.user_id,
            actor_email=access.actor_email,
            actor_display_name=access.actor_display_name,
            action="session.revoke",
            target_type="session",
            target_id=session_id,
            outcome="failed",
            reason="provider_unavailable",
        )
        raise _http_error(exc) from exc
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc


# ---------------------------------------------------------------------------
# Structurally isolated flag-first, global-admin-only events & approvals
# ---------------------------------------------------------------------------


@events_approvals_router.get("/{session_id}/events")
def list_events(
    session_id: str,
    service: SessionMessagesDep,
    cursor: str | None = None,
    limit: int | None = None,
) -> EventPage:
    try:
        return service.events(session_id, cursor, limit)
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc


@events_approvals_router.get("/{session_id}/approvals")
def list_approvals(
    session_id: str,
    service: ApprovalServiceDep,
    state: ApprovalState = ApprovalState.PENDING,
) -> list[ApprovalView]:
    try:
        return service.list(session_id, state)
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc
