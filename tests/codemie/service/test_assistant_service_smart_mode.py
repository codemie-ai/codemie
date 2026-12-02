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

"""
Smart tool selection runtime contract in agent assembly (EPMCDME-9163).

Smart ON passes ``tool_selection_limit=None`` end to end (no fixed cap); Smart OFF keeps
``config.TOOL_SELECTION_LIMIT``. An omitted limit on LangGraphAgent resolves to the config value,
while an explicit ``None`` is kept.
"""

from unittest.mock import MagicMock, Mock, patch

import pytest

from codemie.agents.langgraph_agent import LangGraphAgent
from codemie.configs import config
from codemie.core.models import AssistantChatRequest, ToolCallPolicy
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie.service.assistant.assistant_engine_builder import ResolvedToolPolicy
from codemie.service.assistant_service import AssistantService
from codemie.service.tools.agent_tools_result import AgentToolsResult


class TestConfigureLanggraphAgentToolSelectionLimit:
    @pytest.mark.parametrize(
        ("smart_on", "expected_limit"),
        [(True, None), (False, config.TOOL_SELECTION_LIMIT)],
    )
    @patch('codemie.service.assistant_service.AssistantService._create_subagent_executors')
    def test_omitted_limit_is_derived_from_smart_flag(self, mock_create_subagents, smart_on, expected_limit):
        """No caller-supplied limit must never contradict the flag: smart ON is uncapped, OFF is the config limit."""
        mock_create_subagents.return_value = None
        assistant = Mock(spec=Assistant)
        assistant.tool_permissions = None
        agent_kwargs = {}

        AssistantService._configure_langgraph_agent(
            agent_kwargs=agent_kwargs,
            assistant=assistant,
            user=Mock(spec=User),
            request=AssistantChatRequest(text='Test', file_names=[]),
            request_uuid='req-omitted-limit',
            thread_generator=None,
            llm_model='claude-sonnet-4',
            smart_tool_selection_enabled=smart_on,
            resolved_policy=ResolvedToolPolicy(ToolCallPolicy.AUTO_APPROVE, False),
        )

        assert agent_kwargs['tool_selection_limit'] == expected_limit


def _build_langgraph_agent(**overrides) -> LangGraphAgent:
    user = MagicMock()
    user.id = 'test_user_id'
    user.username = 'testuser'
    request = MagicMock(spec=AssistantChatRequest)
    request.conversation_id = 'test_conv_id'
    request.history = []
    request.system_prompt = None
    request.metadata = None
    request.file_names = None
    kwargs = {
        'agent_name': 'SmartAgent',
        'description': 'Smart agent',
        'tools': [],
        'request': request,
        'system_prompt': 'You are a helpful assistant.',
        'request_uuid': 'test_uuid',
        'user': user,
        'llm_model': 'gpt-4',
        'assistant': MagicMock(),
    }
    kwargs.update(overrides)
    with patch("codemie.core.dependecies.get_llm_by_credentials"):
        return LangGraphAgent(**kwargs)


class TestLangGraphAgentToolSelectionLimit:
    def test_explicit_none_limit_is_kept(self):
        agent = _build_langgraph_agent(smart_tool_selection_enabled=True, tool_selection_limit=None)

        assert agent.smart_tool_selection_enabled is True
        assert agent.tool_selection_limit is None

    def test_omitted_limit_resolves_to_config_value(self):
        agent = _build_langgraph_agent(smart_tool_selection_enabled=False)

        assert agent.smart_tool_selection_enabled is False
        assert agent.tool_selection_limit == config.TOOL_SELECTION_LIMIT

    def test_explicit_limit_is_kept(self):
        agent = _build_langgraph_agent(tool_selection_limit=7)

        assert agent.tool_selection_limit == 7

    def test_zero_limit_keeps_pre_smart_meaning_of_default(self):
        agent = _build_langgraph_agent(smart_tool_selection_enabled=True, tool_selection_limit=0)

        assert agent.tool_selection_limit == config.TOOL_SELECTION_LIMIT

    @patch('codemie.agents.langgraph_agent.create_smart_react_agent')
    def test_smart_on_forwards_uncapped_limit_to_react_agent(self, mock_create):
        agent = _build_langgraph_agent(smart_tool_selection_enabled=True, tool_selection_limit=None)

        agent._build_single_agent(Mock(), 'prompt', 'agent', False)

        assert mock_create.call_args.kwargs['tool_selection_limit'] is None


@pytest.mark.parametrize(
    ("smart_on", "expected_limit"),
    [(True, None), (False, 3)],
    ids=["smart-on-uncapped", "smart-off-config"],
)
@patch("codemie.service.assistant_service.AssistantService._existing_context_keys", return_value=set())
@patch("codemie.service.assistant_service.Conversation.find_by_id", return_value=None)
@patch("codemie.service.assistant_service.AIToolsAgent")
@patch("codemie.service.assistant_service.LangGraphAgent")
@patch("codemie.service.assistant_service.config")
@patch("codemie.service.assistant_service.ToolkitService.collect_agent_tools", return_value=AgentToolsResult(tools=[]))
@patch("codemie.service.assistant_service.llm_service")
@patch("codemie.service.assistant_service.set_llm_context")
@patch("codemie.service.assistant_service.build_unique_file_objects", return_value={})
@patch("codemie.service.assistant_service.BedrockOrchestratorService.is_bedrock_assistant", return_value=False)
@patch("codemie.service.assistant_service.AssistantService._create_subagent_executors", return_value=[])
def test_build_agent_hands_limit_derived_from_flag_to_langgraph_agent(
    _subagents,
    _bedrock,
    _files,
    _llm_ctx,
    mock_llm_service,
    _get_tools,
    mock_config,
    mock_langgraph,
    _aitools,
    _find,
    _keys,
    smart_on,
    expected_limit,
):
    mock_config.TOOL_SELECTION_ENABLED = True
    mock_config.TOOL_SELECTION_LIMIT = 3
    mock_config.ENABLE_LANGGRAPH_AITOOLS_AGENT = True
    mock_llm_service.get_react_llms.return_value = []
    mock_llm_service.default_llm_model = "claude-sonnet-4"
    assistant = Mock(spec=Assistant)
    assistant.id = "asst-smart"
    assistant.name = "Smart Assistant"
    assistant.description = "d"
    assistant.system_prompt = "You are a helpful assistant"
    assistant.context = []
    assistant.toolkits = []
    assistant.llm_model_type = "claude-sonnet-4"
    assistant.temperature = 0.7
    assistant.top_p = 0.9
    assistant.project = "test-project"
    assistant.bedrock = None
    assistant.smart_tool_selection_enabled = smart_on
    assistant.prompt_variables = []
    assistant.is_global = False
    assistant.mcp_servers = []
    assistant.tool_permissions = None
    user = Mock(spec=User)
    user.id = "user-smart"
    user.name = "Test User"
    user.full_name = "Test User"
    user.username = "test@email.com"

    AssistantService.build_agent(
        assistant=assistant,
        request=AssistantChatRequest(text="Hello", file_names=[]),
        user=user,
        request_uuid="req-smart",
        thread_generator=None,
        tool_callbacks=None,
    )

    assert mock_langgraph.call_args.kwargs["smart_tool_selection_enabled"] is smart_on
    assert mock_langgraph.call_args.kwargs["tool_selection_limit"] == expected_limit
