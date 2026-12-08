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

"""The core home of the approval card DTO holds the same objects the old path exposes."""

from __future__ import annotations

from codemie.agents.tool_confirmation import models as old_models
from codemie.core import tool_call_pending


def test_tool_call_pending_classes_are_the_same_objects():
    assert old_models.ToolCallPendingEvent is tool_call_pending.ToolCallPendingEvent
    assert old_models.PendingCallLocation is tool_call_pending.PendingCallLocation


def test_tool_call_pending_instances_cross_isinstance_and_serialize_identically():
    location = old_models.PendingCallLocation(parent_thought_id="t1")
    old_event = old_models.ToolCallPendingEvent(
        pending_tool_call_id="c1", tool_name="x", tool_args={"a": 1}, location=location
    )
    new_event = tool_call_pending.ToolCallPendingEvent(
        pending_tool_call_id="c1",
        tool_name="x",
        tool_args={"a": 1},
        location=tool_call_pending.PendingCallLocation(parent_thought_id="t1"),
    )
    assert isinstance(old_event, tool_call_pending.ToolCallPendingEvent)
    assert isinstance(new_event, old_models.ToolCallPendingEvent)
    assert old_event.model_dump_json() == new_event.model_dump_json()


def test_tool_call_pending_event_schema_is_unchanged():
    props = tool_call_pending.ToolCallPendingEvent.model_json_schema()["properties"]

    assert props["tool_args"] == {"additionalProperties": True, "title": "Tool Args", "type": "object"}
    assert props["display_name"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}],
        "default": None,
        "title": "Display Name",
    }
    assert props["history_index"] == {
        "anyOf": [{"type": "integer"}, {"type": "null"}],
        "default": None,
        "title": "History Index",
    }
