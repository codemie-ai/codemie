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
Test Area: Tool Node Context Handling

Tests for ToolNode context handling, argument resolution, execution flow,
and tool-specific logic including MCP server integration.

This module tests the following critical functionality:
- Tool argument resolution from context store
- Tool execution with task dict in iterations
- JSON pointer extraction from results
- MCP server tool execution
- Pydantic argument validation
- Missing argument handling
- Context store update with tool output
- Dynamic value resolution in tool response
- Virtual assistant cleanup
- Output post-processing with Pydantic models
"""

import pytest
import json
from unittest.mock import Mock, patch, MagicMock
from pydantic import BaseModel
from typing import Optional

from codemie_tools.base.codemie_tool import CodeMieTool

from codemie.workflows.nodes.tool_node import ToolNode
from codemie.workflows.constants import (
    CONTEXT_STORE_VARIABLE,
    MESSAGES_VARIABLE,
    FIRST_STATE_IN_ITERATION,
    TASK_KEY,
)
from codemie.core.workflow_models import WorkflowNextState, WorkflowState, WorkflowConfig, WorkflowTool
from codemie.rest_api.models.assistant import MCPServerDetails
from codemie.service.mcp.client import MCPConnectClient
from codemie.service.mcp.models import MCPServerConfig, MCPToolContentItem, MCPToolInvocationResponse
from codemie.service.mcp.toolkit import MCPTool


class _NoArgs(BaseModel):
    pass


class _RealStepTool(CodeMieTool):
    """A real CodeMieTool, so the real apply_tokens_limit runs."""

    name: str = "test_tool"
    description: str = "real tool for tool node tests"
    args_schema: type[BaseModel] = _NoArgs
    output: str = ""

    def execute(self, *args, **kwargs):
        return self.output


LONG_TEXT = "alpha beta gamma delta " * 9000


@pytest.fixture
def mock_workflow_execution_service():
    """Create mock WorkflowExecutionService."""
    service = Mock()
    service.start_state = Mock(return_value="state_123")
    service.finish_state = Mock()
    return service


@pytest.fixture
def mock_thought_queue():
    """Create mock ThoughtQueue."""
    return Mock()


@pytest.fixture
def mock_callbacks():
    """Create mock callbacks."""
    callback = Mock()
    callback.on_node_start = Mock()
    callback.on_node_end = Mock()
    return [callback]


@pytest.fixture
def mock_user():
    """Create mock User."""
    user = Mock()
    user.id = "user_123"
    user.username = "test_user"
    return user


@pytest.fixture
def mock_tool_config():
    """Create mock WorkflowTool configuration."""
    tool_config = Mock(spec=WorkflowTool)
    tool_config.id = "tool_1"
    tool_config.tool = "test_tool"
    tool_config.tool_args = {"arg1": "value1", "arg2": "{dynamic_value}"}
    tool_config.mcp_server = None
    tool_config.tool_result_json_pointer = None
    tool_config.resolve_dynamic_values_in_response = False
    tool_config.input_key = None
    tool_config.tokens_size_limit = None
    tool_config.integration_alias = None
    tool_config.pass_user_input = False
    return tool_config


@pytest.fixture
def mock_workflow_config(mock_tool_config):
    """Create mock WorkflowConfig."""
    config = Mock(spec=WorkflowConfig)
    config.project = "test_project"
    config.tools = [mock_tool_config]
    config.is_global = False
    config.created_by = None
    return config


@patch("codemie.workflows.nodes.tool_node.process_values")
def test_tc_tnc_001_tool_argument_resolution_from_context(
    mock_process_values,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
):
    """
    TC_TNC_001: Tool Argument Resolution from Context

    Verify dynamic value resolution in tool arguments from context store.
    """
    # Arrange
    mock_process_values.return_value = {"arg1": "value1", "arg2": "resolved_value"}

    state_schema = {
        CONTEXT_STORE_VARIABLE: {"dynamic_value": "resolved_value"},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    # Act
    result = node._get_tool_args(
        tool_args={"arg1": "value1", "arg2": "{dynamic_value}"},
        state_schema=state_schema,
    )

    # Assert
    assert result == {"arg1": "value1", "arg2": "resolved_value"}
    mock_process_values.assert_called_once()


def test_tc_tnc_002_tool_execution_with_task_dict(
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
):
    """
    TC_TNC_002: Tool Execution with Task Dict

    Test FIRST_STATE_IN_ITERATION with task dict values.
    """
    # Arrange
    state_schema = {
        CONTEXT_STORE_VARIABLE: {"base_key": "base_value"},
        MESSAGES_VARIABLE: [],
        FIRST_STATE_IN_ITERATION: True,
        TASK_KEY: {"item_name": "item_1", "item_id": 42},
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    with patch("codemie.workflows.nodes.tool_node.process_values") as mock_process_values:
        mock_process_values.return_value = {"arg1": "item_1", "arg2": "42"}

        # Act
        node._get_tool_args(
            tool_args={"arg1": "{item_name}", "arg2": "{item_id}"},
            state_schema=state_schema,
        )

        # Assert - process_values should receive context with both base and task dict
        call_args = mock_process_values.call_args
        context = call_args[0][1]  # Second argument is the context dict
        assert "base_key" in context
        assert "item_name" in context
        assert "item_id" in context


@patch("codemie.workflows.nodes.tool_node.UnwrappingJsonPointerEvaluator")
def test_tc_tnc_003_tool_with_json_pointer_extraction(
    mock_evaluator,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
    mock_tool_config,
):
    """
    TC_TNC_003: Tool with JSON Pointer Extraction

    Extract specific path from tool result.
    """
    # Arrange
    mock_tool_config.tool_result_json_pointer = "/data/result"
    mock_evaluator.get_node_by_pointer = Mock(return_value="extracted_value")

    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    tool_output = {"data": {"result": "extracted_value", "other": "ignored"}}

    # Act
    result = node.post_process_output(state_schema, "task", tool_output)

    # Assert
    mock_evaluator.get_node_by_pointer.assert_called_once()
    assert result == "extracted_value"


@patch("codemie.workflows.nodes.tool_node.MCPToolkitService")
@patch("codemie.workflows.nodes.tool_node.config")
def test_tc_tnc_004_tool_with_mcp_server(
    mock_config,
    mock_mcp_toolkit_service,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
    mock_tool_config,
):
    """
    TC_TNC_004: Tool with MCP Server

    Test MCP tool execution flow.
    """
    # Arrange
    mock_config.MCP_CONNECT_ENABLED = True

    mcp_server = Mock(spec=MCPServerDetails)
    mcp_server.name = "test_mcp"
    mcp_server.enabled = True
    mcp_server.config = Mock()
    mcp_server.config.single_usage = False

    mock_tool_config.mcp_server = mcp_server

    # Mock MCP tool
    mock_mcp_tool = Mock()
    mock_mcp_tool.name = "test_tool"
    mock_mcp_tool.args_schema = {"properties": {"arg1": {"type": "string"}}}
    mock_mcp_tool.execute = Mock(return_value="MCP tool result")
    mock_mcp_tool.apply_tokens_limit = Mock(return_value="MCP tool result")

    mock_mcp_toolkit_service.get_mcp_server_tools = Mock(return_value=[mock_mcp_tool])

    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute MCP tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
        tool_args={"arg1": "test"},
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    # Act
    result = node._execute_mcp_tool(state_schema)

    # Assert
    assert result == "MCP tool result"
    mock_mcp_toolkit_service.get_mcp_server_tools.assert_called_once()
    mock_mcp_tool.execute.assert_called_once()


@patch("codemie.workflows.nodes.tool_node.MCPToolkitService")
@patch("codemie.workflows.nodes.tool_node.config")
def test_tc_tnc_004b_mcp_tool_standalone_without_url_raises(
    mock_config,
    mock_mcp_toolkit_service,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
    mock_tool_config,
):
    """Standalone with MCP Connect enabled but no URL must raise the same error as a disabled flag."""
    # Arrange
    mock_config.STANDALONE = True
    mock_config.MCP_CONNECT_ENABLED = True
    mock_config.MCP_CONNECT_URL = ""

    mcp_server = Mock(spec=MCPServerDetails)
    mcp_server.name = "test_mcp"
    mcp_server.enabled = True
    mcp_server.config = Mock()
    mcp_server.config.single_usage = False

    mock_tool_config.mcp_server = mcp_server

    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute MCP tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
        tool_args={"arg1": "test"},
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    # Act / Assert
    with pytest.raises(ValueError, match="MCP Connect is not available in configuration"):
        node._execute_mcp_tool(state_schema)
    mock_mcp_toolkit_service.get_mcp_server_tools.assert_not_called()


@pytest.mark.parametrize(
    "standalone,mcp_enabled,mcp_url,should_raise",
    [
        # Non-standalone ignores the URL entirely: reduces to today's MCP_CONNECT_ENABLED check.
        (False, True, "", False),
        (False, False, "http://mcp-connect:3000", True),
        # Standalone with the flag off raises regardless of the URL.
        (True, False, "http://mcp-connect:3000", True),
    ],
)
@patch("codemie.workflows.nodes.tool_node.MCPToolkitService")
@patch("codemie.workflows.nodes.tool_node.config")
def test_tc_tnc_004c_mcp_tool_availability_matrix(
    mock_config,
    mock_mcp_toolkit_service,
    standalone,
    mcp_enabled,
    mcp_url,
    should_raise,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
    mock_tool_config,
):
    """mcp_connect_available gates _execute_mcp_tool identically at every standalone x
    MCP_CONNECT_ENABLED x MCP_CONNECT_URL combination not already covered above."""
    # Arrange
    mock_config.STANDALONE = standalone
    mock_config.MCP_CONNECT_ENABLED = mcp_enabled
    mock_config.MCP_CONNECT_URL = mcp_url

    mcp_server = Mock(spec=MCPServerDetails)
    mcp_server.name = "test_mcp"
    mcp_server.enabled = True
    mcp_server.config = Mock()
    mcp_server.config.single_usage = False

    mock_tool_config.mcp_server = mcp_server

    mock_mcp_tool = Mock()
    mock_mcp_tool.name = "test_tool"
    mock_mcp_tool.args_schema = {"properties": {"arg1": {"type": "string"}}}
    mock_mcp_tool.execute = Mock(return_value="MCP tool result")
    mock_mcp_tool.apply_tokens_limit = Mock(return_value="MCP tool result")

    mock_mcp_toolkit_service.get_mcp_server_tools = Mock(return_value=[mock_mcp_tool])

    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute MCP tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
        tool_args={"arg1": "test"},
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    # Act / Assert
    if should_raise:
        with pytest.raises(ValueError, match="MCP Connect is not available in configuration"):
            node._execute_mcp_tool(state_schema)
        mock_mcp_toolkit_service.get_mcp_server_tools.assert_not_called()
    else:
        result = node._execute_mcp_tool(state_schema)
        assert result == "MCP tool result"
        mock_mcp_toolkit_service.get_mcp_server_tools.assert_called_once()


def test_tc_tnc_005_tool_argument_validation(
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
):
    """
    TC_TNC_005: Tool Argument Validation

    Test Pydantic validation of tool arguments.
    """

    # Arrange
    class ToolArgsModel(BaseModel):
        name: str
        count: int

    mock_tool = Mock()
    mock_tool.args_schema = ToolArgsModel
    mock_tool.execute = Mock(return_value="success")
    mock_tool.apply_tokens_limit = Mock(return_value="success")

    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
        tool_args={"name": "test", "count": 5},
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    # Act
    with patch("codemie.workflows.nodes.tool_node.process_values") as mock_process_values:
        mock_process_values.return_value = {"name": "test", "count": 5}
        result = node._execute_tool_with_args(mock_tool, state_schema)

    # Assert
    assert result == "success"
    mock_tool.execute.assert_called_once_with(name="test", count=5)


def test_tc_tnc_006_tool_with_missing_arguments(
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
):
    """
    TC_TNC_006: Tool with Missing Arguments

    Verify None values for missing parameters.
    """

    # Arrange
    class ToolArgsModel(BaseModel):
        required_arg: str
        optional_arg: str | None = None

    mock_tool = Mock()
    mock_tool.args_schema = ToolArgsModel
    mock_tool.execute = Mock(return_value="success")
    mock_tool.apply_tokens_limit = Mock(return_value="success")

    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
        tool_args=None,  # No args provided
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    # Act
    with patch("codemie.workflows.nodes.tool_node.process_values") as mock_process_values:
        mock_process_values.return_value = {"required_arg": None, "optional_arg": None}

        # The function should handle None values gracefully
        # Since all values are None, validation is skipped
        result = node._execute_tool_with_args(mock_tool, state_schema)

    # Assert
    # Tool should be executed with empty dict (only non-None values passed)
    assert result == "success"


@patch("codemie.workflows.nodes.tool_node.ToolsService")
@patch("codemie.workflows.nodes.tool_node.ToolkitService")
def test_tc_tnc_007_tool_context_store_update(
    mock_toolkit_service,
    mock_tools_service,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
):
    """
    TC_TNC_007: Tool Context Store Update

    Verify tool output added to context store when store_in_context=True.
    """
    # Arrange
    # Mock the services to avoid database calls
    mock_tools_service.return_value.find_by_id.return_value = None
    mock_toolkit_service.return_value.find_by_project.return_value = []

    state_schema = {
        CONTEXT_STORE_VARIABLE: {"existing": "data"},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(
            state_id="next",
            store_in_context=True,
            include_in_llm_history=False,
        ),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    # Mock _is_execution_aborted to assume execution is active (not aborted)
    with patch.object(node, "_is_execution_aborted", return_value=False):
        with patch.object(node, "_execute_regular_tool", return_value={"new_key": "new_value"}):
            # Act
            result = node(state_schema)

    # Assert
    # Tool node returns only new values in context store (when store_in_context=True)
    # Existing context is not automatically preserved (done by LangGraph state reducer)
    context_store = result[CONTEXT_STORE_VARIABLE]
    assert "new_key" in context_store
    assert context_store.get("new_key") == "new_value"


@patch("codemie.workflows.nodes.tool_node.process_string")
def test_tc_tnc_008_tool_with_resolve_dynamic_values_in_response(
    mock_process_string,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
    mock_tool_config,
):
    """
    TC_TNC_008: Tool with resolve_dynamic_values_in_response

    Test dynamic value resolution in tool response.
    """
    # Arrange
    mock_tool_config.resolve_dynamic_values_in_response = True
    mock_process_string.return_value = "Response with user_name: Alice"

    state_schema = {
        CONTEXT_STORE_VARIABLE: {"user_name": "Alice"},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    tool_output = "Response with user_name: {user_name}"

    # Act
    result = node.post_process_output(state_schema, "task", tool_output)

    # Assert
    assert result == "Response with user_name: Alice"
    mock_process_string.assert_called_once()


@patch("codemie.workflows.nodes.tool_node.VirtualAssistantService")
@patch("codemie.workflows.nodes.tool_node.ToolkitService")
@patch("codemie.workflows.nodes.tool_node.ToolsService")
def test_tc_tnc_009_tool_virtual_assistant_cleanup(
    mock_tools_service,
    mock_toolkit_service,
    mock_virtual_assistant_service,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
):
    """
    TC_TNC_009: Tool Virtual Assistant Cleanup

    Verify virtual assistant deleted after execution.
    """
    # Arrange
    mock_assistant = Mock()
    mock_assistant.id = "assistant_temp_123"
    mock_virtual_assistant_service.create_from_tool_config = Mock(return_value=mock_assistant)

    mock_tool = Mock()
    mock_tool.args_schema = {}
    mock_tool.execute = Mock(return_value="tool result")
    mock_tool.apply_tokens_limit = Mock(return_value="tool result")
    mock_tools_service.find_tool_from_config = Mock(return_value=mock_tool)

    mock_toolkit_service.get_toolkit_methods = Mock(return_value=[])

    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    with patch("codemie.workflows.nodes.tool_node.process_values", return_value={}):
        # Act
        node._execute_regular_tool(state_schema)

    # Assert
    # Virtual assistant should be deleted after execution
    mock_virtual_assistant_service.delete.assert_called_once_with("assistant_temp_123")


@patch("codemie.workflows.nodes.tool_node.VirtualAssistantService")
@patch("codemie.workflows.nodes.tool_node.ToolkitService")
@patch("codemie.workflows.nodes.tool_node.ToolsService")
@patch("codemie.workflows.nodes.tool_node.build_unique_file_objects_list")
def test_tc_tnc_011_file_name_builds_file_objects_and_passes_to_find_tool(
    mock_build_files,
    mock_tools_service,
    mock_toolkit_service,
    mock_virtual_assistant_service,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
):
    """
    TC_TNC_011: file_name on ToolNode injects file_objects into tool after construction

    When ToolNode has file_name set, _execute_regular_tool must:
    1. Call build_unique_file_objects_list with that file_name and execution_id
    2. Assign file_objects directly to tool.input_files — the only reliable path,
       since CodeExecutorTool.__init__ always calls CodeExecutorConfig.from_env()
       and the toolkit fallback path has no access to file_objects.
    """
    # Arrange
    fake_file_objects = [MagicMock()]
    mock_build_files.return_value = fake_file_objects

    mock_assistant = Mock()
    mock_assistant.id = "assistant_123"
    mock_virtual_assistant_service.create_from_tool_config.return_value = mock_assistant

    mock_tool = Mock()
    mock_tool.args_schema = {}
    mock_tool.execute.return_value = "result"
    mock_tool.apply_tokens_limit = Mock(return_value="result")
    mock_tools_service.find_tool_from_config.return_value = mock_tool
    mock_toolkit_service.get_toolkit_methods.return_value = []

    state_schema = {CONTEXT_STORE_VARIABLE: {}, MESSAGES_VARIABLE: []}

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
        file_names=["report.xlsx"],
    )

    with patch("codemie.workflows.nodes.tool_node.process_values", return_value={}):
        # Act
        node._execute_regular_tool(state_schema)

    # Assert: file objects built with correct args
    mock_build_files.assert_called_once_with(
        file_names=["report.xlsx"],
        conversation_id="exec_123",
    )
    # Assert: file objects assigned directly to tool
    assert mock_tool.input_files == fake_file_objects


@patch("codemie.workflows.nodes.tool_node.VirtualAssistantService")
@patch("codemie.workflows.nodes.tool_node.ToolkitService")
@patch("codemie.workflows.nodes.tool_node.ToolsService")
@patch("codemie.workflows.nodes.tool_node.build_unique_file_objects_list")
def test_tc_tnc_012_no_file_name_passes_none_file_objects_to_find_tool(
    mock_build_files,
    mock_tools_service,
    mock_toolkit_service,
    mock_virtual_assistant_service,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
):
    """
    TC_TNC_012: No file_name — file_objects=None forwarded, build_unique_file_objects_list not called

    When ToolNode has no file_name, find_tool_from_config receives file_objects=None
    and build_unique_file_objects_list is never invoked.
    """
    # Arrange
    mock_assistant = Mock()
    mock_assistant.id = "assistant_123"
    mock_virtual_assistant_service.create_from_tool_config.return_value = mock_assistant

    mock_tool = Mock()
    mock_tool.args_schema = {}
    mock_tool.execute.return_value = "result"
    mock_tool.apply_tokens_limit = Mock(return_value="result")
    mock_tools_service.find_tool_from_config.return_value = mock_tool
    mock_toolkit_service.get_toolkit_methods.return_value = []

    state_schema = {CONTEXT_STORE_VARIABLE: {}, MESSAGES_VARIABLE: []}

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
        # no file_name
    )

    with patch("codemie.workflows.nodes.tool_node.process_values", return_value={}):
        # Act
        node._execute_regular_tool(state_schema)

    # Assert: builder not called, None forwarded
    mock_build_files.assert_not_called()
    _, kwargs = mock_tools_service.find_tool_from_config.call_args
    assert kwargs.get("file_objects") is None


def test_tc_tnc_010_tool_output_post_processing_pydantic(
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
):
    """
    TC_TNC_010: Tool Output Post-Processing

    Test Pydantic model serialization.
    """

    # Arrange
    class ToolOutputModel(BaseModel):
        status: str
        data: dict

    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    tool_output = ToolOutputModel(status="success", data={"key": "value"})

    # Act
    result = node.post_process_output(state_schema, "task", tool_output)

    # Assert
    # Output should be JSON string
    assert isinstance(result, str)
    parsed = json.loads(result)
    assert parsed["status"] == "success"
    assert parsed["data"]["key"] == "value"


@patch("codemie.workflows.nodes.tool_node.MCPToolkitService")
@patch("codemie.workflows.nodes.tool_node.config")
def test_tc_tnc_013_mcp_tool_node_enforces_tokens_size_limit(
    mock_config,
    mock_mcp_toolkit_service,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
    mock_tool_config,
):
    """
    TC_TNC_013: MCP Tool Node Enforces Tokens Size Limit

    Verify that apply_tokens_limit is called after tool.execute() in ToolNode,
    and that the truncated output is returned when the tool output exceeds the limit.
    """
    # Arrange
    mock_config.MCP_CONNECT_ENABLED = True

    mcp_server = Mock(spec=MCPServerDetails)
    mcp_server.name = "test_mcp"
    mcp_server.enabled = True
    mcp_server.config = Mock()
    mcp_server.config.single_usage = False

    mock_tool_config.mcp_server = mcp_server

    class _McpArgs(BaseModel):
        arg1: Optional[str] = None

    mcp_tool = MCPTool(
        name="test_tool",
        description="real MCP tool",
        mcp_client=MagicMock(spec=MCPConnectClient),
        mcp_server_config=MCPServerConfig(command="npx", args=[]),
        args_schema=_McpArgs,
    )
    response = MCPToolInvocationResponse(content=[MCPToolContentItem(type="text", text=LONG_TEXT)])
    mock_mcp_toolkit_service.get_mcp_server_tools = Mock(return_value=[mcp_tool])

    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute MCP tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
        tool_args={"arg1": "test"},
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    # Act
    with patch.object(MCPTool, "execute", return_value=response):
        result = node._execute_mcp_tool(state_schema)

    # Assert — the default MCP limit applies through the real MCPTool
    assert result.startswith("Tool output is truncated.")
    assert len(result) < len(LONG_TEXT)


@patch("codemie.workflows.nodes.tool_node.VirtualAssistantService")
@patch("codemie.workflows.nodes.tool_node.ToolkitService")
@patch("codemie.workflows.nodes.tool_node.ToolsService")
def test_tc_tnc_014_regular_tool_node_no_limit_when_not_configured(
    mock_tools_service,
    mock_toolkit_service,
    mock_virtual_assistant_service,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
):
    """
    TC_TNC_014: Regular Tool Node Does Not Apply Token Limit When Not Configured

    Verify that apply_tokens_limit is NOT called for regular (non-MCP) tools when
    WorkflowTool.tokens_size_limit is None (the default). The raw tool output
    must be returned unmodified.
    """
    # Arrange
    mock_assistant = Mock()
    mock_assistant.id = "assistant_temp_123"
    mock_virtual_assistant_service.create_from_tool_config = Mock(return_value=mock_assistant)

    large_output = LONG_TEXT

    mock_tool = _RealStepTool(output=large_output)
    mock_tools_service.find_tool_from_config = Mock(return_value=mock_tool)
    mock_toolkit_service.get_toolkit_methods = Mock(return_value=[])

    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    with patch("codemie.workflows.nodes.tool_node.process_values", return_value={}):
        # Act
        result = node._execute_regular_tool(state_schema)

    # Assert — raw output is returned byte-identical when no step limit is set
    assert result == large_output


@patch("codemie.workflows.nodes.tool_node.VirtualAssistantService")
@patch("codemie.workflows.nodes.tool_node.ToolkitService")
@patch("codemie.workflows.nodes.tool_node.ToolsService")
def test_tc_tnc_015_regular_tool_node_applies_limit_when_configured(
    mock_tools_service,
    mock_toolkit_service,
    mock_virtual_assistant_service,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
    mock_tool_config,
):
    """
    TC_TNC_015: Regular Tool Node Applies Token Limit When Explicitly Configured

    Verify that apply_tokens_limit is called with the configured tokens_size_limit
    when WorkflowTool.tokens_size_limit is set, and that the truncated output is
    returned to the caller.
    """
    # Arrange
    mock_tool_config.tokens_size_limit = 5

    mock_assistant = Mock()
    mock_assistant.id = "assistant_temp_123"
    mock_virtual_assistant_service.create_from_tool_config = Mock(return_value=mock_assistant)

    mock_tool = _RealStepTool(output=LONG_TEXT)
    mock_tools_service.find_tool_from_config = Mock(return_value=mock_tool)
    mock_toolkit_service.get_toolkit_methods = Mock(return_value=[])

    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    with patch("codemie.workflows.nodes.tool_node.process_values", return_value={}):
        # Act
        result = node._execute_regular_tool(state_schema)

    # Assert — the step limit was applied and the notice names its source
    assert mock_tool.tokens_size_limit == 5
    assert result.startswith("Tool output is truncated.")
    assert "5 tokens" in result
    assert "workflow tool step tokens_size_limit" in result
    assert "INCOMPLETE" in result


@patch("codemie.workflows.nodes.tool_node.MCPToolkitService")
@patch("codemie.workflows.nodes.tool_node.config")
def test_mcp_step_limit_overrides_the_mcp_default(
    mock_config,
    mock_mcp_toolkit_service,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
    mock_tool_config,
):
    """An MCP step with its own tokens_size_limit truncates at that limit and records its source."""
    mock_config.MCP_CONNECT_ENABLED = True
    mcp_server = Mock(spec=MCPServerDetails)
    mcp_server.name = "test_mcp"
    mcp_server.enabled = True
    mcp_server.config = Mock()
    mcp_server.config.single_usage = False
    mock_tool_config.mcp_server = mcp_server
    mock_tool_config.tokens_size_limit = 5

    class _McpArgs(BaseModel):
        arg1: Optional[str] = None

    mcp_tool = MCPTool(
        name="test_tool",
        description="real MCP tool",
        mcp_client=MagicMock(spec=MCPConnectClient),
        mcp_server_config=MCPServerConfig(command="npx", args=[]),
        args_schema=_McpArgs,
    )
    response = MCPToolInvocationResponse(content=[MCPToolContentItem(type="text", text=LONG_TEXT)])
    mock_mcp_toolkit_service.get_mcp_server_tools = Mock(return_value=[mcp_tool])

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=WorkflowState(
            id="tool_node",
            task="Execute MCP tool",
            next=WorkflowNextState(state_id="next"),
            tool_id="tool_1",
            tool_args={"arg1": "test"},
        ),
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    with patch.object(MCPTool, "execute", return_value=response):
        result = node._execute_mcp_tool({CONTEXT_STORE_VARIABLE: {}, MESSAGES_VARIABLE: []})

    assert mcp_tool.tokens_size_limit == 5
    assert mcp_tool.tokens_size_limit_source == "workflow tool step tokens_size_limit"
    assert result.startswith("Tool output is truncated.")
    assert "limit/used_tokens" in result


def test_tc_tnc_013_input_key_resolves_args_from_sub_namespace(
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
    mock_tool_config,
):
    """
    TC_TNC_013: input_key maps tool args from context_store sub-namespace

    When input_key is set, args are resolved from context_store[input_key]
    rather than root context_store, enabling namespace isolation and native
    passing of complex dict values without Jinja2 stringification.
    """
    # Arrange
    mock_tool_config.input_key = "tool1_args"

    state_schema = {
        CONTEXT_STORE_VARIABLE: {
            "tool1_args": {
                "arg1": {"nested": "object"},
                "arg2": {"another": "object"},
            },
            "arg1": "root_value_should_not_be_used",
        },
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    # Act
    result = node._get_tool_args(
        tool_args={"arg1": None, "arg2": None},
        state_schema=state_schema,
    )

    # Assert — values come from sub-namespace, not root; native dicts preserved
    assert result["arg1"] == {"nested": "object"}
    assert result["arg2"] == {"another": "object"}
    assert isinstance(result["arg1"], dict)


def test_input_key_namespace_is_not_mutated_by_the_iteration_item(
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
    mock_tool_config,
):
    """Parallel iteratee branches share the namespace object: each call gets its own item and leaves it untouched."""
    mock_tool_config.input_key = "tool1_args"
    namespace = {"shared": "S"}
    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )
    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    results = []
    for item in ({"record": "first"}, {"record": "second"}):
        state_schema = {
            CONTEXT_STORE_VARIABLE: {"tool1_args": namespace},
            MESSAGES_VARIABLE: [],
            FIRST_STATE_IN_ITERATION: True,
            TASK_KEY: item,
        }
        results.append(node._get_tool_args(tool_args={"record": None, "shared": None}, state_schema=state_schema))

    assert [r["record"] for r in results] == ["first", "second"]
    assert all(r["shared"] == "S" for r in results)
    assert namespace == {"shared": "S"}


@pytest.mark.parametrize("namespace", [{}, {"record": "stale"}])
def test_response_renders_the_current_item_from_the_input_key_namespace(
    namespace,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
    mock_tool_config,
):
    """The response sees the item in the input_key namespace, missing or conflicting, and the store is untouched."""
    mock_tool_config.input_key = "tool_inputs"
    mock_tool_config.resolve_dynamic_values_in_response = True
    store = {"tool_inputs": dict(namespace)}
    state_schema = {
        CONTEXT_STORE_VARIABLE: store,
        MESSAGES_VARIABLE: [],
        FIRST_STATE_IN_ITERATION: True,
        TASK_KEY: {"record": "current"},
    }
    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=WorkflowState(
            id="tool_node", task="Execute tool", next=WorkflowNextState(state_id="next"), tool_id="tool_1"
        ),
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    result = node.post_process_output(state_schema, "task", "Result for {{ tool_inputs.record }}")

    assert result == "Result for current"
    assert store == {"tool_inputs": namespace}


def test_tc_tnc_014_input_key_with_nested_dot_path(
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
    mock_tool_config,
):
    """
    TC_TNC_014: input_key with dot-notation path into nested context_store object

    Supports paths like "api_response.tool_input" to reach a nested namespace.
    """
    # Arrange
    mock_tool_config.input_key = "api_response.tool_input"

    state_schema = {
        CONTEXT_STORE_VARIABLE: {
            "api_response": {
                "tool_input": {
                    "contact": {"email": "a@b.com", "phone": "123"},
                }
            }
        },
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    # Act
    result = node._get_tool_args(
        tool_args={"contact": None},
        state_schema=state_schema,
    )

    # Assert — deeply nested namespace resolved natively
    assert result["contact"] == {"email": "a@b.com", "phone": "123"}
    assert isinstance(result["contact"], dict)


@patch("codemie.workflows.nodes.tool_node.process_values")
def test_tc_tnc_015_no_input_key_uses_root_context_store(
    mock_process_values,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
    mock_tool_config,
):
    """
    TC_TNC_015: When input_key is not set, args resolve from root context_store (backward compat)

    Verifies that the existing behavior is unchanged when input_key is absent.
    """
    # Arrange
    mock_tool_config.input_key = None
    mock_process_values.return_value = {"arg1": "resolved"}

    state_schema = {
        CONTEXT_STORE_VARIABLE: {"arg1": "root_value", "other": "data"},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    # Act
    node._get_tool_args(tool_args={"arg1": None}, state_schema=state_schema)

    # Assert — process_values called with full root context_store
    call_context = mock_process_values.call_args[0][1]
    assert "arg1" in call_context
    assert "other" in call_context


@patch("codemie.workflows.nodes.tool_node.VirtualAssistantService")
@patch("codemie.workflows.nodes.tool_node.ToolkitService")
@patch("codemie.workflows.nodes.tool_node.ToolsService")
def test_tc_tnc_016_marketplace_workflow_passes_publisher_owner_user_id(
    mock_tools_service: MagicMock,
    mock_toolkit_service: MagicMock,
    mock_virtual_assistant_service: MagicMock,
    mock_workflow_execution_service: MagicMock,
    mock_thought_queue: MagicMock,
    mock_callbacks: list,
    mock_user: MagicMock,
    mock_workflow_config: MagicMock,
) -> None:
    """
    TC_TNC_016: Marketplace workflow (is_global=True) passes publisher's user_id as owner_user_id.

    Both VirtualAssistantService.create_from_tool_config and ToolsService.find_tool_from_config
    must receive owner_user_id equal to workflow_config.created_by.user_id.
    """
    # Arrange
    mock_workflow_config.is_global = True
    publisher = Mock()
    publisher.user_id = "publisher-user-id"
    mock_workflow_config.created_by = publisher
    mock_workflow_config.tools[0].integration_alias = "jira_alias"

    mock_assistant = Mock()
    mock_assistant.id = "assistant-123"
    mock_virtual_assistant_service.create_from_tool_config.return_value = mock_assistant

    mock_tool = Mock()
    mock_tool.args_schema = {}
    mock_tool.execute.return_value = "result"
    mock_tools_service.find_tool_from_config.return_value = mock_tool
    mock_toolkit_service.get_toolkit_methods.return_value = []

    state_schema = {CONTEXT_STORE_VARIABLE: {}, MESSAGES_VARIABLE: []}

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    with patch("codemie.workflows.nodes.tool_node.process_values", return_value={}):
        # Act
        node._execute_regular_tool(state_schema)

    # Assert — publisher's user_id propagated to both service calls
    _, create_kwargs = mock_virtual_assistant_service.create_from_tool_config.call_args
    assert create_kwargs["owner_user_id"] == "publisher-user-id"
    assert create_kwargs["is_global"] is True
    assert create_kwargs["created_by_user_id"] == "publisher-user-id"

    _, find_kwargs = mock_tools_service.find_tool_from_config.call_args
    assert find_kwargs["owner_user_id"] == "publisher-user-id"


@patch("codemie.workflows.nodes.tool_node.VirtualAssistantService")
@patch("codemie.workflows.nodes.tool_node.ToolkitService")
@patch("codemie.workflows.nodes.tool_node.ToolsService")
def test_tc_tnc_017_non_marketplace_workflow_passes_no_owner_user_id(
    mock_tools_service: MagicMock,
    mock_toolkit_service: MagicMock,
    mock_virtual_assistant_service: MagicMock,
    mock_workflow_execution_service: MagicMock,
    mock_thought_queue: MagicMock,
    mock_callbacks: list,
    mock_user: MagicMock,
    mock_workflow_config: MagicMock,
) -> None:
    """
    TC_TNC_017: Non-marketplace workflow (is_global=False) passes owner_user_id=None.

    Executor's own credentials must be used, not any publisher credentials.
    """
    # Arrange
    mock_workflow_config.is_global = False

    mock_assistant = Mock()
    mock_assistant.id = "assistant-123"
    mock_virtual_assistant_service.create_from_tool_config.return_value = mock_assistant

    mock_tool = Mock()
    mock_tool.args_schema = {}
    mock_tool.execute.return_value = "result"
    mock_tools_service.find_tool_from_config.return_value = mock_tool
    mock_toolkit_service.get_toolkit_methods.return_value = []

    state_schema = {CONTEXT_STORE_VARIABLE: {}, MESSAGES_VARIABLE: []}

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    with patch("codemie.workflows.nodes.tool_node.process_values", return_value={}):
        # Act
        node._execute_regular_tool(state_schema)

    # Assert — None forwarded, no publisher leakage
    _, create_kwargs = mock_virtual_assistant_service.create_from_tool_config.call_args
    assert create_kwargs["owner_user_id"] is None

    _, find_kwargs = mock_tools_service.find_tool_from_config.call_args
    assert find_kwargs["owner_user_id"] is None


@patch("codemie.workflows.nodes.tool_node.VirtualAssistantService")
@patch("codemie.workflows.nodes.tool_node.ToolkitService")
@patch("codemie.workflows.nodes.tool_node.ToolsService")
def test_tc_tnc_018_marketplace_workflow_no_created_by_passes_no_owner_user_id(
    mock_tools_service: MagicMock,
    mock_toolkit_service: MagicMock,
    mock_virtual_assistant_service: MagicMock,
    mock_workflow_execution_service: MagicMock,
    mock_thought_queue: MagicMock,
    mock_callbacks: list,
    mock_user: MagicMock,
    mock_workflow_config: MagicMock,
) -> None:
    """
    TC_TNC_018: is_global=True but created_by=None passes owner_user_id=None.

    When a marketplace workflow has no creator recorded, fall back safely to None.
    """
    # Arrange
    mock_workflow_config.is_global = True
    mock_workflow_config.created_by = None

    mock_assistant = Mock()
    mock_assistant.id = "assistant-123"
    mock_virtual_assistant_service.create_from_tool_config.return_value = mock_assistant

    mock_tool = Mock()
    mock_tool.args_schema = {}
    mock_tool.execute.return_value = "result"
    mock_tools_service.find_tool_from_config.return_value = mock_tool
    mock_toolkit_service.get_toolkit_methods.return_value = []

    state_schema = {CONTEXT_STORE_VARIABLE: {}, MESSAGES_VARIABLE: []}

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    with patch("codemie.workflows.nodes.tool_node.process_values", return_value={}):
        # Act
        node._execute_regular_tool(state_schema)

    # Assert — None forwarded safely
    _, create_kwargs = mock_virtual_assistant_service.create_from_tool_config.call_args
    assert create_kwargs["owner_user_id"] is None

    _, find_kwargs = mock_tools_service.find_tool_from_config.call_args
    assert find_kwargs["owner_user_id"] is None


@patch("codemie.workflows.nodes.tool_node.VirtualAssistantService")
@patch("codemie.workflows.nodes.tool_node.ToolkitService")
@patch("codemie.workflows.nodes.tool_node.ToolsService")
def test_tc_tnc_019_regular_tool_forwards_execution_id_to_find_tool_from_config(
    mock_tools_service: MagicMock,
    mock_toolkit_service: MagicMock,
    mock_virtual_assistant_service: MagicMock,
    mock_workflow_execution_service: MagicMock,
    mock_thought_queue: MagicMock,
    mock_callbacks: list,
    mock_user: MagicMock,
    mock_workflow_config: MagicMock,
) -> None:
    """
    TC_TNC_019: _execute_regular_tool passes execution_id through to
    ToolsService.find_tool_from_config so bare tool states share one
    AgentWorkspace within a workflow execution (EPMCDME-14138).
    """
    # Arrange
    mock_assistant = Mock()
    mock_assistant.id = "assistant-123"
    mock_virtual_assistant_service.create_from_tool_config.return_value = mock_assistant

    mock_tool = Mock()
    mock_tool.args_schema = {}
    mock_tool.execute.return_value = "result"
    mock_tools_service.find_tool_from_config.return_value = mock_tool
    mock_toolkit_service.get_toolkit_methods.return_value = []

    state_schema = {CONTEXT_STORE_VARIABLE: {}, MESSAGES_VARIABLE: []}

    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )

    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )

    with patch("codemie.workflows.nodes.tool_node.process_values", return_value={}):
        # Act
        node._execute_regular_tool(state_schema)

    # Assert — execution_id forwarded as the workspace-sharing correlation id
    _, find_kwargs = mock_tools_service.find_tool_from_config.call_args
    assert find_kwargs["execution_id"] == "exec_123"


def test_input_key_nested_values_are_isolated_from_the_shared_namespace(
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_user,
    mock_workflow_config,
    mock_tool_config,
):
    """Nested objects of the namespace are copied too: an in-place write in one branch never reaches the others."""
    mock_tool_config.input_key = "tool1_args"
    namespace = {"nested": {"count": 1}}
    workflow_state = WorkflowState(
        id="tool_node",
        task="Execute tool",
        next=WorkflowNextState(state_id="next"),
        tool_id="tool_1",
    )
    node = ToolNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
    )
    state_schema = {CONTEXT_STORE_VARIABLE: {"tool1_args": namespace}, MESSAGES_VARIABLE: []}

    def mutate_nested(tool_args, context):
        context["nested"]["count"] += 1
        return tool_args

    with patch("codemie.workflows.nodes.tool_node.process_values", side_effect=mutate_nested):
        node._get_tool_args(tool_args={"a": None}, state_schema=state_schema)

    assert namespace == {"nested": {"count": 1}}
