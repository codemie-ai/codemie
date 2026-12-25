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

"""The grouped read behind ``agent_view`` (EPMCDME-17754): per session, its state, the channel position's generation
and retire mark, the newest ``agent.state`` row, active rows from ``codeminions_background_tasks``, the question ids
the current generation has already answered, and the ones a Clear of the chat closed.

Five narrow indexed statements whatever the number of sessions, one per concern. Kept apart from
``codeminions_event_repository`` because it spans the session, position, background_tasks, event and outbox tables.
``CodeMinionsEventRepository.agent_contexts`` wraps it.
"""

from __future__ import annotations

from collections.abc import Collection

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import aliased
from sqlmodel import Session, select

from codemie.rest_api.models.codeminions import (
    BackgroundTaskStatus,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    EventOrigin,
    OutboxState,
)
from codemie.service.codeminions.event_kinds import (
    AGENT_QUESTION,
    AGENT_STATE,
    USER_ANSWER,
)
from codemie.service.codeminions.sessions.user_kinds import AgentContext

_E = CodeMinionsSessionEvent
_P = CodeMinionsChannelPosition
_S = CodeMinionsSession
_O = CodeMinionsOutboxMessage
_T = CodeMinionsBackgroundTask
_HOST_ROW = aliased(_E, name="host_row")
NOT_DELIVERED = (OutboxState.REFUSED, OutboxState.LOST)  # an input whose message never reached the host


def _first_host_ordinal() -> object:
    """Scalar subquery: the ordinal of the first host row of the position's generation, a lowest-``seq`` seek on the
    unique (session, origin, generation, seq) index (never a grouped ``min``). Correlates to the enclosing event and
    position rows; null when the generation has no host row yet."""
    return (
        select(_HOST_ROW.ordinal)
        .where(
            _HOST_ROW.session_id == _E.session_id,
            _HOST_ROW.origin == EventOrigin.HOST,
            _HOST_ROW.generation == _P.generation,
        )
        .order_by(_HOST_ROW.seq)
        .limit(1)
        .scalar_subquery()
    )


def _newest_snapshots(db: Session, session_ids: list[str]) -> dict[str, _E]:
    """Per session, its newest ``agent.state`` row by ordinal, in one grouped statement (the ``latest_of_kinds``
    form, on the partial ``agent.state`` index)."""
    newest = (
        select(_E.session_id.label("sid"), func.max(_E.ordinal).label("top"))
        .where(_E.session_id.in_(session_ids), _E.kind == AGENT_STATE)
        .group_by(_E.session_id)
        .subquery()
    )
    statement = select(_E).join(newest, and_(_E.session_id == newest.c.sid, _E.ordinal == newest.c.top))
    return {row.session_id: row for row in db.exec(statement).all()}


def _active_background_tasks(
    db: Session,
    session_ids: list[str],
    generations: dict[str, int | None],
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """Per session, its running task ids and pending delivery ids for the current generation, read from the narrow
    partial active index on ``codeminions_background_tasks``."""
    statement = (
        select(_T.session_id, _T.generation, _T.task_id, _T.status, _T.pending_delivery_id)
        .where(
            _T.session_id.in_(session_ids),
            or_(_T.status == BackgroundTaskStatus.RUNNING, _T.pending_delivery_id.is_not(None)),
        )
        .order_by(_T.session_id, _T.started_at, _T.task_id)
    )
    active_tasks: dict[str, list[str]] = {}
    pending_deliveries: dict[str, list[str]] = {}
    for sid, gen, task_id, status, pending_did in db.exec(statement).all():
        if generations.get(sid) != gen:
            continue
        if status == BackgroundTaskStatus.RUNNING:
            active_tasks.setdefault(sid, []).append(task_id)
        if pending_did is not None:
            pending_deliveries.setdefault(sid, []).append(pending_did)
    return (
        {sid: tuple(dict.fromkeys(ids)) for sid, ids in active_tasks.items()},
        {sid: tuple(dict.fromkeys(ids)) for sid, ids in pending_deliveries.items()},
    )


def _answered(db: Session, session_ids: list[str]) -> dict[str, set[str]]:
    """Per session, the question ids of its ``user.answer`` rows above the first host row of the position's
    generation, leaving out an answer whose outbox row (same session and ``message_id``) is refused or lost."""
    statement = (
        select(_E.session_id, _E.payload["question_id"].astext)
        .join(_P, _P.session_id == _E.session_id)
        .outerjoin(_O, and_(_O.session_id == _E.session_id, _O.message_id == _E.payload["message_id"].astext))
        .where(
            _E.session_id.in_(session_ids),
            _E.kind == USER_ANSWER,
            _E.ordinal > _first_host_ordinal(),
            or_(_O.state.is_(None), _O.state.not_in(NOT_DELIVERED)),
        )
    )
    answered: dict[str, set[str]] = {}
    for session_id, question_id in db.exec(statement).all():
        if question_id is not None:
            answered.setdefault(session_id, set()).add(question_id)
    return answered


def _stale(db: Session, session_ids: list[str]) -> dict[str, set[str]]:
    """Per session, the question ids whose first ``agent.question`` ordinal is at or below the session's ``reset_seq``
    (asked before its last Clear), in one grouped statement over all of them."""
    question_id = _E.payload["question_id"].astext
    statement = (
        select(_E.session_id, question_id)
        .join(_S, _S.id == _E.session_id)
        .where(_E.session_id.in_(session_ids), _E.kind == AGENT_QUESTION, _S.reset_seq.is_not(None))
        .group_by(_E.session_id, question_id, _S.reset_seq)
        .having(func.min(_E.ordinal) <= _S.reset_seq)
    )
    stale: dict[str, set[str]] = {}
    for session_id, asked in db.exec(statement).all():
        if asked is not None:
            stale.setdefault(session_id, set()).add(asked)
    return stale


def agent_contexts_in(db: Session, session_ids: Collection[str]) -> dict[str, AgentContext]:
    """Per session of ``session_ids`` that exists, the ``AgentContext`` of ``agent_view``, read in the caller's ``db``
    in five narrow indexed statements whatever the number of sessions."""
    if not session_ids:
        return {}
    ids = list(session_ids)
    sessions = db.exec(
        select(_S.id, _S.state, _P.generation, _P.retired_generation, _P.retired_seq, _S.reset_owed)
        .select_from(_S)
        .outerjoin(_P, _P.session_id == _S.id)
        .where(_S.id.in_(ids))
    ).all()
    generations = {sid: generation for sid, _state, generation, _rg, _rs, _ro in sessions}
    snapshots = _newest_snapshots(db, ids)
    active_tasks, pending_deliveries = _active_background_tasks(db, ids, generations)
    answered = _answered(db, ids)
    stale = _stale(db, ids)
    return {
        sid: AgentContext(
            state=state,
            generation=generation,
            retired=None if retired_generation is None else (retired_generation, retired_seq),
            snapshot=snapshots.get(sid),
            answered=frozenset(answered.get(sid, ())),
            stale=frozenset(stale.get(sid, ())),
            all_stale=reset_owed is not None,
            active_background_task_ids=active_tasks.get(sid, ()),
            pending_delivery_ids=pending_deliveries.get(sid, ()),
        )
        for sid, state, generation, retired_generation, retired_seq, reset_owed in sessions
    }
