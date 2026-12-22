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

"""The live block of the conversation response and of the conversation feed, as models: ``ConversationState`` (the
conversation's state, with the ``SourceState`` of each source) and ``DecisionFeedItem`` (one open decision), with the
types they are made of. ``ConversationLive`` in ``conversation.py`` uses them, so they live under ``rest_api/models``
and the services (``service/conversation/feed_sources.py``, ``decisions.py``) re-export them under their old names.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from codemie.core.tool_call_pending import ToolCallPendingEvent

Reply = Literal["running", "waiting", "idle"]
InputMode = Literal["message", "answer", "continue", "closed"]
StopPhase = Literal["after_step", "stopping"]


class SourceState(BaseModel):
    """What one source says about the conversation now. ``reply``: a turn is generating (``running``), paused on a
    person (``waiting``) or neither. ``can_stop``: a stop would stop something. ``input``: what the next message is
    (``answer`` to an open question, ``continue`` of a stopped run, ``closed`` when nothing can be sent), None for no
    opinion. ``status`` is the source's own word for its state (shown as a badge) and ``detail`` its extra fields
    (a failure, a continue deadline); both are display only. ``stop_phase``: None when no stop is pending,
    ``after_step`` when a Stop was accepted and runs when the current step ends, ``stopping`` while a stop is in
    progress; ``can_stop`` is False whenever it is set."""

    reply: Reply = "idle"
    can_stop: bool = False
    stop_phase: StopPhase | None = None
    input: InputMode | None = None
    status: str | None = None
    detail: dict[str, Any] | None = None
    reset_epoch: int = 0


class ConversationState(BaseModel):
    """The conversation's state for every kind: the sources' states merged (``merge_state``), and each one."""

    reply: Reply = "idle"
    can_stop: bool = False
    stop_phase: StopPhase | None = None
    input: InputMode = "message"
    sources: dict[str, SourceState] = {}
    # How many times the chat was cleared (Clear on a CodeMinion chat); a change tells a tab to reload its history.
    reset_epoch: int = 0


State = Literal["pending", "approved", "denied", "expired", "closed"]


class PathStep(BaseModel):
    kind: str
    id: str


class RequestedBy(BaseModel):
    """Who asked: ``kind`` is the decision source's name (open: a new kind adds a value, never a field)."""

    kind: str
    id: str
    name: str
    path: list[PathStep] = Field(default_factory=list)


class PendingDecision(BaseModel):
    item_id: str
    requested_by: RequestedBy
    card: ToolCallPendingEvent
    access: Literal["read", "write", "unknown"] = "unknown"
    preview: str | None = None
    state: State
    decision_scope: Literal["once"] = "once"
    turn_index: int | None = None
    updated_at: str
    # When an approved item lapses (``expired``); None for an item that never does.
    expires_at: str | None = None


class DecisionFeedItem(BaseModel):
    """A decision on the conversation feed: the same shape for every kind."""

    type: Literal["decision"] = "decision"
    item: PendingDecision
