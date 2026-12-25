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

"""CodeMinion turn boundaries and the turn id each one carries (S1-18, spec §1).

A turn boundary is an ``agent.turn_end``, or a ``session.stopped`` with no ``agent.turn_end`` since the previous
boundary. A stop right after a turn end, with no ``user.message`` between them, opens no turn, so it never leaves a
blank turn behind. Turn N covers everything after the N-th boundary; turn 0 starts at the first event. ``setup.done``
shares the turn-kinds partial index but is never a boundary.

The rule is applied once, at ingest (``rotate_turns``): each boundary takes the session's turn id, and a stop takes
one only when it is a boundary. Readers then count an ``agent.turn_end`` or a stop that carries a turn id
(``boundaries``, ``boundary_condition``). A stop stored before turn ids existed carries none, so a session from before
this change keeps the numbering its copied turns already have.

What a turn serves is one rule too: the pairing (``pair_openers``, read by ``read_pairing`` and ``open_openers``,
spec F2). An opener is an input the host runs a turn for, and the outbox message ids it reached the host with name
it: a follow-up ``user.message`` its ``payload.message_id``; an ``approval.decided`` its note's
``approval_message_id(approval_id)``; the session's first ``user.message`` (stored with no message id) every
``session.agent`` outbox row of the session, of any binding, since the task reaches the host as ``session.agent`` only
on a phase-switch binding. ``user.answer`` is no opener: the host folds it into the running turn (it still opens a
history entry, ``ENTRY_OPENING_KINDS``). Only a row the backend wrote counts (source not ``agent``): a host cannot
forge an opener.

An opener closes at the ``agent.turn_end`` whose ``payload.input_message_id`` names it, at a ``message.refused``
naming it, or at ``session.stopped`` (which closes all). A turn end of an old host names no input and closes the oldest
open opener (first in, first out; ingest logs a warning once per such row); a turn end naming no open opener closes
nothing. Three more rules read the outbox rows naming an opener:

- Restart rule (``LOST``: not sent again at a restart). An opener closes at a host restart when none of its rows will
  be sent again: each is ``lost``, ``refused`` or ``covered`` (``requeue_after`` keeps a row ``covered`` only when
  the restored checkpoint covers it), at least one is not ``refused``. The restart is the first host event of the
  first generation after the one each row waits beyond: ``covered_generation`` for a covered row, the generation
  current at the opener for a lost one (the first host generation when no host event precedes the opener); the latest
  of them. A covered row with no restart since keeps it open. A reclaim with no restored position turns ``accepted``
  rows ``lost`` (``hello``), so this rule closes them too. The contract states the premise: an input that is not
  re-sent after a host restart gets no turn end.
- Refused rule. An opener whose rows are all ``lost`` or ``refused``, at least one ``refused``, was refused at
  delivery, which writes no event: it closes as ``REFUSED`` at its own ordinal, with no restart.
- Supersede rule. A turn end naming opener k closes, as ``SUPERSEDED``, every open opener delivered before k: its
  delivery row (its newest row the host accepted, ``accepted`` or ``covered``) has a lower outbox ``ordinal`` than
  k's. It rests on the contract's sentence that every accepted input gets exactly one turn end, in queue (FIFO) order,
  and on the outbox sending rows in ``ordinal`` order (``delivery.next_deliverable``, ``outbox.deliverable``):
  delivery order, not event order, since a deferred approval notice's row is written after later messages. A FIFO
  turn end, or k with no delivered row, supersedes nothing. ``read_pairing`` logs the supersedes the newest turn end
  decided.

Departure (recorded, not fixed): a generation opened with no host restart (``SeqGap``, ``hello._restart_for``) reads
as a restart, so it closes covered inputs the same host still holds. Counting ``covered`` rows followed by a
``SeqGap`` hello reopens it; the fix then records the restored position as an event of the new generation.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal, Protocol, TypeVar
from uuid import uuid4

from sqlalchemy import ColumnElement, Select, and_, func, or_, select, true, update
from sqlmodel import Session

from codemie.configs import logger
from codemie.core.constants import ChatRole
from codemie.rest_api.models.codeminions import (
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    EventOrigin,
    OutboxState,
)
from codemie.service.codeminions.event_kinds import (
    AGENT_TURN_END,
    APPROVAL_DECIDED,
    BACKGROUND_TURN_ENDED,
    BACKGROUND_TURN_STARTED,
    MESSAGE_REFUSED,
    SESSION_STOPPED,
    USER_ANSWER,
    USER_MESSAGE,
)
from codemie.service.codeminions.channel.outbox import AGENT_KIND, approval_message_id

_E = CodeMinionsSessionEvent

TURN_END = AGENT_TURN_END


@dataclass(frozen=True)
class OpenerSpec:
    """Declarative behavior of one opener kind."""

    origin: Literal["client_outbox", "host_event"]
    end_kind: str
    expected_roles: tuple[ChatRole, ...]
    close_on_generation_advance: bool
    queues_behind_open_turn: bool


_DEFAULT_ROLES: tuple[ChatRole, ...] = (ChatRole.USER, ChatRole.ASSISTANT)
OPENER_SPECS: Mapping[str, OpenerSpec] = {
    USER_MESSAGE: OpenerSpec(
        origin="client_outbox",
        end_kind=AGENT_TURN_END,
        expected_roles=_DEFAULT_ROLES,
        close_on_generation_advance=False,
        queues_behind_open_turn=True,
    ),
    APPROVAL_DECIDED: OpenerSpec(
        origin="client_outbox",
        end_kind=AGENT_TURN_END,
        expected_roles=(),
        close_on_generation_advance=False,
        queues_behind_open_turn=False,
    ),
    BACKGROUND_TURN_STARTED: OpenerSpec(
        origin="host_event",
        end_kind=BACKGROUND_TURN_ENDED,
        expected_roles=(ChatRole.ASSISTANT,),
        close_on_generation_advance=True,
        queues_behind_open_turn=True,
    ),
}

# All turn-end, boundary, opener, and rule event sets derived from OPENER_SPECS (single source of truth).
ENDED_TURN_KINDS: tuple[str, ...] = tuple(dict.fromkeys(spec.end_kind for spec in OPENER_SPECS.values()))
_ENDED_TURN_KINDS: tuple[str, ...] = ENDED_TURN_KINDS
TURN_BOUNDARY_KINDS: tuple[str, ...] = (*ENDED_TURN_KINDS, SESSION_STOPPED)
PAIRED_INPUT_KINDS: tuple[str, ...] = tuple(
    kind for kind, spec in OPENER_SPECS.items() if spec.origin == "client_outbox"
)
HOST_OPENER_KINDS: tuple[str, ...] = tuple(kind for kind, spec in OPENER_SPECS.items() if spec.origin == "host_event")
_QUEUING_OPENER_KINDS: tuple[str, ...] = tuple(
    kind for kind, spec in OPENER_SPECS.items() if spec.queues_behind_open_turn
)
# The kinds that place a stop: after a turn end, the next queuing opener opens the next turn.
_RULE_KINDS: tuple[str, ...] = (*TURN_BOUNDARY_KINDS, *_QUEUING_OPENER_KINDS)


def expected_roles(kind: str | None) -> tuple[ChatRole, ...]:
    """The chat roles an entry of ``kind`` (None for virtual input 0) expects."""
    spec = OPENER_SPECS.get(kind) if kind is not None else None
    return spec.expected_roles if spec is not None and spec.expected_roles else _DEFAULT_ROLES


# What opens a history entry, and the client inputs the host runs a turn for (the pairing's client openers, spec F2).
ENTRY_OPENING_KINDS: tuple[str, ...] = (USER_MESSAGE, USER_ANSWER, *HOST_OPENER_KINDS)
# The rows the pairing reads: the openers, the turn ends and the closing points. The opener-kinds partial index lists
# a superset (it still names ``user.answer`` and ``session.status``).
OPENER_RULE_KINDS: tuple[str, ...] = (
    *OPENER_SPECS.keys(),
    *ENDED_TURN_KINDS,
    SESSION_STOPPED,
    MESSAGE_REFUSED,
)
_AGENT_SOURCE = "agent"
_M = CodeMinionsOutboxMessage


class _KindRow(Protocol):
    ordinal: int
    kind: str


class _BoundaryRow(Protocol):
    ordinal: int
    kind: str
    turn_id: str | None


_Row = TypeVar("_Row", bound=_KindRow)


@dataclass(frozen=True)
class Boundary:
    """A stored event that closes a turn: its ordinal, its kind and the id of the turn it closed (None when it was
    stored before turn ids existed)."""

    ordinal: int
    kind: str
    turn_id: str | None


def turn_ends(rows: Iterable[_Row], previous: str | None = None) -> list[_Row]:
    """The rows among ``rows`` (any kinds, in ordinal order) that end a turn, in that order.

    ``previous`` is the kind of the session's last ``_RULE_KINDS`` row before ``rows`` that still counts (an
    ``agent.turn_end``, a ``user.message`` or a stop that ended a turn), None when there is none. A
    ``session.stopped`` whose last such row is an ``agent.turn_end`` is skipped: that turn has ended already.
    """
    ended: list[_Row] = []
    for row in rows:
        if row.kind == SESSION_STOPPED and previous in _ENDED_TURN_KINDS:
            continue
        if row.kind in TURN_BOUNDARY_KINDS:
            ended.append(row)
        if row.kind in _RULE_KINDS:
            previous = row.kind
    return ended


def is_boundary(row: _BoundaryRow) -> bool:
    """Whether a stored row is a turn boundary: an ``agent.turn_end`` or ``background.turn.ended``, or a stop that
    ingest stamped with a turn id."""
    return row.kind in _ENDED_TURN_KINDS or (row.kind == SESSION_STOPPED and row.turn_id is not None)


def boundaries(rows: Iterable[_BoundaryRow]) -> list[Boundary]:
    """The turn boundaries among stored ``rows`` (any kinds, in ordinal order), in that order (``is_boundary``)."""
    return [Boundary(row.ordinal, row.kind, row.turn_id) for row in rows if is_boundary(row)]


def boundary_condition() -> ColumnElement[bool]:
    """``is_boundary`` as a SQL condition on the session events table, for a count or a filter in one statement."""
    return or_(_E.kind.in_(_ENDED_TURN_KINDS), and_(_E.kind == SESSION_STOPPED, _E.turn_id.is_not(None)))


def rotate_turns(db: Session, session_id: str, first_ordinal: int, inserted: Sequence[_KindRow]) -> list[Boundary]:
    """Stamp the boundaries among the just ``inserted`` rows (ordinals from ``first_ordinal`` on) with the session's
    turn id and move the session to a new uuid4 per boundary, in ordinal order, in the caller's transaction.

    ``turn_ends`` decides which rows are boundaries, from the session's last counting ``_RULE_KINDS`` row below the
    batch. A session whose ``current_turn_id`` is null stamps nothing and stays null. Returns the inserted rows that
    are boundaries as stored (``is_boundary``), with the turn id each took.
    """
    rows = sorted((row for row in inserted if row.kind in _RULE_KINDS), key=lambda row: row.ordinal)
    if not any(row.kind in TURN_BOUNDARY_KINDS for row in rows):
        return []
    current = db.exec(select(CodeMinionsSession.current_turn_id).where(CodeMinionsSession.id == session_id)).scalar()
    if current is None:
        return [Boundary(row.ordinal, row.kind, None) for row in rows if row.kind in _ENDED_TURN_KINDS]
    previous = db.exec(
        select(_E.kind)
        .where(
            _E.session_id == session_id,
            _E.ordinal < first_ordinal,
            or_(boundary_condition(), _E.kind.in_(_QUEUING_OPENER_KINDS)),
        )
        .order_by(_E.ordinal.desc())
        .limit(1)
    ).scalar()
    stamped: list[Boundary] = []
    for boundary in turn_ends(rows, previous):
        db.exec(
            update(_E)
            .where(_E.session_id == session_id, _E.ordinal == boundary.ordinal)
            .values(turn_id=current)
            .execution_options(synchronize_session=False)
        )
        stamped.append(Boundary(boundary.ordinal, boundary.kind, current))
        current = str(uuid4())
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == session_id)
            .values(current_turn_id=current)
            .execution_options(synchronize_session=False)
        )
    return stamped


class _OpenerRuleRow(Protocol):
    ordinal: int
    kind: str
    source: str
    message_id: str | None
    input_message_id: str | None
    approval_id: str | None
    delivery_id: str | None


@dataclass(frozen=True)
class Opener:
    """A stored input the host runs a turn for: its ordinal, its kind, the outbox message id its payload names (None
    for an approval decision, a first message and an input stored before inputs named their message) and ``ids``,
    every outbox message id that names it (empty when none does: only an old host's turn end closes it then)."""

    ordinal: int
    kind: str
    message_id: str | None
    ids: frozenset[str] = field(default=frozenset(), compare=False)


class CloseReason(StrEnum):
    """How an opener closed."""

    TURN_END = "turn_end"  # the turn end naming it
    FIFO = "fifo"  # an old host's turn end, naming no input: the oldest open opener
    REFUSED = "refused"  # a message.refused naming it
    LOST = "lost"  # the host restart that did not send it again
    STOPPED = "stopped"  # session.stopped
    SUPERSEDED = "superseded"  # an earlier-delivered input still open when a later one's turn end came


@dataclass(frozen=True)
class Closed:
    """An opener that closed, the ordinal it closed at and how."""

    opener: Opener
    ordinal: int
    reason: CloseReason


@dataclass(frozen=True)
class Pairing:
    """The pairing of one session's openers with what closed them: the ``open`` openers and the ``closed`` ones, each
    in opener order, and the ordinals of the turn ends that named no open opener (``unmatched``)."""

    open: tuple[Opener, ...]
    closed: tuple[Closed, ...]
    unmatched: tuple[int, ...]


def _client_opener_ids(row: _OpenerRuleRow, has_client_opener: bool, agent_ids: Collection[str]) -> frozenset[str]:
    if row.kind == APPROVAL_DECIDED:
        return frozenset({approval_message_id(row.approval_id)}) if row.approval_id else frozenset()
    if row.message_id:
        return frozenset({row.message_id})
    return frozenset(agent_ids) if not has_client_opener else frozenset()


def _host_opener(row: _OpenerRuleRow) -> Opener:
    delivery_id = getattr(row, "delivery_id", None)
    ids = frozenset({delivery_id}) if delivery_id else frozenset()
    return Opener(row.ordinal, row.kind, delivery_id, ids)


def openers_of(rows: Iterable[_OpenerRuleRow], agent_ids: Collection[str] = ()) -> list[Opener]:
    """The openers among ``rows`` (any kinds, in ordinal order) with the ids that name each: ``agent_ids`` (the
    session's ``session.agent`` outbox message ids) name the session's first ``user.message`` when it names no
    message itself. Host-originated openers (``OpenerSpec.origin == "host_event"``) admit ``source == "agent"`` and
    are named by their ``delivery_id``."""
    found: list[Opener] = []
    has_client_opener = False
    for row in rows:
        spec = OPENER_SPECS.get(row.kind)
        if spec is None:
            continue
        if spec.origin != "client_outbox":
            found.append(_host_opener(row))
            continue
        if row.source == _AGENT_SOURCE:
            continue
        ids = _client_opener_ids(row, has_client_opener, agent_ids)
        has_client_opener = True
        found.append(Opener(row.ordinal, row.kind, row.message_id, ids))
    return found


class _Pairing:
    """The running state of one ``pair_openers`` pass: the openers still open, those closed, the turn ends that named
    no open opener, and the restart, delivery and refusal inputs the rows are applied against."""

    def __init__(
        self,
        openers: Mapping[int, Opener],
        pending: dict[int, int],
        delivered: dict[int, int],
        refused: frozenset[int],
        opener_generations: Mapping[int, int] | None = None,
    ) -> None:
        self.openers = openers
        self.pending = pending
        self.delivered = delivered
        self.refused = refused
        self.opener_generations = opener_generations or {}
        self.found: list[Opener] = []
        self.closed: list[Closed] = []
        self.unmatched: list[int] = []

    def close(self, gone: Iterable[Opener], ordinal: int, reason: CloseReason) -> None:
        gone = list(gone)
        self.closed.extend(Closed(opener, ordinal, reason) for opener in gone)
        self.found[:] = [opener for opener in self.found if opener not in gone]

    def settle(self, upto: float) -> None:
        for opener in [o for o in self.found if o.ordinal in self.pending and self.pending[o.ordinal] <= upto]:
            self.close([opener], self.pending[opener.ordinal], CloseReason.LOST)

    def _settle_generation_advance(self, row: _OpenerRuleRow) -> None:
        row_gen = getattr(row, "generation", None)
        if row_gen is None or row_gen < _FIRST_HOST_GENERATION:
            return
        stale = [
            opener
            for opener in self.found
            if OPENER_SPECS[opener.kind].close_on_generation_advance
            and (opener_gen := self.opener_generations.get(opener.ordinal)) is not None
            and row_gen > opener_gen
        ]
        if stale:
            self.close(stale, row.ordinal, CloseReason.LOST)

    def supersede(self, ended: Opener, ordinal: int) -> None:
        upto = self.delivered.get(ended.ordinal)
        if upto is not None:
            before = [o for o in self.found if o.ordinal in self.delivered and self.delivered[o.ordinal] < upto]
            self.close(before, ordinal, CloseReason.SUPERSEDED)

    def _open(self, row: _OpenerRuleRow) -> None:
        if row.ordinal in self.refused:
            self.closed.append(Closed(self.openers[row.ordinal], row.ordinal, CloseReason.REFUSED))
        else:
            self.found.append(self.openers[row.ordinal])

    def _turn_end(self, row: _OpenerRuleRow) -> None:
        if row.input_message_id is None:
            client_open = [o for o in self.found if OPENER_SPECS[o.kind].origin == "client_outbox"]
            self.close(client_open[:1], row.ordinal, CloseReason.FIFO)
            return
        named = [
            opener
            for opener in self.found
            if OPENER_SPECS[opener.kind].origin == "client_outbox" and row.input_message_id in opener.ids
        ][:1]
        self.close(named, row.ordinal, CloseReason.TURN_END)
        if named:
            self.supersede(named[0], row.ordinal)
        else:
            self.unmatched.append(row.ordinal)

    def _background_turn_end(self, row: _OpenerRuleRow) -> None:
        delivery_id = getattr(row, "delivery_id", None)
        bg_open = [opener for opener in self.found if opener.kind == BACKGROUND_TURN_STARTED]
        if delivery_id:
            named = [opener for opener in bg_open if delivery_id in opener.ids][:1]
            if named:
                self.close(named, row.ordinal, CloseReason.TURN_END)
                return
        if bg_open:
            self.close(bg_open[:1], row.ordinal, CloseReason.FIFO)
        else:
            self.unmatched.append(row.ordinal)

    def step(self, row: _OpenerRuleRow) -> None:
        self.settle(row.ordinal)
        self._settle_generation_advance(row)
        if row.ordinal in self.openers:
            self._open(row)
        elif row.kind == SESSION_STOPPED:
            self.close(self.found, row.ordinal, CloseReason.STOPPED)
        elif row.kind == TURN_END:
            self._turn_end(row)
        elif row.kind == BACKGROUND_TURN_ENDED:
            self._background_turn_end(row)
        elif row.kind == MESSAGE_REFUSED and row.message_id is not None:
            gone = [opener for opener in self.found if row.message_id in opener.ids]
            self.close(gone, row.ordinal, CloseReason.REFUSED)


def pair_openers(
    rows: Iterable[_OpenerRuleRow],
    agent_ids: Collection[str] = (),
    closes: Mapping[int, int] | None = None,
    *,
    delivery: Mapping[int, int] | None = None,
    refused: Collection[int] = (),
) -> Pairing:
    """Pair the openers among ``rows`` (``OPENER_RULE_KINDS`` rows of one session, in ordinal order) with what closed
    them (the module's rule). Pure.

    ``agent_ids`` are the session's ``session.agent`` outbox message ids (``openers_of``). ``closes`` maps an
    opener's ordinal to the ordinal at which a closing point outside ``rows`` closes it (a host restart that did not
    send it again); it closes before the row at that ordinal is applied. ``delivery`` maps an opener's ordinal to the
    outbox ordinal of its delivery row: a turn end naming opener k closes, as ``SUPERSEDED`` at the turn end, every
    open opener delivered before k. ``refused`` lists the openers whose rows were refused at delivery: each closes as
    ``REFUSED`` at its own ordinal.
    """
    rows = list(rows)
    opener_generations = {
        row.ordinal: row.generation
        for row in rows
        if isinstance(getattr(row, "generation", None), int) and row.generation >= _FIRST_HOST_GENERATION
    }
    state = _Pairing(
        {opener.ordinal: opener for opener in openers_of(rows, agent_ids)},
        dict(closes or {}),
        dict(delivery or {}),
        frozenset(refused),
        opener_generations,
    )
    for row in rows:
        state.step(row)
    state.settle(float("inf"))
    state.closed.sort(key=lambda item: item.opener.ordinal)
    return Pairing(tuple(state.found), tuple(state.closed), tuple(state.unmatched))


def fold_openers(
    rows: Iterable[_OpenerRuleRow],
    closes: Mapping[int, int] | None = None,
    agent_ids: Collection[str] = (),
    *,
    delivery: Mapping[int, int] | None = None,
    refused: Collection[int] = (),
) -> list[Opener]:
    """The openers still open after ``rows``, in order (``pair_openers``)."""
    return list(pair_openers(rows, agent_ids, closes, delivery=delivery, refused=refused).open)


def read_pairing(db: Session, session_id: str) -> Pairing:
    """The session's pairing (``pair_openers``), read in the caller's transaction ``db``; logs each turn end that
    named no open opener, and each input the session's newest turn end superseded.

    One query of the rule rows and one of the session's ``session.agent`` outbox rows and the outbox rows of the
    openers' ids (with their state, ordinal and covering generation). The outbox rows give each opener its delivery
    ordinal, its refusal at delivery, or its restart candidacy (the module's restart rule). A candidate whose own turn
    end or refusal closes it before any restart could (``_unsettled``) is dropped. Only when a candidate remains: one
    statement for the first host event of every generation after the lowest one a candidate waits beyond
    (``first_host_ordinals_seek``). So 2 statements, 3 with a candidate, whatever the number of openers or generations.
    """
    payload = _E.payload
    statement = (
        select(
            _E.ordinal,
            _E.kind,
            _E.source,
            _E.generation,
            payload["message_id"].astext.label("message_id"),
            payload["input_message_id"].astext.label("input_message_id"),
            payload["approval_id"].astext.label("approval_id"),
            payload["delivery_id"].astext.label("delivery_id"),
        )
        .where(_E.session_id == session_id, _E.kind.in_(sorted(OPENER_RULE_KINDS)))
        .order_by(_E.ordinal)
    )
    rows = db.exec(statement).all()
    all_openers = openers_of(rows)
    named = {
        message_id: opener.ordinal
        for opener in all_openers
        if OPENER_SPECS[opener.kind].origin == "client_outbox"
        for message_id in opener.ids
    }
    outbox = db.exec(
        select(_M.message_id, _M.kind, _M.state, _M.ordinal, _M.covered_generation).where(
            _M.session_id == session_id, or_(_M.kind == AGENT_KIND, _M.message_id.in_(sorted(named)))
        )
    ).all()
    agent_ids = {row.message_id for row in outbox if row.kind == AGENT_KIND}
    first = next(
        (opener for opener in openers_of(rows, agent_ids) if OPENER_SPECS[opener.kind].origin == "client_outbox"),
        None,
    )
    if first is not None:
        named.update(dict.fromkeys(first.ids, first.ordinal))
    by_opener: dict[int, list[_OutboxRow]] = {}
    for row in outbox:
        if row.message_id in named:
            by_opener.setdefault(named[row.message_id], []).append(row)
    delivery, refused, candidates = _classify(by_opener)
    generations = {row.ordinal: row.generation for row in rows}
    for opener in all_openers:
        if OPENER_SPECS[opener.kind].close_on_generation_advance:
            gen = generations.get(opener.ordinal)
            if gen is not None and gen >= _FIRST_HOST_GENERATION:
                candidates[opener.ordinal] = [gen]
    if candidates:
        candidates = _unsettled(rows, agent_ids, candidates, delivery=delivery, refused=refused)
    closes = _restart_closes(db, session_id, candidates) if candidates else {}
    pairing = pair_openers(rows, agent_ids, closes, delivery=delivery, refused=refused)
    for ordinal in pairing.unmatched:
        logger.info(f"CodeMinions session {session_id} turn end at ordinal {ordinal} names no open input")
    _log_supersedes(session_id, rows, pairing)
    return pairing


def open_openers(db: Session, session_id: str) -> list[Opener]:
    """The session's open openers, in order (``read_pairing``), read in the caller's transaction ``db``."""
    return list(read_pairing(db, session_id).open)


class _OutboxRow(Protocol):
    message_id: str
    state: str
    ordinal: int
    covered_generation: int | None


# A restart candidate's after-generations: per outbox row, the generation after which the first restart did not send
# it again (``covered_generation`` for a covered row); None for a lost row (the generation current at the opener).
_Afters = list[int | None]
_NOT_RESENT = frozenset({OutboxState.LOST, OutboxState.REFUSED, OutboxState.COVERED})
_UNDELIVERED = frozenset({OutboxState.LOST, OutboxState.REFUSED})
_DELIVERED = frozenset({OutboxState.ACCEPTED, OutboxState.COVERED})  # the host accepted it
_FIRST_HOST_GENERATION = 1


def _classify(by_opener: Mapping[int, Sequence[_OutboxRow]]) -> tuple[dict[int, int], set[int], dict[int, _Afters]]:
    """Per opener with outbox rows: its delivery ordinal (its newest row the host accepted, ``accepted`` or
    ``covered``: never a lost or refused row, nor a ``pending`` one not sent yet), whether it was
    refused at delivery (every row lost or refused, at least one refused), and its restart candidacy (no row will be
    sent again: each is lost, refused or covered). A refused row adds no after-generation."""
    delivery: dict[int, int] = {}
    refused: set[int] = set()
    candidates: dict[int, _Afters] = {}
    for ordinal, rows in by_opener.items():
        states = [OutboxState(row.state) for row in rows]
        delivered = [row.ordinal for row, state in zip(rows, states, strict=True) if state in _DELIVERED]
        if delivered:
            delivery[ordinal] = max(delivered)
        if all(state in _UNDELIVERED for state in states) and OutboxState.REFUSED in states:
            refused.add(ordinal)
        elif all(state in _NOT_RESENT for state in states):
            candidates[ordinal] = [
                row.covered_generation if state == OutboxState.COVERED else None
                for row, state in zip(rows, states, strict=True)
                if state != OutboxState.REFUSED
            ]
    return delivery, refused, candidates


class _GenerationRow(_OpenerRuleRow, Protocol):
    generation: int


def _unsettled(
    rows: Sequence[_GenerationRow],
    agent_ids: Collection[str],
    candidates: Mapping[int, _Afters],
    *,
    delivery: Mapping[int, int],
    refused: Collection[int],
) -> dict[int, _Afters]:
    """The restart candidates a host restart can still close: one pure fold with no restart closes, and every
    candidate that fold settles in place (``_settled_in_place``) is dropped. Its own close comes before the first
    restart after its lowest after-generation, so the restart close would never apply to it. Only candidates closed
    by their own id are checked, and the lost-row bounds of those with a lost row come from one pass over ``rows``
    (``_lost_bounds``), so ``rows`` is read a fixed number of times however many candidates there are."""
    generations = {row.ordinal: row.generation for row in rows}
    plain = pair_openers(rows, agent_ids, {}, delivery=delivery, refused=refused)
    own = [item for item in plain.closed if item.opener.ordinal in candidates and item.reason in _OWN_CLOSES]
    lost = {item.opener.ordinal for item in own if None in candidates[item.opener.ordinal]}
    bounds = _lost_bounds(rows, lost) if lost else {}
    settled = {
        item.opener.ordinal
        for item in own
        if _settled_in_place(
            item,
            generations[item.ordinal],
            _lowest_after(candidates[item.opener.ordinal], bounds.get(item.opener.ordinal)),
        )
    }
    return {opener: afters for opener, afters in candidates.items() if opener not in settled}


_OWN_CLOSES = (CloseReason.TURN_END, CloseReason.REFUSED)  # an opener's close by its own id


def _settled_in_place(closed: Closed, generation: int, lowest_after: int) -> bool:
    """Whether a candidate's close in the no-restart fold stands whatever a restart does: it closed by its own id (its
    named turn end, or a ``message.refused`` naming it) at a row of a generation no later than its lowest
    after-generation. Every other close reason keeps the candidate."""
    return closed.reason in _OWN_CLOSES and generation <= lowest_after


def _lost_bounds(rows: Iterable[_GenerationRow], openers: Collection[int]) -> dict[int, int]:
    """Per opener in ``openers``, the generation a lost row of it is bounded by: the generation of the newest host
    rule row before the opener, else the first host generation. One pass over the ordinal-ordered ``rows`` with a
    running max, taken before each opener's own row. That bound is never above the generation ``_restart_closes``
    takes as current at the opener, so it never drops more than it should."""
    bounds: dict[int, int] = {}
    newest = _FIRST_HOST_GENERATION
    for row in rows:
        if row.ordinal in openers:
            bounds[row.ordinal] = newest
        if row.generation >= _FIRST_HOST_GENERATION:
            newest = max(newest, row.generation)
    return bounds


def _lowest_after(afters: _Afters, lost_at: int | None) -> int:
    """The lowest after-generation of a candidate: ``covered_generation`` for a covered row, ``lost_at`` (its
    ``_lost_bounds`` entry) for a lost row."""
    return min(lost_at if after is None else after for after in afters)


def first_host_ordinals_seek(session_id: str, lowest: int) -> Select:
    """One statement: (generation, ordinal of its first host event) for every generation after ``lowest`` up to the
    session's newest host generation, in generation order. A ``generate_series`` over the generations, each joined
    laterally to a ``seq``-ordered ``LIMIT 1`` seek on the unique (session, origin, generation, seq) index: one index
    probe per generation, never a read of every host event in range (``DISTINCT ON`` or a grouped ``min`` would)."""
    newest = (
        select(func.max(_E.generation))
        .where(_E.session_id == session_id, _E.origin == EventOrigin.HOST)
        .scalar_subquery()
    )
    generations = func.generate_series(lowest + 1, newest).table_valued("generation").render_derived(name="g")
    first = (
        select(_E.ordinal)
        .where(
            _E.session_id == session_id,
            _E.origin == EventOrigin.HOST,
            _E.generation == generations.c.generation,
        )
        .order_by(_E.seq)
        .limit(1)
        .lateral("first")
    )
    return (
        select(generations.c.generation, first.c.ordinal)
        .select_from(generations)
        .join(first, true())
        .order_by(generations.c.generation)
    )


def _first_host_ordinals(db: Session, session_id: str, lowest: int) -> list[tuple[int, int]]:
    """``first_host_ordinals_seek`` read in ``db``: (generation, its first host ordinal), by generation."""
    return [(row.generation, row.ordinal) for row in db.exec(first_host_ordinals_seek(session_id, lowest))]


def _restart_closes(db: Session, session_id: str, candidates: Mapping[int, _Afters]) -> dict[int, int]:
    """Where each restart candidate closes: the first host event of the first generation after each of its rows'
    after-generations, the latest of them; a candidate with a row no later generation follows stays open."""
    afters = [after for rows in candidates.values() for after in rows]
    if not afters:
        return {}
    lowest = 0 if None in afters else min(after for after in afters if after is not None)
    starts = _first_host_ordinals(db, session_id, lowest)  # (generation, its first host ordinal), by generation
    closes: dict[int, int] = {}
    for opener, rows in candidates.items():
        # An opener before every host event ran on the first host generation, whose own first event is no restart.
        current = max((g for g, ordinal in starts if ordinal < opener), default=_FIRST_HOST_GENERATION)
        points = [_first_after(starts, current if after is None else after) for after in rows]
        if points and None not in points:
            closes[opener] = max(points)
    return closes


def _first_after(starts: Sequence[tuple[int, int]], generation: int) -> int | None:
    return next((ordinal for g, ordinal in starts if g > generation), None)


def _log_supersedes(session_id: str, rows: Sequence[_OpenerRuleRow], pairing: Pairing) -> None:
    """Log the inputs the session's newest turn end superseded (ids and ordinals only), so each is logged with the
    turn end that decided it and not again after a later one."""
    newest = next((row for row in reversed(rows) if row.kind == TURN_END), None)
    if newest is None:
        return
    for item in pairing.closed:
        if item.reason == CloseReason.SUPERSEDED and item.ordinal == newest.ordinal:
            superseded = item.opener.message_id or min(item.opener.ids, default=None)
            logger.info(
                f"CodeMinions session {session_id} input {superseded} at ordinal {item.opener.ordinal} superseded by "
                f"the turn end naming {newest.input_message_id} at ordinal {newest.ordinal}"
            )
