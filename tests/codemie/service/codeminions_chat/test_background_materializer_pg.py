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

"""Materializer tests for paginated post-window background closure, terminal-ordinal closure, and nested relocation."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from codemie.core.constants import ChatRole
from codemie.repository.codeminions_event_repository import EventMarker
from codemie.repository.codeminions_turn_boundaries import Pairing
from codemie.rest_api.models.codeminions import SessionState
from codemie.rest_api.models.conversation import GeneratedMessage, HistoryRef
from codemie.service.codeminions_chat.codeminion_turn_materializer import (
    CODEMINION_REF_KIND,
    CodeMinionTurnMaterializer,
    HistorySources,
    input_ref,
)


@dataclass
class _Row:
    session_id: str
    ordinal: int
    kind: str
    source: str
    payload: dict[str, Any]
    time: str = "2026-12-23T00:00:00Z"
    turn_id: str | None = None
    generation: int = 1


@dataclass
class _Session:
    id: str
    conversation_id: str
    state: SessionState = SessionState.WORK
    task: str = "start"
    configuration: dict[str, Any] = field(default_factory=dict)
    current_turn_id: str | None = None


class _FakeEvents:
    def __init__(self, rows: list[_Row]) -> None:
        self._rows = rows
        self.visible_between_calls: list[tuple[int, int | None]] = []
        self.ended_after_calls: list[tuple[int, list[str] | None]] = []

    def markers(self, session_ids: list[str], kinds: tuple[str, ...]) -> list[EventMarker]:
        return [
            EventMarker(
                r.session_id,
                r.ordinal,
                r.kind,
                r.turn_id,
                r.payload.get("reason") if isinstance(r.payload, dict) else None,
            )
            for r in self._rows
            if r.session_id in session_ids and r.kind in kinds
        ]

    def pairings(self, session_ids: list[str]) -> dict[str, Pairing]:
        return {sid: Pairing(closed=(), open=(), unmatched=()) for sid in session_ids}

    def visible_between(self, session_ids: list[str], after: int, upto: int | None) -> list[_Row]:
        self.visible_between_calls.append((after, upto))
        return [
            r
            for r in self._rows
            if r.session_id in session_ids and r.ordinal > after and (upto is None or r.ordinal <= upto)
        ]

    def tool_call_ordinals(self, session_id: str, tool_call_ids: list[str]) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self._rows:
            if r.session_id != session_id or r.kind != "agent.update":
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
            if r.session_id == session_id and r.kind == "background.task.started":
                tid = r.payload.get("task_id")
                if tid in task_ids and tid not in out:
                    out[tid] = r.ordinal
        return out

    def background_task_ended_after(
        self,
        session_id: str,
        after_ordinal: int,
        task_ids: list[str] | None = None,
        *,
        max_ordinal: int | None = None,
        generation: int | None = None,
    ) -> list[_Row]:
        self.ended_after_calls.append((after_ordinal, list(task_ids) if task_ids is not None else None))
        return [
            r
            for r in self._rows
            if r.session_id == session_id
            and r.kind == "background.task.ended"
            and r.ordinal > after_ordinal
            and (max_ordinal is None or r.ordinal <= max_ordinal)
            and (generation is None or r.generation == generation)
            and (task_ids is None or r.payload.get("task_id") in task_ids)
        ]

    def latest_of_kinds(self, session_ids: list[str], kinds: tuple[str, ...]) -> dict[str, _Row]:
        out: dict[str, _Row] = {}
        for r in self._rows:
            if r.session_id in session_ids and r.kind in kinds:
                out[r.session_id] = r
        return out


class _FakeApprovals:
    def by_ids(self, session_id: str, approval_ids: list[str]) -> dict[str, Any]:
        return {}


def _conv() -> Any:
    return SimpleNamespace(id="conv-1", initial_assistant_id="asst-1")


def _assistant_entry(session_id: str, ordinal: int) -> GeneratedMessage:
    return GeneratedMessage.model_construct(
        role=ChatRole.ASSISTANT,
        message="",
        thoughts=[],
        history_ref=HistoryRef(kind=CODEMINION_REF_KIND, ref=input_ref(session_id, ordinal)),
    )


def test_paginated_history_post_window_ended_and_terminal_closure_unit():
    # Entry 1 (ordinals 1..5): starts two background tasks: t-1 (ends in post-window at ordinal 8) and t-2 (never ends).
    # Entry 2 (ordinal 6..): second user message, then t-1 ends at 8, then session stops at 9.
    rows = [
        _Row("s-1", 1, "user.message", "user", {"text": "first"}),
        _Row(
            "s-1",
            2,
            "agent.update",
            "agent",
            {"update": {"sessionUpdate": "tool_call", "toolCallId": "tc-1", "title": "Job 1"}},
        ),
        _Row(
            "s-1",
            3,
            "background.task.started",
            "agent",
            {"task_id": "t-1", "task_kind": "command", "tool_call_id": "tc-1", "ancestor_tool_call_ids": []},
        ),
        _Row(
            "s-1",
            4,
            "background.task.started",
            "agent",
            {"task_id": "t-2", "task_kind": "monitor", "tool_call_id": "missing-tc", "ancestor_tool_call_ids": []},
        ),
        _Row("s-1", 5, "agent.turn_end", "agent", {"stopReason": "end_turn"}),
        _Row("s-1", 6, "user.message", "user", {"text": "second"}),
        _Row(
            "s-1",
            8,
            "background.task.ended",
            "agent",
            {
                "task_id": "t-1",
                "task_kind": "command",
                "tool_call_id": "tc-1",
                "outcome": "completed",
                "summary": "all green",
            },
        ),
        _Row("s-1", 9, "session.status", "platform", {"status": "stopped", "reason": "user"}),
    ]
    events = _FakeEvents(rows)
    session = _Session("s-1", "conv-1", state=SessionState.STOPPED)
    materializer = CodeMinionTurnMaterializer(
        sources=lambda: HistorySources(events, _FakeApprovals(), lambda cid: [session], lambda ids: {}),
        replay_v2=lambda: True,
    )

    # Read ONLY Entry 1 (paginated: upto=5)
    [expanded] = materializer([_assistant_entry("s-1", 1)], _conv())

    # visible_between stayed bounded to upto=5
    assert events.visible_between_calls == [(0, 5)]
    # One bounded post-window query fetched background.task.ended for open task ids
    assert len(events.ended_after_calls) == 1
    assert events.ended_after_calls[0][0] == 5
    assert set(events.ended_after_calls[0][1] or []) == {"t-1", "t-2"}

    by_id = {t.id: t for t in expanded.thoughts}
    # t-1 got its post-window completed outcome
    assert by_id["agent:tc-1"].in_progress is False
    assert by_id["agent:tc-1"].aborted is False
    assert by_id["agent:tc-1"].metadata["background_task"]["state"] == "completed"
    # t-2 had no background.task.ended, so terminal session.status closed it as stopped+aborted
    assert by_id["agent:bg:t-2"].in_progress is False
    assert by_id["agent:bg:t-2"].aborted is True
    assert by_id["agent:bg:t-2"].metadata["background_task"]["state"] == "stopped"


def test_continued_session_does_not_misclose_running_background_task():
    rows = [
        _Row("s-1", 1, "user.message", "user", {"text": "first"}),
        _Row("s-1", 2, "session.status", "platform", {"status": "stopped", "reason": "user"}),
        _Row("s-1", 3, "user.message", "user", {"text": "continue"}),
        _Row("s-1", 4, "session.status", "platform", {"status": "working"}),
        _Row(
            "s-1",
            5,
            "agent.update",
            "agent",
            {"update": {"sessionUpdate": "tool_call", "toolCallId": "tc-new", "title": "New Job"}},
        ),
        _Row(
            "s-1",
            6,
            "background.task.started",
            "agent",
            {"task_id": "t-new", "task_kind": "command", "tool_call_id": "tc-new", "ancestor_tool_call_ids": []},
        ),
        _Row("s-1", 7, "agent.turn_end", "agent", {"stopReason": "end_turn"}),
    ]
    events = _FakeEvents(rows)
    session = _Session("s-1", "conv-1", state=SessionState.WORK)
    materializer = CodeMinionTurnMaterializer(
        sources=lambda: HistorySources(events, _FakeApprovals(), lambda cid: [session], lambda ids: {}),
        replay_v2=lambda: True,
    )

    [expanded] = materializer([_assistant_entry("s-1", 3)], _conv())
    by_id = {t.id: t for t in expanded.thoughts}
    assert by_id["agent:tc-new"].in_progress is True
    assert by_id["agent:tc-new"].aborted is False
    assert by_id["agent:tc-new"].metadata["background_task"]["state"] == "running"


def test_nested_and_fallback_relocation_across_entries():
    rows = [
        _Row("s-1", 1, "user.message", "user", {"text": "first"}),
        _Row(
            "s-1",
            2,
            "agent.update",
            "agent",
            {"update": {"sessionUpdate": "tool_call", "toolCallId": "tc-root", "title": "Subagent"}},
        ),
        _Row(
            "s-1",
            3,
            "background.task.started",
            "agent",
            {"task_id": "t-fallback", "task_kind": "monitor", "tool_call_id": "bad:id", "ancestor_tool_call_ids": []},
        ),
        _Row("s-1", 4, "agent.turn_end", "agent", {"stopReason": "end_turn"}),
        _Row("s-1", 5, "user.message", "user", {"text": "second"}),
        # Nested child arrives in entry 2's ordinal range, but its ancestor tc-root is in entry 1
        _Row(
            "s-1",
            6,
            "background.task.started",
            "agent",
            {
                "task_id": "t-nested",
                "task_kind": "command",
                "tool_call_id": "missing-child",
                "parent_tool_call_id": "tc-root",
                "ancestor_tool_call_ids": ["tc-root"],
            },
        ),
        # Fallback task ends in entry 2's ordinal range, but started in entry 1
        _Row(
            "s-1",
            7,
            "background.task.ended",
            "agent",
            {"task_id": "t-fallback", "task_kind": "monitor", "tool_call_id": "bad:id", "outcome": "completed"},
        ),
        _Row("s-1", 8, "agent.turn_end", "agent", {"stopReason": "end_turn"}),
    ]
    events = _FakeEvents(rows)
    session = _Session("s-1", "conv-1", state=SessionState.WORK)
    materializer = CodeMinionTurnMaterializer(
        sources=lambda: HistorySources(events, _FakeApprovals(), lambda cid: [session], lambda ids: {}),
        replay_v2=lambda: True,
    )

    [entry1, entry2] = materializer([_assistant_entry("s-1", 1), _assistant_entry("s-1", 5)], _conv())
    entry1_ids = {t.id for t in entry1.thoughts}
    assert "agent:tc-root" in entry1_ids
    assert "agent:bg:t-fallback" in entry1_ids
    # Nested child relocated under tc-root in entry 1
    root = next(t for t in entry1.thoughts if t.id == "agent:tc-root")
    assert [c.id for c in root.children] == ["agent:bg:t-nested"]
    # Fallback task closed in entry 1
    fb = next(t for t in entry1.thoughts if t.id == "agent:bg:t-fallback")
    assert fb.in_progress is False
    assert fb.metadata["background_task"]["state"] == "completed"
    # Entry 2 does not duplicate relocated frames
    assert entry2.thoughts == []


def test_non_contiguous_spans_bound_cap_generation_scoping_and_nested_tool_update(monkeypatch):
    # CR-023: Entry 1 and Entry 3 requested (skipping Entry 2 where t-1 ends at ordinal 6).
    rows = [
        _Row("s-1", 1, "user.message", "user", {"text": "e1"}, generation=1),
        _Row(
            "s-1",
            2,
            "agent.update",
            "agent",
            {"update": {"sessionUpdate": "tool_call", "toolCallId": "tc-root", "title": "Subagent"}},
            generation=1,
        ),
        _Row(
            "s-1",
            3,
            "agent.update",
            "agent",
            {
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-child",
                    "title": "Bash",
                    "_meta": {"claudeCode": {"parentToolUseId": "tc-root"}},
                }
            },
            generation=1,
        ),
        _Row(
            "s-1",
            4,
            "background.task.started",
            "agent",
            {
                "task_id": "t-1",
                "task_kind": "command",
                "tool_call_id": "tc-child",
                "ancestor_tool_call_ids": ["tc-root"],
            },
            generation=1,
        ),
        _Row("s-1", 5, "user.message", "user", {"text": "e2"}, generation=1),
        # CR-029: tool_call_update without parentToolUseId must still relocate to Entry 1 via tc-child -> tc-root
        _Row(
            "s-1",
            6,
            "agent.update",
            "agent",
            {
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-child",
                    "title": "Bash",
                    "status": "completed",
                    "content": {"type": "text", "text": "out"},
                }
            },
            generation=1,
        ),
        _Row(
            "s-1",
            7,
            "background.task.ended",
            "agent",
            {"task_id": "t-1", "task_kind": "command", "tool_call_id": "tc-child", "outcome": "completed"},
            generation=1,
        ),
        _Row("s-1", 8, "user.message", "user", {"text": "e3"}, generation=1),
    ]
    events = _FakeEvents(rows)
    session = _Session("s-1", "conv-1", state=SessionState.WORK)
    materializer = CodeMinionTurnMaterializer(
        sources=lambda: HistorySources(events, _FakeApprovals(), lambda cid: [session], lambda ids: {}),
        replay_v2=lambda: True,
    )

    [e1, _e3] = materializer([_assistant_entry("s-1", 1), _assistant_entry("s-1", 8)], _conv())
    root = next(t for t in e1.thoughts if t.id == "agent:tc-root")
    child = next(c for c in root.children if c.id == "agent:tc-child")
    assert child.in_progress is False
    assert child.metadata["background_task"]["state"] == "completed"

    # CR-025: post-window lookup respects bound_of(CODEMINION_REF_KIND)
    rows_bound = [
        _Row("s-1", 1, "user.message", "user", {"text": "e1"}, generation=1),
        _Row(
            "s-1",
            2,
            "background.task.started",
            "agent",
            {"task_id": "t-b", "task_kind": "command", "tool_call_id": "missing", "ancestor_tool_call_ids": []},
            generation=1,
        ),
        _Row("s-1", 3, "user.message", "user", {"text": "e2"}, generation=1),
        _Row(
            "s-1",
            5,
            "background.task.ended",
            "agent",
            {"task_id": "t-b", "task_kind": "command", "tool_call_id": "missing", "outcome": "completed"},
            generation=1,
        ),
    ]
    events_bound = _FakeEvents(rows_bound)
    mat_bound = CodeMinionTurnMaterializer(
        sources=lambda: HistorySources(events_bound, _FakeApprovals(), lambda cid: [session], lambda ids: {}),
        replay_v2=lambda: True,
    )
    monkeypatch.setattr(
        "codemie.service.codeminions_chat.codeminion_turn_materializer.bound_of",
        lambda kind: 4 if kind == CODEMINION_REF_KIND else None,
    )
    [e1_bound] = mat_bound([_assistant_entry("s-1", 1)], _conv())
    monkeypatch.setattr(
        "codemie.service.codeminions_chat.codeminion_turn_materializer.bound_of",
        lambda _kind: None,
    )
    tb = next(t for t in e1_bound.thoughts if t.id == "agent:bg:t-b")
    assert tb.in_progress is True
    assert tb.metadata["background_task"]["state"] == "running"

    # CR-026: historical terminal status closes dead gen-1 task even after session resumed into WORK
    rows_resumed = [
        _Row("s-1", 1, "user.message", "user", {"text": "e1"}, generation=1),
        _Row(
            "s-1",
            2,
            "background.task.started",
            "agent",
            {"task_id": "t-old", "task_kind": "monitor", "tool_call_id": "missing", "ancestor_tool_call_ids": []},
            generation=1,
        ),
        _Row("s-1", 3, "session.status", "platform", {"status": "stopped", "reason": "user"}, generation=0),
        _Row("s-1", 4, "user.message", "user", {"text": "resumed"}, generation=2),
        _Row("s-1", 5, "session.status", "platform", {"status": "working"}, generation=0),
    ]
    events_resumed = _FakeEvents(rows_resumed)
    mat_resumed = CodeMinionTurnMaterializer(
        sources=lambda: HistorySources(events_resumed, _FakeApprovals(), lambda cid: [session], lambda ids: {}),
        replay_v2=lambda: True,
    )
    [e1_resumed] = mat_resumed([_assistant_entry("s-1", 1)], _conv())
    t_old = next(t for t in e1_resumed.thoughts if t.id == "agent:bg:t-old")
    assert t_old.in_progress is False
    assert t_old.aborted is True
    assert t_old.metadata["background_task"]["state"] == "stopped"


@pytest.mark.skipif(not os.environ.get("HOSTED_TEST_DATABASE_URL"), reason="HOSTED_TEST_DATABASE_URL not set")
def test_paginated_history_post_window_and_terminal_closure_pg():
    from uuid import uuid4  # noqa: PLC0415

    from sqlalchemy import delete, text, update  # noqa: PLC0415
    from sqlmodel import Session, create_engine  # noqa: PLC0415

    from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository  # noqa: PLC0415
    from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository  # noqa: PLC0415
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository  # noqa: PLC0415
    from codemie.rest_api.models.codeminions import CodeMinionsSession  # noqa: PLC0415
    from tests.codemie.codeminions_approval_rows import DECISION_TABLES  # noqa: PLC0415
    from tests.codemie.repository.test_codeminions_event_scan import TABLES as EVENT_TABLES  # noqa: PLC0415

    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    sid: str | None = None
    try:
        with engine.begin() as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('background_materializer_pg'))"))
            for table in [*EVENT_TABLES, *DECISION_TABLES]:
                table.create(conn, checkfirst=True)
        events = CodeMinionsEventRepository(engine)
        approvals = CodeMinionsApprovalRepository(engine)
        sessions = CodeMinionsSessionRepository(engine)
        conv_id = f"conv-pg-{uuid4().hex[:8]}"
        session = sessions.insert_session(
            user_id=f"u-{uuid4().hex[:8]}",
            task="pg-mat",
            configuration={},
            assistant_id="asst-1",
            conversation_id=conv_id,
        )
        sid = session.id
        assert events.open_generation(sid, 0, "st-1", 0) is True
        with events.unit_of_work() as db:
            e1 = events.insert_gateway_event_in(
                db, sid, "user.message", {"text": "first", "message_id": "m-1"}, "2026-12-23T00:00:01Z", "user"
            )
            db.commit()
        events.store_events(
            sid,
            1,
            [
                {
                    "seq": 1,
                    "time": "2026-12-23T00:00:02Z",
                    "kind": "agent.update",
                    "source": "agent",
                    "payload": {"update": {"sessionUpdate": "tool_call", "toolCallId": "tc-1", "title": "Job 1"}},
                },
                {
                    "seq": 2,
                    "time": "2026-12-23T00:00:03Z",
                    "kind": "background.task.started",
                    "source": "agent",
                    "payload": {
                        "task_id": "t-1",
                        "task_kind": "command",
                        "tool_call_id": "tc-1",
                        "ancestor_tool_call_ids": [],
                    },
                },
                {
                    "seq": 3,
                    "time": "2026-12-23T00:00:04Z",
                    "kind": "background.task.started",
                    "source": "agent",
                    "payload": {
                        "task_id": "t-2",
                        "task_kind": "monitor",
                        "tool_call_id": "missing",
                        "ancestor_tool_call_ids": [],
                    },
                },
                {
                    "seq": 4,
                    "time": "2026-12-23T00:00:05Z",
                    "kind": "agent.turn_end",
                    "source": "agent",
                    "payload": {"input_message_id": "m-1", "stopReason": "end_turn"},
                },
            ],
        )
        with events.unit_of_work() as db:
            events.insert_gateway_event_in(
                db, sid, "user.message", {"text": "second", "message_id": "m-2"}, "2026-12-23T00:00:06Z", "user"
            )
            db.commit()
        events.store_events(
            sid,
            1,
            [
                {
                    "seq": 5,
                    "time": "2026-12-23T00:00:07Z",
                    "kind": "background.task.ended",
                    "source": "agent",
                    "payload": {
                        "task_id": "t-1",
                        "task_kind": "command",
                        "tool_call_id": "tc-1",
                        "outcome": "completed",
                        "summary": "done",
                    },
                },
            ],
        )
        with events.unit_of_work() as db:
            events.insert_gateway_event_in(
                db, sid, "session.status", {"status": "stopped", "reason": "user"}, "2026-12-23T00:00:08Z", "platform"
            )
            db.commit()
        with Session(engine) as db:
            db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == sid).values(state=SessionState.STOPPED))
            db.commit()

        mat = CodeMinionTurnMaterializer(
            sources=lambda: HistorySources(
                events, approvals, lambda cid: sessions.list(conversation_id=cid), lambda ids: {}
            ),
            replay_v2=lambda: True,
        )
        [expanded] = mat(
            [_assistant_entry(sid, e1.ordinal)], SimpleNamespace(id=conv_id, initial_assistant_id="asst-1")
        )
        by_id = {t.id: t for t in expanded.thoughts}
        assert by_id["agent:tc-1"].in_progress is False
        assert by_id["agent:tc-1"].metadata["background_task"]["state"] == "completed"
        assert by_id["agent:bg:t-2"].in_progress is False
        assert by_id["agent:bg:t-2"].aborted is True
        assert by_id["agent:bg:t-2"].metadata["background_task"]["state"] == "stopped"
    finally:
        if sid is not None:
            with Session(engine) as db:
                db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == sid))
                db.commit()
        engine.dispose()
