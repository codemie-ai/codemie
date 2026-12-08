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

"""``turn_owner``: the owner pod's reaction to a turn-stop hint and to a listener reconnect (sqlite rows, the real
``GenerationManager`` and ``WakeHub``). Only the turns this pod claimed (``turns.owned_here``) are ever touched."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import event, text
from starlette.requests import Request

from codemie.clients.postgres import PostgresClient
from codemie.core.models import AssistantChatRequest
from codemie.core.thread import ThreadedGenerator
from codemie.rest_api.models.conversation import Conversation
from codemie.service.conversation import turn_owner, turns
from codemie.service.conversation.assistant_turns import AssistantTurnSender
from codemie.service.conversation.turn_senders import TurnMessage
from codemie.service.feed_wake import turn_stop_key
from codemie.service.generation_manager import GenerationManager
from codemie.service.live_wake import runtime
from codemie.service.live_wake.hub import WakeHub
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

SOURCE = "assistant"
SECOND_SOURCE = "minion"
OWNER = 7
OTHER_POD = 8


@pytest.fixture
def engine(monkeypatch):
    engine = constrained_sqlite_engine()
    Conversation.__table__.create(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO conversations (id, conversation_id) VALUES ('c-1', 'c-1'), ('c-2', 'c-2'), ('c-3', 'c-3')"
        )
    monkeypatch.setattr(PostgresClient, "get_engine", lambda: engine)
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    monkeypatch.setattr(turns, "_LIVENESS", {})
    monkeypatch.setattr(turns, "_TURNS", {})


@pytest.fixture
def generations():
    started: list[tuple[str, ThreadedGenerator]] = []

    def run(conversation_id: str, request_id: str) -> ThreadedGenerator:
        generator = ThreadedGenerator(request_uuid=request_id, conversation_id=conversation_id)
        GenerationManager().register(conversation_id, generator)
        started.append((conversation_id, generator))
        return generator

    yield run
    for conversation_id, _ in started:
        GenerationManager().abort(conversation_id)


@pytest_asyncio.fixture
async def hub() -> AsyncIterator[WakeHub]:
    """A hub with the owner's waiter running on it (a short re-arm so a new turn is armed quickly)."""
    wake_hub = WakeHub()
    stop = asyncio.Event()
    task = asyncio.create_task(turn_owner.watch(wake_hub, stop, SOURCE, rearm=0.02))
    yield wake_hub
    stop.set()
    await asyncio.wait_for(task, 1)


def _row(engine, conversation_id: str) -> tuple:
    with engine.begin() as connection:
        return tuple(
            connection.execute(
                text("SELECT active_turn_id, active_turn_owner, turn_stop_requested FROM conversations WHERE id = :c"),
                {"c": conversation_id},
            ).one()
        )


def _flag(engine, conversation_id: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE conversations SET turn_stop_requested = 1 WHERE id = :c"), {"c": conversation_id}
        )


def _take_over(engine, conversation_id: str, turn_id: str) -> None:
    """Another pod cleared the turn and claimed a new one (this pod's listener heard nothing)."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE conversations SET active_turn_id = :t, active_turn_source = 'assistant',"
                " active_turn_owner = :o, turn_stop_requested = 0 WHERE id = :c"
            ),
            {"t": turn_id, "o": OTHER_POD, "c": conversation_id},
        )


async def _settled(predicate, timeout: float = 1.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


def _claim(conversation_id: str, request_id: str, hold: bool = False, source: str = SOURCE) -> None:
    turns.claim(conversation_id, request_id, source, OWNER, hold=hold)


async def test_a_stop_wake_aborts_the_owned_generation_whose_row_is_flagged(engine, generations, hub):
    _claim("c-1", "r-1")
    generator = generations("c-1", "r-1")
    await asyncio.sleep(0.05)  # the waiter armed the new turn

    _flag(engine, "c-1")
    hub.wake(turn_stop_key("c-1"))

    await _settled(generator.is_closed)


async def test_a_stop_wake_aborts_the_owned_generation_whose_row_holds_another_turn(engine, generations, hub):
    _claim("c-1", "r-1")
    generator = generations("c-1", "r-1")
    await asyncio.sleep(0.05)

    _take_over(engine, "c-1", "r-other")
    hub.wake(turn_stop_key("c-1"))

    await _settled(generator.is_closed)
    assert _row(engine, "c-1") == ("r-other", OTHER_POD, 0)


async def test_a_stop_that_landed_before_the_turn_was_armed_is_seen_on_first_sight(engine, generations, hub):
    _claim("c-1", "r-1")
    generator = generations("c-1", "r-1")
    _flag(engine, "c-1")  # no wake reaches the waiter: the row alone tells

    await _settled(generator.is_closed)


async def test_wake_all_with_unchanged_rows_aborts_nothing(engine, generations, hub):
    _claim("c-1", "r-1")
    _claim("c-2", "r-2")
    running = [generations("c-1", "r-1"), generations("c-2", "r-2")]
    await asyncio.sleep(0.05)

    hub.wake_all()
    await asyncio.sleep(0.1)

    assert [generator.is_closed() for generator in running] == [False, False]
    assert _row(engine, "c-1") == ("r-1", OWNER, 0)
    assert turns.owned_here() == {"r-1": "c-1", "r-2": "c-2"}


async def test_a_flagged_turn_with_no_generation_here_is_cleared_on_its_stop_wake(engine, hub):
    _claim("c-1", "r-1")  # the client went before the generation registered
    await asyncio.sleep(0.05)

    _flag(engine, "c-1")
    hub.wake(turn_stop_key("c-1"))

    await _settled(lambda: _row(engine, "c-1") == (None, None, 0))
    assert turns.owned_here() == {}


async def test_the_sweep_aborts_flagged_and_taken_over_turns_only(engine, generations):
    _claim("c-1", "r-1")
    _claim("c-2", "r-2")
    _claim("c-3", "r-3")
    flagged, taken, unchanged = generations("c-1", "r-1"), generations("c-2", "r-2"), generations("c-3", "r-3")
    _flag(engine, "c-1")
    _take_over(engine, "c-2", "r-other")

    await turn_owner.sweep(SOURCE)

    assert [flagged.is_closed(), taken.is_closed(), unchanged.is_closed()] == [True, True, False]
    assert _row(engine, "c-2") == ("r-other", OTHER_POD, 0)
    assert _row(engine, "c-3") == ("r-3", OWNER, 0)


async def test_overlap_another_pod_cleared_and_claimed_while_the_listener_was_down(engine, generations):
    """AC6: the first turn's generation is aborted on reconnect, the new turn of the other pod is left alone."""
    _claim("c-1", "r-first")
    first = generations("c-1", "r-first")
    with engine.begin() as connection:
        connection.execute(text("UPDATE conversations SET active_turn_id = NULL WHERE id = 'c-1'"))
    _take_over(engine, "c-1", "r-second")

    await turn_owner.sweep(SOURCE)

    assert first.is_closed() is True
    assert _row(engine, "c-1") == ("r-second", OTHER_POD, 0)


async def test_the_sweep_clears_an_unchanged_row_whose_request_runs_no_generation_here(engine):
    _claim("c-1", "r-1")

    await turn_owner.sweep(SOURCE)

    assert _row(engine, "c-1") == (None, None, 0)
    assert turns.owned_here() == {}


async def test_the_sweep_forgets_a_taken_over_turn_with_no_generation_here_without_touching_the_row(engine):
    _claim("c-1", "r-1")
    _take_over(engine, "c-1", "r-other")

    await turn_owner.sweep(SOURCE)

    assert _row(engine, "c-1") == ("r-other", OTHER_POD, 0)
    assert turns.owned_here() == {}


async def test_the_sweep_never_aborts_generations_that_claimed_no_turn(engine, generations):
    """AC16: the legacy route and the public resume run without a turn; only owned request ids are aborted."""
    _claim("c-1", "r-1")
    owned = generations("c-1", "r-1")
    legacy_same_conversation = generations("c-1", "r-legacy")
    legacy_elsewhere = generations("c-2", "r-resume")
    _flag(engine, "c-1")
    _flag(engine, "c-2")

    await turn_owner.sweep(SOURCE)

    assert [owned.is_closed(), legacy_same_conversation.is_closed(), legacy_elsewhere.is_closed()] == [
        True,
        False,
        False,
    ]


async def test_a_held_turn_is_neither_cleared_nor_forgotten_until_its_sender_releases_it(engine, generations):
    """CR-006: between the claim and its generation's registration the sender holds the turn; a stop or a reconnect in
    that window leaves it to the sender (which aborts the generation once it registers)."""
    _claim("c-1", "r-1", hold=True)
    _claim("c-2", "r-2", hold=True)
    _flag(engine, "c-1")
    try:
        await turn_owner.sweep(SOURCE)

        assert _row(engine, "c-1") == ("r-1", OWNER, 1)
        assert _row(engine, "c-2") == ("r-2", OWNER, 0)
        assert turns.owned_here() == {"r-1": "c-1", "r-2": "c-2"}
    finally:
        turns.release("r-1")
        turns.release("r-2")

    await turn_owner.sweep(SOURCE)

    assert _row(engine, "c-1") == (None, None, 0)
    assert turns.owned_here() == {}


async def test_a_held_turn_is_left_alone_on_its_stop_wake(engine, hub):
    _claim("c-1", "r-1", hold=True)
    try:
        await asyncio.sleep(0.05)
        _flag(engine, "c-1")
        hub.wake(turn_stop_key("c-1"))
        await asyncio.sleep(0.1)

        assert _row(engine, "c-1") == ("r-1", OWNER, 1)
        assert turns.owned_here() == {"r-1": "c-1"}
    finally:
        turns.release("r-1")


async def test_register_runs_the_sweep_of_its_source_on_every_reconnect(monkeypatch, engine):
    monkeypatch.setattr(runtime, "_reconnect_callbacks", [])
    monkeypatch.setattr(runtime, "_down_callbacks", [])

    turn_owner.register(SOURCE)
    turn_owner.register(SOURCE)

    assert len(runtime._reconnect_callbacks) == 1
    _claim("c-1", "r-1")
    _claim("c-2", "r-2", source=SECOND_SOURCE)
    await runtime._reconnect_callbacks[0]()
    assert turns.owned_here() == {"r-2": "c-2"}  # the assistant sweep cleared its own turn only


async def test_start_runs_the_waiter_on_the_current_hub_until_shutdown(monkeypatch):
    monkeypatch.setattr(runtime, "_reconnect_callbacks", [])
    await runtime.start(listen=False)
    try:
        task = turn_owner.start(SOURCE)
        assert task is not None and not task.done()
    finally:
        await runtime.stop()
    await asyncio.wait_for(task, 1)


async def test_start_without_a_hub_starts_nothing():
    assert turn_owner.start(SOURCE) is None


async def test_an_ended_turn_whose_clear_failed_is_cleared_by_the_sweep(engine):
    """Its end came but the clear did not commit: the entry stays ``ended`` and the next sweep clears the row."""
    _claim("c-1", "r-1")

    def fail(_db, _key):
        raise RuntimeError("database down")

    with patch.object(turns, "mark", fail), pytest.raises(RuntimeError):
        turns.end("c-1", "r-1")

    assert turns.owned("r-1").state is turns.TurnState.ENDED
    await turn_owner.sweep(SOURCE)

    assert _row(engine, "c-1") == (None, None, 0)
    assert turns.owned("r-1") is None


def _fail_end(conversation_id: str, request_id: str) -> None:
    def fail(_db, _key):
        raise RuntimeError("database down")

    with patch.object(turns, "mark", fail), pytest.raises(RuntimeError):
        turns.end(conversation_id, request_id)


async def test_an_ended_turn_whose_clear_failed_is_cleared_by_a_later_watch_round(engine, hub, monkeypatch):
    """AC8: no listener reconnect; the next round retries the clear of the ended entry, under the lock timeout."""
    timeouts: list[int | None] = []
    clear = turns.clear

    def clear_spy(conversation_id, turn_id, **options):
        timeouts.append(options.get("lock_timeout_ms"))
        return clear(conversation_id, turn_id, **options)

    _claim("c-1", "r-1")
    _fail_end("c-1", "r-1")
    monkeypatch.setattr(turns, "clear", clear_spy)

    await _settled(lambda: turns.owned("r-1") is None)  # forgotten once the retried clear committed
    assert _row(engine, "c-1") == (None, None, 0)
    assert timeouts and set(timeouts) == {turn_owner.RETRY_LOCK_TIMEOUT_MS}


async def test_an_ended_turn_whose_row_holds_another_turn_is_forgotten_by_a_watch_round(engine, hub):
    _claim("c-1", "r-1")
    _fail_end("c-1", "r-1")
    _take_over(engine, "c-1", "r-other")

    await _settled(lambda: turns.owned("r-1") is None)
    assert _row(engine, "c-1") == ("r-other", OTHER_POD, 0)


async def test_a_running_turn_is_not_cleared_by_the_watch_retry(engine, hub):
    _claim("c-1", "r-1")
    await asyncio.sleep(0.1)

    assert _row(engine, "c-1") == ("r-1", OWNER, 0)


async def test_a_second_sources_turns_are_never_settled_or_retried(engine, generations, hub):
    """AC9: the assistant owner neither aborts, clears nor retries a registered second source's turns."""
    turns.register_liveness(SECOND_SOURCE, lambda _row: True)
    _claim("c-1", "r-1", source=SECOND_SOURCE)
    other = generations("c-1", "r-1")
    _claim("c-2", "r-2", source=SECOND_SOURCE)
    _fail_end("c-2", "r-2")
    await asyncio.sleep(0.05)

    _flag(engine, "c-1")
    hub.wake(turn_stop_key("c-1"))
    await asyncio.sleep(0.1)
    await turn_owner.sweep(SOURCE)

    assert other.is_closed() is False
    assert _row(engine, "c-1") == ("r-1", OWNER, 1)
    assert _row(engine, "c-2") == ("r-2", OWNER, 0)
    assert turns.owned_here(SECOND_SOURCE) == {"r-1": "c-1", "r-2": "c-2"}


class _A2AChat:
    """An A2A or hedged assistant: it streams without registering a generator. ``endless`` streams until cancelled."""

    def __init__(self, endless: bool) -> None:
        self.endless = endless
        self.request_ids: list[str] = []

    async def __call__(self, raw_request, assistant_id, background, chat, user, **options):
        self.request_ids.append(raw_request.state.uuid)
        endless = self.endless

        async def body():
            yield '{"generated_chunk": "one", "last": false}'
            while endless:
                await asyncio.sleep(0.01)
            yield '{"generated_chunk": "two", "last": true}'

        return SimpleNamespace(body_iterator=body())


def _a2a_message(conversation_id: str) -> TurnMessage:
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {"uuid": "req-9"}})
    return TurnMessage(
        conversation_id=conversation_id,
        assistant=SimpleNamespace(id="a-1", type="A2A"),
        user=SimpleNamespace(id="u-1"),
        chat=AssistantChatRequest(text="hi"),
        request=request,
    )


async def test_stop_during_a2a_answer_ends_stream_and_frees_turn(engine, hub, monkeypatch):
    """AC11: a stream that registers no generator is registered as a stream handle and released: the settle on the
    stop flag closes it, the stream ends, the row is idle at once and the next send is not refused."""
    from codemie.rest_api.routers.assistant import execution  # noqa: PLC0415

    assistant = _A2AChat(endless=True)
    monkeypatch.setattr(execution, "ask_assistant_by_id_admitted", assistant)
    lines = await AssistantTurnSender().send(_a2a_message("c-1"))
    reader = asyncio.create_task(_drain(lines))
    await asyncio.sleep(0.05)  # the reader runs; the waiter armed the turn
    [request_id] = assistant.request_ids
    assert GenerationManager().has_request("c-1", request_id)
    assert turns.owned(request_id).state is turns.TurnState.RUNNING

    _flag(engine, "c-1")
    hub.wake(turn_stop_key("c-1"))

    await _settled(reader.done)
    assert _row(engine, "c-1") == (None, None, 0)
    assert turns.owned(request_id) is None
    assert not GenerationManager().has_request("c-1", request_id)

    monkeypatch.setattr(execution, "ask_assistant_by_id_admitted", _A2AChat(endless=False))
    assert len(await _drain(await AssistantTurnSender().send(_a2a_message("c-1")))) == 2  # no 409
    assert _row(engine, "c-1") == (None, None, 0)


async def _drain(lines) -> list[str]:
    return [line async for line in lines]


# --- fencing on a listener connection loss ---------------------------------------------------------------------------


@pytest.fixture
def fence(monkeypatch):
    """The fencing callback ``register`` adds to the listener's ``on_down`` hooks."""
    monkeypatch.setattr(runtime, "_reconnect_callbacks", [])
    monkeypatch.setattr(runtime, "_down_callbacks", [])
    turn_owner.register(SOURCE)
    turn_owner.register(SOURCE)
    assert len(runtime._down_callbacks) == 1
    return runtime._down_callbacks[0]


def _statements(engine) -> list[str]:
    issued: list[str] = []
    event.listen(engine, "before_cursor_execute", lambda *args: issued.append(args[2]))
    return issued


async def test_a_listener_loss_aborts_the_running_generations_of_the_source_with_no_statement(
    engine, generations, fence
):
    _claim("c-1", "r-1")
    _claim("c-2", "r-2", source=SECOND_SOURCE)
    mine = generations("c-1", "r-1")
    other = generations("c-2", "r-2")
    unclaimed = generations("c-3", "r-legacy")  # a generation that claimed no turn
    issued = _statements(engine)

    await fence()

    assert mine.is_closed() is True
    assert other.is_closed() is False and unclaimed.is_closed() is False
    assert issued == []  # the abort reads nothing; the turn's end clear comes with its generation's end
    assert turns.owned("r-1").fenced is True and turns.owned("r-2").fenced is False


async def test_a_listener_loss_ends_a_held_a2a_stream_and_frees_its_turn(engine, fence, monkeypatch):
    from codemie.rest_api.routers.assistant import execution  # noqa: PLC0415

    assistant = _A2AChat(endless=True)
    monkeypatch.setattr(execution, "ask_assistant_by_id_admitted", assistant)
    lines = await AssistantTurnSender().send(_a2a_message("c-1"))
    reader = asyncio.create_task(_drain(lines))
    await asyncio.sleep(0.05)
    [request_id] = assistant.request_ids

    await fence()

    await _settled(reader.done)
    await _settled(lambda: turns.owned(request_id) is None)
    assert _row(engine, "c-1") == (None, None, 0)
    assert not GenerationManager().has_request("c-1", request_id)


class _FencedWhileStarting:
    """An assistant whose start sees the listener connection lost (the fence runs) before its generator registers."""

    def __init__(self, fence) -> None:
        self.fence = fence
        self.generators: list[ThreadedGenerator] = []

    async def __call__(self, raw_request, assistant_id, background, chat, user, **options):
        request_id = raw_request.state.uuid
        await self.fence()
        generator = ThreadedGenerator(request_uuid=request_id, conversation_id="c-1")
        self.generators.append(generator)
        GenerationManager().register("c-1", generator)

        async def body():
            try:
                while not generator.is_closed():
                    await asyncio.sleep(0.01)
                    yield '{"generated_chunk": "x", "last": false}'
            finally:
                GenerationManager().unregister("c-1", generator)

        return SimpleNamespace(body_iterator=body())


async def test_a_turn_starting_when_the_listener_connection_is_lost_is_aborted_once_it_registers(
    engine, fence, monkeypatch
):
    from codemie.rest_api.routers.assistant import execution  # noqa: PLC0415

    assistant = _FencedWhileStarting(fence)
    monkeypatch.setattr(execution, "ask_assistant_by_id_admitted", assistant)

    lines = await AssistantTurnSender().send(_a2a_message("c-1"))

    [generator] = assistant.generators
    assert generator.is_closed() is True
    await _drain(lines)
    await _settled(lambda: _row(engine, "c-1") == (None, None, 0))


async def test_the_waiter_runs_no_settle_when_the_listener_detaches(engine, generations, hub, monkeypatch):
    """The hub's ``down`` wakes no waiter: a detach alone never makes ``watch`` re-read a row."""
    _claim("c-1", "r-1")
    generator = generations("c-1", "r-1")
    await asyncio.sleep(0.05)  # the waiter saw the turn
    reads: list[str] = []
    monkeypatch.setattr(turns, "read", lambda conversation_id: reads.append(conversation_id))
    _flag(engine, "c-1")

    hub.detach_sender(clear_queue=False)
    await asyncio.sleep(0.1)

    assert reads == []
    assert generator.is_closed() is False


async def test_a_stop_aborts_a_held_generation_that_opted_in_and_leaves_the_turn_held(engine, generations, hub):
    """A2A waits for its first frame inside the start, with the turn held: its stop must not wait for the release."""
    _claim("c-1", "r-1", hold=True)
    _claim("c-2", "r-2", hold=True)
    opted_in = generations("c-1", "r-1")
    opted_in.abort_when_held = True
    standard = generations("c-2", "r-2")
    try:
        await asyncio.sleep(0.05)
        _flag(engine, "c-1")
        _flag(engine, "c-2")
        hub.wake(turn_stop_key("c-1"))
        hub.wake(turn_stop_key("c-2"))

        await _settled(opted_in.is_closed)
        await asyncio.sleep(0.1)

        assert standard.is_closed() is False  # a held standard turn is not aborted
        assert turns.owned("r-1").state is turns.TurnState.HELD  # not released: the sender releases it
        assert _row(engine, "c-2") == ("r-2", OWNER, 1)
    finally:
        turns.release("r-1")
        turns.release("r-2")


async def test_a_settle_after_the_stop_abort_clears_the_row_while_the_aborted_worker_still_runs(engine, generations):
    """Pins ``_settle`` against the A2A reader's bounded wait for its remote worker: the abort discards the generator
    from the registry, so the next settle of the flagged row (another wake or a reconnect sweep) clears the row
    before the reader's ``unregister``; without one, the row is held until that ``unregister`` (409 window)."""
    _claim("c-1", "r-1")
    generator = generations("c-1", "r-1")  # the worker never unregisters here
    _flag(engine, "c-1")

    turn_owner._settle("c-1", ["r-1"], clear_idle=False)
    assert generator.is_closed() and _row(engine, "c-1") == ("r-1", OWNER, 1)

    turn_owner._settle("c-1", ["r-1"], clear_idle=False)
    assert _row(engine, "c-1") == (None, None, 0)
