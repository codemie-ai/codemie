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

"""The owed reset at delivery (EPMCDME-19144, AC4-AC6): what the outbox does with a session whose chat was cleared.

One obligation, one consumer. The session row says what the host still owes (``reset_owed``) and the outbox rows of the
current epoch say how far it went; nothing of that is copied anywhere else.

- ``reset``: the host owes a ``session.reset``. Only the obligation rows go: a claimed host in ``work`` gets a
  ``session.interrupt {"drop_approvals": true}`` row first, so the reset is not refused ``busy`` by a running turn or
  queued approval notes (a Clear thus ends the running turn without a new prompt), then the ``session.reset`` row
  ``reset:<epoch>:<n>``. A pass writes the next row only when none of the epoch is live (pending or accepted): the
  first one for a waiting input or for a host that holds an agent (``host_holds_agent``: its newest ``agent.state`` is
  ``work``; the Clear writes it at once, a later pass repairs a Clear made during a reconnect or a step; delivery
  still waits for a claimed host with no ``hello`` due and no step); after a refused or a lost row (a restart, a
  restore) only for a waiting input (a new input or Clear re-arms it). The payload carries ``reset_epoch``, the
  reset generation the host persists and echoes in ``session.reset.done``. ``session.reset.done`` settles by id
  and epoch only (``on_reset_done``): its ``reset_id`` is the id of a pending or accepted reset row of this epoch (never
  a lost or refused one) and its ``reset_epoch`` is the session's; it moves the session to ``start`` and ends every
  turn-input row still accepted as lost (a host that completed the reset holds no running or queued input). An
  accepted row that nothing answered (no ``reset.done``, no refusal) while the epoch's first
  row is older than ``RESET_DEADLINE_S`` ends the
  reset: the row is refused and the held inputs fail (``fail_held``), the obligation stays.
- ``start``: the reset is confirmed. The oldest waiting ``session.message`` goes as the wire ``session.agent`` (its own
  id, its stored kind unchanged); that row is the epoch's start row: the oldest live (pending or accepted) message
  row. While it is accepted (not ``covered``) nothing else of the turn goes. The host names the command it answers
  in ``input_message_id``: ``agent.start {state: ready, mode: new}`` naming the start row settles (nothing is owed any
  more); a ``ready`` naming a row that is no longer the start row (ended by the deadline, a Clear, a done or the hello
  rule) is ignored: the next message goes as ``session.agent``, the host refuses it ``already_started`` and that
  returns the session to ``reset``; ``agent.start {state: failed}`` and an
  error ``agent.turn_end`` naming it, a ``message.refused`` of it, ``session.stopped``, a new stream, and an accepted
  start unanswered past ``AGENT_START_DEADLINE_S`` (a hang guard, longer than the host's load timeout) end the row
  (``lost``): ``reset_owed`` stays ``start`` and the next waiting message starts the agent under its own id; the failed
  start is never resent. ``started`` and ``load`` change nothing. A refusal ``already_started`` (the host still holds
  an agent session) returns the session to ``reset``.

A done or start answer is settled once, when its event is routed, from the row as it is then (``pending`` or
``accepted``); the accepted write after a send only moves a ``pending`` row and never reads stored events. The
tradeoff: an answer whose routing was skipped after ``max_attempts`` has no second path (there is no id lookup of stored
events before ``fail_held``); the reset deadline and the next Clear or input re-arm the obligation instead.

Transition table (``TRANSITIONS``, the data the handlers read their next state from; every settling event carries
an id or an epoch, an answer with an unknown, old-epoch, lost or already-settled id changes nothing and is logged at
debug)::

    state        event                                                       next
    NULL         Clear, epoch E (host holds an agent: rows inserted)         reset
    NULL/start   hello with h < t (rows lost)                                reset
    reset        reset.done {reset_id in epoch rows, reset_epoch = t}        start
    reset        hello with h == t                                           start
    reset        refused {last epoch reset row} busy, cause snapshot         reset (held; row n+1 after a host event)
    reset        same refusal, busy other cause, within bound                reset (row n+1)
    reset        same refusal, other code or bound passed                    reset (held inputs failed)
    reset/start  Clear                                                       reset (new epoch, rows lost)
    start        agent.start ready, mode new {input_message_id = start row}  NULL
    start        agent.turn_end {input_message_id = start row} clean stop    NULL
    start        turn_end error or cancelled / agent.start failed {start row} start (row lost)
    start        refused {start row} already_started                         reset
    start        same refusal, other code                                    start (row lost)
    start        session.stopped, new stream (identity)                      start (row lost)

Time guards that remain (none decides which of two events is right; ids and epochs do that; each only ends a wait for
an answer that may never come, and every compare of a stored stamp reads ``db_now``, the database clock that wrote the
stamp, never a pod's):

- ``RESET_DEADLINE_S`` (``reset_marks``): a ``busy`` refusal is retried (row ``n`` + 1) only while the epoch's first
  reset row is not older than it (``_within_bound``), and an accepted reset row that nothing answered is ended by it
  (``_unanswered``). Without it a host that stays busy or never answers
  would hold the inputs for good; with it they fail (``fail_held``).
- ``AGENT_START_DEADLINE_S`` (``reset_marks``): an accepted start row that nothing answered is ended (``lost``), so a
  lost ``agent.start`` cannot hold the chat; a ``ready`` naming the ended row is ignored (the ``already_started`` path
  recovers). A hang guard, longer than the host's load timeout (so a start is never ended while the host still loads).
- ``RECONCILE_DEADLINE_S`` and ``SNAPSHOT_ATTEMPTS`` (``codeminions_chat/workspace_sync``): how long ``WorkspaceSync``
  waits (``time.monotonic``, in one process, no stored stamp) for the snapshot it asked for, and how many requests one
  turn makes while the sandbox does not answer. They bound a wait; the snapshot's parts are matched by ``request_id``.

Open risk, not provable in CI: ``record_hello`` (``on_hello``), the deliver pass (``apply``) and the Clear
(``CodeMinionClear``) each take the session row lock first, so they serialise, and the order of the other locks they
take after it was reasoned about, not tested: the test database has no row locks to interleave, and no test makes the
three race on PostgreSQL. The order, as the code takes it:

- ``record_hello``: the session row (``on_hello``), the outbox rows it loses, then the binding row (its UPDATE).
- The deliver pass (``OutboxHostChannel._next_step``): unlocked reads of the rows and the binding, then the session row
  (``FOR UPDATE``), then the outbox rows it loses, inserts or settles. It writes no binding row.
- The Clear (``CodeMinionClear.clear_in``): the session row, the pending decisions (executions), the outbox rows, and
  last the conversation row (``clear_conversation``). It reads the newest event ordinal without a lock and takes
  neither the binding row nor the event counter row.
- The event counter row is taken by ``store_events`` (after the channel position row, never with the session row held)
  and by a guarded session writer's status recorder (after that writer's session row UPDATE): session row before
  counter row wherever both are held. ``end_binding`` and ``take_over`` are single UPDATEs of one row (the binding row,
  the session row) in a transaction of their own, so they hold no second lock.

A host asleep or woken at the Clear reports no ``work`` agent state, so it holds no agent and no input-less reset
goes to it (it would kill the workspace scan of its wake before the first send's snapshot arrives): its reset waits for
the first input, which starts the agent. Nothing there compares times.

While a reset is owed ``session.message``, ``session.answer`` and ``session.approval`` are held (``delivery.
next_deliverable``). A ``session.reset`` row that is not of the current epoch, and any reset or owed interrupt row of a
session that owes no reset, is lost. The writes are in the caller's transaction under the session row lock.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, func, update
from sqlmodel import Session, select

from codemie.clients.postgres import get_session
from codemie.configs.logger import logger
from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.rest_api.models.codeminions import (
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    EventOrigin,
    OutboxState,
    SessionState,
)
from codemie.service.codeminions.channel.outbox import (
    INTERRUPT_KIND,
    MAX_RESET_ROWS,
    MESSAGE_KIND,
    OWED_INTERRUPT_PAYLOAD,
    RESET_KIND,
    TURN_INPUT_KINDS,
    deliverable,
    epoch_reset_message_id,
    epoch_reset_message_ids,
    host_holds_agent,
    interrupt_message_id,
    is_owed_interrupt,
)
from codemie.service.codeminions.channel.reset_marks import (
    AGENT_START_DEADLINE_S,
    OWED_RESET,
    OWED_START,
    RESET_DEADLINE_S,
    db_now,
)
from codemie.service.codeminions.channel.files_contract import EVENT_SNAPSHOT
from codemie.service.codeminions.event_kinds import MESSAGE_REFUSED, RESET_DONE
from codemie.service.codeminions.sessions.events import append_user_event_in
from codemie.service.feed_wake import mark, session_key

_S = CodeMinionsSession
_M = CodeMinionsOutboxMessage
_E = CodeMinionsSessionEvent
_LIVE = (OutboxState.PENDING, OutboxState.ACCEPTED)

# How the host answered a ``session.reset``: ``outcome`` of an answer (``event_answer``).
DONE = RESET_DONE
BUSY = "busy"
SNAPSHOT_CAUSE = "snapshot"  # ``error.cause`` of a ``busy`` refusal: a requested workspace snapshot is outstanding
STOPPED = "stopped"
ALREADY_STARTED = "already_started"  # a refused ``session.agent``: the host still holds an agent session
OTHER = "other"  # any other refusal: the final failure (the held inputs fail, AC5)

# The transition table of the owed reset (spec EPMCDME-19144), as data: ``(owed state, event) -> next owed state``. The
# handlers read their next state from ``next_owed``; a pair that is not here changes nothing. ``None`` is the state
# NULL (nothing owed). The ``(held)`` / ``(row lost)`` suffixes of the docstring are side effects the handler does.
EV_CLEAR = "clear"
EV_HELLO_BEHIND = "hello_behind"  # hello ``reset_epoch`` h < t
EV_HELLO_CURRENT = "hello_current"  # h == t
EV_RESET_DONE = "reset_done"  # reset.done {reset_id in epoch rows, reset_epoch == t}
EV_REFUSED_SNAPSHOT = "refused_snapshot"  # busy, cause snapshot: the same row is held
EV_REFUSED_BUSY = "refused_busy"  # busy within the bound: row n+1
EV_REFUSED_FINAL = "refused_final"  # any other code, or the bound passed: held inputs fail
EV_START_READY = "start_ready"  # agent.start ready, mode new {input_message_id = start row}
EV_TURN_END_OK = "turn_end_ok"
EV_START_FAILED = "start_failed"  # agent.turn_end error / agent.start failed {start row}
EV_START_ALREADY_STARTED = "start_already_started"  # refused {start row} already_started
EV_START_REFUSED = "start_refused"  # same refusal, other code
EV_STOPPED = "stopped"  # session.stopped, new stream

TRANSITIONS: dict[tuple[str | None, str], str | None] = {
    (None, EV_CLEAR): OWED_RESET,
    (None, EV_HELLO_BEHIND): OWED_RESET,
    (OWED_START, EV_HELLO_BEHIND): OWED_RESET,
    (OWED_RESET, EV_RESET_DONE): OWED_START,
    (OWED_RESET, EV_HELLO_CURRENT): OWED_START,
    (OWED_RESET, EV_REFUSED_SNAPSHOT): OWED_RESET,
    (OWED_RESET, EV_REFUSED_BUSY): OWED_RESET,
    (OWED_RESET, EV_REFUSED_FINAL): OWED_RESET,
    (OWED_RESET, EV_CLEAR): OWED_RESET,
    (OWED_START, EV_CLEAR): OWED_RESET,
    (OWED_START, EV_START_READY): None,
    (OWED_START, EV_TURN_END_OK): None,
    (OWED_START, EV_START_FAILED): OWED_START,
    (OWED_START, EV_START_ALREADY_STARTED): OWED_RESET,
    (OWED_START, EV_START_REFUSED): OWED_START,
    (OWED_START, EV_STOPPED): OWED_START,
}


def next_owed(owed: str | None, event: str) -> str | None:
    """The owed state after ``event`` in state ``owed`` (``TRANSITIONS``); ``owed`` for a pair not in it."""
    return TRANSITIONS.get((owed, event), owed)


RESET_FAILED_REASON = "The CodeMinion could not reset its agent session, so this message was not sent. Try again."
REASON_REFUSED = "refused"
REASON_STOPPED = "stopped"
REASON_NO_ANSWER = "no_answer"


@dataclass(frozen=True)
class Plan:
    """What one delivery pass does about the owed reset. ``lose`` the pending rows that must never be sent (reset rows
    of another epoch, obligation rows of a session that owes nothing); ``expire`` the accepted starts that were never
    answered and the accepted messages older than the confirming reset; ``fail`` that the accepted reset row was never
    answered (the reset failed for good); ``insert`` the ``n`` of the reset row to write (None for none), with its
    ``session.interrupt`` ahead of it when ``interrupt``; ``start_id`` the message row that goes as the
    ``session.agent`` (None when none may); ``give_up`` the reset row a snapshot-caused ``busy`` held once
    ``RESET_DEADLINE_S`` passed or the epoch's row budget is spent (it ends ``lost`` and the held inputs fail);
    ``spent`` that the row budget is spent with no held snapshot row and a turn input waits: no row can be written,
    the held inputs fail and the obligation stays."""

    lose: tuple[Any, ...] = ()
    expire: tuple[Any, ...] = ()
    fail: bool = False
    insert: int | None = None
    interrupt: bool = False
    start_id: str | None = None
    give_up: Any = None
    spent: bool = False


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _epoch_rows(db: Session, session_id: str, epoch: int) -> list[Any]:
    """The ``session.reset`` rows of the session's epoch in any state, in the order they were written."""
    statement = (
        select(_M)
        .where(
            _M.session_id == session_id,
            _M.kind == RESET_KIND,
            _M.message_id.in_(epoch_reset_message_ids(session_id, epoch)),
        )
        .order_by(_M.ordinal)
    )
    return list(db.exec(statement).all())


def decide(db: Session, session: Any, binding: Any, rows: Sequence[Any]) -> Plan:
    """The owed-reset decision for the session's pending ``rows`` (oldest first), read as of the session row lock."""
    owed = session.reset_owed
    epoch = session.reset_epoch or 0
    current = set(epoch_reset_message_ids(session.id, epoch)) if owed == OWED_RESET else set()
    interrupts = {interrupt_message_id(message_id) for message_id in current}
    lose = tuple(
        r
        for r in rows
        if (r.kind == RESET_KIND and r.message_id not in current)
        or (is_owed_interrupt(r) and r.message_id not in interrupts)
    )
    if owed == OWED_RESET:
        return _reset_plan(db, session, binding, rows, lose)
    if owed == OWED_START:
        return _start_plan(db, session, rows, lose)
    return Plan(lose=lose)


def _reset_plan(db: Session, session: Any, binding: Any, rows: Sequence[Any], lose: tuple[Any, ...]) -> Plan:
    written = _epoch_rows(db, session.id, session.reset_epoch or 0)
    last = written[-1] if written else None
    if last is not None and last.state in _LIVE:
        return Plan(lose=lose, fail=_unanswered(db, written, last))
    if last is not None and last.state == OutboxState.REFUSED:
        held = _held_plan(db, session, written, last, lose)
        if held is not None:
            return held
    waiting = any(deliverable(session, binding, r) for r in rows if r.kind in TURN_INPUT_KINDS and r not in lose)
    # with no input waiting: the first row of the epoch only, and only for a host that reports a running agent
    arm = waiting or (last is None and host_holds_agent(db, session))
    if len(written) >= MAX_RESET_ROWS:
        return Plan(lose=lose, spent=waiting)
    if not arm:
        return Plan(lose=lose)
    return Plan(lose=lose, insert=len(written), interrupt=session.state == SessionState.WORK)


def _held_plan(db: Session, session: Any, written: Sequence[Any], last: Any, lose: tuple[Any, ...]) -> Plan | None:
    """The plan for a last row the host refused ``busy`` with ``error.cause: snapshot`` (``TRANSITIONS``: held): write
    row ``n`` + 1 (a new message id, because the host remembers a refused id and would answer a repeat without
    processing it) once the snapshot is complete, i.e. a host ``workspace.snapshot`` event is stored after the refusal
    that is a final part (``part`` + 1 == ``parts``) answering a request (``request_id`` not null). The refusal carries
    no request id, so the kind plus the final part is the criterion, not a match of ids. Give it up once
    ``RESET_DEADLINE_S`` has passed or ``MAX_RESET_ROWS`` is spent. None when ``last`` is not such a row."""
    refusal = _snapshot_refusal(db, session.id, last)
    if refusal is None:
        return None
    if not _within_bound(db, written[0]) or len(written) >= MAX_RESET_ROWS:
        return Plan(lose=lose, give_up=last)
    if not _snapshot_completed_after(db, session.id, refusal):
        return Plan(lose=lose)
    return Plan(lose=lose, insert=len(written), interrupt=session.state == SessionState.WORK)


def _snapshot_completed_after(db: Session, session_id: str, ordinal: int) -> bool:
    """A host ``workspace.snapshot`` event after ``ordinal`` is a final part answering a request. Reads only the
    part counters and their JSON types from ``payload`` (never the file listing)."""
    is_pg = db.get_bind().dialect.name == "postgresql"
    part_type = func.jsonb_typeof(_E.payload["part"]) if is_pg else func.json_type(_E.payload, "$.part")
    parts_type = func.jsonb_typeof(_E.payload["parts"]) if is_pg else func.json_type(_E.payload, "$.parts")
    statement = select(
        _E.payload["part"].astext,
        part_type,
        _E.payload["parts"].astext,
        parts_type,
    ).where(
        _E.session_id == session_id,
        _E.origin == EventOrigin.HOST,
        _E.kind == EVENT_SNAPSHOT,
        _E.ordinal > ordinal,
        _E.payload["request_id"].astext.is_not(None),
    )
    for raw_part, raw_part_type, raw_parts, raw_parts_type in db.exec(statement).all():
        part = _json_int(raw_part, raw_part_type, default=0)
        parts = _json_int(raw_parts, raw_parts_type, default=1)
        if part is not None and parts is not None and part + 1 == parts:
            return True
    return False


def _json_int(raw: object, json_type: object, *, default: int) -> int | None:
    if json_type is None:
        return default
    if json_type not in ("integer", "number"):
        return None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        try:
            return int(raw)
        except ValueError:
            return None
    return None


def _snapshot_refusal(db: Session, session_id: str, row: Any) -> int | None:
    """The ordinal of the newest host refusal of reset row ``row`` when it is a ``busy`` with cause ``snapshot``; the
    refusal is found by its message id in the query."""
    statement = (
        select(_E)
        .where(
            _E.session_id == session_id,
            _E.origin == EventOrigin.HOST,
            _E.kind == MESSAGE_REFUSED,
            _E.payload["message_id"].astext == row.message_id,
        )
        .order_by(_E.ordinal.desc())
        .limit(1)
    )
    event = db.exec(statement).first()
    if event is None:
        return None
    same = refusal_code(event.payload) == BUSY and refusal_cause(event.payload) == SNAPSHOT_CAUSE
    return event.ordinal if same else None


def _unanswered(db: Session, written: Sequence[Any], last: Any) -> bool:
    """The last reset row was delivered (accepted) and nothing answered it within ``RESET_DEADLINE_S``, counted from
    the epoch's first row and from the acceptance of this one."""
    if last.state != OutboxState.ACCEPTED:
        return False
    cutoff = db_now(db) - timedelta(seconds=RESET_DEADLINE_S)
    return _aware(written[0].created_at) < cutoff and _aware(last.updated_at) < cutoff


def _start_row(db: Session, session_id: str) -> Any:
    """The epoch's start row: the oldest live (pending or accepted) ``session.message`` row; None for none. After the
    reset was confirmed every row accepted before it is lost (``on_reset_done``), so no older live row exists."""
    statement = (
        select(_M).where(_M.session_id == session_id, _M.kind == MESSAGE_KIND, _M.state.in_(_LIVE)).order_by(_M.ordinal)
    )
    return db.exec(statement).first()


def _start_plan(db: Session, session: Any, rows: Sequence[Any], lose: tuple[Any, ...]) -> Plan:
    cutoff = db_now(db) - timedelta(seconds=AGENT_START_DEADLINE_S)
    sent = _start_row(db, session.id)
    sent = sent if sent is not None and sent.state == OutboxState.ACCEPTED else None
    unanswered = sent is not None and _aware(sent.updated_at) < cutoff
    start = (
        None
        if sent is not None and not unanswered
        else next((r for r in rows if r.kind == MESSAGE_KIND and r not in lose), None)
    )
    return Plan(lose=lose, expire=(sent,) if unanswered else (), start_id=None if start is None else start.message_id)


def apply(db: Session, session: Any, plan: Plan, check: Any) -> bool:
    """Write the pass in the caller's transaction ``db`` (the session row is locked): end the unanswered starts and
    write the reset row ``plan.insert`` with its interrupt. ``check(message_id, kind, payload)`` validates a row before
    it is written. True when a reset row was inserted."""
    if plan.fail:
        _fail_unanswered(db, session)
        return False
    if plan.spent:
        fail_held(db, session.id, reason=REASON_REFUSED)
        return False
    if plan.give_up is not None:
        outbox_repo.set_state(db, plan.give_up, OutboxState.LOST, expected=OutboxState.REFUSED)
        fail_held(db, session.id, reason=REASON_REFUSED)
        return False
    for row in plan.expire:
        outbox_repo.set_state(db, row, OutboxState.LOST, expected=OutboxState.ACCEPTED)
        logger.info(f"CodeMinions agent start never answered, released: session={session.id} message={row.message_id}")
    if plan.insert is None:
        return False
    epoch = session.reset_epoch or 0
    reset_id = epoch_reset_message_id(session.id, epoch, plan.insert)
    check(reset_id, RESET_KIND, reset_payload(epoch))
    if plan.interrupt:
        check(interrupt_message_id(reset_id), INTERRUPT_KIND, OWED_INTERRUPT_PAYLOAD)
    insert_reset_rows(db, session.id, reset_id, plan.interrupt, epoch)
    return True


def _fail_unanswered(db: Session, session: Any) -> None:
    written = _epoch_rows(db, session.id, session.reset_epoch or 0)
    outbox_repo.set_state(db, written[-1], OutboxState.REFUSED, expected=OutboxState.ACCEPTED)
    fail_held(db, session.id, reason=REASON_NO_ANSWER)


def reset_payload(epoch: int) -> dict[str, Any]:
    """The payload of a ``session.reset`` of reset generation ``epoch``: the number the host persists and echoes in
    ``session.reset.done``."""
    return {"reset_epoch": epoch}


def insert_reset_rows(db: Session, session_id: str, reset_id: str, interrupt: bool, epoch: int) -> None:
    """The rows of one delivery of the reset ``reset_id`` of reset generation ``epoch``: its ``session.interrupt``
    first when ``interrupt`` (older ordinal, so it goes first), then the ``session.reset``."""
    if interrupt:
        outbox_repo.insert_message(
            db, session_id, interrupt_message_id(reset_id), INTERRUPT_KIND, dict(OWED_INTERRUPT_PAYLOAD)
        )
    outbox_repo.insert_message(db, session_id, reset_id, RESET_KIND, reset_payload(epoch))


def _locked(db: Session, session_id: str) -> Any:
    return db.exec(select(_S).where(_S.id == session_id).with_for_update()).first()


def _set_owed(db: Session, session_id: str, owed: str | None) -> None:
    db.exec(update(_S).where(_S.id == session_id).values(reset_owed=owed).execution_options(synchronize_session=False))
    mark(db, session_key(session_id))


def _named_start(db: Session, session_id: str, message_id: object) -> Any:
    """The start row named ``message_id`` while the session owes the agent start; None for any other id. The id must be
    the epoch's start row (``_start_row``): a row that is lost (by the deadline, a Clear, a done or the hello rule) is
    no longer it."""
    if not isinstance(message_id, str):
        return None
    start = _start_row(db, session_id)
    return start if start is not None and start.message_id == message_id else None


def _end_start(db: Session, start: Any) -> None:
    outbox_repo.set_state(db, start, OutboxState.LOST, expected=OutboxState(start.state))


def _move(db: Session, session_id: str, owed: str | None, event: str) -> None:
    """Write the next owed state of ``event`` from ``owed`` (``TRANSITIONS``) when it differs."""
    following = next_owed(owed, event)
    if following != owed:
        _set_owed(db, session_id, following)


def release_agent_start(db: Session, session_id: str, message_id: str | None = None) -> bool:
    """The wait for ``agent.start`` ended without ready (a stop, a new stream): the start in flight is ended (``lost``)
    and ``reset_owed`` stays ``start``, so the next waiting message starts the agent. ``message_id`` limits it to that
    start. True when it ended one."""
    row = _locked(db, session_id)
    if row is None or row.reset_owed != OWED_START:
        return False
    start = _start_row(db, session_id)
    if start is None or start.state != OutboxState.ACCEPTED or message_id not in (None, start.message_id):
        return False
    _end_start(db, start)  # ``TRANSITIONS``: (start, stopped / new stream) -> start
    return True


def on_agent_start(engine: Engine | None, session_id: str, payload: dict[str, Any] | None) -> bool:
    """An ``agent.start`` event naming the command it answers (``input_message_id``). Only the epoch's start row is
    settled, by id: ``ready`` with ``mode`` ``new`` settles (the next state of ``TRANSITIONS``); ``failed`` with
    ``mode`` ``new`` ends the row (``lost``) and the next message starts again. ``mode`` ``load`` and every other
    state change nothing, and so does an unknown, old or absent id, or a row the start is no longer (logged at debug).
    True when it settled or ended the row."""
    data = payload or {}
    state = data.get("state")
    if data.get("mode") != "new" or state not in ("ready", "failed"):
        return False
    with get_session(engine) as db:
        row = _locked(db, session_id)
        if row is None or row.reset_owed != OWED_START:
            return _ignored(session_id, f"agent.start {state}", "reason=no agent start owed")
        start = _named_start(db, session_id, data.get("input_message_id"))
        if start is None:
            return _ignored(session_id, f"agent.start {state}", "reason=input_message_id is not the start row")
        if state == "ready":
            _move(db, session_id, OWED_START, EV_START_READY)
        else:
            _end_start(db, start)
            _move(db, session_id, OWED_START, EV_START_FAILED)
        db.commit()
        return True


def on_turn_end(engine: Engine | None, session_id: str, input_message_id: object, stop_reason: object = None) -> bool:
    """An ``agent.turn_end`` naming ``input_message_id``: when it is the start row, the wait for ``agent.start`` is
    over. A turn that ended with an error means the start failed: the row is ended and the next message starts the
    agent again. Any other end means the agent session is up (``agent.start`` was lost): the obligation is settled
    (``TRANSITIONS``). A ``cancelled`` end (the input was dropped by an interrupt or a stop) ends the row like an
    error: no agent was started, the start stays owed. Any other id changes nothing. True when it ended the wait."""
    with get_session(engine) as db:
        row = _locked(db, session_id)
        start = None if row is None or row.reset_owed != OWED_START else _named_start(db, session_id, input_message_id)
        if start is None:
            return _ignored(session_id, "agent.turn_end", "reason=input_message_id is not the start row")
        if stop_reason in ("error", "cancelled"):
            _end_start(db, start)
            _move(db, session_id, OWED_START, EV_START_FAILED)
        else:
            _move(db, session_id, OWED_START, EV_TURN_END_OK)
        db.commit()
        return True


def on_agent_refused(engine: Engine | None, session_id: str, message_id: object, code: str | None) -> bool:
    """A ``message.refused`` for ``message_id``. True when it names the start row: ``already_started`` (the host still
    holds an agent session) returns the session to ``reset``, so the reset goes, then the agent start again; any other
    refusal ends the start and the next message starts again (``TRANSITIONS``)."""
    with get_session(engine) as db:
        row = _locked(db, session_id)
        start = None if row is None or row.reset_owed != OWED_START else _named_start(db, session_id, message_id)
        if start is None:
            return False
        _end_start(db, start)
        if code == ALREADY_STARTED:
            outbox_repo.lose_reset_rows(db, session_id)  # the confirmed reset is spent; the next row has the next n
            _move(db, session_id, OWED_START, EV_START_ALREADY_STARTED)
        else:
            _move(db, session_id, OWED_START, EV_START_REFUSED)
        db.commit()
        return True


def refusal_code(payload: dict[str, Any] | None) -> str | None:
    """The code of a ``message.refused`` payload's error, when it is a string."""
    error = (payload or {}).get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else None


def refusal_cause(payload: dict[str, Any] | None) -> str | None:
    """The ``cause`` of a ``message.refused`` payload's error (open object, optional), when it is a string."""
    error = (payload or {}).get("error")
    cause = error.get("cause") if isinstance(error, dict) else None
    return cause if isinstance(cause, str) else None


def event_answer(kind: str, payload: dict[str, Any] | None) -> str | None:
    """What one event answers a ``session.reset``: ``DONE``, a refusal's code, or None for any other event."""
    if kind == RESET_DONE:
        return DONE
    if kind == MESSAGE_REFUSED:
        return refusal_code(payload)
    return None


def outcome(answer: str) -> str:
    """``DONE``, ``BUSY``, ``STOPPED`` or ``OTHER`` for an answer of ``event_answer``."""
    return answer if answer in (DONE, BUSY, STOPPED) else OTHER


def _ignored(session_id: str, what: str, why: str) -> bool:
    logger.debug(f"CodeMinions {what} ignored: session={session_id} {why}")
    return False


def on_hello(db: Session, session_id: str, hello_epoch: int | None) -> bool:
    """The hello rule, in the caller's transaction ``db`` (``record_hello``), under the session row lock. ``h`` is the
    hello's ``reset_epoch``, ``t`` the session's. A hello without it (None) is unknown: the rule is skipped with a
    warning. ``h == t`` and a reset owed: the host already holds the reset, the session moves to ``start`` and the
    epoch's reset rows are lost in the same transaction, so a ``pending`` row is never sent for a reset the host holds
    (commit-to-send window: a send already in flight when this commits may still reach the host; its answer is
    ignored, as no live row of the epoch is left). ``h < t``
    and nothing or the start owed: the host runs an older agent context, the session moves to ``reset``, the epoch's
    reset rows are lost (the next pass writes row ``n`` + 1, a replayed done of a lost row is ignored) and the accepted
    turn-input rows end as lost (they belong to the discarded context). Any other pair (``h > t`` included, which the
    normal path exits) changes nothing. True when the owed state moved.

    A host whose hello has no ``reset_epoch`` is an old host image and is unsupported: no running sandboxes of that
    image are expected (the runtime is released together with the BE), so the hello is skipped with a warning and the
    session keeps whatever reset it owes."""
    row = _locked(db, session_id)
    if row is None:
        return False
    if hello_epoch is None:
        logger.warning(f"CodeMinions hello without a reset_epoch, the hello rule is skipped: session={session_id}")
        return False
    t = row.reset_epoch or 0
    if hello_epoch == t:
        event = EV_HELLO_CURRENT
    elif hello_epoch < t:
        event = EV_HELLO_BEHIND
    else:
        logger.info(f"CodeMinions hello is ahead of the session: session={session_id} h={hello_epoch} t={t}")
        return False
    owed = next_owed(row.reset_owed, event)
    if owed == row.reset_owed:
        return False
    if event in (EV_HELLO_CURRENT, EV_HELLO_BEHIND):
        outbox_repo.lose_reset_rows(db, session_id)
    if event == EV_HELLO_BEHIND:
        outbox_repo.lose_accepted(db, session_id, kinds=TURN_INPUT_KINDS)
    _set_owed(db, session_id, owed)
    return True


def on_reset_done(engine: Engine | None, session_id: str, payload: dict[str, Any] | None) -> bool:
    """A ``session.reset.done``. It settles by id and epoch only: the session owes a
    ``reset``, the done's ``reset_epoch`` is the session's and its ``reset_id`` is the id of a ``pending`` or
    ``accepted`` reset row of this epoch (never a ``lost`` or ``refused`` one). Anything else (an unknown, old-epoch,
    lost or already-settled id, a replay) changes nothing and is logged at debug. The session moves to ``start`` (the
    next state of ``TRANSITIONS``) and every turn-input row still ``accepted`` ends as lost: the host's ``busy`` guard
    proves a host that completed the reset holds no running or queued input. True when it settled."""
    data = payload or {}
    reset_id, reset_epoch = data.get("reset_id"), data.get("reset_epoch")
    with get_session(engine) as db:
        row = _locked(db, session_id)
        if row is None or row.reset_owed != OWED_RESET:
            return _ignored(session_id, RESET_DONE, "reason=nothing owed to reset")
        if not isinstance(reset_epoch, int) or isinstance(reset_epoch, bool) or reset_epoch != (row.reset_epoch or 0):
            return _ignored(session_id, RESET_DONE, f"reason=reset_epoch {reset_epoch!r} is not the current")
        named = next((r for r in _epoch_rows(db, session_id, reset_epoch) if r.message_id == reset_id), None)
        if named is None or named.state not in _LIVE:
            return _ignored(session_id, RESET_DONE, f"reason=reset_id {reset_id!r} is no live row of the epoch")
        outbox_repo.lose_accepted(db, session_id, kinds=TURN_INPUT_KINDS)
        _set_owed(db, session_id, next_owed(OWED_RESET, EV_RESET_DONE))
        db.commit()
        return True


def on_refused(  # noqa: PLR0913  # refusal identity, code, cause and recorded flag
    engine: Engine | None,
    session_id: str,
    message_id: object,
    code: str | None,
    *,
    recorded: bool = False,
    cause: str | None = None,
) -> bool:
    """A ``message.refused`` for ``message_id``. True when it names the last reset row of the session's epoch (so it is
    not the checkpoint rule's); the row is refused (``recorded``: the caller already set it). ``busy`` within
    ``RESET_DEADLINE_S`` of the epoch's first reset row writes the next row (``n`` + 1) with its interrupt; ``busy``
    with ``cause`` ``snapshot`` (a requested snapshot is outstanding) keeps the row refused and held: row ``n`` + 1
    is written by the first pass after a later host event (``_held_plan``), never the refused id again;
    ``stopped`` only warns when no input waits; any other refusal, and ``busy`` past the bound, is final:
    ``fail_held``. The obligation stays: the next input or Clear re-arms it."""
    if not isinstance(message_id, str):
        return False
    with get_session(engine) as db:
        row = _locked(db, session_id)
        if row is None or row.reset_owed != OWED_RESET:
            return False
        written = _epoch_rows(db, session_id, row.reset_epoch or 0)
        last = written[-1] if written else None
        if last is None or last.message_id != message_id:
            return False
        if not _mark_refused(db, last, recorded=recorded):
            return False
        _apply_refusal(db, session_id, row, written, outcome(code or ""), cause)
        db.commit()
        return True


def _mark_refused(db: Session, last: Any, *, recorded: bool) -> bool:
    if last.state in _LIVE:
        outbox_repo.set_state(db, last, OutboxState.REFUSED, expected=OutboxState(last.state))
        return True
    return recorded and last.state == OutboxState.REFUSED


def _apply_refusal(  # noqa: PLR0913  # db, session row, epoch rows and refusal classification
    db: Session,
    session_id: str,
    row: Any,
    written: Sequence[Any],
    kind: str,
    cause: str | None,
) -> None:
    if kind == STOPPED:
        if not _turn_inputs(db, session_id):
            _warn_input_less(session_id, len(written), REASON_STOPPED)
        return
    if kind == BUSY and cause == SNAPSHOT_CAUSE and _within_bound(db, written[0]):
        return  # held: ``_held_plan`` writes row n + 1 after the snapshot's events (TRANSITIONS)
    if kind == BUSY and _within_bound(db, written[0]) and len(written) < MAX_RESET_ROWS:
        retry_id = epoch_reset_message_id(session_id, row.reset_epoch or 0, len(written))
        insert_reset_rows(db, session_id, retry_id, row.state == SessionState.WORK, row.reset_epoch or 0)
        return
    fail_held(db, session_id, reason=REASON_REFUSED)


def _within_bound(db: Session, first: Any) -> bool:
    return (db_now(db) - _aware(first.created_at)).total_seconds() <= RESET_DEADLINE_S


def _turn_inputs(db: Session, session_id: str) -> list[Any]:
    return [r for r in outbox_repo.pending_in_order(db, session_id) if r.kind in TURN_INPUT_KINDS]


def _warn_input_less(session_id: str, attempts: int, reason: str) -> None:
    """A failed reset with no input waiting shows nothing to the owner (no input to refuse): one operator line, with
    the session, the attempts so far and the reason, never a message text."""
    logger.warning(
        f"CodeMinions session reset failed with no input waiting: session={session_id} attempts={attempts} "
        f"reason={reason}"
    )


def fail_held(db: Session, session_id: str, *, reason: str) -> None:
    """The reset failed for good: every turn input waiting in the session's outbox is refused (it never runs on the old
    agent context) and each gets a ``message.refused`` event naming its own id with ``RESET_FAILED_REASON``, so an open
    stream ends on it and a reload shows it as the error step; with none waiting one warning is logged (``reason``
    names the failure). The obligation is kept (``reset_owed`` stays ``reset``, its last row is refused), so the next
    send tries the reset again and an idle host is not sent one with no input waiting. In the caller's transaction,
    under the session row lock; does not commit."""
    row = _locked(db, session_id)
    if row is None:
        return
    held = _turn_inputs(db, session_id)
    for message in held:
        outbox_repo.set_state(db, message, OutboxState.REFUSED)
    if not held:
        _warn_input_less(session_id, len(_epoch_rows(db, session_id, row.reset_epoch or 0)), reason)
    for message in held:  # the event counter row stays locked from the first append: nothing else is written after
        append_user_event_in(
            db, session_id, MESSAGE_REFUSED, {"message_id": message.message_id, "reason": RESET_FAILED_REASON}
        )
