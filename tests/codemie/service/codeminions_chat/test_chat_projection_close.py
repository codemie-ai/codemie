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

"""A session that fails or stops closes the turn on the live feed: its note is followed by one ``last`` frame, so a
turn that never reaches ``agent.turn_end`` (a failed setup) does not show as running."""

from __future__ import annotations

from typing import Any

import pytest

from codemie.service.codeminions_chat.chat_projection import PageContext, project_page
from codemie.service.codeminions_chat.frame_fold import fold_frames
from tests.codemie.service.codeminions_chat.test_chat_projection_nesting import _event


def _status(seq: int, status: str, **extra: Any):
    return _event(seq, "session.status", {"status": status, **extra}, source="platform")


def _phase(seq: int, phase: str, state: str, name: str):
    return _event(seq, "setup.phase", {"phase": phase, "state": state, "name": name}, source="host")


def _turn_end(seq: int):
    return _event(seq, "agent.turn_end", {"stopReason": "end_turn"})


def _frames(events, ctx: PageContext | None = None):
    return [frame for frames in project_page(events, ctx or PageContext()) for frame in frames or []]


def _lasts(events, ctx: PageContext | None = None) -> int:
    return sum(1 for frame in _frames(events, ctx) if frame.last)


@pytest.mark.parametrize(
    ("status", "extra"),
    [("failed", {"reason": "setup_failed"}), ("stopped", {"continue_until": "2026-12-12T00:00:00Z"})],
)
def test_a_failed_or_stopped_session_closes_the_turn_once_after_its_note(status, extra):
    frames = _frames([_status(5, status, **extra)])

    assert [frame.thought is not None for frame in frames] == [True, False]
    assert frames[0].thought.id == "status:5"
    assert frames[1].last is True
    assert not frames[1].generated_chunk and frames[1].generated is None


@pytest.mark.parametrize("status", ["suspended", "suspending", "work", "resuming", "starting", "stopping"])
def test_a_plain_status_neither_shows_nor_closes_the_turn(status):
    assert _frames([_status(5, status)]) == []


def test_a_recovery_note_does_not_close_the_turn():
    frames = _frames([_status(5, "work", reason="recovered", snapshot_time="2026-12-01T00:00:00Z")])

    assert [frame.last for frame in frames] == [False]


def test_a_turn_end_before_the_failure_is_the_only_close_of_the_page():
    assert _lasts([_turn_end(4), _status(5, "failed", reason="setup_failed")]) == 1


def test_a_new_input_after_a_close_lets_the_next_failure_close_its_own_turn():
    message = _event(6, "user.message", {"text": "again"}, source="user")

    assert _lasts([_turn_end(4), message, _status(7, "failed", reason="setup_failed")]) == 2


def test_a_failed_setup_closes_its_steps_and_the_replay_from_the_start_closes_them_too():
    events = [
        _phase(1, "clone", "started", "app"),
        _phase(2, "clone", "failed", "app"),
        _event(3, "setup.done", {"result": "failed: boom"}, source="host"),
        _status(4, "failed", reason="setup_failed"),
    ]
    whole = _frames(events)
    one_by_one = [frame for event in events for frame in _frames([event])]

    for frames in (whole, one_by_one):
        assert [frame.last for frame in frames].count(True) == 1
        assert frames[-1].last is True
        _, thoughts, _ = fold_frames(frames)
        assert all(thought["in_progress"] is False for thought in thoughts)
        assert thoughts[-1]["id"] == "status:4" and thoughts[-1]["error"] is True


def test_the_closing_frame_comes_after_the_error_note_in_every_page_cut():
    events = [_phase(1, "clone", "started", "app"), _status(2, "failed", reason="setup_failed")]

    frames = _frames(events)

    ids = [frame.thought.id if frame.thought else None for frame in frames]
    assert ids.index("status:2") < len(ids) - 1 and frames[-1].last
