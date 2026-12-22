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

"""A stream resumed on a first page's live cursor (EPMCDME-19144, AC8-AC10): a stream opened with ``live.cursor``
re-sends neither the page's frames nor its approvals and delivers later ones once, in order. Not covered here: the
LISTEN/NOTIFY relay to a second reader and two real pods (they need PostgreSQL)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest
import pytest_asyncio

from codemie.chains.base import StreamedGenerationResult
from codemie.core.tool_call_pending import ToolCallPendingEvent
from codemie.rest_api.routers.conversation import events as events_router
from codemie.service.conversation.decisions import DecisionFeedItem, OpenItems, PendingDecision, RequestedBy
from codemie.service.conversation.feed_cursor import FeedCursor, decode_cursor, encode_cursor
from codemie.service.conversation.feed_service import FeedService
from codemie.service.conversation.feed_sources import SourcePage, SourceState, TurnFramesItem
from codemie.service.feed_wake import session_key
from codemie.service.live_wake.hub import WakeHub

SOURCE = "codeminion"


@dataclass
class Ref:
    id: str


READER = Ref("u-1")


def _frame(seq: int) -> TurnFramesItem:
    return TurnFramesItem(
        source=SOURCE,
        history_ref={"kind": "codeminion", "ref": "s-1:0"},
        seq=seq,
        time="2026-12-01T00:00:00Z",
        kind="agent.update",
        origin="agent",
        chat=[StreamedGenerationResult(generated_chunk=f"f{seq}")],
    )


def _decision(state: str) -> PendingDecision:
    return PendingDecision(
        item_id="codeminion:ap-1",
        requested_by=RequestedBy(kind="codeminion", id="a-1", name="Minion"),
        card=ToolCallPendingEvent(pending_tool_call_id="ap-1", tool_name="http", tool_args={}),
        state=state,
        updated_at="2026-12-01T00:00:00Z",
    )


class RowsSource:
    """The session's events as frames numbered by their position; ``rows`` grows as the other tab acts."""

    def __init__(self, session_id: str = "s-1") -> None:
        self.session_id = session_id
        self.rows: list[int] = []
        self.epoch = 0
        self.pages: list[int | None] = []

    def wake_keys(self, conversation):
        return [session_key(self.session_id)]

    def tail_position(self, conversation, reader):
        return max(self.rows, default=0)

    def page(self, conversation, reader, position, limit):
        self.pages.append(position)
        after = [seq for seq in self.rows if seq > (position or 0)]
        return SourcePage(
            items=[_frame(seq) for seq in after[:limit]],
            position=after[:limit][-1] if after else position,
            state=SourceState(reset_epoch=self.epoch),
        )


class Decisions:
    """The open decision items; ``state`` None: none open."""

    def __init__(self) -> None:
        self.state: str | None = None

    def open_items(self, conversation, reader):
        return OpenItems([_decision(self.state)] if self.state else [], db_now=None, read_at=0.0)

    def closed_since(self, conversation, reader, seen, db_now=None):
        return []


def _service(source: RowsSource, decisions: Decisions, hub: WakeHub, shutdown=asyncio.Event) -> FeedService:
    return FeedService(
        sources=lambda: {SOURCE: source},
        decisions=lambda: decisions,
        hub=lambda: hub,
        shutdown=shutdown,
        coalesce=True,
    )


async def _read(service: FeedService, cursor: FeedCursor, conversation_id: str, wait: float = 0.0):
    """One page of the stream a client resumed on ``cursor`` reads (its SSE events, and its next cursor)."""
    page = await service.page(Ref(conversation_id), READER, cursor, 100, wait)
    sent: dict[str, str] = {}
    fresh = events_router._unsent(page.items, sent, dict(cursor.decision_states))
    return fresh, page.cursor


@pytest_asyncio.fixture
async def local_hub():
    hub = WakeHub()
    yield hub


# --- a stream resumed on the page's cursor (no database) --------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_stream_resumed_on_the_live_cursor_sends_nothing_the_page_held(local_hub):
    source, decisions = RowsSource(), Decisions()
    source.rows, decisions.state = [1, 2, 3], "pending"
    service = _service(source, decisions, local_hub)
    snapshot = await service.live_snapshot(Ref("c-1"), READER)

    fresh, _ = await _read(_service(source, decisions, local_hub), snapshot.cursor, "c-1")

    assert fresh == []  # no frame, no state item, no approval: the cursor covers them


@pytest.mark.asyncio
async def test_later_frames_and_an_approval_change_arrive_once_and_in_order(local_hub):
    source, decisions = RowsSource(), Decisions()
    source.rows, decisions.state = [1, 2], "pending"
    snapshot = await _service(source, decisions, local_hub).live_snapshot(Ref("c-1"), READER)
    source.rows.extend([3, 4])
    decisions.state = "approved"

    fresh, cursor = await _read(_service(source, decisions, local_hub), snapshot.cursor, "c-1")
    again, _ = await _read(_service(source, decisions, local_hub), cursor, "c-1")

    assert [getattr(item, "seq", None) for item in fresh if isinstance(item, TurnFramesItem)] == [3, 4]
    assert [item.item.state for item in fresh if isinstance(item, DecisionFeedItem)] == ["approved"]
    assert again == []


@pytest.mark.asyncio
async def test_an_approval_still_pending_after_a_reload_is_not_sent_again_but_a_new_one_is(local_hub):
    source, decisions = RowsSource(), Decisions()
    decisions.state = "pending"
    snapshot = await _service(source, decisions, local_hub).live_snapshot(Ref("c-1"), READER)
    token = encode_cursor(snapshot.cursor, "c-1")
    cursor = decode_cursor(token, "c-1")

    held, _ = await _read(_service(source, decisions, local_hub), cursor, "c-1")
    decisions.state = "denied"
    changed, _ = await _read(_service(source, decisions, local_hub), cursor, "c-1")

    assert held == []
    assert [item.item.state for item in changed if isinstance(item, DecisionFeedItem)] == ["denied"]


@pytest.mark.asyncio
async def test_a_clear_in_another_tab_shows_as_a_new_reset_epoch_without_the_cleared_frames(local_hub):
    source, decisions = RowsSource(), Decisions()
    source.rows = [1, 2]
    snapshot = await _service(source, decisions, local_hub).live_snapshot(Ref("c-1"), READER)
    source.epoch, source.rows = 1, []  # the other tab cleared the chat

    fresh, _ = await _read(_service(source, decisions, local_hub), snapshot.cursor, "c-1")

    assert [i for i in fresh if isinstance(i, TurnFramesItem)] == []
    assert [i.state.sources[SOURCE].reset_epoch for i in fresh if hasattr(i, "state")] == [1]


def test_the_cursor_carries_the_state_of_each_open_decision():
    cursor = FeedCursor(decision_states={"codeminion:ap-1": "pending"})

    assert decode_cursor(encode_cursor(cursor, "c-1"), "c-1").decision_states == {"codeminion:ap-1": "pending"}
    assert decode_cursor(encode_cursor(FeedCursor(), "c-1"), "c-1").decision_states == {}
