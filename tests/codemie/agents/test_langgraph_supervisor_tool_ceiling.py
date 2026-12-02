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

"""Smart ON supervisor path: the bound toolset stays within the provider tool ceiling."""

import json
from unittest.mock import MagicMock, Mock, patch

from langchain_core.tools import BaseTool

from codemie.agents.langgraph_agent import LangGraphAgent, _cap_supervisor_tools
from codemie.agents.smart_tool_selector import TOOLS_LEFT_OUT_NOTICE


def _tools(prefix: str, count: int) -> list[BaseTool]:
    tools = []
    for i in range(count):
        tool = MagicMock(spec=BaseTool)
        tool.name = f"{prefix}_{i}"
        tools.append(tool)
    return tools


def _names(tools: list[BaseTool]) -> list[str]:
    return [tool.name for tool in tools]


class TestCapSupervisorTools:
    def test_smart_on_caps_tools_and_keeps_every_handoff_tool(self):
        tools = _tools("tool", 130)
        handoffs = _tools("handoff", 2)

        bound = _cap_supervisor_tools(tools, handoffs, smart_tool_selection_enabled=True, max_tools=128)

        assert len(bound) == 128
        assert _names(bound) == _names(tools[:126]) + _names(handoffs)

    def test_smart_on_at_ceiling_is_not_truncated(self):
        tools = _tools("tool", 126)
        handoffs = _tools("handoff", 2)

        with patch("codemie.agents.langgraph_agent.logger") as mock_logger:
            bound = _cap_supervisor_tools(tools, handoffs, smart_tool_selection_enabled=True, max_tools=128)

        assert _names(bound) == _names(tools) + _names(handoffs)
        mock_logger.warning.assert_not_called()

    def test_smart_on_truncation_logs_dropped_count(self):
        with patch("codemie.agents.langgraph_agent.logger") as mock_logger:
            _cap_supervisor_tools(_tools("tool", 130), _tools("handoff", 2), True, max_tools=128)

        mock_logger.warning.assert_called_once()
        assert "Dropped=4" in mock_logger.warning.call_args.args[0]

    def test_smart_off_is_never_capped(self):
        tools = _tools("tool", 130)
        handoffs = _tools("handoff", 2)

        bound = _cap_supervisor_tools(tools, handoffs, smart_tool_selection_enabled=False, max_tools=128)

        assert _names(bound) == _names(tools) + _names(handoffs)


class TestToolsDroppedNotice:
    def test_cap_calls_on_dropped_only_when_it_truncates(self):
        on_dropped = Mock()

        _cap_supervisor_tools(_tools("tool", 126), _tools("handoff", 2), True, max_tools=128, on_dropped=on_dropped)
        on_dropped.assert_not_called()

        _cap_supervisor_tools(_tools("tool", 127), _tools("handoff", 2), True, max_tools=128, on_dropped=on_dropped)
        on_dropped.assert_called_once_with()

    def test_agent_streams_the_fixed_notice(self):
        agent = object.__new__(LangGraphAgent)
        agent.thread_generator = Mock()

        agent._notify_tools_dropped()

        sent = json.loads(agent.thread_generator.send.call_args.args[0])
        assert sent["generated_chunk"] == TOOLS_LEFT_OUT_NOTICE

    def test_agent_without_a_stream_sends_nothing(self):
        agent = object.__new__(LangGraphAgent)
        agent.thread_generator = None

        agent._notify_tools_dropped()


class TestBuildSupervisorAgentCeiling:
    def test_smart_on_supervisor_binds_at_most_the_ceiling(self):
        agent = object.__new__(LangGraphAgent)
        agent.tools = _tools("tool", 130)
        agent.subagents = [MagicMock()]
        agent.smart_tool_selection_enabled = True
        agent.output_schema = None
        agent.is_subagent = False
        agent.thread_generator = Mock()
        agent.headroom_pre_model_hook = None
        handoffs = _tools("handoff", 2)

        with (
            patch.object(LangGraphAgent, "_create_handoff_tools", return_value=handoffs),
            patch.object(LangGraphAgent, "_confirmation_hook", return_value=None),
            patch("codemie.agents.langgraph_agent.create_supervisor") as mock_create_supervisor,
            patch("codemie.agents.langgraph_agent.config") as mock_config,
        ):
            mock_config.TOOL_SELECTION_MAX_BOUND_TOOLS = 128
            agent._build_supervisor_agent(MagicMock(), "prompt")

        bound = mock_create_supervisor.call_args.kwargs["tools"]
        assert len(bound) == 128
        assert _names(bound)[-2:] == _names(handoffs)
        agent.thread_generator.send.assert_called_once()
