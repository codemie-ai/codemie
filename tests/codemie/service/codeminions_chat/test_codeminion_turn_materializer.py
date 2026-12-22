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
"""The ``codeminion`` materializer over fakes: one history entry per user input, read in batch for a whole page."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from codemie.configs import config
from codemie.core.constants import ChatRole
from codemie.core.tool_step_states import CANCELLED_MESSAGE
from codemie.repository.codeminions_event_repository import EventMarker
from codemie.repository.codeminions_turn_boundaries import OPENER_RULE_KINDS, Pairing, pair_openers
from codemie.rest_api.models.conversation import Conversation, GeneratedMessage, HistoryRef
from codemie.service.codeminions.sessions.user_kinds import VISIBLE_KINDS
from codemie.service.codeminions_chat import codeminion_turn_materializer as module
from codemie.service.codeminions_chat import registration
from codemie.service.codeminions_chat.chat_projection import TURN_END
from codemie.service.codeminions_chat.codeminion_turn_materializer import (
    CODEMINION_REF_KIND,
    CodeMinionTurnMaterializer,
    HistorySources,
    entry_extents,
    input_ref,
    materialize_codeminion_costs,
    parse_ref,
    span_of,
)
from codemie.service.conversation import history_materializer
from codemie.service.conversation.message_exporter import ExportFormat, MessageExporter
from tests.codemie.codeminions_approval_rows import approval_row

_SESSION = "s-1"
_CONVERSATION = "c-1"
_ASSISTANT = "a-1"


def _row(  # noqa: PLR0913 - a stored event's columns
    ordinal: int,
    kind: str,
    payload: dict[str, Any] | None,
    source: str = "agent",
    turn_id: str | None = None,
    session_id: str = _SESSION,
) -> SimpleNamespace:
    return SimpleNamespace(
        session_id=session_id,
        ordinal=ordinal,
        time="2026-12-01T00:00:00Z",
        kind=kind,
        source=source,
        payload=payload,
        turn_id=turn_id,
    )


def _message(ordinal: int, text: str, session_id: str = _SESSION, message_id: str | None = None) -> SimpleNamespace:
    payload: dict[str, Any] = {"text": text}
    if message_id is not None:
        payload["message_id"] = message_id
    return _row(ordinal, "user.message", payload, "user", session_id=session_id)


def _chunk(ordinal: int, text: str, session_id: str = _SESSION, parent: str | None = None) -> SimpleNamespace:
    update: dict[str, Any] = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
    if parent is not None:
        update["_meta"] = {"claudeCode": {"parentToolUseId": parent}}
    return _row(ordinal, "agent.update", {"sessionId": session_id, "update": update}, session_id=session_id)


def _tool_call(ordinal: int, tool_call_id: str) -> SimpleNamespace:
    update = {"sessionUpdate": "tool_call", "toolCallId": tool_call_id, "title": "Read"}
    return _row(ordinal, "agent.update", {"sessionId": _SESSION, "update": update})


def _turn_end(
    ordinal: int, turn_id: str | None = None, session_id: str = _SESSION, input_message_id: str | None = None
) -> SimpleNamespace:
    payload: dict[str, Any] = {"stopReason": "end_turn"}
    if input_message_id is not None:
        payload["input_message_id"] = input_message_id
    return _row(ordinal, TURN_END, payload, turn_id=turn_id, session_id=session_id)


def _refused(ordinal: int, message_id: str) -> SimpleNamespace:
    error = {"code": "message.invalid", "message": "no", "retryable": False}
    return _row(ordinal, "message.refused", {"message_id": message_id, "error": error}, "host")


def _requested(ordinal: int, approval_id: str) -> SimpleNamespace:
    payload = {"approval_id": approval_id, "kind": "git.push", "scope": {"ref": "main"}}
    return _row(ordinal, "approval.requested", payload, "gateway")


def _decided(ordinal: int, approval_id: str, decision: str = "approved") -> SimpleNamespace:
    return _row(ordinal, "approval.decided", {"approval_id": approval_id, "decision": decision}, "gateway")


def _rule_row(row: Any) -> SimpleNamespace:
    """A stored row (or marker) as the pairing reads it."""
    payload = getattr(row, "payload", None) or {}
    return SimpleNamespace(
        ordinal=row.ordinal,
        kind=row.kind,
        source=getattr(row, "source", "user"),
        message_id=payload.get("message_id", getattr(row, "message_id", None)),
        input_message_id=payload.get("input_message_id", getattr(row, "input_message_id", None)),
        approval_id=payload.get("approval_id", getattr(row, "approval_id", None)),
    )


def _pairing(rows: list[Any]) -> Pairing:
    return pair_openers(_rule_row(row) for row in rows if row.kind in OPENER_RULE_KINDS)


class _Events:
    """Stored rows, counting each batched read."""

    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self.rows = sorted(rows, key=lambda row: (row.session_id, row.ordinal))
        self.calls: list[str] = []
        self.between: list[tuple[list[str], int, int | None]] = []

    def markers(self, session_ids, kinds) -> list[EventMarker]:
        self.calls.append("markers")
        return [
            EventMarker(row.session_id, row.ordinal, row.kind, row.turn_id, (row.payload or {}).get("reason"))
            for row in self.rows
            if row.session_id in session_ids and row.kind in kinds
        ]

    def pairings(self, session_ids) -> dict[str, Pairing]:
        """The repository's read: the real pairing over the stored rule rows (no outbox rows here)."""
        self.calls.append("pairings")
        return {
            session_id: _pairing([row for row in self.rows if row.session_id == session_id])
            for session_id in session_ids
        }

    def visible_between(self, session_ids, after: int, upto: int | None):
        self.calls.append("visible_between")
        self.between.append((list(session_ids), after, upto))
        return [
            row
            for row in self.rows
            if row.session_id in session_ids
            and row.ordinal > after
            and (upto is None or row.ordinal <= upto)
            and row.kind in VISIBLE_KINDS
        ]

    def tool_call_ordinals(self, session_id: str, tool_call_ids) -> dict[str, int]:
        self.calls.append("tool_call_ordinals")
        wanted = set(tool_call_ids)
        found: dict[str, int] = {}
        for row in self.rows:
            update = (row.payload or {}).get("update") if row.session_id == session_id else None
            if isinstance(update, dict) and update.get("sessionUpdate") == "tool_call":
                found.setdefault(update["toolCallId"], row.ordinal)
        return {key: value for key, value in found.items() if key in wanted}


class _Approvals:
    """Every approval id has a decided row whose lifetime already ended, with a stored display preview."""

    def __init__(self) -> None:
        self.asked: list[list[str]] = []
        self.pending: set[str] = set()  # the ids whose row is still waiting for a decision

    def by_ids(self, session_id: str, approval_ids: list[str]) -> dict[str, Any]:
        self.asked.append(list(approval_ids))
        return {
            approval_id: approval_row(
                id=approval_id,
                state="pending",
            )
            if approval_id in self.pending
            else approval_row(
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


def _session(**overrides: Any) -> SimpleNamespace:
    values = {
        "id": _SESSION,
        "user_id": "u-1",
        "assistant_id": _ASSISTANT,
        "conversation_id": _CONVERSATION,
        "task": "fix the bug",
        "current_turn_id": "turn-live",
        "configuration": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class _World:
    def __init__(self, rows: list[SimpleNamespace], *sessions: Any) -> None:
        self.events = _Events(rows)
        self.approvals = _Approvals()
        self.sessions = list(sessions) or [_session()]
        self.session_lists = 0
        self.alias_lookups = 0

    def _sessions_of(self, conversation_id: str) -> list[Any]:
        self.session_lists += 1
        return [session for session in self.sessions if session.conversation_id == conversation_id]

    def _aliases(self, ids) -> dict[str, str | None]:
        self.alias_lookups += 1
        return {}

    def sources(self) -> HistorySources:
        return HistorySources(
            events=self.events,
            approvals=self.approvals,
            sessions_of=self._sessions_of,
            aliases=self._aliases,
        )

    def materializer(self, replay_v2: bool = True) -> CodeMinionTurnMaterializer:
        return CodeMinionTurnMaterializer(self.sources, replay_v2=lambda: replay_v2)

    def expand(self, entries: list[GeneratedMessage], conversation: Conversation | None = None, replay_v2: bool = True):
        return self.materializer(replay_v2)(entries, conversation or _conversation())


def _pair(ordinal: int, index: int = 0, session_id: str = _SESSION, text: str = "stored") -> list[GeneratedMessage]:
    ref = HistoryRef(kind=CODEMINION_REF_KIND, ref=input_ref(session_id, ordinal))
    date = datetime(2026, 12, 1, 0, 0, index)
    return [
        GeneratedMessage(role=ChatRole.USER, message=text, history_index=index, date=date, history_ref=ref),
        GeneratedMessage(role=ChatRole.ASSISTANT, history_index=index, date=date, history_ref=ref),
    ]


def _conversation(history: list[GeneratedMessage] | None = None) -> Conversation:
    return Conversation(
        id=_CONVERSATION, conversation_id=_CONVERSATION, initial_assistant_id=_ASSISTANT, history=history or []
    )


_FINISHED_TURN = [
    _message(1, "hello"),
    _chunk(2, "Hi there"),
    _requested(3, "apr-1"),
    _decided(4, "apr-1"),
    _requested(5, "apr-2"),
    _turn_end(6, turn_id="turn-0"),
]


def _cards(message: GeneratedMessage) -> dict[str, Any]:
    return {thought.id: thought for thought in message.thoughts or [] if thought.id.startswith("apr-")}


def _answers(expanded: list[GeneratedMessage]) -> list[str]:
    return [message.message for message in expanded if message.role == ChatRole.ASSISTANT]


# --- the reference --------------------------------------------------------------------------------------------------


def test_the_ref_names_the_session_and_the_input_ordinal():
    assert input_ref("s-1", 7) == "s-1:7"
    assert parse_ref("s-1:7") == ("s-1", 7)
    assert parse_ref("a:b:c:12") == ("a:b:c", 12)
    assert parse_ref("s-1") is None
    assert parse_ref("s-1:x") is None
    assert parse_ref(":3") is None


def test_one_entry_per_input_and_the_boundary_inside_each():
    markers = [
        EventMarker(_SESSION, 1, "user.message", None, None),
        EventMarker(_SESSION, 3, TURN_END, "turn-0", None),
        EventMarker(_SESSION, 4, "user.message", None, None),
        EventMarker(_SESSION, 6, "user.answer", None, None),
        EventMarker(_SESSION, 7, TURN_END, "turn-1", None),
    ]

    spans = entry_extents(markers, _pairing(markers))

    assert [(s.key, s.start, s.end, s.turn_id, s.finished) for s in spans] == [
        (1, 1, 4, "turn-0", True),
        (4, 4, 6, None, True),
        (6, 6, None, "turn-1", True),
    ]


def test_a_message_sent_during_a_turn_starts_after_that_turn_ends():
    markers = [
        EventMarker(_SESSION, 1, "user.message", None, None),
        EventMarker(_SESSION, 2, "user.message", None, None),
        EventMarker(_SESSION, 4, TURN_END, "turn-0", None),
    ]

    spans = entry_extents(markers, _pairing(markers))

    assert [(s.key, s.start, s.end, s.turn_id) for s in spans] == [(1, 1, 5, "turn-0"), (2, 5, None, None)]
    assert span_of(spans, 2).key == 1  # the second input's own event lies in the first entry
    assert span_of(spans, 5).key == 2


def test_a_message_behind_an_open_turn_has_not_started():
    markers = [
        EventMarker(_SESSION, 1, "user.message", None, None),
        EventMarker(_SESSION, 2, "user.message", None, None),
    ]

    spans = entry_extents(markers, _pairing(markers))

    assert [(s.key, s.start, s.end, s.finished) for s in spans] == [(1, 1, None, False), (2, None, None, False)]
    assert span_of(spans, 9).key == 1


def test_a_session_with_no_input_has_one_virtual_entry():
    markers = [EventMarker(_SESSION, 4, TURN_END, "turn-0", None)]

    spans = entry_extents(markers, _pairing(markers))

    assert [(s.key, s.start, s.end, s.turn_id, s.finished) for s in spans] == [(0, 0, None, "turn-0", True)]


# --- the expansion --------------------------------------------------------------------------------------------------


def test_finished_entry_expands_with_answer_thoughts_cards_and_its_money_link():
    world = _World(_FINISHED_TURN)

    user, answer = world.expand(_pair(1))

    assert user.message == "hello"
    assert answer.message == "Hi there"
    assert set(_cards(answer)) == {"apr-1", "apr-2"}
    assert answer.request_id == "turn-0"
    assert (answer.money_spent, answer.money_spent_pending) == (0.0, True)
    assert (answer.input_tokens, answer.output_tokens) == (None, None)
    assert answer.in_progress is False
    assert answer.status == "success"
    assert answer.assistant_id == _ASSISTANT
    assert user.history_ref == answer.history_ref
    assert (user.history_index, answer.history_index) == (0, 0)


def _setup_phase(ordinal: int, phase: str, state: str, name: str, **extra: Any) -> SimpleNamespace:
    return _row(ordinal, "setup.phase", {"phase": phase, "state": state, "name": name, **extra}, "host")


def _setup_gateway(ordinal: int, method: str, url: str) -> SimpleNamespace:
    payload = {"decision": "allow", "route": "integration", "method": method, "url": url, "phase": "setup"}
    return _row(ordinal, "gateway.decision", payload, "gateway")


def test_a_finished_turn_keeps_the_gateway_origin_and_nests_setup_records_under_their_step():
    """The stored turn is what the client merge builds from the live frames: the gateway records carry
    ``source: gateway`` (the UI shows the verified record only then) and sit under their clone step in the tree."""
    url = "https://github.com/obra/superpowers-marketplace.git"
    rows = [
        _message(1, "hello"),
        _setup_phase(2, "clone", "started", "market"),
        _setup_gateway(3, "GET", f"{url}/info/refs?service=git-upload-pack"),
        _setup_gateway(4, "POST", f"{url}/git-upload-pack"),
        _setup_phase(5, "clone", "done", "market"),
        _setup_phase(6, "plugins", "started", "superpowers", input={"plugin": "superpowers"}),
        _setup_phase(7, "plugins", "done", "superpowers"),
        _chunk(8, "Hi there"),
        _turn_end(9, turn_id="turn-0"),
    ]
    session = _session(configuration={"repositories": [{"name": "market", "url": url}]})
    world = _World(rows, session)

    _, answer = world.expand(_pair(1))

    [setup] = [thought for thought in answer.thoughts if thought.id == "setup"]
    steps = {child.id: child for child in setup.children}
    assert set(steps) == {"setup:clone:market", "setup:plugins:superpowers"}
    records = steps["setup:clone:market"].children
    assert [(record.id, record.parent_id, record.source) for record in records] == [
        ("gw:3", "setup:clone:market", "gateway"),
        ("gw:4", "setup:clone:market", "gateway"),
    ]
    assert all((record.metadata or {}).get("kind") == "gateway_verified" for record in records)
    assert steps["setup:plugins:superpowers"].source == "host"
    assert [thought.id for thought in answer.thoughts if thought.id.startswith("gw:")] == []


@pytest.mark.parametrize("replay_v2", [True, False])
@pytest.mark.parametrize(
    "setup_rows, children",
    [
        ([], []),
        ([("clone", "started"), ("clone", "done")], ["setup:clone:market"]),
        ([("script", "started"), ("script", "done")], ["setup:script"]),
    ],
    ids=["no repositories and no script", "a clone step", "a script step"],
)
def test_the_setup_stage_of_a_finished_turn_is_stored_as_the_live_feed_shows_it(replay_v2, setup_rows, children):
    """The live feed shows the Setup top of every run; the reload keeps it too, also for a run with no steps."""
    rows = [_message(1, "hello")]
    for ordinal, (phase, state) in enumerate(setup_rows, start=2):
        extra = (
            {"input": {"name": "market", "url": "https://example.com/m.git"}}
            if phase == "clone"
            else {"command": "make"}
        )
        rows.append(_setup_phase(ordinal, phase, state, "market" if phase == "clone" else "", **extra))
    rows += [_row(10, "setup.done", {"result": "ok"}, "host"), _chunk(11, "Hi there"), _turn_end(12, turn_id="turn-0")]

    with patch("codemie.service.external_agent.turns.is_replay_v2_enabled", return_value=replay_v2):
        _, answer = _World(rows).expand(_pair(1))

    [setup] = [thought for thought in answer.thoughts if thought.id == "setup"]
    assert [child.id for child in setup.children] == children
    assert setup.in_progress is False


@pytest.mark.parametrize("replay_v2", [True, False])
def test_the_setup_card_of_a_running_turn_keeps_in_progress_in_both_replay_modes(replay_v2):
    """A started-only setup (no ``setup.done``, no turn end) is still running; the legacy filter must not clear it."""
    rows = [
        _message(1, "hello"),
        _setup_phase(2, "clone", "started", "market", input={"name": "market", "url": "https://example.com/m.git"}),
    ]

    _, answer = _World(rows).expand(_pair(1), replay_v2=replay_v2)

    [setup] = [thought for thought in answer.thoughts if thought.id == "setup"]
    assert setup.in_progress is True


def _status_row(ordinal: int, status: str, **extra: Any) -> SimpleNamespace:
    return _row(ordinal, "session.status", {"status": status, **extra}, "platform")


def test_an_entry_whose_session_failed_in_setup_is_finished_without_a_turn_end():
    """The reload shows the same close the live feed gets from the failure: no loader on a turn that never ends."""
    rows = [
        _message(1, "hello"),
        _setup_phase(2, "clone", "started", "market"),
        _setup_phase(3, "clone", "failed", "market"),
        _row(4, "setup.done", {"result": "failed: boom"}, "host"),
        _status_row(5, "failed", reason="setup_failed"),
    ]

    _, answer = _World(rows).expand(_pair(1))

    assert answer.in_progress is False
    assert [thought.id for thought in answer.thoughts] == ["setup", "status:5"]


def test_a_failed_session_that_was_recovered_and_works_again_is_still_running():
    rows = [
        _message(1, "hello"),
        _status_row(2, "failed", reason="host_lost"),
        _status_row(3, "work", reason="recovered"),
        _chunk(4, "back"),
    ]

    _, answer = _World(rows).expand(_pair(1))

    assert answer.in_progress is True


def test_a_turn_waiting_on_an_approval_is_not_finished_by_a_sleeping_session():
    rows = [_message(1, "hello"), _requested(2, "apr-1"), _status_row(3, "suspended")]

    _, answer = _World(rows).expand(_pair(1))

    assert answer.in_progress is True
    assert _cards(answer)["apr-1"].interrupted is True


def test_a_finished_entry_keeps_the_card_of_an_approval_that_is_still_pending():
    """A decision made after the turn ended still resumes the session (and ``live.decisions`` lists it): its card
    stays waiting, the others of the entry are closed."""
    world = _World(_FINISHED_TURN)
    world.approvals.pending = {"apr-2"}

    _, answer = world.expand(_pair(1))

    card = _cards(answer)["apr-2"]
    assert card.interrupted is True
    assert card.aborted is False
    assert (card.metadata or {}).get("state") != "closed"
    assert answer.in_progress is False


def test_a_finished_entry_closes_the_card_whose_approval_is_no_longer_pending():
    _, answer = _World(_FINISHED_TURN).expand(_pair(1))

    card = _cards(answer)["apr-2"]
    assert (card.metadata or {}).get("state") == "closed"


def test_the_answer_is_not_repeated_as_a_thought():
    world = _World(_FINISHED_TURN)

    _, answer = world.expand(_pair(1))

    assert not [thought for thought in answer.thoughts if thought.id.startswith("agent:text:")]


def test_card_waiting_at_the_boundary_is_closed_and_one_approved_before_shows_approved_after_its_lifetime():
    world = _World(_FINISHED_TURN)

    _, answer = world.expand(_pair(1))
    cards = _cards(answer)

    closed = cards["apr-2"]
    assert closed.interrupted is False
    assert closed.aborted is True
    assert closed.message == CANCELLED_MESSAGE
    assert closed.metadata["state"] == "closed"
    approved = cards["apr-1"]
    assert (approved.interrupted, approved.aborted, approved.message) == (False, False, "Allowed")
    assert "state" not in approved.metadata


def test_entry_opened_by_a_user_answer_shows_that_answer():
    rows = [
        _message(1, "first"),
        _turn_end(2, turn_id="turn-0"),
        _row(3, "user.answer", {"answer": "yes, push it"}, "user"),
        _chunk(4, "Pushed"),
        _turn_end(5, turn_id="turn-1"),
    ]
    world = _World(rows)

    user, answer = world.expand(_pair(3))

    assert (user.message, answer.message, answer.request_id) == ("yes, push it", "Pushed", "turn-1")


def test_an_answer_entry_does_not_show_the_text_before_the_answer_as_its_reply():
    rows = [
        _message(1, "go", message_id="m-a"),
        _chunk(2, "before"),
        _row(3, "agent.question", {"question_id": "q-1"}),
        _row(4, "user.answer", {"question_id": "q-1", "answer": "yes"}, "user"),
        _turn_end(5, turn_id="turn-0", input_message_id="m-a"),
    ]
    world = _World(rows)

    _, _, answer_user, answer = world.expand([*_pair(1, 0), *_pair(4, 1)])

    assert (answer_user.message, answer.request_id) == ("yes", "turn-0")
    assert answer.message != "before"


def test_a_session_with_no_input_event_shows_the_task_on_the_virtual_entry():
    world = _World([_chunk(1, "Working"), _turn_end(2, turn_id="turn-0")])

    user, answer = world.expand(_pair(0))

    assert (user.message, answer.message, answer.request_id) == ("fix the bug", "Working", "turn-0")


def test_a_message_sent_mid_turn_waits_and_the_turn_is_billed_once_on_its_own_entry():
    rows = [
        _message(1, "start"),
        _chunk(2, "working on it"),
        _requested(3, "apr-1"),
        _message(4, "also do this"),  # sent mid-turn: queued behind the running turn
        _chunk(5, "done"),
        _turn_end(6, turn_id="turn-0"),  # an old host's turn end: it closes the oldest input
    ]
    world = _World(rows)

    first_user, first, second_user, second = world.expand([*_pair(1, 0), *_pair(4, 1)])

    assert (first_user.message, first.message) == ("start", "done")
    assert (second_user.message, second.message) == ("also do this", "")
    assert first.in_progress is False
    assert (first.request_id, first.money_spent_pending) == ("turn-0", True)
    assert (second.in_progress, second.request_id) == (True, "turn-live")  # its turn runs now
    assert _cards(first)["apr-1"].metadata["state"] == "closed"


def test_a_follow_up_sent_mid_turn_holds_its_own_answer_after_a_reload():
    rows = [
        _message(1, "a", message_id="m-a"),
        _chunk(2, "working on a"),
        _message(3, "b", message_id="m-b"),  # sent during a's turn: queued behind it
        _chunk(4, "a done"),
        _turn_end(5, "turn-a", input_message_id="m-a"),
        _chunk(6, "b done"),
        _turn_end(7, "turn-b", input_message_id="m-b"),
    ]
    world = _World(rows)

    a_user, a, b_user, b = world.expand([*_pair(1, 0), *_pair(3, 1)])

    assert (a_user.message, a.message, a.request_id, a.turn_ids) == ("a", "a done", "turn-a", ["turn-a"])
    assert (b_user.message, b.message, b.request_id, b.turn_ids) == ("b", "b done", "turn-b", ["turn-b"])
    assert (a.in_progress, b.in_progress) == (False, False)


def test_follow_ups_queued_behind_one_turn_each_start_after_the_one_before_closes():
    rows = [
        _message(1, "a", message_id="m-a"),
        _message(2, "b", message_id="m-b"),
        _message(3, "c", message_id="m-c"),
        _chunk(4, "a done"),
        _turn_end(5, "turn-a", input_message_id="m-a"),
        _chunk(6, "b done"),
        _turn_end(7, "turn-b", input_message_id="m-b"),
        _chunk(8, "c done"),
        _turn_end(9, "turn-c", input_message_id="m-c"),
    ]
    world = _World(rows)

    expanded = world.expand([*_pair(1, 0), *_pair(2, 1), *_pair(3, 2)])

    assert [m.message for m in expanded if m.role == ChatRole.USER] == ["a", "b", "c"]
    assert [(m.message, m.request_id) for m in expanded if m.role == ChatRole.ASSISTANT] == [
        ("a done", "turn-a"),
        ("b done", "turn-b"),
        ("c done", "turn-c"),
    ]


def test_a_follow_up_queued_behind_a_refused_input_starts_after_the_refusal():
    rows = [
        _message(1, "a", message_id="m-a"),
        _message(2, "b", message_id="m-b"),
        _refused(3, "m-a"),
        _chunk(4, "b done"),
        _turn_end(5, "turn-b", input_message_id="m-b"),
    ]
    world = _World(rows)

    _, a, b_user, b = world.expand([*_pair(1, 0), *_pair(2, 1)])

    assert (a.message, a.request_id, a.in_progress) == ("", None, False)
    assert (b_user.message, b.message, b.request_id) == ("b", "b done", "turn-b")


def test_a_follow_up_queued_behind_an_open_turn_is_empty_until_that_turn_closes():
    rows = [_message(1, "a", message_id="m-a"), _message(2, "b", message_id="m-b"), _chunk(3, "a so far")]
    world = _World(rows)

    _, a, b_user, b = world.expand([*_pair(1, 0), *_pair(2, 1)])

    assert (a.message, a.in_progress, a.request_id) == ("", True, "turn-live")
    assert _texts(a) == {"agent:text:3": "a so far"}
    assert (b_user.message, b.message, b.in_progress, b.request_id) == ("b", "", True, None)


def test_open_last_entry_is_live_and_carries_the_current_turn_id():
    rows = [_chunk(1, "zero"), _turn_end(2, "t0"), _message(3, "go on"), _chunk(4, "partial"), _requested(5, "apr-9")]
    world = _World(rows)

    user, answer = world.expand(_pair(3))

    assert (user.message, answer.message) == ("go on", "")
    assert _texts(answer) == {"agent:text:4": "partial"}
    assert answer.in_progress is True
    assert answer.status is None
    assert answer.request_id == "turn-live"
    assert _cards(answer)["apr-9"].interrupted is True  # still waiting: nothing finished the entry


def _texts(entry) -> dict[str, str]:
    return {thought.id: thought.message for thought in entry.thoughts if thought.id.startswith("agent:text:")}


_RUNS = [_message(1, "go"), _chunk(2, "Reading "), _chunk(3, "files"), _tool_call(4, "tc-1"), _chunk(5, "So far")]


@pytest.mark.parametrize("replay_v2", [True, False])
def test_an_unfinished_turn_keeps_its_last_text_run_as_a_thought_and_has_no_answer(replay_v2):
    _, answer = _World(list(_RUNS)).expand(_pair(1), replay_v2=replay_v2)

    assert answer.message == ""
    assert answer.in_progress is True
    assert answer.status is None
    assert _texts(answer) == {"agent:text:2": "Reading files", "agent:text:5": "So far"}


@pytest.mark.parametrize("replay_v2", [True, False])
def test_a_finished_turn_still_answers_with_its_last_text_run(replay_v2):
    _, answer = _World([*_RUNS, _turn_end(6, "t0")]).expand(_pair(1), replay_v2=replay_v2)

    assert answer.message == "So far"
    assert _texts(answer) == {"agent:text:2": "Reading files"}


@pytest.mark.parametrize("replay_v2", [True, False])
def test_a_failed_session_without_a_turn_end_folds_its_text_into_the_answer(replay_v2):
    rows = [*_RUNS, _status_row(6, "failed", reason="host_lost")]

    _, answer = _World(rows).expand(_pair(1), replay_v2=replay_v2)

    assert answer.in_progress is False
    assert answer.message == "So far"
    assert "agent:text:5" not in _texts(answer)


@pytest.mark.parametrize("replay_v2", [True, False])
def test_an_unfinished_budget_failure_keeps_the_error_text_as_the_answer(replay_v2):
    refused = {"reason": "budget_exceeded", "scope": "project", "model": "gpt-x"}
    rows = [_message(1, "go"), _chunk(2, "thinking"), _row(3, "llm.refused", refused, "gateway")]

    _, answer = _World(rows).expand(_pair(1), replay_v2=replay_v2)

    assert answer.message == config.LITELLM_MSG_BUDGET_EXCEEDED


def test_the_answer_is_the_last_run_of_main_text_and_earlier_runs_stay_thoughts():
    rows = [_message(1, "go"), _chunk(2, "Reading "), _chunk(3, "the file"), _tool_call(4, "tc-1")]
    rows += [_chunk(5, "All "), _chunk(6, "good"), _turn_end(7, "t0")]
    world = _World(rows)

    _, answer = world.expand(_pair(1))

    assert answer.message == "All good"
    texts = {thought.id: thought.message for thought in answer.thoughts if thought.id.startswith("agent:text:")}
    assert texts == {"agent:text:2": "Reading the file"}


def test_a_budget_failure_answers_with_its_error_text():
    refused = {"reason": "budget_exceeded", "scope": "project", "model": "gpt-x"}
    rows = [_message(1, "go"), _chunk(2, "thinking"), _row(3, "llm.refused", refused, "gateway"), _turn_end(4, "t0")]
    world = _World(rows)

    _, answer = world.expand(_pair(1))

    assert answer.message == config.LITELLM_MSG_BUDGET_EXCEEDED


def test_no_reader_gets_approval_previews():
    world = _World(_FINISHED_TURN)

    _, answer = world.expand(_pair(1))

    assert all("request" not in (thought.metadata or {}) for thought in answer.thoughts)
    # the decided rows give the previews' state; the one still waiting is only asked for whether its row is pending
    assert world.approvals.asked == [["apr-1"], ["apr-2"]]


# --- what stays raw -------------------------------------------------------------------------------------------------


def test_entry_of_another_conversations_session_stays_raw():
    world = _World(_FINISHED_TURN, _session(conversation_id="other"))
    entries = _pair(1)

    assert world.expand(entries) == entries
    assert world.events.calls == []


def test_entry_of_an_unknown_input_stays_raw_and_reads_no_event():
    world = _World(_FINISHED_TURN)
    entries = _pair(5)

    assert world.expand(entries) == entries
    assert world.events.calls == ["markers"]


def test_a_malformed_or_foreign_ref_stays_raw_and_reads_nothing():
    world = _World(_FINISHED_TURN)
    malformed = GeneratedMessage(
        role=ChatRole.ASSISTANT, history_index=0, history_ref=HistoryRef(kind=CODEMINION_REF_KIND, ref="no-ordinal")
    )

    assert world.expand([malformed]) == [malformed]
    assert world.session_lists == 0


# --- the batch read -------------------------------------------------------------------------------------------------


def _many_sessions_rows() -> list[SimpleNamespace]:
    """Three finished turns in each of two sessions; only s-1 runs a tool whose subagent writes the answer."""
    rows: list[SimpleNamespace] = []
    for session_id in ("s-1", "s-2"):
        for turn in range(3):
            base = turn * 4
            tagged = session_id == _SESSION
            tag = f"tc-{session_id}-{turn}"
            rows += [
                _message(base + 1, f"{session_id} q{turn}", session_id),
                _tool_call(base + 2, tag) if tagged else _chunk(base + 2, "-", session_id),
                _chunk(base + 3, f"{session_id} a{turn}", session_id, parent=tag if tagged else None),
                _turn_end(base + 4, f"{session_id}-t{turn}", session_id),
            ]
    return rows


def test_a_page_of_entries_of_two_sessions_is_read_in_one_batch():
    world = _World(_many_sessions_rows(), _session(), _session(id="s-2"))
    history = [*_pair(1, 0), *_pair(1, 1, "s-2"), *_pair(5, 2), *_pair(9, 3, "s-2"), *_pair(9, 4)]

    expanded = world.expand(history)

    assert [m.message for m in expanded if m.role == ChatRole.USER] == [
        "s-1 q0",
        "s-2 q0",
        "s-1 q1",
        "s-2 q2",
        "s-1 q2",
    ]
    assert [m.request_id for m in expanded if m.role == ChatRole.ASSISTANT] == [
        "s-1-t0",
        "s-2-t0",
        "s-1-t1",
        "s-2-t2",
        "s-1-t2",
    ]
    assert world.session_lists == 1
    assert world.events.calls.count("markers") == 1
    assert world.events.calls.count("visible_between") == 1
    assert (
        world.events.calls.count("tool_call_ordinals") == 2
    )  # the projection's read and the step homes', only s-1 has a tool call
    assert world.approvals.asked == []  # no decided approval
    assert world.alias_lookups == 0
    # From the first referenced input to the end of the last referenced entry (the last input: open-ended).
    [(session_ids, after, upto)] = world.events.between
    assert (sorted(session_ids), after, upto) == (["s-1", "s-2"], 0, None)


def test_the_last_entry_reads_up_to_the_newest_event():
    world = _World([*_FINISHED_TURN, _message(7, "more"), _chunk(8, "live")])

    world.expand([*_pair(1, 0), *_pair(7, 1)])

    assert world.events.between == [([_SESSION], 0, None)]


def test_a_page_starting_late_projects_with_the_counts_before_it():
    rows = [_message(1, "a"), _chunk(2, "x"), _turn_end(3, "t0"), _message(4, "b"), _chunk(5, "y"), _turn_end(6, "t1")]
    world = _World([*rows, _message(7, "c")])

    _, answer = world.expand(_pair(4, 1))

    assert answer.message == "y"
    assert world.events.between == [([_SESSION], 3, 6)]


# --- the light expansion --------------------------------------------------------------------------------------------


def test_the_light_expansion_reads_nothing_and_gives_the_stored_turns_cost_fields():
    user, answer = _pair(1)
    answer = answer.model_copy(update={"request_id": "turn-0"})
    unbilled = _pair(4, 1)[1]

    expanded = materialize_codeminion_costs([user, answer, unbilled], _conversation())

    assert expanded[0] is user
    assert (expanded[1].request_id, expanded[1].money_spent, expanded[1].money_spent_pending) == ("turn-0", 0.0, True)
    assert (expanded[1].assistant_id, expanded[1].status) == (_ASSISTANT, "success")
    assert (expanded[2].request_id, expanded[2].money_spent_pending) == (None, None)


# --- through the registry -------------------------------------------------------------------------------------------


@pytest.fixture
def minion_kind(monkeypatch):
    world = _World(_FINISHED_TURN)
    monkeypatch.setitem(history_materializer._MATERIALIZERS, CODEMINION_REF_KIND, world.materializer())
    return world


def test_mixed_workflow_and_minion_history_expands_both(minion_kind):
    workflow = GeneratedMessage(role=ChatRole.ASSISTANT, history_index=1, workflow_execution_ref=True, execution_id="e")
    expanded_workflow = workflow.model_copy(update={"message": "workflow output"})

    with patch.object(history_materializer, "_materialize_execution_reference", return_value=expanded_workflow):
        history = history_materializer.materialize([*_pair(1), workflow], _conversation())

    assert [message.message for message in history] == ["hello", "Hi there", "workflow output"]


def test_next_llm_context_and_export_include_the_expanded_entry(minion_kind):
    conversation = _conversation(_pair(1))
    conversation.history = history_materializer.materialize(conversation.history, conversation)

    context = conversation.to_chat_history()
    exported = MessageExporter(conversation, ExportFormat.PDF, assistant=SimpleNamespace(name="a"))

    assert [(message.role, message.message) for message in context] == [
        (ChatRole.USER, "hello"),
        (ChatRole.ASSISTANT, "Hi there"),
    ]
    [(user, answer)] = exported._filter_assistant_messages()
    assert (user.message, answer.message) == ("hello", "Hi there")


def test_registration_registers_the_codeminion_kind_with_its_light_form(monkeypatch):
    monkeypatch.delitem(history_materializer._MATERIALIZERS, CODEMINION_REF_KIND, raising=False)
    monkeypatch.delitem(history_materializer._LIGHT_MATERIALIZERS, CODEMINION_REF_KIND, raising=False)

    registration.register()

    assert history_materializer._MATERIALIZERS[CODEMINION_REF_KIND] is module.materialize_codeminion_turns
    assert history_materializer._LIGHT_MATERIALIZERS[CODEMINION_REF_KIND] is module.materialize_codeminion_costs


def test_the_virtual_entry_survives_a_later_input():
    rows = [_chunk(1, "Working"), _turn_end(2, "t0"), _message(3, "thanks"), _chunk(4, "welcome"), _turn_end(5, "t1")]
    world = _World(rows)

    expanded = world.expand([*_pair(0, 0), *_pair(3, 1)])

    assert _answers(expanded) == ["Working", "welcome"]


def _tool_update(
    ordinal: int, tool_call_id: str, status: str = "completed", text: str | None = None
) -> SimpleNamespace:
    update: dict[str, Any] = {"sessionUpdate": "tool_call_update", "toolCallId": tool_call_id, "status": status}
    if text is not None:
        update["content"] = [{"type": "content", "content": {"type": "text", "text": text}}]
    return _row(ordinal, "agent.update", {"sessionId": _SESSION, "update": update})


def _question_tool_call(ordinal: int, tool_call_id: str) -> SimpleNamespace:
    update = {
        "sessionUpdate": "tool_call",
        "toolCallId": tool_call_id,
        "title": "AskUserQuestion",
        "rawInput": {"questions": [{"question": "Branch?"}]},
    }
    return _row(ordinal, "agent.update", {"sessionId": _SESSION, "update": update})


def _question_rows(*, answered: bool, sleep: bool = False) -> list[SimpleNamespace]:
    rows = [
        _message(1, "go"),
        _question_tool_call(2, "toolu_q"),
        _row(3, "agent.question", {"question_id": "q-1", "questions": [{"question": "Branch?", "options": []}]}),
    ]
    if answered:
        rows += [
            _row(4, "user.answer", {"question_id": "q-1", "answer": "feature/x"}, "user"),
            _tool_update(5, "toolu_q", text="Your questions have been answered"),
            _chunk(6, "Done"),
            _turn_end(7, turn_id="turn-0"),
        ]
    return rows


def _steps(message: GeneratedMessage, step_id: str) -> list[Any]:
    found: list[Any] = []

    def walk(thoughts: list[Any]) -> None:
        for thought in thoughts:
            if thought.id == step_id:
                found.append(thought)
            walk(thought.children or [])

    walk(message.thoughts or [])
    return found


def test_the_question_step_is_closed_in_the_entry_that_asked_it_and_not_repeated_in_the_answers_entry():
    """The late ``completed`` of the question's tool call arrives after the answer opened the next entry: it belongs to
    the step's own entry, and the answer's entry holds no copy of the step."""
    world = _World(_question_rows(answered=True))

    _, asked, _, resumed = world.expand([*_pair(1, 0), *_pair(4, 1)])

    [step] = _steps(asked, "agent:toolu_q")
    assert step.in_progress is False
    assert _steps(resumed, "agent:toolu_q") == []
    assert resumed.message == "Done"


def test_a_question_step_that_was_never_answered_stays_in_its_entry_only():
    rows = [*_question_rows(answered=False), _turn_end(4, turn_id="turn-0")]
    world = _World(rows)

    [_, asked] = world.expand(_pair(1))

    assert len(_steps(asked, "agent:toolu_q")) == 1


def test_the_answers_entry_alone_holds_no_copy_of_the_question_step():
    """A page that shows only the entry the answer opened: the step lives in the entry that asked, which is not read."""
    world = _World(_question_rows(answered=True))

    _, resumed = world.expand(_pair(4, 1))

    assert _steps(resumed, "agent:toolu_q") == []
    assert resumed.message == "Done"


# --- file links in the answer ---------------------------------------------------------------------------------------


def test_answer_shows_a_markdown_link_to_a_file_path_as_its_label():
    rows = [
        _message(1, "hello"),
        _chunk(2, "Saved [q3](/var/work/workspace/reports/q3.csv), see [docs](https://example.com/d)"),
        _turn_end(3, turn_id="turn-0"),
    ]
    world = _World(rows)

    [_, answer] = world.expand(_pair(1))

    assert answer.message == "Saved q3, see [docs](https://example.com/d)"


def test_a_refused_reset_does_not_render_on_reload():
    from codemie.service.codeminions.channel.outbox import reset_message_id

    refusal = _row(
        5, "message.refused", {"message_id": reset_message_id(), "reason": "x"}, "platform", session_id=_SESSION
    )
    clean = _World(_FINISHED_TURN).expand(_pair(1))
    with_refusal = _World([*_FINISHED_TURN[:4], refusal, *_FINISHED_TURN[4:]]).expand(_pair(1))

    assert [m.message for m in with_refusal] == [m.message for m in clean]
    assert [t.id for m in with_refusal for t in m.thoughts or []] == [t.id for m in clean for t in m.thoughts or []]
