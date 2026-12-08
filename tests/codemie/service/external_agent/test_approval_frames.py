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

import pytest

from codemie.agents.tool_confirmation.models import ToolCallPendingEvent
from codemie.chains.base import Thought
from codemie.core import tool_step_states as step_states
from codemie.service.external_agent.frames import approval_decided, approval_thought


def _event() -> ToolCallPendingEvent:
    return ToolCallPendingEvent(pending_tool_call_id="call-1", tool_name="Bash", tool_args={"command": "ls"})


def test_approval_thought_is_a_waiting_last_frame_with_the_pending_call_id():
    result = approval_thought(_event(), author_name="Claude", author_type="Agent", metadata={"k": "v"})
    thought = result.thought

    assert result.last is True
    assert thought.id == "call-1"
    assert thought.interrupted is True and thought.in_progress is False
    assert thought.message == step_states.WAITING_MESSAGE
    assert thought.author_name == "Claude" and thought.author_type == "Agent"
    assert thought.metadata == {"k": "v"}
    assert thought.input_text == '{"command": "ls"}'


def test_approval_thought_defaults_to_the_tool_name_and_tool_author():
    thought = approval_thought(_event()).thought

    assert thought.author_name == "Bash"
    assert thought.author_type == "Tool"
    assert thought.metadata == {}


@pytest.mark.parametrize(
    ("outcome", "transform"),
    [("allow", step_states.allowed), ("deny", step_states.denied), ("expired", step_states.cancelled)],
)
def test_decided_frame_replaces_the_waiting_step_by_id(outcome, transform):
    waiting = approval_thought(_event()).thought.model_dump()

    decided = approval_decided(waiting, outcome).thought

    assert decided.id == waiting["id"] == "call-1"
    assert decided == Thought(**transform(waiting))


def test_unknown_outcome_raises():
    waiting = approval_thought(_event()).thought.model_dump()

    with pytest.raises(ValueError):
        approval_decided(waiting, "maybe")  # type: ignore[arg-type]
