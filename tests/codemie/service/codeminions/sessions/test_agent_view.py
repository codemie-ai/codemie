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

"""``agent_view``: the pure reading of the newest agent.state row (EPMCDME-17754)."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from codemie.rest_api.models.codeminions import SessionState
from codemie.service.codeminions.sessions.user_kinds import AgentContext, AgentView, agent_view


def _snapshot(generation: int = 2, seq: int = 7, **payload: object) -> SimpleNamespace:
    body: dict[str, object] = {
        "state": "work",
        "turn": "awaiting_reply",
        "input_message_id": "m-1",
        "open_question_ids": ["q-1", "q-2"],
        "open_questions": [{"question_id": "q-1", "questions": []}, {"question_id": "q-2", "questions": []}],
    }
    body.update(payload)
    return SimpleNamespace(generation=generation, seq=seq, payload=body)


_LIVE = AgentContext(state=SessionState.WORK, generation=2, retired=None, snapshot=_snapshot(), answered=frozenset())


def test_live_snapshot_is_used_whole():
    assert agent_view(_LIVE) == AgentView("work", "awaiting_reply", "m-1", ("q-1", "q-2"))


def test_questions_asked_before_a_clear_are_not_open():
    assert agent_view(replace(_LIVE, stale=frozenset({"q-1"}))).open_question_ids == ("q-2",)
    assert agent_view(replace(_LIVE, all_stale=True)).open_question_ids == ()


def test_no_snapshot_or_no_position_is_none():
    assert agent_view(replace(_LIVE, snapshot=None)) is None
    assert agent_view(replace(_LIVE, generation=None)) is None


def test_other_generation_is_none():
    assert agent_view(replace(_LIVE, generation=3)) is None


@pytest.mark.parametrize(("retired", "visible"), [((2, 7), False), ((2, 8), False), ((3, 0), False), ((2, 6), True)])
def test_retire_mark(retired, visible):
    assert (agent_view(replace(_LIVE, retired=retired)) is not None) is visible


@pytest.mark.parametrize(
    "state", [SessionState.SUSPENDED, SessionState.RESUMING, SessionState.STOPPED, SessionState.FAILED]
)
def test_hostless_states_are_none(state):
    assert agent_view(replace(_LIVE, state=state)) is None


def test_failed_suspend_keeps_question():
    # A failed suspend puts the state back at work; nothing retired.
    assert agent_view(replace(_LIVE, state=SessionState.WORK)).open_question_ids == ("q-1", "q-2")


def test_suspending_session_keeps_question():
    # The host still holds its question while a suspend is attempted.
    assert agent_view(replace(_LIVE, state=SessionState.SUSPENDING)).open_question_ids == ("q-1", "q-2")


def test_oversize_marker_still_yields_ids():
    snapshot = _snapshot(open_questions={"omitted": "oversize", "bytes": 70000})
    assert agent_view(replace(_LIVE, snapshot=snapshot)).open_question_ids == ("q-1", "q-2")


def test_answered_ids_stay_closed_and_others_open():
    assert agent_view(replace(_LIVE, answered=frozenset({"q-1"}))).open_question_ids == ("q-2",)


def test_unanswered_id_reopens_when_answer_is_not_in_the_set():
    # A refused or lost answer is simply absent from ``answered``.
    assert agent_view(replace(_LIVE, answered=frozenset())).open_question_ids == ("q-1", "q-2")


def test_missing_optional_fields():
    snapshot = _snapshot(turn="none", state="idle", open_question_ids=[], open_questions=[])
    snapshot.payload.pop("input_message_id")
    assert agent_view(replace(_LIVE, snapshot=snapshot)) == AgentView("idle", "none", None, ())
