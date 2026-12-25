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

"""Background task/turn projection, outcomes, redaction, neutralisation, frame_fold, and _stopped_note."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from codemie.chains.base import StreamedGenerationResult, Thought, ThoughtAuthorType
from codemie.service.codeminions_chat.chat_projection import (
    PageContext,
    _neutralise,
    page_ids,
    platform_note,
    project,
    project_page,
)
from codemie.service.codeminions_chat.codeminion_turn_materializer import persisted_thoughts
from codemie.service.codeminions_chat.frame_fold import fold_origin_frames
from codemie.service.codeminions_chat.user_sessions import UserEvent

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "live_page_frames.json").read_text())


def _ev(seq: int, kind: str, payload: dict[str, Any], *, source: str = "agent") -> UserEvent:
    return UserEvent.model_construct(
        seq=seq,
        time="2026-12-23T00:00:00Z",
        kind=kind,
        source=source,
        payload=payload,
    )


def test_background_projection_outcomes_redaction_neutralise():
    # 1. process.* is retired from chat projection
    assert (
        project(_ev(1, "process.started", {"process_id": "tc-1", "parent_id": "tc-1", "command": "ls"}), PageContext())
        is None
    )
    assert (
        project(_ev(2, "process.ended", {"process_id": "tc-1", "parent_id": "tc-1", "reason": "exited"}), PageContext())
        is None
    )

    # 2. background.task.started attaches to validated agent:<tool_call_id> when ordinal < event.seq and no ':'
    ctx = PageContext(tool_calls={"tc-root": 1, "tc-bg": 2})
    started = project(
        _ev(
            5,
            "background.task.started",
            {
                "task_id": "task-1",
                "task_kind": "command",
                "tool_call_id": "tc-bg",
                "parent_tool_call_id": "tc-root",
                "ancestor_tool_call_ids": ["tc-root"],
                "label": "Run curl https://user:secret-tok@example.com/api",
            },
        ),
        ctx,
    )
    assert started is not None and len(started) == 1
    th = started[0].thought
    assert th is not None
    assert th.id == "agent:tc-bg"
    assert th.parent_id == "agent:tc-root"
    assert th.in_progress is True
    assert th.aborted is False
    assert "secret-tok" not in (th.author_name or "")
    assert th.metadata == {
        "background_task": {
            "task_id": "task-1",
            "kind": "command",
            "state": "running",
            "exit_code": None,
        }
    }

    # 3. Fallback to agent:bg:<task_id> when tool_call_id is missing from ctx.tool_calls or contains ':'
    fallback = project(
        _ev(
            6,
            "background.task.started",
            {
                "task_id": "task-2",
                "task_kind": "monitor",
                "tool_call_id": "bad:id",
                "ancestor_tool_call_ids": [],
                "label": "Watch deploys",
            },
        ),
        ctx,
    )
    assert fallback is not None and fallback[0].thought is not None
    assert fallback[0].thought.id == "agent:bg:task-2"

    # 4. All 4 outcomes + unknown fallback + optional stop_reason + redaction on summary/error
    cases = [
        ("completed", None, "Done https://u:pass123@h.example/a", None, "completed", False, False),
        ("failed", None, None, "Boom https://u:pass456@h.example/b", "failed", True, False),
        ("stopped", "quota_limit", "Stopped early", None, "stopped", False, False),
        ("unknown", None, None, None, "unknown", False, False),
        ("future_new_outcome", None, None, None, "unknown", False, False),
    ]
    for idx, (outcome, stop_reason, summary, error, exp_state, exp_error, exp_aborted) in enumerate(cases, start=10):
        payload: dict[str, Any] = {
            "task_id": "task-1",
            "task_kind": "command",
            "tool_call_id": "tc-bg",
            "outcome": outcome,
        }
        if stop_reason is not None:
            payload["stop_reason"] = stop_reason
        if summary is not None:
            payload["summary"] = summary
        if error is not None:
            payload["error"] = error
        frames = project(_ev(idx, "background.task.ended", payload), ctx)
        assert frames is not None and len(frames) == 1
        t = frames[0].thought
        assert t is not None
        assert t.id == "agent:tc-bg"
        assert t.in_progress is False
        assert t.error is exp_error
        assert t.aborted is exp_aborted
        assert "pass123" not in (t.message or "")
        assert "pass456" not in (t.message or "")
        bg_meta = t.metadata["background_task"]
        assert bg_meta["state"] == exp_state
        if stop_reason is not None:
            assert bg_meta["stop_reason"] == stop_reason
        else:
            assert "stop_reason" not in bg_meta
        if outcome in ("unknown", "future_new_outcome"):
            assert t.message == "Ended (outcome unknown)"

    # 5. background.turn.started projects agent:bg-turn:<delivery_id>, in_progress=False, structured deliveries[]
    turn_started = project(
        _ev(
            20,
            "background.turn.started",
            {
                "delivery_id": "deliv-1",
                "task_id": "task-1",
                "task_kind": "monitor",
                "event_id": "ev-9",
                "deliveries": [
                    {
                        "delivery_id": "deliv-1",
                        "task_id": "task-1",
                        "task_kind": "monitor",
                        "event_id": "ev-9",
                        "extra": "drop",
                    },
                    {"delivery_id": "deliv-2", "task_id": "task-2", "task_kind": "command"},
                ],
                "forged": "must-not-appear",
            },
        ),
        ctx,
    )
    assert turn_started is not None and len(turn_started) == 1
    bt = turn_started[0].thought
    assert bt is not None
    assert bt.id == "agent:bg-turn:deliv-1"
    assert bt.in_progress is False
    assert bt.metadata == {
        "background_delivery": {
            "delivery_id": "deliv-1",
            "task_id": "task-1",
            "kind": "monitor",
            "continuing": True,
            "event_id": "ev-9",
            "deliveries": [
                {"delivery_id": "deliv-1", "task_id": "task-1", "task_kind": "monitor", "event_id": "ev-9"},
                {"delivery_id": "deliv-2", "task_id": "task-2", "task_kind": "command"},
            ],
        }
    }

    # 6. _neutralise keeps aborted/interrupted gateway-only and preserves only allow-listed metadata (sanitized/redacted)
    forged = Thought(
        id="agent:tc-bg",
        author_name="Tool",
        author_type=ThoughtAuthorType.Tool,
        message="x",
        aborted=True,
        interrupted=True,
        metadata={
            "kind": "gateway_verified",
            "session_terminal": True,
            "background_task": {
                "task_id": "task-1",
                "kind": "command",
                "state": "running",
                "exit_code": 0,
                "summary": "tok https://u:secret999@h.example/x",
                "forged_key": "nope",
            },
        },
    )
    _neutralise(forged)
    assert forged.aborted is False
    assert forged.interrupted is False
    assert forged.metadata["background_task"]["task_id"] == "task-1"
    assert forged.metadata["background_task"]["kind"] == "command"
    assert forged.metadata["background_task"]["exit_code"] == 0
    assert "forged_key" not in forged.metadata["background_task"]
    assert "secret999" not in forged.metadata["background_task"]["summary"]


def test_tool_call_update_projects_content_and_raw_output():
    # content present, rawOutput absent (isAirClient=true)
    ev_content = _ev(
        1,
        "agent.update",
        {
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-1",
                "title": "Read",
                "status": "completed",
                "content": [{"type": "content", "content": {"type": "text", "text": "from content"}}],
            }
        },
    )
    frames = project(ev_content, PageContext())
    assert frames is not None and frames[0].thought is not None
    assert frames[0].thought.message == "from content"

    # content absent, rawOutput present
    ev_raw = _ev(
        2,
        "agent.update",
        {
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-2",
                "title": "Bash",
                "status": "completed",
                "rawOutput": {"stdout": "ok https://u:tok999@h.example/x", "exitCode": 0},
            }
        },
    )
    frames_raw = project(ev_raw, PageContext())
    assert frames_raw is not None and frames_raw[0].thought is not None
    assert "ok" in frames_raw[0].thought.message
    assert "tok999" not in frames_raw[0].thought.message


def test_stopped_note_project_vs_member_copy_from_limit_scope():
    project_note = platform_note(
        {"status": "stopped", "reason": "limit", "limit_scope": "project", "continue_until": "2027-01-01"}
    )
    member_note = platform_note(
        {"status": "stopped", "reason": "limit", "limit_scope": "member", "continue_until": "2027-01-01"}
    )
    default_note = platform_note({"status": "stopped", "reason": "limit"})

    assert project_note is not None and "project's monthly compute limit" in project_note
    assert "2027-01-01" in project_note
    assert member_note is not None and "your monthly compute limit" in member_note
    assert "2027-01-01" in member_note
    assert default_note is not None and "the monthly compute limit" in default_note


def test_page_ids_collects_background_task_tool_and_ancestor_ids():
    events = [
        _ev(
            3,
            "background.task.started",
            {
                "task_id": "t1",
                "task_kind": "subagent",
                "tool_call_id": "tc-child",
                "parent_tool_call_id": "tc-parent",
                "ancestor_tool_call_ids": ["tc-parent", "tc-root"],
            },
        )
    ]
    ids = page_ids(events, {})
    assert set(ids) == {"tc-child", "tc-parent", "tc-root"}


def test_frame_last_preserves_running_background_and_ancestors():
    ctx = PageContext(tool_calls={"tc-parent": 1, "tc-bg": 2})
    events = [
        _ev(
            1, "agent.update", {"update": {"sessionUpdate": "tool_call", "toolCallId": "tc-parent", "title": "Parent"}}
        ),
        _ev(
            2,
            "agent.update",
            {
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-bg",
                    "title": "Monitor",
                    "_meta": {"claudeCode": {"parentToolUseId": "tc-parent"}},
                }
            },
        ),
        _ev(
            3,
            "background.task.started",
            {
                "task_id": "mon-1",
                "task_kind": "monitor",
                "tool_call_id": "tc-bg",
                "parent_tool_call_id": "tc-parent",
                "ancestor_tool_call_ids": ["tc-parent"],
                "label": "CI monitor",
            },
        ),
        # Non-background tool_call_update must NOT clear running background task
        _ev(
            4,
            "agent.update",
            {
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-bg",
                    "title": "Monitor",
                    "status": "completed",
                    "content": {"type": "text", "text": "started monitoring"},
                }
            },
        ),
        _ev(5, "agent.turn_end", {"stopReason": "end_turn"}),
    ]
    projected = [
        (frame, ev.source)
        for ev, frames in zip(events, project_page(events, ctx), strict=True)
        for frame in frames or []
    ]

    _, thoughts, _ = fold_origin_frames(projected)
    by_id = {t["id"]: t for t in thoughts}
    assert by_id["agent:tc-parent"]["in_progress"] is False
    assert by_id["agent:tc-bg"]["in_progress"] is True
    assert by_id["agent:tc-bg"]["metadata"]["background_task"]["state"] == "running"
    assert "started monitoring" in by_id["agent:tc-bg"]["message"]

    # persisted_thoughts retains active background thought AND its collapsed empty parent ancestor
    persisted = persisted_thoughts(thoughts, replay_v2=True)
    assert [t.id for t in persisted] == ["agent:tc-parent"]
    assert [c.id for c in persisted[0].children] == ["agent:tc-bg"]
    assert persisted[0].children[0].in_progress is True


def test_background_cases_in_shared_fixture():
    bg_cases = FIXTURE.get("background_cases")
    assert isinstance(bg_cases, list) and len(bg_cases) >= 5
    names = {case["name"] for case in bg_cases}
    assert {
        "running_across_frame_last_and_tool_call_update",
        "all_outcomes_and_stop_reason",
        "background_delivery_batch",
        "continuing_monitor_event",
        "terminal_session_closure",
    }.issubset(names)

    for case in bg_cases:
        items = [(StreamedGenerationResult.model_validate(item["frame"]), item["origin"]) for item in case["frames"]]
        _, thoughts, _ = fold_origin_frames(items)
        by_id = {t["id"]: t for t in thoughts}
        for want in case["expected"]["thoughts"]:
            got = by_id[want["id"]]
            for key, expected_val in want.items():
                assert got[key] == expected_val, f"case={case['name']} id={want['id']} key={key}"


def test_background_turn_ended_refusal_window_turn_counter_track_close_and_replay():
    from codemie.service.codeminions.event_kinds import BACKGROUND_TURN_ENDED
    from codemie.service.codeminions.sessions.user_kinds import REFUSAL_WINDOW_CLOSERS
    from codemie.service.codeminions_chat.chat_projection import TextSegments, needs_text_replay

    # CR-014: BACKGROUND_TURN_ENDED closes refusal window
    assert BACKGROUND_TURN_ENDED in REFUSAL_WINDOW_CLOSERS

    # CR-015: project(background.turn.ended), TextSegments.other, needs_text_replay
    segs = TextSegments()
    segs.chunk(None, 1, "hello")
    assert segs.last_main == "hello"
    segs.other(BACKGROUND_TURN_ENDED)
    assert segs.last_main == ""

    end_ev = _ev(2, BACKGROUND_TURN_ENDED, {"delivery_id": "d-1", "stopReason": "end_turn"})
    assert needs_text_replay([end_ev]) is True
    end_frames = project(end_ev, PageContext())
    assert end_frames is not None and any(f.last for f in end_frames)

    # CR-016 & CR-017: project_page increments ctx.turn on BACKGROUND_TURN_ENDED and resets ctx.closed on BACKGROUND_TURN_STARTED
    ctx = PageContext()
    page = [
        _ev(1, "agent.turn_end", {"stopReason": "end_turn"}),
        _ev(2, "background.turn.started", {"delivery_id": "d-1", "task_id": "t-1", "task_kind": "command"}),
        _ev(
            3,
            "agent.update",
            {"update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "think1"}}},
        ),
        _ev(4, "background.turn.ended", {"delivery_id": "d-1", "stopReason": "end_turn"}),
        _ev(5, "background.turn.started", {"delivery_id": "d-2", "task_id": "t-2", "task_kind": "command"}),
        _ev(
            6,
            "agent.update",
            {"update": {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "think2"}}},
        ),
    ]
    projected = project_page(page, ctx)
    assert ctx.turn == 2
    assert ctx.closed is False
    # Distinct thinking thought ids across consecutive background turns
    assert projected[2][0].thought.id == "agent:thinking:1"
    assert projected[5][0].thought.id == "agent:thinking:2"


def test_background_label_1kb_bound_and_metadata_sanitization_and_author_preservation():
    # CR-020: label truncated to <= 1024 UTF-8 bytes
    long_label = "Ж" * 600  # 1200 UTF-8 bytes
    started = project(
        _ev(
            1,
            "background.task.started",
            {
                "task_id": "t-len",
                "task_kind": "command",
                "tool_call_id": "missing",
                "ancestor_tool_call_ids": [],
                "label": long_label,
            },
        ),
        PageContext(),
    )
    assert started is not None and started[0].thought is not None
    author = started[0].thought.author_name or ""
    assert len(author.encode("utf-8")) <= 1024
    assert author.endswith("…")

    # CR-019: invalid ids with ':' rejected in background_delivery
    bt = project(
        _ev(
            2,
            "background.turn.started",
            {
                "delivery_id": "d-ok",
                "task_id": "bad:task",
                "task_kind": "weird_kind",
                "event_id": "bad:ev",
                "deliveries": [
                    {"delivery_id": "d-ok", "task_id": "t-ok", "task_kind": "command"},
                    {"delivery_id": "bad:del", "task_id": "t-2", "task_kind": "command"},
                ],
            },
        ),
        PageContext(),
    )
    assert bt is not None and bt[0].thought is not None
    meta = bt[0].thought.metadata["background_delivery"]
    assert meta["task_id"] == "t-ok"
    # Open bounded work-kind strings are preserved (Finding 14), while bad: ids are rejected.
    assert meta["kind"] == "weird_kind"
    assert "event_id" not in meta
    assert len(meta["deliveries"]) == 1

    # CR-028: frame_fold._update preserves custom label when later background.task.ended carries generic author
    f1 = project(
        _ev(
            1,
            "background.task.started",
            {
                "task_id": "t-lbl",
                "task_kind": "monitor",
                "tool_call_id": "missing",
                "ancestor_tool_call_ids": [],
                "label": "My Custom Monitor",
            },
        ),
        PageContext(),
    )
    f2 = project(
        _ev(
            2,
            "background.task.ended",
            {"task_id": "t-lbl", "task_kind": "monitor", "tool_call_id": "missing", "outcome": "completed"},
        ),
        PageContext(),
    )
    _, thoughts, _ = fold_origin_frames([(f1[0], "agent"), (f2[0], "agent")])
    assert thoughts[0]["author_name"] == "My Custom Monitor"


def test_late_relocated_subagent_text_thoughts_closed_after_frame_last():
    """Subagent :text: thoughts relocated into a closed entry after frame.last must not remain in_progress."""
    ctx = PageContext(tool_calls={"tc-sub": 1})
    events = [
        _ev(
            1,
            "agent.update",
            {"update": {"sessionUpdate": "tool_call", "toolCallId": "tc-sub", "title": "Subagent"}},
        ),
        _ev(
            2,
            "background.task.started",
            {
                "task_id": "sub-1",
                "task_kind": "subagent",
                "tool_call_id": "tc-sub",
                "label": "Background subagent",
            },
        ),
        _ev(3, "agent.turn_end", {"stopReason": "end_turn"}),
        # Relocated late subagent text runs appended after the entry's frame.last=True
        _ev(
            84,
            "agent.update",
            {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Working on step 1"},
                    "_meta": {"claudeCode": {"parentToolUseId": "tc-sub"}},
                }
            },
        ),
        _ev(
            100,
            "agent.update",
            {
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-inner",
                    "title": "Read",
                    "_meta": {"claudeCode": {"parentToolUseId": "tc-sub"}},
                }
            },
        ),
        _ev(
            129,
            "agent.update",
            {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Finished step 2"},
                    "_meta": {"claudeCode": {"parentToolUseId": "tc-sub"}},
                }
            },
        ),
        _ev(
            130,
            "background.task.ended",
            {
                "task_id": "sub-1",
                "task_kind": "subagent",
                "tool_call_id": "tc-sub",
                "outcome": "completed",
                "summary": "All done",
            },
        ),
    ]
    projected = [
        (frame, ev.source)
        for ev, frames in zip(events, project_page(events, ctx), strict=True)
        for frame in frames or []
    ]

    _, thoughts, _ = fold_origin_frames(projected)
    by_id = {t["id"]: t for t in thoughts}
    assert by_id["agent:tc-sub"]["in_progress"] is False
    assert by_id["agent:tc-sub:text:84"]["in_progress"] is False
    assert by_id["agent:tc-sub:text:129"]["in_progress"] is False


def test_close_turn_thoughts_recursively_closes_nested_children():
    nested_frame = StreamedGenerationResult.model_validate(
        {
            "thought": {
                "id": "agent:parent",
                "author_name": "Subagent",
                "author_type": "Tool",
                "message": "",
                "in_progress": True,
                "children": [
                    {
                        "id": "agent:parent:text:84",
                        "author_name": "Agent",
                        "author_type": "Agent",
                        "message": "hello",
                        "in_progress": True,
                    }
                ],
            }
        }
    )
    closing = StreamedGenerationResult(generated_chunk="", last=True)

    _, thoughts, _ = fold_origin_frames([(nested_frame, "agent"), (closing, "agent")])
    assert thoughts[0]["in_progress"] is False
    assert thoughts[0]["children"][0]["in_progress"] is False
