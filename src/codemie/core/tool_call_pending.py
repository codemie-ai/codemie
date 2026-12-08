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

from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class PendingCallLocation(BaseModel):
    """Where a waiting call of a sub-assistant sits: the step of the delegation into it."""

    parent_thought_id: str


class ToolCallPendingEvent(BaseModel):
    pending_tool_call_id: str
    tool_name: str
    tool_args: dict[str, Any]
    display_name: str | None = None
    history_index: int | None = None
    original_user_message: str = ""
    all_tool_call_ids: list[str] = []
    location: PendingCallLocation | None = None
