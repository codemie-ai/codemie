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


"""The turn end mirrors the turn's sandbox files before it makes the file cards (EPMCDME-18557, AC2, AC3d)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from codemie.service.codeminions_chat.turn_end import TurnEndOutcome, TurnEndStep, _Recorded


def _step(events) -> TurnEndStep:
    step = TurnEndStep.__new__(TurnEndStep)
    step._events = events
    step._chats = lambda conversation_id: SimpleNamespace(id=conversation_id)
    step._settle = lambda conversation: None
    return step


def test_the_files_are_mirrored_before_the_turn_is_recorded():
    order = []
    events = MagicMock()
    events.finished_turns.return_value = [SimpleNamespace(ordinal=5), SimpleNamespace(ordinal=12)]
    step = _step(events)
    step._record_turn = lambda session, user, boundary, *_: order.append("record") or _Recorded(None, None)
    session = SimpleNamespace(id="s-1", conversation_id="c-1")
    boundary = SimpleNamespace(ordinal=12, turn_id="t-2")

    with (
        patch("codemie.repository.agent_workspace_repository.AgentWorkspaceRepository") as repository,
        patch(
            "codemie.service.codeminions_chat.workspace_sync.mirror_turn_events",
            side_effect=lambda *args, **kwargs: order.append(("mirror", args[3:])),
        ),
        patch("codemie.service.codeminions_chat.turn_end._send_metrics"),
    ):
        repository.return_value.get_by_conversation_for_user.return_value = SimpleNamespace(id="w-1")
        outcome = step._report(session, SimpleNamespace(id="u-1"), object(), boundary)

    assert order == [("mirror", (5, 12)), "record"]  # the previous turn's end up to this turn's end
    assert outcome == TurnEndOutcome.SENT


def test_a_failing_mirror_never_stops_the_turn_end():
    step = _step(MagicMock())
    step._record_turn = lambda session, user, boundary, *_: _Recorded(None, None)
    session = SimpleNamespace(id="s-1", conversation_id="c-1")

    with (
        patch("codemie.repository.agent_workspace_repository.AgentWorkspaceRepository", side_effect=RuntimeError),
        patch("codemie.service.codeminions_chat.turn_end._send_metrics"),
    ):
        outcome = step._report(session, SimpleNamespace(id="u-1"), object(), SimpleNamespace(ordinal=3, turn_id="t"))

    assert outcome == TurnEndOutcome.SENT
