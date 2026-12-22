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

"""The conversation feed's page assembly and long poll: arm before scan, the conversation state first when it changed,
return at once with items, else wait until a wake, an approval lapse or the end of the wait; an idle tick reads
nothing, and a hub that is absent or not reliable ends the call with ``ListenerDown``."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio

from codemie.chains.base import StreamedGenerationResult
from codemie.core.tool_call_pending import ToolCallPendingEvent
from codemie.service.conversation.decisions import DecisionFeedItem, OpenItems, PendingDecision, RequestedBy
from codemie.service.conversation.feed_cursor import FeedCursor
from codemie.service.conversation.feed_service import (
    KEEP_ALIVE_LINE,
    FeedService,
    ListenerDown,
    follow_turn,
    turn_end_rule,
)
from codemie.service.conversation.feed_sources import (
    ConversationStateItem,
    SourcePage,
    SourceState,
    TurnFramesItem,
    merge_state,
    state_marker,
)
from codemie.service.feed_wake import conversation_key
from codemie.service.live_wake.hub import WakeHub

pytestmark = pytest.mark.asyncio


@dataclass
class Ref:
    id: str


CONVERSATION = Ref("c-1")
READER = Ref("u-1")
# A cursor that already saw the idle state: a page then carries no state item until the state changes.
QUIET = FeedCursor(state_marker=state_marker(merge_state({})))


def _frame(seq: int) -> TurnFramesItem:
    return TurnFramesItem(
        source="fake",
        history_ref={"kind": "codeminion", "ref": "s-1:0"},
        seq=seq,
        time="2026-12-01T00:00:00Z",
        kind="agent.message",
        origin="agent",
        chat=[StreamedGenerationResult(generated="hi")],
    )


class FakeSource:
    """Frames appear once ``ready`` is set; every scan advances the position by one; ``state`` is its state."""

    def __init__(self, keys=("session:s-1",)) -> None:
        self.keys = list(keys)
        self.ready = False
        self.scans = 0
        self.key_reads = 0
        self.on_scan = None
        self.on_wake_keys = None
        self.state: SourceState | None = None

    def wake_keys(self, conversation):
        self.key_reads += 1
        if self.on_wake_keys is not None:
            self.on_wake_keys(self)
        return self.keys

    def page(self, conversation, reader, position, limit):
        self.scans += 1
        if self.on_scan is not None:
            self.on_scan(self)
        position = (position or 0) + 1
        return SourcePage(items=[_frame(position)] if self.ready else [], position=position, state=self.state)


_NEW_HUB = object()


def _service(source, hub=_NEW_HUB, shutdown=None, decisions=None, with_state=True, coalesce=False) -> FeedService:
    """A service on ``hub`` (a fresh reliable hub by default; None for no hub)."""
    hub = WakeHub() if hub is _NEW_HUB else hub
    return FeedService(
        sources=lambda: {"fake": source} if source is not None else {},
        decisions=lambda: decisions or FakeDecisions(),
        hub=lambda: hub,
        shutdown=lambda: shutdown or asyncio.Event(),
        with_state=with_state,
        coalesce=coalesce,
    )


def _unreliable_hub() -> WakeHub:
    """A hub that expects a cross-process listener which is not up."""
    hub = WakeHub()
    hub.expects_listener = True
    return hub


async def test_returns_at_once_when_items_exist():
    source = FakeSource()
    source.ready = True
    began = time.monotonic()

    page = await _service(source, WakeHub()).page(CONVERSATION, READER, QUIET, limit=100, wait=5)

    assert [item.seq for item in page.items] == [1]
    assert page.cursor.positions == {"fake": 1}
    assert time.monotonic() - began < 1


async def test_the_conversation_state_comes_first_and_again_only_on_a_change():
    source = FakeSource()
    source.ready = True
    source.state = SourceState(reply="running", can_stop=True, status="running")
    service = _service(source)

    first = await service.page(CONVERSATION, READER, FeedCursor(), limit=100, wait=0)

    assert [item.type for item in first.items] == ["conversation_state", "turn_frames"]
    state = first.items[0]
    assert isinstance(state, ConversationStateItem)
    assert (state.state.reply, state.state.can_stop, state.state.input) == ("running", True, "message")
    assert state.state.sources == {"fake": source.state}
    assert first.cursor.state_marker == state_marker(state.state)

    same = await service.page(CONVERSATION, READER, first.cursor, limit=100, wait=0)
    assert [item.type for item in same.items] == ["turn_frames"]

    source.state = SourceState(reply="idle", status="finished")
    changed = await service.page(CONVERSATION, READER, same.cursor, limit=100, wait=0)
    assert [item.type for item in changed.items] == ["conversation_state", "turn_frames"]
    assert changed.items[0].state.reply == "idle"


async def test_a_pending_decision_makes_an_idle_conversation_waiting():
    decisions = FakeDecisions([_decision("assistant:a1")])

    page = await _service(None, decisions=decisions).page(CONVERSATION, READER, FeedCursor(), limit=100, wait=0)

    assert page.items[0].type == "conversation_state"
    assert page.items[0].state.reply == "waiting"


async def test_without_state_no_state_item_is_sent():
    source = FakeSource()
    source.ready = True
    source.state = SourceState(reply="running")

    page = await _service(source, with_state=False).page(CONVERSATION, READER, FeedCursor(), limit=100, wait=0)

    assert [item.type for item in page.items] == ["turn_frames"]
    assert page.cursor.state_marker is None


async def test_each_source_continues_from_its_own_position():
    one, two = FakeSource(), FakeSource()
    service = FeedService(
        sources=lambda: {"one": one, "two": two},
        decisions=FakeDecisions,
        hub=WakeHub,
        shutdown=asyncio.Event,
    )

    page = await service.page(CONVERSATION, READER, replace(QUIET, positions={"one": 7}), limit=100, wait=0)

    assert page.cursor.positions == {"one": 8, "two": 1}


async def test_wait_zero_returns_an_empty_page_with_the_cursor_advanced():
    source = FakeSource()

    page = await _service(source).page(CONVERSATION, READER, replace(QUIET, positions={"fake": 4}), limit=100, wait=0)

    assert page.items == []
    assert page.cursor.positions == {"fake": 5}
    assert source.scans == 1


async def test_a_wake_during_the_first_scan_is_not_lost():
    hub = WakeHub()
    source = FakeSource()

    def commit_during_scan(src):
        if src.scans == 1:  # the commit lands between the scan's read and the wait
            src.ready = True
            hub.wake("session:s-1")

    source.on_scan = commit_during_scan
    began = time.monotonic()

    page = await _service(source, hub).page(CONVERSATION, READER, QUIET, limit=100, wait=5)

    assert time.monotonic() - began < 1
    assert len(page.items) == 1
    assert hub._waiters == {}


async def test_a_conversation_key_wake_ends_the_wait():
    hub = WakeHub()
    source = FakeSource(keys=())
    service = _service(source, hub)
    waiting = asyncio.create_task(service.page(CONVERSATION, READER, QUIET, limit=100, wait=5))
    await asyncio.sleep(0.1)
    source.ready = True

    hub.wake(conversation_key("c-1"))

    page = await asyncio.wait_for(waiting, 1)
    assert len(page.items) == 1


async def test_another_conversations_wake_does_not_end_the_wait():
    hub = WakeHub()
    source = FakeSource()
    service = _service(source, hub)
    began = time.monotonic()
    waiting = asyncio.create_task(service.page(CONVERSATION, READER, QUIET, limit=100, wait=0.5))
    await asyncio.sleep(0.1)

    hub.wake(conversation_key("c-2"))
    hub.wake("session:s-2")

    page = await waiting
    assert page.items == []
    assert time.monotonic() - began >= 0.45  # ran to the end of `wait`
    assert source.scans == 1  # the first scan only: the end of `wait` reads nothing


async def test_a_reliable_hub_does_not_rescan_while_idle():
    source = FakeSource()

    page = await _service(source, WakeHub()).page(CONVERSATION, READER, QUIET, limit=100, wait=0.4)

    assert page.items == []
    assert source.scans == 1  # the first scan; no re-scan in between and none at the end of `wait`


async def test_a_hub_whose_listener_is_up_is_reliable():
    hub = _unreliable_hub()
    hub.attach_sender()
    source = FakeSource()

    page = await _service(source, hub).page(CONVERSATION, READER, QUIET, limit=100, wait=0.4)

    assert page.items == []
    assert source.scans == 1


@pytest.mark.parametrize("wait", [0, 5])
@pytest.mark.parametrize("hub", [None, _unreliable_hub()], ids=["absent", "unreliable"])
async def test_a_hub_that_is_absent_or_not_reliable_raises_without_a_scan(hub, wait):
    source = FakeSource()

    with pytest.raises(ListenerDown):
        await asyncio.wait_for(_service(source, hub).page(CONVERSATION, READER, QUIET, limit=100, wait=wait), 1)

    assert source.scans == 0
    assert source.key_reads == 0


@pytest.mark.parametrize("hub", [None, _unreliable_hub()], ids=["absent", "unreliable"])
async def test_shutdown_wins_over_listener_down(hub):
    shutdown = asyncio.Event()
    shutdown.set()
    source = FakeSource()
    source.ready = True

    page = await _service(source, hub, shutdown=shutdown).page(CONVERSATION, READER, QUIET, limit=100, wait=5)

    assert [item.seq for item in page.items] == [1]  # the page as before: the stream ends quietly


@pytest.mark.parametrize("coalesce", [False, True])
async def test_a_detach_during_a_wait_raises_promptly(coalesce):
    hub = _unreliable_hub()
    hub.attach_sender()
    source = FakeSource()
    service = _service(source, hub, coalesce=coalesce)
    waiting = asyncio.create_task(service.page(CONVERSATION, READER, QUIET, limit=100, wait=5))
    await asyncio.sleep(0.1)
    began = time.monotonic()

    hub.detach_sender(clear_queue=False)

    with pytest.raises(ListenerDown):
        await asyncio.wait_for(waiting, 1)
    assert time.monotonic() - began < 0.5
    assert source.scans == 1  # no scan after the wait
    service.close()
    assert hub._waiters == {}


@pytest.mark.parametrize("coalesce", [False, True])
async def test_a_detach_while_waiting_on_kept_waiters_raises_without_a_scan(coalesce):
    hub = _unreliable_hub()
    hub.attach_sender()
    source = FakeSource()
    service = _service(source, hub, coalesce=coalesce)
    await service.page(CONVERSATION, READER, QUIET, limit=100, wait=0.1)  # an idle tick: keeps its waiters
    waiting = asyncio.create_task(service.page(CONVERSATION, READER, QUIET, limit=100, wait=5))
    await asyncio.sleep(0.1)

    hub.detach_sender(clear_queue=False)

    with pytest.raises(ListenerDown):
        await asyncio.wait_for(waiting, 1)
    assert source.scans == 1
    service.close()
    assert hub._waiters == {}


async def test_a_session_created_during_key_discovery_wakes_the_call():
    hub = WakeHub()
    source = FakeSource()
    seen = []

    def created(src):  # a session is created while the keys are discovered: its key is new, the conversation marked
        if src.key_reads == 1:
            src.keys = ["session:s-1", "session:s-2"]
            hub.wake(conversation_key(CONVERSATION.id))

    def scanned(src):
        seen.append(set(hub._waiters))
        src.ready = src.scans >= 2

    source.on_wake_keys = created
    source.on_scan = scanned
    service = _service(source, hub)
    began = time.monotonic()

    page = await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)

    assert time.monotonic() - began < 2
    assert [item.seq for item in page.items] == [2]
    assert {"session:s-2", conversation_key(CONVERSATION.id)} <= seen[0]  # the new key is armed for the first wait
    service.close()


async def test_a_failed_key_discovery_releases_the_conversation_waiter_it_armed():
    hub = WakeHub()
    source = FakeSource()

    def failed(src):
        raise RuntimeError("discovery failed")

    source.on_wake_keys = failed
    service = _service(source, hub)

    with pytest.raises(RuntimeError):
        await service.page(CONVERSATION, READER, QUIET, limit=100, wait=0.1)

    assert not hub._waiters
    service.close()


async def test_key_discovery_rescans_at_most_once_per_pass():
    hub = WakeHub()
    source = FakeSource()
    reads_at_scan = []
    source.on_wake_keys = lambda src: hub.wake(conversation_key(CONVERSATION.id))  # marked on every discovery
    source.on_scan = lambda src: reads_at_scan.append(src.key_reads)
    service = _service(source, hub)

    await service.page(CONVERSATION, READER, QUIET, limit=100, wait=0.1)

    assert reads_at_scan[0] == 2  # one discovery, one extra after the conversation waiter fired; no more
    service.close()


@pytest.mark.parametrize("coalesce", [False, True])
async def test_an_idle_tick_keeps_its_waiters_and_the_next_reads_nothing(coalesce):
    hub = WakeHub()
    source = FakeSource()
    service = _service(source, hub, coalesce=coalesce)
    cursor = replace(QUIET, positions={"fake": 4})

    first = await service.page(CONVERSATION, READER, cursor, limit=100, wait=0.1)

    assert first.items == []
    assert (source.scans, source.key_reads) == (1, 1)
    assert set(hub._waiters) == {conversation_key(CONVERSATION.id), "session:s-1"}  # re-armed and kept

    for _ in range(3):
        idle = await service.page(CONVERSATION, READER, first.cursor, limit=100, wait=0.1)
        assert idle == first.__class__([], first.cursor)
    assert (source.scans, source.key_reads) == (1, 1)  # no scan, no wake key read
    assert set(hub._waiters) == {conversation_key(CONVERSATION.id), "session:s-1"}

    source.ready = True
    hub.wake("session:s-1")
    woken = await service.page(CONVERSATION, READER, first.cursor, limit=100, wait=5)

    assert [item.seq for item in woken.items] == [6]
    assert (source.scans, source.key_reads) == (2, 2)  # one scan for the wake; its keys read for it
    service.close()
    assert hub._waiters == {}


async def test_shutdown_ends_the_wait():
    shutdown = asyncio.Event()
    service = _service(FakeSource(), WakeHub(), shutdown=shutdown)
    waiting = asyncio.create_task(service.page(CONVERSATION, READER, QUIET, limit=100, wait=5))
    await asyncio.sleep(0.1)

    shutdown.set()

    page = await asyncio.wait_for(waiting, 1)
    assert page.items == []


async def test_no_live_source_gives_an_empty_page_and_keeps_the_cursor():
    cursor = replace(QUIET, positions={"gone": 3})

    page = await _service(None, WakeHub()).page(CONVERSATION, READER, cursor, limit=100, wait=0)

    assert page.items == []
    assert page.cursor == cursor


# --- decision items -------------------------------------------------------------------------------------------------


def _decision(
    item_id: str, state: str = "pending", kind: str = "assistant", expires_at: str | None = None
) -> PendingDecision:
    return PendingDecision(
        item_id=item_id,
        requested_by=RequestedBy(kind=kind, id="r-1", name="Requester"),
        card=ToolCallPendingEvent(pending_tool_call_id=f"call-{item_id}", tool_name="write_file", tool_args={}),
        state=state,
        updated_at="2026-12-01T00:00:00Z",
        expires_at=expires_at,
    )


def _opened(items) -> OpenItems:
    """The open set as a read at the real time returns it (the fakes' database clock is the real one)."""
    return OpenItems(list(items), db_now=datetime.now(UTC).replace(tzinfo=None), read_at=time.monotonic())


class FakeDecisions:
    """``open`` is the open set; ``closed`` maps an id to its final item, reported when it is among the seen ids."""

    def __init__(self, open_items=(), closed=None, fail=False) -> None:
        self.open = list(open_items)
        self.closed = dict(closed or {})
        self.fail = fail
        self.asked: list[set[str]] = []

    def open_items(self, conversation, reader):
        if self.fail:
            raise RuntimeError("db down")
        return _opened(self.open)

    def closed_since(self, conversation, reader, seen_ids, db_now=None):
        if self.fail:
            raise RuntimeError("db down")
        self.asked.append(set(seen_ids))
        return [self.closed[i] for i in sorted(seen_ids) if i in self.closed]


def _ids(page) -> list[tuple[str, str]]:
    return [(item.item.item_id, item.item.state) for item in page.items if item.type == "decision"]


async def test_a_page_is_live_items_then_open_decisions_then_the_closed_since_the_cursor():
    source = FakeSource()
    source.ready = True
    decisions = FakeDecisions(
        [_decision("assistant:a1"), _decision("codeminion:m1", kind="codeminion")],
        closed={"assistant:a0": _decision("assistant:a0", "closed")},
    )
    cursor = FeedCursor(seen_decision_ids=("assistant:a0", "assistant:a1"))

    page = await _service(source, decisions=decisions).page(CONVERSATION, READER, cursor, limit=100, wait=0)

    assert [item.type for item in page.items] == [
        "conversation_state",
        "turn_frames",
        "decision",
        "decision",
        "decision",
    ]
    assert _ids(page) == [("assistant:a1", "pending"), ("codeminion:m1", "pending"), ("assistant:a0", "closed")]
    # a1 and m1 are open; a0 was reported closed and is dropped; only the seen ids that left the open set are asked.
    assert page.cursor.seen_decision_ids == ("assistant:a1", "codeminion:m1")
    assert decisions.asked == [{"assistant:a0"}]


async def test_both_kinds_yield_the_same_item_shape():
    decisions = FakeDecisions([_decision("assistant:a1"), _decision("codeminion:m1", kind="codeminion")])

    page = await _service(None, decisions=decisions, with_state=False).page(
        CONVERSATION, READER, FeedCursor(), limit=100, wait=0
    )

    assert all(isinstance(item, DecisionFeedItem) for item in page.items)
    assert {tuple(item.model_dump(mode="json")) for item in page.items} == {("type", "item")}


async def test_unchanged_open_decisions_do_not_end_the_wait_but_ride_on_a_page_that_returns_at_once():
    hub = WakeHub()
    decisions = FakeDecisions([_decision("assistant:a1")])
    service = _service(FakeSource(), hub, decisions=decisions)
    first = await service.page(CONVERSATION, READER, FeedCursor(), limit=100, wait=5)
    assert _ids(first) == [("assistant:a1", "pending")]  # a new open item ends the wait at once
    began = time.monotonic()

    idle = await service.page(CONVERSATION, READER, first.cursor, limit=100, wait=0.3)

    assert time.monotonic() - began >= 0.25  # the unchanged open item did not end the wait
    assert idle.items == []  # the wait ended idle: no scan after it, so nothing rides on the page

    again = await service.page(CONVERSATION, READER, idle.cursor, limit=100, wait=0)

    assert _ids(again) == [("assistant:a1", "pending")]  # a scanned page carries the open item
    service.close()


async def test_a_changed_open_item_ends_the_wait_on_its_wake():
    hub = WakeHub()
    assistant = FakeDecisions([_decision("assistant:a1")])
    service = _service(FakeSource(), hub, decisions=assistant)
    first = await service.page(CONVERSATION, READER, FeedCursor(), limit=100, wait=0)
    waiting = asyncio.create_task(service.page(CONVERSATION, READER, first.cursor, limit=100, wait=5))
    await asyncio.sleep(0.1)

    assistant.open = [_decision("assistant:a1", "approved")]
    hub.wake(conversation_key(CONVERSATION.id))

    page = await asyncio.wait_for(waiting, 1)
    assert _ids(page) == [("assistant:a1", "approved")]


class ClockStampedDecisions(FakeDecisions):
    """``updated_at`` moves on every call while the state does not."""

    def open_items(self, conversation, reader):
        return _opened(item.model_copy(update={"updated_at": f"{time.monotonic()}"}) for item in self.open)


async def test_a_moving_updated_at_alone_does_not_end_the_wait_but_a_state_change_does():
    hub = WakeHub()
    assistant = ClockStampedDecisions([_decision("assistant:a1")])
    service = _service(FakeSource(), hub, decisions=assistant)
    first = await service.page(CONVERSATION, READER, FeedCursor(), limit=100, wait=0)

    async def churn():
        for _ in range(5):
            await asyncio.sleep(0.15)
            hub.wake(conversation_key(CONVERSATION.id))  # each wake re-scans; only updated_at moved

    churning = asyncio.create_task(churn())
    began = time.monotonic()
    quiet = await service.page(CONVERSATION, READER, first.cursor, limit=100, wait=1.2)
    await churning

    assert time.monotonic() - began >= 1.0  # no early return on timestamp churn
    assert quiet.items == []

    waiting = asyncio.create_task(service.page(CONVERSATION, READER, quiet.cursor, limit=100, wait=5))
    await asyncio.sleep(0.1)
    assistant.open = [_decision("assistant:a1", "approved")]
    hub.wake(conversation_key(CONVERSATION.id))

    page = await asyncio.wait_for(waiting, 1)
    assert _ids(page) == [("assistant:a1", "approved")]


async def test_a_reliable_hub_wakes_at_the_next_approval_lapse_with_no_write():
    expires = (datetime.now(UTC) + timedelta(seconds=0.4)).isoformat()
    minion = FakeDecisions([_decision("codeminion:m1", "approved", kind="codeminion", expires_at=expires)])
    service = _service(FakeSource(), WakeHub(), decisions=minion)
    first = await service.page(CONVERSATION, READER, FeedCursor(), limit=100, wait=0)
    waiting = asyncio.create_task(service.page(CONVERSATION, READER, first.cursor, limit=100, wait=5))
    await asyncio.sleep(0.1)

    # expires_at passes: no commit, no wake; the approval just leaves the open set.
    minion.open = []
    minion.closed = {"codeminion:m1": _decision("codeminion:m1", "expired", kind="codeminion")}

    page = await asyncio.wait_for(waiting, 1.5)
    assert _ids(page) == [("codeminion:m1", "expired")]
    assert page.cursor.seen_decision_ids == ()


async def test_a_failing_decision_read_is_skipped_and_keeps_the_seen_ids():
    cursor = FeedCursor(seen_decision_ids=("assistant:a1",))

    page = await _service(None, decisions=FakeDecisions(fail=True)).page(
        CONVERSATION, READER, cursor, limit=100, wait=0
    )

    assert _ids(page) == []
    assert page.cursor.seen_decision_ids == ("assistant:a1",)


# --- coalescing (review AR-8) ---------------------------------------------------------------------------------------


def _coalescing(source, hub) -> FeedService:
    return FeedService(
        sources=lambda: {"fake": source},
        decisions=lambda: FakeDecisions(),
        hub=lambda: hub,
        shutdown=asyncio.Event,
        coalesce=True,
    )


async def test_after_a_page_with_items_the_next_call_waits_for_a_wake_before_it_scans():
    source = FakeSource()
    source.ready = True
    hub = WakeHub()
    service = _coalescing(source, hub)
    first = await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)
    assert source.scans == 1

    async def wake_later():
        await asyncio.sleep(0.2)
        assert source.scans == 1  # no immediate re-scan after the page that returned items
        hub.wake(conversation_key(CONVERSATION.id))

    waking = asyncio.create_task(wake_later())
    began = time.monotonic()
    second = await service.page(CONVERSATION, READER, first.cursor, limit=100, wait=5)
    await waking

    assert source.scans == 2
    assert 0.15 < time.monotonic() - began < 2
    assert [item.seq for item in second.items] == [2]
    service.close()
    assert hub._waiters == {}


async def test_a_wake_between_two_calls_is_not_lost():
    """A commit landing after a page returned sets a kept waiter: the next call scans at once."""
    source = FakeSource()
    source.ready = True
    hub = WakeHub()
    service = _coalescing(source, hub)
    first = await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)
    hub.wake(conversation_key(CONVERSATION.id))
    began = time.monotonic()

    await service.page(CONVERSATION, READER, first.cursor, limit=100, wait=5)

    assert time.monotonic() - began < 0.5
    assert source.scans == 2
    service.close()


async def test_a_session_that_appears_while_the_call_waits_is_woken_by_its_own_key_afterwards():
    """A feed opened before the chat's session exists waits on the conversation key alone; the session's creation wakes
    it, and the session's own key must be armed from then on (the first turn of a new chat)."""
    source = FakeSource(keys=[])
    hub = WakeHub()
    service = _coalescing(source, hub)
    service_state = SourceState(reply="running", status="working")

    async def session_appears():
        await asyncio.sleep(0.1)
        source.keys = ["session:s-1"]  # the row exists now
        source.state = service_state
        hub.wake(conversation_key(CONVERSATION.id))  # the creation marks the conversation key

    creating = asyncio.create_task(session_appears())
    first = await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)
    await creating
    assert first.items[0].type == "conversation_state"
    assert first.items[0].state.reply == "running"

    async def session_ends():
        await asyncio.sleep(0.1)
        source.state = SourceState(reply="idle", status="working")
        hub.wake("session:s-1")  # a write of the session row

    ending = asyncio.create_task(session_ends())
    began = time.monotonic()
    second = await service.page(CONVERSATION, READER, first.cursor, limit=100, wait=5)
    await ending

    assert time.monotonic() - began < 2
    assert second.items[0].type == "conversation_state"
    assert second.items[0].state.reply == "idle"
    service.close()


async def test_a_full_page_keeps_nothing_so_the_rest_is_read_at_once():
    source = FakeSource()
    source.ready = True
    hub = WakeHub()
    service = _coalescing(source, hub)
    first = await service.page(CONVERSATION, READER, QUIET, limit=1, wait=5)
    began = time.monotonic()

    await service.page(CONVERSATION, READER, first.cursor, limit=1, wait=5)

    assert time.monotonic() - began < 0.5
    assert source.scans == 2
    service.close()


async def test_without_coalescing_every_call_scans_at_once():
    source = FakeSource()
    source.ready = True
    hub = WakeHub()
    service = _service(source, hub)
    first = await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)

    await service.page(CONVERSATION, READER, first.cursor, limit=100, wait=5)

    assert source.scans == 2
    assert hub._waiters == {}


# --- every armed waiter is released on each exit path, on each exit path of a page ------------------------------------------


class _RecordingHub(WakeHub):
    """A hub that records each waiter ``arm`` returned and how often it was released (``disarm`` or a wait)."""

    def __init__(self, expects_listener: bool = False) -> None:
        super().__init__()
        self.expects_listener = expects_listener
        self.armed_waiters: list = []
        self.disarms: dict[int, int] = {}  # releases per waiter: ``disarm`` and ``wait_any`` both release

    def arm(self, key):
        one = super().arm(key)
        self.armed_waiters.append(one)
        return one

    def disarm(self, armed) -> None:
        self.disarms[id(armed)] = self.disarms.get(id(armed), 0) + 1
        super().disarm(armed)

    async def wait_any(self, armed, timeout, shutdown, extra=None) -> bool:
        for one in armed:
            self.disarms[id(one)] = self.disarms.get(id(one), 0) + 1
        return await super().wait_any(armed, timeout, shutdown, extra)


def _assert_all_released(hub: _RecordingHub) -> None:
    assert hub.armed_waiters
    # Released at least once (a repeat is harmless: ``disarm`` is safe to repeat), none left in the registry.
    assert all(hub.disarms.get(id(one), 0) >= 1 for one in hub.armed_waiters)
    assert hub._waiters == {}


async def _exit_return_at_once(hub, gen):
    source = FakeSource()
    source.ready = True
    service = _service(source, hub)
    await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)
    return service


async def _exit_return_with_handover(hub, gen):
    source = FakeSource()
    source.ready = True
    service = _service(source, hub, coalesce=True)
    await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)
    return service


async def _exit_continue_on_a_closed_tap(hub, gen):
    service = _text_service(TextSource(), hub, coalesce=False)
    gen.send(_say("a"))
    first = await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)
    source = service._sources()["assistant"]
    source.on_scan = lambda src: (setattr(src, "on_scan", None), gen.close())
    await service.page(CONVERSATION, READER, first.cursor, limit=100, wait=0.2)
    return service


async def _exit_wait_then_idle(hub, gen):
    service = _service(FakeSource(), hub)
    await service.page(CONVERSATION, READER, QUIET, limit=100, wait=0.2)
    return service


async def _exit_listener_down_during_the_wait(hub, gen):
    hub.attach_sender()
    service = _service(FakeSource(), hub)
    waiting = asyncio.create_task(service.page(CONVERSATION, READER, QUIET, limit=100, wait=5))
    await asyncio.sleep(0.1)
    hub.detach_sender(clear_queue=False)
    with pytest.raises(ListenerDown):
        await asyncio.wait_for(waiting, 1)
    return service


async def _exit_round_raises(hub, gen):
    service = _service(FakeSource(), hub)

    async def boom(*args, **kwargs):
        raise RuntimeError("scan failed")

    service._round = boom
    with pytest.raises(RuntimeError):
        await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)
    return service


async def _exit_attach_streams_raises(hub, gen):
    service = _service(FakeSource(), hub)

    def boom(*args, **kwargs):
        raise RuntimeError("attach failed")

    service._attach_streams = boom
    with pytest.raises(RuntimeError):
        await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)
    return service


@pytest.mark.parametrize(
    ("scenario", "expects_listener"),
    [
        (_exit_return_at_once, False),
        (_exit_return_with_handover, False),
        (_exit_continue_on_a_closed_tap, False),
        (_exit_wait_then_idle, False),
        (_exit_listener_down_during_the_wait, True),
        (_exit_round_raises, False),
        (_exit_attach_streams_raises, False),
    ],
)
async def test_every_armed_waiter_is_disarmed_exactly_once_on_each_exit_path(text_turn, scenario, expects_listener):
    _hub, gen = text_turn
    hub = _RecordingHub(expects_listener)

    service = await scenario(hub, gen)
    service.close()

    _assert_all_released(hub)


# --- follow_turn: one rule for both kinds' send streams (review AR-14) ------------------------------------------------


class TurnSource(FakeSource):
    """Frames while ``running``; the source leaves the state once the turn ended."""

    def __init__(self, batches: int) -> None:
        super().__init__(keys=())
        self.left = batches

    def page(self, conversation, reader, position, limit):
        self.scans += 1
        running = self.left > 0
        items = []
        position = position or 0
        if self.left > 0:
            self.left -= 1
            position += 1
            items = [_frame(position)]
        state = SourceState(reply="running", can_stop=True, status="running") if running else None
        return SourcePage(items=items, position=position, state=state)


async def test_follow_turn_ends_when_the_source_leaves_the_state():
    source = TurnSource(batches=2)
    hub = WakeHub()
    service = _coalescing(source, hub)

    async def wake_until_done():
        while source.left >= 0:
            await asyncio.sleep(0.02)
            hub.wake(conversation_key(CONVERSATION.id))
            if source.left == 0:
                source.left = -1

    waking = asyncio.create_task(wake_until_done())
    chunks = [
        chunk
        async for chunk in follow_turn(
            service, CONVERSATION, READER, FeedCursor(), turn_end_rule("fake"), asyncio.Event
        )
    ]
    waking.cancel()

    assert len([chunk for chunk in chunks if chunk != KEEP_ALIVE_LINE]) == 2
    assert hub._waiters == {}  # the stream closed its feed


async def test_turn_end_rule_reads_lines_and_ends_on_last_or_an_ending_kind():
    rule = turn_end_rule("fake", ending_kinds={"agent.turn_end"})
    frame = _frame(1)
    ended_by_kind = frame.model_copy(update={"kind": "agent.turn_end"})
    state_gone = ConversationStateItem(state=merge_state({}))
    running = ConversationStateItem(
        state=merge_state({"fake": SourceState(reply="running", can_stop=True, status="running")})
    )

    assert rule([running, frame]) == ([frame.chat[0].model_dump_json() + "\n"], False)
    assert rule([ended_by_kind])[1] is True
    assert rule([state_gone]) == ([], True)


async def test_follow_turn_ends_quietly_when_the_listener_goes_down():
    hub = _unreliable_hub()
    hub.attach_sender()
    source = FakeSource(keys=())
    source.state = SourceState(reply="running", can_stop=True, status="running")
    service = _service(source, hub)

    async def detach_later():
        await asyncio.sleep(0.2)
        hub.detach_sender(clear_queue=False)

    detaching = asyncio.create_task(detach_later())
    chunks = [
        chunk
        async for chunk in follow_turn(
            service, CONVERSATION, READER, FeedCursor(), turn_end_rule("fake"), asyncio.Event
        )
    ]
    await detaching

    assert chunks == [KEEP_ALIVE_LINE]  # the first page's; no further line and no `last` line
    assert source.scans == 2  # the first page's scan and the waiting call's; none after the detach
    assert hub._waiters == {}


async def test_follow_turn_on_a_down_listener_ends_with_no_line():
    source = FakeSource()

    chunks = [
        chunk
        async for chunk in follow_turn(
            _service(source, _unreliable_hub()),
            CONVERSATION,
            READER,
            FeedCursor(),
            turn_end_rule("fake"),
            asyncio.Event,
        )
    ]

    assert chunks == []
    assert source.scans == 0


async def test_turn_text_key_and_frame_id_helpers():
    from codemie.service.conversation.feed_sources import assistant_frame_id, frame_id, unmirrored_frame_id
    from codemie.service.feed_wake import turn_text_key

    assert turn_text_key("t") == "turn-text:t"
    assert assistant_frame_id("t", 3) == "assistant:t:3"
    assert unmirrored_frame_id("t", 2) == "assistant:t:x2"
    assert frame_id("src", 4, 1) == "src:4:1"


# --- the running assistant turn's live text, on the pod that owns it -------------------------------------------------

TEXT_TURN = "t-live"


class TextSource(FakeSource):
    """A source with a per-stream tap: the real assistant live-text stream; ``opened`` counts the taps opened."""

    def __init__(self) -> None:
        super().__init__(keys=())
        self.opened = 0

    def open(self):
        from codemie.service.conversation.assistant_live_text import AssistantTextStream

        self.opened += 1
        return AssistantTextStream()


class CountingDecisions(FakeDecisions):
    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    def open_items(self, conversation, reader):
        self.reads += 1
        return super().open_items(conversation, reader)


@pytest_asyncio.fixture
async def text_turn(monkeypatch):
    """A running assistant turn of ``c-1`` owned here, with a stamped generator; the local wake goes to ``hub``."""
    from codemie.core.thread import ThreadedGenerator
    from codemie.service.conversation import assistant_turns, turns
    from codemie.service.conversation.turns import OwnedTurn, TurnState
    from codemie.service.generation_manager import GenerationManager
    from codemie.service.live_wake import hub as live_hub

    hub = WakeHub()
    live_hub.install(hub, asyncio.get_running_loop())
    monkeypatch.setattr(turns, "_TURNS", {TEXT_TURN: OwnedTurn(CONVERSATION.id, "assistant", TurnState.RUNNING)})
    gen = ThreadedGenerator(request_uuid=TEXT_TURN, conversation_id=CONVERSATION.id)
    gen.stamper = assistant_turns.frame_stamper(TEXT_TURN)
    gen.hide_tool_output = False
    GenerationManager().register(CONVERSATION.id, gen)
    yield hub, gen
    GenerationManager().unregister(CONVERSATION.id, gen)
    live_hub.uninstall(hub)


def _say(text: str, **extra) -> str:
    return json.dumps({"generated_chunk": text, **extra})


def _text_frames(page) -> list[tuple[str | None, str]]:
    return [
        (frame.generated_chunk, frame.frame_id)
        for item in page.items
        if isinstance(item, TurnFramesItem)
        for frame in item.chat
    ]


def _text_service(source, hub, decisions=None, coalesce=True, shutdown=None) -> FeedService:
    return FeedService(
        sources=lambda: {"assistant": source},
        decisions=lambda: decisions or FakeDecisions(),
        hub=lambda: hub,
        shutdown=lambda: shutdown or asyncio.Event(),
        coalesce=coalesce,
    )


@pytest.mark.parametrize("coalesce", [False, True])
async def test_a_running_turn_owned_here_gives_its_snapshot_then_each_chunk_with_no_scan(text_turn, coalesce):
    hub, gen = text_turn
    source = TextSource()
    decisions = CountingDecisions()
    service = _text_service(source, hub, decisions, coalesce=coalesce)
    gen.send(_say("a"))
    gen.send(_say("b"))

    first = await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)

    assert _text_frames(first) == [("a", f"assistant:{TEXT_TURN}:0"), ("b", f"assistant:{TEXT_TURN}:1")]
    scans, reads = source.scans, decisions.reads
    cursor = first.cursor
    for n, text in enumerate(["c", "d", "e"], start=2):
        asyncio.get_running_loop().call_later(0.05, gen.send, _say(text))
        page = await service.page(CONVERSATION, READER, cursor, limit=100, wait=5)
        assert _text_frames(page) == [(text, f"assistant:{TEXT_TURN}:{n}")]
        assert page.cursor == cursor or (not coalesce and n == 2)
        cursor = page.cursor
    # A chunk page reads no source and no decision; a plain stream keeps no waiter after its first page, so its next
    # call scans once before it waits, and keeps every key after each chunk page.
    rescans = 0 if coalesce else 1
    assert (source.scans, decisions.reads) == (scans + rescans, reads + rescans)
    assert source.opened == 1 and len(gen._subscribers) == 1
    service.close()
    assert gen._subscribers == {}
    assert hub._waiters == {}


async def test_chunks_sent_while_no_waiter_is_armed_are_served_at_once(text_turn):
    hub, gen = text_turn
    service = _text_service(TextSource(), hub, coalesce=False)
    first = await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)
    gen.send(_say("late"))
    began = time.monotonic()

    page = await service.page(CONVERSATION, READER, first.cursor, limit=100, wait=5)

    assert [text for text, _id in _text_frames(page)] == ["late"]
    assert time.monotonic() - began < 0.5
    service.close()


async def test_a_chunk_dropped_by_hiding_keeps_the_page_waiting(text_turn):
    hub, gen = text_turn
    gen.hide_tool_output = True
    service = _text_service(TextSource(), hub)
    first = await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)
    loop = asyncio.get_running_loop()
    loop.call_later(0.05, gen.send, json.dumps({"thought": {"id": "t1", "message": "tool", "author_name": "x"}}))
    loop.call_later(0.2, gen.send, _say("shown"))

    page = await service.page(CONVERSATION, READER, first.cursor, limit=100, wait=5)

    assert [text for text, _id in _text_frames(page)] == ["shown"]
    assert all(item is not None for item in page.items)
    service.close()


async def test_the_turn_end_drains_the_rest_unsubscribes_and_scans_once(text_turn):
    hub, gen = text_turn
    source = TextSource()
    service = _text_service(source, hub)
    first = await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)
    scans = source.scans

    def end():
        gen.send(_say("bye", last=True))
        gen.close()

    asyncio.get_running_loop().call_later(0.05, end)
    page = await service.page(CONVERSATION, READER, first.cursor, limit=100, wait=5)

    assert [text for text, _id in _text_frames(page)] == ["bye"]
    assert source.scans == scans + 1  # the closed tap falls back to one full scan
    assert gen._subscribers == {}
    service.close()
    assert hub._waiters == {}


async def test_a_tap_closed_on_the_scan_path_falls_back_to_one_more_scan(text_turn):
    hub, gen = text_turn
    source = TextSource()
    service = _text_service(source, hub, coalesce=False)
    gen.send(_say("a"))  # the first page returns at once with it and keeps no waiter
    first = await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)
    scans = source.scans

    def close_once(src):
        # The generator closes while the scan runs, after the tap attached: the scan's own drain sees the close.
        src.on_scan = None
        gen.close()

    source.on_scan = close_once

    page = await service.page(CONVERSATION, READER, first.cursor, limit=100, wait=0.2)

    assert _text_frames(page) == []
    assert source.scans == scans + 2  # the scan that saw the close, then the one fallback scan
    assert gen._subscribers == {}
    service.close()
    assert hub._waiters == {}


async def test_listener_down_closes_the_tap(text_turn):
    _hub, gen = text_turn
    hub = _unreliable_hub()
    hub.attach_sender()
    service = _text_service(TextSource(), hub)
    await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)
    assert len(gen._subscribers) == 1
    waiting = asyncio.create_task(service.page(CONVERSATION, READER, QUIET, limit=100, wait=5))
    await asyncio.sleep(0.1)

    hub.detach_sender(clear_queue=False)

    with pytest.raises(ListenerDown):
        await asyncio.wait_for(waiting, 1)
    assert gen._subscribers == {}
    assert hub._waiters == {}


async def test_current_state_opens_no_tap(text_turn):
    hub, gen = text_turn
    source = TextSource()

    await _text_service(source, hub).current_state(CONVERSATION, READER)

    assert source.opened == 0
    assert gen._subscribers == {}


async def test_a_turn_not_owned_here_gives_no_frames(text_turn, monkeypatch):
    from codemie.service.conversation import turns

    hub, gen = text_turn
    monkeypatch.setattr(turns, "_TURNS", {})
    gen.send(_say("a"))
    source = TextSource()
    source.state = SourceState(reply="running", can_stop=True, status="running")
    service = _text_service(source, hub)

    page = await service.page(CONVERSATION, READER, FeedCursor(), limit=100, wait=0.1)

    assert [item.type for item in page.items] == ["conversation_state"]
    assert gen._subscribers == {}
    service.close()


async def test_follow_turn_yields_the_turns_frames_with_their_ids_until_it_ends(text_turn):
    hub, gen = text_turn
    source = TextSource()
    source.state = SourceState(reply="running", can_stop=True, status="running")
    service = _text_service(source, hub)
    gen.send(_say("a"))
    loop = asyncio.get_running_loop()
    loop.call_later(0.05, gen.send, _say("b"))
    loop.call_later(0.1, gen.send, _say("c", last=True))
    loop.call_later(0.15, gen.close)

    async def collect():
        return [
            chunk
            async for chunk in follow_turn(
                service, CONVERSATION, READER, FeedCursor(), turn_end_rule("assistant"), asyncio.Event
            )
        ]

    chunks = await asyncio.wait_for(collect(), 5)

    lines = [json.loads(line) for chunk in chunks if chunk != KEEP_ALIVE_LINE for line in chunk.splitlines()]
    assert [(line["generated_chunk"], line["frame_id"]) for line in lines] == [
        ("a", f"assistant:{TEXT_TURN}:0"),
        ("b", f"assistant:{TEXT_TURN}:1"),
        ("c", f"assistant:{TEXT_TURN}:2"),
    ]
    assert gen._subscribers == {}
    assert hub._waiters == {}


@pytest.mark.parametrize(
    ("phases", "merged"),
    [
        (("stopping", "after_step"), "stopping"),
        (("after_step", "stopping"), "stopping"),
        (("after_step", None), "after_step"),
        ((None, "after_step"), "after_step"),
        ((None, "stopping"), "stopping"),
        ((None, None), None),
    ],
)
def test_the_merged_stop_phase_is_the_strongest_of_the_sources(phases, merged):
    states = {
        f"s{index}": SourceState(reply="running", can_stop=phase is None, stop_phase=phase)
        for index, phase in enumerate(phases)
    }

    assert merge_state(states).stop_phase == merged


class _ScannedSource(FakeSource):
    """A source whose scan read ``limit`` rows of which only some became items (the rest were hidden or empty)."""

    def __init__(self, more: bool) -> None:
        super().__init__()
        self.ready = True
        self.more = more

    def page(self, conversation, reader, position, limit):
        page = super().page(conversation, reader, position, limit)
        return replace(page, more=self.more)


async def test_a_page_whose_scan_hit_its_row_limit_keeps_no_waiters_and_the_next_call_scans_at_once():
    """A scan of ``limit`` rows that folded to fewer items is not the end of the events: no wake would come for the
    rest of a quiet session, so the next call must not wait on a wake."""
    hub = WakeHub()
    source = _ScannedSource(more=True)
    service = _service(source, hub, coalesce=True)

    first = await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)

    assert len(first.items) == 1  # fewer than the limit
    assert hub._waiters == {}  # nothing kept
    second = await asyncio.wait_for(service.page(CONVERSATION, READER, first.cursor, limit=100, wait=5), 1)
    assert source.scans == 2 and len(second.items) == 1
    service.close()


async def test_a_page_that_reached_the_end_of_the_events_still_waits_for_a_wake():
    hub = WakeHub()
    source = _ScannedSource(more=False)
    service = _service(source, hub, coalesce=True)

    first = await service.page(CONVERSATION, READER, QUIET, limit=100, wait=5)
    waiting = asyncio.create_task(service.page(CONVERSATION, READER, first.cursor, limit=100, wait=5))
    await asyncio.sleep(0.1)

    assert not waiting.done()
    assert source.scans == 1
    hub.wake("session:s-1")
    assert len((await asyncio.wait_for(waiting, 1)).items) == 1
    service.close()


class _HiddenRunSource(FakeSource):
    """The first scan read only hidden rows (no items, the position moved, ``more``); the next one has the item."""

    def page(self, conversation, reader, position, limit):
        page = super().page(conversation, reader, position, limit)
        first = self.scans == 1
        return replace(page, items=[] if first else page.items, more=first)


async def test_a_scan_of_hidden_rows_only_that_stopped_at_its_limit_is_followed_by_a_scan_at_once():
    source = _HiddenRunSource()
    source.ready = True
    service = _service(source, WakeHub(), coalesce=True)

    page = await asyncio.wait_for(service.page(CONVERSATION, READER, QUIET, limit=100, wait=5), 1)

    assert source.scans == 2
    assert len(page.items) == 1
    service.close()
