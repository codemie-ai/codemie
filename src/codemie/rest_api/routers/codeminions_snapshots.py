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

"""Admin endpoints of CodeMinions snapshots (spec "Snapshot admin").

Same dependency order as the sessions router: flag gate (404), authenticate, admin check (403). The router delegates to
``SnapshotAdminService`` and maps its typed errors to HTTP.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.security.authentication import admin_access_only, authenticate
from codemie.rest_api.security.codeminions_gate import require_codeminions_enabled
from codemie.service.codeminions import wiring
from codemie.service.codeminions.runtime import CodeMinionsRuntime, codeminions_runtime
from codemie.service.codeminions.sessions.service import (
    CodeMinionsSessionError,
    CodeMinionsUnavailable,
    SessionConflict,
    SessionNotFound,
    SnapshotNotFound,
)
from codemie.service.codeminions.sessions.snapshot_admin import SnapshotAdminService, SnapshotView

router = APIRouter(
    tags=["CodeMinions"],
    prefix="/v1/admin/codeminions/snapshots",
    dependencies=[
        Depends(require_codeminions_enabled),
        Depends(authenticate),
        Depends(admin_access_only),
    ],
)


def snapshot_admin_service(
    runtime: Annotated[CodeMinionsRuntime | None, Depends(codeminions_runtime)],
) -> SnapshotAdminService:
    """Overridable in tests through ``app.dependency_overrides``."""
    return wiring.snapshot_admin(runtime)


SnapshotAdminDep = Annotated[SnapshotAdminService, Depends(snapshot_admin_service)]


def _http_error(exc: CodeMinionsSessionError) -> ExtendedHTTPException:
    if isinstance(exc, SessionNotFound | SnapshotNotFound):
        return ExtendedHTTPException(code=404, message=str(exc) or "Snapshot not found")
    if isinstance(exc, SessionConflict):
        return ExtendedHTTPException(code=409, message=str(exc) or "Snapshot state conflict")
    if isinstance(exc, CodeMinionsUnavailable):
        return ExtendedHTTPException(code=503, message=f"CodeMinions is unavailable: {exc.reason}")
    return ExtendedHTTPException(code=500, message="CodeMinions request failed")


@router.get("")
def list_snapshots(
    service: SnapshotAdminDep, session_id: str | None = None, state: str | None = None
) -> list[SnapshotView]:
    return service.list(session_id=session_id, state=state)


@router.get("/{snapshot_id}")
def get_snapshot(snapshot_id: str, service: SnapshotAdminDep) -> SnapshotView:
    try:
        return service.get(snapshot_id)
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc


@router.delete("/{snapshot_id}")
async def delete_snapshot(snapshot_id: str, service: SnapshotAdminDep) -> SnapshotView:
    try:
        return await service.delete(snapshot_id)
    except CodeMinionsSessionError as exc:
        raise _http_error(exc) from exc
