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

"""Admin endpoints of CodeMinions sessions under ``/v1/admin/codeminions`` (C135: read, stop and revoke only).

Dependency order is the contract: the flag gate answers 404 before authentication runs, so unauthenticated calls with
the flag off get 404 too; then authenticate, then the admin check (403). The router only validates, delegates to
``CodeMinionsSessionService`` and maps its typed errors to HTTP; messages carry ids and reasons, never secrets.

The host channel has no transport in this slice: ``service.codeminions.wiring`` supplies a logging-only one.
"""

from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from codemie.configs.logger import logger
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.codeminions import ApprovalState
from codemie.rest_api.security.authentication import admin_access_only, authenticate
from codemie.rest_api.security.codeminions_gate import require_codeminions_enabled
from codemie.service.codeminions import wiring
from codemie.service.codeminions.approvals import ApprovalService, ApprovalView
from codemie.service.codeminions.runtime import CodeMinionsRuntime, codeminions_runtime
from codemie.service.codeminions.sessions.messages import (
    EventPage,
    InvalidCursor,
    MessageInvalid,
    MessageTooBig,
    SessionMessages,
)
from codemie.service.codeminions.sessions.refusals import RetentionOver
from codemie.service.codeminions.sessions.service import (
    CodeMinionsSessionError,
    CodeMinionsSessionService,
    CodeMinionsUnavailable,
    InvalidStartSetup,
    SessionConflict,
    SessionNotFound,
    SessionTooLarge,
    SessionView,
    SnapshotNotFound,
    STOP_REASON_REVOKED,
)

REVOKE_STOP_TIMEOUT_S = 5

router = APIRouter(
    tags=["CodeMinions"],
    prefix="/v1/admin/codeminions/sessions",
    dependencies=[
        Depends(require_codeminions_enabled),
        Depends(authenticate),
        Depends(admin_access_only),
    ],
)


def session_service(
    runtime: Annotated[CodeMinionsRuntime | None, Depends(codeminions_runtime)],
) -> CodeMinionsSessionService:
    """Overridable in tests through ``app.dependency_overrides``."""
    return wiring.session_service(runtime)


SessionServiceDep = Annotated[CodeMinionsSessionService, Depends(session_service)]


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


class StopRequest(BaseModel):
    """Optional audit note of an admin stop or revoke; written to the log line only."""

    reason: str | None = Field(default=None, max_length=500)


_STATUS_BY_ERROR: tuple[tuple[type[CodeMinionsSessionError], int], ...] = (
    (SessionNotFound, 404),
    (SnapshotNotFound, 404),
    (SessionConflict, 409),
    (RetentionOver, 410),
    (SessionTooLarge, 422),
    (InvalidStartSetup, 422),
    (MessageTooBig, 413),
    (MessageInvalid, 422),
    (InvalidCursor, 422),
)
_DEFAULT_MESSAGES = {
    410: "Session can no longer be continued",
    404: "Session not found",
    409: "Session state conflict",
    422: "Request is too large or invalid",
}


def _http_error(exc: CodeMinionsSessionError) -> ExtendedHTTPException:
    if isinstance(exc, CodeMinionsUnavailable):
        return ExtendedHTTPException(code=503, message=f"CodeMinions is unavailable: {exc.detail}")
    for error_type, code in _STATUS_BY_ERROR:
        if isinstance(exc, error_type):
            return ExtendedHTTPException(code=code, message=str(exc) or _DEFAULT_MESSAGES.get(code, "Request refused"))
    return ExtendedHTTPException(code=500, message="CodeMinions request failed")


@router.get("")
def list_sessions(service: SessionServiceDep) -> list[SessionView]:
    try:
        return service.list()
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc


@router.get("/{session_id}")
def get_session(session_id: str, service: SessionServiceDep) -> SessionView:
    try:
        return service.get(session_id)
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc


@router.post("/{session_id}/stop")
async def stop_session(
    session_id: str,
    request: Request,
    service: SessionServiceDep,
    body: StopRequest | None = None,
) -> SessionView:
    reason = body.reason if body else None
    try:
        view = await service.stop(session_id)
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc
    logger.info(f"CodeMinions admin stop: session={session_id} admin={request.state.user.id} reason={reason!r}")
    return view


@router.post("/{session_id}/revoke")
async def revoke_session(
    session_id: str,
    request: Request,
    service: SessionServiceDep,
    body: StopRequest | None = None,
) -> SessionView:
    reason = body.reason if body else None
    try:
        await service.revoke(session_id)
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc
    logger.info(f"CodeMinions admin revoke: session={session_id} admin={request.state.user.id} reason={reason!r}")
    await _stop_revoked_inline(service, session_id)
    try:
        return service.get(session_id)
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc


async def _stop_revoked_inline(service: CodeMinionsSessionService, session_id: str) -> None:
    """Best effort, bounded stop of a just-revoked session; the reconcile sweep retries whatever fails here."""
    try:
        async with asyncio.timeout(REVOKE_STOP_TIMEOUT_S):
            await service.stop(session_id, stop_reason=STOP_REASON_REVOKED)
    except TimeoutError:
        logger.warning(f"CodeMinions revoke inline stop timed out: session={session_id}; reconcile will retry")
    # the revoke is already durable, so the route must not fail here
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"CodeMinions revoke inline stop failed: session={session_id} error={type(exc).__name__}; "
            "reconcile will retry"
        )


@router.get("/{session_id}/events")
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


@router.get("/{session_id}/approvals")
def list_approvals(
    session_id: str,
    service: ApprovalServiceDep,
    state: ApprovalState = ApprovalState.PENDING,
) -> list[ApprovalView]:
    try:
        return service.list(session_id, state)
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc
