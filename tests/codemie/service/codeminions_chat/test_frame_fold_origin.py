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

"""The stored turn equals what the client merge builds from the same frames: each thought carries the origin of the
frame that made it, a gateway thought is protected from other origins, and the saved list nests by ``parent_id``.
The cases are ``origin_cases`` of ``fixtures/live_page_frames.json``, shared with the client."""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any

import pytest

from codemie.chains.base import StreamedGenerationResult, Thought
from codemie.service.codeminions_chat.chat_projection import PageContext, project_page
from codemie.service.codeminions_chat.frame_fold import fold_origin_frames, nest_thoughts
from codemie.service.codeminions_chat.page_context import page_context
from codemie.service.codeminions_chat.user_sessions import UserEvent
from tests.codemie.service.codeminions_chat.test_frame_fold import _StoredEvents

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "live_page_frames.json").read_text())
CASES = {case["name"]: case for case in FIXTURE["origin_cases"]}


def _items(case: dict[str, Any]) -> list[tuple[StreamedGenerationResult, str]]:
    return [(StreamedGenerationResult.model_validate(item["frame"]), item["origin"]) for item in case["frames"]]


def _stored_tree(case: dict[str, Any]) -> list[dict[str, Any]]:
    _, thoughts, _ = fold_origin_frames(_items(case))
    return [thought.model_dump() for thought in nest_thoughts([Thought.model_validate(t) for t in thoughts])]


def _assert_tree(got: list[dict[str, Any]], want: list[dict[str, Any]]) -> None:
    assert [thought["id"] for thought in got] == [thought["id"] for thought in want]
    for have, expected in zip(got, want, strict=True):
        assert {key: have[key] for key in expected if key != "children"} == {
            key: value for key, value in expected.items() if key != "children"
        }
        _assert_tree(have["children"], expected["children"])


@pytest.mark.parametrize("name", [name for name, case in CASES.items() if "frames" in case])
def test_the_stored_tree_is_what_the_client_merge_builds(name):
    _assert_tree(_stored_tree(CASES[name]), CASES[name]["expected"])


def _stored(case: dict[str, Any]) -> list[UserEvent]:
    return [
        UserEvent.model_construct(
            time="2026-11-25T00:00:00Z", **{k: e[k] for k in ("seq", "kind", "source", "payload")}
        )
        for e in case["events"]
    ]


def _projected_tree(case: dict[str, Any], events: list[UserEvent] | None = None) -> list[dict[str, Any]]:
    events = events or _stored(case)
    ctx = PageContext(repositories=[(r["name"], r["url"]) for r in case["repositories"]])
    items = [(f, e.source) for e, frames in zip(events, project_page(events, ctx), strict=True) for f in frames or []]
    _, thoughts, _ = fold_origin_frames(items)
    return [thought.model_dump() for thought in nest_thoughts([Thought.model_validate(t) for t in thoughts])]


@pytest.mark.parametrize("name", [name for name, case in CASES.items() if "events" in case])
def test_the_stored_events_project_and_fold_to_the_expected_tree(name):
    _assert_tree(_projected_tree(CASES[name]), CASES[name]["expected"])


@pytest.mark.parametrize("name", [name for name, case in CASES.items() if "events" in case and "frames" in case])
def test_case_frames_are_what_the_projection_gives_for_its_events(name):
    case = CASES[name]
    events = _stored(case)
    ctx = PageContext(repositories=[(r["name"], r["url"]) for r in case["repositories"]])

    projected = [
        (f, e.source) for e, frames in zip(events, project_page(events, ctx), strict=True) for f in frames or []
    ]

    assert len(projected) == len(case["frames"])
    for (frame, origin), want in zip(projected, case["frames"], strict=True):
        assert origin == want["origin"]
        dumped = frame.model_dump()["thought"]
        assert {key: dumped[key] for key in want["frame"]["thought"]} == want["frame"]["thought"]


class _Approvals:
    def by_ids(self, session_id: str, approval_ids: list[str]) -> dict[str, Any]:
        return {}


def _paged_tree(case: dict[str, Any], cuts: tuple[int, ...]) -> list[dict[str, Any]]:
    """The case's events projected page by page through ``page_context`` (each page asks the store which step it
    begins inside), cut before each index in ``cuts``."""
    events = _stored(case)
    store = _StoredEvents(events)
    bounds = [0, *cuts, len(events)]
    items = []
    for start, end in itertools.pairwise(bounds):
        page = events[start:end]
        ctx = page_context(
            store, _Approvals(), "s-1", page[0].seq, page, aliases=lambda ids: {}, repositories=lambda: []
        )
        items += [(f, e.source) for e, frames in zip(page, project_page(page, ctx), strict=True) for f in frames or []]
    _, thoughts, _ = fold_origin_frames(items)
    return [thought.model_dump() for thought in nest_thoughts([Thought.model_validate(t) for t in thoughts])]


def _all_cuts(count: int) -> list[tuple[int, ...]]:
    return [(cut,) for cut in range(1, count)] + [tuple(range(1, count))]


@pytest.mark.parametrize("cuts", _all_cuts(len(CASES["setup_plugin_records"]["events"])))
def test_a_setup_run_cut_at_any_page_boundary_nests_its_records_the_same(cuts):
    case = CASES["setup_plugin_records"]

    _assert_tree(_paged_tree(case, cuts), case["expected"])


def test_a_record_after_its_step_closed_goes_to_the_run_top():
    case = CASES["setup_plugin_records"]
    events = _stored(case)
    late = UserEvent.model_construct(
        time="t", seq=20, kind="gateway.decision", source="gateway", payload={**events[1].payload, "phase": "setup"}
    )

    tree = _projected_tree(case, [*events, late])

    [top] = tree
    assert [child.get("id") for child in top["children"]][-1] == "gw:20"
    assert top["children"][-1]["parent_id"] == "setup"


def test_an_agent_phase_record_nests_under_its_tool_call_at_any_depth():
    """gateway record under the tool call of a subagent under the tool call that started it."""
    from tests.codemie.service.codeminions_chat.test_chat_projection_nesting import (
        _ctx,
        _gateway_decision,
        _sub,
        _tool,
    )

    events = [
        _tool(1, "tc-1"),
        _sub(2, "tool_call", "tc-1", tool_call_id="tc-2"),
        _tool(3, "tc-3"),
        _gateway_decision(4, tag="tc-2"),
        _gateway_decision(5, tag="tc-3"),
    ]
    ctx = _ctx(tool_calls={"tc-1": 1, "tc-2": 2, "tc-3": 3})
    items = [(f, e.source) for e, frames in zip(events, project_page(events, ctx), strict=True) for f in frames or []]

    _, thoughts, _ = fold_origin_frames(items)
    tree = nest_thoughts([Thought.model_validate(t) for t in thoughts])

    [first, second] = tree
    assert (first.id, [c.id for c in first.children]) == ("agent:tc-1", ["agent:tc-2"])
    assert [c.id for c in first.children[0].children] == ["gw:4"]
    assert (second.id, [c.id for c in second.children]) == ("agent:tc-3", ["gw:5"])


def test_a_frame_without_an_origin_leaves_the_thought_without_a_source():
    frame = StreamedGenerationResult.model_validate({"thought": {"id": "agent:a", "message": "x"}})

    _, thoughts, _ = fold_origin_frames([(frame, None)])

    assert thoughts[0]["source"] is None


def test_a_parent_the_saved_list_does_not_hold_is_top_level_when_nested():
    orphan = Thought(id="agent:o", parent_id="agent:gone", message="x")

    [top] = nest_thoughts([orphan])

    assert (top.id, top.parent_id, top.children) == ("agent:o", None, [])


def test_public_host_records_of_the_script_step_nest_under_it():
    """A fast-lane request (npm registry) in the setup phase arrives untagged: the open script step is its parent."""

    def event(seq: int, kind: str, payload: dict[str, Any], source: str) -> UserEvent:
        return UserEvent.model_construct(time="t", seq=seq, kind=kind, source=source, payload=payload)

    def npm(seq: int) -> UserEvent:
        payload = {
            "decision": "allow",
            "phase": "setup",
            "route": "public",
            "method": "GET",
            "url": f"https://registry.npmjs.org/pkg{seq}",
            "parent_id": None,
        }
        return event(seq, "gateway.decision", payload, "gateway")

    events = [
        event(1, "setup.phase", {"phase": "script", "state": "started"}, "host"),
        npm(2),
        npm(3),
        event(4, "setup.phase", {"phase": "script", "state": "done"}, "host"),
    ]
    ctx = PageContext(repositories=[])
    items = [(f, e.source) for e, frames in zip(events, project_page(events, ctx), strict=True) for f in frames or []]
    _, thoughts, _ = fold_origin_frames(items)
    [top] = nest_thoughts([Thought.model_validate(t) for t in thoughts])

    [script] = top.children
    assert script.id == "setup:script"
    assert [child.id for child in script.children] == ["gw:2", "gw:3"]
    assert {child.source for child in script.children} == {"gateway"}
