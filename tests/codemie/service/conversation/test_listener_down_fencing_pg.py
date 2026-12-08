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

"""AC5 on a real PostgreSQL: a listener connection loss fences this process's turns and reads nothing.

A real listener (with ``turn_owner``'s ``on_down`` hook) runs on the throwaway schema of ``test_feed_idle_queries_pg``,
whose engine, statement counter and feed helpers this reuses. An SSE-style ``FeedService.page`` loop and a
``follow_turn`` stream wait on the conversation while this process runs an owned assistant turn there (claimed through
the real ``AssistantTurnSender``) and ``turn_owner.watch`` runs on the hub. The listener's backend is terminated: the
process then issues no statement but the owned turn's end clear (the fencing abort ended its generation), and a new
page (the ``/events`` path) issues none either. Needs ``HOSTED_TEST_DATABASE_URL``.
"""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import event, text
from starlette.requests import Request

from codemie.core.models import AssistantChatRequest
from codemie.core.thread import ThreadedGenerator
from codemie.service.conversation import feed_service, turn_owner, turns
from codemie.service.conversation.assistant_turns import ASSISTANT_SOURCE, AssistantTurnSender
from codemie.service.conversation.feed_cursor import FeedCursor
from codemie.service.conversation.feed_service import KEEP_ALIVE_LINE, ListenerDown, follow_turn, turn_end_rule
from codemie.service.conversation.turn_senders import TurnMessage
from codemie.service.generation_manager import GenerationManager
from codemie.service.live_wake import hub as live_hub, runtime
from codemie.service.live_wake.hub import WakeHub
from codemie.service.live_wake.listener import WakeListener
from tests.codemie.service.conversation.test_feed_idle_queries_pg import (  # noqa: F401 - the shared fixture
    CONVERSATION,
    READER,
    TICK_S,
    CountingSource,
    Ref,
    Statements,
    _connect,
    _drop_listener_connection,
    _feed,
    _first,
    _ticks,
    engine,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("HOSTED_TEST_DATABASE_URL"),
        reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
    ),
]


class _Chat:
    """The assistant chat as the handler runs it: the generator registers under the turn id and streams until it is
    closed, then unregisters (its end, which ends the turn)."""

    def __init__(self) -> None:
        self.generators: list[ThreadedGenerator] = []

    async def __call__(self, raw_request, assistant_id, background, chat, user, **options):
        generator = ThreadedGenerator(request_uuid=raw_request.state.uuid, conversation_id=CONVERSATION)
        self.generators.append(generator)
        GenerationManager().register(CONVERSATION, generator)

        async def body():
            try:
                while not generator.is_closed():
                    await asyncio.sleep(0.01)
                    yield '{"generated_chunk": "x", "last": false}'
            finally:
                GenerationManager().unregister(CONVERSATION, generator)

        return SimpleNamespace(body_iterator=body())


def _message() -> TurnMessage:
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {"uuid": "req-9"}})
    return TurnMessage(
        conversation_id=CONVERSATION,
        assistant=SimpleNamespace(id="a-1", type="Chat"),
        user=SimpleNamespace(id=READER.id),
        chat=AssistantChatRequest(text="hi"),
        request=request,
    )


@pytest_asyncio.fixture
async def fencing(monkeypatch):
    """A hub expecting the listener, the listener up with ``turn_owner``'s hooks, and ``watch`` running on the hub."""
    monkeypatch.setattr(runtime, "_reconnect_callbacks", [])
    monkeypatch.setattr(runtime, "_down_callbacks", [])
    monkeypatch.setattr(turns, "_TURNS", {})
    turn_owner.register(ASSISTANT_SOURCE)
    hub = WakeHub()
    hub.expects_listener = True
    listener = WakeListener(hub, _connect, on_down=runtime._down_callbacks)
    live_hub.install(hub, asyncio.get_running_loop())
    stop = asyncio.Event()
    await listener.start()
    watcher = asyncio.create_task(turn_owner.watch(hub, stop, ASSISTANT_SOURCE))
    try:
        async with asyncio.timeout(10):
            while not hub.reliable:
                await asyncio.sleep(0.02)
        await asyncio.sleep(0.2)  # the LISTEN is in place and its start-up wake has passed
        yield SimpleNamespace(hub=hub, listener=listener)
    finally:
        stop.set()
        await asyncio.wait_for(watcher, 2)
        live_hub.uninstall(hub)
        await listener.stop()


async def _settled(predicate, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("coalesce", [False, True], ids=["plain", "coalescing"])
async def test_a_listener_loss_fences_the_owned_turn_and_issues_no_other_statement_pg(
    engine,  # noqa: F811 - the shared fixture
    fencing,
    monkeypatch,
    coalesce,
):
    db_engine = engine
    from codemie.rest_api.routers.assistant import execution  # noqa: PLC0415

    chat = _Chat()
    monkeypatch.setattr(execution, "ask_assistant_by_id_admitted", chat)
    lines = await AssistantTurnSender().send(_message())
    reader = asyncio.create_task(_drain(lines))
    [generator] = chat.generators
    turn_id = generator.request_uuid
    assert turns.owned(turn_id).state is turns.TurnState.RUNNING

    monkeypatch.setattr(feed_service, "KEEP_ALIVE_S", TICK_S)
    statements = Statements(db_engine)
    issued: list[str] = []
    event.listen(db_engine, "before_cursor_execute", lambda *args: statements.counting and issued.append(args[2]))
    page_feed = _feed(db_engine, fencing.hub, CountingSource(), coalesce)
    follow_feed = _feed(db_engine, fencing.hub, CountingSource(), coalesce)
    stream = follow_turn(
        follow_feed, Ref(CONVERSATION), READER, FeedCursor(), turn_end_rule(ASSISTANT_SOURCE), asyncio.Event
    )
    try:
        cursor = await _first(page_feed)
        _counts, cursor = await _ticks(statements, page_feed, cursor, 2)
        for _ in range(3):
            assert await anext(stream) == KEEP_ALIVE_LINE  # our turn runs: no frames here
        monkeypatch.setattr(feed_service, "KEEP_ALIVE_S", 5.0)  # the next ticks wait on their re-armed waiters

        async def rest() -> list[str]:
            return [chunk async for chunk in stream]

        paging = asyncio.create_task(page_feed.page(Ref(CONVERSATION), READER, cursor, limit=100, wait=5))
        following = asyncio.create_task(rest())
        await asyncio.sleep(0.2)  # both wait on their waiters (a plain page scanned once first)

        issued.clear()  # the ticks above counted their own scans
        statements.counting = True
        await _drop_listener_connection(fencing.listener)

        with pytest.raises(ListenerDown):
            await asyncio.wait_for(paging, 2)
        assert await asyncio.wait_for(following, 2) == []  # no `last` line, no exception
        await _settled(reader.done)
        await _settled(lambda: turns.owned(turn_id) is None)
        assert generator.is_closed() is True

        assert not live_hub.feed_live(fencing.hub)  # GET /events answers 503 on this check, reading nothing
        new_feed = _feed(db_engine, fencing.hub, CountingSource(), coalesce)  # a new GET /events while the feed is down
        try:
            with pytest.raises(ListenerDown):
                await new_feed.page(Ref(CONVERSATION), READER, FeedCursor(), limit=100, wait=TICK_S)
        finally:
            new_feed.close()
        await asyncio.sleep(0.3)  # anything else the loss set off (watch, the feeds) had its turn
        statements.counting = False

        print(f"\nAC5 statements after the listener loss: {issued}")  # noqa: T201
        assert len(issued) == 1  # the owned turn's end clear, and nothing else
        assert issued[0].lstrip().upper().startswith("UPDATE CONVERSATIONS")
        assert "active_turn_id = " in issued[0]
        with db_engine.begin() as conn:
            row = conn.execute(text("SELECT active_turn_id FROM conversations WHERE id = :c"), {"c": CONVERSATION})
            assert row.scalar_one() is None
    finally:
        statements.counting = False
        await stream.aclose()
        page_feed.close()
        follow_feed.close()
        reader.cancel()


async def _drain(lines) -> list[str]:
    return [line async for line in lines]
