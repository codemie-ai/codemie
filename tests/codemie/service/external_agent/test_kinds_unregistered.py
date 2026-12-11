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

"""With no kind registered, the assistant side refuses CodeMinion data loudly instead of dropping the field."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from codemie.core.codeminion_config import CodeMinionConfig
from codemie.rest_api.models.assistant import AssistantRequest, AssistantType, derive_assistant_type
from codemie.service.assistant.assistant_version_service import AssistantVersionService
from codemie.service.external_agent import kinds
from codemie.service.external_agent.kinds import UnregisteredAssistantKind


def _config() -> CodeMinionConfig:
    return CodeMinionConfig(repositories=[{"url": "https://github.com/org/repo.git"}])


def test_a_request_with_a_codeminion_config_raises_500(empty_registry):
    with patch.object(kinds, "logger") as logger:
        with pytest.raises(UnregisteredAssistantKind) as exc_info:
            AssistantRequest(name="n", llm_model_type="gpt-4", codeminion=_config())

    assert exc_info.value.code == 500
    logger.error.assert_called_once()


def test_deriving_the_type_of_a_codeminion_row_raises_500(empty_registry):
    row = SimpleNamespace(
        id="a-1",
        type=AssistantType.CODEMINION,
        codeminion=_config(),
        agent_card=None,
        bedrock=None,
        bedrock_agentcore_runtime=None,
        system_prompt="",
        tool_permissions=None,
        toolkits=[],
        context=[],
        mcp_servers=[],
        assistant_ids=[],
        skill_ids=[],
    )

    with patch.object(kinds, "logger") as logger:
        with pytest.raises(UnregisteredAssistantKind):
            derive_assistant_type(row, None)

    logger.error.assert_called()


@patch("codemie.service.assistant.assistant_version_service.AssistantConfiguration")
def test_a_version_save_of_a_codeminion_raises_500(mock_config_class, empty_registry):
    request = AssistantRequest.model_construct(name="n", llm_model_type="gpt-4", codeminion=_config())
    assistant = MagicMock(id="a-1", version_count=1)
    mock_config_class.get_latest_version_number.return_value = 1
    user = SimpleNamespace(id="u", username="u", name="U")

    with patch.object(kinds, "logger") as logger:
        with pytest.raises(UnregisteredAssistantKind):
            AssistantVersionService.create_new_version(assistant=assistant, request=request, user=user)

    logger.error.assert_called_once()
    mock_config_class.assert_not_called()
