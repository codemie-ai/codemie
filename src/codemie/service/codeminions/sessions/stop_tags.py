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

"""The one fenced delete of a stop-tag row, shared by the admin delete and the reconciler's retention step.

A stop continues from the source it chose (4g AC7), a row of any reason: deleting a session's continue source while
its window is open (``continue_source``, the one reader) clears ``continue_until`` through a version-guarded write
first. A ``continue`` that wins the fence keeps its tag: the guard is lost, nothing is deleted and the caller gets
``None``. Deleting any other row's tag, or any tag of a session with no open window (a continue already cleared it),
leaves the session alone: no write and no version bump. The reconciler's retention also re-checks the session
state on a fresh read, so a session that moved on after the listing (a continue or restore) keeps every retained tag.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from codemie.rest_api.models.codeminions import SessionState
from codemie.service.codeminions.sessions.service import SessionNotFound

if TYPE_CHECKING:
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
    from codemie.rest_api.models.codeminions import CodeMinionsSession, CodeMinionsSessionSnapshot
    from codemie.service.codeminions.sessions.snapshots import SnapshotEngine


async def delete_stop_tag(
    repo: CodeMinionsSessionRepository,
    engine: SnapshotEngine,
    row: CodeMinionsSessionSnapshot,
    *,
    retained_only: bool = False,
) -> str | None:
    """Delete ``row``'s tag and return the recorded row state, or None when the fence was lost (nothing deleted).

    ``retained_only`` (the loop's retention) also leaves the tag unless the fresh read is still ``stopped`` or
    ``failed`` with a ``stop_reason``, or is a revoked ended session (``revoked``, ``stopped``/``failed``); the
    newest row's fence then runs on that same read's version.
    """
    if not await asyncio.to_thread(_fence, repo, row, retained_only):
        return None
    return await engine.delete_tag(row.session_id, row)


def _fence(repo: CodeMinionsSessionRepository, row: CodeMinionsSessionSnapshot, retained_only: bool) -> bool:
    """The sync reads and the continue fence of ``delete_stop_tag`` in one worker-thread hop; False leaves the tag."""
    session = repo.get(row.session_id)
    if session is None:
        raise SessionNotFound(f"Session {row.session_id} not found")
    if session.state == SessionState.RESUMING:
        return False
    if retained_only and not _retained(session):
        return False
    if session.continue_until is None or not _is_continue_source(repo, session, row):
        return True
    return repo.clear_continue_until(row.session_id, session.version)


def _retained(session: CodeMinionsSession) -> bool:
    """A session whose stop rows retention may delete: ``stopped``, ``failed`` with a ``stop_reason``, or a revoked
    ended session (``revoked`` and ``stopped``/``failed``, whatever its ``stop_reason``)."""
    if session.revoked and session.state in (SessionState.STOPPED, SessionState.FAILED):
        return True
    return session.state == SessionState.STOPPED or (
        session.state == SessionState.FAILED and session.stop_reason is not None
    )


def _is_continue_source(
    repo: CodeMinionsSessionRepository, session: CodeMinionsSession, row: CodeMinionsSessionSnapshot
) -> bool:
    """``row`` is the continue source of ``session`` as the fence read it (``continue_source`` on that same read)."""
    source = repo.continue_source(row.session_id, session=session)
    return source is not None and source.id == row.id
