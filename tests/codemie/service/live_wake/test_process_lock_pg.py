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

"""``owner_alive`` on a real PostgreSQL: an owner is alive exactly while another connection holds its session-level
two-key lock, and the check takes no lock (it reads ``pg_locks``). The assistant's liveness check judges this process's
own key from the turn registry instead, whether the lock is held or not. Needs ``HOSTED_TEST_DATABASE_URL``.
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, text

from codemie.clients.postgres import PostgresClient
from codemie.service.conversation import assistant_turns, turns
from codemie.service.conversation.turns import TurnRow
from codemie.service.live_wake import process_lock

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

_LOCK = text("SELECT pg_advisory_lock(:ns, :key)")
_UNLOCK = text("SELECT pg_advisory_unlock(:ns, :key)")


@pytest.fixture
def engine(monkeypatch):
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    monkeypatch.setattr(PostgresClient, "get_engine", lambda: engine)
    yield engine
    engine.dispose()


def _row(owner: int) -> TurnRow:
    return TurnRow("c-1", "r-1", "assistant", owner, False)


def test_an_owner_is_alive_exactly_while_its_lock_is_held_pg(engine):
    owner = 123_456_789
    keys = {"ns": process_lock.NAMESPACE, "key": owner}
    with engine.connect() as holder:
        holder.execute(_LOCK, keys)
        assert process_lock.owner_alive(_row(owner)) is True
        assert process_lock.owner_alive(_row(owner)) is True  # the check took no lock of its own
        holder.execute(_UNLOCK, keys)
        holder.commit()
    assert process_lock.owner_alive(_row(owner)) is False


def test_the_check_does_not_block_the_owner_from_taking_its_lock_pg(engine):
    owner = 987_123
    assert process_lock.owner_alive(_row(owner)) is False
    with engine.connect() as holder:
        taken = holder.execute(
            text("SELECT pg_try_advisory_lock(:ns, :key)"), {"ns": process_lock.NAMESPACE, "key": owner}
        )
        assert taken.scalar() is True
        holder.execute(_UNLOCK, {"ns": process_lock.NAMESPACE, "key": owner})
        holder.commit()


def test_a_shared_lock_on_the_owner_key_is_not_the_owner_pg(engine):
    owner = 456_789
    keys = {"ns": process_lock.NAMESPACE, "key": owner}
    with engine.connect() as holder:
        holder.execute(text("SELECT pg_advisory_lock_shared(:ns, :key)"), keys)
        assert process_lock.owner_alive(_row(owner)) is False
        holder.execute(text("SELECT pg_advisory_unlock_shared(:ns, :key)"), keys)
        holder.commit()


@pytest.fixture
def assistant_check(monkeypatch):
    """The liveness check ``assistant_turns.register`` installs, over an empty turn registry."""
    monkeypatch.setattr(turns, "_LIVENESS", {})
    monkeypatch.setattr(turns, "_TURNS", {})
    monkeypatch.setattr(assistant_turns.feed_sources, "register", lambda *args: None)
    monkeypatch.setattr(assistant_turns.turn_senders, "set_default", lambda *args: None)
    assistant_turns.register()
    return turns.alive


def _own(state: turns.TurnState | None, conversation_id: str = "c-1") -> TurnRow:
    if state is not None:
        turns._TURNS["r-1"] = turns.OwnedTurn(conversation_id, "assistant", state)
    return _row(process_lock.PROCESS_KEY)


@pytest.mark.parametrize("state", [turns.TurnState.HELD, turns.TurnState.RUNNING])
def test_an_own_turn_in_the_registry_is_alive_while_the_lock_is_not_held_pg(engine, assistant_check, state):
    """AR-2: the listener lost the lock on a busy pod, yet the turn runs here."""
    assert assistant_check(_own(state)) is True


@pytest.mark.parametrize("state", [None, turns.TurnState.ENDED])
def test_an_own_turn_not_in_the_registry_or_ended_is_dead_while_the_lock_is_held_pg(engine, assistant_check, state):
    keys = {"ns": process_lock.NAMESPACE, "key": process_lock.PROCESS_KEY}
    with engine.connect() as holder:
        holder.execute(_LOCK, keys)
        assert assistant_check(_own(state)) is False
        holder.execute(_UNLOCK, keys)
        holder.commit()


def test_an_own_key_entry_of_another_conversation_is_dead_pg(engine, assistant_check):
    assert assistant_check(_own(turns.TurnState.RUNNING, conversation_id="c-other")) is False


def test_another_owner_is_still_judged_by_its_lock_pg(engine, assistant_check):
    owner = 234_567
    keys = {"ns": process_lock.NAMESPACE, "key": owner}
    with engine.connect() as holder:
        holder.execute(_LOCK, keys)
        assert assistant_check(_row(owner)) is True
        holder.execute(_UNLOCK, keys)
        holder.commit()
    assert assistant_check(_row(owner)) is False
