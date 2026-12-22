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

"""Frame fold against the recorded live-page fixture shared with the client merge rule.

Answer-field finding: the technical analysis said chunk frames carry text in `generated`. They do not:
`frames.answer_chunk` sets `generated_chunk` (and `generated` stays None); `generated` appears only on the single
`final_frame`, and the CodeMinion `agent.turn_end` projection leaves it None. The fold reads `generated_chunk`
only, so a final frame holding the full answer cannot double it.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any

import pytest

from codemie.chains.base import StreamedGenerationResult
from codemie.service.codeminions_chat.chat_projection import PageContext, project, project_page
from codemie.service.codeminions_chat.frame_fold import fold_frames, turn_answer
from codemie.service.codeminions_chat.page_context import page_context
from codemie.service.codeminions_chat.user_sessions import UserEvent

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "live_page_frames.json").read_text())


def _frames() -> list[StreamedGenerationResult]:
    return [StreamedGenerationResult.model_validate(frame) for frame in FIXTURE["frames"]]


def test_fold_matches_client_rule_fixture():
    expected = FIXTURE["expected"]

    answer, thoughts, envelopes = fold_frames(_frames())

    assert answer == expected["answer"]
    assert [t["id"] for t in thoughts] == [e["id"] for e in expected["thoughts"]]
    for got, want in zip(thoughts, expected["thoughts"], strict=True):
        assert {key: got[key] for key in want} == want
    assert all(isinstance(t, dict) for t in thoughts)
    assert envelopes == expected["a2ui_envelopes"]


def test_final_frame_generated_is_not_added_to_the_chunks():
    frames = [
        StreamedGenerationResult(generated_chunk="Hi", last=False),
        StreamedGenerationResult(generated="Hi", generated_chunk="", last=True),
    ]

    answer, thoughts, envelopes = fold_frames(frames)

    assert (answer, thoughts, envelopes) == ("Hi", [], [])


def _thought(thought_id: str, parent_id: str | None) -> StreamedGenerationResult:
    return StreamedGenerationResult.model_validate(
        {
            "thought": {
                "id": thought_id,
                "author_name": "Agent",
                "author_type": "Tool",
                "message": "",
                "in_progress": True,
                "parent_id": parent_id,
            }
        }
    )


def test_fold_breaks_a_parent_cycle_from_first_frames():
    # A and B were stored in an earlier turn; in this turn each first frame names the other as parent.
    frames = [
        _thought("agent:A", "agent:B"),
        _thought("agent:B", "agent:A"),
        _thought("agent:C", "agent:A"),
        _thought("agent:S", "agent:S"),
    ]

    _, thoughts, _ = fold_frames(frames)

    parents = {t["id"]: t["parent_id"] for t in thoughts}
    assert parents == {"agent:A": "agent:B", "agent:B": None, "agent:C": "agent:A", "agent:S": None}


def _approval(message: str, input_text: str | None) -> StreamedGenerationResult:
    return StreamedGenerationResult.model_validate(
        {
            "thought": {
                "id": "apr-1",
                "author_name": "network",
                "author_type": "Tool",
                "message": message,
                "input_text": input_text,
                "metadata": {"kind": "codeminion_approval", "approval_id": "apr-1"},
            }
        }
    )


def test_approval_frame_still_replaces_the_whole_card():
    _, thoughts, _ = fold_frames([_approval("Waiting", '{"host": "a"}'), _approval("Allowed", None)])

    assert [(t["message"], t["input_text"]) for t in thoughts] == [("Allowed", None)]


def _tool_frame(raw_input: dict) -> StreamedGenerationResult:
    update = {"sessionUpdate": "tool_call_update", "toolCallId": "tc-1", "title": "Run", "rawInput": raw_input}
    event = UserEvent.model_construct(
        seq=1,
        time="2026-11-23T00:00:00Z",
        kind="agent.update",
        source="agent",
        payload={"sessionId": "s-1", "update": update},
    )
    frames = project(event, PageContext())
    assert frames is not None and len(frames) == 1
    return frames[0]


def test_empty_arguments_frames_keep_the_saved_input_text():
    frames = [_tool_frame({}), _tool_frame({"a": 1}), _tool_frame({})]

    _, thoughts, _ = fold_frames(frames)

    assert [t["input_text"] for t in thoughts] == ['{"a": 1}']


def test_arguments_then_empty_arguments_keep_the_saved_input_text():
    _, thoughts, _ = fold_frames([_tool_frame({"a": 1}), _tool_frame({})])

    assert [t["input_text"] for t in thoughts] == ['{"a": 1}']


# Setup cases of the shared fixture (S1-17): each holds its stored events, the frames the projection gives for them
# in one page, and the folded result.

SETUP_CASES = {case["name"]: case for case in FIXTURE.get("setup_cases", [])}
_FULL_RUN = "full_grouped_run"
_GATEWAY_FIRST = "gateway_before_its_clone_child"
_REPEATED_TOP = "top_repeated_with_empty_message"
_EVENT_KEYS = ("seq", "kind", "source", "payload")


def _stored(case: dict[str, Any]) -> list[UserEvent]:
    return [
        UserEvent.model_construct(time="2026-11-25T00:00:00Z", **{key: event[key] for key in _EVENT_KEYS})
        for event in case["events"]
    ]


def _repositories(case: dict[str, Any]) -> list[tuple[str, str]]:
    return [(entry["name"], entry["url"]) for entry in case["repositories"]]


def _case_frames(case: dict[str, Any]) -> list[StreamedGenerationResult]:
    return [StreamedGenerationResult.model_validate(frame) for frame in case["frames"]]


def _assert_folds_to(thoughts: list[dict[str, Any]], expected: list[dict[str, Any]]) -> None:
    assert [t["id"] for t in thoughts] == [e["id"] for e in expected]
    for got, want in zip(thoughts, expected, strict=True):
        assert {key: got[key] for key in want} == want


def test_the_fixture_holds_the_three_setup_cases():
    assert set(SETUP_CASES) == {_FULL_RUN, _GATEWAY_FIRST, _REPEATED_TOP}


@pytest.mark.parametrize("name", [_FULL_RUN, _GATEWAY_FIRST, _REPEATED_TOP])
def test_setup_case_folds_to_its_expected_tree(name):
    case = SETUP_CASES[name]

    answer, thoughts, envelopes = fold_frames(_case_frames(case))

    assert (answer, envelopes) == (case["expected"]["answer"], [])
    _assert_folds_to(thoughts, case["expected"]["thoughts"])


@pytest.mark.parametrize("name", [_FULL_RUN, _GATEWAY_FIRST, _REPEATED_TOP])
def test_setup_case_frames_are_what_the_projection_gives(name):
    """The fixture's frames are the server's frames for its events (only the keys the fixture names compared)."""
    case = SETUP_CASES[name]
    ctx = PageContext(repositories=_repositories(case))

    projected = [frame for frames in project_page(_stored(case), ctx) for frame in frames or []]

    assert len(projected) == len(case["frames"])
    for got, want in zip(projected, case["frames"], strict=True):
        dumped = got.model_dump()
        assert {key: dumped["thought"][key] for key in want["thought"]} == want["thought"]


def test_every_top_frame_of_the_repeated_top_case_has_no_text():
    """AC16/AC19: the top rides on every setup child event with message "" and adds no text to the fold."""
    case = SETUP_CASES[_REPEATED_TOP]
    tops = [frame["thought"] for frame in case["frames"] if frame["thought"]["id"] == "setup"]

    assert len(tops) == len(case["events"])
    assert all(top["message"] == "" for top in tops)
    assert [top["in_progress"] for top in tops] == [True] * (len(tops) - 1) + [False]


class _StoredEvents:
    """The event repository reads ``page_context`` makes, over a stored list (ordinal = seq)."""

    def __init__(self, rows: list[UserEvent]) -> None:
        self.rows = rows

    def count_kinds_before(self, session_id: str, before_ordinal: int, kinds: tuple[str, ...]) -> dict[str, int]:
        seen = [row.kind for row in self.rows if row.seq < before_ordinal]
        return {kind: seen.count(kind) for kind in kinds}

    def gateway_refusal_in_turn(self, session_id, reason, before_ordinal=None, since=None, *, db=None) -> bool:
        return False

    def latest_setup_event(self, session_id: str, before_ordinal: int):
        setup = [row for row in self.rows if row.seq < before_ordinal and row.kind in ("setup.phase", "setup.done")]
        return (setup[-1].kind, setup[-1].payload) if setup else None

    def tool_call_ordinals(self, session_id: str, tool_call_ids: list[str]) -> dict[str, int]:
        return {}


class _NoApprovals:
    def by_ids(self, session_id: str, approval_ids: list[str]) -> dict[str, Any]:
        return {}


def _paged_fold(rows: list[UserEvent], pages: list[list[UserEvent]], repositories) -> list[dict[str, Any]]:
    stored, frames = _StoredEvents(rows), []
    for page in pages:
        ctx = page_context(
            stored, _NoApprovals(), "s-1", page[0].seq, page, aliases=lambda ids: {}, repositories=lambda: repositories
        )
        frames += [frame for page_frames in project_page(page, ctx) for frame in page_frames or []]
    return fold_frames(frames)[1]


def _cuts(count: int) -> list[tuple[int, ...]]:
    """Every single page boundary, and every event on its own page."""
    return [(cut,) for cut in range(1, count)] + [tuple(range(1, count))]


@pytest.mark.parametrize("cuts", _cuts(len(SETUP_CASES.get(_FULL_RUN, {}).get("events", []))))
def test_a_setup_run_cut_at_any_page_boundary_folds_like_one_page(cuts):
    """AC15: clone (with a setup-time gateway record) -> plugin -> script -> setup.done."""
    case = SETUP_CASES[_FULL_RUN]
    rows, repositories = _stored(case), _repositories(case)
    bounds = [0, *cuts, len(rows)]
    pages = [rows[start:end] for start, end in itertools.pairwise(bounds)]

    one_page = _paged_fold(rows, [rows], repositories)
    paged = _paged_fold(rows, pages, repositories)

    assert paged == one_page
    _assert_folds_to(paged, case["expected"]["thoughts"])


# Answer cases of the shared fixture: a turn whose text runs are text thoughts and whose closing frame carries the last
# main run in ``generated``. Stored and live, the answer is shown once and that run is not among the thoughts.

ANSWER_CASES = {case["name"]: case for case in FIXTURE.get("answer_cases", [])}
_TEXT_THEN_GENERATED = "text_run_then_closing_generated"


def test_the_fixture_holds_the_answer_case():
    assert set(ANSWER_CASES) == {_TEXT_THEN_GENERATED}


def test_answer_case_frames_are_what_the_projection_gives():
    case = ANSWER_CASES[_TEXT_THEN_GENERATED]

    projected = [frame for frames in project_page(_stored(case), PageContext()) for frame in frames or []]

    assert len(projected) == len(case["frames"])
    for got, want in zip(projected, case["frames"], strict=True):
        dumped = got.model_dump()
        if "thought" in want:
            assert {key: dumped["thought"][key] for key in want["thought"]} == want["thought"]
        else:
            assert {key: dumped[key] for key in want} == want
            assert dumped["generated_chunk"] in (None, "")


def test_answer_case_gives_the_answer_once_and_leaves_the_last_text_run_out_of_the_thoughts():
    case = ANSWER_CASES[_TEXT_THEN_GENERATED]

    chunks, thoughts, _envelopes = fold_frames(_case_frames(case))
    answer, kept = turn_answer(chunks, thoughts)

    assert answer == case["expected"]["answer"]
    _assert_folds_to(kept, case["expected"]["thoughts"])
    assert "agent:text:6" not in [thought["id"] for thought in kept]
