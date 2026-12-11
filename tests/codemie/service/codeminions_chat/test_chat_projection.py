# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""Chat projection of CodeMinion session events: `agent.update`, `agent.turn_end`, oversize and never-raise
(spec AC3, AC4, AC11, AC12)."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import pytest

from codemie.chains.base import ThoughtAuthorType
from codemie.configs import config
from codemie.core.error_constants import BUDGET_MESSAGE_KEY, ErrorCode
from codemie.core.errors import lite_llm_error_payload
from codemie.agents.tool_confirmation.models import ToolCallPendingEvent
from codemie.service.codeminions_chat.chat_projection import (
    PageContext,
    TextSegments,
    decided_approval_ids,
    project,
    project_page,
    setup_child_id,
)
from codemie.service.codeminions_chat.user_sessions import UserEvent
from codemie.service.external_agent.frames import approval_decided, approval_thought, failed_frame

OVERSIZE = {"omitted": "oversize", "bytes": 2_000_000}


def _event(kind: str, payload: Any, *, seq: int = 7, source: str = "agent") -> UserEvent:
    return UserEvent.model_construct(seq=seq, time="2026-11-23T00:00:00Z", kind=kind, source=source, payload=payload)


def _update(update: Any, *, seq: int = 7) -> UserEvent:
    return _event("agent.update", {"sessionId": "s-1", "update": update}, seq=seq)


def _status_note(event: UserEvent):
    """A stopped or failed status gives its note and the frame that closes the turn."""
    frames = project(event, PageContext())
    assert frames is not None and len(frames) == 2
    assert frames[1].last is True and frames[1].thought is None
    return frames[0]


def _single(event: UserEvent, ctx: PageContext | None = None):
    frames = project(event, ctx or PageContext())
    assert frames is not None and len(frames) == 1
    return frames[0]


def test_tool_call_opens_agent_thought():
    frame = _single(_update({"sessionUpdate": "tool_call", "toolCallId": "tc-1", "title": "Read file"}))

    assert frame.thought.id == "agent:tc-1"
    assert frame.thought.author_name == "Read file"
    assert frame.thought.author_type == ThoughtAuthorType.Tool
    assert frame.thought.message == ""
    assert frame.thought.in_progress is True
    assert frame.last is False


def test_tool_call_without_title_is_named_tool():
    frame = _single(_update({"sessionUpdate": "tool_call", "toolCallId": "tc-1"}))

    assert frame.thought.author_name == "Tool"


def test_terminal_tool_update_carries_output_once():
    update = {
        "sessionUpdate": "tool_call_update",
        "toolCallId": "tc-1",
        "status": "completed",
        "content": [
            {"type": "content", "content": {"type": "text", "text": "line 1\n"}},
            {"type": "text", "text": "line 2"},
        ],
    }

    frame = _single(_update(update))

    assert frame.thought.id == "agent:tc-1"
    assert frame.thought.message == "line 1\nline 2"
    assert frame.thought.in_progress is False
    assert frame.thought.error is False


def test_failed_tool_update_sets_error():
    update = {"sessionUpdate": "tool_call_update", "toolCallId": "tc-1", "status": "failed", "text": "boom"}

    frame = _single(_update(update))

    assert frame.thought.message == "boom"
    assert frame.thought.in_progress is False
    assert frame.thought.error is True


def test_non_terminal_tool_update_carries_no_text():
    update = {"sessionUpdate": "tool_call_update", "toolCallId": "tc-1", "status": "in_progress", "text": "partial"}

    frame = _single(_update(update))

    assert frame.thought.id == "agent:tc-1"
    assert frame.thought.message == ""
    assert frame.thought.in_progress is True


@pytest.mark.parametrize(
    "update",
    [
        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hello"}},
        {"sessionUpdate": "agent_message_chunk", "text": "hello"},
    ],
    ids=["acp-content-text", "fake-agent-text"],
)
def test_text_read_from_content_then_text(update):
    frame = _single(_update(update))

    assert frame.thought.message == "hello"


def test_thought_chunk_uses_turn_id():
    update = {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "pondering"}}

    frame = _single(_update(update), PageContext(turn=3))

    assert frame.thought.id == "agent:thinking:3"
    assert frame.thought.author_name == "Thinking"
    assert frame.thought.author_type == ThoughtAuthorType.Agent
    assert frame.thought.message == "pondering"


def test_message_chunk_is_a_text_thought_not_an_answer_chunk():
    frame = _single(_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hi"}}))

    assert frame.generated_chunk is None
    assert frame.thought.id == "agent:text:7"
    assert frame.thought.author_name == "Agent"
    assert frame.thought.author_type == ThoughtAuthorType.Agent
    assert frame.thought.message == "hi"
    assert frame.thought.parent_id is None
    assert frame.last is False


def _chunk(text: str, *, seq: int, parent: str | None = None) -> UserEvent:
    update: dict[str, Any] = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
    if parent is not None:
        update["_meta"] = {"claudeCode": {"parentToolUseId": parent}}
    return _update(update, seq=seq)


def _thoughts(result) -> list[tuple[str, str]]:
    return [(f.thought.id, f.thought.message) for frames in result if frames for f in frames if f.thought]


def test_consecutive_chunks_form_one_run_and_a_tool_call_splits_it():
    ctx = PageContext()
    events = [
        _chunk("Let me ", seq=3),
        _chunk("look.", seq=4),
        _update({"sessionUpdate": "tool_call", "toolCallId": "tc-1", "title": "Read"}, seq=5),
        _chunk("Found ", seq=6),
        _chunk("it.", seq=7),
        _turn_end(8),
    ]

    result = project_page(events, ctx)

    assert _thoughts(result) == [
        ("agent:text:3", "Let me "),
        ("agent:text:3", "look."),
        ("agent:tc-1", ""),
        ("agent:text:6", "Found "),
        ("agent:text:6", "it."),
    ]
    closing = result[-1][-1]
    assert closing.last is True
    assert closing.generated == "Found it."


def test_turn_end_without_text_generates_none_and_input_resets_the_answer():
    ctx = PageContext()
    events = [
        _chunk("old answer", seq=1),
        _turn_end(2),
        _event("user.message", {"text": "again"}, seq=3, source="user"),
        _update({"sessionUpdate": "tool_call", "toolCallId": "tc-1", "title": "Read"}, seq=4),
        _turn_end(5),
    ]

    result = project_page(events, ctx)

    assert result[1][-1].generated == "old answer"
    assert result[4][-1].generated is None
    assert ctx.text.last_main == ""


def test_an_answer_entry_start_resets_the_answer_so_its_turn_end_does_not_carry_the_earlier_text():
    ctx = PageContext(text=TextSegments(entry_starts=(1, 4)))
    events = [
        _event("user.message", {"text": "go"}, seq=1, source="user"),
        _chunk("before", seq=2),
        _event("agent.question", {"question_id": "q-1"}, seq=3),
        _event("user.answer", {"question_id": "q-1", "answer": "yes"}, seq=4, source="user"),
        _turn_end(5),
    ]

    result = project_page(events, ctx)

    assert result[4][-1].generated is None  # not "before": the answer entry starts at 4


def test_text_run_continues_across_pages_through_the_shared_context():
    ctx = PageContext()

    first = project_page([_chunk("a", seq=10), _chunk("b", seq=11)], ctx)
    second = project_page([_chunk("c", seq=12), _turn_end(13)], ctx)

    assert {thought_id for thought_id, _ in _thoughts(first + second)} == {"agent:text:10"}
    assert second[-1][-1].generated == "abc"


def test_subagent_text_is_its_own_run_and_never_the_answer():
    ctx = PageContext(tool_calls={"task-1": 2})
    events = [
        _chunk("main ", seq=3),
        _chunk("sub ", seq=4, parent="task-1"),
        _chunk("more", seq=5, parent="task-1"),
        _chunk("main again", seq=6),
        _turn_end(7),
    ]

    result = project_page(events, ctx)

    assert _thoughts(result) == [
        ("agent:text:3", "main "),
        ("agent:task-1:text:4", "sub "),
        ("agent:task-1:text:4", "more"),
        ("agent:text:6", "main again"),
    ]
    assert result[1][0].thought.parent_id == "agent:task-1"
    assert result[-1][-1].generated == "main again"


def test_plan_is_one_thought_per_event():
    update = {
        "sessionUpdate": "plan",
        "entries": [
            {"content": "Read the code", "status": "completed", "priority": "high"},
            {"content": "Write the fix", "status": "pending", "priority": "medium"},
        ],
    }

    frame = _single(_update(update, seq=42))

    assert frame.thought.id == "agent:plan:42"
    assert frame.thought.message == "[completed] Read the code\n[pending] Write the fix"
    assert frame.thought.in_progress is False


def test_unknown_session_update_is_null():
    assert project(_update({"sessionUpdate": "available_commands_update"}), PageContext()) is None


def test_unknown_kind_is_null():
    assert project(_event("something.new", {}), PageContext()) is None


@pytest.mark.parametrize("payload", [{}, OVERSIZE], ids=["normal", "oversize"])
def test_turn_end_closes_turn_even_when_oversize(payload):
    frame = _single(_event("agent.turn_end", {**payload, "stopReason": "end_turn"}))

    assert frame.last is True
    assert frame.generated is None
    assert frame.generated_chunk == ""
    assert frame.thought is None


@pytest.mark.parametrize(
    ("payload", "code", "error"),
    [
        ({"stopReason": "end_turn"}, None, False),
        ({"stopReason": "error", "error": "secret agent text"}, "error", True),
        ({"stopReason": "refusal"}, "refusal", False),
        ({"stopReason": "max_tokens"}, "max_tokens", False),
        ({}, "other", False),
        ({"stopReason": "Bad Value!"}, "other", False),
    ],
    ids=["end_turn", "error", "refusal", "max_tokens", "missing", "bad_value"],
)
def test_turn_end_note(payload, code, error):
    frames = project(_event("agent.turn_end", payload, seq=9), PageContext())

    last = frames[-1]
    assert last.last is True
    assert last.thought is None
    if code is None:
        assert len(frames) == 1
        return
    assert len(frames) == 2
    note = frames[0].thought
    assert note.id == "turn:9"
    assert note.author_name == "CodeMinion"
    assert note.author_type == ThoughtAuthorType.System
    assert note.in_progress is False
    assert note.metadata == {}
    assert note.message == f"The turn ended early: {code}."
    assert bool(note.error) is error
    assert "secret" not in note.message


def test_agent_turn_prefixed_ids_stay_in_the_agent_space():
    tool = {"sessionUpdate": "tool_call", "toolCallId": "turn:9", "title": "t"}
    frames = project(_update(tool, seq=3), PageContext())

    assert [frame.thought.id for frame in frames] == ["agent:turn:9"]


def test_oversize_payload_gives_placeholder():
    frame = _single(_event("agent.update", OVERSIZE, seq=11))

    assert frame.thought.id == "oversize:11"
    assert frame.thought.message == "The content was too large to show"
    assert frame.thought.in_progress is False


def test_project_page_increments_turn():
    thinking = {"sessionUpdate": "agent_thought_chunk", "text": "t"}
    events = [
        _update(thinking, seq=1),
        _event("agent.turn_end", {}, seq=2),
        _update(thinking, seq=3),
        _event("agent.turn_end", {}, seq=4),
        _update(thinking, seq=5),
    ]
    ctx = PageContext(turn=5)

    pages = project_page(events, ctx)

    assert [frames[0].thought.id for frames in (pages[0], pages[2], pages[4])] == [
        "agent:thinking:5",
        "agent:thinking:6",
        "agent:thinking:7",
    ]
    assert ctx.turn == 7


def test_project_page_increments_setups():
    ctx = PageContext()

    project_page([_event("setup.done", {}, seq=1), _event("setup.done", {}, seq=2)], ctx)

    assert ctx.setups == 2


def test_frames_carry_no_random_id():
    event = _update({"sessionUpdate": "tool_call", "toolCallId": "tc-9", "title": "X"})

    assert project(event, PageContext()) == project(event, PageContext())


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "text",
        {"update": None},
        {"update": "tool_call"},
        {"update": []},
        {"update": {"sessionUpdate": None}},
        {"update": {"sessionUpdate": ["tool_call"]}},
        {"update": {"sessionUpdate": "tool_call"}},
        {"update": {"sessionUpdate": "tool_call_update", "status": "completed"}},
        {"update": {"sessionUpdate": "tool_call", "toolCallId": {"a": 1}, "title": 5}},
        {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "t", "status": "completed", "content": 5}},
        {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "t", "status": "failed", "content": [1, None]}},
        {"update": {"sessionUpdate": "agent_message_chunk", "content": "plain"}},
        {"update": {"sessionUpdate": "agent_message_chunk", "content": {"text": 5}}},
        {"update": {"sessionUpdate": "agent_thought_chunk", "content": None, "text": ["x"]}},
        {"update": {"sessionUpdate": "plan", "entries": "nope"}},
        {"update": {"sessionUpdate": "plan", "entries": [None, 3, {"content": None}]}},
        {"omitted": "oversize"},
    ],
)
@pytest.mark.parametrize("kind", ["agent.update", "agent.turn_end"])
def test_malformed_payloads_never_raise(kind, payload):
    frames = project(_event(kind, payload, seq=9), PageContext())

    assert frames is None or (isinstance(frames, list) and frames)


def test_builder_failure_gives_error_placeholder(monkeypatch):
    from codemie.service.codeminions_chat import chat_projection

    def explode(*_args, **_kwargs):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(chat_projection, "_text", explode)

    frames = project(_update({"sessionUpdate": "agent_message_chunk", "text": "x"}, seq=13), PageContext())

    assert frames is not None and len(frames) == 1
    assert frames[0].thought.id == "error:13"
    assert frames[0].thought.message == "This event could not be shown"
    assert frames[0].thought.in_progress is False


def _question_payload(question_id: str = "q-1") -> dict[str, Any]:
    return {
        "question_id": question_id,
        "questions": [
            {"question": "Which branch?", "header": "Branch", "options": [{"label": "main"}, {"label": "dev"}]}
        ],
    }


def test_setup_log_and_done_share_one_top_thought():
    """AC4 (old host): a setup.log without a phase goes to ``setup:script`` under a ``setup`` top it carries."""
    top, child = _setup_frames(_event("setup.log", {"line": "installing"}))
    done = _single(_event("setup.done", {"result": "ok"}))

    assert top.thought.id == done.thought.id == "setup"
    assert top.thought.author_name == "Setup"
    assert top.thought.message == ""
    assert top.thought.in_progress is True
    assert child.thought.id == "setup:script"
    assert child.thought.author_name == "Setup script"
    assert child.thought.parent_id == "setup"
    assert child.thought.message == "installing\n"
    assert child.thought.in_progress is True
    assert done.thought.message == ""
    assert done.thought.in_progress is False
    assert done.thought.error is False


def test_second_setup_run_gets_numbered_id():
    ctx = PageContext(setups=2)

    top, child = _setup_frames(_event("setup.log", {"line": "x"}), ctx)
    assert top.thought.id == "setup:2"
    assert child.thought.id == "setup:2:script"
    assert child.thought.parent_id == "setup:2"
    assert _single(_event("setup.done", {"result": "ok"}), ctx).thought.id == "setup:2"


def test_failed_setup_done_sets_error():
    frame = _single(_event("setup.done", {"result": "failed: exit 1"}))

    assert frame.thought.error is True
    assert frame.thought.in_progress is False


def test_setup_log_oversize_line_goes_into_the_child():
    top, child = _setup_frames(_event("setup.log", {"line": OVERSIZE, "phase": "clone", "name": "app"}))

    assert top.thought.message == ""
    assert child.thought.id == "setup:clone:app"
    assert child.thought.message == "(line too large)\n"


def _setup_frames(event: UserEvent, ctx: PageContext | None = None):
    frames = project(event, ctx or PageContext())
    assert frames is not None and len(frames) == 2
    top, child = frames
    assert top.thought.parent_id is None
    assert top.thought.author_name == "Setup"
    assert top.thought.author_type == ThoughtAuthorType.System
    assert top.thought.message == ""
    assert top.thought.in_progress is True
    return top, child


def _phase(phase: str, state: str, **extra: Any) -> UserEvent:
    return _event("setup.phase", {"phase": phase, "state": state, **extra})


def test_clone_started_opens_a_child_under_the_top_with_the_command():
    top, child = _setup_frames(_phase("clone", "started", name="app", command="git clone https://x/app.git"))

    assert top.thought.id == "setup"
    assert child.thought.id == "setup:clone:app"
    assert child.thought.author_name == "Clone app"
    assert child.thought.author_type == ThoughtAuthorType.System
    assert child.thought.parent_id == "setup"
    assert child.thought.in_progress is True
    assert child.thought.message == ""
    assert child.thought.input_text == "git clone https://x/app.git"


def test_clone_command_is_redacted():
    secret = "ghp_" + "x" * 36
    _, child = _setup_frames(_phase("clone", "started", name="app", command=f"git clone https://u:{secret}@h/app"))

    assert secret not in (child.thought.input_text or "")


def test_non_string_command_is_ignored():
    _, child = _setup_frames(_phase("script", "started", command=["bash", "setup.sh"]))

    assert child.thought.input_text is None


def test_clone_input_object_is_the_input_text_over_the_command():
    step_input = {"name": "app", "url": "https://x/app.git", "branch": "main"}
    _, child = _setup_frames(_phase("clone", "started", name="app", input=step_input, command="git clone x"))

    assert json.loads(child.thought.input_text) == step_input


def test_plugin_input_object_is_the_input_text():
    step_input = {"marketplace": "acme", "plugin": "lint"}
    _, child = _setup_frames(_phase("plugins", "started", name="lint", input=step_input))

    assert child.thought.author_name == "Plugin lint"
    assert json.loads(child.thought.input_text) == step_input


def test_input_object_is_redacted():
    secret = "ghp_" + "x" * 36
    step_input = {"name": "app", "url": f"https://u:{secret}@h/app.git", "branch": "main"}
    _, child = _setup_frames(_phase("clone", "started", name="app", input=step_input))

    assert secret not in child.thought.input_text
    assert json.loads(child.thought.input_text)["branch"] == "main"


@pytest.mark.parametrize("step_input", [{}, "not an object", None])
def test_empty_or_non_object_input_falls_back_to_the_command(step_input):
    _, child = _setup_frames(_phase("script", "started", input=step_input, command="bash setup.sh"))

    assert child.thought.input_text == "bash setup.sh"


def test_clone_without_name():
    _, child = _setup_frames(_phase("clone", "started"))

    assert child.thought.id == "setup:clone"
    assert child.thought.author_name == "Clone"


@pytest.mark.parametrize(
    ("phase", "name", "child_id", "author"),
    [
        ("plugins", "lint", "setup:plugins:lint", "Plugin lint"),
        ("plugins", None, "setup:plugins", "Plugins"),
        ("script", None, "setup:script", "Setup script"),
        ("script", "ignored", "setup:script", "Setup script"),
    ],
)
def test_plugin_and_script_children(phase, name, child_id, author):
    extra = {} if name is None else {"name": name}
    _, child = _setup_frames(_phase(phase, "started", **extra))

    assert child.thought.id == child_id
    assert child.thought.author_name == author
    assert child.thought.parent_id == "setup"


def test_setup_log_with_a_phase_appends_to_that_child():
    _, child = _setup_frames(_event("setup.log", {"phase": "clone", "name": "app", "line": "Cloning"}))

    assert child.thought.id == "setup:clone:app"
    assert child.thought.message == "Cloning\n"
    assert child.thought.in_progress is True


@pytest.mark.parametrize("phase", ["warmup", ["clone"]])
def test_setup_log_with_an_unknown_phase_appends_to_the_top_only(phase):
    frame = _single(_event("setup.log", {"phase": phase, "line": "x"}))

    assert frame.thought.id == "setup"
    assert frame.thought.parent_id is None
    assert frame.thought.message == "x\n"
    assert frame.thought.in_progress is True


def test_done_closes_the_child():
    _, child = _setup_frames(_phase("clone", "done", name="app"))

    assert child.thought.id == "setup:clone:app"
    assert child.thought.in_progress is False
    assert child.thought.error is False


def test_failed_closes_the_child_with_an_error():
    _, child = _setup_frames(_phase("plugins", "failed", name="lint"))

    assert child.thought.in_progress is False
    assert child.thought.error is True


@pytest.mark.parametrize(
    "payload",
    [
        {"phase": "warmup", "state": "started"},
        {"phase": "clone", "state": "paused", "name": "app"},
        {"phase": 3, "state": "started"},
        {"phase": ["clone"], "state": "started"},
        {"phase": "clone", "state": {"x": 1}},
        {"phase": "clone"},
        "not a dict",
    ],
)
def test_unknown_phase_or_state_gives_no_frame(payload):
    assert project(_event("setup.phase", payload), PageContext()) is None


def test_later_run_children_nest_under_the_numbered_top():
    top, child = _setup_frames(_phase("clone", "started", name="app"), PageContext(setups=1))

    assert top.thought.id == "setup:1"
    assert child.thought.id == "setup:1:clone:app"
    assert child.thought.parent_id == "setup:1"


@pytest.mark.parametrize("name", ["my app", "a" * 130, "h-abc"])
def test_a_name_breaking_the_id_rule_gets_a_hash_id(name):
    _, first = _setup_frames(_phase("clone", "started", name=name))
    _, again = _setup_frames(_phase("clone", "done", name=name))

    digest = hashlib.sha256(name.encode()).hexdigest()[:16]
    assert first.thought.id == again.thought.id == f"setup:clone:h-{digest}"
    assert first.thought.author_name == f"Clone {name}"


def test_a_redacted_name_gets_a_hash_id_and_shows_redacted():
    secret = "ghp_" + "x" * 36
    _, child = _setup_frames(_phase("clone", "started", name=secret))

    assert secret not in child.thought.id
    assert secret not in child.thought.author_name
    assert re.fullmatch(r"setup:clone:h-[0-9a-f]{16}", child.thought.id)
    assert child.thought.author_name.startswith("Clone ***")


def test_setup_child_id_is_shared_by_the_rule():
    assert setup_child_id("setup", "clone", "app") == "setup:clone:app"
    assert setup_child_id("setup:2", "plugins", None) == "setup:2:plugins"
    assert setup_child_id("setup", "clone", "x" * 116) == "setup:clone:" + "x" * 116
    assert setup_child_id("setup", "clone", "x" * 117).startswith("setup:clone:h-")


def test_every_top_carried_by_a_child_event_has_no_text():
    """AC19: only a setup.log with an unknown phase appends text to the top."""
    events = [
        _phase("clone", "started", name="app", command="git clone"),
        _event("setup.log", {"phase": "clone", "name": "app", "line": "a"}),
        _phase("clone", "done", name="app"),
        _phase("plugins", "started"),
        _phase("plugins", "failed"),
        _event("setup.log", {"line": "old host"}),
        _phase("script", "started"),
    ]
    for frames in project_page(events, PageContext()):
        assert frames is not None and frames[0].thought.id == "setup"
        assert frames[0].thought.message == ""
        assert frames[0].thought.in_progress is True


def test_a_late_setup_event_never_reopens_its_closed_run():
    """UI condition: after a run's setup.done no top frame of that run with ``in_progress: true`` comes."""
    events = [
        _phase("clone", "started", name="app"),
        _event("setup.done", {"result": "ok"}),
        _phase("clone", "done", name="app"),
        _event("setup.log", {"line": "late"}),
        _event("setup.log", {"phase": "warmup", "line": "late"}),
    ]
    pages = project_page(events, PageContext())

    closing = pages[1][0].thought
    assert closing.id == "setup"
    assert closing.in_progress is False
    late = [frame.thought for frames in pages[2:] for frame in frames if frame.thought is not None]
    assert late
    assert not any(t.id == "setup" for t in late)
    assert all(t.id == "setup:1" or t.id.startswith("setup:1:") for t in late)


def test_question_gives_a2ui_frames_in_order():
    frames = project(_event("agent.question", _question_payload()), PageContext())

    assert frames is not None and len(frames) >= 1
    assert all(frame.a2ui is not None for frame in frames)
    assert "q-1" in str(frames[0].a2ui)


@pytest.mark.parametrize("question_id", ["apr-1", "gw:3", "agent:x"])
def test_reserved_question_id_is_prefixed_in_surface_id(question_id):
    frames = project(_event("agent.question", _question_payload(question_id)), PageContext())

    assert frames is not None
    assert f"agent:{question_id}" in str(frames[0].a2ui)
    assert "'surfaceId': '" + question_id not in str(frames[0].a2ui)


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"question_id": "q-1", "questions": OVERSIZE}, "The agent asked a question that cannot be shown"),
        ({"questions": []}, "The agent asked a question that cannot be shown"),
        ("junk", "The agent asked a question that cannot be shown"),
    ],
)
def test_unbuildable_question_gives_plain_thought(payload, message):
    frame = _single(_event("agent.question", payload, seq=5))

    assert frame.a2ui is None
    assert frame.thought.id == "agent:question:5"
    assert frame.thought.message == message


def test_refused_is_error_thought():
    frame = _single(_event("message.refused", {"reason": "busy"}, seq=4))

    assert frame.thought.id == "refused:4"
    assert frame.thought.error is True
    assert frame.thought.in_progress is False


@pytest.mark.parametrize(
    "status", ["sleeping", "waking", "working", "falling_asleep", "recovering", "idle", "never_heard_of_it"]
)
def test_plain_session_status_gives_no_frame(status):
    payload = {"status": status, "snapshot_time": "2026-11-20T10:00:00+00:00"}

    assert project(_event("session.status", payload, seq=6), PageContext()) is None


def test_stopped_note_with_continue_until():
    payload = {"status": "stopped", "continue_until": "2026-11-30T10:00:00+00:00"}

    frame = _status_note(_event("session.status", payload, seq=6))

    assert frame.thought.id == "status:6"
    assert frame.thought.author_type == ThoughtAuthorType.System
    assert frame.thought.error is False
    assert frame.thought.in_progress is False
    assert frame.thought.message == (
        "The session stopped. Work that was not pushed is kept until 2026-11-30T10:00:00+00:00; "
        "send a message to continue."
    )


def test_stopped_note_without_continue_until_and_revoked():
    plain = _status_note(_event("session.status", {"status": "stopped"}, seq=6))
    revoked = _status_note(_event("session.status", {"status": "stopped", "reason": "revoked"}, seq=7))

    assert plain.thought.message == "The session stopped. Work that was not pushed may be lost."
    assert revoked.thought.message == "The session was stopped: access to it was revoked."


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        ("start_timeout", "The session failed. the session did not start in time"),
        ("agent_failed", "The session failed. the agent did not start or stopped working"),
        ("never_heard_of_it", "The session failed."),
        (None, "The session failed."),
    ],
)
def test_failed_note_is_an_error_with_the_failure_message(reason, message):
    frame = _status_note(_event("session.status", {"status": "failed", "reason": reason}, seq=8))

    assert frame.thought.id == "status:8"
    assert frame.thought.message == message
    assert frame.thought.error is True


def test_recovered_note_shows_snapshot_time():
    payload = {"status": "working", "reason": "recovered", "snapshot_time": "2026-11-20T10:00:00+00:00"}

    frame = _single(_event("session.status", payload, seq=10))
    no_time = _single(_event("session.status", {"status": "working", "reason": "recovered"}, seq=11))

    assert frame.thought.id == "status:10"
    assert frame.thought.message == (
        "The session was recovered from the snapshot of 2026-11-20T10:00:00+00:00; work after that point was lost."
    )
    assert no_time.thought.message == "The session was recovered; work after that point was lost."


@pytest.mark.parametrize("payload", [{"status": 5, "snapshot_time": 5}, {}, "text", None])
def test_session_status_unknown_never_breaks(payload):
    assert project(_event("session.status", payload, seq=11), PageContext()) is None


@pytest.mark.parametrize("kind", ["user.message", "user.answer", "session.phase"])
def test_user_and_phase_kinds_are_null(kind):
    assert project(_event(kind, {"text": "hi"}), PageContext()) is None


# approvals and gateway decisions (AC7, AC8, AC9)


def approval_thought_for(approval_id: str, kind: str, scope: dict):
    return approval_thought(ToolCallPendingEvent(pending_tool_call_id=approval_id, tool_name=kind, tool_args=scope))


def _gw(kind: str, payload: Any, *, seq: int = 9) -> UserEvent:
    return _event(kind, payload, seq=seq, source="gateway")


def test_requested_card_has_approval_id_metadata_and_scope():
    frame = _single(_gw("approval.requested", {"approval_id": "apr-1", "kind": "git.push", "scope": {"ref": "main"}}))

    assert frame.thought.id == "apr-1"
    assert frame.thought.author_name == "git.push"
    assert frame.thought.metadata == {
        "kind": "codeminion_approval",
        "approval_id": "apr-1",
        "approval_kind": "git.push",
    }
    assert json.loads(frame.thought.input_text) == {"ref": "main"}
    assert frame.last is False


def test_decided_frame_carries_requested_card_and_allowed_text():
    ctx = PageContext(approvals={"apr-1": ("git.push", {"ref": "main"})})

    frame = _single(_gw("approval.decided", {"approval_id": "apr-1", "decision": "approved"}), ctx)

    assert frame.thought.id == "apr-1"
    assert frame.thought.message == "Allowed"
    assert frame.thought.metadata["kind"] == "codeminion_approval"
    assert frame.thought.metadata["approval_id"] == "apr-1"
    assert json.loads(frame.thought.input_text) == {"ref": "main"}
    assert frame.last is False


@pytest.mark.parametrize("decision", ["denied", "expired"])
def test_denied_and_expired_keep_builder_text(decision):
    ctx = PageContext(approvals={"apr-1": ("git.push", {})})
    outcome = {"denied": "deny", "expired": "expired"}[decision]
    expected = approval_decided(approval_thought_for("apr-1", "git.push", {}).thought.model_dump(), outcome)

    frame = _single(_gw("approval.decided", {"approval_id": "apr-1", "decision": decision}), ctx)

    assert frame.thought.message == expected.thought.message
    assert frame.thought.message != "Allowed"
    assert frame.thought.id == "apr-1"


@pytest.mark.parametrize(("decision", "ctx"), [("approved", PageContext()), ("weird", None)])
def test_decided_without_row_gives_plain_thought(decision, ctx):
    ctx = ctx or PageContext(approvals={"apr-1": ("git.push", {})})

    frame = _single(_gw("approval.decided", {"approval_id": "apr-1", "decision": decision}), ctx)

    assert frame.thought.id == "apr-1"
    assert frame.thought.message == f"Approval {decision}"
    assert frame.thought.in_progress is False


def test_gateway_approval_card_metadata():
    scope = {"integration": "set-1", "method": "POST"}
    preview = {"method": "POST", "url": "https://api.example/items"}
    requested = _gw("approval.requested", {"approval_id": "apr-1", "kind": "http_write", "scope": scope})
    decided = _gw("approval.decided", {"approval_id": "apr-1", "decision": "approved"})
    named = PageContext(approvals={"apr-1": ("http_write", scope)}, integration_names={"set-1": "My Jira"})
    with_preview = PageContext(
        approvals={"apr-1": ("http_write", scope)},
        integration_names={"set-1": "My Jira"},
        previews={"apr-1": preview},
    )

    plain_requested = _single(requested, named).thought.metadata
    plain_decided = _single(decided, named).thought.metadata
    owner_requested = _single(requested, with_preview).thought.metadata
    owner_decided = _single(decided, with_preview).thought.metadata

    assert plain_requested["integration_name"] == plain_decided["integration_name"] == "My Jira"
    assert "request" not in plain_requested and "request" not in plain_decided
    assert owner_requested["request"] == preview
    assert owner_decided["request"] == owner_requested["request"]
    assert owner_decided["integration_name"] == "My Jira"
    assert "integration_name" not in _single(requested).thought.metadata

    forged = _event(
        "approval.requested",
        {"approval_id": "apr-1", "kind": "http_write", "scope": scope, "integration_name": "x", "request": preview},
        seq=9,
    )
    assert _single(forged, with_preview).thought.metadata == {}


def test_pending_approval_frame_masks_preview_url_and_keeps_binding_scope_url():
    from codemie.service.integration_gateway.approvals import BodyBinding, binding_scope
    from codemie.service.integration_gateway.protocol import ProtocolRequest, generic_preview

    url = "https://u:p@h/x?a=1&service=s"
    request = ProtocolRequest("GET", "x", url, "set-1")
    scope = binding_scope(BodyBinding("set-1", "GET", url, "0" * 64))
    ctx = PageContext(approvals={"apr-1": ("http_write", scope)}, previews={"apr-1": generic_preview(request)})
    requested = _gw("approval.requested", {"approval_id": "apr-1", "kind": "http_write", "scope": scope})

    frame = _single(requested, ctx)

    assert json.loads(frame.thought.input_text)["url"] == "https://h/x?a&service"
    assert frame.thought.metadata["request"]["url"] == "https://h/x?a=***&service=***"


def test_gateway_decision_author_and_code_span():
    allow = _single(_gw("gateway.decision", {"decision": "allow", "method": "GET", "url": "https://a.io/x"}, seq=4))
    deny = _single(
        _gw("gateway.decision", {"decision": "deny", "method": "POST", "url": "https://a`b", "reason": "no `x`"})
    )

    assert allow.thought.id == "gw:4"
    assert allow.thought.author_name == "Gateway ✓"
    assert allow.thought.author_type == ThoughtAuthorType.Tool
    assert allow.thought.metadata == {"kind": "gateway_verified"}
    assert allow.thought.in_progress is False
    assert allow.thought.message == "`GET https://a.io/x`"
    assert deny.thought.author_name == "Gateway ✗"
    assert deny.thought.message == "`POST https://a'b — no 'x'`"


_SHOWN_REQUEST = {"method": "POST", "url": "https://a.io/x", "body": "{}", "body_bytes": 2}
_DECISION_WITH_REQUEST = {"decision": "allow", "method": "POST", "url": "https://a.io/x", "request": _SHOWN_REQUEST}


def test_gateway_decision_carries_the_request_only_with_previews():
    owner = _single(_gw("gateway.decision", _DECISION_WITH_REQUEST), PageContext(with_previews=True))
    copy = _single(_gw("gateway.decision", _DECISION_WITH_REQUEST), PageContext())
    not_a_dict = _single(
        _gw("gateway.decision", {**_DECISION_WITH_REQUEST, "request": "raw"}), PageContext(with_previews=True)
    )

    assert owner.thought.metadata == {"kind": "gateway_verified", "request": _SHOWN_REQUEST}
    assert copy.thought.metadata == {"kind": "gateway_verified"}
    assert not_a_dict.thought.metadata == {"kind": "gateway_verified"}


def test_a_non_gateway_decision_never_yields_a_request():
    frames = project(_event("gateway.decision", _DECISION_WITH_REQUEST, seq=3), PageContext(with_previews=True))

    _assert_neutral(frames)  # every thought's metadata is empty: no request


def test_gateway_decision_thought_shows_the_masked_url_as_stored():
    """AC10: the thought renders the stored url as is; nothing re-masks a stored `?a` or `***` at render time."""
    masked = _single(_gw("gateway.decision", {"decision": "allow", "method": "GET", "url": "https://a.io/x?a=***&***"}))
    legacy = _single(_gw("gateway.decision", {"decision": "allow", "method": "GET", "url": "https://a.io/x?a"}))

    assert masked.thought.message == "`GET https://a.io/x?a=***&***`"
    assert legacy.thought.message == "`GET https://a.io/x?a`"


def test_decided_approval_ids_lists_gateway_rows_only():
    events = [
        _gw("approval.decided", {"approval_id": "a"}),
        _event("approval.decided", {"approval_id": "b"}, source="agent"),
        _gw("approval.requested", {"approval_id": "c"}),
        _gw("approval.decided", {"approval_id": 5}),
        _gw("approval.decided", {"approval_id": "d"}),
    ]

    assert decided_approval_ids(events) == ["a", "d"]
    assert decided_approval_ids([]) == []


# security pass for non-gateway events (AC14, AC15)


def _reserved_frames(_event, _ctx):
    from codemie.chains.base import StreamedGenerationResult, Thought

    child = Thought(
        id="gw:2", author_name=" GATEWAY ✗", interrupted=True, aborted=True, metadata={"kind": "gateway_verified"}
    )
    parent = Thought(
        id="apr-1",
        author_name="git.push",
        interrupted=True,
        aborted=True,
        metadata={"kind": "codeminion_approval", "approval_id": "apr-1"},
        children=[child],
    )
    pending = ToolCallPendingEvent(pending_tool_call_id="apr-1", tool_name="git.push", tool_args={})
    return [StreamedGenerationResult(thought=parent, tool_call_pending=pending)]


def _all_thoughts(frames):
    stack = [frame.thought for frame in frames if frame.thought is not None]
    while stack:
        thought = stack.pop()
        yield thought
        stack.extend(thought.children)


def _readable(name):
    import unicodedata

    kept = (ch for ch in unicodedata.normalize("NFKC", name) if not ch.isspace() and unicodedata.category(ch) != "Cf")
    return "".join(kept).casefold()


def _assert_neutral(frames):
    assert frames
    assert all(frame.tool_call_pending is None for frame in frames)
    for thought in _all_thoughts(frames):
        assert thought.interrupted is False
        assert thought.aborted is False
        assert thought.metadata == {}
        assert not thought.id.startswith(("apr-", "gw:"))
        assert not _readable(thought.author_name).startswith("gateway")


def test_agent_event_impersonation_is_neutralised(monkeypatch):
    from codemie.service.codeminions_chat import chat_projection

    with monkeypatch.context() as patch:
        patch.setitem(chat_projection._KINDS, "agent.update", _reserved_frames)
        crafted = project(_event("agent.update", {}, seq=3), PageContext())

    ctx = PageContext(approvals={"apr-1": ("git.push", {})})
    kinds = [
        _event("approval.requested", {"approval_id": "apr-1", "kind": "git.push", "scope": {}}, seq=20),
        _event("approval.decided", {"approval_id": "apr-1", "decision": "approved"}, seq=21),
        _event("gateway.decision", {"decision": "allow", "method": "GET", "url": "https://a.io"}, seq=22),
    ]
    title = _single(_update({"sessionUpdate": "tool_call", "toolCallId": "gw:5", "title": "Gateway ✓"}))

    _assert_neutral(crafted)
    assert crafted[0].thought.id == "agent:apr-1"
    assert crafted[0].thought.children[0].id == "agent:gw:2"
    assert crafted[0].thought.children[0].author_name == "agent:  GATEWAY ✗"
    for event in kinds:
        frame = _single(event, ctx)
        _assert_neutral([frame])
        assert frame.thought.id == f"agent:{event.kind}:{event.seq}"
        assert frame.thought.author_name == "Agent"
        assert frame.thought.author_type == ThoughtAuthorType.Agent
        assert frame.thought.message == event.kind
        assert frame.thought.in_progress is False
    _assert_neutral([title])
    assert title.thought.id == "agent:gw:5"
    assert title.thought.author_name == "agent: Gateway ✓"


def test_projection_owned_ids_survive_the_security_pass():
    ids = [
        _single(_event("setup.log", {"phase": "warmup", "line": "x"})).thought.id,
        _single(_event("message.refused", {}, seq=4)).thought.id,
        _status_note(_event("session.status", {"status": "stopped"}, seq=5)).thought.id,
        _single(_event("agent.update", OVERSIZE, seq=6)).thought.id,
    ]

    assert ids == ["setup", "refused:4", "status:5", "oversize:6"]


LLM_REFUSED_PAYLOAD = {"reason": "budget_exceeded", "scope": "project", "model": "gpt-x"}
OTHER_REFUSED_PAYLOAD = {"reason": "model_not_allowed", "scope": "project", "model": "gpt-x"}
BUDGET_CODE = "lite_llm_budget_exceeded_error"


def _message(text: str, *, seq: int) -> UserEvent:
    return _update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}, seq=seq)


def _refusal(seq: int) -> UserEvent:
    return _gw("llm.refused", LLM_REFUSED_PAYLOAD, seq=seq)


def _turn_end(seq: int, reason: str = "end_turn") -> UserEvent:
    return _event("agent.turn_end", {"stopReason": reason}, seq=seq)


def _assert_error_frame(frames):
    assert frames is not None and len(frames) == 1
    frame = frames[0]
    assert frame.thought is None
    assert frame.generated_chunk == config.LITELLM_MSG_BUDGET_EXCEEDED
    assert frame.generated is None
    assert frame.last is True
    assert frame.success is False
    assert frame.execution_error == BUDGET_CODE
    assert frame.agent_error is None
    assert frame.error_details == {
        "error_code": BUDGET_CODE,
        "message": lite_llm_error_payload(ErrorCode.LITE_LLM_BUDGET_EXCEEDED_ERROR, {})["message"],
        "details": {BUDGET_MESSAGE_KEY: config.LITELLM_MSG_BUDGET_EXCEEDED},
    }
    assert type(frame.error_details["error_code"]) is str


def _dumped(result) -> str:
    return json.dumps([[f.model_dump(mode="json") for f in frames] for frames in result if frames])


def test_three_budget_refusals_give_one_error_frame():
    ctx = PageContext()

    result = project_page([_refusal(10), _refusal(11), _refusal(12)], ctx)

    _assert_error_frame(result[0])
    assert result[1:] == [None, None]
    assert ctx.hidden == {11, 12}
    assert ctx.refusal_open is True
    assert "Spend=" not in _dumped(result) and "Budget=" not in _dumped(result)


def test_agent_text_after_budget_refusal_is_hidden():
    ctx = PageContext()
    events = [
        _message("before", seq=5),
        _refusal(6),
        _message("API Error 429 ExceededBudget Spend=1 Budget=1", seq=7),
        _refusal(8),
        _turn_end(9, "cancelled"),
        _message("next turn", seq=10),
        _turn_end(11, "max_tokens"),
    ]

    result = project_page(events, ctx)

    assert result[0][0].thought.message == "before"
    _assert_error_frame(result[1])
    assert result[2] is None and result[3] is None
    closing = result[4]
    assert len(closing) == 1 and closing[0].last is True and closing[0].thought is None
    assert result[5][0].thought.message == "next turn"
    assert result[6][-1].generated == "next turn"
    assert [frame.thought.id for frame in result[6] if frame.thought] == ["turn:11"]
    assert ctx.hidden == {7, 8}
    assert ctx.refusal_open is False
    assert ctx.turn == 2
    assert "Spend=" not in _dumped(result)


def test_window_open_before_the_page_hides_its_agent_text():
    ctx = PageContext(refusal_open=True)

    result = project_page([_message("late", seq=20), _refusal(21), _turn_end(22, "refusal")], ctx)

    assert result[:2] == [None, None]
    assert len(result[2]) == 1 and result[2][0].thought is None
    assert ctx.hidden == {20, 21}
    assert ctx.refusal_open is False


def test_approval_and_gateway_decision_after_refusal_shown():
    ctx = PageContext()
    events = [
        _refusal(30),
        _gw("approval.requested", {"approval_id": "apr-1", "kind": "git.push", "scope": {}}, seq=31),
        _gw("gateway.decision", {"decision": "allow", "method": "GET", "url": "https://a.io"}, seq=32),
        _event("session.status", {"status": "stopped"}, seq=33),
    ]

    result = project_page(events, ctx)

    assert result[1][0].thought.id == "apr-1"
    assert result[2][0].thought.id == "gw:32"
    assert result[3][0].thought.id == "status:33"
    assert ctx.hidden == set()
    assert ctx.refusal_open is True


def test_user_message_closes_refusal_window():
    ctx = PageContext()
    events = [
        _refusal(40),
        _message("hidden", seq=41),
        _event("session.status", {"status": "stopped"}, seq=42),
        _event("user.message", {"text": "go on"}, seq=43, source="user"),
        _message("shown", seq=44),
        _refusal(45),
    ]

    result = project_page(events, ctx)

    _assert_error_frame(result[0])
    assert result[1] is None
    assert result[4][0].thought.message == "shown"
    _assert_error_frame(result[5])
    assert ctx.hidden == {41}
    assert ctx.turn == 0


def test_non_gateway_refusal_no_error_frame_and_error_fields_cleared(monkeypatch):
    from codemie.service.codeminions_chat import chat_projection

    ctx = PageContext()
    result = project_page([_event("llm.refused", LLM_REFUSED_PAYLOAD, seq=50), _message("shown", seq=51)], ctx)

    assert result[0][0].thought.id == "agent:llm.refused:50"
    assert result[0][0].execution_error is None
    assert result[1][0].thought.message == "shown"
    assert ctx.hidden == set() and ctx.refusal_open is False

    def _fake_error(_event, _ctx):
        return [failed_frame("fake", BUDGET_CODE, {"error_code": BUDGET_CODE})]

    with monkeypatch.context() as patch:
        patch.setitem(chat_projection._KINDS, "agent.update", _fake_error)
        frames = project(_event("agent.update", {}, seq=52), PageContext())

    assert frames[0].execution_error is None
    assert frames[0].error_details is None
    assert frames[0].success is None


def test_other_gateway_refusal_keeps_llm_thought():
    ctx = PageContext()

    result = project_page([_gw("llm.refused", OTHER_REFUSED_PAYLOAD, seq=12), _message("shown", seq=13)], ctx)

    thought = result[0][0].thought
    assert thought.id == "llm:12"
    assert thought.author_name == "CodeMinion"
    assert thought.in_progress is False
    assert thought.error is True
    assert thought.metadata == {}
    assert thought.parent_id is None
    assert result[0][0].execution_error is None
    assert result[1][0].thought.message == "shown"
    assert ctx.refusal_open is False


def test_llm_refused_stays_top_level_even_with_a_tool_call_tag():
    ctx = PageContext(tool_calls={"tc-1": 1})
    payload = {**OTHER_REFUSED_PAYLOAD, "tool_call_id": "tc-1"}

    frame = _single(_gw("llm.refused", payload, seq=12), ctx)

    assert frame.thought.parent_id is None
    assert frame.thought.id == "llm:12"
    assert frame.thought.error is True


def test_llm_refused_without_scope_is_an_error_step_with_no_metadata():
    frame = _single(_gw("llm.refused", {"reason": "model_not_allowed", "model": "m"}, seq=3))

    assert frame.thought.id == "llm:3"
    assert frame.thought.error is True
    assert frame.thought.metadata == {}


def test_agent_llm_refused_is_plain():
    frame = _single(_event("llm.refused", LLM_REFUSED_PAYLOAD, seq=5, source="agent"))

    _assert_neutral([frame])
    assert frame.thought.id == "agent:llm.refused:5"
    assert frame.thought.author_type == ThoughtAuthorType.Agent
    assert "budget" not in frame.thought.message
    assert frame.thought.error is False


def _llm_frames(_event, _ctx):
    from codemie.chains.base import StreamedGenerationResult, Thought

    thought = Thought(id="llm:x", author_name="Agent", metadata={"kind": "llm_refused", "scope": "project"})
    return [StreamedGenerationResult(thought=thought)]


def test_agent_llm_id_neutralised(monkeypatch):
    from codemie.service.codeminions_chat import chat_projection

    with monkeypatch.context() as patch:
        patch.setitem(chat_projection._KINDS, "agent.update", _llm_frames)
        frames = project(_event("agent.update", {}, seq=3), PageContext())

    assert frames[0].thought.id == "agent:llm:x"
    assert frames[0].thought.metadata == {}


def test_gateway_source_keeps_reserved_content():
    ctx = PageContext(approvals={"apr-1": ("git.push", {})})

    requested = _single(_gw("approval.requested", {"approval_id": "apr-1", "kind": "git.push", "scope": {}}))
    decided = _single(_gw("approval.decided", {"approval_id": "apr-1", "decision": "denied"}), ctx)
    verdict = _single(_gw("gateway.decision", {"decision": "allow", "method": "GET", "url": "u"}, seq=4))

    assert requested.thought.id == decided.thought.id == "apr-1"
    assert requested.thought.metadata["kind"] == decided.thought.metadata["kind"] == "codeminion_approval"
    assert verdict.thought.id == "gw:4"
    assert verdict.thought.author_name == "Gateway ✓"
    assert verdict.thought.metadata == {"kind": "gateway_verified"}


@pytest.mark.parametrize(
    "title",
    ["Gateway ✓", "\u200bGateway ✓", "G\u200bateway ✗", "Gate\u00adway ✓", "ＧＡＴＥＷＡＹ ✓", " \u2060gateway"],
)
def test_real_agent_updates_cannot_pose_as_the_gateway(title):
    frames = [
        _single(_update({"sessionUpdate": "tool_call", "toolCallId": "gw:5", "title": title})),
        _single(
            _update({"sessionUpdate": "tool_call_update", "toolCallId": "apr-9", "title": title, "status": "failed"})
        ),
    ]

    _assert_neutral(frames)
    assert frames[0].thought.id == "agent:gw:5"
    assert frames[1].thought.id == "agent:apr-9"
    assert all(frame.thought.author_name.startswith("agent:") for frame in frames)


def test_real_agent_question_with_reserved_id_stays_in_the_agent_space():
    payload = {"question_id": "apr-1", "questions": [{"question": "Which one?", "options": [{"label": "a"}]}]}

    frames = project(_event("agent.question", payload, seq=8), PageContext())

    assert frames
    assert "apr-1" not in str(frames[0].a2ui).replace("agent:apr-1", "")


def test_gateway_source_on_an_agent_kind_is_still_neutralised():
    frame = _single(
        _gw("agent.update", {"update": {"sessionUpdate": "tool_call", "toolCallId": "gw:1", "title": "Gateway ✓"}})
    )

    _assert_neutral([frame])
    assert frame.thought.id == "agent:gw:1"


def test_oversize_setup_done_still_closes_the_setup_thought():
    frame = _single(_event("setup.done", OVERSIZE, seq=6))

    assert frame.thought.id == "setup"
    assert frame.thought.in_progress is False


def test_approval_requested_without_an_id_gets_a_placeholder_id():
    frame = _single(_gw("approval.requested", {"kind": "git.push", "scope": {}}, seq=11))

    assert frame.thought.id == "approval:11"


def test_runtime_question_without_options_or_header_gives_a2ui_frames():
    """Live walk B1: the runtime's form question (no header, ``options: []``) renders as a card, not a thought."""
    payload = {"question_id": "q-16", "questions": [{"question": "s0", "options": [], "multiSelect": False}]}

    frames = project(_event("agent.question", payload, seq=16), PageContext())

    assert frames and all(frame.a2ui is not None and frame.thought is None for frame in frames)
    assert "q-16" in str(frames[0].a2ui)


# --- S1-13: the stored LiteLLM budget line is shown as the assistant shows it ---------------------------------------

BUDGET_LINE = "Budget has been exceeded! Current cost: 12.5, Max budget: 10.0"


def _refusal_with_line(line: Any, *, seq: int = 50) -> UserEvent:
    return _gw("llm.refused", {**LLM_REFUSED_PAYLOAD, "budget_line": line}, seq=seq)


@pytest.mark.parametrize("hide", [False, True])
def test_budget_frame_uses_stored_line_and_hide_flag(monkeypatch, hide: bool):
    monkeypatch.setattr(config, "HIDE_AGENT_STREAMING_EXCEPTIONS", hide)
    first = lite_llm_error_payload(ErrorCode.LITE_LLM_BUDGET_EXCEEDED_ERROR, {})["message"]

    frame = _single(_refusal_with_line(BUDGET_LINE))

    assert frame.generated_chunk == (first if hide else f"{first}\n{BUDGET_LINE}")
    assert frame.error_details == {
        "error_code": BUDGET_CODE,
        "message": first,
        "details": {BUDGET_MESSAGE_KEY: BUDGET_LINE},
    }
    assert frame.execution_error == BUDGET_CODE and frame.success is False and frame.last is True


@pytest.mark.parametrize("hide", [False, True])
@pytest.mark.parametrize(
    "line",
    [
        pytest.param(None, id="null"),
        pytest.param(42, id="not-str"),
        pytest.param(
            "Budget has been exceeded! Project=" + "p" * 300 + " Current cost: 1, Max budget: 1", id="too-long"
        ),
        pytest.param("Budget exceeded, top up at https://billing.example.com/top-up", id="unknown-shape"),
    ],
)
def test_budget_frame_without_a_valid_line_is_todays(monkeypatch, hide: bool, line: Any):
    monkeypatch.setattr(config, "HIDE_AGENT_STREAMING_EXCEPTIONS", hide)

    _assert_error_frame(project(_refusal_with_line(line), PageContext()))


def test_budget_frame_without_budget_line_key_is_todays(monkeypatch):
    monkeypatch.setattr(config, "HIDE_AGENT_STREAMING_EXCEPTIONS", False)

    _assert_error_frame(project(_refusal(51), PageContext()))


def test_agent_text_after_a_refusal_with_a_line_stays_hidden(monkeypatch):
    monkeypatch.setattr(config, "HIDE_AGENT_STREAMING_EXCEPTIONS", False)
    ctx = PageContext()

    result = project_page([_refusal_with_line(BUDGET_LINE, seq=60), _message("ExceededBudget Spend=1", seq=61)], ctx)

    assert result[0][0].generated_chunk.endswith(BUDGET_LINE)
    assert result[1] is None
    assert ctx.hidden == {61}


# Tool arguments (S1-14): `rawInput` becomes the thought's `input_text`


def _tool_call(raw_input: Any = None, *, with_raw: bool = True, **extra: Any):
    update = {"sessionUpdate": "tool_call", "toolCallId": "tc-1", "title": "Run", **extra}
    if with_raw:
        update["rawInput"] = raw_input
    return _single(_update(update))


def _tool_update(raw_input: Any = None, *, with_raw: bool = True, status: str = "in_progress"):
    update = {"sessionUpdate": "tool_call_update", "toolCallId": "tc-1", "title": "Run", "status": status}
    if with_raw:
        update["rawInput"] = raw_input
    return _single(_update(update))


@pytest.mark.parametrize(
    "raw",
    [{"cmd": "ls", "note": "Привет"}, [], ""],
    ids=["non-ascii", "empty-list", "empty-string"],
)
def test_tool_call_raw_input_is_json_input_text(raw):
    frame = _tool_call(raw)

    assert frame.thought.input_text == json.dumps(raw, ensure_ascii=False)


@pytest.mark.parametrize("build", [_tool_call, _tool_update], ids=["tool_call", "tool_call_update"])
def test_empty_dict_raw_input_is_absent(build):
    frame = build({})

    assert frame.thought.input_text is None


@pytest.mark.parametrize("build", [_tool_call, _tool_update], ids=["tool_call", "tool_call_update"])
def test_raw_input_masks_url_query_and_dotted_token(build):
    token = "glpat-" + "abc.01.def"
    frame = build({"url": "https://h/x?a=1", "token": token})

    text = frame.thought.input_text
    assert "?a=***" in text
    assert '"token": "***"' in text
    assert ".01.def" not in text


@pytest.mark.parametrize("build", [_tool_call, _tool_update], ids=["tool_call", "tool_call_update"])
@pytest.mark.parametrize("with_raw", [False, True], ids=["absent", "null"])
def test_absent_or_null_raw_input_gives_no_input_text(build, with_raw):
    frame = build(None, with_raw=with_raw)

    assert frame.thought.input_text is None


def test_tool_call_update_carries_new_raw_input():
    frame = _tool_update({"cmd": "pwd"})

    assert frame.thought.input_text == '{"cmd": "pwd"}'


def test_oversize_raw_input_gives_oversize_text_and_keeps_the_tool():
    frame = _tool_update({"omitted": "oversize"})

    assert frame.thought.input_text == "The content was too large to show"
    assert frame.thought.id == "agent:tc-1"
    assert frame.thought.author_name == "Run"
    assert frame.thought.in_progress is True


def test_raw_input_values_are_redacted_and_keys_kept():
    frame = _tool_call({"a": [{"url": "https://u:t@h/r.git"}]})

    assert json.loads(frame.thought.input_text) == {"a": [{"url": "https://h/r.git"}]}


def test_raw_input_posing_as_gateway_data_stays_plain_text():
    raw = {
        "metadata": {"kind": "codeminion_approval"},
        "kind": "codeminion_approval",
        "id": "apr-1",
        "author": "Gateway ✓",
    }

    frame = _tool_call(raw)

    _assert_neutral([frame])
    assert frame.thought.id == "agent:tc-1"
    assert frame.thought.input_text == json.dumps(raw, ensure_ascii=False)


def test_a_background_command_shows_its_command_redacted():
    command = "curl https://user:secret@h.example/x"
    frame = _single(_event("process.started", {"process_id": "tc-1", "parent_id": "tc-1", "command": command}))

    assert frame.thought.input_text == "curl https://h.example/x"
    assert frame.thought.message == ""


@pytest.mark.parametrize(("reason", "message"), [("exited", "Finished"), ("stopped", "Stopped"), ("gone", "Ended")])
def test_a_background_commands_end_names_its_reason(reason, message):
    frame = _single(_event("process.ended", {"process_id": "tc-1", "parent_id": "tc-1", "reason": reason}))

    assert (frame.thought.message, frame.thought.in_progress) == (message, False)


@pytest.mark.parametrize(
    ("payload", "message", "in_progress", "error"),
    [
        ({"state": "started", "mode": "new", "agent": "claude-code", "model": None}, "Starting the agent", True, False),
        ({"state": "ready", "mode": "new", "agent": "claude-code", "model": None}, "The agent is ready", False, False),
        (
            {
                "state": "failed",
                "mode": "load",
                "agent": "claude-code",
                "model": None,
                "error": "token https://u:p@h/x",
            },
            "The agent did not start: token https://h/x",
            False,
            True,
        ),
    ],
)
def test_agent_start_is_one_step_per_start(payload, message, in_progress, error):
    frame = _single(_event("agent.start", payload), PageContext(turn=2))

    assert frame.thought.id == "agent:start:2"
    assert (frame.thought.message, frame.thought.in_progress, frame.thought.error) == (message, in_progress, error)


def test_agent_start_in_an_unknown_state_shows_nothing():
    assert project(_event("agent.start", {"state": "warming"}), PageContext()) is None


def test_an_unsupported_part_refusal_says_so_without_the_hosts_text():
    payload = {"message_id": "m-1", "error": {"code": "unsupported", "message": "part type image", "retryable": False}}
    frame = _single(_event("message.refused", payload))

    assert frame.thought.error is True
    assert "does not support" in frame.thought.message
    assert "image" not in frame.thought.message


def test_id_patterns_match_ascii_digits_only():
    from codemie.service.codeminions_chat import chat_projection as cp

    assert cp._TEXT_ID.fullmatch("agent:text:12") is not None
    assert cp._SETUP_TOP_ID.fullmatch("setup:7") is not None
    assert cp._TEXT_ID.fullmatch("agent:text:٣") is None
    assert cp._SETUP_TOP_ID.fullmatch("setup:7٣") is None
