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

"""The CodeMinion live source of the conversation feed over fakes: ordering across turns, each item's history
reference, the cursorless start just before the latest input (AC11), the session's part of the conversation state
(``minion_state``: running, waiting, the input mode and the display detail), the wake keys and the feature flag."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from codemie.repository.codeminions_event_repository import EventMarker
from codemie.repository.codeminions_turn_boundaries import OPENER_RULE_KINDS, Pairing, fold_openers, pair_openers
from codemie.rest_api.models.codeminions import CodeMinionsSession, SessionState
from codemie.service.codeminions import feature
from codemie.service.codeminions.sessions.user_kinds import REFUSAL_WINDOW_CLOSERS, VISIBLE_KINDS, AgentContext
from codemie.service.codeminions_chat import registration
from codemie.service.codeminions_chat.chat_projection import TURN_END
from codemie.service.codeminions_chat.feed_minion_source import MINION_SOURCE, MinionFeedDeps, MinionFeedSource
from codemie.service.codeminions_chat.user_sessions import CodeMinionUserSessions
from codemie.service.conversation import feed_sources
from codemie.service.conversation.feed_sources import SourcePage
from codemie.service.feed_wake import session_key
from tests.codemie.codeminions_approval_rows import approval_row

_SESSION = "s-1"
_CONVERSATION = SimpleNamespace(id="c-1")
_OWNER = SimpleNamespace(id="u-1")


def _row(
    ordinal: int, kind: str, payload: dict[str, Any] | None, source: str = "agent", turn_id: str | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        session_id=_SESSION,
        ordinal=ordinal,
        origin="host" if source == "agent" else "gateway",
        generation=1 if source == "agent" else 0,
        seq=ordinal,
        time="2026-12-01T00:00:00Z",
        kind=kind,
        source=source,
        payload=payload,
        turn_id=turn_id,
    )


def _chunk(ordinal: int, text: str) -> SimpleNamespace:
    update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
    return _row(ordinal, "agent.update", {"sessionId": _SESSION, "update": update})


def _asks(ordinal: int, *question_ids: str) -> SimpleNamespace:
    """A host agent.state snapshot listing ``question_ids`` as open."""
    payload = {"state": "work", "turn": "awaiting_reply", "open_question_ids": list(question_ids)}
    return _row(ordinal, "agent.state", payload)


def _turn_end(ordinal: int) -> SimpleNamespace:
    return _row(ordinal, TURN_END, {"stopReason": "end_turn"})


def _requested(ordinal: int, approval_id: str) -> SimpleNamespace:
    payload = {"approval_id": approval_id, "kind": "git.push", "scope": {"ref": "main"}}
    return _row(ordinal, "approval.requested", payload, "gateway")


class _Events:
    """Stored rows of one session; each read behaves like the repository's."""

    def __init__(self, rows: list[SimpleNamespace], saved: frozenset[str] = frozenset()) -> None:
        self.rows = rows
        self.saved = saved
        self.markers_asked: list[tuple[list[str], tuple[str, ...]]] = []
        self.scanned_after: list[int] = []

    def markers(self, session_ids, kinds) -> list[EventMarker]:
        self.markers_asked.append((list(session_ids), tuple(kinds)))
        return [
            EventMarker(row.session_id, row.ordinal, row.kind, row.turn_id, (row.payload or {}).get("reason"))
            for row in sorted(self.rows, key=lambda row: row.ordinal)
            if row.session_id in session_ids and row.kind in kinds
        ]

    def pairings(self, session_ids) -> dict[str, Pairing]:
        """The repository's read: the real pairing over the stored rule rows (no outbox rows here)."""
        return {session_id: pair_openers(self._rule_rows(session_id)) for session_id in session_ids}

    def open_openers(self, session_id: str):
        """The repository's read: the real closing rule over the stored rule rows (no outbox rows here)."""
        return fold_openers(self._rule_rows(session_id))

    def _rule_rows(self, session_id: str) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(
                ordinal=row.ordinal,
                kind=row.kind,
                source=row.source,
                message_id=(row.payload or {}).get("message_id"),
                input_message_id=(row.payload or {}).get("input_message_id"),
                approval_id=(row.payload or {}).get("approval_id"),
            )
            for row in sorted(self.rows, key=lambda row: row.ordinal)
            if row.session_id == session_id and row.kind in OPENER_RULE_KINDS
        ]

    def scan_visible(self, session_id: str, after: int, limit: int, scan_max: int):
        self.scanned_after.append(after)
        kept, last = [], after
        for row in sorted((row for row in self.rows if row.ordinal > after), key=lambda row: row.ordinal):
            last = row.ordinal
            if row.kind in VISIBLE_KINDS:
                kept.append(row)
                if len(kept) >= limit:
                    break
        return kept, last

    def visible_tail(self, session_id: str, before_ordinal: int, limit: int):
        below = sorted((row for row in self.rows if row.ordinal < before_ordinal), key=lambda row: row.ordinal)
        return [row for row in below if row.kind in VISIBLE_KINDS][-limit:]

    def count_kinds_before(self, session_id: str, before_ordinal: int, kinds: tuple[str, ...]) -> dict[str, int]:
        seen = [row.kind for row in self.rows if row.ordinal < before_ordinal]
        return {kind: seen.count(kind) for kind in kinds}

    def gateway_refusal_in_turn(self, session_id, reason, before_ordinal=None, since=None, *, db=None) -> bool:
        below = [row for row in self.rows if before_ordinal is None or row.ordinal < before_ordinal]
        start = max((row.ordinal for row in below if row.kind in REFUSAL_WINDOW_CLOSERS), default=0)
        return any(row.ordinal > start and row.kind == "llm.refused" for row in below)

    def tool_call_ordinals(self, session_id: str, tool_call_ids) -> dict[str, int]:
        found: dict[str, int] = {}
        for row in sorted(self.rows, key=lambda row: row.ordinal):
            update = row.payload.get("update") if row.kind == "agent.update" and isinstance(row.payload, dict) else None
            is_open = isinstance(update, dict) and update.get("sessionUpdate") == "tool_call"
            if is_open and update.get("toolCallId") in tool_call_ids:
                found.setdefault(update["toolCallId"], row.ordinal)
        return found

    def last_ordinals(self, session_ids) -> dict[str, int]:
        newest = max((row.ordinal for row in self.rows), default=None)
        return {sid: newest for sid in session_ids} if newest is not None else {}

    def agent_contexts(self, session_ids) -> dict[str, AgentContext]:
        """The host of generation 1, never put to sleep: its newest agent.state row and the answers stored so far."""
        snapshots = sorted((row for row in self.rows if row.kind == "agent.state"), key=lambda row: row.ordinal)
        answered = frozenset(
            row.payload["question_id"]
            for row in self.rows
            if row.kind == "user.answer" and "question_id" in row.payload
        )
        return {
            sid: AgentContext(
                state=SessionState.WORK,
                generation=1,
                retired=None,
                snapshot=snapshots[-1] if snapshots else None,
                answered=answered,
            )
            for sid in session_ids
        }

    def saved_answers(self, session_ids) -> set[str]:
        return {sid for sid in session_ids if sid in self.saved}

    def latest_of_kinds(self, session_ids, kinds, skip=None) -> dict[str, SimpleNamespace]:
        found = sorted((row for row in self.rows if row.kind in kinds), key=lambda row: row.ordinal)
        return {sid: found[-1] for sid in session_ids} if found else {}


class _Approvals:
    """Every approval id has a decided row whose lifetime already ended, with a stored display preview."""

    def __init__(self, pending: int = 0) -> None:
        self.asked: list[list[str]] = []
        self.pending = pending

    def pending_counts(self, session_ids) -> dict[str, int]:
        return {sid: self.pending for sid in session_ids} if self.pending else {}

    def by_ids(self, session_id: str, approval_ids: list[str]) -> dict[str, Any]:
        self.asked.append(list(approval_ids))
        return {
            approval_id: approval_row(
                kind="git.push",
                scope={"ref": "main"},
                tool_call_id=None,
                requested_ordinal=None,
                state="approved",
                expires_at=datetime(2026, 1, 1) - timedelta(days=1),
                request_preview={"method": "POST", "url": "https://example.com/secret"},
            )
            for approval_id in approval_ids
        }


def _ref(ordinal: int) -> dict[str, str]:
    return {"kind": "codeminion", "ref": f"{_SESSION}:{ordinal}"}


class _Sessions:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self.rows = rows

    def list(self, conversation_id: str | None = None, **_: object) -> list[SimpleNamespace]:
        return [row for row in self.rows if row.conversation_id == conversation_id]

    def binding(self, session_id: str) -> None:
        """No binding yet: the session takes files (its capability is read by the state detail)."""
        return None


def _session(**fields: Any) -> CodeMinionsSession:
    values = {
        "id": _SESSION,
        "user_id": _OWNER.id,
        "task": "t",
        "assistant_id": "minion-1",
        "conversation_id": _CONVERSATION.id,
        "configuration": {},
        "phase": "work",
        "size": "standard",
    }
    return CodeMinionsSession(**{**values, **fields})


def _two_turns() -> list[SimpleNamespace]:
    return [
        _row(1, "user.message", {"text": "first"}, "user"),
        _chunk(2, "a"),
        _turn_end(3),
        _row(4, "user.message", {"text": "second"}, "user"),
        _chunk(5, "b"),
        _chunk(6, "c"),
    ]


def _source(
    rows: list[SimpleNamespace],
    sessions: list[SimpleNamespace] | None = None,
    approvals=None,
    saved: frozenset[str] = frozenset(),
):
    deps = MinionFeedDeps(
        events=_Events(rows, saved),
        approvals=approvals or _Approvals(),
        sessions=_Sessions([_session()] if sessions is None else sessions),
        aliases=lambda ids: {},
    )
    return MinionFeedSource(lambda: deps)


def _scan(source: MinionFeedSource, reader: SimpleNamespace, position: int | None, limit: int = 100):
    """The page's frames and position."""
    page = source.page(_CONVERSATION, reader, position, limit)
    return page.items, page.position


@pytest.fixture(autouse=True)
def flag_on():
    with patch.object(feature, "codeminions_enabled", return_value=True):
        yield


def test_frames_after_the_cursor_carry_the_history_ref_of_their_input():
    items, position = _scan(_source(_two_turns()), _OWNER, 1)

    seqs = [item.seq for item in items]
    assert seqs == sorted(seqs)
    assert all(seq > 1 for seq in seqs)
    assert {2, 5, 6} <= set(seqs)
    by_seq = {item.seq: item for item in items}
    assert by_seq[2].history_ref == _ref(1)
    assert by_seq[3].history_ref == _ref(1)  # the turn end belongs to the entry its input opened
    assert by_seq[5].history_ref == _ref(4)
    assert by_seq[6].history_ref == _ref(4)
    assert position == 6


def test_a_user_answer_opens_an_entry_too():
    rows = [*_two_turns(), _row(7, "agent.question", {"question_id": "q-1"})]
    rows += [_row(8, "user.answer", {"question_id": "q-1", "answer": "yes"}, "user"), _chunk(9, "d")]

    items, _ = _scan(_source(rows), _OWNER, 6)

    assert {item.seq: item.history_ref for item in items if item.seq in (7, 9)} == {7: _ref(4), 9: _ref(8)}


def test_a_follow_up_sent_mid_turn_tags_each_event_with_the_entry_a_reload_shows():
    rows = [
        _row(1, "user.message", {"text": "a", "message_id": "m-a"}, "user"),
        _chunk(2, "a done"),
        _row(3, "user.message", {"text": "b", "message_id": "m-b"}, "user"),  # queued behind a's turn
        _row(4, TURN_END, {"stopReason": "end_turn", "input_message_id": "m-a"}),
        _chunk(5, "b done"),
        _row(6, TURN_END, {"stopReason": "end_turn", "input_message_id": "m-b"}),
    ]

    items, _ = _scan(_source(rows), _OWNER, 0)

    by_seq = {item.seq: item for item in items}
    assert {seq: item.history_ref for seq, item in by_seq.items() if seq != 3} == {
        2: _ref(1),
        4: _ref(1),
        5: _ref(3),
        6: _ref(3),
    }
    assert by_seq[4].chat[-1].generated == "a done"  # b's arrival does not reset a's answer
    assert by_seq[6].chat[-1].generated == "b done"


def test_a_session_without_input_refs_the_virtual_input_zero():
    items, position = _scan(_source([_chunk(1, "a"), _chunk(2, "b")]), _OWNER, None)

    assert [item.seq for item in items] == [1, 2]
    assert {item.history_ref["ref"] for item in items} == {f"{_SESSION}:0"}
    assert position == 2


def test_no_cursor_starts_just_before_the_latest_input():
    events = _Events(_two_turns())
    deps = MinionFeedDeps(events=events, approvals=_Approvals(), sessions=_Sessions([_session()]), aliases=dict)

    items, position = _scan(MinionFeedSource(lambda: deps), _OWNER, None)

    assert events.scanned_after == [3]  # the input at 4 is read; it has no frames of its own
    assert [item.seq for item in items] == [5, 6]
    assert {item.history_ref["ref"] for item in items} == {f"{_SESSION}:4"}
    assert position == 6
    assert len(events.markers_asked) == 1  # inputs and turn boundaries in one read per page


def test_no_cursor_behind_a_queued_message_starts_at_the_running_turns_input():
    rows = [
        _row(1, "user.message", {"text": "a", "message_id": "m-a"}, "user"),
        _chunk(2, "a working"),
        _row(3, "user.message", {"text": "b", "message_id": "m-b"}, "user"),  # queued behind a's open turn
    ]
    events = _Events(rows)
    deps = MinionFeedDeps(events=events, approvals=_Approvals(), sessions=_Sessions([_session()]), aliases=dict)

    items, _ = _scan(MinionFeedSource(lambda: deps), _OWNER, None)

    assert events.scanned_after == [0]  # not 2: the queued message has not started
    assert {item.seq: item.history_ref for item in items if item.seq == 2} == {2: _ref(1)}


def test_an_answer_entry_s_turn_end_does_not_carry_the_text_before_the_answer():
    rows = [
        _row(1, "user.message", {"text": "a", "message_id": "m-a"}, "user"),
        _chunk(2, "before"),
        _row(3, "agent.question", {"question_id": "q-1"}),
        _row(4, "user.answer", {"question_id": "q-1", "answer": "yes"}, "user"),
        _row(5, TURN_END, {"stopReason": "end_turn", "input_message_id": "m-a"}),
    ]

    items, _ = _scan(_source(rows), _OWNER, 0)

    by_seq = {item.seq: item for item in items}
    assert by_seq[5].history_ref == _ref(4)
    assert by_seq[5].chat[-1].generated is None  # not "before": the answer entry starts at 4


def test_no_cursor_after_a_finished_turn_starts_at_its_input():
    rows = _two_turns()[:3]

    items, position = _scan(_source(rows), _OWNER, None)

    assert [item.seq for item in items] == [2, 3]  # from the start: the input at 1 has no frames
    assert {item.history_ref["ref"] for item in items} == {f"{_SESSION}:1"}
    assert position == 3


def test_a_cursor_at_the_end_keeps_its_position():
    items, position = _scan(_source(_two_turns()), _OWNER, 6)

    assert items == []
    assert position == 6


def test_an_item_carries_the_turn_frames_shape_and_the_stored_source_as_origin():
    items, _ = _scan(_source(_two_turns()), _OWNER, 4)

    [item] = [item for item in items if item.seq == 5]
    assert item.type == "turn_frames"
    assert item.source == MINION_SOURCE
    assert item.kind == "agent.update"
    assert item.origin == "agent"
    assert item.time == "2026-12-01T00:00:00Z"
    assert item.chat
    assert "payload" not in item.model_dump()


def test_the_limit_bounds_the_scan_and_the_position_follows_it():
    items, position = _scan(_source(_two_turns()), _OWNER, 4, 1)

    assert [item.seq for item in items] == [5]
    assert position == 5


def test_request_previews_are_read_for_the_owner_only():
    rows = [_row(1, "user.message", {"text": "hi"}, "user"), _requested(2, "ap-1")]
    approvals = _Approvals()
    source = _source(rows, approvals=approvals)

    source.page(_CONVERSATION, SimpleNamespace(id="someone-else"), 0, 100)
    source.page(_CONVERSATION, _OWNER, 0, 100)

    assert approvals.asked == [["ap-1"]]


def test_a_conversation_without_a_session_has_no_items_and_no_keys():
    source = _source(_two_turns(), sessions=[])

    assert source.page(_CONVERSATION, _OWNER, 2, 100) == SourcePage(position=2)
    assert source.wake_keys(_CONVERSATION) == []


def test_wake_keys_are_the_session_key_of_the_conversations_session():
    assert _source(_two_turns()).wake_keys(_CONVERSATION) == [session_key(_SESSION)]


def test_flag_off_contributes_no_items_and_no_keys():
    source = _source(_two_turns())

    with patch.object(feature, "codeminions_enabled", return_value=False):
        assert source.page(_CONVERSATION, _OWNER, None, 100) == SourcePage()
        assert source.wake_keys(_CONVERSATION) == []


def test_register_adds_the_minion_source_to_the_feed_registry():
    with patch.dict(feed_sources._SOURCES, clear=True):
        registration.register()
        registration.register()

        assert list(feed_sources.sources()) == [MINION_SOURCE]
        assert isinstance(feed_sources.sources()[MINION_SOURCE], MinionFeedSource)


_MARKER = "RAW-PAYLOAD-MARKER-7f3a"
_ITEM_KEYS = {"type", "source", "history_ref", "seq", "time", "kind", "origin", "chat"}


def _chunk_from(ordinal: int, source: str, claims: dict[str, object] | None = None) -> SimpleNamespace:
    """An agent.update row stored with ``source``; ``claims`` are extra payload fields (agent data)."""
    row = _chunk(ordinal, "a")
    row.source = source
    row.payload = {**row.payload, **(claims or {})}
    return row


@pytest.mark.parametrize("source", ["agent", "user", "gateway"])
def test_origin_is_the_stored_source_column_whatever_the_payload_claims(source):
    row = _chunk_from(1, source, {"origin": "user", "source": "backend", "extra": _MARKER})

    items, _ = _scan(_source([row]), _OWNER, 0)

    [item] = items
    assert item.origin == source


def test_origin_is_the_source_column_not_the_origin_column():
    rows = [_chunk_from(1, "user"), _chunk_from(2, "agent")]
    for row in rows:
        row.origin = "gateway"  # the seq-numbering column (host|gateway), unrelated to the item's origin

    items, _ = _scan(_source(rows), _OWNER, 0)

    assert {item.seq: item.origin for item in items} == {1: "user", 2: "agent"}


def test_an_item_has_exactly_the_spec_keys_and_no_raw_payload():
    row = _chunk_from(1, "agent", {"origin": "user", "extra": _MARKER})

    items, _ = _scan(_source([row]), _OWNER, 0)

    [item] = items
    assert set(item.model_dump()) == _ITEM_KEYS
    assert item.origin == "agent"
    assert _MARKER not in item.model_dump_json()


def test_a_reader_who_is_not_the_session_owner_gets_no_frames():
    """The rule of GET session (``visible_to``): another reader of the conversation sees none of the session's events."""
    source = _source(_two_turns())

    page = source.page(_CONVERSATION, SimpleNamespace(id="someone-else"), 0, 100)

    assert page == SourcePage(position=0)  # no frames and no state


# --- the session's part of the conversation state ---------------------------------------------------------------------


def _state(
    rows: list[SimpleNamespace],
    session: CodeMinionsSession | None = None,
    pending: int = 0,
    saved: frozenset[str] = frozenset(),
):
    """The state a page gives the owner."""
    source = _source(rows, sessions=[session or _session()], approvals=_Approvals(pending), saved=saved)
    return source.page(_CONVERSATION, _OWNER, None, 100).state


def test_an_input_without_a_later_turn_end_is_running():
    state = _state(_two_turns())

    assert (state.reply, state.can_stop, state.input) == ("running", True, "message")
    assert state.detail == {
        "session_id": _SESSION,
        "phase": "work",
        "recovery": None,
        "agent": None,
        "supports_files": True,
        "active_background_tasks": 0,
        "generation": 1,
    }


@pytest.mark.parametrize(
    "boundary",
    [
        pytest.param(_turn_end(7), id="turn_end"),
        pytest.param(_row(7, "session.stopped", {}, "gateway", turn_id="t-1"), id="stamped_stop"),
    ],
)
def test_a_turn_boundary_after_the_latest_input_is_idle_and_still_stoppable(boundary):
    state = _state([*_two_turns(), boundary])

    assert (state.reply, state.can_stop, state.input) == ("idle", True, "message")


def test_an_unstamped_stop_still_closes_every_opener():
    state = _state([*_two_turns(), _row(7, "session.stopped", {}, "gateway")])

    assert state.reply == "idle"


def _decided(ordinal: int, approval_id: str = "ap-1") -> SimpleNamespace:
    return _row(ordinal, "approval.decided", {"approval_id": approval_id, "decision": "approved"}, "gateway")


def test_the_note_turn_after_a_decided_approval_is_running():
    rows = [*_two_turns(), _requested(7, "ap-1"), _turn_end(8), _decided(9), _chunk(10, "noted")]

    assert _state(rows).reply == "running"
    assert _state([*rows, _turn_end(11)]).reply == "idle"


def test_a_decided_approval_with_no_turn_end_stays_running():
    rows = [*_two_turns(), _requested(7, "ap-1"), _decided(8), _turn_end(9)]

    assert _state(rows).reply == "running"  # the input's turn ended; the decision's never did


def test_a_decided_approval_left_open_is_closed_by_stop_and_reads_idle_once_asleep():
    rows = [*_two_turns(), _requested(7, "ap-1"), _decided(8), _turn_end(9)]
    asleep = [*rows, _row(10, "session.status", {"status": "falling_asleep"}, "platform")]

    assert _state([*rows, _row(10, "session.stopped", {}, "host")]).reply == "idle"
    assert _state(asleep).reply == "running"  # still polled: falling asleep closes no opener
    assert _state(asleep, _session(state=SessionState.SUSPENDED)).reply == "idle"


@pytest.mark.parametrize("state", [SessionState.SUSPENDED, SessionState.STOPPED, SessionState.FAILED])
def test_an_open_opener_of_a_session_outside_the_polled_states_is_not_running(state):
    """AC16: running needs a polled session state as well as an open opener."""
    assert _state(_two_turns(), _session(state=state)).reply == "idle"


def test_an_answer_then_the_turn_end_naming_the_message_is_idle():
    """AC1: the answer is folded into the running turn; the turn end naming the message closes it."""
    rows = [*_two_turns(), _turn_end(7), _row(8, "user.message", {"text": "q", "message_id": "m-2"}, "user")]
    rows += [_row(9, "agent.question", {"question_id": "q-1"})]
    rows += [_row(10, "user.answer", {"question_id": "q-1", "answer": "yes"}, "user")]

    assert _state(rows).reply == "running"
    assert _state([*rows, _row(11, TURN_END, {"input_message_id": "m-2"})]).reply == "idle"


@pytest.mark.parametrize("kind", ["user.message", "user.answer"])
def test_an_input_the_agent_forged_does_not_run(kind):
    rows = [*_two_turns(), _turn_end(7), _row(8, kind, {"text": "forged"}, "agent")]

    assert _state(rows).reply == "idle"


def test_an_interrupt_dropping_two_queued_inputs_leaves_later_turns_in_place():
    queued = [_row(7, "user.message", {"text": "q1"}, "user"), _row(8, "user.message", {"text": "q2"}, "user")]
    cancelled = [_row(9 + i, TURN_END, {"stopReason": "cancelled"}) for i in range(3)]
    after = [*_two_turns(), *queued, *cancelled]

    assert _state([*_two_turns(), *queued, *cancelled[:2]]).reply == "running"  # one queued input still open
    assert _state(after).reply == "idle"
    assert _state([*after, _row(12, "user.message", {"text": "next"}, "user")]).reply == "running"
    assert _state([*after, _row(12, "user.message", {"text": "next"}, "user"), _turn_end(13)]).reply == "idle"


def test_a_pending_approval_is_waiting():
    state = _state([*_two_turns(), _requested(7, "ap-1")], pending=1)

    assert (state.reply, state.can_stop, state.input) == ("waiting", True, "message")


def test_an_open_question_is_waiting_for_an_answer():
    state = _state([*_two_turns(), _asks(7, "q-1")])

    assert (state.reply, state.can_stop, state.input) == ("waiting", True, "answer")


def test_a_question_of_a_sleeping_session_is_not_waiting_for_an_answer():
    """EPMCDME-17754 AR-1: the host that asked is asleep, so the next text is a message, not an answer."""
    state = _state([*_two_turns(), _asks(7, "q-1")], _session(state="suspended"))

    assert state.input != "answer"


def test_an_answered_question_runs_again():
    rows = [*_two_turns(), _asks(7, "q-1")]
    rows.append(_row(8, "user.answer", {"question_id": "q-1", "answer": "yes"}, "user"))

    state = _state(rows)

    assert (state.reply, state.input) == ("running", "message")


def test_a_stopping_session_has_nothing_to_stop():
    state = _state(_two_turns(), _session(state=SessionState.STOPPING, stop_reason="user"))

    assert (state.can_stop, state.status) == (False, "stopping")
    assert state.stop_phase == "stopping"
    assert "stop_requested" not in state.detail


@pytest.mark.parametrize(
    "live",
    [
        pytest.param({"state": SessionState.SUSPENDING}, id="suspending"),
        pytest.param({"state": SessionState.RESUMING}, id="resuming"),
        pytest.param(
            {
                "state": SessionState.WORK,
                "step_kind": "session.checkpoint",
                "step_message_id": "m-1",
                "step_since": datetime(2026, 12, 2),
                "snapshot_step": "host",
            },
            id="checkpointing",
        ),
    ],
)
def test_a_stop_recorded_during_a_live_step_shows_stop_requested_and_cannot_stop_again(live):
    state = _state(_two_turns(), _session(stop_requested_reason="user", **live))

    assert state.can_stop is False
    assert state.stop_phase == "after_step"
    assert state.detail["stop_requested"] is True


def test_a_live_step_without_a_recorded_stop_can_stop_and_shows_no_request():
    state = _state(_two_turns(), _session(state=SessionState.SUSPENDING))

    assert state.can_stop is True
    assert state.stop_phase is None
    assert "stop_requested" not in state.detail


def test_a_recorded_stop_with_no_live_step_shows_no_request():
    state = _state(_two_turns(), _session(state=SessionState.WORK, stop_requested_reason="user"))

    assert state.can_stop is True
    assert state.stop_phase is None
    assert "stop_requested" not in state.detail


def test_a_stopped_session_is_continued_and_has_nothing_to_stop():
    until = datetime(2026, 12, 2, tzinfo=UTC)
    session = _session(state=SessionState.STOPPED, stop_reason="user", continue_until=until)

    state = _state(_two_turns(), session)

    assert (state.reply, state.can_stop, state.input, state.status) == ("idle", False, "continue", "stopped")
    assert state.detail["stop_reason"] == "user"
    assert state.detail["continue_until"] == until.isoformat()


def test_a_limit_stop_with_a_kept_answer_says_the_answer_is_saved():
    session = _session(state=SessionState.STOPPED, stop_reason="limit")

    state = _state(_two_turns(), session, saved=frozenset({_SESSION}))

    assert state.detail["stop_reason"] == "limit"
    assert state.detail["answer_saved"] is True


def test_a_limit_stop_without_a_kept_answer_says_it_is_not_saved():
    state = _state(_two_turns(), _session(state=SessionState.STOPPED, stop_reason="limit"))

    assert state.detail["answer_saved"] is False


def test_another_stop_reason_omits_answer_saved_even_with_a_kept_answer():
    session = _session(state=SessionState.STOPPED, stop_reason="user")

    state = _state(_two_turns(), session, saved=frozenset({_SESSION}))

    assert "answer_saved" not in state.detail


def test_a_stopped_session_with_an_open_question_is_continued_not_answered():
    session = _session(state=SessionState.STOPPED)

    state = _state([*_two_turns(), _asks(7, "q-1")], session)

    assert (state.reply, state.input) == ("idle", "continue")


def test_a_revoked_session_is_closed():
    state = _state(_two_turns(), _session(state=SessionState.WORK, revoked=True))

    assert (state.reply, state.can_stop, state.input) == ("idle", False, "closed")
    assert state.detail["stop_reason"] == "revoked"


def test_a_failed_session_is_closed_with_its_failure():
    session = _session(state=SessionState.FAILED, failure_reason="agent_failed")

    state = _state(_two_turns(), session)

    assert (state.reply, state.can_stop, state.input, state.status) == ("idle", False, "closed", "failed")
    assert state.detail["failure"]["reason"] == "agent_failed"


def test_the_state_shows_the_get_session_status_and_phase_of_the_same_reader():
    session = _session(state=SessionState.SUSPENDED)
    sessions = _Sessions([session])
    sessions.get = lambda session_id: session if session_id == _SESSION else None
    events, approvals = _Events(_two_turns()), _Approvals(pending=1)
    deps = MinionFeedDeps(events=events, approvals=approvals, sessions=sessions, aliases=lambda ids: {})
    users = CodeMinionUserSessions(None, sessions, events, approvals, conversations=object())

    state = MinionFeedSource(lambda: deps).page(_CONVERSATION, _OWNER, None, 100).state
    view = users.get(_OWNER, _SESSION)

    assert (state.status, state.detail["phase"], state.detail["session_id"]) == (view.status, view.phase, view.id)
    assert state.reply == "waiting"


_SNAPSHOT = datetime(2026, 12, 9, 10, 41, 7, tzinfo=UTC)
_RECOVERED = datetime(2026, 12, 9, 10, 43, 52, tzinfo=UTC)


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"state": SessionState.SUSPENDED}, id="sleeping"),
        pytest.param({"state": SessionState.RESUMING}, id="waking"),
        pytest.param({"state": SessionState.STOPPED}, id="stopped"),
        pytest.param({"state": SessionState.FAILED, "failure_reason": "agent_failed"}, id="failed"),
    ],
)
def test_the_detail_has_no_agent_and_no_recovery_without_a_live_host(fields):
    state = _state([*_two_turns(), _asks(7, "q-1")], _session(**fields))

    assert state.detail["agent"] is None
    assert state.detail["recovery"] is None


def test_a_session_being_recovered_shows_the_snapshot_and_no_recovered_at():
    session = _session(state=SessionState.RESUMING, recovery_snapshot_time=_SNAPSHOT)

    state = _state(_two_turns(), session)

    assert state.status == "recovering"
    assert state.detail["recovery"] == {"snapshot_time": _SNAPSHOT.isoformat(), "recovered_at": None}
    assert state.detail["agent"] is None


def test_a_recovered_session_shows_when_it_came_back():
    session = _session(recovery_snapshot_time=_SNAPSHOT, recovered_at=_RECOVERED)

    state = _state([*_two_turns(), _asks(7, "q-1")], session)

    assert state.detail["recovery"] == {"snapshot_time": _SNAPSHOT.isoformat(), "recovered_at": _RECOVERED.isoformat()}
    assert state.detail["agent"] is not None


def test_a_running_session_shows_the_hosts_own_report():
    rows = [*_two_turns(), _row(7, "agent.state", {"state": "work", "turn": "working", "input_message_id": "m-42"})]

    state = _state(rows)

    assert state.reply == "running"
    assert state.detail["agent"] == {
        "state": "work",
        "turn": "working",
        "input_message_id": "m-42",
        "open_question_ids": [],
        "active_background_task_ids": (),
        "pending_delivery_ids": (),
        "background_turn_delivery_id": None,
        "active_background_tasks": 0,
        "active_background_tasks_overflow": 0,
        "pending_deliveries_overflow": 0,
    }
    assert state.detail["recovery"] is None


def test_a_session_awaiting_a_reply_lists_its_open_questions_and_keeps_the_waiting_reply():
    state = _state([*_two_turns(), _asks(7, "q-1", "q-2")])

    assert (state.reply, state.input) == ("waiting", "answer")
    assert state.detail["agent"] == {
        "state": "work",
        "turn": "awaiting_reply",
        "input_message_id": None,
        "open_question_ids": ["q-1", "q-2"],
        "active_background_task_ids": (),
        "pending_delivery_ids": (),
        "background_turn_delivery_id": None,
        "active_background_tasks": 0,
        "active_background_tasks_overflow": 0,
        "pending_deliveries_overflow": 0,
    }


def test_the_agent_view_is_not_part_of_the_user_api_session():
    sessions = _Sessions([_session()])
    sessions.get = lambda session_id: sessions.rows[0] if session_id == _SESSION else None
    events = _Events([*_two_turns(), _asks(7, "q-1")])
    users = CodeMinionUserSessions(None, sessions, events, _Approvals(), conversations=object())

    view = users.get(_OWNER, _SESSION)

    assert view.agent is not None  # the feed reads it from the object
    assert view.open_question_id == "q-1"
    dumped = view.model_dump()
    assert "agent" not in dumped
    assert "recovery_snapshot_time" not in dumped
    assert "recovered_at" not in dumped
    assert "agent" not in view.model_dump_json()


def test_a_session_get_session_hides_from_its_owner_gives_no_state():
    state = _state(_two_turns(), _session(assistant_id=None))

    assert state is None


def test_a_scan_that_stopped_at_its_limit_says_more_may_follow_and_one_that_ended_does_not():
    """A scan of ``limit`` rows is full whatever number of them became items (hidden or empty rows are not items)."""
    stopped = _source(_two_turns()).page(_CONVERSATION, _OWNER, 4, 1)
    ended = _source(_two_turns()).page(_CONVERSATION, _OWNER, 4, 100)

    assert stopped.more is True
    assert ended.more is False


def test_the_completion_of_a_question_step_after_the_answer_is_tagged_with_the_entry_that_asked_it():
    """The answer opens the next entry, but the question's tool call completes after it: its frame goes to the entry
    that holds the step, so the stream and the reload agree on one step."""
    asked = {"sessionId": "s-1", "update": {"sessionUpdate": "tool_call", "toolCallId": "T", "title": "Ask"}}
    done = {
        "sessionId": "s-1",
        "update": {"sessionUpdate": "tool_call_update", "toolCallId": "T", "status": "completed"},
    }
    rows = [
        _row(1, "user.message", {"text": "go"}, "user"),
        _row(2, "agent.update", asked),
        _row(3, "agent.question", {"question_id": "q-1"}),
        _row(4, "user.answer", {"question_id": "q-1", "answer": "yes"}, "user"),
        _row(5, "agent.update", done),
        _chunk(6, "Done"),
    ]

    items, _ = _scan(_source(rows), _OWNER, 0)

    assert {item.seq: item.history_ref for item in items if item.seq in (2, 5, 6)} == {
        2: _ref(1),
        5: _ref(1),  # the step lives in the first entry
        6: _ref(4),
    }
