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

"""Guarded updates on the CodeMinions session tables (spec "State machine", "Snapshots", "Step deadline").

Every write is one short sync transaction from ``get_session()`` and never spans a port call. A guarded write is a
single ``UPDATE ... WHERE`` on the session row (optimistic ``version``, allowed from-states, marker) and returns
whether this caller won; a lost race returns ``False``/``None`` and is never retried here. Writes that touch two rows
run in a SAVEPOINT, so a lost guard leaves nothing behind even when ``get_session()`` joins a caller's
``transactional_session()``.

Step invariant kept by every method: the four step fields ``step_kind``, ``step_message_id``, ``step_since`` and
``snapshot_step`` are all set (a live lifecycle step) or all null, and never set in ``stopped``/``failed``;
``step_message_id`` is the id of the step's live control row. ``snapshot_in_progress`` is set iff the session has a
``taking`` snapshot row (it points at that row), and only while a step is live. Only ``begin_snapshot`` makes a
``taking`` row and begins a step (``session.checkpoint``); ``begin_stop_step`` swaps a checkpoint step for the
``session.stop`` step, which has no marker and no row; only ``end_step`` ends a step, clearing all four fields and
the marker; ``transition`` refuses while a step is live; ``set_row_state`` never moves a row into or out of
``taking``. The single-row part is also the database CHECK ``ck_codeminions_sessions_step_invariant``.

Every guarded session update bumps ``version`` and ``updated_at``; one that changes the state stamps ``state_since``
and refuses (``ValueError``) an edge outside ``states.ALLOWED``. Every write of the session row that won (and the
insert) marks ``session:<id>`` (``_touched``) for the post-commit wake of the conversation feed. Ids are the
tables' string UUIDs. Returned models are read before the session closes (reads never commit, inserts refresh after
commit), so they are safe to use detached.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from collections.abc import Sequence
from typing import Any, Protocol

from sqlalchemy import Engine, and_, case, column, exists, func, not_, or_, table, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import ScalarSelect
from sqlmodel import Session, select

from codemie.clients.postgres import get_session
from codemie.service.feed_wake import conversation_key, mark, session_key
from codemie.configs import config, logger
from codemie.repository.caller_snapshot import CallerRows, caller_rows, caller_snapshot_statement
from codemie.repository.codeminions_background_ingest import clear_active_background_tasks
from codemie.repository.codeminions_turn_boundaries import (
    ENDED_TURN_KINDS,
    OPENER_SPECS,
    boundary_condition,
    read_pairing,
)
from codemie.repository.codeminions_outbox_repository import insert_message
from codemie.rest_api.models.codeminions import (
    BINDING_KIND_SESSION,
    INACTIVE_BACKGROUND_STATES,
    BackgroundTaskStatus,
    CodeMinionsBackgroundTask,
    CodeMinionsBinding,
    CodeMinionsChannelPosition,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    EventOrigin,
    OutboxState,
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    SnapshotStep,
    utcnow,
)
from codemie.service.codeminions.channel.outbox import (
    CHECKPOINT_KIND,
    INTERRUPT_KIND,
    STOP_KIND,
    ControlMessage,
    agent_message,
    checkpoint_retry_message_id,
    control_message_id,
    interrupt_message_id,
    stop_step_message_id,
)
from codemie.service.codeminions.sessions.user_kinds import LIMIT_REASON
from codemie.service.codeminions.quota.accrual import accrue
from codemie.service.codeminions.quota.admission import gate
from codemie.service.codeminions.quota.policy import DEFAULT_SIZE, SLOT_HOLDING_STATES
from codemie.service.codeminions.sessions.states import STEP_KINDS_BY_STATE, allowed
from codemie.service.codeminions.event_kinds import (
    AGENT_QUESTION,
    AGENT_TURN_END,
    AGENT_UPDATE,
    APPROVAL_DECIDED,
    APPROVAL_REQUESTED,
    BACKGROUND_TASK_ENDED,
    BACKGROUND_TASK_EVENT,
    BACKGROUND_TASK_STARTED,
    BACKGROUND_TURN_ENDED,
    BACKGROUND_TURN_STARTED,
    USER_ANSWER,
    USER_MESSAGE,
)

_S = CodeMinionsSession
_P = CodeMinionsChannelPosition
_T = CodeMinionsBackgroundTask
_HOLD_CLEARING_STATES = INACTIVE_BACKGROUND_STATES

# The session configuration key the chat sets when it has delivered the files of a files-first start.
FILES_RELEASED = "files_released"


def _transition_guards(session_id: str, version: int, from_states: list[str], to: str) -> list[Any]:
    """The WHERE of a guarded transition: the version, the source states, no live step, and the revoked rule.

    A revoked session is never revived: entering ``resuming`` needs a live row, and leaving ``resuming`` for ``work``
    needs one too.
    """
    guards = [_S.id == session_id, _S.version == version, _S.state.in_(from_states), _S.step_kind.is_(None)]
    if to == SessionState.RESUMING:
        guards.append(_S.revoked.is_(False))
    elif to == SessionState.WORK:
        guards.append(or_(_S.revoked.is_(False), _S.state != SessionState.RESUMING))
    return guards


def _after_transition(db: Session, session_id: str, old: str | None, to: str) -> None:
    """What a won transition writes after its update: the channel position's retire mark on entering ``resuming``
    from another state, the compute accrual up to now (sets or clears the usage cursor from the new state), then the
    session's touch."""
    if to == SessionState.RESUMING and old != SessionState.RESUMING:
        _retire_channel_position(db, session_id)
    accrue(db, session_id, utcnow())
    _touched(db, session_id)


def _retire_channel_position(db: Session, session_id: str) -> None:
    """Mark the channel position the stream stops at as retired and clear active background tasks/overflow; both
    retired values are taken in SQL, in the caller's transaction, from the row's own generation and stored seq."""
    db.exec(
        update(_P)
        .where(_P.session_id == session_id)
        .values(
            retired_generation=_P.generation,
            retired_seq=_P.stored_seq,
            background_overflow_at=None,
        )
        .execution_options(synchronize_session=False)
    )
    clear_active_background_tasks(db, session_id, clear_overflow=False)


def _clear_background_hold(db: Session, session_id: str) -> None:
    """Clear active background tasks, pending deliveries, and overflow on leaving active work (called after updating
    ``codeminions_sessions`` and before ``_record`` so the global lock order stays ``sessions -> channel_positions ->
    background_tasks -> event_counters``)."""
    clear_active_background_tasks(db, session_id, clear_overflow=True)


_R = CodeMinionsSessionSnapshot
_B = CodeMinionsBinding
_EV = CodeMinionsSessionEvent
_UPDATE_EV = aliased(CodeMinionsSessionEvent)


# The chat table (``Conversation``, rest_api/models/conversation.py) by name only, so this repository does not load the
# chat models; ``CodeMinionsSession.conversation_id`` holds a ``conversations.id``.
CONVERSATIONS_TABLE = table("conversations", column("id"))

# The idle signal (spec AC16): the newest of ``ACTIVITY_KINDS`` (the kinds of the activity partial index) decides.
# A session may sleep when it is one of ``QUIET_KINDS``: the turn ended, or the agent waits on a question or an
# approval; a user message, answer or decision means a turn may run.
ACTIVITY_KINDS: tuple[str, ...] = (
    USER_MESSAGE,
    USER_ANSWER,
    AGENT_TURN_END,
    AGENT_QUESTION,
    APPROVAL_REQUESTED,
    APPROVAL_DECIDED,
    BACKGROUND_TASK_STARTED,
    BACKGROUND_TASK_EVENT,
    BACKGROUND_TASK_ENDED,
    BACKGROUND_TURN_STARTED,
    BACKGROUND_TURN_ENDED,
)
QUIET_KINDS: tuple[str, ...] = (
    *ENDED_TURN_KINDS,
    AGENT_QUESTION,
    APPROVAL_REQUESTED,
    BACKGROUND_TASK_ENDED,
)
_TURN_END_QUIET_KINDS: tuple[str, ...] = (*ENDED_TURN_KINDS, BACKGROUND_TASK_ENDED)
_UPDATE_KIND = AGENT_UPDATE
# ACP session updates that carry no agent work: the adapter may send them after a turn ends (e.g. the session title).
_METADATA_UPDATES = (
    "session_info_update",
    "available_commands_update",
    "config_option_update",
    "usage_update",
    "current_mode_update",
)
IDLE_BATCH = 50  # idle candidates per reconcile pass
IDLE_PAGES = 10  # keyset pages of time candidates one ``idle_candidate_ids`` call reads at most
IDLE_BACKSTOP_FACTOR = 4  # an open opener with no host event for this many idle times no longer keeps a session up


@dataclass(frozen=True)
class SweepCandidate:
    """One ``sweep_candidates`` row: a session with a chat and its finished-turn bookkeeping."""

    session_id: str
    conversation_id: str
    created_at: datetime
    last_turn_end_ordinal: int  # the latest turn boundary (``boundary_condition``), not only an agent.turn_end
    turn_count: int
    # The session's owner and assistant: the pair writer takes only the owner's chat of that assistant.
    user_id: str | None = None
    assistant_id: str | None = None

    @property
    def cursor(self) -> tuple[datetime, str]:
        """The ``after`` value that continues the sweep past this row."""
        return self.created_at, self.session_id


def _has_running_background_task() -> Any:
    """Indexed EXISTS predicate: a running background task/monitor in the current generation holds wakefulness
    indefinitely (AC1/AC2/D1)."""
    return exists().where(
        _T.session_id == _S.id,
        _T.generation == _P.generation,
        _T.status == BackgroundTaskStatus.RUNNING,
    )


def _has_background_hold(backstop_before: datetime) -> Any:
    """Indexed EXISTS hold predicate: a running task or tracked pending delivery holds wakefulness until delivered or
    stopped (AC2/D1/D5); only the unbounded ``background_overflow_at`` fallback expires at ``backstop_before``."""
    running_task = _has_running_background_task()
    pending_delivery = exists().where(
        _T.session_id == _S.id,
        _T.generation == _P.generation,
        _T.pending_delivery_id.is_not(None),
    )
    overflow_hold = and_(_P.background_overflow_at.is_not(None), _P.background_overflow_at >= backstop_before)
    return or_(running_task, pending_delivery, overflow_hold)


def _idle_time_candidates(
    quiet_before: datetime,
    limit: int,
    after: tuple[datetime, str] | None,
    session_id: str | None = None,
    backstop_before: datetime | None = None,
) -> Any:
    """One keyset page (``(stored_at, id)`` after ``after``) of the ``work`` sessions quiet since before
    ``quiet_before`` (``idle_candidate_ids``): rows of session id ``sid``, the newest activity event's ``kind`` and
    ``stored_at``; only ``session_id``'s when given (``is_quiet``).

    A started autonomous turn (``background.turn.started``) with no host activity since ``backstop_before`` is
    reclaimed by the backstop even when a sibling monitor is active."""
    effective_backstop = backstop_before if backstop_before is not None else quiet_before
    work = select(_S.id).where(_work_without_step())
    newest = (
        select(_EV.session_id.label("sid"), func.max(_EV.ordinal).label("top"))
        .where(_EV.kind.in_(ACTIVITY_KINDS), _EV.session_id.in_(work))
        .group_by(_EV.session_id)
        .subquery()
    )
    non_metadata = func.coalesce(_UPDATE_EV.payload["update"]["sessionUpdate"].astext, "").not_in(_METADATA_UPDATES)
    # The agent updated after the newest activity event: a turn is live.
    updated_after = (
        select(func.count())
        .select_from(_UPDATE_EV)
        .where(
            _UPDATE_EV.session_id == _S.id,
            _UPDATE_EV.kind == _UPDATE_KIND,
            _UPDATE_EV.ordinal > newest.c.top,
            # Metadata the ACP adapter sends after a turn ends is not agent work (live walk B3).
            non_metadata,
        )
        .scalar_subquery()
    )
    updated_since_backstop = (
        select(func.count())
        .select_from(_UPDATE_EV)
        .where(
            _UPDATE_EV.session_id == _S.id,
            _UPDATE_EV.kind == _UPDATE_KIND,
            _UPDATE_EV.ordinal > newest.c.top,
            _UPDATE_EV.stored_at >= effective_backstop,
            non_metadata,
        )
        .scalar_subquery()
    )
    normal_quiet = and_(
        not_(_has_background_hold(effective_backstop)),
        _EV.kind.in_(QUIET_KINDS),
        updated_after == 0,
        _EV.stored_at < quiet_before,
        _S.state_since < quiet_before,
    )
    stuck_autonomous_turn = and_(
        not_(_has_running_background_task()),
        _EV.kind == BACKGROUND_TURN_STARTED,
        _EV.stored_at < effective_backstop,
        _S.state_since < effective_backstop,
        updated_since_backstop == 0,
    )
    statement = (
        select(_S.id.label("sid"), _EV.kind, _EV.stored_at)
        .join(newest, newest.c.sid == _S.id)
        .join(_EV, and_(_EV.session_id == newest.c.sid, _EV.ordinal == newest.c.top))
        .outerjoin(_P, _P.session_id == _S.id)
        .where(
            _work_without_step(),
            _S.revoked.is_(False),
            or_(normal_quiet, stuck_autonomous_turn),
        )
        .order_by(_EV.stored_at, _S.id)
        .limit(limit)
    )
    if session_id is not None:
        statement = statement.where(_S.id == session_id)
    if after is not None:
        statement = statement.where(or_(_EV.stored_at > after[0], and_(_EV.stored_at == after[0], _S.id > after[1])))
    return statement


def _without_open_turns(db: Session, page: list[Any], backstop_before: datetime) -> list[str]:
    """Ids of the ``page`` rows (``_idle_time_candidates``) not held by an open turn: a row whose newest event is a
    turn end or background task/turn end is held while the turn pairing has an open opener and its newest host event
    (else that event) is not before ``backstop_before``."""
    ended = [row for row in page if row.kind in _TURN_END_QUIET_KINDS]
    busy = {sid for sid in (row.sid for row in ended) if read_pairing(db, sid).open}
    host = _newest_host_events(db, busy)
    return [row.sid for row in page if row.sid not in busy or host.get(row.sid, row.stored_at) < backstop_before]


def _newest_host_events(db: Session, session_ids: Collection[str]) -> dict[str, datetime]:
    """The ``stored_at`` of each session's newest host event, for those of ``session_ids`` that have one (one query)."""
    if not session_ids:
        return {}
    statement = (
        select(_EV.session_id, func.max(_EV.stored_at))
        .where(_EV.session_id.in_(sorted(session_ids)), _EV.origin == EventOrigin.HOST)
        .group_by(_EV.session_id)
    )
    return dict(db.exec(statement).all())


def restart_step_clock(db: Session, session_id: str, message_id: str) -> None:
    """Inside the write that records a step's control message as sent: restart ``step_since`` (and bump ``version``)
    of the session whose live step's message is ``message_id`` in phase ``host``, so a step whose deadline counts
    from the send (``clock_from_send``: the ``session.stop`` step, sent after the post-resume ``hello``) counts from
    it, not from the begin write. Any other session or phase is left alone."""
    now = utcnow()
    result = db.exec(
        update(_S)
        .where(
            _S.id == session_id,
            _S.step_message_id == message_id,
            _S.snapshot_step == SnapshotStep.HOST,
        )
        .values(step_since=now, version=_S.version + 1, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if _won(result):
        _touched(db, session_id)


def current_binding_id(session_id: Any) -> ScalarSelect:
    """A scalar subquery: the id of the current binding of the session ``session_id`` (a value or a column of the
    enclosing query, which it correlates to) - its newest open binding of kind ``session``, ordered by
    ``created_at, id``. The one definition hello, the poller, messages and callers share; compare ``Binding.id``
    with it (``_B.id == current_binding_id(_S.id)``) to select or test the current binding.
    """
    newest = aliased(CodeMinionsBinding)
    return (
        select(newest.id)
        .where(newest.session_id == session_id, newest.kind == BINDING_KIND_SESSION, newest.ended_at.is_(None))
        .order_by(newest.created_at.desc(), newest.id.desc())
        .limit(1)
        .scalar_subquery()
    )


# Row states whose provider tag may still exist (spec "Snapshots": deleted once a newer snapshot is ready).
TAG_HOLDING_STATES = (
    SnapshotRowState.PENDING,
    SnapshotRowState.READY,
    SnapshotRowState.UNCERTAIN,
    SnapshotRowState.DELETE_FAILED,
)
# States without a marker that still carry a step deadline (counted from ``state_since``); ``starting`` has its own.
_UNMARKED_DEADLINE_STATES = (SessionState.RESUMING, SessionState.STOPPING)
# Stop-row states retention may still delete: ``uncertain`` is left to the uncertain-row handling.
_RETAINED_ROW_STATES = (SnapshotRowState.READY, SnapshotRowState.PENDING, SnapshotRowState.DELETE_FAILED)


@dataclass(frozen=True)
class SnapshotStart:
    """How ``begin_snapshot`` moves the session and labels the row: ``to_state``/``phase`` move the session in the
    same guarded update; ``template_name`` is recorded on the ``taking`` row."""

    to_state: str | None = None
    phase: str | None = None
    template_name: str | None = None


_NO_MOVE = SnapshotStart()


@dataclass(frozen=True)
class RowEnd:
    """The snapshot row ``end_step`` ends with the step: row ``snapshot_id`` (the step's marker) records ``state``,
    and ``uid`` when given."""

    snapshot_id: str
    state: str
    uid: str | None = None


# A move into one of these states ends a recorded stop intent (``stop_requested_reason``): the stop runs or the
# session ended. Every guarded writer into them clears it in the same write.
_INTENT_ENDING_STATES = frozenset({SessionState.STOPPING, SessionState.STOPPED, SessionState.FAILED})
# The states a Stop may be recorded in as an intent, and the ones its stop runs from once no step is live.
STOP_INTENT_STATES = (
    SessionState.STARTING,
    SessionState.WORK,
    SessionState.SUSPENDING,
    SessionState.SUSPENDED,
    SessionState.RESUMING,
)
STOP_INTENT_RUN_STATES = (SessionState.STARTING, SessionState.WORK, SessionState.SUSPENDED)


def _intent_end(to: str | None) -> dict[str, Any]:
    """The column write that clears the stop intent of a move into ``to``; nothing for any other move."""
    return {"stop_requested_reason": None} if to in _INTENT_ENDING_STATES else {}


def _stop_at_end(to: str | None) -> dict[str, Any]:
    """The column write that ends the stop clock (``stop_requested_at``) of a move into ``to``: ``stopped`` and
    ``failed`` end it (and ``failed`` clears any stale ``limit_scope``); ``stopping`` keeps it (the stop it belongs
    to is running), as does any other move."""
    if to == SessionState.FAILED:
        return {"stop_requested_at": None, "limit_scope": None}
    return {"stop_requested_at": None} if to == SessionState.STOPPED else {}


def _states_for(kind: str) -> list[SessionState]:
    """The states a step of ``kind`` may be live in (``STEP_KINDS_BY_STATE``)."""
    return [state for state, kinds in STEP_KINDS_BY_STATE.items() if kind in kinds]


@dataclass(frozen=True)
class BindActor:
    """What ``bind_actor`` guards on and writes: the session must be at ``version`` in ``expected_state``;
    ``actor_uid`` goes on binding ``binding_id`` and ``template`` on the session."""

    version: int
    expected_state: str
    binding_id: str
    actor_uid: str
    template: str | None


@dataclass(frozen=True)
class Cutoffs:
    """The cutoffs ``take_over`` expires on (naive UTC): ``step`` (``utcnow() - step deadline``) for a marker and for
    ``resuming``/``stopping`` without one, ``start`` (``utcnow() - start deadline``) for ``starting`` without one.
    ``resume_giveup`` (``utcnow() - resume deadline``) is not used by ``take_over``: ``Settler`` compares it with the
    session's ``resuming_since`` to give up on a ``resuming`` session (None: no give-up)."""

    step: datetime
    start: datetime
    resume_giveup: datetime | None = None


def _unclaimed_open_binding(binding_id: Any = None, created_before: datetime | None = None) -> Any:
    """EXISTS: the session's open (current) binding has no ``claimed_at`` (no ``hello`` answered on it yet), is
    ``binding_id`` when given, and was created before ``created_before`` when given. Correlates to the enclosing
    session row."""
    conditions = [_B.id == current_binding_id(_S.id), _B.claimed_at.is_(None)]
    if binding_id is not None:
        conditions.append(_B.id == binding_id)
    if created_before is not None:
        conditions.append(_B.created_at < created_before)
    return exists().where(*conditions)


def _work_without_step() -> Any:
    """A ``work`` session in phase ``work`` with no live step (``resuming`` is its own state, so it is excluded)."""
    return and_(_S.state == SessionState.WORK, _S.phase == SessionPhase.WORK, _S.step_kind.is_(None))


class _GuardLost(Exception):
    """Raised inside a SAVEPOINT to undo its writes when a guard loses."""


def _require_allowed(from_states: Iterable[str], to: str) -> None:
    for src in from_states:
        if not allowed(SessionState(src), SessionState(to)):
            raise ValueError(f"CodeMinions session transition {src} -> {to} is not allowed")


def _open_binding_token(session_id: str) -> ScalarSelect[str | None]:
    """Scalar subquery: ``token_enc`` of the session's open binding (the one ``open_binding`` returns)."""
    return _open_binding_column(session_id, _B.token_enc)


def _open_binding_version(session_id: str) -> ScalarSelect[int | None]:
    """Scalar subquery: ``contract_version`` of the session's open binding (None before its first ``hello``)."""
    return _open_binding_column(session_id, _B.contract_version)


def _open_binding_column(session_id: str, column: Any) -> ScalarSelect:
    return (
        select(column)
        .where(_B.session_id == session_id, _B.kind == BINDING_KIND_SESSION, _B.ended_at.is_(None))
        .order_by(_B.created_at.desc(), _B.id.desc())
        .limit(1)
        .scalar_subquery()
    )


def _write_interrupt(
    db,
    session_id: str,
    snapshot_id: str,
    checkpoint_message_id: str,
    *,
    stop_background: bool = False,
    bg_stop_reason: str | None = None,
) -> bool:
    """The ``session.interrupt`` row sent before one checkpoint attempt of the stop of a ``work`` session: written
    ahead of the attempt's row (lower ordinal), in the snapshot (an ended snapshot loses it)."""
    payload: dict[str, Any] = {}
    if stop_background:
        payload["stop_background"] = True
        if isinstance(bg_stop_reason, str) and bg_stop_reason:
            payload["stop_reason"] = bg_stop_reason
    return insert_message(
        db, session_id, interrupt_message_id(checkpoint_message_id), INTERRUPT_KIND, payload, snapshot_id=snapshot_id
    )


def _write_snapshot_messages(  # noqa: PLR0913  # the rows of one winning begin
    db,
    session_id: str,
    snapshot_id: str,
    message: ControlMessage | None,
    agent_binding_id: str | None,
    agent_task: str | None,
    interrupt: bool,
    stop_background: bool = False,
) -> None:
    """The outbox rows a winning ``begin_snapshot`` writes inside its SAVEPOINT; ``ValueError`` when
    ``agent_binding_id`` comes without its ``agent_task`` (``session.agent`` requires it)."""
    if agent_binding_id is not None and agent_task is None:
        raise ValueError("agent_binding_id needs its agent_task")
    if interrupt:
        msg_payload = message.payload if message is not None and isinstance(message.payload, dict) else {}
        bg_stop_reason = msg_payload.get("stop_reason") if isinstance(msg_payload.get("stop_reason"), str) else None
        _write_interrupt(
            db,
            session_id,
            snapshot_id,
            control_message_id(snapshot_id),
            stop_background=stop_background,
            bg_stop_reason=bg_stop_reason,
        )
    if message is not None:
        insert_message(
            db, session_id, control_message_id(snapshot_id), message.kind, message.payload, snapshot_id=snapshot_id
        )
    if agent_binding_id is not None:
        # A Clear bumps ``reset_epoch`` in any state, so one during setup leaves the session past epoch 0: the agent row
        # carries the epoch read here, in the winning transaction, or delivery would drop it as foreign. While that
        # Clear is unsettled (``reset_owed`` set) the task is the discarded prompt: no startup row, the user's next
        # message takes the start slot (as ``replace._bind_write`` does).
        epoch, owed = db.exec(select(_S.reset_epoch, _S.reset_owed).where(_S.id == session_id)).first() or (0, None)
        if owed is None:
            agent = agent_message(agent_binding_id, agent_task, epoch or 0)
            insert_message(db, session_id, agent.message_id, agent.kind, agent.payload)


def _won(result) -> bool:
    return result.rowcount == 1


_CLEAR_CREATE_LOCK_NAMESPACE = "codeminions-clear-create:"


def lock_conversation_session_in(db: Session, conversation_id: str) -> None:
    """Transaction-scoped PostgreSQL advisory lock per conversation, taken before both the first session insert and
    Clear's session lookup so they serialize even before a session row exists (no-op on SQLite)."""
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    digest = hashlib.blake2b(f"{_CLEAR_CREATE_LOCK_NAMESPACE}{conversation_id}".encode(), digest_size=8).digest()
    k1 = int.from_bytes(digest[:4], "big", signed=True)
    k2 = int.from_bytes(digest[4:], "big", signed=True)
    db.exec(text("SELECT pg_advisory_xact_lock(:k1, :k2)").bindparams(k1=k1, k2=k2))


def _touched(db: Session, session_id: str) -> None:
    """Mark ``session:<session_id>`` on ``db``: the commit changes the session row, so a feed tailing the session
    re-reads its state (``service/feed_wake.py``). Every write of the session row calls it once it won."""
    mark(db, session_key(session_id))


class StatusRecorder(Protocol):
    """Called by a guarded writer that won its state change, inside the writer's transaction ``db`` and as its last
    write (the recorder may take the session's event counter lock): ``old_state`` and ``new_state`` are the states the
    write moved between, ``fields`` the extra column values the write set. A raise rolls the whole write back."""

    def __call__(
        self, db: Session, session_id: str, old_state: str, new_state: str, fields: dict[str, Any]
    ) -> None: ...


# The admission gate: runs on the writer's db before it commits and raises a refusal to stop the write. Takes the
# session (a row or its id, project and user) and the time.
Admit = Callable[[Session, Any, datetime], None]


class CodeMinionsSessionRepository:
    """Reads and guarded writes of CodeMinions sessions, bindings and snapshot rows. Stateless."""

    def __init__(
        self, engine: Engine | None = None, recorder: StatusRecorder | None = None, admit: Admit = gate
    ) -> None:
        # None means the application engine (``get_session`` default); tests pass their own.
        self._engine = engine
        # None: the writers record nothing (the repository does not import the event module that implements it).
        self._recorder = recorder
        # The admission gate, by default the quota gate. Run on the writer's own db before it commits, for a write
        # that takes a slot.
        self._admit = admit

    @property
    def recorder(self) -> StatusRecorder | None:
        """The status recorder the guarded writers call inside their transaction (None: none)."""
        return self._recorder

    @property
    def engine(self) -> Engine | None:
        """The engine this repository writes through (None: the application engine), for a sibling repository that
        must read the same database."""
        return self._engine

    # --- reads ------------------------------------------------------------------------------------------------------

    def get(self, session_id: str) -> CodeMinionsSession | None:
        with get_session(self._engine) as db:
            return db.get(_S, session_id)

    def list(
        self,
        user_id: str | None = None,
        conversation_id: str | None = None,
        assistant_id: str | None = None,
        owned_only: bool = False,
    ) -> list[CodeMinionsSession]:
        """Sessions newest first, narrowed by the given filters; ``owned_only`` drops the rows with no assistant
        (the sessions the admin API started)."""
        statement = select(_S).order_by(_S.created_at.desc(), _S.id.desc())
        if user_id is not None:
            statement = statement.where(_S.user_id == user_id)
        if conversation_id is not None:
            statement = statement.where(_S.conversation_id == conversation_id)
        if assistant_id is not None:
            statement = statement.where(_S.assistant_id == assistant_id)
        if owned_only:
            statement = statement.where(_S.assistant_id.is_not(None))
        with get_session(self._engine) as db:
            return list(db.exec(statement).all())

    def live_in_deleted_chats(self, conversation_ids: Collection[str] | None = None) -> list[CodeMinionsSession]:
        """Sessions neither stopped nor failed whose chat row is gone, oldest first; ``conversation_ids`` narrows
        them to those chats. A session with no chat is never one of them."""
        chat = CONVERSATIONS_TABLE
        statement = (
            select(_S)
            .where(
                _S.conversation_id.is_not(None),
                _S.state.not_in((SessionState.STOPPED, SessionState.FAILED)),
                ~exists().where(chat.c.id == _S.conversation_id),
            )
            .order_by(_S.created_at, _S.id)
        )
        if conversation_ids is not None:
            statement = statement.where(_S.conversation_id.in_(list(conversation_ids)))
        with get_session(self._engine) as db:
            return list(db.exec(statement).all())

    def live_revoked(self) -> list[CodeMinionsSession]:
        """Revoked sessions that still need stopping or actor cleanup: neither stopped nor failed, or stopped with an
        open binding left behind, oldest first."""
        has_open = exists().where(
            _B.session_id == _S.id,
            _B.kind == BINDING_KIND_SESSION,
            _B.ended_at.is_(None),
        )
        statement = (
            select(_S)
            .where(
                _S.revoked.is_(True),
                or_(
                    _S.state.not_in((SessionState.STOPPED, SessionState.FAILED)),
                    and_(_S.state == SessionState.STOPPED, has_open),
                ),
            )
            .order_by(_S.created_at, _S.id)
        )
        with get_session(self._engine) as db:
            return list(db.exec(statement).all())

    def sweep_candidates(self, limit: int, after: tuple[datetime, str] | None) -> list[SweepCandidate]:
        """Up to ``limit`` sessions that have a ``conversation_id`` and at least one finished turn, newest first
        (``created_at`` desc, ``id`` desc), each with its latest turn boundary ordinal and its finished-turn count.
        A boundary is an ``agent.turn_end`` or a stop stamped with a turn id (``boundary_condition``, the rule of
        ``boundaries``), so one grouped count gives the turns.

        ``after`` is a keyset cursor: the ``cursor`` (``(created_at, id)``) of the last row of the previous page; the
        page holds the sessions strictly older than it in that order. None starts from the newest.
        """
        ends = (
            select(
                _EV.session_id.label("sid"),
                func.max(_EV.ordinal).label("last_end"),
                func.count().label("turns"),
            )
            .where(boundary_condition())
            .group_by(_EV.session_id)
            .subquery()
        )
        statement = (
            select(_S.id, _S.conversation_id, _S.created_at, ends.c.last_end, ends.c.turns, _S.user_id, _S.assistant_id)
            .join(ends, ends.c.sid == _S.id)
            .where(_S.conversation_id.is_not(None))
            .order_by(_S.created_at.desc(), _S.id.desc())
            .limit(limit)
        )
        if after is not None:
            created_at, session_id = after
            statement = statement.where(
                or_(_S.created_at < created_at, and_(_S.created_at == created_at, _S.id < session_id))
            )
        with get_session(self._engine) as db:
            return [SweepCandidate(*row) for row in db.exec(statement).all()]

    def binding(self, session_id: str) -> CodeMinionsBinding | None:
        """The session's newest binding of kind ``session``."""
        statement = (
            select(_B)
            .where(_B.session_id == session_id, _B.kind == BINDING_KIND_SESSION)
            .order_by(_B.created_at.desc())
            .limit(1)
        )
        with get_session(self._engine) as db:
            return db.exec(statement).first()

    def binding_by_actor(self, actor_name: str) -> CodeMinionsBinding | None:
        """The open binding of ``actor_name``, whether or not it is its session's current one.

        For snapshot hooks, which must still resolve the OLD actor while a replace is under way. It is not an identity
        check: use ``current_binding_by_actor`` (``sessions.callers.caller_by_actor``) wherever the caller's
        credentials are decided, since a replaced actor must not keep them.
        """
        statement = select(_B).where(_B.actor_name == actor_name, _B.ended_at.is_(None))
        with get_session(self._engine) as db:
            return db.exec(statement).first()

    def current_binding_by_actor(
        self, actor_name: str, actor_uid: str
    ) -> tuple[CodeMinionsBinding, CodeMinionsSession] | None:
        """The binding of ``actor_name`` and its session, only when it is the session's current binding (the newest
        open one, as ``open_binding`` says) and its ``actor_uid`` equals ``actor_uid``; one read.

        Ended bindings, a NULL uid, the old binding during a replace and an unknown name give ``None``. Unlike
        ``binding_by_actor`` this is the check for credentials (``sessions.callers.caller_by_actor``).
        """
        statement = (
            select(_B, _S)
            .join(_S, _S.id == _B.session_id)
            .where(_B.actor_name == actor_name, _B.actor_uid == actor_uid, _B.id == current_binding_id(_B.session_id))
        )
        with get_session(self._engine) as db:
            row = db.exec(statement).first()
            return None if row is None else (row[0], row[1])

    def current_caller_snapshot(self, actor_name: str, actor_uid: str) -> CallerRows | None:
        """Everything the gateway decides a request on, in one statement on one session (``caller_snapshot_statement``):
        the current binding of ``actor_name`` with uid ``actor_uid`` (as ``current_binding_by_actor`` rules) and its
        session, the owner's users row and memberships, and the rows of the session's phase setting ids.
        ``None`` when that binding is not its session's current one. Never cached: a stop or revoke shows on the next
        call.

        The loaded models are expunged before the session closes, one by one (inside a joined ``transactional_session``
        only these rows leave it); every column was read by the statement, so nothing lazy-loads later."""
        with get_session(self._engine) as db:
            rows = list(db.exec(caller_snapshot_statement(actor_name, actor_uid)).all())
            if not rows:
                return None
            loaded = {id(model): model for row in rows for model in row[:4] if model is not None}
            for model in loaded.values():
                db.expunge(model)
            return caller_rows(rows)

    def open_binding(self, session_id: str) -> CodeMinionsBinding | None:
        """The session's current binding: its newest binding of kind ``session`` that is not ended."""
        with get_session(self._engine) as db:
            return db.exec(select(_B).where(_B.id == current_binding_id(session_id))).first()

    def open_session_binding_ids(self, session_ids: Sequence[str], *, db: Session | None = None) -> set[str]:
        """Session IDs from ``session_ids`` that currently hold an open ``session`` binding."""
        if not session_ids:
            return set()
        chunk_size = 500
        open_ids: set[str] = set()

        def _query(active_db: Session) -> None:
            for start in range(0, len(session_ids), chunk_size):
                chunk = list(session_ids[start : start + chunk_size])
                rows = active_db.exec(
                    select(_B.session_id)
                    .where(
                        _B.session_id.in_(chunk),
                        _B.kind == BINDING_KIND_SESSION,
                        _B.ended_at.is_(None),
                    )
                    .distinct()
                ).all()
                open_ids.update(rows)

        if db is not None:
            _query(db)
        else:
            with get_session(self._engine) as owned_db:
                _query(owned_db)
        return open_ids

    def get_snapshot(self, snapshot_id: str) -> CodeMinionsSessionSnapshot | None:
        with get_session(self._engine) as db:
            return db.get(_R, snapshot_id)

    def latest_snapshot(self, session_id: str, reason: str | None = None) -> CodeMinionsSessionSnapshot | None:
        """The newest row by ``taken_at`` (ties broken by id), of ``reason`` when given. For display and reuse
        only: a marker's row is looked up by id (``get_snapshot``), since ``taken_at`` is an app-pod clock."""
        statement = select(_R).where(_R.session_id == session_id)
        if reason is not None:
            statement = statement.where(_R.reason == reason)
        statement = statement.order_by(_R.taken_at.desc(), _R.id.desc()).limit(1)
        with get_session(self._engine) as db:
            return db.exec(statement).first()

    def newest_restorable(self, session_id: str) -> CodeMinionsSessionSnapshot | None:
        """The newest ``ready`` row a same-session restore or lost-actor replace may take (spec AC8).

        Rows are ordered by (``taken_at``, ``id``) and the reason does not matter: a stop row, including a forced or
        failed one, is no floor, so once every newer ready row is gone an older ready row is returned.
        """
        statement = select(_R).where(_R.session_id == session_id, _R.state == SnapshotRowState.READY)
        with get_session(self._engine) as db:
            return db.exec(statement.order_by(_R.taken_at.desc(), _R.id.desc()).limit(1)).first()

    def newest_stop_row(self, session_id: str) -> CodeMinionsSessionSnapshot | None:
        """The newest row with reason ``stop`` in any state (an uncertain stop row is still the stop's row)."""
        return self.latest_snapshot(session_id, SnapshotReason.STOP)

    def continue_source(
        self, session_id: str, session: CodeMinionsSession | None = None
    ) -> CodeMinionsSessionSnapshot | None:
        """The one reader of the continue source chosen at the stop (``_stamp_stop``), in whatever state it is now.

        While the window is open (``continue_until`` set): the row whose ``retain_until`` equals it. A failed continue
        (``failed`` with a ``stop_reason``: the continue cleared the window, then failed): the row with the newest
        ``retain_until``, the last stop's choice. Any other session has none: a continue or restore that reached
        ``work`` ended the stop, so an earlier stop's stamp binds nothing. ``session`` is the session as the caller
        already read it (one consistent read with the version it guards on); None reads it here."""
        with get_session(self._engine) as db:
            session = session or db.get(_S, session_id)
            if session is None:
                return None
            statement = select(_R).where(_R.session_id == session_id)
            if session.continue_until is not None:
                statement = statement.where(_R.retain_until == session.continue_until)
            elif session.state == SessionState.FAILED and session.stop_reason is not None:
                statement = statement.where(_R.retain_until.is_not(None))
            else:
                return None
            statement = statement.order_by(_R.retain_until.desc(), _R.taken_at.desc(), _R.id.desc()).limit(1)
            return db.exec(statement).first()

    def list_snapshots(
        self, session_id: str | None = None, state: str | None = None
    ) -> list[CodeMinionsSessionSnapshot]:
        """Snapshot rows, newest first, optionally of one session and/or one row state."""
        statement = select(_R)
        if session_id is not None:
            statement = statement.where(_R.session_id == session_id)
        if state is not None:
            statement = statement.where(_R.state == state)
        statement = statement.order_by(_R.taken_at.desc(), _R.id.desc())
        with get_session(self._engine) as db:
            return list(db.exec(statement).all())

    def rows_holding_tag(
        self, session_id: str, older_than: datetime, exclude_id: str | None = None
    ) -> list[CodeMinionsSessionSnapshot]:
        """Rows taken before ``older_than`` whose provider tag may still exist. With ``exclude_id`` (the newer row
        itself), a row taken at the same instant counts as older too."""
        older = _R.taken_at < older_than
        if exclude_id is not None:
            older = or_(older, and_(_R.taken_at == older_than, _R.id != exclude_id))
        statement = (
            select(_R)
            .where(_R.session_id == session_id, older, _R.state.in_(TAG_HOLDING_STATES))
            .order_by(_R.taken_at, _R.id)
        )
        with get_session(self._engine) as db:
            return list(db.exec(statement).all())

    def pending_rows(self, session_id: str) -> list[CodeMinionsSessionSnapshot]:
        statement = (
            select(_R).where(_R.session_id == session_id, _R.state == SnapshotRowState.PENDING).order_by(_R.taken_at)
        )
        with get_session(self._engine) as db:
            return list(db.exec(statement).all())

    # --- reconcile reads (the reconciliation loop reads these each pass) ---------------------------------------------

    def open_bindings(self) -> list[CodeMinionsBinding]:
        """Every open binding of kind ``session``, including ones whose uid is not yet recorded."""
        statement = select(_B).where(_B.kind == BINDING_KIND_SESSION, _B.ended_at.is_(None))
        with get_session(self._engine) as db:
            return list(db.exec(statement).all())

    def known_tag_names(self) -> set[str]:
        """Tag names of every row that is not ``deleted`` or ``failed``: ``taking`` plus the tag-holding states."""
        states = (SnapshotRowState.TAKING, *TAG_HOLDING_STATES)
        with get_session(self._engine) as db:
            return set(db.exec(select(_R.tag_name).where(_R.state.in_(states))).all())

    def settle_candidate_ids(self, start_before: datetime | None = None) -> list[str]:
        """Ids of sessions that may hold an expired step: a live step (``step_kind`` set, with or without a marker), or
        ``starting``/``resuming``/``stopping``, or a ``work`` session without a step whose open binding has had no
        ``hello`` since before ``start_before`` (default: now minus the start deadline). A coarse selection;
        ``take_over`` (or the guarded work-without-hello write) alone decides."""
        if start_before is None:
            start_before = utcnow() - timedelta(seconds=config.CODEMINIONS_START_DEADLINE_S)
        unmarked = (SessionState.STARTING, *_UNMARKED_DEADLINE_STATES)
        without_hello = and_(_work_without_step(), _unclaimed_open_binding(created_before=start_before))
        statement = select(_S.id).where(or_(_S.step_kind.is_not(None), _S.state.in_(unmarked), without_hello))
        with get_session(self._engine) as db:
            return list(db.exec(statement).all())

    def disabled_settle_candidate_ids(self) -> list[str]:
        """Ids of sessions eligible for settle while the feature is disabled:
        ``stopping`` rows, stop-requested ``suspending``/``resuming`` rows, and revoked ``resuming``/``starting`` rows.
        Unaffected sessions are left untouched."""
        statement = select(_S.id).where(
            or_(
                _S.state == SessionState.STOPPING,
                and_(
                    _S.stop_requested_reason.is_not(None),
                    _S.state.in_((SessionState.SUSPENDING, SessionState.RESUMING)),
                ),
                and_(
                    _S.revoked.is_(True),
                    _S.state.in_((SessionState.RESUMING, SessionState.STARTING)),
                ),
            )
        )
        with get_session(self._engine) as db:
            return list(db.exec(statement).all())

    def idle_candidate_ids(
        self, quiet_before: datetime, limit: int = IDLE_BATCH, backstop_before: datetime | None = None
    ) -> list[str]:
        """Ids of ``work`` sessions (phase work, no step) whose newest ``ACTIVITY_KINDS`` event, by ordinal, is one of
        ``QUIET_KINDS``, with no agent work after it, and whose ``stored_at`` and the session's ``state_since`` are
        both before ``quiet_before``; oldest quiet first, at most ``limit``. A revoked session is never one (the revoked
        step stops it); the grouped newest-event lookup is covered by the activity kinds partial index.

        When that newest event is an ``agent.turn_end``, the turn pairing (``read_pairing``) decides: the session is a
        candidate when no opener is open, or when its newest host event (else that turn end) is before
        ``backstop_before`` (default ``IDLE_BACKSTOP_FACTOR`` idle times ago). A session waiting on a question or an
        approval is a candidate as it is. The time candidates are read by keyset ``(stored_at, id)`` pages of
        ``limit`` until ``limit`` survive or ``IDLE_PAGES`` pages are read, so held sessions never use up the batch;
        the number the pairing held back is logged."""
        if backstop_before is None:
            backstop_before = utcnow() - timedelta(seconds=IDLE_BACKSTOP_FACTOR * config.CODEMINIONS_IDLE_S)
        found: list[str] = []
        held = 0
        after: tuple[datetime, str] | None = None
        for _ in range(IDLE_PAGES):
            with get_session(self._engine) as db:
                page = list(
                    db.exec(_idle_time_candidates(quiet_before, limit, after, backstop_before=backstop_before)).all()
                )
                unheld = _without_open_turns(db, page, backstop_before)
            held += len(page) - len(unheld)
            found.extend(unheld[: limit - len(found)])
            if len(found) == limit or len(page) < limit:
                break
            after = (page[-1].stored_at, page[-1].sid)
        if held:
            logger.info(f"CodeMinions idle candidates: {held} filtered out by an open turn")
        return found

    def is_quiet(self, session_id: str, now: datetime) -> bool:
        """True when ``session_id`` would be an idle candidate with no time bound (a turn that ended, or a question or
        approval awaited; no turn in flight): the idle query of ``idle_candidate_ids`` filtered by id. ``now`` plus
        a second is the bound, so the newest event and the state change count whatever their age."""
        backstop_before = now - timedelta(seconds=IDLE_BACKSTOP_FACTOR * config.CODEMINIONS_IDLE_S)
        with get_session(self._engine) as db:
            page = list(
                db.exec(
                    _idle_time_candidates(
                        now + timedelta(seconds=1), 1, None, session_id, backstop_before=backstop_before
                    )
                ).all()
            )
            return bool(_without_open_turns(db, page, backstop_before))

    @staticmethod
    def _in_flight_foreground_openers(db: Session, session_id: str) -> list[Any]:
        """Open ``client_outbox`` openers that are actually executing on the host (not queued behind an earlier open
        autonomous turn and not still strictly ``PENDING`` in the outbox)."""
        open_ops = read_pairing(db, session_id).open
        earliest_host = min(
            (op.ordinal for op in open_ops if OPENER_SPECS[op.kind].origin == "host_event"),
            default=None,
        )
        candidates = [
            op
            for op in open_ops
            if OPENER_SPECS[op.kind].origin == "client_outbox" and (earliest_host is None or op.ordinal < earliest_host)
        ]
        if not candidates:
            return []
        named_ids = sorted({op.message_id for op in candidates if op.message_id})
        if not named_ids:
            return candidates
        rows = db.exec(
            select(CodeMinionsOutboxMessage.message_id, CodeMinionsOutboxMessage.state).where(
                CodeMinionsOutboxMessage.session_id == session_id,
                CodeMinionsOutboxMessage.message_id.in_(named_ids),
            )
        ).all()
        states_by_id: dict[str, set[str]] = {}
        for mid, state in rows:
            states_by_id.setdefault(mid, set()).add(state)
        delivered_states = {OutboxState.ACCEPTED, OutboxState.COVERED}
        return [
            op
            for op in candidates
            if not op.message_id
            or not states_by_id.get(op.message_id)
            or bool(states_by_id[op.message_id] & delivered_states)
        ]

    def has_foreground_turn(self, session_id: str, now: datetime) -> bool:
        """True when ``session_id`` has an in-flight foreground turn (an open ``client_outbox`` opener not queued
        behind an autonomous turn or still pending in outbox, whose newest activity is within the idle backstop)."""
        backstop_before = now - timedelta(seconds=IDLE_BACKSTOP_FACTOR * config.CODEMINIONS_IDLE_S)
        with get_session(self._engine) as db:
            foreground = self._in_flight_foreground_openers(db, session_id)
            if not foreground:
                return False
            opener_at = db.exec(
                select(func.max(_EV.stored_at)).where(
                    _EV.session_id == session_id,
                    _EV.ordinal.in_([opener.ordinal for opener in foreground]),
                )
            ).one()
            host_at = _newest_host_events(db, (session_id,)).get(session_id)
            latest = max((ts for ts in (host_at, opener_at) if ts is not None), default=None)
            return latest is None or latest >= backstop_before

    def checkpoint_step_session_ids(self, *states: SessionState) -> list[str]:
        """Ids of sessions in one of ``states`` whose live step is a ``session.checkpoint`` in phase ``host``: in
        ``stopping`` and ``suspending``, the ones whose busy checkpoint a reconciliation pass may retry or force."""
        statement = (
            select(_S.id)
            .where(_S.state.in_(states), _S.step_kind == CHECKPOINT_KIND, _S.snapshot_step == SnapshotStep.HOST)
            .order_by(_S.id)
        )
        with get_session(self._engine) as db:
            return list(db.exec(statement).all())

    def failed_with_open_binding(self, before: datetime) -> list[CodeMinionsBinding]:
        """The open ``session`` bindings of sessions that have been ``failed`` since before ``before``."""
        statement = (
            select(_B)
            .join(_S, _S.id == _B.session_id)
            .where(
                _S.state == SessionState.FAILED,
                _S.state_since < before,
                _B.kind == BINDING_KIND_SESSION,
                _B.ended_at.is_(None),
            )
            .order_by(_B.created_at, _B.id)
        )
        with get_session(self._engine) as db:
            return list(db.exec(statement).all())

    def stopped_with_open_binding(self) -> list[CodeMinionsBinding]:
        """The open ``session`` bindings of ``stopped`` sessions: a stop that ended past its deadline without a
        confirmed delete keeps its binding open, naming the live actor, for the reconciler to delete."""
        statement = (
            select(_B)
            .join(_S, _S.id == _B.session_id)
            .where(_S.state == SessionState.STOPPED, _B.kind == BINDING_KIND_SESSION, _B.ended_at.is_(None))
            .order_by(_B.created_at, _B.id)
        )
        with get_session(self._engine) as db:
            return list(db.exec(statement).all())

    def expired_stop_rows(self, now: datetime) -> list[CodeMinionsSessionSnapshot]:
        """Rows in ``ready``/``pending``/``delete_failed`` of a session whose continue source (``continue_source``) is
        past retention: a ``stopped`` session past ``continue_until``, or a failed continue (``failed`` with a
        ``stop_reason``) past its newest ``retain_until``. Every tag such a session still holds goes, of any reason
        and stamped or not (a stop row that turned ``ready`` after the stop, an earlier stop's stamp): nothing of it
        can be continued or restored within retention any more. A ``stopped`` session with no window (no source, or
        its source deleted) expires a retention period after it stopped. Within a session the source comes last, so
        its fenced delete (which clears the window) cannot strand the others. A ``failed`` session without a
        ``stop_reason`` and a session that went back to ``work`` keep their tags."""
        stamped = aliased(_R)
        newest_stamp = (
            select(func.max(stamped.retain_until)).where(stamped.session_id == _S.id).correlate(_S).scalar_subquery()
        )
        stopped_since = now - timedelta(seconds=config.CODEMINIONS_RETENTION_S)
        expired = or_(
            and_(_S.state == SessionState.STOPPED, _S.continue_until.is_not(None), _S.continue_until < now),
            and_(_S.state == SessionState.STOPPED, _S.continue_until.is_(None), _S.state_since < stopped_since),
            and_(_S.state == SessionState.FAILED, _S.stop_reason.is_not(None), newest_stamp < now),
        )
        source_last = case((_R.retain_until == _S.continue_until, 1), else_=0)
        statement = (
            select(_R)
            .join(_S, _S.id == _R.session_id)
            .where(
                or_(
                    and_(_R.state.in_(_RETAINED_ROW_STATES), expired),
                    and_(
                        _R.state.in_(TAG_HOLDING_STATES),
                        _S.revoked.is_(True),
                        _S.state.in_((SessionState.STOPPED, SessionState.FAILED)),
                    ),
                )
            )
            .order_by(_R.session_id, source_last, _R.taken_at, _R.id)
        )
        with get_session(self._engine) as db:
            return list(db.exec(statement).all())

    def usage_cursor_session_ids(self) -> list[str]:
        """Ids of the sessions whose compute is still being counted (``usage_cursor`` set); the reconcile ``quota``
        step accrues each, which also clears the cursor of one whose binding ended outside ``transition``."""
        with get_session(self._engine) as db:
            return list(db.exec(select(_S.id).where(_S.usage_cursor.is_not(None))).all())

    def accrue_usage(self, session_id: str) -> None:
        """Accrue one session's compute up to now in its own transaction."""
        with get_session(self._engine) as db:
            accrue(db, session_id, utcnow())
            db.commit()

    def session_ids_with_rows(self, state: str) -> list[str]:
        """Ids of sessions that have at least one snapshot row in ``state``."""
        statement = select(_R.session_id).where(_R.state == state).distinct().order_by(_R.session_id)
        with get_session(self._engine) as db:
            return list(db.exec(statement).all())

    def rows_in_state(self, state: str) -> list[CodeMinionsSessionSnapshot]:
        """Every snapshot row in ``state``, oldest first."""
        statement = select(_R).where(_R.state == state).order_by(_R.taken_at, _R.id)
        with get_session(self._engine) as db:
            return list(db.exec(statement).all())

    # --- inserts and small writes -----------------------------------------------------------------------------------

    # keyword-only params that mirror a stored row
    def insert_session(  # noqa: PLR0913
        self,  # NOSONAR(S107)
        *,
        user_id: str,
        task: str,
        configuration: dict[str, Any],
        actor_name: str | None = None,
        token_enc: str | None = None,
        bound_session_id: str | None = None,
        project: str | None = None,
        setting_ids: dict[str, list[str]] | None = None,
        public_hosts: dict[str, list[str]] | None = None,
        tool_call_policy: str = "approve_for_me",
        contract_version: int | None = None,
        assistant_id: str | None = None,
        conversation_id: str | None = None,
        model: str | None = None,
        in_transaction: Callable[[Session, CodeMinionsSession], None] | None = None,
        admit: Admit | None = None,
    ) -> CodeMinionsSession:
        """Insert a ``starting(setup)`` session and, when ``actor_name`` is given, its binding in one transaction. The
        binding holds ``token_enc`` and a ``bound_session_id`` that defaults to the new session's own id.

        ``project``, ``setting_ids``, ``public_hosts`` and ``tool_call_policy`` are stored as given; ``None``
        ``setting_ids`` or ``public_hosts`` keeps the column default (both lists empty). ``contract_version`` is the
        binding's; start passes none (the first ``hello`` records it).

        ``assistant_id``, ``conversation_id`` and ``model`` are the owner chat's; a second session on one
        ``conversation_id`` is an ``IntegrityError`` (the unique index). ``in_transaction(db, row)``, when given, runs
        after the rows are flushed and before the commit, for a write that must land with the insert.

        ``admit`` (default: the repository's) runs on the insert's db before the row is added, so a refusal it raises
        leaves nothing behind.

        The actor name is recorded here, before the create call (C108). The insert is no state change, so it
        hands nothing to the status recorder.
        """
        row = _S(
            user_id=user_id,
            task=task,
            configuration=configuration,
            project=project,
            tool_call_policy=tool_call_policy,
            assistant_id=assistant_id,
            conversation_id=conversation_id,
            model=model,
            size=DEFAULT_SIZE,
        )
        if setting_ids is not None:
            row.setting_ids = setting_ids
        if public_hosts is not None:
            row.public_hosts = public_hosts
        with get_session(self._engine) as db:
            if conversation_id is not None:
                # Serialize with CodeMinionClear.clear_in even before the session row commits.
                lock_conversation_session_in(db, conversation_id)
            (admit or self._admit)(db, row, utcnow())
            db.add(row)
            if actor_name is not None:
                db.flush()
                db.add(
                    _B(
                        session_id=row.id,
                        actor_name=actor_name,
                        token_enc=token_enc,
                        bound_session_id=bound_session_id or row.id,
                        contract_version=contract_version,
                    )
                )
            if in_transaction is not None:
                db.flush()
                in_transaction(db, row)
            db.flush()
            accrue(db, row.id, utcnow())  # a start holds a slot: sets the first usage cursor
            _touched(db, row.id)
            if conversation_id is not None:
                # A feed waiting on a conversation with no session yet re-reads the conversation's sessions.
                mark(db, conversation_key(conversation_id))
            db.commit()
            db.refresh(row)
            return row

    def insert_binding(  # noqa: PLR0913  # keyword-only column values of one insert
        self,
        session_id: str,
        actor_name: str,
        *,
        token_enc: str | None = None,
        bound_session_id: str | None = None,
        source_snapshot_id: str | None = None,
        contract_version: int | None = None,
    ) -> CodeMinionsBinding:
        """A new binding; ``bound_session_id`` defaults to ``session_id``, ``source_snapshot_id`` is its reclaim row
        and ``contract_version`` the version it speaks (a binding made from a snapshot takes the snapshot's)."""
        binding = _B(
            session_id=session_id,
            actor_name=actor_name,
            token_enc=token_enc,
            bound_session_id=bound_session_id or session_id,
            source_snapshot_id=source_snapshot_id,
            contract_version=contract_version,
        )
        with get_session(self._engine) as db:
            db.add(binding)
            db.commit()
            db.refresh(binding)
            return binding

    def end_binding(self, session_id: str) -> bool:
        """Stamp ``ended_at`` on the session's open bindings; False when none was open."""
        with get_session(self._engine) as db:
            result = db.exec(
                update(_B)
                .where(_B.session_id == session_id, _B.ended_at.is_(None))
                .values(ended_at=utcnow())
                .execution_options(synchronize_session=False)
            )
            db.commit()
            return result.rowcount > 0

    def end_binding_by_id(self, binding_id: str) -> bool:
        """Stamp ``ended_at`` on one open binding; False when it is missing or already ended."""
        with get_session(self._engine) as db:
            result = db.exec(
                update(_B)
                .where(_B.id == binding_id, _B.ended_at.is_(None))
                .values(ended_at=utcnow())
                .execution_options(synchronize_session=False)
            )
            db.commit()
            return _won(result)

    def record_hello(  # noqa: PLR0913
        self,
        binding_id: str,
        version: int,
        *,
        supports_files: bool,
        start_id: str | None = None,
        reset_epoch: int | None = None,
    ) -> bool:
        """A ``hello`` was answered on this binding at contract ``version``: store the version and whether the host
        takes files (the ``file`` capability of its answer, read by REST without waking the sandbox), keep the first
        ``claimed_at`` (or set it now), clear ``hello_due``, and apply the hello rule to the session's owed reset by
        the host's ``reset_epoch`` (None: unknown, the rule is skipped) under the session row lock, in the same
        transaction. False when no such binding exists.

        Lock order: the session row (``on_hello``, ``FOR UPDATE``, with the outbox rows it loses), then the binding row
        (the UPDATE below). A host that sends no ``reset_epoch`` is an unsupported old image (see ``on_hello``)."""
        # Deferred: ``pending_reset`` reads the outbox repository, a sibling of this module.
        from codemie.service.codeminions.channel import pending_reset  # noqa: PLC0415

        values: dict[str, Any] = {
            "claimed_at": func.coalesce(_B.claimed_at, utcnow()),
            "hello_due": False,
            "contract_version": version,
            "supports_files": supports_files,
        }
        if start_id is not None:  # the first hello of a binding has nothing to reconcile: it is the mirror baseline
            values.update(start_id=start_id, mirrored_start_id=func.coalesce(_B.mirrored_start_id, start_id))
        with get_session(self._engine) as db:
            session_id = db.exec(select(_B.session_id).where(_B.id == binding_id)).first()
            if session_id is None:
                return False
            pending_reset.on_hello(db, session_id, reset_epoch)  # the session row lock first
            db.exec(update(_B).where(_B.id == binding_id).values(**values).execution_options(synchronize_session=False))
            db.commit()
            return True

    def mark_mirrored(self, binding_id: str) -> bool:
        """The chat workspace was reconciled with the sandbox under the binding's current start id."""
        return self._update_binding(binding_id, mirrored_start_id=_B.start_id)

    def release_first_task(self, session_id: str, task: str | None = None) -> bool:
        """The chat finished delivering the files of a files-first start (``files_first``): the session's ``setup_done``
        may now send its first task, ``task`` (the text with the delivery's notes) when given. Only the configuration
        and the task change; the session's version is not touched, so no guarded update of it is lost."""
        with get_session(self._engine) as db:
            row = db.get(_S, session_id)
            if row is None:
                return False
            values: dict[str, Any] = {"configuration": {**(row.configuration or {}), FILES_RELEASED: True}}
            if task is not None:
                values["task"] = task
            db.exec(update(_S).where(_S.id == session_id).values(**values).execution_options(synchronize_session=False))
            _touched(db, session_id)
            db.commit()
            return True

    def mark_hello_due(self, binding_id: str) -> bool:
        """Record that this binding needs a ``hello``; False when no such binding exists."""
        return self._update_binding(binding_id, hello_due=True)

    def _update_binding(self, binding_id: str, **values: Any) -> bool:
        with get_session(self._engine) as db:
            result = db.exec(
                update(_B).where(_B.id == binding_id).values(**values).execution_options(synchronize_session=False)
            )
            db.commit()
            return _won(result)

    def set_row_state(self, snapshot_id: str, state: str, uid: str | None = None) -> bool:
        """Record a snapshot row's state (and uid when given). Never moves a row into or out of ``taking``."""
        if state == SnapshotRowState.TAKING:
            raise ValueError("Only begin_snapshot makes a taking row")
        values: dict[str, Any] = {"state": state}
        if uid is not None:
            values["uid"] = uid
        if state == SnapshotRowState.DELETED:
            values["claimed_token_enc"] = None
        with get_session(self._engine) as db:
            result = db.exec(
                update(_R)
                .where(_R.id == snapshot_id, _R.state != SnapshotRowState.TAKING)
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            db.commit()
            return _won(result)

    # --- guarded session updates ------------------------------------------------------------------------------------

    @staticmethod
    def _transition_values(old: str | None, to: str, fields: dict[str, Any], now: datetime) -> dict[str, Any]:
        values = {**_intent_end(to), **_stop_at_end(to), **fields}
        if fields.get("stop_reason") not in (None, LIMIT_REASON) and "limit_scope" not in fields:
            values["limit_scope"] = None
        if to == SessionState.RESUMING and old != SessionState.RESUMING:
            # Stamped on entering ``resuming`` only: a retry or ``take_over`` never moves the deadline's start.
            values["resuming_since"] = now
            values["stop_requested_at"] = None  # a resumed session starts a new stop clock
            if old in (SessionState.STOPPED, SessionState.FAILED):
                values["limit_scope"] = None
        return values

    def _move_with_message(
        self,
        db: Session,
        statement: Any,
        session_id: str,
        message: ControlMessage,
        context: tuple[str | None, str, dict[str, Any], datetime],
    ) -> bool:
        old, to, fields, now = context
        try:
            with db.begin_nested():
                if not self._move(db, statement, session_id, to, now):
                    raise _GuardLost
                insert_message(db, session_id, message.message_id, message.kind, message.payload)
                self._record(db, session_id, old, to, fields)
        except _GuardLost:
            return False
        return True

    def transition(  # noqa: PLR0913  # the guarded update: ids, states, message, admission and the fields
        self,
        session_id: str,
        version: int,
        from_states: Iterable[str],
        to: str,
        message: ControlMessage | None = None,
        admit: Admit | None = None,
        **fields: Any,
    ) -> bool:
        """Move the session to ``to`` iff it is at ``version`` in one of ``from_states`` with no live step; ``fields``
        are set too. A live step ends only through ``end_step``.

        With ``message`` (which must carry its ``message_id``, e.g. ``agent_message(binding_id, task)``) a ``pending``
        outbox row without a snapshot is written in the same SAVEPOINT: both commit or neither. A win hands the
        state change and ``fields`` to the status recorder as the transaction's last write. Entering ``resuming`` from
        another state also stamps ``resuming_since``.

        Entering ``resuming`` from a state that holds no slot runs ``admit`` (default: the repository's) on the same
        db before the update; a refusal it raises rolls the transaction back and leaves the row as it was. A lost
        version race never reaches it. The gate takes its locks in the order user, project, session row.

        A revoked session is never revived: entering ``resuming`` and leaving ``resuming`` for ``work`` both lose
        for a revoked row, like a version race (False). ``resuming`` → ``failed`` and every other edge are unaffected.
        """
        from_states = list(from_states)
        _require_allowed(from_states, to)
        if message is not None and message.message_id is None:
            raise ValueError("A message written by transition needs its message id")
        now = utcnow()
        with get_session(self._engine) as db:
            # The state at ``version``: when the version guard wins, the row moved from exactly this state.
            old = db.exec(select(_S.state).where(_S.id == session_id, _S.version == version)).first()
            self._run_admission(db, session_id, (old, to), admit or self._admit, now)
            values = self._transition_values(old, to, fields, now)
            statement = (
                update(_S)
                .where(*_transition_guards(session_id, version, from_states, to))
                .values(**values, state=to, version=_S.version + 1, state_since=now, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if message is None:
                won = self._move(db, statement, session_id, to, now)
                if won:
                    self._record(db, session_id, old, to, fields)
            else:
                won = self._move_with_message(db, statement, session_id, message, (old, to, fields, now))
            if won:
                _after_transition(db, session_id, old, to)
            db.commit()
            return won

    @staticmethod
    def _run_admission(db: Session, session_id: str, edge: tuple[str | None, str], admit: Admit, now: datetime):
        """Run ``admit`` on ``db`` when the move ``edge`` (``(old, to)``) enters ``resuming`` from a state that holds
        no slot."""
        old, to = edge
        # State only, not ``holds_slot``: a session already in a slot-holding state never needs the gate, and a
        # stopped one with an open binding that does reaches it and is let through at its own-slot check.
        if to == SessionState.RESUMING and old not in (None, *SLOT_HOLDING_STATES):
            candidate = db.exec(select(_S.id, _S.project, _S.user_id, _S.size).where(_S.id == session_id)).one()
            admit(db, candidate, now)

    def _record(self, db: Session, session_id: str, old: str | None, new: str, fields: dict[str, Any]) -> None:
        """The writer's last write, after its guarded update won: hand a real state change to the recorder. A write
        into ``stopped`` carries the ``continue_until`` the row holds after the stop stamp; a revoked row's write
        carries ``revoked`` so its status says revoked."""
        if self._recorder is None or old is None or old == new:
            return
        fields = dict(fields)
        continue_until, revoked = db.exec(select(_S.continue_until, _S.revoked).where(_S.id == session_id)).one()
        if new == SessionState.STOPPED:
            fields["continue_until"] = continue_until
        if revoked:
            fields["revoked"] = True
        self._recorder(db, session_id, old, new, fields)

    def _move(self, db, statement, session_id: str, to: str, now: datetime) -> bool:
        """Run a guarded state update; on a win into ``stopped`` stamp the stop row, and on a win into a
        hold-clearing state clear ``background_hold`` before ``_record``."""
        won = _won(db.exec(statement))
        if won and to == SessionState.STOPPED:
            self._stamp_stop(db, session_id, now)
        if won and to in _HOLD_CLEARING_STATES:
            _clear_background_hold(db, session_id)
        return won

    def clear_continue_until(self, session_id: str, version: int) -> bool:
        """Clear ``continue_until`` iff the session is at ``version``; bumps the version. Never touches a row's
        ``retain_until``."""
        now = utcnow()
        with get_session(self._engine) as db:
            result = db.exec(
                update(_S)
                .where(_S.id == session_id, _S.version == version)
                .values(continue_until=None, version=_S.version + 1, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if _won(result):
                _touched(db, session_id)
            db.commit()
            return _won(result)

    def revoke(self, session_id: str) -> bool:
        """Set ``revoked`` and ``revoked_at`` iff the session is not revoked yet. Does not bump ``version``: a bump
        would make a concurrent start, replace, settle or lost transition lose its version guard. True when a row was
        written; an already revoked or unknown session writes nothing.

        A win hands ``current state -> stopped`` with ``revoked`` to the status recorder in the same transaction, so
        the session shows ``{"status": "stopped", "reason": "revoked"}`` at once (the state itself does not move)."""
        now = datetime.now(UTC)
        with get_session(self._engine) as db:
            current = db.exec(select(_S.state).where(_S.id == session_id)).first()
            result = db.exec(
                update(_S)
                .where(_S.id == session_id, _S.revoked.is_(False))
                .values(revoked=True, revoked_at=now)
                .execution_options(synchronize_session=False)
            )
            won = _won(result)
            if won and self._recorder is not None and current is not None:
                self._recorder(db, session_id, current, SessionState.STOPPED, {"revoked": True})
            if won:
                _touched(db, session_id)
            db.commit()
            return won

    def revoke_many(self, session_ids: Sequence[str], *, now: datetime | None = None) -> int:
        """Batch-set ``revoked=True`` and ``revoked_at`` on unrevoked sessions in ``session_ids``.

        Records status transitions and feed-wake touches in the same transaction per chunk.
        Returns the number of sessions newly marked revoked.
        """
        if not session_ids:
            return 0
        ts = now if now is not None else datetime.now(UTC)
        chunk_size = 500
        total = 0
        for start in range(0, len(session_ids), chunk_size):
            chunk = list(session_ids[start : start + chunk_size])
            with get_session(self._engine) as db:
                unrevoked = list(db.exec(select(_S.id, _S.state).where(_S.id.in_(chunk), _S.revoked.is_(False))).all())
                if not unrevoked:
                    continue
                unrevoked_ids = [sid for sid, _ in unrevoked]
                db.exec(
                    update(_S)
                    .where(_S.id.in_(unrevoked_ids), _S.revoked.is_(False))
                    .values(revoked=True, revoked_at=ts)
                    .execution_options(synchronize_session=False)
                )
                for sid, old_state in unrevoked:
                    if self._recorder is not None:
                        self._recorder(db, sid, old_state, SessionState.STOPPED, {"revoked": True})
                    _touched(db, sid)
                db.commit()
                total += len(unrevoked_ids)
        return total

    @staticmethod
    def _stamp_stop(db, session_id: str, now: datetime) -> None:
        """Inside the write that moved the session into ``stopped``: the one chooser of the continue source (AC7).

        The source is the newest stop row when it is ``ready`` or ``pending``, else the newest ``ready``-or-``pending``
        row of any reason. Its ``retain_until`` and the session's ``continue_until`` get the same ``now`` + retention,
        which is how ``continue_source`` finds it again (no column records the choice). With no such row there is no
        window: both are left as they are. A revoked session gets no window either: nothing is stamped. Never
        clears."""
        if db.exec(select(_S.revoked).where(_S.id == session_id)).first():
            return
        newest = (_R.taken_at.desc(), _R.id.desc())
        tagged = _R.state.in_((SnapshotRowState.READY, SnapshotRowState.PENDING))
        source = db.exec(
            select(_R).where(_R.session_id == session_id, _R.reason == SnapshotReason.STOP).order_by(*newest).limit(1)
        ).first()
        if source is None or source.state not in (SnapshotRowState.READY, SnapshotRowState.PENDING):
            source = db.exec(select(_R).where(_R.session_id == session_id, tagged).order_by(*newest).limit(1)).first()
        if source is None:
            return
        until = now + timedelta(seconds=config.CODEMINIONS_RETENTION_S)
        db.exec(
            update(_R).where(_R.id == source.id).values(retain_until=until).execution_options(synchronize_session=False)
        )
        db.exec(
            update(_S)
            .where(_S.id == session_id)
            .values(continue_until=until)
            .execution_options(synchronize_session=False)
        )

    def bind_actor(self, session_id: str, bind: BindActor) -> bool:
        """After create: record the template on the session, put the uid on binding ``bind.binding_id`` and end the
        session's other open bindings, in one SAVEPOINT. Guarded on ``bind.expected_state`` and ``bind.version``
        (``starting`` for start, ``resuming`` for a replace). A loser writes nothing."""
        now = utcnow()
        with get_session(self._engine) as db:
            try:
                with db.begin_nested():
                    won = db.exec(
                        update(_S)
                        .where(_S.id == session_id, _S.version == bind.version, _S.state == bind.expected_state)
                        .values(template=bind.template, version=_S.version + 1, updated_at=now)
                        .execution_options(synchronize_session=False)
                    )
                    if not _won(won):
                        raise _GuardLost
                    bound = db.exec(
                        update(_B)
                        .where(_B.id == bind.binding_id, _B.session_id == session_id, _B.ended_at.is_(None))
                        .values(actor_uid=bind.actor_uid)
                        .execution_options(synchronize_session=False)
                    )
                    if not _won(bound):
                        raise _GuardLost
                    db.exec(
                        update(_B)
                        .where(
                            _B.session_id == session_id,
                            _B.kind == BINDING_KIND_SESSION,
                            _B.id != bind.binding_id,
                            _B.ended_at.is_(None),
                        )
                        .values(ended_at=now)
                        .execution_options(synchronize_session=False)
                    )
            except _GuardLost:
                return False
            _touched(db, session_id)
            db.commit()
            return True

    def _snapshot_guard(
        self,
        session_id: str,
        version: int,
        start: SnapshotStart,
        fields: dict[str, Any],
        now: datetime,
    ) -> tuple[dict[str, Any], list[Any], str | None] | None:
        values: dict[str, Any] = {**fields, "version": _S.version + 1, "updated_at": now, "step_since": now}
        if fields.get("stop_reason") not in (None, LIMIT_REASON) and "limit_scope" not in fields:
            values["limit_scope"] = None
        if start.phase is not None:
            values["phase"] = start.phase
        conditions = [
            _S.id == session_id,
            _S.version == version,
            _S.snapshot_in_progress.is_(None),
            _S.step_kind.is_(None),
        ]
        if start.to_state is None:
            conditions.append(_S.state.in_(_states_for(CHECKPOINT_KIND)))
            return values, conditions, None
        current = self._state_of(session_id)
        if current is None:
            return None
        if current != start.to_state:
            _require_allowed([current], start.to_state)
            values["state_since"] = now
        if CHECKPOINT_KIND not in STEP_KINDS_BY_STATE[SessionState(start.to_state)]:
            return None
        values["state"] = start.to_state
        values.update(_intent_end(start.to_state))
        values.update(_stop_at_end(start.to_state))
        conditions.append(_S.state == current)
        return values, conditions, current

    def begin_snapshot(  # noqa: PLR0913  # the guarded update and the rows it writes are one call
        self,
        session_id: str,
        version: int,
        reason: str,
        tag_name: str,
        start: SnapshotStart | None = None,
        message: ControlMessage | None = None,
        agent_binding_id: str | None = None,
        agent_task: str | None = None,
        interrupt: bool = False,
        stop_background: bool = False,
        **fields: Any,
    ) -> str | None:
        """Insert the ``taking`` row, set the marker to ``host`` and begin the ``session.checkpoint`` step (its
        ``step_message_id`` is ``control_message_id(<row id>)``) in one transaction, only when the session is at
        ``version`` with no marker and no live step, in a state the step may be live in (``STEP_KINDS_BY_STATE``,
        judged on the state the session lands in). ``start.to_state``/``start.phase`` move the session in the same
        guarded update (``setup_done`` passes ``work``/``work``); ``fields`` (e.g. ``stop_reason``) are set on the
        session in it too.
        The row records the open binding's ``token_enc`` as ``claimed_token_enc`` and its ``contract_version`` (None
        while the binding has had no ``hello``; ``record_snapshot_version`` fills it at the backend step).

        After the guard wins, in the same SAVEPOINT: ``message`` becomes the snapshot's ``pending`` control row (its id
        is always derived from the new row, ``message.message_id`` is ignored), and ``agent_binding_id`` adds that
        binding's ``session.agent`` row (``agent_message``) carrying ``agent_task`` (required with it: ``ValueError``
        without it, nothing written). ``interrupt`` (only the stop of a ``work`` session) first
        writes the ``session.interrupt`` row of the checkpoint attempt (``interrupt_message_id``), ahead of it. Their
        ids cannot collide with another caller's, so an ``IntegrityError`` still only means a concurrent ``taking`` row
        won.
        A win that moves the state hands the change and ``fields`` to the status recorder as its last write.
        Returns the new row id, or None when the guard loses (no row is left behind)."""
        start = start or _NO_MOVE
        now = utcnow()
        guard = self._snapshot_guard(session_id, version, start, fields, now)
        if guard is None:
            return None
        values, conditions, current = guard
        to_state = start.to_state
        row = _R(
            session_id=session_id,
            tag_name=tag_name,
            reason=reason,
            template_name=start.template_name,
            taken_at=now,
            claimed_token_enc=_open_binding_token(session_id),
            contract_version=_open_binding_version(session_id),
        )
        with get_session(self._engine) as db:
            try:
                with db.begin_nested():
                    db.add(row)
                    db.flush()
                    won = db.exec(
                        update(_S)
                        .where(*conditions)
                        .values(
                            **values,
                            snapshot_in_progress=row.id,
                            snapshot_step=SnapshotStep.HOST,
                            step_kind=CHECKPOINT_KIND,
                            step_message_id=control_message_id(row.id),
                        )
                        .execution_options(synchronize_session=False)
                    )
                    if not _won(won):
                        raise _GuardLost
                    _write_snapshot_messages(
                        db, session_id, row.id, message, agent_binding_id, agent_task, interrupt, stop_background
                    )
                    if to_state in _HOLD_CLEARING_STATES:
                        _clear_background_hold(db, session_id)
                    if to_state is not None:
                        self._record(db, session_id, current, to_state, fields)
            except (_GuardLost, IntegrityError):
                # IntegrityError: a concurrent caller's taking row won the partial unique index.
                return None
            snapshot_id = row.id
            _touched(db, session_id)
            db.commit()
            return snapshot_id

    def record_snapshot_version(self, session_id: str, snapshot_id: str) -> bool:
        """Record the open binding's ``contract_version`` on the snapshot row, keeping the one recorded at begin when
        the binding has none. ``setup_done`` can begin a snapshot before the first ``hello`` stored the version; by
        the backend step the host has answered, so the version is known. False when no such row exists."""
        with get_session(self._engine) as db:
            result = db.exec(
                update(_R)
                .where(_R.id == snapshot_id, _R.session_id == session_id)
                .values(contract_version=func.coalesce(_open_binding_version(session_id), _R.contract_version))
                .execution_options(synchronize_session=False)
            )
            db.commit()
            return _won(result)

    def accept_reply(
        self,
        session_id: str,
        snapshot_id: str,
        position: tuple[int, int] | None = None,
        stop_position: tuple[int, int] | None = None,
        stop_row_id: str | None = None,
    ) -> bool:
        """Accept the host's reply: marker ``host`` -> ``backend`` for this snapshot only, re-stamping step_since.
        With ``position`` (generation, seq) the winner records it as the row's checkpoint in the same transaction;
        with ``stop_position`` it records the position of ``session.stopped`` as the stop position of ``stop_row_id``
        (the stop row holding the tag; the marker row itself when None) instead."""
        now = utcnow()
        with get_session(self._engine) as db:
            result = db.exec(
                update(_S)
                .where(
                    _S.id == session_id,
                    _S.snapshot_in_progress == snapshot_id,
                    _S.snapshot_step == SnapshotStep.HOST,
                )
                .values(snapshot_step=SnapshotStep.BACKEND, step_since=now, version=_S.version + 1, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if _won(result) and position is not None:
                generation, seq = position
                db.exec(
                    update(_R)
                    .where(_R.id == snapshot_id)
                    .values(checkpoint_generation=generation, checkpoint_seq=seq)
                    .execution_options(synchronize_session=False)
                )
            if _won(result) and stop_position is not None:
                generation, seq = stop_position
                db.exec(
                    update(_R)
                    .where(_R.id == (stop_row_id or snapshot_id), _R.session_id == session_id)
                    .values(transcript_generation=generation, transcript_seq=seq)
                    .execution_options(synchronize_session=False)
                )
            if _won(result):
                _touched(db, session_id)
            db.commit()
            return _won(result)

    def force_backend(self, session_id: str, snapshot_id: str, attempt_id: str, since: datetime | None) -> bool:
        """Force the checkpoint the host did not answer in time (a ``busy`` refusal not retried): marker ``host`` ->
        ``backend`` without a reply, re-stamping ``step_since`` as ``accept_reply`` does and recording no position.
        One guarded write: the session is ``stopping`` or ``suspending`` with ``snapshot_id`` as its marker in phase
        ``host`` and its live step's message is ``attempt_id`` (a refusal of an older attempt writes nothing). With
        ``since`` it also needs ``step_since < since``, the exact complement of the ``retry_checkpoint`` guard, so a
        refusal is either retried or forced, never both. Only one caller wins."""
        now = utcnow()
        conditions = [
            _S.id == session_id,
            _S.state.in_([SessionState.STOPPING, SessionState.SUSPENDING]),
            _S.snapshot_in_progress == snapshot_id,
            _S.snapshot_step == SnapshotStep.HOST,
            _S.step_message_id == attempt_id,
        ]
        if since is not None:
            conditions.append(_S.step_since < since)
        with get_session(self._engine) as db:
            result = db.exec(
                update(_S)
                .where(*conditions)
                .values(snapshot_step=SnapshotStep.BACKEND, step_since=now, version=_S.version + 1, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if _won(result):
                _touched(db, session_id)
            db.commit()
            return _won(result)

    def accept_stop_reply(
        self,
        session_id: str,
        step_message_id: str,
        stop_position: tuple[int, int] | None = None,
        stop_row_id: str | None = None,
    ) -> bool:
        """Accept the host's ``session.stopped`` for the ``session.stop`` step whose control message is
        ``step_message_id`` (no marker): phase ``host`` -> ``backend``, re-stamping ``step_since``. With
        ``stop_position`` the winner records it as the stop position of ``stop_row_id`` (the stop row holding the
        tag) in the same transaction. Only one caller wins."""
        now = utcnow()
        with get_session(self._engine) as db:
            result = db.exec(
                update(_S)
                .where(
                    _S.id == session_id,
                    _S.step_kind == STOP_KIND,
                    _S.step_message_id == step_message_id,
                    _S.snapshot_step == SnapshotStep.HOST,
                )
                .values(snapshot_step=SnapshotStep.BACKEND, step_since=now, version=_S.version + 1, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if _won(result) and stop_position is not None and stop_row_id is not None:
                generation, seq = stop_position
                db.exec(
                    update(_R)
                    .where(_R.id == stop_row_id, _R.session_id == session_id)
                    .values(transcript_generation=generation, transcript_seq=seq)
                    .execution_options(synchronize_session=False)
                )
            if _won(result):
                _touched(db, session_id)
            db.commit()
            return _won(result)

    def request_stop(
        self,
        session_id: str,
        stop_reason: str,
        at: datetime | None = None,
        *,
        limit_scope: str | None = None,
        replace_limit: bool = False,
    ) -> bool:
        """Record a stop intent: ``stop_requested_reason = stop_reason`` iff the session is in ``STOP_INTENT_STATES``
        and has none yet (the first reason holds; when ``replace_limit=True`` and ``stop_reason != LIMIT_REASON``, an
        existing ``LIMIT_REASON`` quota intent is atomically replaced). ``stop_requested_at`` is written with it: an
        existing value stays, else ``at`` (default now, ``utcnow()``), so the clock is set once. Does not bump
        ``version`` (like ``revoke``: a concurrent step's guarded write must not lose to it) and changes no state;
        marks the session's wake key so a feed shows it. True when written."""
        ts = at or utcnow()
        if replace_limit and stop_reason != LIMIT_REASON:
            reason_guard: Any = or_(_S.stop_requested_reason.is_(None), _S.stop_requested_reason == LIMIT_REASON)
        else:
            reason_guard = _S.stop_requested_reason.is_(None)
        with get_session(self._engine) as db:
            won = _won(
                db.exec(
                    update(_S)
                    .where(
                        _S.id == session_id,
                        _S.state.in_(STOP_INTENT_STATES),
                        reason_guard,
                    )
                    .values(
                        stop_requested_reason=stop_reason,
                        stop_requested_at=func.coalesce(_S.stop_requested_at, ts),
                        limit_scope=limit_scope,
                    )
                    .execution_options(synchronize_session=False)
                )
            )
            if won:
                _touched(db, session_id)
            db.commit()
            return won

    def stamp_stop_requested_at(self, session_id: str, now: datetime) -> bool:
        """Stamp ``stop_requested_at = now`` on a stop intent that has none (one recorded before the clock existed),
        at first sight. Guarded on a reason being set and the clock empty; True when written. No ``version`` bump."""
        return self._guarded_write(
            session_id,
            {"stop_requested_at": now},
            _S.stop_requested_reason.is_not(None),
            _S.stop_requested_at.is_(None),
        )

    def clear_limit_intent(self, session_id: str) -> bool:
        """Drop a limit stop intent (reason, clock and scope) once the cap no longer applies. Guarded on the limit
        reason, so a user's or admin's intent stays; True when cleared. No ``version`` bump."""
        return self._guarded_write(
            session_id,
            {"stop_requested_reason": None, "stop_requested_at": None, "limit_scope": None},
            _S.stop_requested_reason == LIMIT_REASON,
        )

    def _guarded_write(self, session_id: str, values: dict[str, Any], *guards: Any) -> bool:
        with get_session(self._engine) as db:
            won = _won(
                db.exec(
                    update(_S)
                    .where(_S.id == session_id, *guards)
                    .values(**values)
                    .execution_options(synchronize_session=False)
                )
            )
            if won:
                _touched(db, session_id)
            db.commit()
            return won

    def has_interrupt(self, session_id: str, step_message_id: str) -> bool:
        """Whether the checkpoint step ``step_message_id`` was begun with an interrupt: its stored
        ``session.interrupt`` row (``interrupt_message_id(step_message_id)``) exists."""
        statement = select(CodeMinionsOutboxMessage.message_id).where(
            CodeMinionsOutboxMessage.session_id == session_id,
            CodeMinionsOutboxMessage.message_id == interrupt_message_id(step_message_id),
            CodeMinionsOutboxMessage.kind == INTERRUPT_KIND,
        )
        with get_session(self._engine) as db:
            return db.exec(statement).first() is not None

    def stop_intent_ids(self) -> list[str]:
        """Ids of sessions with a stop intent and no live step, in a state their stop runs from
        (``STOP_INTENT_RUN_STATES``): the reconcile pass settles each, and settle runs the stop."""
        statement = select(_S.id).where(
            _S.stop_requested_reason.is_not(None),
            _S.step_kind.is_(None),
            _S.state.in_(STOP_INTENT_RUN_STATES),
        )
        with get_session(self._engine) as db:
            return list(db.exec(statement.order_by(_S.id)).all())

    def take_over(self, session_id: str, cutoffs: Cutoffs, version: int | None = None) -> bool:
        """Take over an expired step. A live step (``step_kind`` set, with or without a marker) whose ``step_since`` is
        older than ``cutoffs.step``, ``resuming``/``stopping`` without a step whose ``state_since`` is older than
        ``cutoffs.step``, or ``starting`` without a step whose ``state_since`` is older than ``cutoffs.start``, is
        re-stamped to now (``step_since`` or ``state_since``) and ``version`` bumped. Only the winning caller gets
        True; a later caller then sees a live step. With ``version``, it wins only on the session the caller read, so
        the caller settles exactly the step it saw.

        A taken-over step moves to phase ``backend``: a late host reply then finds no ``host`` step to accept
        (``accept_reply``), so it cannot start a backend step beside the settling caller."""
        now = utcnow()
        marked = _S.step_kind.is_not(None)
        expired_marker = and_(marked, _S.step_since < cutoffs.step)
        expired_state = and_(
            _S.step_kind.is_(None),
            or_(
                and_(_S.state.in_(_UNMARKED_DEADLINE_STATES), _S.state_since < cutoffs.step),
                and_(_S.state == SessionState.STARTING, _S.state_since < cutoffs.start),
            ),
        )
        with get_session(self._engine) as db:
            conditions = [_S.id == session_id, or_(expired_marker, expired_state)]
            if version is not None:
                conditions.append(_S.version == version)
            result = db.exec(
                update(_S)
                .where(*conditions)
                .values(
                    snapshot_step=case((marked, SnapshotStep.BACKEND), else_=_S.snapshot_step),
                    step_since=case((marked, now), else_=_S.step_since),
                    state_since=case((marked, _S.state_since), else_=now),
                    version=_S.version + 1,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if _won(result):
                _touched(db, session_id)
            db.commit()
            return _won(result)

    def fail_without_hello(self, session_id: str, version: int, binding_id: str, failure_reason: str) -> bool:
        """``work`` -> ``failed`` with ``failure_reason``, iff the session is at ``version``, ``work`` in phase ``work``
        with no step, and ``binding_id`` is still its open binding with no ``claimed_at``: a ``hello`` updates only the
        binding row and does not move the version, so the WHERE re-checks it and a late ``hello`` wins. The winner
        ends that binding and hands the change to the status recorder in the same transaction. Never re-stamps a
        clock of a session it does not move."""
        _require_allowed([SessionState.WORK], SessionState.FAILED)
        now = utcnow()
        fields = {"failure_reason": failure_reason}
        with get_session(self._engine) as db:
            won = _won(
                db.exec(
                    update(_S)
                    .where(
                        _S.id == session_id,
                        _S.version == version,
                        _work_without_step(),
                        _unclaimed_open_binding(binding_id=binding_id),
                    )
                    .values(
                        **fields,
                        **_intent_end(SessionState.FAILED),
                        **_stop_at_end(SessionState.FAILED),
                        state=SessionState.FAILED,
                        version=_S.version + 1,
                        state_since=now,
                        updated_at=now,
                    )
                    .execution_options(synchronize_session=False)
                )
            )
            if won:
                db.exec(
                    update(_B)
                    .where(_B.id == binding_id, _B.ended_at.is_(None))
                    .values(ended_at=now)
                    .execution_options(synchronize_session=False)
                )
                _clear_background_hold(db, session_id)
                self._record(db, session_id, SessionState.WORK, SessionState.FAILED, fields)
            if won:
                _touched(db, session_id)
            db.commit()
            return won

    def end_step(
        self,
        session_id: str,
        step_message_id: str,
        to_state: str,
        row_end: RowEnd | None,
        failure_reason: str | None = None,
    ) -> bool:
        """End the live step whose control message is ``step_message_id``: clear the four step fields and the
        marker, record ``row_end`` on its row (the marker, which must be ``row_end.snapshot_id``; with no
        ``row_end`` the step must have no marker) and move the session to ``to_state`` (which may be the current
        state), in one transaction. Guarded on ``step_message_id``. A win that changes the state hands it to the
        status recorder as its last write; one that keeps the state records nothing. A
        ``failure_reason`` is stored in the same write."""
        if row_end is not None and row_end.state == SnapshotRowState.TAKING:
            raise ValueError("A snapshot ends in a state other than taking")
        current = self._state_of(session_id)
        if current is None:
            return False
        now = utcnow()
        values: dict[str, Any] = {
            "state": to_state,
            "snapshot_in_progress": None,
            "snapshot_step": None,
            "step_since": None,
            "step_kind": None,
            "step_message_id": None,
            "version": _S.version + 1,
            "updated_at": now,
        }
        if current != to_state:
            _require_allowed([current], to_state)
            values["state_since"] = now
        if failure_reason is not None:
            values["failure_reason"] = failure_reason
        values.update(_intent_end(to_state))
        values.update(_stop_at_end(to_state))
        if current == SessionState.STOPPING and to_state == SessionState.WORK:
            values["stop_reason"] = None  # a stop given up (limit, busy checkpoint) leaves no stop behind
            values["stop_requested_at"] = None  # and its clock: a later limit stop starts a new one
            values["limit_scope"] = None
        marker = (
            _S.snapshot_in_progress.is_(None) if row_end is None else _S.snapshot_in_progress == row_end.snapshot_id
        )
        with get_session(self._engine) as db:
            try:
                with db.begin_nested():
                    won = db.exec(
                        update(_S)
                        .where(_S.id == session_id, _S.step_message_id == step_message_id, marker, _S.state == current)
                        .values(**values)
                        .execution_options(synchronize_session=False)
                    )
                    if not _won(won):
                        raise _GuardLost
                    if row_end is not None:
                        self._end_row(db, session_id, row_end)
                    if to_state == SessionState.STOPPED:
                        self._stamp_stop(db, session_id, now)
                    if to_state in _HOLD_CLEARING_STATES:
                        _clear_background_hold(db, session_id)
                    self._record(
                        db, session_id, current, to_state, {"failure_reason": failure_reason} if failure_reason else {}
                    )
            except _GuardLost:
                return False
            _touched(db, session_id)
            db.commit()
            return True

    @staticmethod
    def _end_row(db: Session, session_id: str, row_end: RowEnd) -> None:
        row_values: dict[str, Any] = {"state": row_end.state}
        if row_end.uid is not None:
            row_values["uid"] = row_end.uid
        db.exec(
            update(_R)
            .where(_R.id == row_end.snapshot_id, _R.session_id == session_id)
            .values(**row_values)
            .execution_options(synchronize_session=False)
        )

    def begin_stop_step(
        self, session_id: str, stop_row_id: str, row_state: str, uid: str | None, message: ControlMessage
    ) -> str | None:
        """End the pre-stop snapshot and begin the ``session.stop`` step, in one guarded write on the session whose
        live ``session.checkpoint`` step's marker is ``stop_row_id`` (in a state the stop step may be live in): the
        stop row records ``row_state`` (and ``uid``) and the marker is cleared; the step becomes ``session.stop`` in
        phase ``host`` with no marker and no row; ``message`` becomes its control row (id
        ``stop_step_message_id(stop_row_id)``, also the step's ``step_message_id``, no ``snapshot_id``) and the open
        binding's ``hello_due`` is set, so the control row is held until the post-resume ``hello`` lifts the
        checkpoint fence.
        The control row's ``created_at`` and ``step_since`` share one ``now``;
        ``step_since`` is restarted when ``session.stop`` is sent (``restart_step_clock``), so the stop step's deadline
        counts from the send. Returns the step's message id, or None when the guard loses (nothing is written)."""
        if row_state == SnapshotRowState.TAKING:
            raise ValueError("A snapshot ends in a state other than taking")
        now = utcnow()
        message_id = stop_step_message_id(stop_row_id)
        row_values: dict[str, Any] = {"state": row_state}
        if uid is not None:
            row_values["uid"] = uid
        with get_session(self._engine) as db:
            try:
                with db.begin_nested():
                    won = db.exec(
                        update(_S)
                        .where(
                            _S.id == session_id,
                            _S.state.in_(_states_for(STOP_KIND)),
                            _S.snapshot_in_progress == stop_row_id,
                            _S.step_kind == CHECKPOINT_KIND,
                        )
                        .values(
                            snapshot_in_progress=None,
                            snapshot_step=SnapshotStep.HOST,
                            step_kind=STOP_KIND,
                            step_message_id=message_id,
                            step_since=now,
                            version=_S.version + 1,
                            updated_at=now,
                        )
                        .execution_options(synchronize_session=False)
                    )
                    if not _won(won):
                        raise _GuardLost
                    ended = db.exec(
                        update(_R)
                        .where(_R.id == stop_row_id, _R.session_id == session_id, _R.reason == SnapshotReason.STOP)
                        .values(**row_values)
                        .execution_options(synchronize_session=False)
                    )
                    if not _won(ended):
                        raise _GuardLost
                    db.exec(
                        update(_B)
                        .where(_B.id == current_binding_id(session_id))
                        .values(hello_due=True)
                        .execution_options(synchronize_session=False)
                    )
                    insert_message(db, session_id, message_id, message.kind, message.payload, now=now)
            except (_GuardLost, IntegrityError):
                return None
            _touched(db, session_id)
            db.commit()
            return message_id

    def retry_checkpoint(
        self,
        session_id: str,
        snapshot_id: str,
        refused_id: str,
        since: datetime,
        *,
        interrupt: bool = True,
        stop_background: bool = False,
    ) -> str | None:
        """Write the retry of a pre-stop checkpoint the host refused ``busy``, in one guarded write: the session is
        ``stopping`` with ``snapshot_id`` as its marker, its live step's message is ``refused_id`` in phase ``host``
        (a stale refusal of an older attempt writes nothing) and ``step_since`` is not before ``since`` (more than
        the host's quiesce wait is left before the pre-stop deadline). The new row
        (``checkpoint_retry_message_id(refused_id)``) repeats the snapshot's first checkpoint payload and becomes the
        step's ``step_message_id``, preceded by the new attempt's ``session.interrupt`` row (only a pre-stop checkpoint
        is retried, ``BUSY_RETRY_REASONS``); ``version`` is bumped (the step's identity changed). ``step_since`` is
        left alone: the deadline keeps counting from ``work -> stopping``. ``interrupt`` False (the ``limit`` stop,
        which lets the running turn end) writes no ``session.interrupt`` row.
        Returns the new message id, or None when nothing was written."""
        message_id = checkpoint_retry_message_id(refused_id)
        now = utcnow()
        with get_session(self._engine) as db:
            try:
                with db.begin_nested():
                    moved = db.exec(
                        update(_S)
                        .where(
                            _S.id == session_id,
                            _S.state == SessionState.STOPPING,
                            _S.snapshot_in_progress == snapshot_id,
                            _S.step_message_id == refused_id,
                            _S.snapshot_step == SnapshotStep.HOST,
                            _S.step_since >= since,
                        )
                        .values(step_message_id=message_id, version=_S.version + 1, updated_at=now)
                        .execution_options(synchronize_session=False)
                    )
                    if not _won(moved):
                        raise _GuardLost
                    first = db.exec(
                        select(CodeMinionsOutboxMessage)
                        .where(
                            CodeMinionsOutboxMessage.session_id == session_id,
                            CodeMinionsOutboxMessage.snapshot_id == snapshot_id,
                            CodeMinionsOutboxMessage.kind == CHECKPOINT_KIND,
                        )
                        .order_by(CodeMinionsOutboxMessage.ordinal)
                    ).first()
                    first_payload = first.payload if first is not None and isinstance(first.payload, dict) else {}
                    effective_stop_bg = bool(first_payload.get("stop_background")) or stop_background
                    bg_stop_reason = (
                        first_payload.get("stop_reason") if isinstance(first_payload.get("stop_reason"), str) else None
                    )
                    if (
                        first is None
                        or (
                            interrupt
                            and not _write_interrupt(
                                db,
                                session_id,
                                snapshot_id,
                                message_id,
                                stop_background=effective_stop_bg,
                                bg_stop_reason=bg_stop_reason,
                            )
                        )
                        or not insert_message(
                            db, session_id, message_id, CHECKPOINT_KIND, first.payload, snapshot_id=snapshot_id
                        )
                    ):
                        raise _GuardLost
            except _GuardLost:
                return None
            _touched(db, session_id)
            db.commit()
            return message_id

    def stop_suspended(self, session_id: str, version: int, snapshot_id: str, **fields: Any) -> bool:
        """``suspended -> stopping`` and the reused suspend row's ``reason`` rewritten to ``stop``, in one
        transaction (plan decision "Stop snapshot origin"); ``fields`` (e.g. ``stop_reason``) are set on the session.
        Nothing is written when either guard loses; a win hands the change to the status recorder as its last
        write."""
        _require_allowed([SessionState.SUSPENDED], SessionState.STOPPING)
        now = utcnow()
        values: dict[str, Any] = {**_intent_end(SessionState.STOPPING), **fields}
        if fields.get("stop_reason") not in (None, LIMIT_REASON) and "limit_scope" not in fields:
            values["limit_scope"] = None
        with get_session(self._engine) as db:
            try:
                with db.begin_nested():
                    won = db.exec(
                        update(_S)
                        .where(_S.id == session_id, _S.version == version, _S.state == SessionState.SUSPENDED)
                        .values(
                            **values,
                            state=SessionState.STOPPING,
                            version=_S.version + 1,
                            state_since=now,
                            updated_at=now,
                        )
                        .execution_options(synchronize_session=False)
                    )
                    if not _won(won):
                        raise _GuardLost
                    rewritten = db.exec(
                        update(_R)
                        .where(
                            _R.id == snapshot_id,
                            _R.session_id == session_id,
                            _R.reason == SnapshotReason.SUSPEND,
                        )
                        .values(reason=SnapshotReason.STOP)
                        .execution_options(synchronize_session=False)
                    )
                    if not _won(rewritten):
                        raise _GuardLost
                    self._record(db, session_id, SessionState.SUSPENDED, SessionState.STOPPING, fields)
            except _GuardLost:
                return False
            _touched(db, session_id)
            db.commit()
            return True

    def _state_of(self, session_id: str) -> str | None:
        with get_session(self._engine) as db:
            return db.exec(select(_S.state).where(_S.id == session_id)).first()
