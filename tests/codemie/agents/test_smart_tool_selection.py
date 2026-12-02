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

"""Tests for smart tool selection functionality.

This module tests the complete smart tool selection implementation including:
- Tool registry and state management
- Tool selector with ToolkitLookupService integration
- Smart ReAct agent wrapper
- Integration with LangGraphAgent
"""

import pytest
from unittest.mock import MagicMock, Mock, patch
from pydantic import BaseModel

from langchain_core.tools import StructuredTool, tool

from codemie.agents.smart_tool_state import ToolRegistry, add_tool_ids
from codemie.agents.smart_tool_selector import SmartToolSelector
from codemie.service.search_and_rerank.tool import SearchAndRerankTool
from codemie.agents.smart_react_agent import create_smart_react_agent
from codemie.configs import config
from codemie.core.models import ToolCallPolicy
from codemie.service.assistant.assistant_engine_builder import (
    LangGraphAssistantBuilder,
    ResolvedToolPolicy,
    SubagentBuildContext,
)


# Test tools
@tool
def search_code(query: str) -> str:
    """Search through code files."""
    return f"Found code matching: {query}"


@tool
def read_file(path: str) -> str:
    """Read a file from filesystem."""
    return f"Content of {path}"


@tool
def list_files(directory: str) -> str:
    """List files in a directory."""
    return f"Files in {directory}"


@tool
def get_weather(city: str) -> str:
    """Get weather for a city."""
    return f"Weather in {city}: 75°F, sunny"


@tool
def calculate(expression: str) -> str:
    """Calculate a mathematical expression."""
    # Safe calculation for test purposes - only supports basic operations
    try:
        # Only allow digits, basic operators, parentheses, and whitespace
        import re

        if re.match(r'^[\d\s+\-*/().]+$', expression):
            # Using a simple calculator for test purposes
            result = str(float(eval(expression)))  # noqa: S307
            return f"Result: {result}"
        return "Error: Invalid expression"
    except Exception:
        return "Error: Cannot calculate"


@tool
def search_web(query: str) -> str:
    """Search the web."""
    return f"Web results for: {query}"


class WeatherResponse(BaseModel):
    """Structured response for weather queries."""

    temperature: float
    conditions: str


class TestToolRegistry:
    """Tests for ToolRegistry class."""

    def test_tool_registry_initialization(self):
        """Test that tool registry initializes correctly."""
        tools = [search_code, read_file, list_files]
        registry = ToolRegistry(tools)

        assert len(registry) == 3
        assert len(registry.registry) == 3
        assert len(registry.name_to_id) == 3
        assert len(registry.id_to_name) == 3

    def test_get_tool_by_id(self):
        """Test retrieving tool by ID."""
        tools = [search_code, read_file]
        registry = ToolRegistry(tools)

        tool_id = registry.get_tool_id("search_code")
        assert tool_id is not None

        tool = registry.get_tool_by_id(tool_id)
        assert tool is not None
        assert tool.name == "search_code"

    def test_get_tools_by_ids(self):
        """Test retrieving multiple tools by IDs."""
        tools = [search_code, read_file, list_files]
        registry = ToolRegistry(tools)

        all_ids = registry.get_all_tool_ids()
        retrieved_tools = registry.get_tools_by_ids(all_ids[:2])

        assert len(retrieved_tools) == 2
        assert all(isinstance(t, type(search_code)) for t in retrieved_tools)

    def test_get_tool_id_by_name(self):
        """Test getting tool ID by name."""
        tools = [search_code]
        registry = ToolRegistry(tools)

        tool_id = registry.get_tool_id("search_code")
        assert tool_id is not None
        assert "search_code" in tool_id

    def test_get_tool_name_by_id(self):
        """Test getting tool name by ID."""
        tools = [read_file]
        registry = ToolRegistry(tools)

        tool_id = registry.get_tool_id("read_file")
        tool_name = registry.get_tool_name(tool_id)

        assert tool_name == "read_file"

    def test_contains_check(self):
        """Test __contains__ method."""
        tools = [search_code]
        registry = ToolRegistry(tools)

        tool_id = registry.get_tool_id("search_code")
        assert tool_id in registry
        assert "invalid_id" not in registry


class TestAddToolIdsReducer:
    """Tests for the add_tool_ids reducer function."""

    def test_add_tool_ids_no_duplicates(self):
        """Test that reducer prevents duplicates."""
        left = ["tool1", "tool2"]
        right = ["tool2", "tool3"]

        result = add_tool_ids(left, right)

        assert result == ["tool1", "tool2", "tool3"]
        assert len(result) == 3

    def test_add_tool_ids_empty_left(self):
        """Test with empty left list."""
        left = []
        right = ["tool1", "tool2"]

        result = add_tool_ids(left, right)

        assert result == ["tool1", "tool2"]

    def test_add_tool_ids_empty_right(self):
        """Test with empty right list."""
        left = ["tool1", "tool2"]
        right = []

        result = add_tool_ids(left, right)

        assert result == ["tool1", "tool2"]


class TestSmartToolSelector:
    """Tests for SmartToolSelector class."""

    def test_selector_initialization(self):
        """Test selector initializes correctly."""
        tools = [search_code, read_file, list_files]
        registry = ToolRegistry(tools)

        selector = SmartToolSelector(tool_registry=registry.registry, default_limit=3)

        assert selector.default_limit == 3
        assert len(selector.tool_registry) == 3
        assert len(selector.name_to_id) == 3

    @patch('codemie.agents.smart_tool_selector.ToolkitLookupService.get_tools_by_query')
    def test_select_tools_with_query(self, mock_get_tools):
        """Test tool selection with query."""
        from codemie_tools.base.models import Tool, ToolKit

        # Mock ToolkitLookupService response
        mock_toolkit = ToolKit(
            toolkit="code",
            tools=[
                Tool(name="search_code", description="Search code"),
                Tool(name="read_file", description="Read file"),
            ],
        )
        mock_get_tools.return_value = [mock_toolkit]

        # Create registry and selector
        tools = [search_code, read_file, list_files]
        registry = ToolRegistry(tools)
        selector = SmartToolSelector(registry.registry, default_limit=2)

        # Select tools
        tool_ids, tool_instances = selector.select_tools(query="search through code", limit=2)

        # Verify
        assert len(tool_instances) <= 2
        assert mock_get_tools.called
        # Verify tool_names_filter was passed with available tool names
        call_kwargs = mock_get_tools.call_args.kwargs
        assert 'tool_names_filter' in call_kwargs
        assert set(call_kwargs['tool_names_filter']) == {'search_code', 'read_file', 'list_files'}
        assert all(isinstance(t, type(search_code)) for t in tool_instances)

    def test_get_default_tools(self):
        """Test getting default tools."""
        tools = [search_code, read_file, list_files]
        registry = ToolRegistry(tools)
        selector = SmartToolSelector(registry.registry, default_limit=3)

        tool_ids, tool_instances = selector.get_default_tools(count=2)

        assert len(tool_ids) == 2
        assert len(tool_instances) == 2

    def test_build_search_query_with_history(self):
        """Test building context-aware search query."""
        from langchain_core.messages import HumanMessage, AIMessage

        tools = [search_code]
        registry = ToolRegistry(tools)
        selector = SmartToolSelector(registry.registry)

        history = [HumanMessage(content="I'm working on a Python project"), AIMessage(content="Great! How can I help?")]

        enhanced_query = selector._build_search_query(query="what files are there?", history=history)

        assert "what files are there?" in enhanced_query
        assert "Context:" in enhanced_query
        assert "Python project" in enhanced_query

    def test_extract_tool_names(self):
        """Test extracting tool names from toolkits."""
        from codemie_tools.base.models import Tool, ToolKit

        tools = [search_code, read_file]
        registry = ToolRegistry(tools)
        selector = SmartToolSelector(registry.registry)

        mock_toolkits = [
            ToolKit(
                toolkit="code",
                tools=[Tool(name="search_code", description="Search"), Tool(name="read_file", description="Read")],
            )
        ]

        tool_names = selector._extract_tool_names(mock_toolkits, limit=2)

        assert len(tool_names) == 2
        assert "search_code" in tool_names
        assert "read_file" in tool_names

    @patch('codemie.agents.smart_tool_selector.ToolkitLookupService.get_tools_by_query')
    def test_select_tools_filters_by_available_tools(self, mock_get_tools):
        """Test that tool selection filters by assistant's available tools."""
        from codemie_tools.base.models import Tool, ToolKit

        # Create registry with only search_code and read_file
        tools = [search_code, read_file]  # NOT including list_files
        registry = ToolRegistry(tools)
        selector = SmartToolSelector(registry.registry, default_limit=3)

        # Mock returns list_files which is NOT in registry
        mock_toolkit = ToolKit(
            toolkit="code",
            tools=[
                Tool(name="search_code", description="Search code"),
                Tool(name="list_files", description="List files"),  # NOT in registry
            ],
        )
        mock_get_tools.return_value = [mock_toolkit]

        # Select tools
        tool_ids, tool_instances = selector.select_tools(query="list code files", limit=3)

        # Verify that filter was passed with ONLY available tools
        call_kwargs = mock_get_tools.call_args.kwargs
        assert 'tool_names_filter' in call_kwargs
        # Should only include tools in registry
        assert set(call_kwargs['tool_names_filter']) == {'search_code', 'read_file'}
        # Should NOT include list_files
        assert 'list_files' not in call_kwargs['tool_names_filter']

        # Verify that only tools from registry are returned
        # (list_files from mock should be filtered out in conversion)
        assert len(tool_instances) == 1  # Only search_code
        assert all(t.name in ['search_code', 'read_file'] for t in tool_instances)


class TestSmartReactAgent:
    """Tests for create_smart_react_agent function."""

    @patch('codemie.agents.smart_react_agent.config')
    @patch('codemie.agents.smart_react_agent.create_react_agent')
    def test_fallback_to_standard_agent(self, mock_create_react, mock_config):
        """Test that standard agent is used when below threshold."""
        mock_config.TOOL_SELECTION_THRESHOLD = 10

        from langchain_openai import ChatOpenAI

        model = Mock(spec=ChatOpenAI)

        tools = [search_code, read_file]  # Only 2 tools, below threshold

        create_smart_react_agent(model=model, tools=tools, tool_selection_enabled=True, tool_selection_limit=3)

        # Should call standard create_react_agent
        assert mock_create_react.called

    @patch('codemie.agents.smart_react_agent.create_react_agent')
    def test_create_sub_agent_passes_state_schema_like_the_standard_agent(self, mock_create_react):
        """CR-001: the smart-selection sub-agent must carry the gate's identities too, or the state schema drops
        ``codemie_call_identities`` and the stream falls back to raw ids on that path."""
        from codemie.agents import smart_react_agent as module
        from codemie.agents.tool_confirmation.call_identity import ConfirmationAgentState

        module._create_sub_agent(
            model=Mock(),
            available_tools=[search_code],
            prompt=None,
            response_format=None,
            name="a",
            parallel_tool_calls=None,
        )

        assert mock_create_react.call_args.kwargs["state_schema"] is ConfirmationAgentState

    @patch('codemie.agents.smart_react_agent.config')
    def test_smart_agent_with_structured_output(self, mock_config):
        """Test that smart agent preserves structured output capability."""
        mock_config.TOOL_SELECTION_THRESHOLD = 2

        from langchain_openai import ChatOpenAI

        model = Mock(spec=ChatOpenAI)

        tools = [get_weather, calculate, search_web]  # 3 tools, above threshold

        # Create agent with structured output
        agent = create_smart_react_agent(
            model=model,
            tools=tools,
            response_format=WeatherResponse,  # Structured output
            tool_selection_enabled=True,
            tool_selection_limit=2,
        )

        # Verify agent is created (graph compiled)
        assert agent is not None

    @patch('codemie.agents.smart_react_agent.config')
    def test_smart_agent_initialization_logging(self, mock_config):
        """Test that initialization logs appropriate messages."""
        mock_config.TOOL_SELECTION_THRESHOLD = 2

        from langchain_openai import ChatOpenAI

        model = Mock(spec=ChatOpenAI)

        tools = [search_code, read_file, list_files, get_weather, calculate]

        with patch('codemie.agents.smart_react_agent.logger') as mock_logger:
            create_smart_react_agent(model=model, tools=tools, tool_selection_enabled=True, tool_selection_limit=3)

            # Verify logging was called
            assert mock_logger.info.called


class TestLangGraphAgentIntegration:
    """Tests for LangGraphAgent integration with smart tool selection."""

    @patch('codemie.agents.langgraph_agent.config')
    def test_smart_tools_enabled_in_init(self, mock_config):
        """Test that smart tools can be enabled via __init__."""
        mock_config.TOOL_SELECTION_ENABLED = True
        mock_config.TOOL_SELECTION_LIMIT = 3
        mock_config.TOOL_SELECTION_THRESHOLD = 2

        # Would need to create a full LangGraphAgent instance with mocks
        # This is a placeholder for integration testing
        pass

    @patch('codemie.agents.langgraph_agent.config')
    @patch('codemie.agents.langgraph_agent.create_smart_react_agent')
    def test_init_agent_uses_smart_selection(self, mock_smart_agent, mock_config):
        """Test that init_agent uses smart selection when conditions are met."""
        mock_config.TOOL_SELECTION_ENABLED = True
        mock_config.TOOL_SELECTION_THRESHOLD = 2

        # This would require full LangGraphAgent setup
        # Placeholder for integration test
        pass


@pytest.mark.asyncio
class TestEndToEndSmartToolSelection:
    """End-to-end integration tests."""

    @patch('codemie.agents.smart_tool_selector.ToolkitLookupService.get_tools_by_query')
    @patch('codemie.agents.smart_react_agent.config')
    async def test_full_flow_with_tool_selection(self, mock_config, mock_get_tools):
        """Test complete flow from query to tool selection to execution."""
        from codemie_tools.base.models import Tool, ToolKit

        mock_config.TOOL_SELECTION_THRESHOLD = 2

        # Mock tool search results
        mock_toolkit = ToolKit(toolkit="code", tools=[Tool(name="search_code", description="Search code")])
        mock_get_tools.return_value = [mock_toolkit]

        # Create agent with many tools
        from langchain_openai import ChatOpenAI

        model = Mock(spec=ChatOpenAI)
        tools = [search_code, read_file, list_files, get_weather, calculate, search_web]

        agent = create_smart_react_agent(model=model, tools=tools, tool_selection_enabled=True, tool_selection_limit=2)

        assert agent is not None
        # Further testing would require mocking the full LangGraph execution


class TestDeterministicToolIdsAndHygiene:
    """Task 3 of EPMCDME-16463: ids survive a rebuild; no silent fallbacks; unique graph name."""

    def test_two_registries_from_same_tools_have_equal_ids(self):
        tools = [search_code, read_file, list_files]

        first = ToolRegistry(tools)
        second = ToolRegistry(tools)

        assert first.name_to_id == second.name_to_id
        assert set(first.registry) == set(second.registry)
        assert first.name_to_id["search_code"] == "search_code_"

    def test_toolkit_is_part_of_the_id(self):
        tool_obj = Mock()
        tool_obj.name = "t"
        tool_obj.metadata = {"toolkit": "git"}
        tool_obj.toolkit = "git"

        assert ToolRegistry([tool_obj]).name_to_id["t"] == "t_git"

    def test_two_tools_with_one_name_and_no_toolkit_both_stay_with_distinct_stable_ids(self):
        """AR-16: same-named tools without a toolkit (e.g. from two MCP servers) both stay selectable."""

        def same_name(description: str):
            tool_obj = Mock()
            tool_obj.name = "fetch"
            tool_obj.description = description
            tool_obj.metadata = {}
            tool_obj.toolkit = None
            return tool_obj

        tools = [same_name("first"), same_name("second")]

        first, second = ToolRegistry(tools), ToolRegistry(tools)

        assert len(first.registry) == 2
        assert [tool_obj.description for tool_obj in first.registry.values()] == ["first", "second"]
        assert list(first.registry) == list(second.registry)
        assert first.get_tools_by_ids(list(first.registry)) == tools

    def test_a_resumed_run_drops_a_selected_id_that_no_longer_resolves_as_a_fresh_run_does(self):
        from codemie.agents import smart_react_agent as module
        from codemie.agents.tool_confirmation.confirmation_gate import DECISIONS_CONFIG_KEY

        registry = ToolRegistry([search_code, read_file])
        workflow = module._build_smart_react_workflow(
            model=Mock(),
            tools=[search_code, read_file],
            tool_registry_obj=registry,
            tool_selector=Mock(),
            tool_selection_limit=2,
            prompt=None,
            response_format=None,
            name="a",
            parallel_tool_calls=None,
        )
        sub_agent = Mock()
        sub_agent.invoke.return_value = {"messages": []}
        resumed = {"configurable": {DECISIONS_CONFIG_KEY: {}}}
        with patch.object(module, "_create_sub_agent", return_value=sub_agent) as create:
            workflow.nodes["agent"].runnable.invoke({"selected_tool_ids": ["search_code_", "gone_"]}, resumed)

        assert create.call_args.kwargs["available_tools"] == [search_code]

    def test_an_ordinary_turn_keeps_the_resolved_tools_or_falls_back_to_all(self):
        from codemie.agents.smart_react_agent import _resolve_available_tools

        registry = ToolRegistry([search_code, read_file])
        selected = registry.name_to_id["search_code"]

        assert _resolve_available_tools([selected, "gone_"], [search_code, read_file], registry) == [search_code]
        assert _resolve_available_tools(["gone_"], [search_code, read_file], registry) == [search_code, read_file]

    def test_selected_ids_resolve_against_rebuilt_registry(self):
        from codemie.agents.smart_react_agent import _resolve_available_tools

        selected = ToolRegistry([search_code, read_file]).name_to_id["read_file"]
        rebuilt = ToolRegistry([search_code, read_file])

        assert _resolve_available_tools([selected], [search_code, read_file], rebuilt) == [read_file]

    @patch('codemie.agents.smart_react_agent.config')
    def test_smart_graph_gets_agent_name(self, mock_config):
        mock_config.TOOL_SELECTION_THRESHOLD = 2
        from langchain_openai import ChatOpenAI

        graph = create_smart_react_agent(
            model=Mock(spec=ChatOpenAI),
            tools=[search_code, read_file, list_files],
            name="my-unique-agent",
            tool_selection_enabled=True,
        )

        assert graph.name == "my-unique-agent"

    def test_agent_node_reraises_graph_interrupt_without_error_log(self):
        from langgraph.errors import GraphInterrupt
        from codemie.agents import smart_react_agent as module

        sub_agent = Mock()
        sub_agent.invoke.side_effect = GraphInterrupt()
        registry = ToolRegistry([search_code, read_file])
        with (
            patch.object(module, "_create_sub_agent", return_value=sub_agent),
            patch.object(module.logger, "error") as log_error,
            pytest.raises(GraphInterrupt),
        ):
            module._execute_agent_with_selected_tools(
                state={"selected_tool_ids": ["search_code_"]},
                model=Mock(),
                all_tools=[search_code, read_file],
                tool_registry_obj=registry,
                prompt=None,
                response_format=None,
                name="a",
                parallel_tool_calls=None,
            )

        log_error.assert_not_called()


def _make_numbered_tools(count: int) -> list:
    """Build N distinct tools so ranking and truncation can be observed."""
    from langchain_core.tools import StructuredTool

    return [
        StructuredTool.from_function(
            func=lambda query: query,
            name=f"numbered_tool_{i}",
            description=f"Numbered tool {i}",
        )
        for i in range(count)
    ]


class TestUncappedToolSelection:
    """Smart ON runtime selection: an explicit None limit is uncapped; omitted falls back to default_limit."""

    @patch('codemie.agents.smart_tool_selector.ToolkitLookupService.get_tools_by_query')
    def test_select_tools_without_limit_passes_unbounded_search_limit(self, mock_get_tools):
        from codemie_tools.base.models import Tool, ToolKit

        mock_get_tools.return_value = [ToolKit(toolkit="code", tools=[Tool(name="search_code", description="s")])]
        registry = ToolRegistry([search_code, read_file, list_files])
        selector = SmartToolSelector(registry.registry, default_limit=3)

        selector.select_tools(query="search code", limit=None)

        assert mock_get_tools.call_args.kwargs['limit'] is None

    @patch('codemie.agents.smart_tool_selector.ToolkitLookupService.get_tools_by_query')
    def test_select_tools_omitted_limit_uses_default_limit(self, mock_get_tools):
        mock_get_tools.return_value = []
        registry = ToolRegistry([search_code, read_file, list_files])
        selector = SmartToolSelector(registry.registry, default_limit=3)

        selector.select_tools(query="search code")

        assert mock_get_tools.call_args.kwargs['limit'] == 6  # default_limit * 2 search over-fetch

    @patch('codemie.agents.smart_tool_selector.ToolkitLookupService.get_tools_by_query')
    def test_select_tools_without_limit_returns_all_ranked_available_tools(self, mock_get_tools):
        from codemie_tools.base.models import Tool, ToolKit

        tools = _make_numbered_tools(12)
        mock_get_tools.return_value = [
            ToolKit(toolkit="numbered", tools=[Tool(name=t.name, description=t.description) for t in tools])
        ]
        registry = ToolRegistry(tools)
        selector = SmartToolSelector(registry.registry, default_limit=3)

        tool_ids, tool_instances = selector.select_tools(query="numbered", limit=None)

        assert [t.name for t in tool_instances] == [t.name for t in tools]
        assert len(tool_ids) == 12

    @patch('codemie.agents.smart_tool_selector.logger')
    @patch('codemie.agents.smart_tool_selector.ToolkitLookupService.get_tools_by_query')
    def test_uncapped_selection_respects_provider_ceiling(self, mock_get_tools, mock_logger):
        from codemie_tools.base.models import Tool, ToolKit

        tools = _make_numbered_tools(130)
        mock_get_tools.return_value = [
            ToolKit(toolkit="numbered", tools=[Tool(name=t.name, description=t.description) for t in tools])
        ]
        selector = SmartToolSelector(ToolRegistry(tools).registry, default_limit=3)

        _, tool_instances = selector.select_tools(query="numbered", limit=None)

        assert config.TOOL_SELECTION_MAX_BOUND_TOOLS == 128
        assert [t.name for t in tool_instances] == [t.name for t in tools[:128]]
        assert mock_get_tools.call_args.kwargs['limit'] is None
        warnings = [call.args[0] for call in mock_logger.warning.call_args_list]
        assert any("Dropped=2" in message for message in warnings)

    def test_none_limit_fallback_is_bounded_default(self):
        from codemie.agents.smart_react_agent import _select_tools_for_message

        registry = ToolRegistry([search_code, read_file, list_files, get_weather])
        selector = SmartToolSelector(registry.registry, default_limit=2)
        last_message = Mock(content="anything")

        with (
            patch('codemie.agents.smart_tool_selector.ToolkitLookupService.get_tools_by_query', return_value=[]),
            patch(
                'codemie.agents.smart_tool_selector.ToolkitLookupService.indexed_tool_names',
                return_value=frozenset(t.name for t in registry.tools),
            ),
            patch.object(selector, 'get_default_tools', wraps=selector.get_default_tools) as spy_defaults,
        ):
            tool_ids, tool_instances = _select_tools_for_message(
                last_message=last_message,
                tool_selector=selector,
                tool_selection_limit=None,
                message_history=[],
            )

        spy_defaults.assert_called_once_with(count=2)
        assert len(tool_instances) == 2

    @staticmethod
    def _select_uncapped(selector, indexed, ranked_names, limit=None):
        from codemie_tools.base.models import Tool, ToolKit

        from codemie.agents.smart_react_agent import _select_tools_for_message

        ranked = [ToolKit(toolkit="ranked", tools=[Tool(name=n, description=n) for n in ranked_names])]
        with (
            patch('codemie.agents.smart_tool_selector.ToolkitLookupService.get_tools_by_query', return_value=ranked),
            patch(
                'codemie.agents.smart_tool_selector.ToolkitLookupService.indexed_tool_names',
                return_value=indexed,
            ),
        ):
            _, tool_instances = _select_tools_for_message(
                last_message=Mock(content="q"),
                tool_selector=selector,
                tool_selection_limit=limit,
                message_history=[],
            )
        return [t.name for t in tool_instances]

    def test_uncapped_selection_keeps_unindexed_tools_bound(self):
        """KB, MCP, skill and user-input tools are absent from the index, so a lookup can never return them."""

        def tool(name):
            return StructuredTool.from_function(func=lambda: name, name=name, description=name)

        registry = ToolRegistry([tool("get_wiki"), tool("search_kb_team_docs"), tool("mcp_jira_search"), tool("skill")])
        selector = SmartToolSelector(registry.registry, default_limit=3)

        names = self._select_uncapped(selector, frozenset({"get_wiki"}), ["get_wiki"])

        assert set(names) == {"get_wiki", "search_kb_team_docs", "mcp_jira_search", "skill"}

    def test_unindexed_tools_bound_even_when_nothing_is_ranked(self):
        def tool(name):
            return StructuredTool.from_function(func=lambda: name, name=name, description=name)

        registry = ToolRegistry([tool("get_wiki"), tool("skill")])
        selector = SmartToolSelector(registry.registry, default_limit=1)

        names = self._select_uncapped(selector, frozenset({"get_wiki"}), [])

        assert "skill" in names

    def test_unindexed_tools_take_slots_ahead_of_ranked_tools_at_the_ceiling(self):
        def tool(name):
            return StructuredTool.from_function(func=lambda: name, name=name, description=name)

        ranked_tools = _make_numbered_tools(config.TOOL_SELECTION_MAX_BOUND_TOOLS)
        registry = ToolRegistry([*ranked_tools, tool("skill")])
        selector = SmartToolSelector(registry.registry, default_limit=3)

        names = self._select_uncapped(selector, frozenset(t.name for t in ranked_tools), [t.name for t in ranked_tools])

        assert len(names) == config.TOOL_SELECTION_MAX_BOUND_TOOLS
        assert names[0] == "skill"
        assert ranked_tools[-1].name not in names

    def test_user_input_tool_ranks_after_assistant_tools_and_before_ranked_tools(self):
        def tool(name):
            return StructuredTool.from_function(func=lambda: name, name=name, description=name)

        ranked_tools = _make_numbered_tools(config.TOOL_SELECTION_MAX_BOUND_TOOLS)
        # request_user_input is registered before the assistant's own tools, yet must come after them.
        registry = ToolRegistry([*ranked_tools, tool("request_user_input"), tool("skill"), tool("mcp_jira_search")])
        selector = SmartToolSelector(registry.registry, default_limit=3)

        names = self._select_uncapped(selector, frozenset(t.name for t in ranked_tools), [t.name for t in ranked_tools])

        assert names[:3] == ["skill", "mcp_jira_search", "request_user_input"]
        assert names[3] == ranked_tools[0].name
        assert len(names) == config.TOOL_SELECTION_MAX_BOUND_TOOLS

    def test_ceiling_reports_dropped_tools_once_without_details(self):
        ranked_tools = _make_numbered_tools(config.TOOL_SELECTION_MAX_BOUND_TOOLS + 2)
        names = [t.name for t in ranked_tools]
        notified = Mock()
        selector = SmartToolSelector(ToolRegistry(ranked_tools).registry, default_limit=3, on_tools_dropped=notified)

        self._select_uncapped(selector, frozenset(names), names)
        self._select_uncapped(selector, frozenset(names), names)

        notified.assert_called_once_with()

    def test_selection_within_the_ceiling_reports_nothing(self):
        ranked_tools = _make_numbered_tools(5)
        names = [t.name for t in ranked_tools]
        notified = Mock()
        selector = SmartToolSelector(ToolRegistry(ranked_tools).registry, default_limit=3, on_tools_dropped=notified)

        self._select_uncapped(selector, frozenset(names), names)

        notified.assert_not_called()

    def test_failing_notice_callback_does_not_break_selection(self):
        ranked_tools = _make_numbered_tools(config.TOOL_SELECTION_MAX_BOUND_TOOLS + 1)
        names = [t.name for t in ranked_tools]
        selector = SmartToolSelector(
            ToolRegistry(ranked_tools).registry, default_limit=3, on_tools_dropped=Mock(side_effect=RuntimeError)
        )

        selected = self._select_uncapped(selector, frozenset(names), names)

        assert len(selected) == config.TOOL_SELECTION_MAX_BOUND_TOOLS

    def test_selection_is_kept_when_the_index_content_is_unknown(self):
        registry = ToolRegistry([search_code, read_file])
        selector = SmartToolSelector(registry.registry, default_limit=3)

        names = self._select_uncapped(selector, None, ["search_code"])

        assert names == ["search_code"]

    def test_capped_selection_does_not_add_unindexed_tools(self):
        def tool(name):
            return StructuredTool.from_function(func=lambda: name, name=name, description=name)

        registry = ToolRegistry([tool("get_wiki"), tool("skill")])
        selector = SmartToolSelector(registry.registry, default_limit=3)

        names = self._select_uncapped(selector, frozenset({"get_wiki"}), ["get_wiki"], limit=1)

        assert names == ["get_wiki"]

    @patch('codemie.agents.smart_tool_selector.ToolkitLookupService.get_tools_by_query')
    def test_select_tools_zero_limit_means_default_limit(self, mock_get_tools):
        mock_get_tools.return_value = []
        registry = ToolRegistry([search_code, read_file, list_files])
        selector = SmartToolSelector(registry.registry, default_limit=3)

        selector.select_tools(query="search code", limit=0)

        # An explicit 0 keeps its pre-smart meaning ("no limit given"): the default count, never a zero search.
        assert mock_get_tools.call_args.kwargs['limit'] == 6

    @pytest.mark.parametrize("limit", [0, None], ids=["zero", "uncapped-none"])
    def test_smart_react_agent_zero_limit_gets_bounded_default_count(self, limit):
        # None is what LangGraphAgent forwards under Smart ON; the fallback count must still be bounded.
        with patch('codemie.agents.smart_react_agent.SmartToolSelector') as selector_cls:
            create_smart_react_agent(
                model=Mock(),
                tools=_make_numbered_tools(5),
                tool_selection_enabled=True,
                tool_selection_limit=limit,
            )

        assert selector_cls.call_args.kwargs['default_limit'] == config.TOOL_SELECTION_LIMIT

    def test_none_limit_reaches_select_tools_uncapped_on_selection_node(self):
        from codemie.agents.smart_react_agent import _execute_tool_selection

        registry = ToolRegistry([search_code, read_file, list_files, get_weather])
        selector = SmartToolSelector(registry.registry, default_limit=2)
        state = {"messages": [Mock(content="search code")]}

        with patch.object(selector, 'select_tools', return_value=([], [])) as spy_select:
            _execute_tool_selection(state=state, tool_selector=selector, tool_selection_limit=None)

        assert spy_select.call_args.kwargs['limit'] is None

    def test_none_limit_empty_message_fallback_uses_bounded_default_count(self):
        from codemie.agents.smart_react_agent import _execute_tool_selection

        registry = ToolRegistry([search_code, read_file, list_files, get_weather])
        selector = SmartToolSelector(registry.registry, default_limit=2)

        with patch.object(selector, 'get_default_tools', wraps=selector.get_default_tools) as spy_defaults:
            _execute_tool_selection(state={"messages": []}, tool_selector=selector, tool_selection_limit=None)

        spy_defaults.assert_called_once_with(count=2)


def _wire_es_lookup(mocker, tools):
    """Mock only the embeddings, llm and ES client; the real lookup and SearchAndRerankTool run on top."""
    llm = mocker.patch("codemie.service.search_and_rerank.tool.llm_service")
    llm.default_embedding_model = "test-embedding-model"
    llm.get_embedding_deployment_name.return_value = "test-embedding-deployment"
    embeddings = mocker.patch("codemie.service.search_and_rerank.tool.get_embeddings_model")
    embeddings.return_value.embed_query.return_value = [0.1, 0.2]
    hits = [
        {
            "_source": {
                "text": t.name,
                "metadata": {"name": t.name, "toolkit": "numbered", "description": t.description},
            },
            "_score": 1.0 - i / 100,
            "_id": str(i),
        }
        for i, t in enumerate(tools)
    ]
    es_mock = mocker.patch("codemie.service.search_and_rerank.SearchAndRerankBase.es", new_callable=mocker.PropertyMock)
    es_mock.return_value.search.return_value = {"hits": {"hits": hits}}
    lookup_config = mocker.patch("codemie.service.tools.toolkit_lookup_service.config")
    lookup_config.TOOL_SELECTION_ENABLED = True
    lookup_config.TOOLS_INDEX_NAME = "codemie_tools"
    return es_mock


def _builder_derived_limit(*, smart_on: bool):
    """The tool selection limit the agent builder derives from the smart flag (the single source of the rule)."""
    agent_kwargs = {}
    assistant = MagicMock()
    assistant.tool_permissions = None
    request = MagicMock()
    request.tool_call_policy = None
    LangGraphAssistantBuilder.configure_agent_kwargs(
        agent_kwargs=agent_kwargs,
        assistant=assistant,
        user=MagicMock(),
        request=request,
        request_uuid="uuid-limit",
        thread_generator=MagicMock(),
        llm_model="gpt-4",
        smart_tool_selection_enabled=smart_on,
        resolved_policy=ResolvedToolPolicy(ToolCallPolicy.AUTO_APPROVE, False),
        build_context=SubagentBuildContext(),
        create_subagent_executors=lambda **_: [],
        get_subagent_descriptions=lambda a, u: {},
    )
    return agent_kwargs["tool_selection_limit"]


class TestSmartModeAcceptance:
    """Acceptance matrix for the Smart Tools runtime contract (EPMCDME-9163)."""

    def test_smart_on_uses_dynamic_runtime_unbounded_selection(self, mocker):
        tools = _make_numbered_tools(12)
        es_mock = _wire_es_lookup(mocker, tools)
        registry = ToolRegistry(tools)
        selector = SmartToolSelector(registry.registry, default_limit=config.TOOL_SELECTION_LIMIT)

        limit = _builder_derived_limit(smart_on=True)
        _, selected = selector.select_tools(query="find numbered tools", limit=limit)

        assert limit is None
        assert [t.name for t in selected] == [t.name for t in tools]
        assert es_mock.return_value.search.call_args_list[0][1]["knn"]["k"] == SearchAndRerankTool.MAX_KNN_CANDIDATES

    def test_smart_off_uses_legacy_manual_behavior(self, mocker):
        tools = _make_numbered_tools(12)
        es_mock = _wire_es_lookup(mocker, tools)
        registry = ToolRegistry(tools)
        selector = SmartToolSelector(registry.registry, default_limit=config.TOOL_SELECTION_LIMIT)

        limit = _builder_derived_limit(smart_on=False)
        _, selected = selector.select_tools(query="find numbered tools", limit=limit)

        assert limit == config.TOOL_SELECTION_LIMIT
        assert [t.name for t in selected] == [t.name for t in tools[: config.TOOL_SELECTION_LIMIT]]
        # Legacy over-fetch: search_limit = limit * 2 and KNN k = search_limit * KNN_MULTIPLIER.
        assert es_mock.return_value.search.call_args_list[0][1]["knn"]["k"] == limit * 2 * 3
