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

"""The one running turn of a conversation, from claim to end, in the four ``conversations`` columns (``TURN_COLUMNS``).

Nothing else writes those columns or judges a turn's liveness. A turn's id is its generation's request id.

* ``claim`` takes a free row (``active_turn_id IS NULL``); over a running turn it asks ``alive`` once, clears a dead
  turn by its id and retries once, else raises ``TurnRunning``.
* ``clear`` ends a turn by its id (optionally under a ``lock_timeout`` on PostgreSQL); ``request_stop`` sets the stop
  flag of the running turn (of one source only, when given) and, on PostgreSQL, sends ``turn-stop:<id>`` over
  ``pg_notify`` in the same transaction on the app's own connection (it reaches the other pods at commit even when this
  pod's listener is down).
* Every write that changes a row marks ``conversation:<id>`` for the post-commit wake of the ``/events`` stream; the
  stop also marks ``turn-stop:<id>`` for this pod's own waiters.
* ``alive`` dispatches by ``active_turn_source`` to a check registered with ``register_liveness``; an idle row is never
  alive, and a turn of a source with no check is taken as alive (never cleared by a pod that cannot judge it). What a
  NULL owner means (non-PostgreSQL) is each check's business.
* One per-process registry holds this process's turns by request id (``OwnedTurn``: conversation, source, state),
  guarded by a lock: generator threads end turns through ``on_end`` while the event loop reads it. ``claim`` records a
  turn ``held`` before its UPDATE and ``running`` once it commits (a ``hold`` claim stays held until its sender calls
  ``release``); ``end`` marks it ``ended`` and clears it. An entry goes once its clear commits, or when the claim took
  nothing or its commit raised; a failed end clear leaves it ``ended``. ``owned`` and ``owned_here`` read it.
* ``fence(source)`` (the listener lost its connection: this process may have lost its lock) marks every turn of
  ``source`` here ``fenced``, whatever its state, with no database statement, and returns them (request id ->
  conversation id) for the caller to abort. A fenced turn stays fenced until its entry goes; its sender aborts a turn
  fenced while it started once its generation registered.
* Only ``claim``'s clear of a dead turn sends the ``turn-stop:<id>`` NOTIFY (``clear(notify=True)``), so the pod that
  ran the dead turn hears the takeover as it hears a stop; the end of a turn sends nothing.

Blocking: call through ``asyncio.to_thread`` from async code.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import select, text, update
from sqlmodel import Session

from codemie.clients.postgres import get_session
from codemie.rest_api.models.conversation import TURN_COLUMNS, Conversation
from codemie.service.feed_wake import CHANNEL, conversation_key, mark, turn_stop_key

if TYPE_CHECKING:
    from sqlalchemy import Row

__all__ = [
    "TURN_COLUMNS",
    "TURN_RUNNING_MSG",
    "TURN_RUNNING_REASON",
    "Liveness",
    "OwnedTurn",
    "TurnRow",
    "TurnRunning",
    "TurnState",
    "alive",
    "claim",
    "clear",
    "end",
    "fence",
    "owned",
    "owned_here",
    "read",
    "register_liveness",
    "release",
    "request_stop",
]

TURN_RUNNING_MSG = "An answer is still running in this conversation"
TURN_RUNNING_REASON = "turn_running"

_TABLE = Conversation.__table__
_id = _TABLE.c.id
_turn_id = _TABLE.c.active_turn_id
_source = _TABLE.c.active_turn_source
_owner = _TABLE.c.active_turn_owner
_stop = _TABLE.c.turn_stop_requested
_IDLE = {_turn_id.key: None, _source.key: None, _owner.key: None, _stop.key: False}
_NOTIFY = text("SELECT pg_notify(:channel, :payload)")


class TurnRunning(Exception):
    """The conversation already runs a live turn (the route answers 409 ``turn_running``)."""


@dataclass(frozen=True)
class TurnRow:
    conversation_id: str
    turn_id: str | None
    source: str | None
    owner: int | None
    stop_requested: bool


Liveness = Callable[[TurnRow], bool]


class TurnState(StrEnum):
    HELD = "held"  # from before the claim's UPDATE until it commits (a ``hold`` claim: until ``release``)
    RUNNING = "running"
    ENDED = "ended"  # its end came; the entry stays while the end clear has not committed


@dataclass(frozen=True)
class OwnedTurn:
    """A turn this process claimed: its conversation, its source, its state and whether a listener connection loss
    fenced it (``fence``)."""

    conversation_id: str
    source: str
    state: TurnState
    fenced: bool = False


_LIVENESS: dict[str, Liveness] = {}
_TURNS: dict[str, OwnedTurn] = {}
_TURNS_LOCK = threading.Lock()


def register_liveness(source: str, check: Liveness) -> None:
    """Judge the running turns of ``source`` with ``check`` (replaces an earlier check of the source)."""
    _LIVENESS[source] = check


def alive(row: TurnRow) -> bool:
    """Whether the row's turn still runs: False for an idle row, else its source's check (alive without one)."""
    if row.turn_id is None:
        return False
    check = _LIVENESS.get(row.source or "")
    return True if check is None else check(row)


def owned(turn_id: str) -> OwnedTurn | None:
    """This process's entry of the turn ``turn_id``; none when it is not this process's."""
    with _TURNS_LOCK:
        return _TURNS.get(turn_id)


def owned_here(source: str | None = None) -> dict[str, str]:
    """A copy of this process's turns (of ``source`` only, when given): request id -> conversation id."""
    with _TURNS_LOCK:
        return {
            turn_id: turn.conversation_id for turn_id, turn in _TURNS.items() if source is None or turn.source == source
        }


def fence(source: str) -> dict[str, str]:
    """Mark every turn of ``source`` here fenced (no database statement); those turns: request id -> conversation
    id."""
    with _TURNS_LOCK:
        fenced = {turn_id: turn for turn_id, turn in _TURNS.items() if turn.source == source}
        for turn_id, turn in fenced.items():
            _TURNS[turn_id] = replace(turn, fenced=True)
    return {turn_id: turn.conversation_id for turn_id, turn in fenced.items()}


def release(turn_id: str) -> None:
    """The sender of a ``hold`` claim is done with it: a held turn is running from now on."""
    _move(turn_id, TurnState.RUNNING, only_from=TurnState.HELD)


def read(conversation_id: str) -> TurnRow:
    """The conversation's turn columns; an unknown conversation reads as idle."""
    with get_session() as db:
        row = _read(db, conversation_id)
    return row if row is not None else _idle(conversation_id)


def claim(conversation_id: str, turn_id: str, source: str, owner: int | None, *, hold: bool = False) -> None:
    """Take the conversation's turn for ``turn_id``. ``TurnRunning`` when a live turn holds it (a dead one is cleared
    by its id, with the takeover NOTIFY, and the claim retried once); ``LookupError`` for an unknown conversation.
    ``hold`` keeps the turn ``held`` after the commit until ``release``."""
    with _TURNS_LOCK:
        _TURNS[turn_id] = OwnedTurn(conversation_id, source, TurnState.HELD)
    try:
        _claim(conversation_id, turn_id, source, owner)
    except BaseException:
        with _TURNS_LOCK:
            _TURNS.pop(turn_id, None)
        raise
    if not hold:
        release(turn_id)


def claim_row_only(conversation_id: str, turn_id: str, source: str) -> None:
    """Take the conversation's turn columns for ``turn_id`` with no entry in this process's turn registry (no owner,
    no held state): the claim of a holder that lives outside the request, released by its liveness (``clear``).
    The same id again is a no-op. Otherwise as ``claim``: ``TurnRunning`` when a live turn holds the row, a dead one
    is cleared by its id (with the takeover NOTIFY) and the claim retried once; ``LookupError`` for an unknown
    conversation."""
    _claim(conversation_id, turn_id, source, None, same_id_ok=True)


def _claim(conversation_id: str, turn_id: str, source: str, owner: int | None, *, same_id_ok: bool = False) -> None:
    for attempt in range(2):
        with get_session() as db:
            claimed = db.exec(
                update(_TABLE)
                .where(_id == conversation_id, _turn_id.is_(None))
                .values({_turn_id.key: turn_id, _source.key: source, _owner.key: owner, _stop.key: False})
            ).rowcount
            if claimed:
                mark(db, conversation_key(conversation_id))
                db.commit()
                return
            running = _read(db, conversation_id)
        if running is None:
            raise LookupError(f"Conversation {conversation_id} not found")
        if same_id_ok and running.turn_id == turn_id:
            return
        if attempt == 0 and running.turn_id is not None and not alive(running):
            clear(conversation_id, running.turn_id, notify=True)
        elif attempt == 0 and running.turn_id is None:
            continue
        else:
            break
    raise TurnRunning(f"A turn is running in conversation {conversation_id}")


def end(conversation_id: str, turn_id: str) -> bool:
    """The turn's end came: mark it ``ended`` here and clear it (``clear``). A failed clear raises and leaves the
    entry ``ended``."""
    _move(turn_id, TurnState.ENDED)
    return clear(conversation_id, turn_id)


def clear(conversation_id: str, turn_id: str, *, notify: bool = False, lock_timeout_ms: int | None = None) -> bool:
    """End the turn ``turn_id`` of the conversation; whether the row still held it. This process forgets it either way
    once the write commits; a failed write raises and keeps it here, so the owner's next settle clears it again.
    ``notify`` (a takeover by ``claim``) also sends ``turn-stop:<id>`` in the same transaction, as ``request_stop``.
    ``lock_timeout_ms`` runs the UPDATE under ``SET LOCAL lock_timeout`` on PostgreSQL: a locked row fails it then.

    The row is matched by turn id only. A holder that claims one constant id per conversation (``claim_row_only``,
    where the same id again is a no-op) must therefore not clear at a turn's end: the clear could not tell that turn
    from the next one already claimed under the same id, and would empty the row while work is still owed, so another
    source could claim in that window. Such a holder leaves the row to its liveness (``alive``) instead."""
    with get_session() as db:
        if lock_timeout_ms is not None and db.get_bind().dialect.name == "postgresql":
            db.execute(text(f"SET LOCAL lock_timeout = '{int(lock_timeout_ms)}ms'"))
        cleared = db.exec(update(_TABLE).where(_id == conversation_id, _turn_id == turn_id).values(_IDLE)).rowcount
        if cleared:
            mark(db, conversation_key(conversation_id))
            if notify:
                _notify_stop(db, conversation_id)
        db.commit()
    with _TURNS_LOCK:
        _TURNS.pop(turn_id, None)
    return bool(cleared)


def request_stop(conversation_id: str, source: str | None = None) -> TurnRow:
    """Flag the conversation's running turn (of ``source`` only, when given) to stop and wake it; the row after the
    write. An idle row, or one whose turn is of another source, is returned unchanged and nothing is written or sent."""
    running = [_id == conversation_id, _turn_id.is_not(None)]
    if source is not None:
        running.append(_source == source)
    with get_session() as db:
        flagged = db.exec(
            update(_TABLE).where(*running).values({_stop.key: True}).returning(_id, _turn_id, _source, _owner, _stop)
        ).first()
        if flagged is None:
            row = _read(db, conversation_id)
            db.rollback()
            return row if row is not None else _idle(conversation_id)
        mark(db, conversation_key(conversation_id))
        _notify_stop(db, conversation_id)
        db.commit()
    return _row(flagged)


def _notify_stop(db: Session, conversation_id: str) -> None:
    """Mark ``turn-stop:<id>`` for this pod's waiters and, on PostgreSQL, send it to the other pods at commit."""
    mark(db, turn_stop_key(conversation_id))
    if db.get_bind().dialect.name == "postgresql":
        payload = json.dumps({"key": turn_stop_key(conversation_id)}, separators=(",", ":"))
        db.execute(_NOTIFY, {"channel": CHANNEL, "payload": payload})


def _move(turn_id: str, state: TurnState, only_from: TurnState | None = None) -> None:
    with _TURNS_LOCK:
        turn = _TURNS.get(turn_id)
        if turn is not None and (only_from is None or turn.state is only_from):
            _TURNS[turn_id] = replace(turn, state=state)


def _read(db: Session, conversation_id: str) -> TurnRow | None:
    found = db.exec(select(_id, _turn_id, _source, _owner, _stop).where(_id == conversation_id)).first()
    return None if found is None else _row(found)


def _row(found: Row[tuple[str, str | None, str | None, int | None, bool | None]]) -> TurnRow:
    conversation_id, turn_id, source, owner, stop = found
    return TurnRow(conversation_id, turn_id, source, owner, bool(stop))


def _idle(conversation_id: str) -> TurnRow:
    return TurnRow(conversation_id, None, None, None, False)
