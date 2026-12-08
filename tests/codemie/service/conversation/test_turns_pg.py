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

"""``turns`` on a real PostgreSQL: the stop sends its NOTIFY on the app's own connection, in the flag's transaction
(AC17: it reaches other pods at commit even when the stopping pod's listener is down), and a claim races cleanly.

Each test runs in a throwaway schema holding a minimal ``conversations`` table. Needs ``HOSTED_TEST_DATABASE_URL``.
"""

from __future__ import annotations

import json
import os
import select
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError

from codemie.clients.postgres import PostgresClient, transactional_session
from codemie.service.conversation import assistant_turns, turns
from codemie.service.conversation.turns import TurnRunning
from codemie.service.feed_wake import conversation_key, turn_stop_key
from codemie.service.feed_wake import CHANNEL
from codemie.service.live_wake import process_lock

# Unique per process: xdist workers share the database and its NOTIFY channel, so a fixed id would let one
# worker's stop wake reach another worker's listener.
_RUN = uuid.uuid4().hex[:8]
C1 = f"c-1-{_RUN}"
C2 = f"c-2-{_RUN}"

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)


@pytest.fixture
def engine(monkeypatch):
    schema = f"turns_{uuid.uuid4().hex[:12]}"
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])

    @event.listens_for(engine, "connect")
    def _search_path(dbapi_connection, _record):
        with dbapi_connection.cursor() as cursor:
            cursor.execute(f"SET search_path TO {schema}")
        dbapi_connection.commit()  # a rolled-back first transaction would undo the SET on a pooled connection

    with engine.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
        conn.execute(text(f"SET search_path TO {schema}"))
        conn.execute(
            text(
                "CREATE TABLE conversations (id text PRIMARY KEY, active_turn_id text, active_turn_source text,"
                " active_turn_owner bigint, turn_stop_requested boolean NOT NULL DEFAULT false)"
            )
        )
        conn.execute(text("INSERT INTO conversations (id) VALUES (:c1), (:c2)"), {"c1": C1, "c2": C2})
    monkeypatch.setattr(PostgresClient, "get_engine", lambda: engine)
    monkeypatch.setattr(turns, "_LIVENESS", {})
    monkeypatch.setattr(turns, "_TURNS", {})
    yield engine
    with engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    engine.dispose()


@pytest.fixture
def listening(engine):
    """A raw connection LISTENing on the wake channel; ``drain(timeout)`` returns this process's payloads received."""
    raw = engine.raw_connection()
    dbapi = raw.dbapi_connection
    dbapi.autocommit = True
    with dbapi.cursor() as cursor:
        cursor.execute(f"LISTEN {CHANNEL}")

    def drain(timeout: float) -> list[dict]:
        if select.select([dbapi], [], [], timeout) != ([], [], []):
            dbapi.poll()
        payloads = [json.loads(n.payload) for n in dbapi.notifies if n.channel == CHANNEL]
        received = [p for p in payloads if str(p.get("key", "")).endswith((C1, C2))]
        dbapi.notifies.clear()
        return received

    yield drain
    raw.close()


@pytest.fixture
def marks():
    marked: list[str] = []
    with patch("codemie.service.conversation.turns.mark", lambda _db, key: marked.append(key)):
        yield marked


def test_request_stop_notifies_the_turn_stop_key_on_the_app_connection(engine, listening, marks):
    turns.claim(C1, "r-1", "assistant", 42)
    listening(0.1)
    marks.clear()

    row = turns.request_stop(C1)

    assert row.stop_requested is True
    assert listening(2.0) == [{"key": turn_stop_key(C1)}]
    assert set(marks) == {conversation_key(C1), turn_stop_key(C1)}


def test_the_stop_notify_goes_only_with_the_flag_commit(engine, listening, marks):
    turns.claim(C1, "r-1", "assistant", 42)
    listening(0.1)

    with pytest.raises(RuntimeError), transactional_session():
        turns.request_stop(C1)
        raise RuntimeError("rolled back")

    assert listening(0.5) == []
    assert turns.read(C1).stop_requested is False


def test_request_stop_on_an_idle_row_sends_nothing(engine, listening, marks):
    turns.request_stop(C1)

    assert listening(0.5) == []


def test_request_stop_of_one_source_leaves_another_sources_turn_alone(engine, listening, marks):
    """Binding fix 7 on PostgreSQL: the UPDATE's source predicate keeps the flag, the marks and the NOTIFY off."""
    turns.claim(C1, "r-1", "minion", 42)
    listening(0.1)
    marks.clear()

    row = turns.request_stop(C1, "assistant")

    assert (row.turn_id, row.source, row.stop_requested) == ("r-1", "minion", False)
    assert turns.read(C1).stop_requested is False
    assert marks == []
    assert listening(0.5) == []


def test_a_claim_that_clears_a_dead_turn_notifies_its_turn_stop_key(engine, listening, marks):
    """AC7: the owner of the dead turn (if it still runs somewhere) hears the takeover as it hears a stop."""
    turns.claim(C1, "r-dead", "assistant", 7)
    turns.register_liveness("assistant", lambda _row: False)
    listening(0.1)

    turns.claim(C1, "r-1", "assistant", 42)

    assert turns.read(C1).turn_id == "r-1"
    assert listening(2.0) == [{"key": turn_stop_key(C1)}]


def test_the_end_clear_sends_no_notify(engine, listening, marks):
    turns.claim(C1, "r-1", "assistant", 42)
    listening(0.1)

    assert turns.end(C1, "r-1") is True

    assert listening(0.5) == []


def test_two_racing_claims_let_exactly_one_win(engine, marks):
    turns.register_liveness("assistant", lambda _row: True)

    def claim(turn_id: str) -> bool:
        try:
            turns.claim(C1, turn_id, "assistant", 1)
            return True
        except TurnRunning:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        won = list(pool.map(claim, ["r-a", "r-b"]))

    assert sorted(won) == [False, True]
    assert turns.read(C1).turn_id in {"r-a", "r-b"}


def test_a_second_claim_here_never_takes_over_this_process_turn_still_committing(engine, monkeypatch):
    """AC7: the second claim waits on the first's uncommitted UPDATE, then finds this process's own key on the row with
    no listener holding the lock; the assistant check judges it from the registry: running, so "turn running"."""
    monkeypatch.setattr(assistant_turns.feed_sources, "register", lambda *args: None)
    monkeypatch.setattr(assistant_turns.turn_senders, "set_default", lambda *args: None)
    assistant_turns.register()
    own = process_lock.PROCESS_KEY
    outcome: list[str] = []
    second: list[threading.Thread] = []
    real_mark = turns.mark

    def claim_second() -> None:
        try:
            turns.claim(C1, "r-2", "assistant", own)
            outcome.append("claimed")
        except TurnRunning:
            outcome.append("turn running")

    def mark_then_interleave(db, key) -> None:
        real_mark(db, key)
        if not second:  # the first claim's UPDATE is done, its commit not yet
            second.append(threading.Thread(target=claim_second))
            second[0].start()
            time.sleep(0.3)  # the second claim's UPDATE now waits on the first's row lock

    with patch.object(turns, "mark", mark_then_interleave):
        turns.claim(C1, "r-1", "assistant", own)
        second[0].join(10)

    assert outcome == ["turn running"]
    assert turns.read(C1).turn_id == "r-1"
    assert turns.owned("r-1").state is turns.TurnState.RUNNING
    assert turns.owned("r-2") is None


def test_a_clear_under_a_lock_timeout_gives_up_on_a_locked_row_and_keeps_the_entry(engine, marks):
    """AR-6: the watch round's retry of an ended turn cannot be held up by a stuck row."""
    turns.claim(C1, "r-1", "assistant", 42)
    turns._TURNS["r-1"] = turns.OwnedTurn(C1, "assistant", turns.TurnState.ENDED)
    with engine.connect() as holder:
        holder.execute(text("SELECT id FROM conversations WHERE id = :c FOR UPDATE"), {"c": C1})
        started = time.monotonic()
        with pytest.raises(OperationalError):
            turns.clear(C1, "r-1", lock_timeout_ms=200)
        assert time.monotonic() - started < 5
        holder.rollback()

    assert turns.owned("r-1").state is turns.TurnState.ENDED
    assert turns.clear(C1, "r-1", lock_timeout_ms=200) is True
    assert turns.owned("r-1") is None
