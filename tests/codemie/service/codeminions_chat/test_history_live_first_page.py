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

"""The first history page with a live cursor (EPMCDME-19144): the CodeMinion source's tail position, the snapshot
the page carries (cursor, state with ``reset_epoch``, open decisions), the cursor taken before the history read, the
open entry cut at the cursor and the stream resumed after it."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import anyio
import pytest

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.tool_call_pending import ToolCallPendingEvent
from codemie.repository.codeminions_turn_boundaries import Pairing
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.routers.conversation import retrieval
from codemie.service.codeminions import feature
from codemie.service.codeminions_chat.feed_minion_source import MINION_SOURCE, MinionFeedDeps, MinionFeedSource
from codemie.service.codeminions_chat import history_pairs
from codemie.service.conversation import history_materializer
from codemie.service.conversation.decisions import OpenItems, PendingDecision, RequestedBy
from codemie.service.conversation.feed_cursor import decode_cursor
from codemie.service.conversation.feed_service import FeedService
from codemie.service.conversation.feed_sources import SourcePage, SourceState
from tests.codemie.service.codeminions_chat.test_codeminion_turn_materializer import (
    _ASSISTANT,
    _chunk,
    _conversation,
    _message,
    _pair,
    _turn_end,
    _World,
)

CONVERSATION = SimpleNamespace(id="c-1")
OWNER = SimpleNamespace(id="u-1")


@pytest.fixture(autouse=True)
def minions_enabled():
    with patch.object(feature, "codeminions_enabled", return_value=True):
        yield


# --- the source's tail position -------------------------------------------------------------------------------------


class _TailEvents:
    def __init__(self, ordinals: list[int]) -> None:
        self.ordinals = ordinals

    def visible_tail(self, session_id, before_ordinal, limit):
        rows = [SimpleNamespace(ordinal=n) for n in self.ordinals if n < before_ordinal]
        return rows[-limit:]

    def pairings(self, session_ids):
        return {session_id: Pairing((), (), ()) for session_id in session_ids}

    def markers(self, session_ids, kinds):
        return []


def _source(ordinals: list[int], session_user: str = "u-1", with_session: bool = True) -> MinionFeedSource:
    session = SimpleNamespace(id="s-1", user_id=session_user, assistant_id="a-1", conversation_id="c-1")
    sessions = SimpleNamespace(list=lambda conversation_id: [session] if with_session else [])
    deps = MinionFeedDeps(events=_TailEvents(ordinals), approvals=MagicMock(), sessions=sessions, aliases=dict)
    return MinionFeedSource(lambda: deps)


@pytest.mark.parametrize(
    ("ordinals", "source_kwargs", "enabled", "expected"),
    [
        pytest.param([1, 2, 9], {}, True, 9, id="newest-visible-event-of-the-owners-session"),
        pytest.param([], {}, True, 0, id="no-visible-event-is-tail-zero"),
        pytest.param([1, 2], {"session_user": "u-2"}, True, None, id="another-reader-has-no-tail"),
        pytest.param([1, 2], {"with_session": False}, True, None, id="no-session-has-no-tail"),
        pytest.param([1, 2], {}, False, None, id="feature-off-has-no-tail"),
    ],
)
def test_the_tail_is_the_newest_visible_event_of_the_owners_session(ordinals, source_kwargs, enabled, expected):
    with patch.object(feature, "codeminions_enabled", return_value=enabled):
        assert _source(ordinals, **source_kwargs).tail_position(CONVERSATION, OWNER) == expected


# --- the snapshot ---------------------------------------------------------------------------------------------------


def _decision(state: str = "pending") -> PendingDecision:
    return PendingDecision(
        item_id="codeminion:ap-1",
        requested_by=RequestedBy(kind="codeminion", id="a-1", name="Minion"),
        card=ToolCallPendingEvent(pending_tool_call_id="ap-1", tool_name="http", tool_args={}),
        state=state,
        updated_at="2026-12-01T00:00:00Z",
    )


class _Decisions:
    def __init__(self, log: list[str], items: list[PendingDecision]) -> None:
        self.log, self.items = log, items

    def open_items(self, conversation, reader):
        self.log.append("decisions")
        return OpenItems(self.items, db_now=None, read_at=0.0)

    def closed_since(self, conversation, reader, seen, db_now=None):
        return []


class _LoggingSource:
    """A source with a tail position that logs the order of its reads."""

    def __init__(self, log: list[str], tail: int | None = 7, epoch: int = 0) -> None:
        self.log, self.tail, self.epoch = log, tail, epoch

    def wake_keys(self, conversation):
        return []

    def tail_position(self, conversation, reader):
        self.log.append("tail")
        return self.tail

    def page(self, conversation, reader, position, limit):
        self.log.append("page")
        return SourcePage(position=position, state=SourceState(reply="idle", reset_epoch=self.epoch))


def _service(log: list[str], decisions: list[PendingDecision] | None = None, **source) -> FeedService:
    return FeedService(
        sources=lambda: {MINION_SOURCE: _LoggingSource(log, **source)},
        decisions=lambda: _Decisions(log, decisions or []),
    )


@pytest.mark.asyncio
async def test_the_snapshot_takes_the_tail_before_it_reads_the_state_and_the_decisions():
    log: list[str] = []

    await _service(log).live_snapshot(CONVERSATION, OWNER)

    assert log.index("tail") < log.index("page") < log.index("decisions")


@pytest.mark.asyncio
async def test_the_snapshot_carries_the_tail_the_state_with_its_epoch_and_the_open_decisions():
    log: list[str] = []

    snapshot = await _service(log, [_decision()], tail=7, epoch=3).live_snapshot(CONVERSATION, OWNER)

    assert snapshot.cursor.positions == {MINION_SOURCE: 7}
    assert snapshot.state.reset_epoch == 3
    assert snapshot.state.reply == "waiting"
    assert [item.item.item_id for item in snapshot.decisions] == ["codeminion:ap-1"]
    assert snapshot.cursor.state_marker is not None
    assert snapshot.cursor.decision_states == {"codeminion:ap-1": "pending"}


@pytest.mark.asyncio
async def test_a_source_with_no_tail_leaves_no_position():
    snapshot = await _service([], tail=None).live_snapshot(CONVERSATION, OWNER)

    assert snapshot.cursor.positions == {}


@pytest.mark.asyncio
async def test_the_state_item_of_the_state_route_is_built_by_the_same_builder():
    log: list[str] = []
    service = _service(log, [_decision()], epoch=2)

    item = await service.current_state(CONVERSATION, OWNER)
    snapshot = await service.live_snapshot(CONVERSATION, OWNER)

    assert item.state == snapshot.state


def _text_thoughts(entry) -> dict[str, str]:
    return {thought.id: thought.message for thought in entry.thoughts if thought.id.startswith("agent:text:")}


# --- the history read cut at the cursor -------------------------------------------------------------------------------


def test_the_open_entry_is_read_only_up_to_the_bound():
    world = _World([_message(1, "go"), _chunk(2, "a"), _chunk(3, "b"), _chunk(4, "c")])

    with history_materializer.bounded({MINION_SOURCE: 3}):
        _, answer = world.expand(_pair(1))

    assert (answer.message, _text_thoughts(answer)) == ("", {"agent:text:2": "ab"})
    assert world.events.between == [([world.sessions[0].id], 0, 3)]


def test_without_a_bound_the_open_entry_reads_to_the_newest_event():
    world = _World([_message(1, "go"), _chunk(2, "a"), _chunk(3, "b")])

    _, answer = world.expand(_pair(1))

    assert (answer.message, _text_thoughts(answer)) == ("", {"agent:text:2": "ab"})
    assert world.events.between[-1][2] is None


def test_the_bound_is_scoped_to_its_block():
    with history_materializer.bounded({MINION_SOURCE: 3}):
        assert history_materializer.bound_of(MINION_SOURCE) == 3
    assert history_materializer.bound_of(MINION_SOURCE) is None


# --- the route -----------------------------------------------------------------------------------------------------


class _RowsSource:
    """The conversation's session as a feed source over the world's rows: the tail is its newest event, a page the
    rows after the position."""

    def __init__(self, world: _World, log: list[str]) -> None:
        self.world, self.log = world, log

    def wake_keys(self, conversation):
        return []

    def tail_position(self, conversation, reader):
        self.log.append("cursor")
        return max(row.ordinal for row in self.world.events.rows)

    def page(self, conversation, reader, position, limit):
        rows = [row.ordinal for row in self.world.events.rows if row.ordinal > (position or 0)]
        return SourcePage(position=rows[-1] if rows else position, state=SourceState(), items=[])


def _call_route(
    world: _World,
    log: list[str],
    on_history=None,
    include_live: bool = True,
    no_new_loop: bool = False,
    assistant_data=None,
    assistant_type="codeminion",
):
    """GET conversation with the history read (the materializer over ``world``) and the feed sources faked. The sync
    route runs on an anyio worker thread, as the server runs it; ``no_new_loop`` fails it on any event loop it makes."""
    history = _pair(1)
    seen: dict = {}

    def resolve(conversation_id, page, per_page, sort_order):
        log.append("history")
        if on_history is not None:
            on_history()
        conversation = _conversation(history)
        conversation.history = world.expand(history, conversation)
        if assistant_data is not None:
            conversation.assistant_data = assistant_data
        seen["conversation"] = conversation
        return conversation, None, None, None

    def call():
        guard = (
            patch.object(asyncio, "new_event_loop", side_effect=AssertionError("a request made an event loop"))
            if no_new_loop
            else nullcontext()
        )
        with guard:
            return retrieval.get_conversation_by_id(
                "c-1", user=OWNER, page=None, per_page=None, sort_order=None, include_live=include_live
            )

    async def in_worker():
        return await anyio.to_thread.run_sync(call)

    with (
        patch.object(retrieval, "refuse_before_expansion"),
        patch.object(Conversation, "find_owner_ref", return_value=SimpleNamespace(id="c-1")),
        patch.object(retrieval, "initial_assistant_type", return_value=assistant_type),
        patch.object(retrieval, "_resolve_conversation_page", side_effect=resolve),
        patch.object(retrieval, "_enrich_conversation_with_assistant_or_workflow_data", return_value=None),
        patch.object(retrieval, "_use_global_models_for_conversation", return_value=False),
        patch.object(retrieval.Ability, "can", return_value=True),
        patch.object(Conversation, "get_conversation_name", return_value="chat"),
        patch.object(retrieval, "strip_history_for_conversation", side_effect=lambda c: c.history),
        patch.object(retrieval, "FeedService", lambda: _snapshot_service(world, log)),
    ):
        return anyio.run(in_worker)


def _snapshot_service(world: _World, log: list[str]) -> FeedService:
    return FeedService(sources=lambda: {MINION_SOURCE: _RowsSource(world, log)}, decisions=lambda: _Decisions(log, []))


def test_the_route_takes_the_cursor_before_it_reads_the_history():
    log: list[str] = []
    world = _World([_message(1, "go"), _chunk(2, "a")])

    response = _call_route(world, log)

    assert log.index("cursor") < log.index("history")
    assert response.live is not None
    assert decode_cursor(response.live.cursor, "c-1").positions == {MINION_SOURCE: 2}


def test_a_regular_assistants_chat_has_no_live_block_and_no_snapshot():
    log: list[str] = []

    response = _call_route(_World([_message(1, "go")]), log, assistant_type="Standard")

    assert response.live is None
    assert "cursor" not in log


def test_a_failing_live_snapshot_omits_live_and_the_read_succeeds():
    log: list[str] = []

    with patch.object(retrieval, "_live_snapshot", side_effect=RuntimeError("feed down")):
        response = _call_route(_World([_message(1, "go")]), log)

    assert response.live is None
    assert "history" in log


def test_without_include_live_there_is_no_live_block_and_no_cursor_is_taken():
    log: list[str] = []
    world = _World([_message(1, "go"), _chunk(2, "a")])

    response = _call_route(world, log, include_live=False)

    assert response.live is None
    assert "cursor" not in log
    assert "live" not in response.model_dump()


def test_a_writer_appending_between_the_reads_gives_no_duplicate_and_no_gap():
    log: list[str] = []
    world = _World([_message(1, "go"), _chunk(2, "a"), _chunk(3, "b")])

    def writer() -> None:  # lands after the cursor was taken, before the history read finishes
        world.events.rows.append(_chunk(4, "c"))

    response = _call_route(world, log, on_history=writer)

    answer = _text_thoughts(response.history[1])
    assert response.history[1].message == ""
    cursor = decode_cursor(response.live.cursor, "c-1")
    after = [row.ordinal for row in world.events.rows if row.ordinal > cursor.positions[MINION_SOURCE]]
    assert answer == {"agent:text:2": "ab"}  # the page holds up to the cursor
    assert after == [4]  # the stream delivers the rest, once


def test_the_live_state_has_the_reset_epoch():
    log: list[str] = []
    response = _call_route(_World([_message(1, "go")]), log)

    assert response.live.state.reset_epoch == 0
    assert response.live.decisions == []


def test_no_model_imports_the_live_feed_types_from_the_service_layer():
    """The live block's types live in a models module the services re-export, so the conversation model needs no
    bottom import and no ``model_rebuild`` to resolve them."""
    import re  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    from codemie.rest_api.models import conversation as conversation_model  # noqa: PLC0415
    from codemie.rest_api.models.conversation import ConversationLive  # noqa: PLC0415
    from codemie.rest_api.models.conversation_feed import ConversationState, DecisionFeedItem  # noqa: PLC0415
    from codemie.service.conversation import decisions, feed_sources  # noqa: PLC0415

    models_dir = Path(conversation_model.__file__).parent
    pattern = re.compile(r"^\s*from codemie\.service\.conversation\.(decisions|feed_sources) import", re.MULTILINE)
    importers = [path.name for path in models_dir.glob("*.py") if pattern.search(path.read_text())]

    assert importers == []
    assert decisions.DecisionFeedItem is DecisionFeedItem and feed_sources.ConversationState is ConversationState
    assert ConversationLive.model_fields["state"].annotation is ConversationState


def test_the_snapshot_makes_no_event_loop_of_its_own():
    log: list[str] = []

    response = _call_route(_World([_message(1, "go"), _chunk(2, "a")]), log, no_new_loop=True)

    assert response.live is not None and "cursor" in log


def test_a_missing_chat_is_404_before_any_snapshot_is_taken():
    def snapshot(*_args):
        raise AssertionError("no snapshot of a missing chat")

    with (
        patch.object(retrieval, "refuse_before_expansion"),
        patch.object(Conversation, "find_owner_ref", return_value=None),
        patch.object(retrieval, "_live_snapshot", side_effect=snapshot),
        pytest.raises(ExtendedHTTPException) as raised,
    ):
        retrieval.get_conversation_by_id(
            "c-gone", user=OWNER, page=None, per_page=None, sort_order=None, include_live=True
        )

    assert raised.value.code == 404


def test_the_read_check_comes_before_the_snapshot():
    order: list[str] = []

    def refuse(*_args):
        order.append("read check")
        raise ExtendedHTTPException(code=403, message="no", details="no")

    with (
        patch.object(retrieval, "refuse_before_expansion", side_effect=refuse),
        patch.object(retrieval, "_live_snapshot", side_effect=lambda *a: order.append("snapshot")),
        pytest.raises(ExtendedHTTPException),
    ):
        retrieval.get_conversation_by_id(
            "c-1", user=OWNER, page=None, per_page=None, sort_order=None, include_live=True
        )

    assert order == ["read check"]


def test_the_route_returns_the_effective_model_of_a_codeminion_chat(monkeypatch):
    """CR-017: the route puts the model the next turn would use on the response, for a kind that reports one."""
    from codemie.service.conversation import turn_senders  # noqa: PLC0415
    from codemie.service.conversation.turn_senders import ModelReport  # noqa: PLC0415

    class _Reporting:
        def effective_model(self, assistant, stored, user):
            return ModelReport("gpt-4o")

    monkeypatch.setitem(turn_senders._SENDERS, "codeminion", _Reporting())
    from codemie.rest_api.models.conversation import AssistantDetails  # noqa: PLC0415

    details = [AssistantDetails(assistant_type="codeminion", assistant_id="a-1")]
    with patch.object(retrieval.Assistant, "get_by_ids", return_value=[SimpleNamespace(type="codeminion")]):
        response = _call_route(_World([_message(1, "go")]), [], include_live=False, assistant_data=details)

    assert response.effective_model == "gpt-4o"


# --- the cursor stops before a turn whose reference is not written yet ---------------------------------------------


class _WorldEvents:
    """The world's rows with the tail read the source takes its cursor by."""

    def __init__(self, world: _World) -> None:
        self.world = world

    def __getattr__(self, name):
        return getattr(self.world.events, name)

    def visible_tail(self, session_id, before_ordinal, limit):
        rows = [row for row in self.world.events.rows if row.ordinal < before_ordinal]
        return rows[-limit:]


class _Chat:
    """The chat row the pair writer fills: ``history`` gets the pair once ``write`` has run."""

    def __init__(self, history=None, **values) -> None:
        self.history = history or []
        self.history_tombstones = None
        self.user_id = "u-1"
        self.initial_assistant_id = _ASSISTANT
        self.finished_at = None
        self.__dict__.update(values)


def _tail_of(world: _World, chat: _Chat, **session_values) -> int | None:
    session = world.sessions[0]
    session.reset_seq = None
    session.__dict__.update(session_values)
    deps = MinionFeedDeps(
        events=_WorldEvents(world),
        approvals=MagicMock(),
        sessions=SimpleNamespace(list=lambda conversation_id: [session]),
        aliases=dict,
    )
    with patch.object(history_pairs, "_conversation_row", return_value=chat):
        return MinionFeedSource(lambda: deps).tail_position(CONVERSATION, OWNER)


@pytest.mark.parametrize(
    ("rows", "chat_kwargs", "paired", "expected"),
    [
        pytest.param([_message(1, "go"), _chunk(2, "a"), _chunk(3, "b")], {}, False, 0, id="reference-not-written"),
        pytest.param(
            [_message(1, "go"), _chunk(2, "a"), _chunk(3, "b")], {}, True, 3, id="newest-event-once-it-is-written"
        ),
        pytest.param([_message(1, "go"), _chunk(2, "a")], {"finished_at": "2026-12-01"}, False, 2, id="finished-chat"),
        pytest.param([_message(1, "go"), _chunk(2, "a")], {"user_id": "u-9"}, False, 2, id="chat-of-another-owner"),
    ],
)
def test_the_tail_stops_before_a_turn_whose_reference_is_not_written(rows, chat_kwargs, paired, expected):
    world = _World(rows)

    assert _tail_of(world, _Chat(_pair(1) if paired else None, **chat_kwargs)) == expected


def test_a_reference_landing_between_the_cursor_and_the_page_loses_and_repeats_nothing():
    world = _World([_message(1, "go"), _chunk(2, "a"), _chunk(3, "b")])
    chat = _Chat()
    cursor = _tail_of(world, chat)
    chat.history = _pair(1)  # the writer runs between taking the cursor and reading the page
    conversation = _conversation(chat.history)

    with history_materializer.bounded({MINION_SOURCE: cursor}):
        _, answer = world.expand(chat.history, conversation)

    streamed = [row.ordinal for row in world.events.rows if row.ordinal > cursor]
    assert (answer.message or "") == ""  # the page holds nothing past the cursor
    assert streamed == [1, 2, 3]  # the stream delivers every event once


def test_the_cap_is_taken_at_the_newest_open_turn_only():
    world = _World(
        [_message(1, "go"), _chunk(2, "a"), _turn_end(3, turn_id="t-0"), _message(4, "more"), _chunk(5, "b")]
    )

    assert _tail_of(world, _Chat(_pair(1))) == 3
