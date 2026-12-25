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

"""Exactly-once storage of CodeMinions channel events and the channel position (spec Components 7, AC8, AC9).

A session has one position row naming its current generation. Every write is guarded on that generation, so a
writer that still holds an older generation changes nothing and gets ``STALE``. Host events are inserted with
on-conflict-do-nothing on (session, origin, generation, seq), so a re-sent or overlapping batch keeps one row per seq,
and ``stored_seq``/``acked_seq`` only move forward. Every inserted row takes its ``ordinal`` from the session's counter
row, upserted in the inserting transaction; its row lock orders a session's writers by commit. Each call is one short
sync transaction from ``get_session()``, except ``insert_gateway_event_in``, which writes in its caller's transaction.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from enum import StrEnum
from typing import Any, NamedTuple
from uuid import uuid4

from sqlalchemy import Engine, and_, exists, func, insert, literal_column, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql.functions import Function
from sqlmodel import Session

from codemie.clients.postgres import get_session
from codemie.configs import logger
from codemie.repository import codeminions_agent_contexts
from codemie.repository.codeminions_background_ingest import (
    BG_STATE_AFFECTING_KINDS as _BG_STATE_AFFECTING_KINDS,
    FENCED_KINDS as _FENCED_KINDS,
    apply_background_task_events as _apply_background_task_events,
    filter_background_rows as _filter_background_rows,
    insert_rows_with_delivery_fallback as _insert_rows_with_delivery_fallback,
    is_background_delivery_conflict as _is_background_delivery_conflict,
)
from codemie.repository.codeminions_quota_repository import saved_session_ids
from codemie.repository.codeminions_turn_boundaries import (
    TURN_BOUNDARY_KINDS,
    TURN_END,
    Boundary,
    Opener,
    Pairing,
    boundaries,
    open_openers,
    read_pairing,
    rotate_turns,
)
from codemie.rest_api.models.codeminions import (
    SESSION_EVENT_TOOL_CALL_SQL,
    SESSION_EVENT_TURN_KINDS_SQL,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    EventOrigin,
    utcnow,
)
from codemie.service.codeminions.channel.outbox import BUSY_CODE, REFUSED_KIND
from codemie.service.codeminions.event_kinds import (
    BACKGROUND_TASK_ENDED,
    BACKGROUND_TASK_EVENT,
    BACKGROUND_TASK_STARTED,
)
from codemie.service.codeminions.sessions.user_kinds import (
    LLM_REFUSED,
    REFUSAL_WINDOW_CLOSERS,
    SETUP_DONE,
    SETUP_PHASE,
    VISIBLE_KINDS,
    AgentContext,
)
from codemie.service.feed_wake import mark, session_key

_P = CodeMinionsChannelPosition
_E = CodeMinionsSessionEvent
_C = CodeMinionsEventCounter
_S = CodeMinionsSession
_EVENT_KEY = ["session_id", "origin", "generation", "seq"]
_FIRST_GENERATION = 1
_CHECKPOINT_DONE = "checkpoint.done"
_TURN_ENDS_KEY = "codeminions_turn_ends"
_MARKER_PAYLOAD_KEYS = ("reason", "message_id", "input_message_id", "approval_id", "delivery_id")


def _mark_wake(db: Session, session_id: str) -> None:
    """Mark ``session:<session_id>`` on the real session: the session got an event row, for the post-commit wake."""
    mark(db, session_key(session_id))


def _mark_turn_ends(db: Session, session_id: str, ended: Sequence[Boundary]) -> None:
    """Remember on the real session the turn boundaries ``session_id`` just inserted, for the post-commit turn-end
    step. A re-sent boundary is not inserted, so a boundary is marked by exactly one commit."""
    if ended:
        db.info.setdefault(_TURN_ENDS_KEY, {}).setdefault(session_id, []).extend(ended)


def take_turn_ends(session: Session) -> dict[str, list[Boundary]]:
    """Pop and return the boundaries marked on ``session`` since the last call, by session id (empty when none)."""
    return session.info.pop(_TURN_ENDS_KEY, {})


class StoreResult(StrEnum):
    STORED = "stored"
    STALE = "stale"
    GAP = "gap"  # the batch starts above stored_seq + 1 and would leave a hole below it


def _is_postgres(db: Session) -> bool:
    return db.get_bind().dialect.name == "postgresql"


def _insert(db: Session, table):
    """INSERT supporting ON CONFLICT DO NOTHING on PostgreSQL (production) and sqlite (tests)."""
    return (postgresql.insert if _is_postgres(db) else sqlite.insert)(table)


def _greatest(db: Session, *args: Any) -> Function:
    return func.greatest(*args) if _is_postgres(db) else func.max(*args)


def _least(db: Session, *args: Any) -> Function:
    return func.least(*args) if _is_postgres(db) else func.min(*args)


def _allocate(db: Session, session_id: str, ordinals: int, gateway_seq: bool) -> tuple[int, int | None]:
    """Take ``ordinals`` consecutive ordinals (and, with ``gateway_seq``, the next gateway seq) of a session.

    One upsert of the session's counter row in the caller's transaction; the row stays locked until it ends.
    Returns the first ordinal taken and the gateway seq taken (None without ``gateway_seq``); both start at 1.
    """
    seqs = 1 if gateway_seq else 0
    counter = _C.__table__
    statement = (
        _insert(db, counter)
        .values(session_id=session_id, next_ordinal=1 + ordinals, next_gateway_seq=1 + seqs)
        .on_conflict_do_update(
            index_elements=["session_id"],
            set_={
                "next_ordinal": counter.c.next_ordinal + ordinals,
                "next_gateway_seq": counter.c.next_gateway_seq + seqs,
            },
        )
        .returning(counter.c.next_ordinal, counter.c.next_gateway_seq)
    )
    next_ordinal, next_gateway_seq = db.exec(statement).one()
    return next_ordinal - ordinals, (next_gateway_seq - 1 if gateway_seq else None)


def _event_row(  # noqa: PLR0913  # the row's key plus the event and when it was stored
    session_id: str, origin: str, generation: int, ordinal: int, event: dict[str, Any], stored_at: datetime
) -> dict[str, Any]:
    return {
        "id": str(uuid4()),
        "session_id": session_id,
        "origin": origin,
        "generation": generation,
        "seq": event["seq"],
        "ordinal": ordinal,
        "time": event["time"],
        "kind": event["kind"],
        "source": event["source"],
        "payload": event["payload"],
        "stored_at": stored_at,
    }


def _warn_unpaired_turn_ends(session_id: str, rows: list[dict[str, Any]], inserted: Sequence[Any]) -> None:
    """Warn once per just inserted ``agent.turn_end`` that names no input (an old host's): the pairing closes the
    oldest open opener for it (``codeminions_turn_boundaries``). A re-sent row is not inserted and warns nothing."""
    payloads = {row["ordinal"]: row["payload"] for row in rows}
    for row in inserted:
        if row.kind == TURN_END and not (payloads.get(row.ordinal) or {}).get("input_message_id"):
            logger.warning(
                f"CodeMinions session {session_id} turn end at ordinal {row.ordinal} has no input_message_id; "
                "it closes the oldest open input"
            )


class EventMarker(NamedTuple):
    """One event's position and the few fields the history read and the turn pairing need, with no payload: the
    payload's string ``reason`` (an ``llm.refused``'s), ``message_id`` (an input's or a refusal's outbox message),
    ``input_message_id`` (the input a turn end served), ``approval_id`` (a decided approval's) and ``delivery_id``
    (a background turn's)."""

    session_id: str
    ordinal: int
    kind: str
    turn_id: str | None
    reason: str | None
    message_id: str | None = None
    input_message_id: str | None = None
    approval_id: str | None = None
    delivery_id: str | None = None


class CodeMinionsEventRepository:
    """Guarded writes of channel events and the channel position. Stateless."""

    def __init__(self, engine: Engine | None = None) -> None:
        # None means the application engine (``get_session`` default); tests pass their own.
        self._engine = engine

    @contextmanager
    def unit_of_work(self) -> Iterator[Session]:
        """A session on this repository's engine, for a caller that runs ``*_in`` writes and commits them itself."""
        with get_session(self._engine) as db:
            yield db

    def insert_gateway_event_in(  # noqa: PLR0913  # collaborators injected explicitly
        self, db: Session, session_id: str, kind: str, payload: dict[str, Any], time: str, source: str = "gateway"
    ) -> CodeMinionsSessionEvent:
        """Insert one backend event of ``session_id`` in the caller's transaction ``db``; does not commit.

        Takes the session's next gateway seq and an ordinal from its counter row (both start at 1, the seq is
        gap-free per session) and inserts the row with origin ``gateway``, ``source`` (default ``gateway``) and
        generation 0, with a plain INSERT: the counter makes the key unique, so a conflict is a bug, not a re-send.
        The counter row stays locked until the caller's transaction ends. Returns the row as stored.
        """
        ordinal, seq = _allocate(db, session_id, 1, gateway_seq=True)
        event = {"seq": seq, "time": time, "kind": kind, "source": source, "payload": payload}
        row = _event_row(session_id, EventOrigin.GATEWAY, 0, ordinal, event, utcnow())
        db.exec(insert(_E.__table__).values(row))
        _mark_wake(db, session_id)
        return _E(**row)

    def lock_counter_in(self, db: Session, session_id: str) -> None:
        """Take the session's event counter row lock in the caller's transaction ``db`` (creating the row when the
        session has no event yet) without taking an ordinal or a seq; does not commit. Every append on the session
        waits for the caller's unit of work from here on, so what the caller reads next no append can change."""
        _allocate(db, session_id, 0, gateway_seq=False)

    def gateway_refusal_in_turn(  # noqa: PLR0913  # the window's two bounds are optional and the session is the caller's choice
        self,
        session_id: str,
        reason: str,
        before_ordinal: int | None = None,
        since: datetime | None = None,
        *,
        db: Session | None = None,
    ) -> bool:
        """True when a gateway ``llm.refused`` event with payload ``reason`` sits in the open refusal window.

        The window starts after the newest ``REFUSAL_WINDOW_CLOSERS`` row below ``before_ordinal`` (the start of the
        session when there is none) and ends below ``before_ordinal`` (no end when ``None``). ``since`` (naive UTC,
        like ``stored_at``) drops refusals stored earlier. A refusal of any other source does not count. One
        statement; reads in the caller's ``db`` when given, otherwise in its own session.
        """
        closers = select(func.max(_E.ordinal)).where(_E.session_id == session_id, _E.kind.in_(REFUSAL_WINDOW_CLOSERS))
        if before_ordinal is not None:
            closers = closers.where(_E.ordinal < before_ordinal)
        conditions = [
            _E.session_id == session_id,
            _E.kind == LLM_REFUSED,
            _E.source == "gateway",
            _E.payload["reason"].astext == reason,
            _E.ordinal > func.coalesce(closers.scalar_subquery(), 0),
        ]
        if before_ordinal is not None:
            conditions.append(_E.ordinal < before_ordinal)
        if since is not None:
            conditions.append(_E.stored_at >= since)
        statement = select(exists().where(*conditions))
        if db is not None:
            return bool(db.exec(statement).scalar())
        with get_session(self._engine) as own:
            return bool(own.exec(statement).scalar())

    def position(self, session_id: str) -> CodeMinionsChannelPosition | None:
        with get_session(self._engine) as db:
            return db.get(_P, session_id)

    def events_between(
        self, session_id: str, generation: int, after_seq: int, upto_seq: int
    ) -> list[CodeMinionsSessionEvent]:
        """The stored host events of ``generation`` with ``after_seq`` < seq <= ``upto_seq``, in seq order."""
        statement = (
            select(_E)
            .where(
                _E.session_id == session_id,
                _E.origin == EventOrigin.HOST,
                _E.generation == generation,
                _E.seq > after_seq,
                _E.seq <= upto_seq,
            )
            .order_by(_E.seq)
        )
        with get_session(self._engine) as db:
            return list(db.exec(statement).scalars().all())

    def page_after(self, session_id: str, after_ordinal: int, limit: int) -> list[CodeMinionsSessionEvent]:
        """Up to ``limit`` stored events of both origins in ordinal order, strictly after ``after_ordinal`` (0: all)."""
        statement = (
            select(_E).where(_E.session_id == session_id, _E.ordinal > after_ordinal).order_by(_E.ordinal).limit(limit)
        )
        with get_session(self._engine) as db:
            return list(db.exec(statement).scalars().all())

    def scan_visible(
        self, session_id: str, after: int, limit: int, scan_max: int
    ) -> tuple[list[CodeMinionsSessionEvent], int]:
        """Up to ``limit`` events of a user-visible kind (``VISIBLE_KINDS``) in ordinal order after ordinal ``after``,
        reading at most ``scan_max`` rows, and the ordinal to continue from.

        Only (ordinal, kind) is read to filter; the full rows are loaded for the kept ordinals alone. The scan stops
        at ``limit`` visible rows (the continuation is the last returned ordinal), at the end, or after ``scan_max``
        rows scanned (the continuation is the last ordinal read, so a long hidden run costs one bounded read per
        call). With nothing read the continuation is ``after``.
        """
        scan = (
            select(_E.ordinal, _E.kind)
            .where(_E.session_id == session_id, _E.ordinal > after)
            .order_by(_E.ordinal)
            .limit(scan_max)
        )
        with get_session(self._engine) as db:
            kept: list[int] = []
            last_scanned = after
            for ordinal, kind in db.exec(scan).all():
                last_scanned = ordinal
                if kind in VISIBLE_KINDS:
                    kept.append(ordinal)
                    if len(kept) >= limit:
                        break
            if not kept:
                return [], last_scanned
            rows = db.exec(select(_E).where(_E.session_id == session_id, _E.ordinal.in_(kept)).order_by(_E.ordinal))
            return list(rows.scalars().all()), last_scanned

    def visible_between(
        self, session_ids: Collection[str], after: int, upto: int | None
    ) -> list[CodeMinionsSessionEvent]:
        """Every event of a user-visible kind of ``session_ids`` with ``after`` < ordinal (<= ``upto`` when set), in
        (session, ordinal) order: one query for a whole history page."""
        if not session_ids:
            return []
        conditions = [_E.session_id.in_(list(session_ids)), _E.ordinal > after, _E.kind.in_(sorted(VISIBLE_KINDS))]
        if upto is not None:
            conditions.append(_E.ordinal <= upto)
        with get_session(self._engine) as db:
            return list(db.exec(select(_E).where(*conditions).order_by(_E.session_id, _E.ordinal)).scalars().all())

    def markers(self, session_ids: Collection[str], kinds: Collection[str]) -> list[EventMarker]:
        """``EventMarker`` of every event of ``kinds`` of ``session_ids`` in (session, ordinal) order. One query and
        no payload beyond the marker's four payload fields."""
        if not session_ids or not kinds:
            return []
        fields = [literal_column(f"payload->>'{key}'") for key in _MARKER_PAYLOAD_KEYS]
        statement = (
            select(_E.session_id, _E.ordinal, _E.kind, _E.turn_id, *fields)
            .where(_E.session_id.in_(list(session_ids)), _E.kind.in_(sorted(kinds)))
            .order_by(_E.session_id, _E.ordinal)
        )
        with get_session(self._engine) as db:
            return [EventMarker(*row) for row in db.exec(statement).all()]

    def pairings(self, session_ids: Collection[str]) -> dict[str, Pairing]:
        """Each session's turn pairing (``codeminions_turn_boundaries.read_pairing``), read in one transaction."""
        with get_session(self._engine) as db:
            return {session_id: read_pairing(db, session_id) for session_id in session_ids}

    def open_openers(self, session_id: str) -> list[Opener]:
        """The session's open turn openers, in order (``codeminions_turn_boundaries.open_openers``)."""
        with get_session(self._engine) as db:
            return open_openers(db, session_id)

    def visible_tail(self, session_id: str, before_ordinal: int, limit: int) -> list[CodeMinionsSessionEvent]:
        """The last ``limit`` events of a user-visible kind before ``before_ordinal``, in ordinal order (one query)."""
        statement = (
            select(_E)
            .where(_E.session_id == session_id, _E.ordinal < before_ordinal, _E.kind.in_(sorted(VISIBLE_KINDS)))
            .order_by(_E.ordinal.desc())
            .limit(limit)
        )
        with get_session(self._engine) as db:
            rows = list(db.exec(statement).scalars().all())
        rows.reverse()
        return rows

    def count_kinds_before(self, session_id: str, before_ordinal: int, kinds: tuple[str, ...]) -> dict[str, int]:
        """Per kind in ``kinds``, the number of the session's events with ordinal < ``before_ordinal``, in one grouped
        query; a kind with none maps to 0."""
        statement = (
            select(_E.kind, func.count())
            .where(_E.session_id == session_id, _E.ordinal < before_ordinal, _E.kind.in_(kinds))
            .group_by(_E.kind)
        )
        with get_session(self._engine) as db:
            found = dict(db.exec(statement).all())
        return {kind: found.get(kind, 0) for kind in kinds}

    def latest_setup_event(self, session_id: str, before_ordinal: int) -> tuple[str, Any] | None:
        """``(kind, payload)`` of the session's newest ``setup.phase`` or ``setup.done`` event with ordinal <
        ``before_ordinal``, or None: it says which setup step a page that starts there begins inside."""
        statement = (
            select(_E.kind, _E.payload)
            .where(_E.session_id == session_id, _E.ordinal < before_ordinal, _E.kind.in_((SETUP_PHASE, SETUP_DONE)))
            .order_by(_E.ordinal.desc())
            .limit(1)
        )
        with get_session(self._engine) as db:
            row = db.exec(statement).first()
        return None if row is None else (row[0], row[1])

    def tool_call_ordinals(self, session_id: str, tool_call_ids: Collection[str]) -> dict[str, int]:
        """The lowest ordinal of the session's ``agent.update`` ``tool_call`` event per id in ``tool_call_ids`` that has
        one. Groups on the tool-call index expression with the index predicate, so Postgres reads that index; a
        non-string ``toolCallId`` is never matched."""
        if not tool_call_ids:
            return {}
        tool_call_id = literal_column("(payload->'update'->>'toolCallId')")
        statement = (
            select(tool_call_id, func.min(_E.ordinal))
            .where(
                _E.session_id == session_id,
                literal_column(SESSION_EVENT_TOOL_CALL_SQL),
                func.jsonb_typeof(literal_column("(payload->'update'->'toolCallId')")) == "string",
                tool_call_id.in_(list(tool_call_ids)),
            )
            .group_by(tool_call_id)
        )
        with get_session(self._engine) as db:
            return dict(db.exec(statement).all())

    def finished_turns(self, session_id: str) -> list[Boundary]:
        """The session's turn boundaries in ordinal order (``boundaries``: an ``agent.turn_end`` or a stop stamped
        with a turn id); its length is the number of finished turns. Reads the turn-kinds partial index only."""
        statement = (
            select(_E.ordinal, _E.kind, _E.turn_id)
            .where(_E.session_id == session_id, literal_column(SESSION_EVENT_TURN_KINDS_SQL))
            .order_by(_E.ordinal)
        )
        with get_session(self._engine) as db:
            return boundaries(db.exec(statement).all())

    def payload_text(self, session_id: str, ordinal: int, key: str) -> str | None:
        """The text of ``key`` in the payload of the session's event at ``ordinal``; None for a missing event or key,
        or a value that is not a non-empty string (one row by the (session, ordinal) key)."""
        statement = select(_E.payload).where(_E.session_id == session_id, _E.ordinal == ordinal)
        with get_session(self._engine) as db:
            payload = db.exec(statement).scalars().first()
        value = payload.get(key) if isinstance(payload, dict) else None
        return value if isinstance(value, str) and value else None

    def turn_start_ordinal(self, session_id: str, turn_index: int) -> int | None:
        """The first ordinal of turn ``turn_index`` (0-based): one past the ordinal of the previous turn boundary
        (``finished_turns``; turn 0 starts at 1; turn N, N = finished turns, is the open one). None when fewer than
        ``turn_index`` turns finished."""
        if turn_index <= 0:
            return 1
        turns = self.finished_turns(session_id)
        return turns[turn_index - 1].ordinal + 1 if len(turns) >= turn_index else None

    def last_ordinals(self, session_ids: list[str]) -> dict[str, int]:
        """The newest ordinal of any kind per session, in one grouped query; a session with no event is absent."""
        if not session_ids:
            return {}
        statement = (
            select(_E.session_id, func.max(_E.ordinal)).where(_E.session_id.in_(session_ids)).group_by(_E.session_id)
        )
        with get_session(self._engine) as db:
            return dict(db.exec(statement).all())

    def latest_of_kinds(
        self,
        session_ids: list[str],
        kinds: tuple[str, ...],
        skip: Callable[[CodeMinionsSessionEvent], bool] | None = None,
    ) -> dict[str, CodeMinionsSessionEvent]:
        """Per session, its newest event (by ordinal) whose kind is one of ``kinds`` and that ``skip`` does not
        reject, in one grouped query per round (a round repeats only for sessions whose newest row was skipped); a
        session with none is absent."""
        found: dict[str, CodeMinionsSessionEvent] = {}
        below: dict[str, int] = {}
        pending = list(session_ids)
        while pending:
            rows = self._newest_rows(pending, kinds, below)
            pending = []
            for session_id, row in rows.items():
                if skip is not None and skip(row):
                    below[session_id] = row.ordinal
                    pending.append(session_id)
                else:
                    found[session_id] = row
        return found

    def _newest_rows(
        self, session_ids: list[str], kinds: tuple[str, ...], below: dict[str, int]
    ) -> dict[str, CodeMinionsSessionEvent]:
        """Per session, its newest event of ``kinds`` under the session's ``below`` ordinal bound, one grouped query."""
        bounds = [and_(_E.session_id == sid, _E.ordinal < below[sid]) for sid in session_ids if sid in below]
        unbounded = [sid for sid in session_ids if sid not in below]
        scope = or_(_E.session_id.in_(unbounded), *bounds)
        newest = (
            select(_E.session_id.label("sid"), func.max(_E.ordinal).label("top"))
            .where(scope, _E.kind.in_(kinds))
            .group_by(_E.session_id)
            .subquery()
        )
        statement = select(_E).join(newest, and_(_E.session_id == newest.c.sid, _E.ordinal == newest.c.top))
        with get_session(self._engine) as db:
            return {row.session_id: row for row in db.exec(statement).scalars().all()}

    def agent_contexts(self, session_ids: Collection[str]) -> dict[str, AgentContext]:
        """``codeminions_agent_contexts.agent_contexts_in`` in a session of its own."""
        with get_session(self._engine) as db:
            return codeminions_agent_contexts.agent_contexts_in(db, session_ids)

    def saved_answers(self, session_ids: Collection[str]) -> set[str]:
        """``codeminions_quota_repository.saved_session_ids`` in a session of its own."""
        with get_session(self._engine) as db:
            return saved_session_ids(db, session_ids)

    def newest_checkpoint(
        self, session_id: str, generation: int, upto_seq: int | None = None
    ) -> tuple[int, int] | None:
        """(generation, seq) of the newest stored host ``checkpoint.done`` at or below (``generation``, ``upto_seq``).

        ``upto_seq`` None takes the whole of ``generation``; earlier generations count whole. None when there is none.
        """
        in_generation = _E.generation == generation
        if upto_seq is not None:
            in_generation = and_(in_generation, _E.seq <= upto_seq)
        statement = (
            select(_E.generation, _E.seq)
            .where(
                _E.session_id == session_id,
                _E.origin == EventOrigin.HOST,
                _E.kind == _CHECKPOINT_DONE,
                or_(_E.generation < generation, in_generation),
            )
            .order_by(_E.generation.desc(), _E.seq.desc())
            .limit(1)
        )
        with get_session(self._engine) as db:
            row = db.exec(statement).first()
        return None if row is None else (row[0], row[1])

    def busy_refusal_for(self, session_id: str, message_id: str) -> bool:
        """True when a stored ``message.refused`` event of the session refused ``message_id`` with code ``busy``. The
        match is made in the query, on the payload's message id and error code."""
        statement = (
            select(_E.id)
            .where(
                _E.session_id == session_id,
                _E.kind == REFUSED_KIND,
                _E.payload["message_id"].astext == message_id,
                _E.payload["error"]["code"].astext == BUSY_CODE,
            )
            .limit(1)
        )
        with get_session(self._engine) as db:
            return db.exec(statement).first() is not None

    def open_generation(  # noqa: PLR0913  # the position's new values plus the write that must commit with them
        self,
        session_id: str,
        expected_generation: int,
        stream: str,
        start_seq: int,
        then: Callable[[Session], None] | None = None,
    ) -> bool:
        """Raise the generation from ``expected_generation`` (0: no position yet) and record the new stream.

        ``stored_seq`` and ``acked_seq`` start at ``start_seq``. ``then(db)`` runs in the same transaction after the
        guarded write, so a crash never leaves the new generation committed without it. ``False`` means another writer
        moved the generation first (or created the first row); nothing is changed then and ``then`` does not run.
        """
        values = {
            "stream": stream,
            "stored_seq": start_seq,
            "acked_seq": start_seq,
            "background_overflow_at": None,
            "updated_at": utcnow(),
        }
        with get_session(self._engine) as db:
            if expected_generation == 0:
                statement = (
                    _insert(db, _P.__table__)
                    .values(session_id=session_id, generation=_FIRST_GENERATION, **values)
                    .on_conflict_do_nothing(index_elements=["session_id"])
                )
            else:
                statement = (
                    update(_P)
                    .where(_P.session_id == session_id, _P.generation == expected_generation)
                    .values(generation=expected_generation + 1, **values)
                    .execution_options(synchronize_session=False)
                )
            result = db.exec(statement)
            if result.rowcount != 1:
                return False
            if then is not None:
                then(db)
            db.commit()
        return True

    @staticmethod
    def _lock_session_fence_state(db: Session, session_id: str, need_lock: bool) -> tuple[str | None, bool]:
        """Acquire the session row lock FIRST (global lock order: ``sessions -> channel_positions ->
        background_tasks -> event_counters``) whenever a batch fences events, updates background state, or
        rotates turn IDs."""
        if not need_lock:
            return None, False
        stmt = select(_S.state, _S.revoked).where(_S.id == session_id)
        if _is_postgres(db):
            stmt = stmt.with_for_update()
        session_row = db.exec(stmt).first()
        if session_row is None:
            return None, False
        return session_row[0], bool(session_row[1])

    @staticmethod
    def _insert_event_rows(db: Session, rows: list[dict[str, Any]]) -> list[Any]:
        table = _E.__table__
        insert_stmt = (
            _insert(db, table)
            .values(rows)
            .on_conflict_do_nothing(index_elements=_EVENT_KEY)
            .returning(table.c.ordinal, table.c.kind, table.c.turn_id)
        )
        try:
            with db.begin_nested():
                return list(db.exec(insert_stmt).all())
        except IntegrityError as exc:
            if not _is_background_delivery_conflict(db, exc):
                raise
            return _insert_rows_with_delivery_fallback(db, table, rows)

    def _store_event_batch(
        self,
        db: Session,
        session_id: str,
        generation: int,
        events: list[dict[str, Any]],
        retired: tuple[int, int] | None,
        *,
        session_state: str | None,
        session_revoked: bool,
    ) -> None:
        has_fenced = any(e["kind"] in _FENCED_KINDS for e in events)
        first, _ = _allocate(db, session_id, len(events), gateway_seq=False)
        stored_at = utcnow()
        rows = [
            _event_row(session_id, EventOrigin.HOST, generation, first + i, e, stored_at) for i, e in enumerate(events)
        ]
        if has_fenced:
            rows = _filter_background_rows(db, session_id, generation, rows, session_state, session_revoked)
        inserted = self._insert_event_rows(db, rows)
        if any(row.kind in _BG_STATE_AFFECTING_KINDS for row in inserted):
            inserted_ordinals = {row.ordinal for row in inserted}
            _apply_background_task_events(
                db,
                session_id,
                generation,
                rows,
                inserted_ordinals,
                retired,
                state=session_state,
                revoked=session_revoked,
            )
        _warn_unpaired_turn_ends(session_id, rows, inserted)
        _mark_turn_ends(db, session_id, rotate_turns(db, session_id, first, inserted))
        _mark_wake(db, session_id)

    def store_events(self, session_id: str, generation: int, events: list[dict[str, Any]]) -> StoreResult:
        """Store ``events`` (E3 event dicts) of ``generation``; ``STALE`` when it is no longer current.

        When the batch carries fenced events, background-state events, or turn boundaries, the session row is locked
        FIRST (enforcing the global lock order ``sessions -> channel_positions -> background_tasks ->
        event_counters``). The generation guard (which also raises ``stored_seq`` to the batch's highest seq) runs
        next, then the batch's ordinals are taken from the session's counter; the ``host`` rows go in the same
        transaction. An empty batch runs only the guard. A batch whose lowest seq is above ``stored_seq + 1`` would
        leave a hole below it and stores nothing: ``GAP``. Each inserted turn boundary takes the session's turn id,
        which then rotates (``rotate_turns``); a re-sent boundary is not inserted and rotates nothing.
        """
        need_session_lock = bool(events) and any(
            e["kind"] in _FENCED_KINDS or e["kind"] in _BG_STATE_AFFECTING_KINDS or e["kind"] in TURN_BOUNDARY_KINDS
            for e in events
        )
        with get_session(self._engine) as db:
            session_state, session_revoked = self._lock_session_fence_state(db, session_id, need_session_lock)
            values: dict[str, Any] = {"updated_at": utcnow()}
            conditions = [_P.session_id == session_id, _P.generation == generation]
            if events:
                seqs = [e["seq"] for e in events]
                values["stored_seq"] = _greatest(db, _P.stored_seq, max(seqs))
                conditions.append(_P.stored_seq >= min(seqs) - 1)
            guard = (
                update(_P)
                .where(*conditions)
                .values(**values)
                .returning(_P.retired_generation, _P.retired_seq)
                .execution_options(synchronize_session=False)
            )
            guard_row = db.exec(guard).first()
            if guard_row is None:
                db.rollback()
                position = db.get(_P, session_id)
                return (
                    StoreResult.GAP if position is not None and position.generation == generation else StoreResult.STALE
                )
            retired_generation, retired_seq = guard_row
            retired = None if retired_generation is None else (retired_generation, retired_seq)
            if events:
                self._store_event_batch(
                    db,
                    session_id,
                    generation,
                    events,
                    retired,
                    session_state=session_state,
                    session_revoked=session_revoked,
                )
            db.commit()
        return StoreResult.STORED

    def background_task_started_ordinals(
        self, session_id: str, task_ids: Collection[str], *, generation: int | None = None
    ) -> dict[str, int]:
        """The lowest ordinal of the session's ``background.task.started`` event per id in ``task_ids`` that has one,
        optionally scoped to ``generation``."""
        if not task_ids:
            return {}
        task_id = _E.payload["task_id"].astext
        conditions = [
            _E.session_id == session_id,
            _E.kind == BACKGROUND_TASK_STARTED,
            task_id.in_(list(task_ids)),
        ]
        if generation is not None:
            conditions.append(_E.generation == generation)
        statement = select(task_id, func.min(_E.ordinal)).where(*conditions).group_by(task_id)
        with get_session(self._engine) as db:
            return dict(db.exec(statement).all())

    def background_task_started_ordinals_by_gen(
        self, session_id: str, task_ids: Collection[str]
    ) -> dict[tuple[int, str], int]:
        """The lowest ordinal of ``background.task.started`` per ``(generation, task_id)``."""
        if not task_ids:
            return {}
        task_id = _E.payload["task_id"].astext
        statement = (
            select(_E.generation, task_id, func.min(_E.ordinal))
            .where(
                _E.session_id == session_id,
                _E.kind == BACKGROUND_TASK_STARTED,
                task_id.in_(list(task_ids)),
            )
            .group_by(_E.generation, task_id)
        )
        with get_session(self._engine) as db:
            return {(gen, tid): ordinal for gen, tid, ordinal in db.exec(statement).all()}

    def background_task_ended_after(
        self,
        session_id: str,
        after_ordinal: int,
        task_ids: Collection[str] | None = None,
        *,
        max_ordinal: int | None = None,
        generation: int | None = None,
    ) -> list[CodeMinionsSessionEvent]:
        """The session's ``background.task.ended`` events with ordinal > ``after_ordinal`` (and <= ``max_ordinal`` when
        set) in ordinal order, optionally filtered to ``task_ids`` and ``generation``."""
        if task_ids is not None and not task_ids:
            return []
        conditions = [
            _E.session_id == session_id,
            _E.kind == BACKGROUND_TASK_ENDED,
            _E.ordinal > after_ordinal,
        ]
        if max_ordinal is not None:
            conditions.append(_E.ordinal <= max_ordinal)
        if generation is not None:
            conditions.append(_E.generation == generation)
        if task_ids is not None:
            conditions.append(_E.payload["task_id"].astext.in_(list(task_ids)))
        statement = select(_E).where(*conditions).order_by(_E.ordinal)
        with get_session(self._engine) as db:
            return list(db.exec(statement).scalars().all())

    def background_task_events_after(
        self,
        session_id: str,
        after_ordinal: int,
        task_ids: Collection[str] | None = None,
        *,
        max_ordinal: int | None = None,
        before_ordinal: int | None = None,
        per_task_limit: int = 50,
    ) -> list[CodeMinionsSessionEvent]:
        """Up to the newest ``per_task_limit`` ``background.task.event`` rows per ``(generation, task_id)`` with
        ordinal > ``after_ordinal`` (and <= ``max_ordinal`` / < ``before_ordinal`` when set), returned in
        chronological ordinal order."""
        if task_ids is not None and not task_ids:
            return []
        conditions = [
            _E.session_id == session_id,
            _E.kind == BACKGROUND_TASK_EVENT,
            _E.ordinal > after_ordinal,
        ]
        if max_ordinal is not None:
            conditions.append(_E.ordinal <= max_ordinal)
        if before_ordinal is not None:
            conditions.append(_E.ordinal < before_ordinal)
        if task_ids is not None:
            conditions.append(_E.payload["task_id"].astext.in_(list(task_ids)))
        rn = (
            func.row_number()
            .over(
                partition_by=(_E.generation, _E.payload["task_id"].astext),
                order_by=_E.ordinal.desc(),
            )
            .label("rn")
        )
        ranked = select(_E.ordinal.label("ord"), rn).where(*conditions).subquery()
        statement = (
            select(_E)
            .join(ranked, and_(_E.session_id == session_id, _E.ordinal == ranked.c.ord))
            .where(ranked.c.rn <= per_task_limit)
            .order_by(_E.ordinal.asc())
        )
        with get_session(self._engine) as db:
            return list(db.exec(statement).scalars().all())

    def mark_acked(self, session_id: str, generation: int, seq: int) -> StoreResult:
        """Move ``acked_seq`` forward to ``seq``, never past ``stored_seq``; ``STALE`` for a non-current generation."""
        with get_session(self._engine) as db:
            statement = (
                update(_P)
                .where(_P.session_id == session_id, _P.generation == generation)
                .values(acked_seq=_greatest(db, _P.acked_seq, _least(db, seq, _P.stored_seq)), updated_at=utcnow())
                .execution_options(synchronize_session=False)
            )
            if db.exec(statement).rowcount != 1:
                db.rollback()
                return StoreResult.STALE
            db.commit()
        return StoreResult.STORED
