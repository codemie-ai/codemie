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

"""AR-5 measured on a real PostgreSQL: an idle keep-alive tick reads nothing.

The real ``FeedService`` reads the real ``assistant`` live source and the real decision reader on a throwaway schema.
The SQL statements a tick issues are counted on the engine they share (``before_cursor_execute``), for an SSE-style
page loop and for ``follow_turn``, with and without coalescing:

- once a stream holds its re-armed waiters, an idle tick issues no statement, also while a turn of another process
  runs (there is no liveness re-check of a foreign turn);
- a commit marking the conversation wakes the waiting tick, which scans once;
- a listener connection loss ends a waiting stream with no statement: the page loop raises ``ListenerDown`` and
  ``follow_turn`` ends quietly;
- an approval that lapses with no write still makes the waiting tick scan once.

The listener runs on its own connection (asyncpg), so it does not count. Needs ``HOSTED_TEST_DATABASE_URL``.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import uuid
from dataclasses import dataclass

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlmodel import Session

from codemie.clients.postgres import PostgresClient
from codemie.repository.conversation_decision_repository import ConversationDecisionRepository
from codemie.rest_api.models.conversation import Conversation  # noqa: F401 - registers the table the FKs name
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionSource, DecisionState
from codemie.service.conversation import assistant_turns, decisions, feed_service, turns
from codemie.service.conversation.assistant_turns import ASSISTANT_SOURCE, AssistantFeedSource
from codemie.service.conversation.decisions import DecisionService
from codemie.service.conversation.feed_cursor import FeedCursor
from codemie.service.conversation.feed_service import (
    KEEP_ALIVE_LINE,
    FeedService,
    ListenerDown,
    follow_turn,
    turn_end_rule,
)
from codemie.service.feed_wake import conversation_key, mark
from codemie.service.live_wake import hub as live_hub, process_lock
from codemie.service.live_wake.hub import WakeHub
from codemie.service.live_wake.listener import WakeListener
from tests.codemie.decision_rows import PAUSE_TABLE_SQL

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("HOSTED_TEST_DATABASE_URL"),
        reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
    ),
]

# Unique per process: every xdist worker listens on the same wake channel, and another test's commit on a
# shared id would wake these streams and count as a scan.
CONVERSATION = f"c-idle-{uuid.uuid4().hex[:12]}"
MINION = "codeminion"
TICK_S = 0.3
_TABLES = [ConversationDecision.__table__]


@dataclass
class Ref:
    id: str


READER = Ref("u-1")


@pytest.fixture
def engine(monkeypatch):
    schema = f"idle_{uuid.uuid4().hex[:12]}"
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])

    @event.listens_for(engine, "connect")
    def _search_path(dbapi_connection, _record):
        # Committed: left in the connection's implicit transaction, the first rollback (a read-only session's close)
        # would undo it on that pooled connection.
        with dbapi_connection.cursor() as cursor:
            cursor.execute(f"SET search_path TO {schema}")
        dbapi_connection.commit()

    with engine.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
        conn.execute(text(f"SET search_path TO {schema}"))
        conn.execute(
            text(
                "CREATE TABLE conversations (id text PRIMARY KEY, active_turn_id text, active_turn_source text,"
                " active_turn_owner bigint, turn_stop_requested boolean NOT NULL DEFAULT false)"
            )
        )
        conn.execute(text(f"INSERT INTO conversations (id) VALUES ('{CONVERSATION}')"))
        for table in _TABLES:
            table.create(conn)
        conn.execute(text(PAUSE_TABLE_SQL))
    monkeypatch.setattr(PostgresClient, "get_engine", lambda: engine)  # the turn columns are read through it
    monkeypatch.setitem(turns._LIVENESS, ASSISTANT_SOURCE, assistant_turns.turn_alive)
    yield engine
    with engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    engine.dispose()


class Statements:
    """Counts the SQL statements issued on ``engine`` while ``counting``."""

    def __init__(self, engine) -> None:
        self.count = 0
        self.counting = False
        event.listen(engine, "before_cursor_execute", self._on_execute)

    def _on_execute(self, *_args) -> None:
        if self.counting:
            self.count += 1

    async def of(self, call) -> tuple[int, object]:
        self.count, self.counting = 0, True
        try:
            result = await call
        finally:
            self.counting = False
        return self.count, result


class CountingSource(AssistantFeedSource):
    def __init__(self) -> None:
        self.scans = 0

    def page(self, conversation, reader, position, limit):
        self.scans += 1
        return super().page(conversation, reader, position, limit)


class _MinionHooks:
    display_name = "CodeMinion"

    def enabled(self) -> bool:
        return True

    def on_group_complete(self, db, group):  # noqa: ARG002
        return None


def _feed(engine, hub: WakeHub | None, source: CountingSource, coalesce: bool) -> FeedService:
    return FeedService(
        sources=lambda: {ASSISTANT_SOURCE: source},
        decisions=lambda: DecisionService(
            repository=lambda: ConversationDecisionRepository(engine),
            owner_of=lambda _conversation_id: READER.id,
            assistant_name=lambda _assistant_id: None,
        ),
        hub=lambda: hub,
        shutdown=asyncio.Event,
        coalesce=coalesce,
    )


def _dsn() -> str:
    url = make_url(os.environ["HOSTED_TEST_DATABASE_URL"])
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


async def _connect(timeout):
    return await asyncpg.connect(_dsn(), timeout=timeout)


@dataclass
class Listening:
    hub: WakeHub
    listener: WakeListener


@pytest_asyncio.fixture
async def listening():
    """A hub that expects the cross-process listener, with the listener up (``reliable``), installed for commits."""
    hub = WakeHub()
    hub.expects_listener = True
    listener = WakeListener(hub, _connect)
    live_hub.install(hub, asyncio.get_running_loop())
    await listener.start()
    try:
        async with asyncio.timeout(10):
            while not hub.reliable:
                await asyncio.sleep(0.02)
        await asyncio.sleep(0.2)  # the LISTEN is in place and its start-up wake has passed
        yield Listening(hub, listener)
    finally:
        live_hub.uninstall(hub)
        await listener.stop()


async def _run_foreign_turn(engine):
    """An assistant turn of another process, alive: that process's lock is held on a connection of its own; yields
    the open connection, to be closed by the caller."""
    owner = secrets.randbelow(2**31 - 2) + 1
    holder = await _connect(10)
    await holder.execute("SELECT pg_advisory_lock($1, $2)", process_lock.NAMESPACE, owner)
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE conversations SET active_turn_id = 't-foreign', active_turn_source = :source,"
                " active_turn_owner = :owner WHERE id = :id"
            ),
            {"source": ASSISTANT_SOURCE, "owner": owner, "id": CONVERSATION},
        )
    return holder


@pytest_asyncio.fixture
async def foreign_turn(engine):
    """An assistant turn of another process runs on the conversation."""
    holder = await _run_foreign_turn(engine)
    try:
        yield
    finally:
        await holder.close()


@pytest_asyncio.fixture(params=["idle", "foreign_running"])
async def turn(request, engine):
    """The conversation idle, or with a turn of another process running."""
    holder = await _run_foreign_turn(engine) if request.param == "foreign_running" else None
    try:
        yield request.param
    finally:
        if holder is not None:
            await holder.close()


async def _ticks(statements: Statements, feed: FeedService, cursor: FeedCursor, count: int) -> tuple[list, FeedCursor]:
    """``count`` SSE-style pages of ``TICK_S`` each, chained on the cursor; the statements of each."""
    counts = []
    for _ in range(count):
        issued, page = await statements.of(feed.page(Ref(CONVERSATION), READER, cursor, limit=100, wait=TICK_S))
        assert page.items == []
        counts.append(issued)
        cursor = page.cursor
    return counts, cursor


async def _first(feed: FeedService) -> FeedCursor:
    """The stream's first page (the state, maybe decisions): it returns at once."""
    page = await feed.page(Ref(CONVERSATION), READER, FeedCursor(), limit=100, wait=TICK_S)
    assert page.items
    return page.cursor


def _commit_mark(key: str) -> None:
    """Another engine commits a session marking ``key`` (what a turn claim or a decision write does)."""
    other = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    try:
        with Session(other) as db:
            mark(db, key)
            db.commit()
    finally:
        other.dispose()


async def _drop_listener_connection(listener: WakeListener) -> None:
    killer = await _connect(10)
    try:
        await killer.execute("SELECT pg_terminate_backend($1)", listener._conn.get_server_pid())
    finally:
        await killer.close()


# --- idle ticks -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("coalesce", [False, True], ids=["plain", "coalescing"])
async def test_idle_ticks_of_a_page_loop_issue_no_statement_pg(engine, listening, turn, coalesce):
    statements = Statements(engine)
    source = CountingSource()
    feed = _feed(engine, listening.hub, source, coalesce)
    try:
        cursor = await _first(feed)
        scans = source.scans

        counts, _ = await _ticks(statements, feed, cursor, 4)

        print(f"\nAR-5 page loop ({turn}, coalesce={coalesce}): statements per tick {counts}")  # noqa: T201
        assert counts[1:] == [0, 0, 0]
        if coalesce:
            assert counts[0] == 0  # it waits on the waiters the first page kept
        assert source.scans - scans == (0 if coalesce else 1)
    finally:
        feed.close()
    assert listening.hub._waiters == {}


@pytest.mark.parametrize("coalesce", [False, True], ids=["plain", "coalescing"])
@pytest.mark.usefixtures("foreign_turn")
async def test_idle_ticks_of_follow_turn_issue_no_statement_while_a_foreign_turn_runs_pg(
    engine, listening, monkeypatch, coalesce
):
    monkeypatch.setattr(feed_service, "KEEP_ALIVE_S", TICK_S)
    statements = Statements(engine)
    source = CountingSource()
    feed = _feed(engine, listening.hub, source, coalesce)
    stream = follow_turn(feed, Ref(CONVERSATION), READER, FeedCursor(), turn_end_rule(ASSISTANT_SOURCE), asyncio.Event)
    try:
        counts = []
        for _ in range(5):
            issued, chunk = await statements.of(anext(stream))
            assert chunk == KEEP_ALIVE_LINE  # the running turn has no frames here
            counts.append(issued)
    finally:
        await stream.aclose()

    print(f"\nAR-5 follow_turn (foreign turn running, coalesce={coalesce}): statements per tick {counts}")  # noqa: T201
    assert counts[0] > 0  # the first page scans (and checks the owner's lock)
    assert counts[2:] == [0, 0, 0]
    assert listening.hub._waiters == {}  # the stream closed its feed


# --- what still scans, and what ends a stream ------------------------------------------------------------------------


@pytest.mark.parametrize("coalesce", [False, True], ids=["plain", "coalescing"])
async def test_a_commit_after_idle_ticks_wakes_the_tick_at_one_scan_pg(engine, listening, coalesce):
    statements = Statements(engine)
    source = CountingSource()
    feed = _feed(engine, listening.hub, source, coalesce)
    try:
        cursor = await _first(feed)
        per_scan, _ = await statements.of(feed.page(Ref(CONVERSATION), READER, cursor, limit=100, wait=0))
        _counts, cursor = await _ticks(statements, feed, cursor, 2)
        scans = source.scans

        async def commit_later():
            await asyncio.sleep(0.3)
            await asyncio.to_thread(_commit_mark, conversation_key(CONVERSATION))

        committing = asyncio.create_task(commit_later())
        woken, page = await statements.of(feed.page(Ref(CONVERSATION), READER, cursor, limit=100, wait=1.5))
        await committing

        print(f"\nAR-5 a commit after idle ticks: {woken} statements, one scan is {per_scan}")  # noqa: T201
        assert page.items == []  # nothing changed: the scan finds the same state
        assert source.scans - scans == 1
        assert woken == per_scan > 0
    finally:
        feed.close()


@pytest.mark.parametrize("coalesce", [False, True], ids=["plain", "coalescing"])
async def test_a_listener_loss_after_idle_ticks_ends_the_page_loop_with_no_statement_pg(engine, listening, coalesce):
    statements = Statements(engine)
    source = CountingSource()
    feed = _feed(engine, listening.hub, source, coalesce)
    try:
        cursor = await _first(feed)
        _counts, cursor = await _ticks(statements, feed, cursor, 2)
        scans = source.scans
        waiting = asyncio.create_task(statements.of(feed.page(Ref(CONVERSATION), READER, cursor, limit=100, wait=5)))
        await asyncio.sleep(0.2)

        await _drop_listener_connection(listening.listener)

        with pytest.raises(ListenerDown):
            await asyncio.wait_for(waiting, 2)
        assert statements.count == 0
        assert source.scans == scans
    finally:
        feed.close()
    assert listening.hub._waiters == {}


@pytest.mark.parametrize("coalesce", [False, True], ids=["plain", "coalescing"])
@pytest.mark.usefixtures("foreign_turn")
async def test_a_listener_loss_after_idle_ticks_ends_follow_turn_quietly_pg(engine, listening, monkeypatch, coalesce):
    monkeypatch.setattr(feed_service, "KEEP_ALIVE_S", TICK_S)
    statements = Statements(engine)
    source = CountingSource()
    feed = _feed(engine, listening.hub, source, coalesce)
    stream = follow_turn(feed, Ref(CONVERSATION), READER, FeedCursor(), turn_end_rule(ASSISTANT_SOURCE), asyncio.Event)
    for _ in range(3):
        assert await anext(stream) == KEEP_ALIVE_LINE
    monkeypatch.setattr(feed_service, "KEEP_ALIVE_S", 5.0)  # the next tick waits on the re-armed waiters
    scans = source.scans

    async def rest() -> list[str]:
        return [chunk async for chunk in stream]

    waiting = asyncio.create_task(statements.of(rest()))
    await asyncio.sleep(0.2)
    await _drop_listener_connection(listening.listener)

    issued, chunks = await asyncio.wait_for(waiting, 2)
    assert chunks == []  # no further line and no `last` line
    assert issued == 0
    assert source.scans == scans
    assert listening.hub._waiters == {}


@pytest.mark.parametrize("coalesce", [False, True], ids=["plain", "coalescing"])
async def test_an_approval_lapse_still_scans_once_pg(engine, listening, monkeypatch, coalesce):
    monkeypatch.setitem(decisions._HOOKS, MINION, _MinionHooks())
    row = ConversationDecision(
        conversation_id=CONVERSATION,
        group_id="g-1",
        source=MINION,
        action="git_push",
        subject={"scope": "repo"},
        subject_key="scope-1",
        state=DecisionState.APPROVED,
    )
    with Session(engine) as db:
        db.add(row)
        db.commit()
        item_id = row.id
    with engine.begin() as conn:  # the lapse at the database's time, whatever the pod clock says
        conn.execute(
            text(
                "UPDATE conversation_decisions SET expires_at = (now() AT TIME ZONE 'utc') + interval '1.5 seconds'"
                " WHERE id = :id"
            ),
            {"id": item_id},
        )
    statements = Statements(engine)
    source = CountingSource()
    feed = _feed(engine, listening.hub, source, coalesce)
    try:
        cursor = await _first(feed)  # the approved item is open: it rides on the first page
        _counts, cursor = await _ticks(statements, feed, cursor, 1)
        scans = source.scans

        issued, page = await statements.of(feed.page(Ref(CONVERSATION), READER, cursor, limit=100, wait=5))

        print(f"\nAR-5 an approval lapse: {issued} statements")  # noqa: T201
        assert [(item.item.item_id, item.item.state) for item in page.items if item.type == "decision"] == [
            (item_id, "expired")
        ]
        assert source.scans - scans == 1
        assert issued > 0
    finally:
        feed.close()


@pytest.mark.parametrize("coalesce", [False, True], ids=["plain", "coalescing"])
async def test_an_orphaned_assistant_decision_is_closed_once_and_idle_ticks_stay_statement_free_pg(
    engine, listening, monkeypatch, coalesce
):
    monkeypatch.setitem(decisions._HOOKS, DecisionSource.ASSISTANT, _MinionHooks())
    orphan = ConversationDecision(
        conversation_id=CONVERSATION,
        group_id="g-gone",
        source=DecisionSource.ASSISTANT,
        action="write_file",
        subject={"path": "a"},
        subject_key="thought_0",
        state=DecisionState.PENDING,
    )
    with Session(engine) as db:  # no pause row: the pause that asked for it is gone
        db.add(orphan)
        db.commit()
        orphan_id = orphan.id
    statements = Statements(engine)
    source = CountingSource()
    feed = _feed(engine, listening.hub, source, coalesce)
    try:
        page = await feed.page(Ref(CONVERSATION), READER, FeedCursor(), limit=100, wait=TICK_S)
        assert [item for item in page.items if item.type == "decision"] == []  # closed before it was shown

        counts, _ = await _ticks(statements, feed, page.cursor, 4)

        print(f"\nP7 orphan close (coalesce={coalesce}): statements per tick {counts}")  # noqa: T201
        assert counts[-2:] == [0, 0]  # the close woke the feed at most once; then nothing is left to close
    finally:
        feed.close()
    with Session(engine) as db:
        assert db.get(ConversationDecision, orphan_id).state == DecisionState.CANCELLED
    assert ConversationDecisionRepository(engine).open_for(CONVERSATION).extra.orphans is False


# --- the live text of a turn owned here (AC8) ------------------------------------------------------------------------

CHUNKS = ["a", "b", "c", "d"]


@pytest_asyncio.fixture
async def owned_turn(engine, monkeypatch):
    """An assistant turn of this conversation, running and owned by this process: its columns say so (alive) and its
    stamped generator is registered; tool output is recorded as visible (no hide lookup)."""
    from codemie.core.thread import ThreadedGenerator
    from codemie.service.conversation.turns import OwnedTurn, TurnState
    from codemie.service.generation_manager import GenerationManager

    turn_id = f"t-own-{uuid.uuid4().hex[:12]}"
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE conversations SET active_turn_id = :turn, active_turn_source = :source, active_turn_owner = 1"
                " WHERE id = :id"
            ),
            {"turn": turn_id, "source": ASSISTANT_SOURCE, "id": CONVERSATION},
        )
    monkeypatch.setitem(turns._LIVENESS, ASSISTANT_SOURCE, lambda _row: True)
    monkeypatch.setattr(turns, "_TURNS", {turn_id: OwnedTurn(CONVERSATION, ASSISTANT_SOURCE, TurnState.RUNNING)})
    gen = ThreadedGenerator(request_uuid=turn_id, conversation_id=CONVERSATION)
    gen.stamper = assistant_turns.frame_stamper(turn_id)
    gen.hide_tool_output = False
    GenerationManager().register(CONVERSATION, gen)
    try:
        yield gen
    finally:
        GenerationManager().unregister(CONVERSATION, gen)


def _spy_commits(hub: WakeHub, monkeypatch) -> list:
    calls: list = []
    committed = hub.committed

    def spy(keys):
        calls.append(set(keys))
        committed(keys)

    monkeypatch.setattr(hub, "committed", spy)
    return calls


def _send_soon(gen, text_: str) -> None:
    asyncio.get_running_loop().call_later(0.05, gen.send, json.dumps({"generated_chunk": text_}))


async def test_chunk_pages_of_the_page_loop_issue_no_statement_and_no_notify_pg(
    engine, listening, owned_turn, monkeypatch
):
    statements = Statements(engine)
    source = CountingSource()
    feed = _feed(engine, listening.hub, source, coalesce=True)
    commits = _spy_commits(listening.hub, monkeypatch)
    try:
        cursor = await _first(feed)
        scans = source.scans
        counts = []
        for chunk in CHUNKS:
            _send_soon(owned_turn, chunk)
            issued, page = await statements.of(feed.page(Ref(CONVERSATION), READER, cursor, limit=100, wait=5))
            assert [frame.generated_chunk for item in page.items for frame in item.chat] == [chunk]
            counts.append(issued)
            cursor = page.cursor
        idle, _ = await _ticks(statements, feed, cursor, 1)

        print(f"\nAC8 page loop: statements per chunk page {counts}, idle tick {idle}")  # noqa: T201
        assert counts == [0] * len(CHUNKS)
        assert idle == [0]
        assert source.scans == scans
        assert commits == []
    finally:
        feed.close()
    assert owned_turn._subscribers == {}
    assert listening.hub._waiters == {}


async def test_chunk_pages_of_follow_turn_issue_no_statement_and_no_notify_pg(
    engine, listening, owned_turn, monkeypatch
):
    monkeypatch.setattr(feed_service, "KEEP_ALIVE_S", TICK_S)
    statements = Statements(engine)
    source = CountingSource()
    feed = _feed(engine, listening.hub, source, coalesce=True)
    commits = _spy_commits(listening.hub, monkeypatch)
    stream = follow_turn(feed, Ref(CONVERSATION), READER, FeedCursor(), turn_end_rule(ASSISTANT_SOURCE), asyncio.Event)
    try:
        assert await anext(stream) == KEEP_ALIVE_LINE  # the first page: the running state, nothing sent yet
        scans = source.scans
        counts = []
        for chunk in CHUNKS:
            _send_soon(owned_turn, chunk)
            issued, line = await statements.of(anext(stream))
            assert [json.loads(one)["generated_chunk"] for one in line.splitlines()] == [chunk]
            counts.append(issued)
        idle, line = await statements.of(anext(stream))
        assert line == KEEP_ALIVE_LINE
    finally:
        await stream.aclose()

    print(f"\nAC8 follow_turn: statements per chunk page {counts}, idle tick {idle}")  # noqa: T201
    assert counts == [0] * len(CHUNKS)
    assert idle == 0
    assert source.scans == scans
    assert commits == []
    assert owned_turn._subscribers == {}
    assert listening.hub._waiters == {}
