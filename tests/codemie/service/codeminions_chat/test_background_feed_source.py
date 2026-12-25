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

"""Live feed source tests: unified frame-home relocation, history_ref=None terminal status, and state detail."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from codemie.repository.codeminions_event_repository import EventMarker
from codemie.repository.codeminions_turn_boundaries import Pairing
from codemie.rest_api.models.codeminions import SessionState
from codemie.service.codeminions.sessions.user_kinds import AgentView
from codemie.service.codeminions_chat.codeminion_turn_materializer import input_ref
from codemie.service.codeminions_chat.feed_minion_source import (
    MinionFeedDeps,
    MinionFeedSource,
    minion_state,
)
from codemie.service.codeminions_chat.user_sessions import UserSessionView
from codemie.service.conversation.feed_sources import TurnFramesItem


@dataclass
class _Conv:
    id: str = "conv-1"


@dataclass
class _Reader:
    id: str = "user-1"


@dataclass
class _Row:
    session_id: str
    ordinal: int
    kind: str
    source: str
    payload: dict[str, Any]
    time: str = "2026-12-23T00:00:00Z"
    turn_id: str | None = None


@dataclass
class _Session:
    id: str = "s-1"
    user_id: str = "user-1"
    assistant_id: str = "asst-1"
    conversation_id: str = "conv-1"
    project: str = "proj-1"
    state: SessionState = SessionState.WORK
    phase: str = "work"
    created_at: datetime = field(default_factory=lambda: datetime(2026, 12, 23, tzinfo=UTC))
    updated_at: datetime = field(default_factory=lambda: datetime(2026, 12, 23, tzinfo=UTC))
    state_since: datetime = field(default_factory=lambda: datetime(2026, 12, 23, tzinfo=UTC))
    failure_reason: str | None = None
    stop_reason: str | None = None
    limit_scope: str | None = None
    continue_until: datetime | None = None
    revoked: bool = False
    revoked_at: datetime | None = None
    stop_requested_reason: str | None = None
    recovery_snapshot_time: datetime | None = None
    recovered_at: datetime | None = None
    model: str | None = None
    reset_seq: int | None = None
    reset_epoch: int = 0
    configuration: dict[str, Any] = field(default_factory=dict)


class _FakeEvents:
    def __init__(self, rows: list[_Row]) -> None:
        self._rows = rows

    def pairings(self, session_ids: list[str]) -> dict[str, Pairing]:
        return {sid: Pairing(closed=(), open=(), unmatched=()) for sid in session_ids}

    def markers(self, session_ids: list[str], kinds: Any) -> list[EventMarker]:
        return [
            EventMarker(r.session_id, r.ordinal, r.kind, r.turn_id, None)
            for r in self._rows
            if r.session_id in session_ids and r.kind in kinds
        ]

    def scan_visible(self, session_id: str, after: int, limit: int, scan_max: int) -> tuple[list[_Row], int]:
        kept = [r for r in self._rows if r.session_id == session_id and r.ordinal > after][:limit]
        cursor = kept[-1].ordinal if kept else after
        return kept, cursor

    def count_kinds_before(self, session_id: str, before_ordinal: int, kinds: tuple[str, ...]) -> dict[str, int]:
        return {k: sum(1 for r in self._rows if r.ordinal < before_ordinal and r.kind == k) for k in kinds}

    def gateway_refusal_in_turn(self, session_id: str, reason: str, before_ordinal: int | None = None) -> bool:
        return False

    def visible_tail(self, session_id: str, before_ordinal: int, limit: int) -> list[_Row]:
        return [r for r in self._rows if r.ordinal < before_ordinal][-limit:]

    def tool_call_ordinals(self, session_id: str, tool_call_ids: list[str]) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self._rows:
            if r.kind != "agent.update":
                continue
            upd = r.payload.get("update") if isinstance(r.payload, dict) else None
            if isinstance(upd, dict) and upd.get("sessionUpdate") == "tool_call":
                cid = upd.get("toolCallId")
                if cid in tool_call_ids and cid not in out:
                    out[cid] = r.ordinal
        return out

    def background_task_started_ordinals(self, session_id: str, task_ids: list[str]) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self._rows:
            if r.kind == "background.task.started":
                tid = r.payload.get("task_id")
                if tid in task_ids and tid not in out:
                    out[tid] = r.ordinal
        return out

    def last_ordinals(self, session_ids: list[str]) -> dict[str, int]:
        return {sid: max((r.ordinal for r in self._rows if r.session_id == sid), default=0) for sid in session_ids}

    def agent_contexts(self, session_ids: list[str]) -> dict[str, Any]:
        return {}

    def latest_of_kinds(self, session_ids: list[str], kinds: tuple[str, ...], skip: Any = None) -> dict[str, _Row]:
        return {}

    def saved_answers(self, session_ids: list[str]) -> set[str]:
        return set()


class _FakeApprovals:
    def pending_counts(self, session_ids: list[str]) -> dict[str, int]:
        return {}

    def by_ids(self, session_id: str, approval_ids: list[str]) -> dict[str, Any]:
        return {}


class _FakeSessions:
    def __init__(self, session: _Session) -> None:
        self._session = session

    def list(self, conversation_id: str) -> list[_Session]:
        return [self._session] if conversation_id == self._session.conversation_id else []

    def binding(self, session_id: str) -> Any:
        return None


def test_live_feed_relocation_terminal_status_detail(monkeypatch):
    # 1. TurnFramesItem accepts history_ref=None
    item = TurnFramesItem(
        source="codeminion",
        history_ref=None,
        seq=99,
        time="2026-12-23T00:00:00Z",
        kind="session.status",
        origin="gateway",
        chat=[],
    )
    assert item.history_ref is None

    # 2. minion_state exposes detail.{active_background_tasks, stop_reason, limit_scope}
    now = datetime(2026, 12, 23, tzinfo=UTC)
    view = UserSessionView(
        id="s-1",
        assistant_id="asst-1",
        conversation_id="conv-1",
        project="proj-1",
        status="stopped",
        state=SessionState.STOPPED.value,
        phase="stopped",
        created_at=now,
        updated_at=now,
        status_since=now,
        failure=None,
        stop_reason="limit",
        limit_scope="project",
        continue_until=None,
        pending_approvals=0,
        open_question_id=None,
        agent=AgentView(
            state="idle",
            turn="none",
            input_message_id=None,
            open_question_ids=(),
            active_background_task_ids=("t-1", "t-2"),
            active_background_tasks=2,
        ),
        last_seq=10,
    )
    state = minion_state(view, [])
    assert state.detail["active_background_tasks"] == 2
    assert state.detail["stop_reason"] == "limit"
    assert state.detail["limit_scope"] == "project"

    # 3. Live feed relocates nested/fallback background events AND emits history_ref=None terminal session.status
    monkeypatch.setattr("codemie.service.codeminions.feature.codeminions_enabled", lambda: True)
    rows = [
        _Row("s-1", 1, "user.message", "user", {"text": "first"}),
        _Row(
            "s-1",
            2,
            "agent.update",
            "agent",
            {"update": {"sessionUpdate": "tool_call", "toolCallId": "tc-root", "title": "Root"}},
        ),
        _Row(
            "s-1",
            3,
            "background.task.started",
            "agent",
            {"task_id": "t-fb", "task_kind": "monitor", "tool_call_id": "bad:id", "ancestor_tool_call_ids": []},
        ),
        _Row("s-1", 4, "agent.turn_end", "agent", {"stopReason": "end_turn"}),
        _Row("s-1", 5, "user.message", "user", {"text": "second"}),
        # Nested task event in entry 2's range, ancestor tc-root in entry 1
        _Row(
            "s-1",
            6,
            "background.task.started",
            "agent",
            {
                "task_id": "t-sub",
                "task_kind": "command",
                "tool_call_id": "missing-sub",
                "parent_tool_call_id": "tc-root",
                "ancestor_tool_call_ids": ["tc-root"],
            },
        ),
        # Fallback task ended in entry 2's range, started in entry 1
        _Row(
            "s-1",
            7,
            "background.task.ended",
            "agent",
            {"task_id": "t-fb", "task_kind": "monitor", "tool_call_id": "bad:id", "outcome": "completed"},
        ),
        # Terminal session.status
        _Row("s-1", 8, "session.status", "platform", {"status": "stopped", "reason": "limit", "limit_scope": "member"}),
    ]
    session = _Session(state=SessionState.STOPPED, stop_reason="limit", limit_scope="member")
    deps = MinionFeedDeps(_FakeEvents(rows), _FakeApprovals(), _FakeSessions(session), lambda ids: {})
    source = MinionFeedSource(lambda: deps)

    page = source.page(_Conv(), _Reader(), position=5, limit=20)

    by_seq = {it.seq: it for it in page.items}
    entry1_ref = {"kind": "codeminion", "ref": input_ref("s-1", 1)}
    # Both seq 6 (nested under tc-root) and seq 7 (fallback t-fb) relocate to entry 1
    assert by_seq[6].history_ref == entry1_ref
    assert by_seq[7].history_ref == entry1_ref
    # Terminal session.status has history_ref=None, origin="gateway", aborted=True, metadata.session_terminal=True
    term = by_seq[8]
    assert term.kind == "session.status"
    assert term.history_ref is None
    assert term.origin == "gateway"
    assert term.chat[0].thought is not None
    assert term.chat[0].thought.aborted is True
    assert term.chat[0].thought.metadata.get("session_terminal") is True
    assert "your monthly compute limit" in term.chat[0].thought.message


def test_tail_position_passes_opener_kind_to_awaits_ref(monkeypatch):
    from codemie.repository.codeminions_turn_boundaries import Opener
    from codemie.service.codeminions.event_kinds import BACKGROUND_TURN_STARTED

    monkeypatch.setattr("codemie.service.codeminions.feature.codeminions_enabled", lambda: True)
    seen: list[tuple[int, str | None]] = []

    def fake_awaits_ref(_session, ordinal, kind=None):
        seen.append((ordinal, kind))
        return False

    monkeypatch.setattr("codemie.service.codeminions_chat.history_pairs.awaits_ref", fake_awaits_ref)

    rows = [
        _Row("s-1", 1, "user.message", "user", {"text": "first"}),
        _Row("s-1", 2, BACKGROUND_TURN_STARTED, "agent", {"delivery_id": "d-1"}),
        _Row("s-1", 3, "agent.update", "agent", {"update": {"sessionUpdate": "agent_message_chunk"}}),
    ]
    events = _FakeEvents(rows)
    events.pairings = lambda sids: {
        "s-1": Pairing(
            open=(Opener(2, BACKGROUND_TURN_STARTED, "d-1", frozenset({"d-1"})),),
            closed=(),
            unmatched=(),
        )
    }
    session = _Session(state=SessionState.WORK)
    deps = MinionFeedDeps(events, _FakeApprovals(), _FakeSessions(session), lambda ids: {})
    source = MinionFeedSource(lambda: deps)

    assert source.tail_position(_Conv(), _Reader()) == 3
    assert seen == [(2, BACKGROUND_TURN_STARTED)]
