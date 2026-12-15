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

"""Per-call Git tools outside chat: workflow tool nodes and standalone invoke lookup.

Ported from EPMCDME-14345_git-toolkit-repo-direct-settings's
tests/codemie/service/tools/test_tool_service_git_per_call.py, dropping
test_workflow_tool_node_without_integration_uses_host_lookup (host-routed lookup, EPMCDME-15248,
is out of scope here) and test_entries_with_different_integrations_are_not_pinned /
test_workflow_assistant_node_entries_share_one_integration: those exercise
ToolkitService.get_per_call_git_tools directly (Task 6's own pinning/mixed-integration coverage
in test_toolkit_service_git_per_call.py) rather than the tool_service.py lookups this file
targets, and one of them patches the excluded ToolkitSettingService.get_git_tools_by_host symbol.
"""

from unittest.mock import MagicMock, patch

import pytest
from codemie_tools.base.models import ToolSet

from codemie.core.workflow_models import WorkflowTool
from codemie.rest_api.models.assistant import Context, ContextType, ToolDetails, ToolKitDetails, VirtualAssistant
from codemie.service.tools import ToolkitService
from codemie.service.tools.tool_service import ToolsService
from codemie.service.tools.toolkit_settings_service import ToolkitSettingService


def _setting(setting_id):
    setting = MagicMock()
    setting.id = setting_id
    return setting


def _git_toolkit(tool_name, setting_id):
    toolkit = MagicMock(spec=ToolKitDetails)
    toolkit.toolkit = ToolSet.GIT
    toolkit.settings = None
    tool = MagicMock(spec=ToolDetails)
    tool.name = tool_name
    tool.settings = _setting(setting_id)
    toolkit.tools = [tool]
    toolkit.get_tool_configs.return_value = []
    return toolkit


def _assistant(toolkits):
    assistant = MagicMock(spec=VirtualAssistant)
    assistant.id = "va-1"
    assistant.name = "virtual"
    assistant.project = "demo"
    assistant.toolkits = toolkits
    assistant.context = []
    return assistant


def _tool(name):
    tool = MagicMock(metadata=None)
    tool.name = name
    return tool


@pytest.fixture
def per_call_tools():
    tools = [_tool("create_branch"), _tool("create_file")]
    with patch.object(ToolkitSettingService, "get_git_tools_for_integration", return_value=tools) as get_tools:
        yield tools, get_tools


def test_workflow_tool_node_finds_per_call_git_tool(per_call_tools):
    tools, get_tools = per_call_tools
    toolkit = _git_toolkit("create_branch", "int-1")
    with (
        patch.object(ToolsService, "get_toolkit_from_workflow_tool_config", return_value=toolkit),
        patch.object(ToolkitService, "get_core_tools", return_value=[]),
    ):
        tool = ToolsService.find_tool_from_config(
            WorkflowTool(id="n1", tool="create_branch"),
            {},
            _assistant([toolkit]),
            MagicMock(id="runner"),
            "demo",
            owner_user_id="owner",
            execution_id="exec-1",
        )
    assert tool is tools[0]
    kwargs = get_tools.call_args.kwargs
    assert kwargs["setting_id"] == "int-1" and kwargs["user_id"] == "owner" and kwargs["request_uuid"] == "exec-1"


def test_standalone_invoke_finds_per_call_git_tool(per_call_tools):
    tools, get_tools = per_call_tools
    toolkit = _git_toolkit("create_file", "int-1")
    with (
        patch.object(ToolsService, "get_toolkit", return_value=toolkit),
        patch.object(ToolkitService, "get_core_tools", return_value=[]),
    ):
        tool = ToolsService.find_tool_by_invoke_request(
            "create_file", {}, _assistant([toolkit]), MagicMock(id="u-1"), "demo"
        )
    assert tool is tools[1]
    assert get_tools.call_args.kwargs["user_id"] == "u-1"


def _code_context_assistant(toolkit):
    assistant = _assistant([toolkit])
    assistant.context = [Context(context_type=ContextType.CODE, name="repo-ds")]
    return assistant


def test_workflow_tool_node_with_code_context_uses_datasource_tools():
    """A code datasource plus an integration alias keeps main's datasource-bound Git tools."""
    toolkit = _git_toolkit("create_branch", "int-1")
    datasource_tools = [_tool("create_branch")]
    git_method = MagicMock(return_value=datasource_tools)
    with (
        patch.object(ToolsService, "get_toolkit_from_workflow_tool_config", return_value=toolkit),
        patch.object(ToolkitService, "get_core_tools", return_value=[]),
        patch.object(ToolkitService, "get_per_call_git_tools") as per_call,
    ):
        tool = ToolsService.find_tool_from_config(
            WorkflowTool(id="n1", tool="create_branch", integration_alias="gh"),
            {ToolSet.GIT: git_method},
            _code_context_assistant(toolkit),
            MagicMock(id="runner"),
            "demo",
            owner_user_id="owner",
            execution_id="exec-1",
        )
    assert tool is datasource_tools[0]
    per_call.assert_not_called()
    git_method.assert_called_once()


def test_standalone_invoke_with_code_context_uses_datasource_tools():
    toolkit = _git_toolkit("create_file", "int-1")
    datasource_tools = [_tool("create_file")]
    git_method = MagicMock(return_value=datasource_tools)
    with (
        patch.object(ToolsService, "get_toolkit", return_value=toolkit),
        patch.object(ToolkitService, "get_core_tools", return_value=[]),
        patch.object(ToolkitService, "get_per_call_git_tools") as per_call,
    ):
        tool = ToolsService.find_tool_by_invoke_request(
            "create_file", {ToolSet.GIT: git_method}, _code_context_assistant(toolkit), MagicMock(id="u-1"), "demo"
        )
    assert tool is datasource_tools[0]
    per_call.assert_not_called()
