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

"""Gateway thoughts nest under the agent tool call their exact tag names, only when that tool call is stored at a
lower ordinal than the thought's own event (a decided card: than its request); presentation only."""

from __future__ import annotations

from typing import Any

import pytest

from tests.codemie.codeminions_approval_rows import approval_row
from codemie.chains.base import ThoughtAuthorType
from codemie.core.thread import ThreadedGenerator
from codemie.service.codeminions_chat import chat_projection
from codemie.service.codeminions_chat.chat_projection import (
    PageContext,
    gateway_placement,
    page_ids,
    project_page,
    setup_gateway_candidates,
)
from codemie.service.codeminions_chat.page_context import page_context
from codemie.service.codeminions_chat.user_sessions import UserEvent
from codemie.service.external_agent.frames import thought_frame


def _event(seq: int, kind: str, payload: Any, source: str = "agent") -> UserEvent:
    return UserEvent.model_construct(seq=seq, time="2026-11-24T00:00:00Z", kind=kind, source=source, payload=payload)


def _tool(seq: int, tool_call_id: str, status: str | None = None, **extra: Any) -> UserEvent:
    update: dict[str, Any] = {"sessionUpdate": "tool_call" if status is None else "tool_call_update"}
    update["toolCallId"] = tool_call_id
    if status is not None:
        update["status"] = status
    update.update(extra)
    return _event(seq, "agent.update", {"sessionId": "s-1", "update": update})


def _sub(seq: int, session_update: str, parent: Any, tool_call_id: str | None = None, text: str = "") -> UserEvent:
    """A subagent update: its parent tool call sits only at ``_meta.claudeCode.parentToolUseId``."""
    update: dict[str, Any] = {"sessionUpdate": session_update, "content": {"type": "text", "text": text}}
    if tool_call_id is not None:
        update["toolCallId"] = tool_call_id
    if parent is not None:
        update["_meta"] = {"claudeCode": {"parentToolUseId": parent}}
    return _event(seq, "agent.update", {"sessionId": "s-1", "update": update})


def _tagged(payload: dict[str, Any], tag: Any) -> dict[str, Any]:
    if tag is not None:
        payload["tool_call_id"] = tag
    return payload


def _requested(seq: int, approval_id: str = "apr-1", tag: Any = None) -> UserEvent:
    payload = {"approval_id": approval_id, "kind": "git_push", "scope": {"repo": "grp/app"}}
    return _event(seq, "approval.requested", _tagged(payload, tag), source="gateway")


def _decided(seq: int, approval_id: str = "apr-1", decision: str = "approved") -> UserEvent:
    return _event(seq, "approval.decided", {"approval_id": approval_id, "decision": decision}, source="gateway")


def _gateway_decision(seq: int, tag: Any = None, phase: str = "work") -> UserEvent:
    """A work-time record by default, so only the tool-call rule can place it."""
    payload = {"decision": "allow", "route": "integration", "method": "POST", "url": "https://gitlab/x", "phase": phase}
    return _event(seq, "gateway.decision", _tagged(payload, tag), source="gateway")


def _thought_of(frames):
    assert frames is not None and len(frames) == 1
    return frames[0].thought


def _ctx(**overrides: Any) -> PageContext:
    """Tool calls stored at ordinals 1 (``tc-1``), 3 (``tc-mid``) and 10 (``tc-late``); ``gw:3`` is in the map only
    to prove a reserved id never becomes a parent. ``apr-1`` was requested at 2 tagged ``tc-1``, ``apr-2`` at 2
    tagged ``tc-mid`` (its tool call lands between request and decision)."""
    values: dict[str, Any] = {
        "approvals": {"apr-1": ("git_push", {"repo": "grp/app"}), "apr-2": ("git_push", {"repo": "grp/app"})},
        "tool_calls": {"tc-1": 1, "tc-mid": 3, "tc-late": 10, "gw:3": 1, "apr-1": 1},
        "approval_tags": {"apr-1": ("tc-1", 2), "apr-2": ("tc-mid", 2)},
    }
    values.update(overrides)
    return PageContext(**values)


def _parent(event: UserEvent, ctx: PageContext | None = None) -> str | None:
    [frames] = project_page([event], ctx or _ctx())
    return _thought_of(frames).parent_id


def test_gateway_thought_nests_only_under_an_earlier_tool_call():
    assert _parent(_requested(2, tag="tc-1")) == "agent:tc-1"
    assert _parent(_gateway_decision(4, tag="tc-1")) == "agent:tc-1"
    assert _parent(_gateway_decision(4, tag="tc-mid")) == "agent:tc-mid"
    assert _parent(_requested(5, tag="tc-late")) is None  # the tool call is stored later
    assert _parent(_gateway_decision(9, tag="tc-late")) is None
    assert _parent(_decided(5, "apr-1")) == "agent:tc-1"
    assert _parent(_decided(5, "apr-2")) is None  # tool call at 3 lands between request 2 and decision 5
    assert _parent(_decided(5, "apr-9")) is None  # no row


@pytest.mark.parametrize(
    "tag",
    ["tc-foreign", "gw:3", "apr-1", None, "", 5, {"id": "tc-1"}, "tc 1", "t" * 129],
    ids=["foreign", "gw", "apr", "missing", "empty", "int", "dict", "space", "too-long"],
)
def test_a_tag_that_is_not_a_valid_earlier_tool_call_gives_no_parent(tag):
    approval_tags = {"apr-1": (tag if isinstance(tag, str) or tag is None else None, 2)}

    assert _parent(_requested(2, tag=tag)) is None
    assert _parent(_gateway_decision(4, tag=tag)) is None
    assert _parent(_decided(5, "apr-1"), _ctx(approval_tags=approval_tags)) is None


def test_a_decided_card_without_a_request_ordinal_stays_top_level():
    assert _parent(_decided(5, "apr-1"), _ctx(approval_tags={"apr-1": ("tc-1", None)})) is None


def test_gateway_placement_tells_a_later_tool_call_from_a_missing_one():
    ctx = _ctx()

    assert gateway_placement(_requested(2, tag="tc-1"), ctx) == ("agent:tc-1", "tc-1", 1)
    assert gateway_placement(_requested(5, tag="tc-late"), ctx) == (None, "tc-late", 10)
    assert gateway_placement(_gateway_decision(5, tag="tc-none"), ctx) == (None, "tc-none", None)
    assert gateway_placement(_decided(5, "apr-2"), ctx) == (None, "tc-mid", 3)
    assert gateway_placement(_gateway_decision(5), ctx) == (None, None, None)
    assert gateway_placement(_tool(5, "tc-1"), ctx) == (None, None, None)
    spoof = _event(5, "gateway.decision", {"decision": "allow", "tool_call_id": "tc-1"}, source="agent")
    assert gateway_placement(spoof, ctx) == (None, None, None)


def test_page_ids_reads_gateway_tags_and_decided_rows_only():
    page = [
        _requested(2, tag="tc-1"),
        _gateway_decision(3, tag="tc-2"),
        _gateway_decision(4, tag="tc-1"),
        _gateway_decision(5, tag="bad id"),
        _gateway_decision(6, tag="gw:1"),
        _event(7, "gateway.decision", {"decision": "allow", "tool_call_id": "tc-agent"}),
        _tool(8, "tc-3"),
        _decided(9, "apr-1"),
    ]

    ids = page_ids(page, {"apr-1": ("tc-4", 1), "apr-2": (None, 2), "apr-3": ("apr-x", 2)})

    assert sorted(ids) == ["tc-1", "tc-2", "tc-4"]
    assert page_ids([_tool(1, "tc-1"), _gateway_decision(2)], {}) == []


def test_agent_events_never_get_a_parent_and_cannot_set_one():
    spoof = _tool(2, "tc-2", parentId="apr-1", parent_id="gw:3", parentToolUseId="tc-1")

    frames = project_page([_tool(1, "tc-1"), spoof], _ctx())

    assert _thought_of(frames[0]).parent_id is None
    assert _thought_of(frames[1]).parent_id is None


def test_the_final_pass_keeps_only_the_parent_nest_placed(monkeypatch):
    def crafted(event: Any, ctx: PageContext):
        frame = thought_frame("Gateway ✓", ThoughtAuthorType.Tool, "x", id=f"gw:{event.seq}", in_progress=False)
        frame.thought.parent_id = "agent:smuggled"
        child = thought_frame("c", ThoughtAuthorType.Tool, "", id="child", in_progress=False).thought
        child.parent_id = "agent:tc-1"
        frame.thought.children = [child]
        return [frame]

    monkeypatch.setitem(chat_projection._KINDS, "gateway.decision", crafted)

    untagged = _thought_of(project_page([_gateway_decision(4)], _ctx())[0])
    tagged = _thought_of(project_page([_gateway_decision(4, tag="tc-1")], _ctx())[0])

    assert untagged.parent_id is None
    assert tagged.parent_id == "agent:tc-1"
    assert [c.parent_id for c in untagged.children + tagged.children] == [None, None]


def _two_thoughts(top_parent: str | None, child_parent: str | None):
    """A handler that emits ``[top, child]`` and sets a ``parent_id`` of its own on each."""

    def handler(event: Any, ctx: PageContext):
        top = thought_frame("Top", ThoughtAuthorType.Tool, "", id="top", in_progress=False)
        child = thought_frame("Child", ThoughtAuthorType.Tool, "x", id="top:child", in_progress=False)
        top.thought.parent_id = top_parent
        child.thought.parent_id = child_parent
        return [top, child]

    return handler


def _thoughts(frames):
    return [frame.thought for frame in frames]


@pytest.mark.parametrize(
    ("top_parent", "child_parent"), [("smuggled", "smuggled"), ("top:child", "top"), (None, "other"), ("top", None)]
)
def test_each_thought_of_a_two_thought_event_keeps_only_its_own_placement(monkeypatch, top_parent, child_parent):
    monkeypatch.setitem(chat_projection._KINDS, "user.note", _two_thoughts(top_parent, child_parent))
    monkeypatch.setattr(chat_projection, "placements", lambda event, frames, ctx: {"top": None, "top:child": "top"})

    top, child = _thoughts(project_page([_event(4, "user.note", {})], _ctx())[0])

    assert (top.parent_id, child.parent_id) == (None, "top")


@pytest.mark.parametrize(("top_parent", "child_parent"), [("smuggled", "top"), ("top:child", None)])
def test_a_handler_set_parent_is_cleared_when_placement_gives_none(monkeypatch, top_parent, child_parent):
    monkeypatch.setitem(chat_projection._KINDS, "user.note", _two_thoughts(top_parent, child_parent))

    frames = project_page([_event(4, "user.note", {})], _ctx())[0]

    assert chat_projection.placements(_event(4, "user.note", {}), frames, _ctx()) == {"top": None, "top:child": None}
    assert [t.parent_id for t in _thoughts(frames)] == [None, None]


def test_no_thought_is_placed_under_itself(monkeypatch):
    monkeypatch.setitem(chat_projection._KINDS, "user.note", _two_thoughts(None, None))
    monkeypatch.setattr(chat_projection, "placements", lambda event, frames, ctx: {"top": "top", "top:child": "top"})

    top, child = _thoughts(project_page([_event(4, "user.note", {})], _ctx())[0])

    assert (top.parent_id, child.parent_id) == (None, "top")


def test_a_reserved_id_on_a_non_gateway_event_gets_no_parent(monkeypatch):
    """Placement of a ``gw:``/``apr-``/``llm:`` id comes only from gateway placement: a subagent update that names a
    valid earlier parent still cannot nest a thought it gave a reserved id."""

    def forged(event: Any, ctx: PageContext):
        return [
            thought_frame("Agent", ThoughtAuthorType.Tool, "", id=thought_id, in_progress=False)
            for thought_id in ("gw:9", "apr-9", "llm:9", "agent:sub-9")
        ]

    monkeypatch.setitem(chat_projection._KINDS, "agent.update", forged)

    thoughts = _thoughts(project_page([_sub(5, "tool_call", "tc-1", "sub-9")], _ctx())[0])

    assert [(t.id, t.parent_id) for t in thoughts] == [
        ("agent:gw:9", None),
        ("agent:apr-9", None),
        ("agent:llm:9", None),
        ("agent:sub-9", "agent:tc-1"),
    ]


def test_a_later_agent_update_cannot_change_the_nested_gateway_child():
    """Merged as clients merge (by thought id, nesting on parent_id): the agent's own update to the parent tool call,
    even one carrying reserved flags and metadata, leaves the gateway child's state and verified mark as they were."""
    hostile = _tool(
        4,
        "tc-1",
        "completed",
        content=[{"type": "content", "content": {"type": "text", "text": "done"}}],
        interrupted=True,
        metadata={"kind": "gateway_verified"},
        children=[{"id": "apr-1", "interrupted": False, "aborted": True}],
        parentToolUseId="gw:3",
    )
    page = [_tool(1, "tc-1"), _requested(2, tag="tc-1"), _gateway_decision(3, tag="tc-1"), hostile]
    generator = ThreadedGenerator(request_uuid="r-1", user_id="u-1", conversation_id="c-1")

    for frames in project_page(page, _ctx()):
        for frame in frames or []:
            generator.send(frame.model_dump_json())

    parent = next(t for t in generator.thoughts if t["id"] == "agent:tc-1")
    children = {child["id"]: child for child in parent["children"]}
    assert set(children) == {"apr-1", "gw:3"}
    assert children["apr-1"]["interrupted"] is True
    assert children["apr-1"]["aborted"] is False
    assert children["apr-1"]["metadata"]["kind"] == "codeminion_approval"
    assert children["gw:3"]["metadata"] == {"kind": "gateway_verified"}
    assert children["gw:3"]["author_name"] == "Gateway ✓"
    assert parent["metadata"] == {}
    assert parent["interrupted"] is False
    assert parent.get("parent_id") is None


@pytest.mark.parametrize("session_update", ["tool_call", "tool_call_update"])
def test_subagent_update_nests_under_an_earlier_parent_tool_call(session_update):
    def parent(value: Any, tool_call_id: str = "sub-1") -> str | None:
        return _parent(_sub(5, session_update, value, tool_call_id))

    assert parent("tc-1") == "agent:tc-1"
    assert parent("tc-mid") == "agent:tc-mid"
    assert parent(None) is None  # missing
    assert parent("tc-foreign") is None  # not stored in this session
    assert parent("tc-late") is None  # stored at a later ordinal
    assert parent(5) is None
    assert parent({"id": "tc-1"}) is None
    assert parent("gw:3") is None
    assert parent("apr-1") is None
    assert parent("t" * 129) is None
    assert parent("tc-1", tool_call_id="tc-1") is None  # itself
    wrong_path = _tool(5, "sub-1", parentToolUseId="tc-1", _meta={"parentToolUseId": "tc-1"})
    assert _parent(wrong_path) is None


def test_page_ids_also_reads_subagent_parents():
    page = [
        _sub(1, "tool_call", "tc-1", "sub-1"),
        _sub(2, "agent_message_chunk", "tc-2"),
        _sub(3, "tool_call", "gw:1", "sub-2"),
        _sub(4, "tool_call", 7, "sub-3"),
        _tool(5, "sub-4", parentToolUseId="tc-3"),
        _event(6, "approval.requested", {"update": {"_meta": {"claudeCode": {"parentToolUseId": "tc-4"}}}}),
    ]

    assert sorted(page_ids(page, {})) == ["tc-1", "tc-2"]


def test_subagent_text_becomes_parent_keyed_thoughts():
    ctx = _ctx(turn=2)
    message, thinking, top_message, top_thinking = project_page(
        [
            _sub(5, "agent_message_chunk", "tc-1", text="hello"),
            _sub(6, "agent_thought_chunk", "tc-1", text="hmm"),
            _sub(7, "agent_message_chunk", "tc-late", text="answer"),
            _sub(8, "agent_thought_chunk", None, text="plain"),
        ],
        ctx,
    )

    assert not message[0].generated_chunk
    assert (_thought_of(message).id, _thought_of(message).parent_id) == ("agent:tc-1:text:5", "agent:tc-1")
    assert _thought_of(message).message == "hello"
    assert (_thought_of(thinking).id, _thought_of(thinking).parent_id) == ("agent:tc-1:thinking", "agent:tc-1")
    assert _thought_of(thinking).message == "hmm"
    # a chunk whose parent is not a stored earlier tool call is the main agent's text run, still a thought
    assert not top_message[0].generated_chunk
    assert (_thought_of(top_message).id, _thought_of(top_message).parent_id) == ("agent:text:7", None)
    assert _thought_of(top_message).message == "answer"
    assert (_thought_of(top_thinking).id, _thought_of(top_thinking).parent_id) == ("agent:thinking:2", None)


class _Events:
    """A stored session: ordinals are the rows' seqs; the reads behave like the repository's."""

    def __init__(self, rows: list[UserEvent]) -> None:
        self.rows = rows
        self.asked: list[list[str]] = []

    def count_kinds_before(self, session_id: str, before_ordinal: int, kinds: tuple[str, ...]) -> dict[str, int]:
        seen = [row.kind for row in self.rows if row.seq < before_ordinal]
        return {kind: seen.count(kind) for kind in kinds}

    def gateway_refusal_in_turn(self, session_id, reason, before_ordinal=None, since=None, *, db=None) -> bool:
        return False

    def tool_call_ordinals(self, session_id: str, tool_call_ids: list[str]) -> dict[str, int]:
        self.asked.append(list(tool_call_ids))
        found: dict[str, int] = {}
        for row in self.rows:
            update = row.payload.get("update") if row.kind == "agent.update" else None
            if isinstance(update, dict) and update.get("sessionUpdate") == "tool_call":
                tool_call_id = update.get("toolCallId")
                if tool_call_id in tool_call_ids:
                    found[tool_call_id] = min(found.get(tool_call_id, row.seq), row.seq)
        return found


class _Approvals:
    def __init__(self, rows: list[UserEvent]) -> None:
        self.requests = {
            row.payload["approval_id"]: (row.payload.get("tool_call_id"), row.seq)
            for row in rows
            if row.kind == "approval.requested" and row.source == "gateway"
        }

    def by_ids(self, session_id: str, approval_ids: list[str]) -> dict[str, object]:
        return {
            i: approval_row(
                kind="git_push",
                scope={"repo": "grp/app"},
                tool_call_id=self.requests[i][0],
                requested_ordinal=self.requests[i][1],
            )
            for i in approval_ids
            if i in self.requests
        }


_STORED = [
    _tool(1, "tc-1"),
    _requested(2, "apr-1", tag="tc-1"),
    _tool(3, "tc-2"),
    _gateway_decision(4, tag="tc-2"),
    _tool(5, "tc-1", "completed"),
    _decided(6, "apr-1"),
    _requested(7, "apr-2", tag="tc-9"),
    _tool(8, "tc-9"),
    _decided(9, "apr-2"),
    _gateway_decision(10, tag="tc-9"),
    _sub(11, "tool_call", "tc-2", "sub-1"),
    _sub(12, "tool_call", "tc-13", "sub-2"),
    _tool(13, "tc-13"),
]
_EXPECTED = {
    2: "agent:tc-1",
    4: "agent:tc-2",
    6: "agent:tc-1",
    7: None,
    9: None,
    10: "agent:tc-9",
    11: "agent:tc-2",
    12: None,
}


def _parents(pages: list[list[UserEvent]]) -> dict[int, str | None]:
    events, approvals = _Events(_STORED), _Approvals(_STORED)
    found: dict[int, str | None] = {}
    for page in pages:
        ctx = page_context(events, approvals, "s-1", page[0].seq, page, aliases=lambda setting_ids: {})
        for event, frames in zip(page, project_page(page, ctx), strict=True):
            if event.source == "gateway" or "_meta" in event.payload.get("update", {}):
                found[event.seq] = _thought_of(frames).parent_id
    return found


@pytest.mark.parametrize("cut", range(1, len(_STORED)))
def test_a_reload_from_zero_and_a_resume_give_equal_parents(cut):
    reload = _parents([_STORED])
    resume = _parents([_STORED[:cut], _STORED[cut:]])

    assert reload == _EXPECTED
    assert resume == _EXPECTED


# Setup-time gateway records: under their clone step (AC9-AC11)

_MISSING = object()
_REPOS = [("app", "https://github.com/org/app"), ("lib", "https://github.com/org/lib")]


def _setup_record(seq: int, url: str, phase: Any = "setup", tag: Any = None) -> UserEvent:
    payload: dict[str, Any] = {"decision": "allow", "route": "integration", "method": "GET", "url": url}
    if phase is not _MISSING:
        payload["phase"] = phase
    return _event(seq, "gateway.decision", _tagged(payload, tag), source="gateway")


def _setup_ctx(repositories=_REPOS, **overrides: Any) -> PageContext:
    return _ctx(repositories=list(repositories), **overrides)


@pytest.mark.parametrize("path", ["/info/refs?service=***", "/git-upload-pack"], ids=["info-refs", "upload-pack"])
@pytest.mark.parametrize("phase", ["setup", _MISSING], ids=["setup", "phase-less"])
def test_a_setup_time_record_goes_under_its_clone_step(path, phase):
    record = _setup_record(4, f"https://github.com/org/app{path}", phase)

    assert _parent(record, _setup_ctx()) == "setup:clone:app"


@pytest.mark.parametrize(
    "configured",
    [
        "https://github.com:443/org/app",
        "https://GitHub.COM/org/app",
        "https://github.com/org/app/",
        "HTTPS://github.com/org/app",
    ],
    ids=["port-443", "upper-host", "trailing-slash", "upper-scheme"],
)
def test_the_configured_url_is_normalised_to_the_gateway_origin_form(configured):
    record = _setup_record(4, "https://github.com/org/app/git-upload-pack")

    assert _parent(record, _setup_ctx([("app", configured)])) == "setup:clone:app"


def test_the_record_url_host_case_does_not_matter():
    record = _setup_record(4, "HTTPS://GITHUB.com/org/app/git-upload-pack")

    assert _parent(record, _setup_ctx()) == "setup:clone:app"


def test_a_non_default_port_must_match():
    record = _setup_record(4, "https://github.com/org/app/git-upload-pack")

    assert _parent(record, _setup_ctx([("app", "https://github.com:8443/org/app")])) == "setup"
    on_port = _setup_record(5, "https://github.com:8443/org/app/git-upload-pack")
    assert _parent(on_port, _setup_ctx([("app", "https://github.com:8443/org/app")])) == "setup:clone:app"


def test_the_longest_configured_match_wins():
    repositories = [("org", "https://github.com/org"), ("app", "https://github.com/org/app")]
    record = _setup_record(4, "https://github.com/org/app/info/refs?service=***")

    assert _parent(record, _setup_ctx(repositories)) == "setup:clone:app"


def test_a_prefix_match_needs_a_path_boundary():
    record = _setup_record(4, "https://github.com/org/application/git-upload-pack")

    assert _parent(record, _setup_ctx()) == "setup"


@pytest.mark.parametrize(
    "repositories",
    [[], _REPOS, [("app", "https://github.com/org/x"), ("twin", "https://github.com/org/x")]],
    ids=["none-configured", "no-match", "tie"],
)
def test_an_unmatched_or_ambiguous_setup_record_goes_under_the_top(repositories):
    record = _setup_record(4, "https://github.com/org/x/git-upload-pack")

    assert _parent(record, _setup_ctx(repositories)) == "setup"


def test_a_later_run_uses_its_own_top():
    matched = _setup_record(4, "https://github.com/org/app/git-upload-pack")
    unmatched = _setup_record(5, "https://example.com/other")

    assert _parent(matched, _setup_ctx(setups=1)) == "setup:1:clone:app"
    assert _parent(unmatched, _setup_ctx(setups=2)) == "setup:2"


def test_the_clone_id_uses_the_setup_child_id_rule():
    record = _setup_record(4, "https://github.com/org/app/git-upload-pack")

    parent = _parent(record, _setup_ctx([("my app", "https://github.com/org/app")]))

    assert parent == chat_projection.setup_child_id("setup", "clone", "my app")
    assert parent.startswith("setup:clone:h-")


@pytest.mark.parametrize(
    ("phase", "setups"),
    [("work", 0), ("work", 1), (_MISSING, 1), ("other", 0)],
    ids=["work", "work-later", "phase-less-later", "unknown"],
)
def test_a_record_outside_setup_time_stays_top_level(phase, setups):
    record = _setup_record(4, "https://github.com/org/app/git-upload-pack", phase)

    assert _parent(record, _setup_ctx(setups=setups)) is None


@pytest.mark.parametrize("phase", ["setup", "work", _MISSING], ids=["setup", "work", "phase-less"])
def test_a_record_with_a_tool_call_stays_under_it_whatever_its_phase(phase):
    record = _setup_record(4, "https://github.com/org/app/git-upload-pack", phase, tag="tc-1")

    assert _parent(record, _setup_ctx()) == "agent:tc-1"


def test_a_setup_record_without_its_tool_call_falls_to_the_setup_rule():
    record = _setup_record(4, "https://github.com/org/app/git-upload-pack", tag="tc-none")

    assert gateway_placement(record, _setup_ctx()) == ("setup:clone:app", "tc-none", None)


def test_only_gateway_decisions_use_the_setup_rule():
    spoof = _event(4, "gateway.decision", {"phase": "setup", "url": "https://github.com/org/app/git-upload-pack"})

    assert gateway_placement(spoof, _setup_ctx()) == (None, None, None)
    assert _parent(_requested(4), _setup_ctx()) is None


def test_a_record_before_its_clone_started_still_names_the_clone_step():
    started = _event(5, "setup.phase", {"phase": "clone", "name": "app", "state": "started"}, source="host")
    page = [_setup_record(4, "https://github.com/org/app/info/refs?service=***", _MISSING), started]

    record_frames, started_frames = project_page(page, _setup_ctx())

    assert _thought_of(record_frames).parent_id == "setup:clone:app"
    assert started_frames[1].thought.id == "setup:clone:app"
    assert all(frame.thought.id != "setup" for frame in record_frames)


def test_setup_gateway_candidates_needs_a_possibly_setup_time_decision():
    url = "https://github.com/org/app/git-upload-pack"

    assert setup_gateway_candidates([_setup_record(1, url)], setups=1)
    assert setup_gateway_candidates([_setup_record(1, url, _MISSING)], setups=0)
    assert not setup_gateway_candidates([_setup_record(1, url, _MISSING)], setups=1)
    assert not setup_gateway_candidates([_setup_record(1, url, "work")], setups=0)
    assert not setup_gateway_candidates([_tool(1, "tc-1"), _requested(2)], setups=0)
    spoof = _event(3, "gateway.decision", {"phase": "setup", "url": url})
    assert not setup_gateway_candidates([spoof], setups=0)


# --- contract 257a937: parent_id, gateway.summary, background commands ----------------------------------------------


def test_a_gateway_event_nests_by_parent_id_and_an_older_row_by_tool_call_id():
    new = {"decision": "allow", "route": "i", "method": "GET", "url": "https://h/x", "phase": "work"}
    assert _parent(_event(4, "gateway.decision", {**new, "parent_id": "tc-1"}, source="gateway")) == "agent:tc-1"
    assert _parent(_event(4, "gateway.decision", {**new, "tool_call_id": "tc-1"}, source="gateway")) == "agent:tc-1"
    # parent_id is the key from 257a937 on: an explicit null wins over a stale old key
    both = {**new, "parent_id": None, "tool_call_id": "tc-1"}
    assert _parent(_event(4, "gateway.decision", both, source="gateway")) is None
    assert page_ids(
        [_event(4, "approval.requested", {"approval_id": "apr-3", "parent_id": "tc-9"}, "gateway")], {}
    ) == ["tc-9"]


def _summary(seq: int, parent: Any, source: str = "gateway") -> UserEvent:
    payload = {"parent_id": parent, "host": "registry.npmjs.org", "requests": 3, "allowed": 2, "denied": 1}
    return _event(seq, "gateway.summary", payload, source=source)


def test_a_gateway_summary_is_one_compact_step_under_its_tool_call():
    [frames] = project_page([_summary(4, "tc-1")], _ctx())
    [frame] = frames
    thought = frame.thought

    assert (thought.id, thought.parent_id, thought.author_name) == ("gw:sum:4", "agent:tc-1", "Gateway")
    assert thought.message == "`registry.npmjs.org`: 3 requests, 2 allowed, 1 denied"
    assert thought.in_progress is False
    assert thought.metadata == {
        "kind": "gateway_summary",
        "host": "registry.npmjs.org",
        "requests": 3,
        "allowed": 2,
        "denied": 1,
    }
    assert _parent(_summary(4, None)) is None  # the turn's untagged calls: top level
    assert _parent(_summary(4, "tc-late")) is None


def test_a_gateway_summary_from_the_agent_is_a_plain_thought():
    thought = _thought_of(project_page([_summary(4, "tc-1", source="agent")], _ctx())[0])

    assert thought.id.startswith("agent:") and thought.metadata == {}
    assert thought.parent_id is None


def test_a_background_command_is_a_step_under_its_tool_call_opened_and_closed():
    started = _event(
        4,
        "background.task.started",
        {
            "task_id": "task-1",
            "task_kind": "command",
            "tool_call_id": "tc-child",
            "parent_tool_call_id": "tc-1",
            "ancestor_tool_call_ids": ["tc-1"],
            "label": "npm run dev",
        },
    )
    ended = _event(
        6,
        "background.task.ended",
        {
            "task_id": "task-1",
            "task_kind": "command",
            "tool_call_id": "tc-child",
            "parent_tool_call_id": "tc-1",
            "ancestor_tool_call_ids": ["tc-1"],
            "outcome": "completed",
        },
    )
    open_, closed = (_thought_of(frames) for frames in project_page([started, ended], _ctx()))

    assert (open_.id, open_.parent_id, open_.in_progress) == ("agent:bg:task-1", "agent:tc-1", True)
    assert open_.author_name == "npm run dev"
    assert (closed.id, closed.parent_id, closed.in_progress, closed.message) == (
        "agent:bg:task-1",
        "agent:tc-1",
        False,
        "Completed",
    )
    assert page_ids([started], {}) == ["tc-child", "tc-1"]
