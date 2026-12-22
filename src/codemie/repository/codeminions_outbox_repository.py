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

"""Storage of messages sent to the CodeMinions host (spec "Outbox").

Module-level functions over a caller-owned ``Session``: none of them commits, so a caller can put a write in its own
transaction (a snapshot's control row goes in the guarded update that begins the snapshot). One writer inserts rows
(``insert_message``), with on-conflict-do-nothing on (session, message id); ``ordinal`` is the delivery order.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy import Table, and_, func, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.sql.dml import Insert
from sqlmodel import Session

from codemie.core.lease import db_now
from codemie.rest_api.models.codeminions import CodeMinionsOutboxMessage, CodeMinionsSession, OutboxState, utcnow
from codemie.service.codeminions.channel.outbox import (
    APPROVAL_KIND,
    CONTROL_KINDS,
    INTERRUPT_KIND,
    LOST_ON_MOVE,
    RESET_KIND,
)

_M = CodeMinionsOutboxMessage
_ANSWERED = frozenset({OutboxState.ACCEPTED, OutboxState.REFUSED})


def _insert(db: Session, table: Table) -> Insert:
    """INSERT supporting ON CONFLICT DO NOTHING on PostgreSQL (production) and sqlite (tests)."""
    return (postgresql.insert if db.get_bind().dialect.name == "postgresql" else sqlite.insert)(table)


def insert_message(  # noqa: PLR0913  # the row's column values of one guarded insert
    db: Session,
    session_id: str,
    message_id: str,
    kind: str,
    payload: dict[str, Any],
    snapshot_id: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Write a ``pending`` row; ``False`` when (session, message id) already exists (nothing changes then). ``now``
    stamps ``created_at``/``updated_at`` when the caller's write shares one instant with the row (default: the
    database's clock in UTC, ``core.lease.db_now``, so a stamp compared with it never depends on a pod's clock)."""
    now = now or db_now(db.get_bind().dialect.name)
    statement = (
        _insert(db, _M.__table__)
        .values(
            session_id=session_id,
            message_id=message_id,
            kind=kind,
            payload=payload,
            state=OutboxState.PENDING,
            snapshot_id=snapshot_id,
            attempts=0,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["session_id", "message_id"])
    )
    return db.exec(statement).rowcount == 1


def state_of(db: Session, session_id: str, message_id: str) -> OutboxState | None:
    """The state of the session's row with ``message_id``; None when there is no such row."""
    statement = select(_M.state).where(_M.session_id == session_id, _M.message_id == message_id)
    state = db.execute(statement).scalar_one_or_none()
    return None if state is None else OutboxState(state)


def pending_in_order(
    db: Session, session_id: str, states: Iterable[OutboxState] = (OutboxState.PENDING,)
) -> list[CodeMinionsOutboxMessage]:
    """The session's rows in ``states`` (default ``pending``) by ``ordinal``; the caller picks the deliverable one."""
    wanted = [str(s) for s in states]
    statement = select(_M).where(_M.session_id == session_id, _M.state.in_(wanted)).order_by(_M.ordinal)
    return list(db.execute(statement).scalars())


def pending_for(db: Session, session_id: str) -> int:
    """Number of ``pending`` rows of the session."""
    statement = select(func.count()).select_from(_M).where(_M.session_id == session_id, _M.state == OutboxState.PENDING)
    return int(db.execute(statement).scalar_one())


def set_state(
    db: Session,
    row: CodeMinionsOutboxMessage | int,
    state: OutboxState,
    *,
    expected: OutboxState = OutboxState.PENDING,
) -> bool:
    """Move the row (``row`` or its ordinal) from ``expected`` (default ``pending``) to ``state``; ``accepted``/
    ``refused`` count one answered attempt.

    ``False`` when no such row is in ``expected``: a late answer of a second sender never overwrites a row that was
    answered, covered or requeued meanwhile.
    """
    ordinal = row if isinstance(row, int) else row.ordinal
    values: dict[str, Any] = {"state": str(state), "updated_at": db_now(db.get_bind().dialect.name)}
    if state in _ANSWERED:
        values["attempts"] = _M.attempts + 1
    statement = (
        update(_M)
        .where(_M.ordinal == ordinal, _M.state == str(expected))
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return db.exec(statement).rowcount == 1


def cover_accepted(db: Session, session_id: str, upto_ordinal: int, generation: int, seq: int) -> int:
    """Turn the session's ``accepted`` rows with ordinal <= ``upto_ordinal`` ``covered`` by the checkpoint at
    (``generation``, ``seq``); returns how many."""
    statement = (
        update(_M)
        .where(_M.session_id == session_id, _M.state == OutboxState.ACCEPTED, _M.ordinal <= upto_ordinal)
        .values(state=OutboxState.COVERED, covered_generation=generation, covered_seq=seq, updated_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    return db.exec(statement).rowcount


def requeue_after(db: Session, session_id: str, generation: int, seq: int) -> tuple[int, int]:
    """Undo what the host lost when it restarted from the checkpoint at (``generation``, ``seq``).

    Affected rows: ``accepted`` rows (no checkpoint has covered them) and ``covered`` rows whose covering
    checkpoint is after the given one, compared by (generation, seq). Rows of a kind in ``LOST_ON_MOVE``, and control
    rows other than the session's live step message, turn ``lost``
    (the covering position is kept); the others return to ``pending`` with the same message id and ordinal, and their
    covered position is cleared, so they are sent again in order. ``pending``, ``lost`` and ``refused`` rows
    are untouched. Returns (requeued, lost). Does not look at snapshots: the owner turns rows of an ended snapshot
    ``lost`` before delivery.
    """
    after = or_(
        _M.state == OutboxState.ACCEPTED,
        and_(
            _M.state == OutboxState.COVERED,
            or_(
                _M.covered_generation > generation,
                and_(_M.covered_generation == generation, _M.covered_seq > seq),
            ),
        ),
    )
    scope = (_M.session_id == session_id, after)
    now = utcnow()
    # A control row (session.checkpoint, session.stop) that is not the session's live step belongs to an earlier
    # incarnation (e.g. the stop a continue restores from): it turns lost, never pending (stand fix 4). Delivery would
    # lose it too (``delivery.orphan_control_row``); losing it here keeps it out of the requeued count.
    live_step = select(CodeMinionsSession.step_message_id).where(CodeMinionsSession.id == session_id).scalar_subquery()
    stale_control = and_(_M.kind.in_(sorted(CONTROL_KINDS)), or_(live_step.is_(None), _M.message_id != live_step))
    lost = db.exec(
        update(_M)
        .where(*scope, or_(_M.kind.in_(sorted(LOST_ON_MOVE)), stale_control))
        .values(state=OutboxState.LOST, updated_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount
    requeued = db.exec(
        update(_M)
        .where(*scope)
        .values(state=OutboxState.PENDING, covered_generation=None, covered_seq=None, updated_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount
    return requeued, lost


def lose_open(db: Session, session_id: str) -> int:
    """Turn the session's ``pending`` and ``accepted`` rows ``lost``: rows of a retired incarnation that must never
    be sent (again) to the next one (4c AC3). ``covered``, ``refused`` and ``lost`` rows are untouched. Returns how
    many."""
    statement = (
        update(_M)
        .where(_M.session_id == session_id, _M.state.in_([OutboxState.PENDING, OutboxState.ACCEPTED]))
        .values(state=OutboxState.LOST, updated_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    return db.exec(statement).rowcount


def lose_inputs(db: Session, session_id: str) -> int:
    """Turn the session's ``pending``, ``accepted`` and ``covered`` input rows (``session.message``,
    ``session.answer``, ``session.approval``) ``lost``: a Clear of the chat closed what they answered, so none may
    reach (or be re-sent to) the host. Other kinds and states are untouched. Returns how many."""
    statement = (
        update(_M)
        .where(
            _M.session_id == session_id,
            _M.kind.in_(["session.message", "session.answer", APPROVAL_KIND]),
            _M.state.in_([OutboxState.PENDING, OutboxState.ACCEPTED, OutboxState.COVERED]),
        )
        .values(state=OutboxState.LOST, updated_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    return db.exec(statement).rowcount


def lose_reset_rows(db: Session, session_id: str) -> int:
    """Turn every ``pending`` or ``accepted`` ``session.reset`` and ``session.interrupt`` row of the session ``lost``:
    a new Clear owes one reset of its own, so no earlier one may be sent or answered for it. Returns how many."""
    statement = (
        update(_M)
        .where(
            _M.session_id == session_id,
            _M.kind.in_([RESET_KIND, INTERRUPT_KIND]),
            _M.state.in_([OutboxState.PENDING, OutboxState.ACCEPTED]),
        )
        .values(state=OutboxState.LOST, updated_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    return db.exec(statement).rowcount


def lose_accepted(db: Session, session_id: str, *, kinds: Iterable[str] | None = None) -> int:
    """Turn the session's ``accepted`` rows ``lost`` (filtered to ``kinds`` when given): a reclaim with no restored
    position (a forced snapshot) or a reset settlement opens a fresh context that holds none of them, and no position
    says which to send again. ``pending``, ``covered``, ``refused`` and ``lost`` rows are untouched. Returns how
    many."""
    clauses = [_M.session_id == session_id, _M.state == OutboxState.ACCEPTED]
    if kinds is not None:
        clauses.append(_M.kind.in_(list(kinds)))
    statement = (
        update(_M)
        .where(*clauses)
        .values(state=OutboxState.LOST, updated_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    return db.exec(statement).rowcount
