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

"""Admin endpoints of CodeMinions snapshots with auth-first multi-role guards."""

from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.codeminions_admin import AdminSnapshotItem, AdminSnapshotListResponse
from codemie.rest_api.routers.codeminions_admin_errors import map_codeminions_admin_http_error
from codemie.rest_api.security.codeminions_admin_access import (
    AdminAccessContext,
    require_codeminions_admin_read,
    require_codeminions_admin_write,
)
from codemie.service.codeminions import wiring
from codemie.service.codeminions.runtime import CodeMinionsRuntime, codeminions_runtime
from codemie.service.codeminions.sessions.admin_audit import emit_codeminions_admin_audit
from codemie.service.codeminions.sessions.admin_queries import AdminQueryService
from codemie.service.codeminions.sessions.errors import SnapshotDeleteFailed
from codemie.service.codeminions.sessions.service import (
    CodeMinionsSessionError,
    CodeMinionsUnavailable,
    SessionConflict,
    SessionNotFound,
    SnapshotNotFound,
)
from codemie.service.codeminions.sessions.snapshot_admin import SnapshotAdminService

_SNAPSHOT_NOT_FOUND = "Snapshot not found"
_ACTION_SNAPSHOT_DELETE = "snapshot.delete"

router = APIRouter(
    tags=["CodeMinions"],
    prefix="/v1/admin/codeminions/snapshots",
)


def snapshot_admin_service(
    runtime: Annotated[CodeMinionsRuntime | None, Depends(codeminions_runtime)],
) -> SnapshotAdminService:
    """Overridable in tests through ``app.dependency_overrides``."""
    return wiring.snapshot_admin(runtime)


SnapshotAdminDep = Annotated[SnapshotAdminService, Depends(snapshot_admin_service)]


def admin_queries_service(
    runtime: Annotated[CodeMinionsRuntime | None, Depends(codeminions_runtime)],
) -> AdminQueryService:
    """Overridable in tests through ``app.dependency_overrides``."""
    return wiring.admin_queries(runtime)


AdminQueriesDep = Annotated[AdminQueryService, Depends(admin_queries_service)]

AdminReadDep = Annotated[AdminAccessContext, Depends(require_codeminions_admin_read)]
AdminWriteDep = Annotated[AdminAccessContext, Depends(require_codeminions_admin_write)]


def _http_error(exc: CodeMinionsSessionError) -> ExtendedHTTPException:
    return map_codeminions_admin_http_error(exc, snapshot_context=True)


@router.get("")
def list_snapshots(  # noqa: PLR0913
    access: AdminReadDep,
    queries: AdminQueriesDep,
    page: Annotated[int, Query(ge=0)] = 0,
    per_page: Annotated[int, Query(ge=1, le=100)] = 20,
    project: str | None = None,
    unassigned: bool | None = None,
    initiator: str | None = None,
    session_id: str | None = None,
    state: Annotated[list[str] | None, Query()] = None,
) -> AdminSnapshotListResponse:
    return queries.list_snapshots(
        access,
        page=page,
        per_page=per_page,
        project=project,
        unassigned=unassigned,
        initiator=initiator,
        session_id=session_id,
        states=state,
    )


@router.get("/{snapshot_id}")
def get_snapshot(
    snapshot_id: str,
    access: AdminReadDep,
    queries: AdminQueriesDep,
) -> AdminSnapshotItem:
    item = queries.get_snapshot(access, snapshot_id)
    if item is None:
        emit_codeminions_admin_audit(
            actor_user_id=access.user_id,
            actor_email=access.actor_email,
            actor_display_name=access.actor_display_name,
            action="snapshot.get",
            target_type="snapshot",
            target_id=snapshot_id,
            outcome="denied",
            reason="not_accessible",
        )
        raise ExtendedHTTPException(code=404, message=_SNAPSHOT_NOT_FOUND, details={"code": "not_found"})
    return item


@router.delete("/{snapshot_id}")
async def delete_snapshot(
    snapshot_id: str,
    access: AdminWriteDep,
    queries: AdminQueriesDep,
    service: SnapshotAdminDep,
) -> AdminSnapshotItem:
    snap = await asyncio.to_thread(queries.get_snapshot, access, snapshot_id)
    if snap is None or not access.can_write_project(snap.project):
        emit_codeminions_admin_audit(
            actor_user_id=access.user_id,
            actor_email=access.actor_email,
            actor_display_name=access.actor_display_name,
            action=_ACTION_SNAPSHOT_DELETE,
            target_type="snapshot",
            target_id=snapshot_id,
            outcome="denied",
            reason="not_accessible",
        )
        raise ExtendedHTTPException(code=404, message=_SNAPSHOT_NOT_FOUND, details={"code": "not_found"})

    try:
        await service.delete(snapshot_id)
    except CodeMinionsUnavailable as exc:
        emit_codeminions_admin_audit(
            actor_user_id=access.user_id,
            actor_email=access.actor_email,
            actor_display_name=access.actor_display_name,
            action=_ACTION_SNAPSHOT_DELETE,
            target_type="snapshot",
            target_id=snapshot_id,
            project=snap.project,
            outcome="failed",
            reason="provider_unavailable",
        )
        raise _http_error(exc) from exc
    except SnapshotDeleteFailed as exc:
        emit_codeminions_admin_audit(
            actor_user_id=access.user_id,
            actor_email=access.actor_email,
            actor_display_name=access.actor_display_name,
            action=_ACTION_SNAPSHOT_DELETE,
            target_type="snapshot",
            target_id=snapshot_id,
            project=snap.project,
            outcome="failed",
            reason="delete_failed",
        )
        raise _http_error(exc) from exc
    except SessionConflict as exc:
        emit_codeminions_admin_audit(
            actor_user_id=access.user_id,
            actor_email=access.actor_email,
            actor_display_name=access.actor_display_name,
            action=_ACTION_SNAPSHOT_DELETE,
            target_type="snapshot",
            target_id=snapshot_id,
            project=snap.project,
            outcome="failed",
            reason="conflict",
        )
        raise _http_error(exc) from exc
    except (SessionNotFound, SnapshotNotFound) as exc:
        emit_codeminions_admin_audit(
            actor_user_id=access.user_id,
            actor_email=access.actor_email,
            actor_display_name=access.actor_display_name,
            action=_ACTION_SNAPSHOT_DELETE,
            target_type="snapshot",
            target_id=snapshot_id,
            project=snap.project,
            outcome="denied",
            reason="not_accessible",
        )
        raise _http_error(exc) from exc
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc

    updated = await asyncio.to_thread(queries.get_snapshot, access, snapshot_id)
    if updated is None:
        raise ExtendedHTTPException(code=404, message=_SNAPSHOT_NOT_FOUND, details={"code": "not_found"})

    emit_codeminions_admin_audit(
        actor_user_id=access.user_id,
        actor_email=access.actor_email,
        actor_display_name=access.actor_display_name,
        action=_ACTION_SNAPSHOT_DELETE,
        target_type="snapshot",
        target_id=snapshot_id,
        project=snap.project,
        outcome="completed",
    )
    return updated
