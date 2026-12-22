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

"""GET /v1/conversations/{conversation_id}/events: SSE framing, resume by Last-Event-ID or cursor, owner and READ,
cursor rules, proxy headers, keep-alives and decision items sent once per change."""

from __future__ import annotations

import asyncio
import contextlib
import json

import pytest
from fastapi.testclient import TestClient

from codemie.chains.base import StreamedGenerationResult
from codemie.core.tool_call_pending import ToolCallPendingEvent
from codemie.rest_api.main import app
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.routers.conversation import events as events_router
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.conversation import assistant_turns, decisions, feed_sources, turns
from codemie.service.conversation.decisions import DecisionFeedItem, PendingDecision, RequestedBy
from codemie.service.conversation.feed_cursor import FeedCursor, decode_cursor, encode_cursor
from codemie.service.conversation.feed_service import FeedPage
from codemie.service.conversation.feed_sources import SourcePage, SourceState, TurnFramesItem, merge_state, state_marker
from codemie.service.live_wake import hub as live_hub, runtime as live_runtime
from codemie.service.live_wake.hub import WakeHub

client = TestClient(app)
OWNER = User(id="u-owner", username="owner", name="Owner")
STRANGER = User(id="u-other", username="other", name="Other")
URL = "/v1/conversations/c-1/events"
# A cursor that already saw the idle state.
IDLE_MARKER = state_marker(merge_state({}))


def _at(position: int | None = None, conversation_id: str | None = "c-1", **kwargs) -> str:
    positions = {} if position is None else {"codeminion": position}
    return encode_cursor(FeedCursor(positions=positions, **kwargs), conversation_id)


class FakeSource:
    """One frame after the given position; none when ``empty``."""

    def __init__(self, empty: bool = False) -> None:
        self.empty = empty

    def wake_keys(self, conversation):
        return []

    def page(self, conversation, reader, position, limit):
        if self.empty:
            return SourcePage(position=position)
        position = (position or 0) + 1
        item = TurnFramesItem(
            source="codeminion",
            history_ref={"kind": "codeminion", "ref": "s-1:0"},
            seq=position,
            time="2026-12-01T00:00:00Z",
            kind="agent.update",
            origin="agent",
            chat=[StreamedGenerationResult(generated_chunk="hi")],
        )
        return SourcePage(items=[item], position=position, state=SourceState(reply="running", can_stop=True))


def parse(body: str) -> tuple[list[dict], list[str]]:
    """The SSE events (field -> value) and the comment lines of a body."""
    events, comments = [], []
    for block in body.split("\n\n"):
        fields: dict = {}
        for line in block.splitlines():
            if line.startswith(":"):
                comments.append(line)
                continue
            name, _, value = line.partition(": ")
            fields[name] = value
        if fields:
            events.append(fields)
    return events, comments


@pytest.fixture
def as_user():
    def _as(user: User) -> None:
        app.dependency_overrides[authenticate] = lambda: user

    yield _as
    app.dependency_overrides = {}


@pytest.fixture(autouse=True)
def one_page(monkeypatch):
    """One source, no decision, a live feed (a reliable hub), a shutdown event not yet set and a stream that ends
    after its first page. The shutdown event is the module's own (``runtime.shutdown`` returns it): ``FeedService``
    binds that function as its default, so patching the function would not reach the feed, and a ``runtime.stop``
    in an earlier test on this worker leaves the module's event set."""
    monkeypatch.setattr(live_hub, "_hub", WakeHub())
    monkeypatch.setattr(live_runtime, "_shutdown", asyncio.Event())
    monkeypatch.setattr(feed_sources, "_SOURCES", {"codeminion": FakeSource()})
    monkeypatch.setattr(
        decisions.DecisionService,
        "open_items",
        lambda self, conversation, reader: decisions.OpenItems([], db_now=None, read_at=0.0),
    )
    monkeypatch.setattr(
        decisions.DecisionService, "closed_since", lambda self, conversation, reader, seen, db_now=None: []
    )
    monkeypatch.setattr(events_router, "STREAM_MAX_S", 0.0)


@pytest.fixture
def stored(monkeypatch):
    rows = {"c-1": Conversation(id="c-1", conversation_id="c-1", user_id=OWNER.id)}
    monkeypatch.setattr(Conversation, "find_owner_ref", classmethod(lambda cls, id_: rows.get(id_)))
    return rows


def test_owner_gets_one_sse_event_per_item_with_the_cursor_as_id(as_user, stored):
    as_user(OWNER)

    response = client.get(URL)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.text.startswith("retry: 3000\n\n")
    events, _ = parse(response.text)
    frames = [event for event in events if event.get("event") == "turn_frames"]
    assert len(frames) == 1
    item = json.loads(frames[0]["data"])
    assert (item["type"], item["seq"]) == ("turn_frames", 1)
    assert item["chat"][0]["frame_id"] == "codeminion:1:0"
    assert decode_cursor(frames[0]["id"], "c-1").positions == {"codeminion": 1}


def test_a_stream_with_no_cursor_starts_with_the_conversation_state(as_user, stored):
    as_user(OWNER)

    events, _ = parse(client.get(URL).text)

    typed = [event for event in events if "event" in event]
    assert [event["event"] for event in typed] == ["conversation_state", "turn_frames"]
    state = json.loads(typed[0]["data"])["state"]
    assert (state["reply"], state["can_stop"], state["input"]) == ("running", True, "message")
    assert set(state["sources"]) == {"codeminion"}


@pytest.mark.parametrize(("stop_requested", "expected"), [(False, (True, "running")), (True, (False, "stopping"))])
def test_the_assistant_source_sends_its_state_from_the_turn_columns_and_no_frames(
    as_user, stored, monkeypatch, stop_requested, expected
):
    """AC10: ``/events`` carries the assistant ``conversation_state`` read from the columns and no assistant frames."""
    as_user(OWNER)
    row = turns.TurnRow("c-1", "r-1", "assistant", 7, stop_requested)
    monkeypatch.setattr(feed_sources, "_SOURCES", {"assistant": assistant_turns.AssistantFeedSource()})
    monkeypatch.setattr(turns, "read", lambda conversation_id: row)
    monkeypatch.setattr(turns, "alive", lambda checked: checked is row)

    events, _ = parse(client.get(URL).text)

    typed = [event for event in events if "event" in event]
    assert [event["event"] for event in typed] == ["conversation_state"]
    state = json.loads(typed[0]["data"])["state"]
    assistant = state["sources"]["assistant"]
    assert (state["reply"], state["can_stop"]) == ("running", expected[0])
    assert (assistant["reply"], assistant["can_stop"], assistant["status"]) == ("running", *expected)


def test_last_event_id_resumes_after_its_cursor(as_user, stored):
    as_user(OWNER)

    response = client.get(URL, headers={"Last-Event-ID": _at(6)})

    events, _ = parse(response.text)
    frame = next(event for event in events if event.get("event") == "turn_frames")
    assert json.loads(frame["data"])["seq"] == 7
    assert decode_cursor(frame["id"], "c-1").positions == {"codeminion": 7}


def test_the_cursor_query_resumes_and_last_event_id_wins_over_it(as_user, stored):
    as_user(OWNER)
    query = {"cursor": _at(2)}

    by_query = parse(client.get(URL, params=query).text)[0]
    both = parse(client.get(URL, params=query, headers={"Last-Event-ID": _at(9)}).text)[0]

    assert json.loads(by_query[-1]["data"])["seq"] == 3
    assert json.loads(both[-1]["data"])["seq"] == 10


def test_a_page_with_nothing_new_is_a_keep_alive_comment(as_user, stored, monkeypatch):
    as_user(OWNER)
    monkeypatch.setattr(feed_sources, "_SOURCES", {"codeminion": FakeSource(empty=True)})

    events, comments = parse(client.get(URL, headers={"Last-Event-ID": _at(state_marker=IDLE_MARKER)}).text)

    assert [event for event in events if "event" in event] == []
    assert comments == [": keep-alive"]


def test_missing_conversation_is_404(as_user, stored):
    as_user(OWNER)

    assert client.get("/v1/conversations/c-missing/events").status_code == 404


def test_non_owner_is_404(as_user, stored):
    as_user(STRANGER)

    assert client.get(URL).status_code == 404


def test_denied_read_is_403(as_user, stored, monkeypatch):
    as_user(OWNER)
    monkeypatch.setattr(events_router.Ability, "can", lambda self, action, instance: False)

    assert client.get(URL).status_code == 403


@pytest.mark.parametrize(
    "cursor",
    [
        "!!not-base64!!",
        "AA",
        _at(6, "c-2"),  # another conversation's cursor
        _at(6, None),  # bound to no conversation
    ],
)
@pytest.mark.parametrize("where", ["query", "header"])
def test_malformed_or_foreign_cursor_is_422(as_user, stored, cursor, where):
    as_user(OWNER)
    kwargs = {"params": {"cursor": cursor}} if where == "query" else {"headers": {"Last-Event-ID": cursor}}

    assert client.get(URL, **kwargs).status_code == 422


def test_the_cursor_is_checked_after_access(as_user, stored):
    as_user(STRANGER)

    assert client.get(URL, headers={"Last-Event-ID": "!!"}).status_code == 404


def _decision(state: str) -> DecisionFeedItem:
    return DecisionFeedItem(
        item=PendingDecision(
            item_id="codeminion:ap-1",
            requested_by=RequestedBy(kind="codeminion", id="a-1", name="Minion"),
            card=ToolCallPendingEvent(pending_tool_call_id="ap-1", tool_name="http", tool_args={}),
            state=state,
            updated_at="2026-12-01T00:00:00Z",
        )
    )


class PagedService:
    """Hands out ``pages`` in order, then sets the shutdown event."""

    def __init__(self, pages: list[list], shutdown: asyncio.Event) -> None:
        self.pages = pages
        self.shutdown = shutdown
        self.cursor = 0

    async def page(self, conversation, reader, cursor, limit, wait):
        self.cursor += 1
        items = self.pages.pop(0)
        if not self.pages:
            self.shutdown.set()
        return FeedPage(items, FeedCursor(positions={"codeminion": self.cursor}))

    def close(self) -> None:
        pass


@pytest.mark.asyncio
async def test_an_open_decision_is_sent_again_only_when_it_changes(monkeypatch):
    shutdown = asyncio.Event()
    monkeypatch.setattr(events_router, "STREAM_MAX_S", 60.0)
    monkeypatch.setattr(live_runtime, "_shutdown", shutdown)
    pending = _decision("pending")
    service = PagedService([[pending], [pending], [_decision("approved")]], shutdown)

    body = "".join(
        [
            chunk
            async for chunk in events_router.conversation_events(
                Conversation(id="c-1", conversation_id="c-1"), OWNER, FeedCursor(), service
            )
        ]
    )

    events, comments = parse(body)
    shown = [json.loads(event["data"])["item"]["state"] for event in events if event.get("event") == "decision"]
    assert shown == ["pending", "approved"]
    assert comments == [": keep-alive"]


async def _streamed(monkeypatch, cursor: FeedCursor, pages: list[list]) -> list[str]:
    shutdown = asyncio.Event()
    monkeypatch.setattr(events_router, "STREAM_MAX_S", 60.0)
    monkeypatch.setattr(live_runtime, "_shutdown", shutdown)
    service = PagedService(pages, shutdown)
    body = "".join(
        [
            chunk
            async for chunk in events_router.conversation_events(
                Conversation(id="c-1", conversation_id="c-1"), OWNER, cursor, service
            )
        ]
    )
    events, _ = parse(body)
    return [json.loads(event["data"])["item"]["state"] for event in events if event.get("event") == "decision"]


@pytest.mark.asyncio
async def test_a_cursor_holding_an_open_approval_does_not_resend_it_and_sends_its_later_change(monkeypatch):
    """CR-015: the cursor of ``include_live`` seeds the stream with the open approval the page already shows."""
    cursor = FeedCursor(decision_states={"codeminion:ap-1": "pending"})
    pending = _decision("pending")

    shown = await _streamed(monkeypatch, cursor, [[pending], [pending], [_decision("approved")]])

    assert shown == ["approved"]  # the first batch repeats what the cursor holds; only the change is sent


@pytest.mark.asyncio
async def test_a_stream_without_a_seeded_cursor_sends_the_open_approval_first(monkeypatch):
    shown = await _streamed(monkeypatch, FeedCursor(), [[_decision("pending")], [_decision("approved")]])

    assert shown == ["pending", "approved"]


@pytest.mark.parametrize("hub", [None, "unreliable"])
def test_a_feed_that_is_not_live_is_503_before_any_read(as_user, monkeypatch, hub):
    """AC2: no hub, or one whose listener is down, refuses the stream with a retry hint and reads nothing."""
    as_user(OWNER)
    if hub is None:
        monkeypatch.setattr(live_hub, "_hub", None)
    else:
        down = WakeHub()
        down.expects_listener = True
        monkeypatch.setattr(live_hub, "_hub", down)
    reads = []
    monkeypatch.setattr(Conversation, "find_owner_ref", classmethod(lambda cls, id_: reads.append(id_)))

    response = client.get(URL)

    assert response.status_code == 503
    assert response.json() == {"error": "events_unavailable", "retry_after": 2}
    assert response.headers["retry-after"] == "2"
    assert reads == []


async def _body(monkeypatch, hub: WakeHub, detach: bool, shutdown: asyncio.Event | None = None) -> str:
    monkeypatch.setattr(events_router, "STREAM_MAX_S", 60.0)
    if shutdown is not None:
        monkeypatch.setattr(live_runtime, "_shutdown", shutdown)
    monkeypatch.setattr(feed_sources, "_SOURCES", {"codeminion": FakeSource(empty=True)})
    stream = events_router.conversation_events(
        Conversation(id="c-1", conversation_id="c-1"), OWNER, decode_cursor(_at(state_marker=IDLE_MARKER), "c-1")
    )
    chunks = [await anext(stream)]  # the retry hint
    task = asyncio.ensure_future(_collect(stream))
    await asyncio.wait_for(_waiting(hub), 5)
    if detach:
        hub.detach_sender(clear_queue=False)
    else:
        shutdown.set()
    return "".join(chunks + await asyncio.wait_for(task, 5))


async def _waiting(hub: WakeHub) -> None:
    """Until the stream has armed its waiters, i.e. it waits on its page."""
    while not hub._waiters:
        await asyncio.sleep(0)


async def _collect(stream) -> list[str]:
    return [chunk async for chunk in stream]


@pytest.mark.asyncio
async def test_an_open_stream_whose_listener_goes_down_sends_one_resync_and_ends(monkeypatch):
    """AC3: the resync event carries no id, so the client reconnects with its last real event id."""
    hub = WakeHub()
    hub.expects_listener = True
    hub.attach_sender()
    monkeypatch.setattr(live_hub, "_hub", hub)

    body = await _body(monkeypatch, hub, detach=True)

    assert body == 'retry: 3000\n\nevent: resync\ndata: {"reason":"listener_down"}\n\n'


@pytest.mark.asyncio
async def test_a_shutdown_ends_the_stream_with_no_resync(monkeypatch):
    hub = WakeHub()
    monkeypatch.setattr(live_hub, "_hub", hub)

    body = await _body(monkeypatch, hub, detach=False, shutdown=asyncio.Event())

    assert "resync" not in body


# --- the running assistant turn's live text on the pod that owns it (AC1, AC3, AC4) ----------------------------------

LIVE_TURN = "r-live"


@pytest.fixture
def live_turn(monkeypatch):
    """``c-1`` runs an assistant turn: the turn columns say so, and (unless ``foreign``) this process owns it with a
    stamped generator; the local wake reaches the test's loop."""
    from codemie.core.thread import ThreadedGenerator
    from codemie.service.conversation.turns import OwnedTurn, TurnState
    from codemie.service.generation_manager import GenerationManager

    row = turns.TurnRow("c-1", LIVE_TURN, "assistant", 7, False)
    monkeypatch.setattr(feed_sources, "_SOURCES", {"assistant": assistant_turns.AssistantFeedSource()})
    monkeypatch.setattr(turns, "read", lambda conversation_id: row)
    monkeypatch.setattr(turns, "alive", lambda checked: checked is row)
    monkeypatch.setattr(events_router, "STREAM_MAX_S", 60.0)
    gen = ThreadedGenerator(request_uuid=LIVE_TURN, conversation_id="c-1")
    gen.stamper = assistant_turns.frame_stamper(LIVE_TURN)
    GenerationManager().register("c-1", gen)

    def own(owned: bool = True) -> ThreadedGenerator:
        monkeypatch.setattr(live_hub, "_loop", asyncio.get_running_loop())
        table = {LIVE_TURN: OwnedTurn("c-1", "assistant", TurnState.RUNNING)} if owned else {}
        monkeypatch.setattr(turns, "_TURNS", table)
        return gen

    yield own
    GenerationManager().unregister("c-1", gen)


def _say(text: str, **extra) -> str:
    return json.dumps({"generated_chunk": text, **extra})


def _sent_frames(chunks: list[str]) -> list[dict]:
    events, _ = parse("".join(chunks))
    return [
        frame for event in events if event.get("event") == "turn_frames" for frame in json.loads(event["data"])["chat"]
    ]


def _events_of(chunks: list[str]) -> list[str]:
    events, _ = parse("".join(chunks))
    return [event["event"] for event in events if "event" in event]


def _sent_lines(gen) -> list[dict]:
    return [json.loads(line) for chunk in gen._history_chunks for line in chunk.splitlines() if line.strip()]


def _open_stream():
    return events_router.conversation_events(Conversation(id="c-1", conversation_id="c-1"), OWNER, FeedCursor())


@pytest.mark.asyncio
async def test_events_mid_turn_sends_the_snapshot_then_the_live_frames_as_sent(live_turn):
    gen = live_turn()
    gen.hide_tool_output = False
    gen.send(_say("a"))
    gen.send(_say("b"))
    stream = _open_stream()
    try:
        chunks = [await anext(stream), await anext(stream)]  # the retry hint, the first page
        assert _events_of(chunks) == ["conversation_state", "turn_frames"]
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, gen.send, _say("c"))
        chunks.append(await asyncio.wait_for(anext(stream), 5))

        def two():
            gen.send(_say("d"))
            gen.send(_say("e"))

        loop.call_later(0.05, two)
        chunks.append(await asyncio.wait_for(anext(stream), 5))
        while len(_sent_frames(chunks)) < 5:
            chunks.append(await asyncio.wait_for(anext(stream), 5))
    finally:
        await stream.aclose()

    frames = _sent_frames(chunks)
    lines = _sent_lines(gen)
    assert [(frame["generated_chunk"], frame["frame_id"]) for frame in frames] == [
        (line["generated_chunk"], line["frame_id"]) for line in lines
    ]
    assert [frame["frame_id"] for frame in frames] == [f"assistant:{LIVE_TURN}:{n}" for n in range(5)]
    events, _ = parse("".join(chunks))
    refs = {json.loads(event["data"])["history_ref"]["ref"] for event in events if event.get("event") == "turn_frames"}
    assert refs == {LIVE_TURN}
    assert gen._subscribers == {}  # the stream's end closed its tap


@pytest.mark.asyncio
async def test_events_for_a_turn_of_another_process_sends_only_the_state(live_turn):
    gen = live_turn(owned=False)
    gen.send(_say("a"))
    stream = _open_stream()
    try:
        chunks = [await anext(stream), await anext(stream)]
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, gen.send, _say("b"))
        waiting = asyncio.ensure_future(anext(stream))
        done, _ = await asyncio.wait({waiting}, timeout=0.3)
        assert not done  # no chunk wake on a foreign turn
        waiting.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiting
    finally:
        await stream.aclose()

    assert _events_of(chunks) == ["conversation_state"]
    assert gen._subscribers == {}


def _fail(_ids):
    raise RuntimeError("lookup failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [True, None], ids=["recorded_hidden", "failing_fallback_check"])
async def test_events_of_a_hidden_assistant_match_the_stripped_send_stream(live_turn, monkeypatch, recorded):
    from codemie.service.assistant.tool_output_visibility import strip_chunk
    from codemie.service.conversation import assistant_live_text

    monkeypatch.setattr(assistant_live_text, "is_any_hidden", _fail)
    gen = live_turn()
    gen.hide_tool_output = recorded
    thought_only = json.dumps({"thought": {"id": "t1", "message": "tool output", "author_name": "tool"}})
    gen.send(thought_only)
    gen.send(_say("a", thought={"id": "t2", "message": "tool says"}, debug={"x": 1}))
    stream = _open_stream()
    try:
        chunks = [await anext(stream), await anext(stream)]
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, gen.send, thought_only)
        loop.call_later(0.1, gen.send, _say("b"))
        chunks.append(await asyncio.wait_for(anext(stream), 5))
    finally:
        await stream.aclose()

    stripped = [
        json.loads(line)
        for chunk in gen._history_chunks
        if (kept := strip_chunk(chunk)) is not None
        for line in kept.splitlines()
        if line.strip()
    ]
    frames = _sent_frames(chunks)
    assert [(frame["generated_chunk"], frame["frame_id"]) for frame in frames] == [
        (line["generated_chunk"], line["frame_id"]) for line in stripped
    ]
    assert all(frame.get("thought") is None and frame.get("debug") is None for frame in frames)
