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

"""Enforcement of the monthly compute cap on sessions that already run.

A scope is exhausted when its usage for the UTC month is at or above its cap: the project scope (the sum of the
users' rows) covers every session of the project, the member scope only that member's sessions. ``turn_refusal`` is
the refusal a new turn gets in an exhausted scope. ``stop_exhausted`` records the stop intent ``limit`` on each
running session of an exhausted scope and runs it at once for those that are quiet (the turn ended, or the agent
waits on a question). A session mid-turn gets a grace period; after it the stop sends a soft ``session.interrupt``
and then ``session.checkpoint``, and ``force_snapshot`` runs only if the host does not respond after the grace. A
failed attempt is logged, the session keeps its slot and its refusal, and the next pass tries again: the sandbox is
never released without a checkpoint.
"""

import asyncio
from datetime import datetime

from typing import TYPE_CHECKING

from sqlalchemy import Engine
from sqlmodel import Session, select

from codemie.clients.postgres import get_session
from codemie.configs.logger import logger
from codemie.rest_api.models.codeminions import CodeMinionsSession, SessionState, SnapshotReason, utcnow
from codemie.service.codeminions.quota.refusal import quota_refusal, quota_refusal_safe
from codemie.service.codeminions.sessions.refusals import MemberQuota, ProjectQuota
from codemie.service.codeminions.sessions.user_kinds import LIMIT_REASON

if TYPE_CHECKING:
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository

_S = CodeMinionsSession


def still_exhausted(repo: "CodeMinionsSessionRepository", session: CodeMinionsSession, now: datetime) -> bool:
    """Whether the scope of ``session`` is still at or above its cap at ``now`` (blocking read); a session with no
    project, or a scope that cannot be read (``quota_refusal_safe``), is never exhausted."""
    if session.project is None:
        return False
    with get_session(repo.engine) as db:
        return quota_refusal_safe(db, session.project, session.user_id, now) is not None


def turn_refusal(
    session: CodeMinionsSession, now: datetime | None = None, *, engine: Engine | None = None
) -> ProjectQuota | MemberQuota | None:
    """The refusal of a new agent turn of ``session``: ``ProjectQuota`` or ``MemberQuota`` when its scope is
    exhausted, else None (also for a session with no project). Reads the usage on its own (blocking)."""
    if session.project is None:
        return None
    with get_session(engine) as db:
        return quota_refusal(db, session.project, session.user_id, now or utcnow())


_EXHAUSTED_STATES = (
    SessionState.WORK,
    SessionState.SUSPENDED,
    SessionState.STARTING,
    SessionState.RESUMING,
    SessionState.SUSPENDING,
)


def _exhausted_scope(db: Session, project: str, user: str, now: datetime) -> str | None:
    """``"project"`` or ``"member"`` when the scope is exhausted, else None (an unreadable scope counts as not
    exhausted via ``quota_refusal_safe``)."""
    refused = quota_refusal_safe(db, project, user, now)
    if isinstance(refused, ProjectQuota):
        return "project"
    if isinstance(refused, MemberQuota):
        return "member"
    return None


def _exhausted_rows(db: Session, now: datetime) -> list[tuple[str, str, str]]:
    """``(id, state, scope)`` of the sessions in an exhausted scope (``quota_refusal``), oldest first: ``work`` and
    ``suspended`` ones, and the transient ``starting``, ``resuming`` and ``suspending`` ones, for which the limit
    intent is only recorded (``_record_one``) and the stop runs once the state settles."""
    rows = db.exec(
        select(_S.id, _S.state, _S.project, _S.user_id)
        .where(_S.project.is_not(None), _S.state.in_(_EXHAUSTED_STATES))
        .order_by(_S.created_at, _S.id)
    ).all()
    exhausted: dict[tuple[str, str], str | None] = {}
    result: list[tuple[str, str, str]] = []
    for sid, state, project, user in rows:
        if (project, user) not in exhausted:
            exhausted[(project, user)] = _exhausted_scope(db, project, user, now)
        scope = exhausted[(project, user)]
        if scope is not None:
            result.append((sid, state, scope))
    return result


def exhausted_session_ids(db: Session, now: datetime) -> list[str]:
    """Ids of the sessions in an exhausted scope (``_exhausted_rows``), oldest first."""
    return [sid for sid, _state, _scope in _exhausted_rows(db, now)]


async def stop_exhausted(repo: "CodeMinionsSessionRepository", now: datetime | None = None) -> list[str]:
    """Record the ``limit`` stop intent on every session of an exhausted scope and stop none: the budgeted
    ``stop_intents`` step of the same pass honours them (grace, re-check, the per-stop deadline). A ``suspended``
    session with no suspend snapshot cannot be stopped without a wake and is skipped; a failure to record is logged
    (type name only) and retried next pass. Returns the ids of the sessions it recorded or tried to record."""
    now = now or utcnow()

    def read() -> list[tuple[str, str, str]]:
        with get_session(repo.engine) as db:
            return _exhausted_rows(db, now)

    rows = await asyncio.to_thread(read)
    handled: list[str] = []
    for session_id, state, scope in rows:
        try:
            if await _record_one(repo, session_id, state, scope):
                handled.append(session_id)
        except Exception as exc:  # noqa: BLE001  # one session's failure must not end the step; retried next pass
            handled.append(session_id)
            logger.warning(f"CodeMinions limit stop failed for {session_id}: {type(exc).__name__}")
    return handled


async def _record_one(repo: "CodeMinionsSessionRepository", session_id: str, state: str, scope: str) -> bool:
    """Record the intent; False when the session is skipped (a suspended session with no suspend snapshot). A
    ``starting``, ``resuming`` or ``suspending`` session only records it: the settle or a later pass honours it once
    the state settles."""
    if (
        state == SessionState.SUSPENDED
        and await asyncio.to_thread(repo.latest_snapshot, session_id, SnapshotReason.SUSPEND) is None
    ):
        return False
    await asyncio.to_thread(repo.request_stop, session_id, LIMIT_REASON, limit_scope=scope)
    return True


__all__ = ["exhausted_session_ids", "still_exhausted", "stop_exhausted", "turn_refusal"]
