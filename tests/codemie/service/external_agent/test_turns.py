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

"""The thought filter, the routing builder and the replay flag the request handler and a registered kind's turn
materializer share."""

from unittest.mock import MagicMock, patch

import pytest

from codemie.rest_api.handlers import assistant_handlers
from codemie.rest_api.handlers.assistant_handlers import AssistantRequestHandler
from codemie.service.external_agent import turns

TURNS = "codemie.service.external_agent.turns"


@pytest.mark.parametrize("enabled", [True, False])
def test_is_replay_v2_enabled_reads_the_dynamic_flag(enabled):
    with patch(f"{TURNS}.DynamicConfigService.get_bool_value_safe", return_value=enabled) as flag:
        assert turns.is_replay_v2_enabled() is enabled
        assert AssistantRequestHandler._is_conversation_replay_v2_enabled() is enabled
    assert flag.call_count == 2


def test_filter_thoughts_resolves_a_missing_routing_label():
    thought = {"id": "t", "message": "m", "routing": {"routed_model": "m1"}}
    with patch(f"{TURNS}.llm_service.get_model_label", return_value="Label") as label:
        (filtered,) = turns.filter_thoughts([thought], replay_v2=True)

    label.assert_called_once_with("m1")
    assert filtered.routing.routed_model_label == "Label"
    assert turns.build_routing({"message": "m"}) is None


def test_handler_names_stay_importable_and_patchable():
    assert callable(AssistantRequestHandler._filter_thoughts)
    assert callable(AssistantRequestHandler._build_routing)
    assert callable(AssistantRequestHandler.save_chat_history)

    handler = MagicMock(spec=AssistantRequestHandler)
    handler.assistant, handler.user, handler.client_source = MagicMock(), MagicMock(), None
    handler.request_uuid = "req-1"
    handler.background_tasks = None
    handler._execution_llm_model.return_value = "gpt-x"
    handler._filter_thoughts.return_value = []
    data = MagicMock()
    data.request.save_history = True
    with (
        patch.object(assistant_handlers, "ConversationService") as conversations,
        patch.object(assistant_handlers, "request_summary_manager"),
        patch("codemie.service.llm_service.utils.set_llm_context"),
    ):
        AssistantRequestHandler.save_chat_history(handler, data)

    conversations.upsert_chat_history.assert_called_once()
