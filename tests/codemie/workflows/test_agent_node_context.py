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
Test Area: Agent Node Context Handling

Tests for AgentNode context handling, task preparation, dynamic value resolution,
and agent-specific execution logic.

This module tests the following critical functionality:
- Agent task preparation with dynamic values
- Current task key and file attachment handling
- Context store usage in agent execution
- MCP server args preprocessing
- Memory summarization trigger
- Agent node name with iteration info
- Task result processing (success/failure)
- Agent cleanup after execution
- Execution context generation
"""

from typing import Any

import pytest
from unittest.mock import MagicMock, Mock, patch
from langgraph.types import Command

from codemie.rest_api.models.assistant import Assistant
from codemie.service.tools import dynamic_value_utils
from codemie.workflows.nodes.agent_node import AgentNode
from codemie.workflows.nodes.context_resolution_log import analyze_template
from codemie.workflows.contracts.jinja_analysis import TemplateAnalysisCapReached
from codemie.agents.assistant_agent import TaskResult
from codemie.core.exceptions import (
    MCPAuthenticationRequiredException,
    ModelNotWhitelistedException,
    NotFoundException,
    TaskException,
    UserTokenRequiredException,
)
from codemie.workflows.constants import (
    CONTEXT_STORE_VARIABLE,
    MESSAGES_VARIABLE,
    SUMMARIZE_MEMORY_NODE,
    CURRENT_TASK_KEY,
    ITERATION_NODE_NUMBER_KEY,
    OUTER_ITERATION_NODE_NUMBER_KEY,
    TOTAL_ITERATIONS_KEY,
)
from codemie.core.workflow_models import WorkflowNextState, WorkflowState, WorkflowConfig, WorkflowAssistant
from langchain_core.messages import HumanMessage


@pytest.fixture(autouse=True)
def _fresh_template_analysis() -> Any:
    """`analyze_template` caches by task text: a test that patches the analysis must not see another test's result."""
    analyze_template.cache_clear()
    yield
    analyze_template.cache_clear()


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
def mock_assistant():
    """Create mock AIToolsAgent."""
    assistant = MagicMock(spec=Assistant)
    assistant.id = "test-assistant-id"
    assistant.project = "test-project"
    assistant.invoke_task = Mock(return_value=TaskResult(success=True, result="Agent response"))
    return assistant


@pytest.fixture
def mock_workflow_config():
    """Create mock WorkflowConfig."""
    config = Mock(spec=WorkflowConfig)
    config.project = "test_project"
    config.assistants = [
        Mock(
            spec=WorkflowAssistant,
            id="assistant_1",
            assistant_id=None,  # Virtual assistant (no persistent ID)
        )
    ]
    config.history_window = 10
    config.enable_summarization = True
    return config


@pytest.fixture
def mock_user():
    """Create mock User."""
    user = Mock()
    user.username = "test_user"
    return user


def test_tc_anc_001_agent_task_preparation_with_dynamic_values(
    mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_assistant, mock_workflow_config, mock_user
):
    """
    TC_ANC_001: Agent Task Preparation with Dynamic Values

    Verify dynamic value resolution in agent task templates.
    """
    # Arrange
    state_schema = {
        CONTEXT_STORE_VARIABLE: {"user_name": "Alice", "count": "5"},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="agent_node",
        task="Process data for {{user_name}} with {{count}} items",
        next=WorkflowNextState(state_id="next"),
        resolve_dynamic_values_in_prompt=True,
        assistant_id="assistant_1",
    )

    node = AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        assistant=mock_assistant,
        user=mock_user,
        execution_id="exec_123",
    )

    # Act
    task = node.get_task(state_schema)

    # Assert
    # Task should have dynamic values resolved
    assert "Alice" in task
    assert "5" in task
    assert "{{user_name}}" not in task  # Placeholders replaced
    assert "{{count}}" not in task


def test_tc_anc_002_agent_task_with_current_task_key(
    mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_assistant, mock_workflow_config, mock_user
):
    """
    TC_ANC_002: Agent Task with Current Task Key

    Test iteration task appended to main task.
    """
    # Arrange
    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
        CURRENT_TASK_KEY: "Process item #3",
    }

    workflow_state = WorkflowState(
        id="agent_node",
        task="Main workflow task",
        next=WorkflowNextState(state_id="next"),
        assistant_id="assistant_1",
    )

    node = AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        assistant=mock_assistant,
        user=mock_user,
        execution_id="exec_123",
        current_task_key=CURRENT_TASK_KEY,
    )

    # Act
    task = node.get_task(state_schema)

    # Assert
    # Task should include both main task and current task
    assert "Main workflow task" in task
    assert "Current task: Process item #3" in task


@patch("codemie.workflows.nodes.agent_node.FileObject")
def test_tc_anc_003_agent_task_with_file_attachment(
    mock_file_object_class,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_assistant,
    mock_workflow_config,
    mock_user,
):
    """
    TC_ANC_003: Agent Task with File Attachment

    Test task with FileObject.from_encoded_url().
    """
    # Arrange
    mock_decoded_file = Mock()
    mock_decoded_file.name = "document.pdf"
    mock_file_object_class.from_encoded_url = Mock(return_value=mock_decoded_file)

    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="agent_node",
        task="Analyze the attached document",
        next=WorkflowNextState(state_id="next"),
        assistant_id="assistant_1",
    )

    node = AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        assistant=mock_assistant,
        user=mock_user,
        execution_id="exec_123",
        file_names=["encoded_file_url_123"],
    )

    # Act
    task = node.get_task(state_schema)

    # Assert
    # File name should be appended to task
    assert "Analyze the attached document" in task
    assert "File attached: document.pdf" in task

    # Verify FileObject.from_encoded_url was called
    mock_file_object_class.from_encoded_url.assert_called_once_with("encoded_file_url_123")


def test_tc_anc_004_agent_context_store_usage(
    mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_assistant, mock_workflow_config, mock_user
):
    """
    TC_ANC_004: Agent Context Store Usage

    Verify context store passed to agent for tool execution.
    """
    # Arrange
    context_store_data = {"api_key": "test_key", "base_url": "https://api.example.com"}
    state_schema = {
        CONTEXT_STORE_VARIABLE: context_store_data,
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="agent_node",
        task="Execute API call",
        next=WorkflowNextState(state_id="next"),
        assistant_id="assistant_1",
    )

    node = AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        assistant=mock_assistant,
        user=mock_user,
        execution_id="exec_123",
    )

    # Act
    execution_context = node.generate_execution_context(state_schema)

    # Assert
    # Assistant should be present in context
    assert "assistant" in execution_context
    assert execution_context["assistant"] == mock_assistant


@patch("codemie.workflows.nodes.agent_node.process_string")
def test_tc_anc_005_agent_initialization_with_mcp_preprocessor(
    mock_process_string,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_workflow_config,
    mock_user,
):
    """
    TC_ANC_005: Agent Initialization with MCP Preprocessor

    Test MCP server args preprocessing with dynamic values.
    """
    # Arrange
    mock_process_string.return_value = "processed_value"

    state_schema = {
        CONTEXT_STORE_VARIABLE: {"key": "value"},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="agent_node",
        task="Test task",
        next=WorkflowNextState(state_id="next"),
        assistant_id="assistant_1",
    )

    node = AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
        assistant=None,  # Force initialization
    )

    # Mock init_assistant to capture preprocessor
    mock_init_result = Mock()
    preprocessor_captured = None

    def capture_preprocessor(mcp_server_args_preprocessor=None):
        nonlocal preprocessor_captured
        preprocessor_captured = mcp_server_args_preprocessor
        return mock_init_result

    node.init_assistant = capture_preprocessor

    # Act
    execution_context = node.generate_execution_context(state_schema)

    # Assert
    assert execution_context["assistant"] == mock_init_result
    assert preprocessor_captured is not None

    # Test preprocessor
    result = preprocessor_captured("test_arg", {})
    assert result == "processed_value"


@patch("codemie.workflows.nodes.agent_node.should_summarize_memory")
@patch("codemie.service.guardrail.guardrail_service.GuardrailService.get_effective_guardrails")
def test_tc_anc_006_agent_memory_summarization_trigger(
    mock_get_guardrails,
    mock_should_summarize,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_assistant,
    mock_workflow_config,
    mock_user,
):
    """
    TC_ANC_006: Agent Memory Summarization Trigger

    Test before_execution() redirect to SUMMARIZE_MEMORY_NODE.
    """
    # Arrange
    mock_should_summarize.return_value = (10, True)  # Message count, should summarize
    mock_get_guardrails.return_value = []  # No guardrails configured

    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [HumanMessage(content=f"msg_{i}") for i in range(15)],
    }

    workflow_state = WorkflowState(
        id="agent_node",
        task="Task",
        next=WorkflowNextState(state_id="next"),
        assistant_id="assistant_1",
    )

    node = AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        assistant=mock_assistant,
        user=mock_user,
        execution_id="exec_123",
        summarize_history=True,
    )

    context = node.generate_execution_context(state_schema)

    # Act
    result = node.before_execution(state_schema, context)

    # Assert
    # Should return Command to redirect to SUMMARIZE_MEMORY_NODE
    assert isinstance(result, Command)
    assert result.goto == SUMMARIZE_MEMORY_NODE


def test_tc_anc_007_agent_node_name_with_iteration(
    mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_assistant, mock_workflow_config, mock_user
):
    """
    TC_ANC_007: Agent Node Name with Iteration

    Verify NodeName X of Y format in iterations.
    """
    # Arrange
    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
        ITERATION_NODE_NUMBER_KEY: 3,
        TOTAL_ITERATIONS_KEY: 10,
        CURRENT_TASK_KEY: "item_3",
    }

    workflow_state = WorkflowState(
        id="agent_node",
        task="Process item",
        next=WorkflowNextState(state_id="next"),
        assistant_id="assistant_1",
    )

    node = AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        assistant=mock_assistant,
        user=mock_user,
        execution_id="exec_123",
        node_name="ProcessItem",
        current_task_key=CURRENT_TASK_KEY,
    )

    # Act
    node_name = node.get_node_name(state_schema)

    # Assert
    # Should include iteration info
    assert "ProcessItem" in node_name
    assert "3 of 10" in node_name


def test_tc_anc_007b_agent_node_name_with_nested_iteration(
    mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_assistant, mock_workflow_config, mock_user
):
    """
    TC_ANC_007b: Agent Node Name with Nested Iteration

    Verify outer-N + inner display in nested iterations: "{name} {outer}-{inner}/{inner_total}".
    """
    # Arrange — inner branch 2 of 5, outer branch 1
    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
        ITERATION_NODE_NUMBER_KEY: 2,
        TOTAL_ITERATIONS_KEY: 5,
        OUTER_ITERATION_NODE_NUMBER_KEY: 1,
        CURRENT_TASK_KEY: "item_2",
    }

    workflow_state = WorkflowState(
        id="agent_node",
        task="Process item",
        next=WorkflowNextState(state_id="next"),
        assistant_id="assistant_1",
    )

    node = AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        assistant=mock_assistant,
        user=mock_user,
        execution_id="exec_nested",
        node_name="ProcessItem",
        current_task_key=CURRENT_TASK_KEY,
    )

    # Act
    node_name = node.get_node_name(state_schema)

    # Assert — must reflect outer-inner depth
    assert "ProcessItem" in node_name
    assert "1-2/5" in node_name


def test_tc_anc_008_agent_task_result_processing_success(
    mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_assistant, mock_workflow_config, mock_user
):
    """
    TC_ANC_008: Agent Task Result Processing (Success)

    Test TaskResult success handling.
    """
    # Arrange
    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="agent_node",
        task="Test task",
        next=WorkflowNextState(state_id="next"),
        assistant_id="assistant_1",
    )

    node = AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        assistant=mock_assistant,
        user=mock_user,
        execution_id="exec_123",
    )

    task_result = TaskResult(success=True, result="Successfully completed task")

    # Act
    output = node.post_process_output(state_schema, "Test task", task_result)

    # Assert
    assert output == "Successfully completed task"


def test_tc_anc_008_agent_task_result_processing_failure(
    mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_assistant, mock_workflow_config, mock_user
):
    """
    TC_ANC_008: Agent Task Result Processing (Failure)

    Test TaskResult failure handling with exception.
    """
    # Arrange
    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="agent_node",
        task="Test task",
        next=WorkflowNextState(state_id="next"),
        assistant_id="assistant_1",
    )

    node = AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        assistant=mock_assistant,
        user=mock_user,
        execution_id="exec_123",
    )

    original_exception = ValueError("API error")
    task_result = TaskResult(success=False, result="Task failed", original_exc=original_exception)

    # Act & Assert
    with pytest.raises(TaskException, match="Graph node execution failed"):
        node.post_process_output(state_schema, "Test task", task_result)


@pytest.mark.parametrize("stop_class", [UserTokenRequiredException, MCPAuthenticationRequiredException])
def test_failed_result_that_carries_a_run_stop_re_raises_the_same_stop(
    stop_class,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_assistant,
    mock_workflow_config,
    mock_user,
):
    """A stop inside a failed TaskResult stops the run; it is not wrapped as a TaskException."""
    state_schema = {CONTEXT_STORE_VARIABLE: {}, MESSAGES_VARIABLE: []}
    workflow_state = WorkflowState(
        id="agent_node", task="Test task", next=WorkflowNextState(state_id="next"), assistant_id="assistant_1"
    )
    node = AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        assistant=mock_assistant,
        user=mock_user,
        execution_id="exec_123",
    )
    stop = stop_class({"error": "authentication_required"})
    task_result = TaskResult(success=False, result="stopped", original_exc=stop)

    with pytest.raises(stop_class) as exc_info:
        node.post_process_output(state_schema, "Test task", task_result)

    assert exc_info.value is stop
    assert not isinstance(exc_info.value, TaskException)


def test_tc_anc_009_agent_cleanup_after_execution(
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_assistant,
    mock_workflow_config,
    mock_user,
):
    """
    TC_ANC_009: Agent Cleanup After Execution

    Test that after_execution does NOT perform cleanup (EPMCDME-9997 fix).
    Cleanup is now deferred to workflow completion to avoid concurrency issues.
    """
    # Arrange
    state_schema = {
        CONTEXT_STORE_VARIABLE: {},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="agent_node",
        task="Test task",
        next=WorkflowNextState(state_id="next"),
        assistant_id="assistant_1",
    )

    node = AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        assistant=mock_assistant,
        user=mock_user,
        execution_id="exec_123",
    )

    # Act - Should complete without error and without triggering cleanup
    node.after_execution(state_schema, TaskResult(success=True, result="Done"))

    # Assert - Method should complete successfully
    # No cleanup should be performed here (deferred to workflow completion)


def test_tc_anc_010_agent_context_generation(
    mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_assistant, mock_workflow_config, mock_user
):
    """
    TC_ANC_010: Agent Context Generation

    Verify execution context has all required components.
    """
    # Arrange
    state_schema = {
        CONTEXT_STORE_VARIABLE: {"key1": "value1"},
        MESSAGES_VARIABLE: [],
    }

    workflow_state = WorkflowState(
        id="agent_node",
        task="Test task",
        next=WorkflowNextState(state_id="next"),
        assistant_id="assistant_1",
    )

    node = AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        assistant=mock_assistant,
        user=mock_user,
        execution_id="exec_123",
        file_names=["doc.pdf"],
        extra_param="extra_value",
    )

    # Act
    context = node.generate_execution_context(state_schema)

    # Assert
    # Context should include assistant
    assert "assistant" in context
    assert context["assistant"] == mock_assistant

    # Context should include kwargs
    assert "extra_param" in context
    assert context["extra_param"] == "extra_value"


@patch("codemie.workflows.nodes.agent_node.initialize_assistant")
@patch("codemie.workflows.nodes.agent_node.find_assistant_by_id")
@patch("codemie.workflows.nodes.base_node.ModelAvailabilityService.resolve_model_for_execution")
def test_init_assistant_fails_open_when_model_resolution_raises(
    mock_resolve,
    mock_find_assistant,
    mock_initialize_assistant,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_workflow_config,
    mock_user,
):
    """Regression for CR-019: init_assistant() runs inside generate_execution_context(),
    which BaseNode.__call__ invokes before its own try/except block. A
    ModelAvailabilityException/NotFoundException escaping resolve_model_for_execution here
    would abort the whole workflow execution instead of just this node, so resolution
    failures must fail open to the originally requested model instead of propagating."""
    from codemie.core.exceptions import NotFoundException
    from codemie.core.workflow_models import WorkflowAssistant

    mock_resolve.side_effect = NotFoundException("Project 'test_project' not found")

    workflow_assistant = Mock(spec=WorkflowAssistant)
    workflow_assistant.model = "gpt-4"
    workflow_assistant.model_copy.return_value = workflow_assistant
    mock_find_assistant.return_value = workflow_assistant
    mock_initialize_assistant.return_value = Mock()

    workflow_state = WorkflowState(
        id="agent_node",
        task="Test task",
        next=WorkflowNextState(state_id="next"),
        assistant_id="assistant_1",
    )

    node = AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
        assistant=None,
    )

    # Act: must not raise despite resolve_model_for_execution raising NotFoundException.
    node.init_assistant()

    # Assert: the assistant is initialized with the originally requested model unchanged.
    workflow_assistant.model_copy.assert_not_called()
    assert mock_initialize_assistant.call_args.kwargs["workflow_assistant"] is workflow_assistant
    mock_initialize_assistant.assert_called_once()


def _init_assistant_with_user_override(
    override_result,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_workflow_config,
    mock_user,
):
    from codemie.core.workflow_models import WorkflowAssistant

    workflow_assistant = Mock(spec=WorkflowAssistant)
    workflow_assistant.model = "gpt-4"
    copied = Mock(spec=WorkflowAssistant)
    workflow_assistant.model_copy.return_value = copied

    workflow_state = WorkflowState(
        id="agent_node",
        task="Test task",
        next=WorkflowNextState(state_id="next"),
        assistant_id="assistant_1",
    )
    node = AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
        assistant=None,
    )

    with (
        patch("codemie.workflows.nodes.agent_node.find_assistant_by_id", return_value=workflow_assistant),
        patch("codemie.workflows.nodes.agent_node.initialize_assistant") as mock_initialize,
        patch(
            "codemie.workflows.nodes.base_node.ModelAvailabilityService.resolve_user_override_model",
            return_value=override_result,
        ) as mock_override,
        patch.object(AgentNode, "resolve_execution_model", return_value=(None, False)) as mock_project,
    ):
        node.init_assistant()

    return workflow_assistant, copied, mock_initialize, mock_override, mock_project


def test_init_assistant_uses_user_override_model_and_skips_project_resolution(
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_workflow_config,
    mock_user,
):
    assistant, copied, mock_initialize, mock_override, mock_project = _init_assistant_with_user_override(
        "override-model",
        mock_workflow_execution_service,
        mock_thought_queue,
        mock_callbacks,
        mock_workflow_config,
        mock_user,
    )

    mock_override.assert_called_once()
    assert mock_override.call_args.kwargs["user_id"] == mock_user.id
    assistant.model_copy.assert_called_once_with(update={"model": "override-model"})
    mock_project.assert_not_called()
    assert mock_initialize.call_args.kwargs["workflow_assistant"] is copied


def test_init_assistant_without_user_override_uses_project_resolution(
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_workflow_config,
    mock_user,
):
    assistant, _, mock_initialize, _, mock_project = _init_assistant_with_user_override(
        None,
        mock_workflow_execution_service,
        mock_thought_queue,
        mock_callbacks,
        mock_workflow_config,
        mock_user,
    )

    mock_project.assert_called_once()
    assistant.model_copy.assert_not_called()
    assert mock_initialize.call_args.kwargs["workflow_assistant"] is assistant


def _node_with_failing_user_override(
    mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_workflow_config, mock_user
):
    workflow_state = WorkflowState(
        id="agent_node",
        task="Test task",
        next=WorkflowNextState(state_id="next"),
        assistant_id="assistant_1",
    )
    return AgentNode(
        callbacks=mock_callbacks,
        workflow_execution_service=mock_workflow_execution_service,
        thought_queue=mock_thought_queue,
        workflow_state=workflow_state,
        workflow_config=mock_workflow_config,
        user=mock_user,
        execution_id="exec_123",
        assistant=None,
    )


@pytest.mark.parametrize("error", [ModelNotWhitelistedException("gpt-4", "proj"), NotFoundException("no project")])
def test_init_assistant_fails_open_when_user_override_resolution_raises(
    error,
    mock_workflow_execution_service,
    mock_thought_queue,
    mock_callbacks,
    mock_workflow_config,
    mock_user,
):
    """The user-override step runs before BaseNode's own error handling, like the project step: a
    model-availability failure must not abort the whole workflow run, and project resolution still applies."""
    from codemie.core.workflow_models import WorkflowAssistant

    workflow_assistant = Mock(spec=WorkflowAssistant)
    workflow_assistant.model = "gpt-4"
    node = _node_with_failing_user_override(
        mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_workflow_config, mock_user
    )

    with (
        patch("codemie.workflows.nodes.agent_node.find_assistant_by_id", return_value=workflow_assistant),
        patch("codemie.workflows.nodes.agent_node.initialize_assistant") as mock_initialize,
        patch(
            "codemie.workflows.nodes.base_node.ModelAvailabilityService.resolve_user_override_model",
            side_effect=error,
        ),
        patch.object(AgentNode, "resolve_execution_model", return_value=("project-default", True)) as mock_project,
    ):
        node.init_assistant()

    mock_project.assert_called_once_with("gpt-4", fail_open=True)
    workflow_assistant.model_copy.assert_called_once_with(update={"model": "project-default"})
    mock_initialize.assert_called_once()


def test_resolve_user_override_model_raises_without_fail_open(
    mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_workflow_config, mock_user
):
    node = _node_with_failing_user_override(
        mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_workflow_config, mock_user
    )

    with patch(
        "codemie.workflows.nodes.base_node.ModelAvailabilityService.resolve_user_override_model",
        side_effect=ModelNotWhitelistedException("gpt-4", "proj"),
    ):
        with pytest.raises(ModelNotWhitelistedException):
            node.resolve_user_override_model("gpt-4")
        assert node.resolve_user_override_model("gpt-4", fail_open=True) is None


def test_resolve_user_override_model_does_not_swallow_unrelated_errors_even_when_failing_open(
    mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_workflow_config, mock_user
):
    node = _node_with_failing_user_override(
        mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_workflow_config, mock_user
    )

    with patch(
        "codemie.workflows.nodes.base_node.ModelAvailabilityService.resolve_user_override_model",
        side_effect=RuntimeError("db down"),
    ):
        with pytest.raises(RuntimeError):
            node.resolve_user_override_model("gpt-4", fail_open=True)


def _init_assistant_options(workflow_config, workflow_execution_service, thought_queue, callbacks, user):
    workflow_assistant = Mock(spec=WorkflowAssistant)
    workflow_assistant.model = None
    with (
        patch("codemie.workflows.nodes.agent_node.initialize_assistant") as initialize,
        patch("codemie.workflows.nodes.agent_node.find_assistant_by_id", return_value=workflow_assistant),
    ):
        node = AgentNode(
            callbacks=callbacks,
            workflow_execution_service=workflow_execution_service,
            thought_queue=thought_queue,
            workflow_state=WorkflowState(
                id="agent_node",
                task="Test task",
                next=WorkflowNextState(state_id="next"),
                assistant_id="assistant_1",
            ),
            workflow_config=workflow_config,
            user=user,
            execution_id="exec_123",
            assistant=None,
        )
        node.init_assistant()
    return initialize.call_args.kwargs["options"]


def test_init_assistant_passes_workflow_headroom_override(
    mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_workflow_config, mock_user
):
    from codemie.service.headroom.models import HeadroomOverride

    override = HeadroomOverride(enabled=True)
    mock_workflow_config.headroom_config = override

    options = _init_assistant_options(
        mock_workflow_config, mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_user
    )

    assert options.headroom_workflow is override


def test_init_assistant_ignores_non_override_workflow_headroom(
    mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_workflow_config, mock_user
):
    mock_workflow_config.headroom_config = Mock()

    options = _init_assistant_options(
        mock_workflow_config, mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_user
    )

    assert options.headroom_workflow is None


# --- EPMCDME-12619: item and file text must not affect context-variable resolution ---

_LONG_TEXT = ("lorem {{ ipsum " * 7000) + " }} tail"
_JIRA_WIKI = (
    "h2. Steps\n{code}\nprint('{{ x }}')\n{code}\n{noformat}\nraw {{ y\n{noformat}\n"
    "{panel:title=T}[~user] said hi{panel}\n||h1||h2||\n|a|b|\n"
)

HOSTILE_TEXTS = [
    pytest.param("{{ x", id="unclosed-expr"),
    pytest.param("}}", id="stray-close"),
    pytest.param("{{}}", id="empty-expr"),
    pytest.param("{{ 1 + }}", id="bad-arith"),
    pytest.param("{{ a b }}", id="two-names"),
    pytest.param("{{ foo( }}", id="unclosed-call"),
    pytest.param("{{TI: In Progress}}", id="jira-status"),
    pytest.param("{{{ x }}}", id="triple-brace"),
    pytest.param("\\{{ x", id="backslash-brace"),
    pytest.param("{{Applied}}", id="undefined-name"),
    pytest.param("{{ a | nofilter }}", id="unknown-filter"),
    pytest.param("{{ a.b.c }}", id="attr-chain"),
    pytest.param("{{ 7*7 }}", id="arith-eval"),
    pytest.param("{{ ''.__class__ }}", id="dunder-class"),
    pytest.param("{{ ''.__class__.__mro__ }}", id="dunder-mro"),
    pytest.param("{{ range(10**9) }}", id="range-call"),
    pytest.param("{{ config }}", id="config"),
    pytest.param("{{ self }}", id="self"),
    pytest.param("{% x %}", id="block-unknown"),
    pytest.param("{% if %}", id="block-if-empty"),
    pytest.param("{%", id="block-unclosed"),
    pytest.param("{% endif %}", id="block-endif-alone"),
    pytest.param("{% raw %} open", id="raw-unclosed"),
    pytest.param("{%- raw %} open", id="raw-strip-unclosed"),
    pytest.param("{# x", id="comment-unclosed"),
    pytest.param("{# x #}", id="comment-closed"),
    pytest.param("café 日本語 \U0001f600 {{ \U0001f600 }}", id="unicode-emoji"),
    pytest.param(_LONG_TEXT, id="long-100kb"),
    pytest.param(_JIRA_WIKI, id="jira-wiki"),
]

_REDUCED_TEXTS = [
    pytest.param("{{TI: In Progress}}", id="jira-status"),
    pytest.param("{{ 7*7 }}", id="arith-eval"),
    pytest.param("{% x %}", id="block-unknown"),
    pytest.param("{# x", id="comment-unclosed"),
]

_TASK = "Hello {{name}} {{other}}"
_CTX = {"name": "Ann", "other": "Bob"}


@pytest.fixture
def make_node(mock_workflow_execution_service, mock_thought_queue, mock_callbacks, mock_workflow_config, mock_user):
    def factory(task: str = _TASK, resolve: bool = True, **node_kwargs: Any) -> AgentNode:
        workflow_state = WorkflowState(
            id="agent_node",
            task=task,
            next=WorkflowNextState(state_id="next"),
            resolve_dynamic_values_in_prompt=resolve,
            assistant_id="assistant_1",
        )
        return AgentNode(
            callbacks=mock_callbacks,
            workflow_execution_service=mock_workflow_execution_service,
            thought_queue=mock_thought_queue,
            workflow_state=workflow_state,
            workflow_config=mock_workflow_config,
            assistant=MagicMock(),
            user=mock_user,
            execution_id="exec_123",
            **node_kwargs,
        )

    return factory


def _state(item: Any = None, with_item: bool = True, **extra: Any) -> dict[str, Any]:
    state = {CONTEXT_STORE_VARIABLE: dict(_CTX), MESSAGES_VARIABLE: [], **extra}
    if with_item:
        state[CURRENT_TASK_KEY] = item
    return state


def _file_named(name: str) -> Mock:
    file = Mock()
    file.name = name
    return file


@pytest.mark.parametrize("hostile", HOSTILE_TEXTS)
def test_item_dict_text_does_not_affect_rendering(make_node: Any, hostile: str) -> None:
    item = {"text": hostile}
    node = make_node(current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_state(item))

    assert prompt == f"Hello Ann Bob\nCurrent task: {item}"


@pytest.mark.parametrize("hostile", HOSTILE_TEXTS)
def test_item_string_text_does_not_affect_rendering(make_node: Any, hostile: str) -> None:
    node = make_node(current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_state(hostile))

    assert prompt == f"Hello Ann Bob\nCurrent task: {hostile.removesuffix(chr(10))}"


_NON_STRING_ITEMS = [
    pytest.param({"a": {"b": "{{TI: In Progress}}"}, "c": ["{% x %}"]}, id="nested-dict"),
    pytest.param(["{{ x", "{% y %}"], id="bare-list"),
    pytest.param(None, id="none"),
    pytest.param(0, id="zero"),
    pytest.param(42, id="int"),
    pytest.param(True, id="bool"),
    pytest.param("", id="empty-string"),
    pytest.param({}, id="empty-dict"),
]


@pytest.mark.parametrize("item", _NON_STRING_ITEMS)
def test_non_string_items_do_not_affect_rendering(make_node: Any, item: Any) -> None:
    node = make_node(current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_state(item))

    assert prompt == f"Hello Ann Bob\nCurrent task: {item}"


def test_non_dict_item_is_not_merged_into_context(make_node: Any) -> None:
    node = make_node(task="{{name}}", current_task_key=CURRENT_TASK_KEY)
    state = _state(["x"])

    prompt = node.get_task(state)

    assert prompt == "Ann\nCurrent task: ['x']"
    assert state[CONTEXT_STORE_VARIABLE] == _CTX


def test_dict_item_fields_still_resolve_in_task(make_node: Any) -> None:
    node = make_node(task="{{name}} {{field}}", current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_state({"field": "F1"}))

    assert prompt == "Ann F1\nCurrent task: {'field': 'F1'}"


@pytest.mark.parametrize("hostile", HOSTILE_TEXTS)
@patch("codemie.workflows.nodes.agent_node.FileObject")
def test_file_name_text_does_not_affect_rendering(mock_file_object: Mock, make_node: Any, hostile: str) -> None:
    mock_file_object.from_encoded_url = Mock(return_value=_file_named(hostile))
    node = make_node(file_names=["enc"])

    prompt = node.get_task(_state(with_item=False))

    assert prompt == f"Hello Ann Bob\nFile attached: {hostile.removesuffix(chr(10))}"


@patch("codemie.workflows.nodes.agent_node.FileObject")
def test_several_files_one_hostile_one_plain(mock_file_object: Mock, make_node: Any) -> None:
    names = {"e1": "{{TI: In Progress}}", "e2": "plain.pdf"}
    mock_file_object.from_encoded_url = Mock(side_effect=lambda fn: _file_named(names[fn]))
    node = make_node(file_names=["e1", "e2"])

    prompt = node.get_task(_state(with_item=False))

    assert prompt == "Hello Ann Bob\nFile attached: {{TI: In Progress}}\nFile attached: plain.pdf"


@pytest.mark.parametrize("hostile", _REDUCED_TEXTS)
def test_no_resolution_when_disabled_item(make_node: Any, hostile: str) -> None:
    item = {"text": hostile}
    node = make_node(resolve=False, current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_state(item))

    assert prompt == f"{_TASK}\nCurrent task: {item}"


@pytest.mark.parametrize("hostile", _REDUCED_TEXTS)
@patch("codemie.workflows.nodes.agent_node.FileObject")
def test_no_resolution_when_disabled_file(mock_file_object: Mock, make_node: Any, hostile: str) -> None:
    mock_file_object.from_encoded_url = Mock(return_value=_file_named(hostile))
    node = make_node(resolve=False, file_names=["enc"])

    prompt = node.get_task(_state(with_item=False))

    assert prompt == f"{_TASK}\nFile attached: {hostile}"


def test_trailing_newline_of_task_is_kept_before_item(make_node: Any) -> None:
    node = make_node(task="Hello {{name}}\n", current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_state("x"))

    assert prompt == "Hello Ann\n\nCurrent task: x"


def test_two_trailing_newlines_of_task_are_kept_before_item(make_node: Any) -> None:
    node = make_node(task="Hello {{name}}\n\n", current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_state("x"))

    assert prompt == "Hello Ann\n\n\nCurrent task: x"


def test_one_trailing_newline_of_item_is_dropped(make_node: Any) -> None:
    node = make_node(current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_state("x\n"))

    assert prompt == "Hello Ann Bob\nCurrent task: x"


@patch("codemie.workflows.nodes.context_resolution_log.logger")
def test_none_iteration_total_does_not_break_logging(mock_logger: Mock, make_node: Any) -> None:
    node = make_node(node_name="Step", current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_state("x", **{ITERATION_NODE_NUMBER_KEY: 2, TOTAL_ITERATIONS_KEY: None}))

    assert prompt.endswith("Current task: x")
    assert "node=Step" in _logged(mock_logger)[0]


@pytest.mark.parametrize("task", ["-", ""])
def test_placeholder_or_empty_task_with_item(make_node: Any, task: str) -> None:
    node = make_node(task=task, current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_state({"text": "{{TI: x}}"}))

    assert prompt == "-\nCurrent task: {'text': '{{TI: x}}'}"


# --- EPMCDME-12619: context-variable substitution log ---

_BROKEN_SYNTAX = [p for p in HOSTILE_TEXTS if p.id in {"unclosed-expr", "bad-arith", "jira-status", "block-unclosed"}]


def _logged(mock_logger: Mock) -> list[str]:
    return [str(c.args[0]) for c in mock_logger.info.call_args_list + mock_logger.warning.call_args_list]


def _iteration_state(item: Any = None) -> dict[str, Any]:
    return _state(item, **{ITERATION_NODE_NUMBER_KEY: 2, TOTAL_ITERATIONS_KEY: 5})


@patch("codemie.workflows.nodes.context_resolution_log.logger")
def test_resolution_logs_present_names_at_info(mock_logger: Mock, make_node: Any) -> None:
    node = make_node(node_name="Step", current_task_key=CURRENT_TASK_KEY)

    node.get_task(_iteration_state("x"))

    mock_logger.warning.assert_not_called()
    mock_logger.info.assert_called_once()
    line = mock_logger.info.call_args.args[0]
    assert "Step 2 of 5" in line
    assert "iteration=2" in line and "total=5" in line
    assert "resolved=['name', 'other']" in line
    assert "absent_from_context=[]" in line


@patch("codemie.workflows.nodes.context_resolution_log.logger")
def test_resolution_logs_absent_names_at_warning(mock_logger: Mock, make_node: Any) -> None:
    node = make_node(task="{{name}} {{ghost}}", node_name="Step")

    node.get_task(_state(with_item=False))

    mock_logger.warning.assert_called_once()
    line = mock_logger.warning.call_args.args[0]
    assert "resolved=['name']" in line
    assert "absent_from_context=['ghost']" in line


@patch("codemie.workflows.nodes.context_resolution_log.logger")
def test_parse_failure_logs_warning_and_keeps_prompt_unrendered(mock_logger: Mock, make_node: Any) -> None:
    node = make_node(task="{{TI: In Progress}} {{name}}", node_name="Step", current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_iteration_state("x"))

    assert prompt == "{{TI: In Progress}} {{name}}\nCurrent task: x"
    mock_logger.warning.assert_called_once()
    line = mock_logger.warning.call_args.args[0]
    assert "Step 2 of 5" in line and "iteration=2" in line
    assert "parse_failed=True" in line


@patch("codemie.workflows.nodes.context_resolution_log.logger")
def test_log_never_contains_values(mock_logger: Mock, make_node: Any) -> None:
    node = make_node(task="{{name}} {{ghost}}", current_task_key=CURRENT_TASK_KEY)

    node.get_task(_state({"secret": "Ann-secret"}))

    assert all("Ann" not in line and "Bob" not in line and "secret" not in line for line in _logged(mock_logger))


@pytest.mark.parametrize("broken", _BROKEN_SYNTAX)
@patch("codemie.workflows.nodes.context_resolution_log.logger")
def test_broken_template_logs_once_without_raising(mock_logger: Mock, make_node: Any, broken: str) -> None:
    node = make_node(task=broken, current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_state({"name": "Ann-secret"}))

    assert prompt.startswith(broken)
    mock_logger.warning.assert_called_once()
    assert all("Ann" not in line for line in _logged(mock_logger))


@pytest.mark.parametrize(
    ("error", "flag"),
    [
        (TemplateAnalysisCapReached(), "analysis_capped=True"),
        (RuntimeError("boom"), "analysis_error=True"),
    ],
)
@patch("codemie.workflows.nodes.context_resolution_log.logger")
def test_non_syntax_analysis_failure_warns_without_parse_failed(
    mock_logger: Mock, make_node: Any, error: Exception, flag: str
) -> None:
    node = make_node(task="{{name}}", node_name="Step")

    with patch("codemie.workflows.nodes.context_resolution_log.extract_context_names", side_effect=error):
        prompt = node.get_task(_state(with_item=False))

    assert prompt == "Ann"
    mock_logger.warning.assert_called_once()
    line = mock_logger.warning.call_args.args[0]
    assert flag in line and "parse_failed=False" in line


@patch("codemie.workflows.nodes.context_resolution_log.logger")
def test_item_text_does_not_change_log_line(mock_logger: Mock, make_node: Any) -> None:
    node = make_node(node_name="Step", current_task_key=CURRENT_TASK_KEY)
    node.get_task(_state({"text": "plain"}))
    plain = _logged(mock_logger)
    mock_logger.reset_mock()

    node.get_task(_state({"text": "{{TI: In Progress}} {{ ghost }} {% x %}"}))

    assert _logged(mock_logger) == plain


@patch("codemie.workflows.nodes.context_resolution_log.logger")
def test_item_field_with_markup_resolves_other_placeholders(mock_logger: Mock, make_node: Any) -> None:
    node = make_node(task="{{name}} {{field}}", current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_state({"field": "{{TI: x}}"}))

    assert prompt.startswith("Ann ")
    line = mock_logger.info.call_args.args[0]
    assert "resolved=['name', 'field']" in line


@patch("codemie.workflows.nodes.context_resolution_log.logger")
def test_present_key_rendering_empty_is_logged_unresolved_at_warning(mock_logger: Mock, make_node: Any) -> None:
    node = make_node(task="{{name}} {{field}}", current_task_key=CURRENT_TASK_KEY)

    node.get_task(_state({"field": ""}))

    mock_logger.warning.assert_called_once()
    line = mock_logger.warning.call_args.args[0]
    assert "resolved=['name']" in line
    assert "present_unresolved=['field']" in line
    assert "absent_from_context=[]" in line


def test_item_fields_do_not_leak_into_shared_context_store(make_node: Any) -> None:
    node = make_node(task="{{name}} {{field}}", current_task_key=CURRENT_TASK_KEY)
    state = _state({"field": "first"})
    store = state[CONTEXT_STORE_VARIABLE]
    before = dict(store)

    node.get_task(state)

    assert store == before


# --- EPMCDME-12619: advisory review findings ---


@pytest.mark.parametrize("task", ["-", ""])
def test_one_trailing_newline_of_item_is_dropped_for_placeholder_task(make_node: Any, task: str) -> None:
    node = make_node(task=task, current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_state("x\n"))

    assert prompt == "-\nCurrent task: x"


def test_item_key_named_string_value_does_not_replace_the_task(make_node: Any) -> None:
    node = make_node(task="Hello {{name}}", current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_state({"string_value": "hijacked"}))

    assert prompt == "Hello Ann\nCurrent task: {'string_value': 'hijacked'}"


def test_context_store_key_named_string_value_does_not_replace_the_task(make_node: Any) -> None:
    node = make_node(task="Hello {{name}}")
    state = _state(with_item=False)
    state[CONTEXT_STORE_VARIABLE]["string_value"] = "hijacked"

    assert node.get_task(state) == "Hello Ann"


def test_unrenderable_task_with_trailing_newline_gets_no_extra_blank_line(make_node: Any) -> None:
    node = make_node(task="{{TI: In Progress}} {{name}}\n", current_task_key=CURRENT_TASK_KEY)

    prompt = node.get_task(_state("x"))

    assert prompt == "{{TI: In Progress}} {{name}}\n\nCurrent task: x"


def test_context_is_resolved_once_per_prompt_build(make_node: Any) -> None:
    node = make_node(task="{{name}} {{other}}", current_task_key=CURRENT_TASK_KEY)

    with patch(
        "codemie.service.tools.dynamic_value_utils._recursively_resolve_values",
        wraps=dynamic_value_utils._recursively_resolve_values,
    ) as resolve:
        node.get_task(_state({"field": "x"}))

    resolve.assert_called_once()


@pytest.mark.parametrize("markup", ["{{Applied}} and {{Interested}}", "{{TI: In Progress}}", "{% x %} {{ y"])
def test_item_field_text_reaches_the_prompt_verbatim(make_node: Any, markup: str) -> None:
    node = make_node(task="{{name}}: {{description}}", current_task_key=CURRENT_TASK_KEY)
    item = {"description": f"status is {markup}"}

    prompt = node.get_task(_state(item))

    assert prompt == f"Ann: status is {markup}\nCurrent task: {item}"


@patch("codemie.workflows.nodes.context_resolution_log.logger")
def test_item_field_with_markup_is_logged_as_resolved(mock_logger: Mock, make_node: Any) -> None:
    node = make_node(task="{{name}} {{description}}", current_task_key=CURRENT_TASK_KEY)

    node.get_task(_state({"description": "{{Applied}}"}))

    mock_logger.warning.assert_not_called()
    assert "resolved=['name', 'description']" in mock_logger.info.call_args.args[0]


def test_store_values_still_resolve_recursively_next_to_an_item(make_node: Any) -> None:
    node = make_node(task="{{greeting}} {{field}}", current_task_key=CURRENT_TASK_KEY)
    state = _state({"field": "{{name}}"})
    state[CONTEXT_STORE_VARIABLE]["greeting"] = "Hi {{name}}"

    prompt = node.get_task(state)

    assert prompt.startswith("Hi Ann {{name}}\n")
