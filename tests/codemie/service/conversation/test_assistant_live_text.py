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

"""The assistant live-text stream: a per-stream tap on the running assistant turn this process owns."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from codemie.core.thread import ThreadedGenerator
from codemie.service.conversation import assistant_live_text, assistant_turns, feed_sources, turns
from codemie.service.conversation.assistant_live_text import AssistantTextStream
from codemie.service.conversation.turns import OwnedTurn, TurnState
from codemie.service.feed_wake import turn_text_key
from codemie.service.generation_manager import GenerationManager
from codemie.service.live_wake.hub import WakeHub

CONVERSATION = "conv-live-text"
TURN = "turn-live-text"


def _chunk(text: str, **extra: object) -> str:
    return json.dumps({"generated_chunk": text, **extra})


def _thought_chunk() -> str:
    return json.dumps({"thought": {"id": "t1", "message": "secret tool output", "author_name": "tool"}})


@pytest.fixture
def conversation():
    return SimpleNamespace(
        id=CONVERSATION, is_workflow_conversation=False, assistant_ids=["a1"], initial_assistant_id="a0"
    )


@pytest.fixture
def hub():
    return WakeHub()


@pytest.fixture
def wakes(monkeypatch):
    woken: list[str] = []
    monkeypatch.setattr(assistant_live_text, "wake_local_threadsafe", woken.append)
    return woken


@pytest.fixture
def owned(monkeypatch):
    table: dict[str, OwnedTurn] = {}
    monkeypatch.setattr(turns, "_TURNS", table)

    def own(turn_id: str = TURN, state: TurnState = TurnState.RUNNING, *, source: str = "assistant", fenced=False):
        table[turn_id] = OwnedTurn(CONVERSATION, source, state, fenced)

    return own


@pytest.fixture
def generator():
    made: list[ThreadedGenerator] = []

    def make(request_id: str = TURN, *, stamped: bool = True) -> ThreadedGenerator:
        gen = ThreadedGenerator(request_uuid=request_id, conversation_id=CONVERSATION)
        if stamped:
            gen.stamper = assistant_turns.frame_stamper(request_id)
        GenerationManager().register(CONVERSATION, gen)
        made.append(gen)
        return gen

    yield make
    for gen in made:
        GenerationManager().unregister(CONVERSATION, gen)


def _texts(item) -> list[str | None]:
    return [frame.generated_chunk for frame in item.chat]


@pytest.mark.parametrize(
    "state, fenced, source",
    [
        (TurnState.HELD, False, "assistant"),
        (TurnState.ENDED, False, "assistant"),
        (TurnState.RUNNING, True, "assistant"),
        (TurnState.RUNNING, False, "minion"),
    ],
)
def test_attach_skips_a_turn_not_running_here(owned, generator, conversation, hub, wakes, state, fenced, source):
    owned(state=state, fenced=fenced, source=source)
    gen = generator()

    stream = AssistantTextStream()

    assert stream.attach(conversation, hub) is None
    assert gen._subscribers == {}
    assert hub._waiters == {}


def test_attach_skips_a_foreign_turn(owned, generator, conversation, hub, wakes):
    gen = generator()  # registered, but no turn of this process

    assert AssistantTextStream().attach(conversation, hub) is None
    assert gen._subscribers == {}


class _Handle:
    """A stream handle (A2A, hedged): registered like a generator, with no ``subscribe``."""

    request_uuid = TURN

    def is_closed(self) -> bool:
        return False


def test_attach_skips_a_generator_without_subscribe(owned, conversation, hub, wakes):
    owned()
    handle = _Handle()
    GenerationManager().register(CONVERSATION, handle)  # type: ignore[arg-type]
    try:
        assert AssistantTextStream().attach(conversation, hub) is None
        assert hub._waiters == {}
    finally:
        GenerationManager().unregister(CONVERSATION, handle)  # type: ignore[arg-type]


def test_attach_arms_the_text_key_before_subscribing(owned, generator, conversation, hub, wakes, monkeypatch):
    owned()
    gen = generator()
    armed_at_subscribe: list[bool] = []
    subscribe = gen.subscribe

    def spy(notify=None):
        armed_at_subscribe.append(turn_text_key(TURN) in hub._waiters)
        return subscribe(notify)

    monkeypatch.setattr(gen, "subscribe", spy)

    armed = AssistantTextStream().attach(conversation, hub)

    assert armed is not None and armed.key == turn_text_key(TURN)
    assert armed_at_subscribe == [True]
    gen.send(_chunk("hi"))
    assert wakes == [turn_text_key(TURN)]


def test_snapshot_returns_the_frames_so_far_with_their_ids(owned, generator, conversation, hub, wakes):
    owned()
    gen = generator()
    gen.history_key = "paused-entry"
    gen.send(_chunk("a"))
    gen.send(_chunk("b"))
    stream = AssistantTextStream()
    stream.attach(conversation, hub)

    item = stream.snapshot()

    assert item is not None
    assert (item.source, item.kind, item.origin, item.seq) == ("assistant", "assistant", "assistant", 0)
    assert item.history_ref == feed_sources.assistant_ref("paused-entry", TURN)
    assert _texts(item) == ["a", "b"]
    assert [frame.frame_id for frame in item.chat] == [f"assistant:{TURN}:0", f"assistant:{TURN}:1"]
    assert stream.snapshot() is None  # given once


def test_snapshot_is_none_with_nothing_sent(owned, generator, conversation, hub, wakes):
    owned()
    generator()
    stream = AssistantTextStream()
    stream.attach(conversation, hub)

    assert stream.snapshot() is None


def test_drain_returns_only_new_chunks_without_blocking(owned, generator, conversation, hub, wakes):
    owned()
    gen = generator()
    gen.send(_chunk("a"))
    stream = AssistantTextStream()
    stream.attach(conversation, hub)
    stream.snapshot()

    assert stream.drain() == (None, False)
    gen.send(_chunk("b"))
    gen.send(_chunk("c"))
    item, closed = stream.drain()

    assert closed is False
    assert item.seq == 1
    assert _texts(item) == ["b", "c"]
    assert [frame.frame_id for frame in item.chat] == [f"assistant:{TURN}:1", f"assistant:{TURN}:2"]
    assert item.history_ref == feed_sources.assistant_ref(None, TURN)
    assert stream.drain() == (None, False)


def test_hidden_output_strips_each_chunk_and_drops_emptied_ones(owned, generator, conversation, hub, wakes):
    owned()
    gen = generator()
    gen.hide_tool_output = True
    gen.send(_thought_chunk())
    gen.send(_chunk("a", thought={"id": "t2", "message": "tool says"}))
    stream = AssistantTextStream()
    stream.attach(conversation, hub)

    item = stream.snapshot()

    assert item.seq == 1
    assert _texts(item) == ["a"]
    assert item.chat[0].thought is None
    assert item.chat[0].frame_id == f"assistant:{TURN}:1"
    gen.send(_thought_chunk())
    assert stream.drain() == (None, False)
    gen.send(_chunk("b"))
    item, _closed = stream.drain()
    assert item.seq == 3 and _texts(item) == ["b"]


def test_recorded_visible_output_is_not_stripped(owned, generator, conversation, hub, wakes, monkeypatch):
    owned()
    gen = generator()
    gen.hide_tool_output = False
    monkeypatch.setattr(assistant_live_text, "is_any_hidden", _fail)
    gen.send(_thought_chunk())
    stream = AssistantTextStream()
    stream.attach(conversation, hub)

    item = stream.snapshot()

    assert item.chat[0].thought is not None


def _fail(_ids):
    raise RuntimeError("lookup failed")


def test_without_a_recorded_flag_a_failing_check_counts_as_hidden(
    owned, generator, conversation, hub, wakes, monkeypatch
):
    owned()
    gen = generator()
    monkeypatch.setattr(assistant_live_text, "is_any_hidden", _fail)
    gen.send(_thought_chunk())
    gen.send(_chunk("a"))
    stream = AssistantTextStream()
    stream.attach(conversation, hub)

    item = stream.snapshot()

    assert _texts(item) == ["a"] and item.seq == 1


def test_without_a_recorded_flag_main_rule_decides_once(owned, generator, conversation, hub, wakes, monkeypatch):
    owned()
    gen = generator()
    asked: list[list] = []

    def check(ids):
        asked.append(list(ids))
        return False

    monkeypatch.setattr(assistant_live_text, "is_any_hidden", check)
    gen.send(_thought_chunk())
    stream = AssistantTextStream()
    stream.attach(conversation, hub)

    item = stream.snapshot()
    gen.send(_thought_chunk())
    stream.drain()

    assert item.chat[0].thought is not None
    assert asked == [["a1", "a0"]]


def test_a_workflow_conversation_is_not_hidden(owned, generator, conversation, hub, wakes, monkeypatch):
    owned()
    gen = generator()
    conversation.is_workflow_conversation = True
    monkeypatch.setattr(assistant_live_text, "is_any_hidden", _fail)
    gen.send(_thought_chunk())
    stream = AssistantTextStream()
    stream.attach(conversation, hub)

    assert stream.snapshot().chat[0].thought is not None


def test_drain_skips_exception_items(owned, generator, conversation, hub, wakes):
    owned()
    gen = generator()
    stream = AssistantTextStream()
    stream.attach(conversation, hub)
    stream.snapshot()
    sub = next(iter(gen._subscribers))
    sub.put(ValueError("boom"))
    gen.send(_chunk("a"))

    item, closed = stream.drain()

    assert closed is False and _texts(item) == ["a"] and item.seq == 0


def test_drain_reports_closed_and_unsubscribes_on_stop(owned, generator, conversation, hub, wakes):
    owned()
    gen = generator()
    stream = AssistantTextStream()
    stream.attach(conversation, hub)
    stream.snapshot()
    gen.send(_chunk("a"))
    gen.close(ValueError("failed"))

    item, closed = stream.drain()

    assert closed is True
    assert _texts(item) == ["a"]
    assert gen._subscribers == {}
    assert wakes[-1] == turn_text_key(TURN)  # close notifies once


def test_close_unsubscribes_and_disarms(owned, generator, conversation, hub, wakes):
    owned()
    gen = generator()
    stream = AssistantTextStream()
    stream.attach(conversation, hub)

    stream.close()

    assert gen._subscribers == {}
    assert hub._waiters.get(turn_text_key(TURN)) in (None, set())
    stream.close()  # safe to repeat


def test_attach_again_on_the_same_turn_rearms_without_resubscribing(owned, generator, conversation, hub, wakes):
    owned()
    gen = generator()
    stream = AssistantTextStream()
    first = stream.attach(conversation, hub)
    hub.disarm(first)

    again = stream.attach(conversation, hub)

    assert again is not None and again.key == turn_text_key(TURN)
    assert len(gen._subscribers) == 1


def test_a_changed_owned_turn_closes_the_old_subscription(owned, generator, conversation, hub, wakes, monkeypatch):
    owned()
    old = generator()
    stream = AssistantTextStream()
    stream.attach(conversation, hub)
    turns._TURNS.clear()
    owned("turn-next")
    new = generator("turn-next")

    armed = stream.attach(conversation, hub)

    assert old._subscribers == {}
    assert hub._waiters.get(turn_text_key(TURN)) in (None, set())
    assert armed is not None and armed.key == turn_text_key("turn-next")
    assert len(new._subscribers) == 1


def test_attach_closes_the_subscription_when_the_turn_left(owned, generator, conversation, hub, wakes, monkeypatch):
    owned()
    gen = generator()
    stream = AssistantTextStream()
    stream.attach(conversation, hub)
    turns._TURNS.clear()

    assert stream.attach(conversation, hub) is None
    assert gen._subscribers == {}


def test_the_assistant_registry_entry_opens_a_stream():
    source = assistant_turns.AssistantFeedSource()

    assert isinstance(source.open(), AssistantTextStream)
    assert feed_sources.stream_opener(source) is not None
    assert feed_sources.stream_opener(SimpleNamespace(page=None, wake_keys=None)) is None


def test_the_fallback_is_resolved_in_snapshot_never_in_drain(owned, generator, conversation, hub, wakes, monkeypatch):
    owned()
    gen = generator()
    asked: list[list] = []

    def check(ids):
        asked.append(list(ids))
        return False

    monkeypatch.setattr(assistant_live_text, "is_any_hidden", check)
    stream = AssistantTextStream()
    stream.attach(conversation, hub)

    assert stream.snapshot() is None  # nothing sent yet: the usual case at the registration wake
    assert len(asked) == 1  # decided here, inside the scan's to_thread

    monkeypatch.setattr(assistant_live_text, "is_any_hidden", _fail_loudly)
    gen.send(_thought_chunk())
    item, _closed = stream.drain()  # on the loop: no database read

    assert item.chat[0].thought is not None


def _fail_loudly(_ids):
    raise AssertionError("is_any_hidden called from drain")


def test_drain_before_any_snapshot_hides_without_a_lookup(owned, generator, conversation, hub, wakes, monkeypatch):
    owned()
    gen = generator()
    asked: list[list] = []
    monkeypatch.setattr(assistant_live_text, "is_any_hidden", lambda ids: asked.append(list(ids)) or False)
    stream = AssistantTextStream()
    stream.attach(conversation, hub)
    gen.send(_thought_chunk())
    gen.send(_chunk("a"))

    item, _closed = stream.drain()

    assert asked == []
    assert _texts(item) == ["a"] and item.chat[0].thought is None


def test_a_flag_recorded_after_the_first_decision_strips_the_later_chunks(
    owned, generator, conversation, hub, wakes, monkeypatch
):
    # The route records the effective decision (e.g. a hidden pinned version under a visible master) only after
    # the generator registered and the tap already served frames with the fallback.
    owned()
    gen = generator()
    monkeypatch.setattr(assistant_live_text, "is_any_hidden", lambda _ids: False)
    gen.send(_chunk("early", thought={"id": "t0", "message": "visible by the fallback"}))
    stream = AssistantTextStream()
    stream.attach(conversation, hub)
    assert stream.snapshot().chat[0].thought is not None

    gen.hide_tool_output = True
    gen.send(_thought_chunk())
    gen.send(_chunk("late", thought={"id": "t2", "message": "secret", "author_name": "tool"}, debug={"x": 1}))
    item, _closed = stream.drain()

    assert _texts(item) == ["late"]
    assert all(frame.thought is None for frame in item.chat)
    assert all(getattr(frame, "debug", None) is None for frame in item.chat)


def test_an_owner_ref_conversation_without_assistant_ids_counts_as_hidden(owned, generator, hub, wakes, monkeypatch):
    # ``/events`` loads ``find_owner_ref``: no assistant_ids, so a hidden assistant reached by handoff is unknown.
    owned()
    gen = generator()
    owner_ref = SimpleNamespace(
        id=CONVERSATION, is_workflow_conversation=False, assistant_ids=[], initial_assistant_id="a0"
    )
    monkeypatch.setattr(assistant_live_text, "is_any_hidden", lambda _ids: False)
    gen.send(_thought_chunk())
    gen.send(_chunk("a"))
    stream = AssistantTextStream()
    stream.attach(owner_ref, hub)

    item = stream.snapshot()

    assert _texts(item) == ["a"] and item.chat[0].thought is None


def test_drain_of_a_detached_stream_reports_no_close():
    assert AssistantTextStream().drain() == (None, False)
