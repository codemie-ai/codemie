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

"""The thought filter, routing builder and replay flag of an external agent's chat turns, shared with the request
handler's `save_chat_history`."""

from __future__ import annotations

from typing import Any

from codemie.chains.base import Thought
from codemie.configs import config
from codemie.core.routing_info import RoutingInfo
from codemie.service.constants import AI_AGENT_CONVERSATION_REPLAY_V2_ENABLED_KEY
from codemie.service.conversation.history_projection_service import TOOL_REPLAY_TYPE
from codemie.service.dynamic_config_service import DynamicConfigService
from codemie.service.llm_service.llm_service import llm_service


def is_replay_v2_enabled() -> bool:
    return DynamicConfigService.get_bool_value_safe(
        AI_AGENT_CONVERSATION_REPLAY_V2_ENABLED_KEY,
        default=config.AI_AGENT_CONVERSATION_REPLAY_V2_ENABLED,
    )


def build_routing(thought: dict[str, Any]) -> RoutingInfo | None:
    """Build a RoutingInfo from a persisted thought dict's nested 'routing' sub-dict.

    Pre-migration persisted thoughts (flat keys) have no 'routing' sub-dict and
    yield None here — acceptable, no history migration.
    """
    routing = thought.get('routing') or {}
    if not routing:
        return None
    return RoutingInfo(
        routed_model=routing.get('routed_model'),
        routed_model_label=routing.get('routed_model_label')
        or llm_service.get_model_label(routing.get('routed_model')),
        classifier_cost_usd=routing.get('classifier_cost_usd'),
    )


def filter_thoughts(thoughts: list[dict[str, Any]], replay_v2: bool) -> list[Thought]:
    """The thoughts a turn persists, in the shape the replay mode (`replay_v2`) reads back."""
    if not replay_v2:
        return [
            Thought(
                id=thought.get('id'),
                parent_id=thought.get('parent_id'),
                message=thought.get('message'),
                author_name=thought.get('author_name'),
                author_type=thought.get('author_type'),
                children=thought.get('children') if thought.get('children') else [],
                input_text=thought.get('input_text', ''),
                error=thought.get('error', False),
                aborted=thought.get('aborted', False),
                interrupted=thought.get('interrupted', False),
                routing=build_routing(thought),
                source=thought.get('source'),
            )
            for thought in thoughts
            if thought.get('message', '') or thought.get('aborted', False) or thought.get('interrupted', False)
        ]

    return [
        Thought(
            id=thought.get('id'),
            parent_id=thought.get('parent_id'),
            message=thought.get('message'),
            author_name=thought.get('author_name'),
            author_type=thought.get('author_type'),
            children=thought.get('children') if thought.get('children') else [],
            input_text=thought.get('input_text', ''),
            error=thought.get('error', False),
            aborted=thought.get('aborted', False),
            interrupted=thought.get('interrupted', False),
            metadata=thought.get('metadata') or {},
            output_format=thought.get('output_format'),
            in_progress=thought.get('in_progress', False),
            routing=build_routing(thought),
            source=thought.get('source'),
        )
        for thought in thoughts
        if (
            thought.get('message')
            or thought.get('input_text')
            or thought.get('error', False)
            or thought.get('aborted', False)
            or thought.get('interrupted', False)
            or (thought.get('metadata') or {}).get('replay_type') == TOOL_REPLAY_TYPE
        )
    ]
