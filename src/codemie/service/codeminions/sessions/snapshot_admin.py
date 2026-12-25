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

"""Admin reads and deletes of snapshot rows (spec "Snapshot admin").

A delete first checks availability (``CodeMinionsUnavailable``, 503, before any write). Deleting a session's continue
source (a row of any reason) then clears ``continue_until`` through a version-guarded write that is always made (see
``stop_tags``), so a racing continue that wins the fence keeps its tag and the delete answers 409. The tag itself is
deleted by ``SnapshotEngine.delete_tag``, which records the resulting row state.
Errors are typed; the router maps them to HTTP.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel

from codemie.rest_api.models.codeminions import SessionState, SnapshotRowState
from codemie.service.codeminions.sessions.errors import SnapshotDeleteFailed
from codemie.service.codeminions.sessions.service import (
    SessionConflict,
    SnapshotNotFound,
    require_available,
)
from codemie.service.codeminions.sessions.stop_tags import delete_stop_tag

if TYPE_CHECKING:
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
    from codemie.rest_api.models.codeminions import CodeMinionsSessionSnapshot
    from codemie.service.codeminions.runtime import CodeMinionsRuntime
    from codemie.service.codeminions.sessions.snapshots import SnapshotEngine


class SnapshotView(BaseModel):
    """A snapshot row as the admin endpoints return it."""

    id: str
    session_id: str
    tag_name: str
    uid: str | None
    template_name: str | None
    reason: str
    state: str
    taken_at: datetime

    @classmethod
    def build(cls, row: CodeMinionsSessionSnapshot) -> SnapshotView:
        return cls(
            id=row.id,
            session_id=row.session_id,
            tag_name=row.tag_name,
            uid=row.uid,
            template_name=row.template_name,
            reason=row.reason,
            state=row.state,
            taken_at=row.taken_at,
        )


class SnapshotAdminService:
    """Lists, reads and deletes snapshot rows over the repository and the snapshot engine."""

    def __init__(
        self,
        repository: CodeMinionsSessionRepository,
        runtime: CodeMinionsRuntime | None,
        snapshots: SnapshotEngine,
    ) -> None:
        self._repo = repository
        self._runtime = runtime
        self._snapshots = snapshots

    def list(self, session_id: str | None = None, state: str | None = None) -> list[SnapshotView]:
        return [SnapshotView.build(row) for row in self._repo.list_snapshots(session_id=session_id, state=state)]

    def get(self, snapshot_id: str) -> SnapshotView:
        return SnapshotView.build(self._require(snapshot_id))

    async def delete(self, snapshot_id: str) -> SnapshotView:
        await require_available(self._runtime)
        row = await asyncio.to_thread(self._require_deletable, snapshot_id)
        if row.state == SnapshotRowState.DELETED:
            return SnapshotView.build(row)
        if await delete_stop_tag(self._repo, self._snapshots, row) is None:
            raise SessionConflict(f"Session {row.session_id} changed while its snapshot was being deleted")
        updated = await asyncio.to_thread(self._require, snapshot_id)
        if updated.state == SnapshotRowState.DELETE_FAILED:
            raise SnapshotDeleteFailed(f"Snapshot {snapshot_id} deletion failed")
        return SnapshotView.build(updated)

    # --- helpers ----------------------------------------------------------------------------------------------------

    def _require(self, snapshot_id: str) -> CodeMinionsSessionSnapshot:
        row = self._repo.get_snapshot(snapshot_id)
        if row is None:
            raise SnapshotNotFound(f"Snapshot {snapshot_id} not found")
        return row

    def _require_deletable(self, snapshot_id: str) -> CodeMinionsSessionSnapshot:
        """The row to delete: a deleted row as is, else one that is not being taken (runs on a worker thread)."""
        row = self._require(snapshot_id)
        if row.state != SnapshotRowState.DELETED:
            self._require_not_in_flight(row)
        return row

    def _require_not_in_flight(self, row: CodeMinionsSessionSnapshot) -> None:
        session = self._repo.get(row.session_id)
        marked = session is not None and session.snapshot_in_progress == row.id
        if row.state == SnapshotRowState.TAKING or marked:
            raise SessionConflict(f"Snapshot {row.id} is being taken")
        if session is not None and session.state == SessionState.RESUMING:
            raise SessionConflict(f"Session {row.session_id} is resuming and cannot have its snapshots deleted")
