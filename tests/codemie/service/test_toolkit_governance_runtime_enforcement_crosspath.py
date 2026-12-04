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
Test Area: Toolkit Governance Runtime Enforcement — Cross-Path Flag-Off No-Op

Verifies that when the toolkit governance policy is off (flag off / no DB row,
i.e. `resolve_toolkit_policy()` returns `None`), each of the five runtime
enforcement routes wired in prior tasks is a true no-op: identical tool
lists/behavior, zero governance warnings recorded.

Routes covered:
1. `ToolkitService.get_tools` (filter_toolkits_by_policy)
2. `ToolNode._execute_regular_tool` (enforce_toolkit_policy_for_tools)
3. `ToolExecutionService.invoke` (enforce_toolkit_policy_for_tools)
4. `HedgingToolService.instantiate` — governance enforcement on this route was reverted;
   `instantiate` no longer calls any policy check, so it is unconditionally a no-op
   regardless of policy state. Kept here as a plain regression test that `instantiate`
   still resolves and returns the registered tool.
"""

from unittest.mock import Mock, patch

from codemie.core.models import AssistantChatRequest
from codemie.core.workflow_models import WorkflowNextState, WorkflowState, WorkflowConfig, WorkflowTool
from codemie.rest_api.models.assistant import Assistant, ToolDetails, ToolKitDetails
from codemie.rest_api.models.hedging import HedgingConfig, HedgingToolDetails
from codemie.rest_api.models.tool import ToolInvokeRequest
from codemie.rest_api.security.user import User
from codemie.service.toolkit_governance_warnings import get_toolkit_governance_warnings
from codemie.service.tools.hedging_tool_service import HedgingToolService
from codemie.service.tools.tool_execution_service import ToolExecutionService
from codemie.service.tools.toolkit_service import ToolkitService
from codemie.workflows.constants import CONTEXT_STORE_VARIABLE, MESSAGES_VARIABLE
from codemie.workflows.nodes.tool_node import ToolNode


def _make_assistant_and_request():
    assistant = Mock(spec=Assistant)
    assistant.id = "a1"
    assistant.name = "A"
    assistant.project = "p"
    assistant.toolkits = [ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")])]
    assistant.context = []
    assistant.assistant_ids = []
    assistant.skill_ids = []
    assistant.mcp_servers = []
    assistant.llm_model_type = "gpt-4"
    assistant.enable_image_generation = False
    assistant.created_by = None
    request = Mock(spec=AssistantChatRequest)
    request.text = "t"
    request.history = []
    request.top_k = 5
    request.tools_config = []
    request.conversation_id = "c1"
    request.mcp_server_single_usage = False
    request.enable_web_search = None
    request.enable_code_interpreter = None
    request.enable_image_generation = None
    request.image_generation_model = None
    request.metadata = {}
    user = Mock(spec=User)
    user.id = "u1"
    user.is_admin = False
    user.is_maintainer = False
    user.is_admin_or_maintainer = False
    return assistant, request, user


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_get_tools_unchanged_when_policy_off(mock_resolve):
    mock_resolve.return_value = None
    assistant, request, user = _make_assistant_and_request()
    with patch.object(ToolkitService, "get_core_tools", return_value=[]) as mock_core:
        with patch.object(ToolkitService, "add_context_tools", return_value=[]):
            with patch.object(ToolkitService, "_get_tools", return_value=([], [])):
                ToolkitService.get_tools(
                    assistant=assistant,
                    request=request,
                    user=user,
                    llm_model="gpt-4",
                    request_uuid="u",
                )
    assert [tk.toolkit for tk in mock_core.call_args.kwargs["assistant_toolkits"]] == ["Git"]
    assert "toolkit_governance_warnings" not in (request.metadata or {})
    assert get_toolkit_governance_warnings() == []


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
@patch("codemie.workflows.nodes.tool_node.VirtualAssistantService")
@patch("codemie.workflows.nodes.tool_node.ToolkitService")
@patch("codemie.workflows.nodes.tool_node.ToolsService")
def test_execute_regular_tool_unchanged_when_policy_off(
    mock_tools_service,
    mock_toolkit_service,
    mock_virtual_assistant_service,
    mock_resolve,
):
    mock_resolve.return_value = None

    mock_workflow_execution_service = Mock()
    mock_thought_queue = Mock()
    callback = Mock()
    mock_callbacks = [callback]
    mock_user = Mock()
    mock_user.id = "user_123"
    mock_user.username = "test_user"

    mock_tool_config = Mock(spec=WorkflowTool)
    mock_tool_config.id = "tool_1"
    mock_tool_config.tool = "test_tool"
    mock_tool_config.tool_args = {"arg1": "value1"}
    mock_tool_config.mcp_server = None
    mock_tool_config.tool_result_json_pointer = None
    mock_tool_config.resolve_dynamic_values_in_response = False
    mock_tool_config.input_key = None
    mock_tool_config.tokens_size_limit = None
    mock_tool_config.integration_alias = None
    mock_tool_config.pass_user_input = False

    mock_workflow_config = Mock(spec=WorkflowConfig)
    mock_workflow_config.project = "test_project"
    mock_workflow_config.tools = [mock_tool_config]
    mock_workflow_config.is_global = False
    mock_workflow_config.created_by = None

    mock_assistant = Mock()
    mock_assistant.id = "assistant_temp_123"
    mock_virtual_assistant_service.create_from_tool_config = Mock(return_value=mock_assistant)

    mock_tool = Mock()
    mock_tool.args_schema = {}
    mock_tool.execute = Mock(return_value="ok")
    mock_tools_service.find_tool_from_config = Mock(return_value=mock_tool)
    mock_toolkit_service.get_toolkit_methods = Mock(return_value=[])

    workflow_state = WorkflowState(
        id="tool_node", task="Execute tool", next=WorkflowNextState(state_id="next"), tool_id="tool_1"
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
    node._execute_regular_tool({CONTEXT_STORE_VARIABLE: {}, MESSAGES_VARIABLE: []})

    mock_tools_service.find_tool_from_config.assert_called_once()
    assert get_toolkit_governance_warnings() == []


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_invoke_unchanged_when_policy_off(mock_resolve):
    mock_resolve.return_value = None
    mock_request = Mock(spec=ToolInvokeRequest)
    mock_request.tool_creds = {"api_key": "test-key"}
    mock_user = Mock(spec=User)
    with patch.object(ToolExecutionService, "_is_file_dependent_tool", return_value=False):
        with patch.object(ToolExecutionService, "invoke_tool_with_direct_creds", return_value="result") as mock_direct:
            result = ToolExecutionService.invoke(mock_request, "git_clone", mock_user)
    mock_direct.assert_called_once_with(mock_request, "git_clone")
    assert result == "result"
    assert get_toolkit_governance_warnings() == []


def _make_toolkit(tool_name, tool_class=None):
    tool = Mock()
    tool.name = tool_name
    tool.tool_class = tool_class or Mock()
    toolkit = Mock()
    toolkit.tools = [tool]
    return toolkit


@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
def test_hedging_instantiate_unchanged_when_policy_off(mock_resolve):
    """HedgingToolService.instantiate no longer calls any governance check, so this patch
    has no effect on it; kept as a plain regression test that instantiate still resolves
    and returns the registered tool."""
    mock_resolve.return_value = None
    mock_instance = Mock()
    mock_class = Mock(return_value=mock_instance)
    toolkit = _make_toolkit("git_clone", tool_class=mock_class)
    cfg = HedgingConfig(tool=HedgingToolDetails(name="git_clone"))
    with patch("codemie.service.tools.hedging_tool_service.toolkit_provider") as mock_tp:
        mock_tp.get_hedgeable_toolkits.return_value = [toolkit]
        result = HedgingToolService.instantiate(cfg)
    assert result is mock_instance
    assert get_toolkit_governance_warnings() == []
