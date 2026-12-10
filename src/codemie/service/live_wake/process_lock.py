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

"""This process's advisory lock, the liveness signal of the assistant turns it owns.

Each worker process draws a random ``PROCESS_KEY`` (int4) and the feed wake listener holds the session-level
two-key lock ``(NAMESPACE, PROCESS_KEY)`` on its LISTEN connection (``listener.WakeListener``). A claimed assistant
turn stores the key in ``conversations.active_turn_owner``. When the pod dies, PostgreSQL ends its session (the
listener sets server-side TCP keepalives) and releases the lock, so ``owner_alive`` reads the turn as dead.

``owner_alive`` reads ``pg_locks`` on the app's engine and takes no lock of its own: the owner is alive while a granted
exclusive two-key advisory lock ``(NAMESPACE, owner)`` of this database is listed (``classid`` the first key, ``objid``
the second, ``objsubid`` 2 for the two-key form). It judges other processes' owners: a turn whose owner is this very
process is judged by the assistant's liveness check from the turn registry (``assistant_turns.turn_alive``), since
this process's listener may not hold its lock at the moment although the turn runs here. A NULL owner means no
listener was expected (non-PostgreSQL): the turn is taken as alive and no query runs. Blocking: call through
``asyncio.to_thread``.
"""

from __future__ import annotations

import os
import secrets
from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlmodel import Session

from codemie.clients.postgres import PostgresClient

if TYPE_CHECKING:  # turns imports the listener, which imports this module
    from codemie.service.conversation.turns import TurnRow

# First key of the two-key advisory lock form. PostgreSQL keeps the one-key (bigint) and two-key (int4, int4) lock
# spaces apart, so no one-key id in the repo (cf. ``triggers/node_controller.py:26``, the leader locks) can collide;
# nothing else in the repo uses the two-key form. Must stay unique among two-key namespaces.
NAMESPACE = 1_775_400_005

_INT4_MIN, _INT4_MAX = -(2**31), 2**31 - 1
# int4 keys reach pg_locks as oid (the int4 -> oid cast keeps the bits, as the lock tag stores them).
_OWNER_HELD = text(
    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory'"
    " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
    " AND classid = CAST(CAST(:ns AS integer) AS oid) AND objid = CAST(CAST(:owner AS integer) AS oid)"
    " AND objsubid = 2 AND granted AND mode = 'ExclusiveLock')"
)

_held = False


def _new_key() -> int:
    return secrets.randbelow(_INT4_MAX) + 1


PROCESS_KEY: int = _new_key()
"""This worker process's lock key (int4, never 0); read it as ``process_lock.PROCESS_KEY`` (a fork redraws it)."""


def _redraw_after_fork() -> None:
    global PROCESS_KEY, _held  # noqa: PLW0603 - process-wide singleton set at startup and shutdown
    PROCESS_KEY = _new_key()
    _held = False


if hasattr(os, "register_at_fork"):  # absent on Windows, where a worker is never forked
    os.register_at_fork(after_in_child=_redraw_after_fork)


def holds_lock() -> bool:
    """Whether the listener currently holds this process's lock."""
    return _held


def set_held(held: bool) -> None:
    """Record whether the listener holds the lock; only the listener calls it."""
    global _held  # noqa: PLW0603 - process-wide singleton set at startup and shutdown
    _held = held


def owner_alive(row: TurnRow) -> bool:
    """Whether the turn's owner process still holds its lock. A NULL owner is alive with no query run; an owner key
    outside int4 can hold no lock and is dead."""
    owner = row.owner
    if owner is None:
        return True
    if not _INT4_MIN <= owner <= _INT4_MAX:
        return False
    with Session(PostgresClient.get_engine()) as db:
        return bool(db.execute(_OWNER_HELD, {"ns": NAMESPACE, "owner": owner}).scalar())
