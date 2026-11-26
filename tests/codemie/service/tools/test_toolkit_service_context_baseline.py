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

"""Baseline (AC3) for ToolkitService.add_context_tools on an assistant without any context override."""

from unittest.mock import MagicMock, Mock, patch

from codemie.core.constants import CodeIndexType
from codemie.rest_api.models.assistant import Assistant, AssistantChatRequest, Context, ContextType
from codemie.rest_api.models.index import CodeIndexInfo, KnowledgeBaseIndexInfo, ProviderIndexInfo
from codemie.rest_api.security.user import User
from codemie.service.tools import ToolkitService

MODULE = "codemie.service.tools.toolkit_service"


def _tool(name: str) -> Mock:
    tool = Mock()
    tool.name = name
    return tool


def _context(name: str, ctx_type: ContextType) -> MagicMock:
    c = MagicMock(spec=Context)
    c.name = name
    c.context_type = ctx_type
    return c


def test_add_context_tools_without_field_kb_code_provider():
    provider_tool = _tool("provider_tool")
    provider_tool_cls = Mock(return_value=provider_tool)
    provider_tool_cls.base_name = "provider_base"
    provider_toolkit_cls = Mock()
    provider_toolkit_cls.return_value.get_datasource_tools.return_value = [provider_tool_cls]

    declared_tool = Mock()
    declared_tool.name = "provider_base"
    declared_toolkit = Mock()
    declared_toolkit.tools = [declared_tool]

    assistant = MagicMock(spec=Assistant)
    assistant.id = "assistant-1"
    assistant.project = "test-project"
    assistant.temperature = None
    assistant.top_p = None
    assistant.disabled_context_tools = []
    assistant.toolkits = [declared_toolkit]
    assistant.context = [
        _context("kb-ds", ContextType.KNOWLEDGE_BASE),
        _context("code-ds", ContextType.CODE),
        _context("prov-ds", ContextType.PROVIDER),
    ]

    request = Mock(spec=AssistantChatRequest)
    request.conversation_id = None
    request.history_index = None
    request.top_k = 5
    request.text = "hello"
    user = Mock(spec=User)
    user.id = "user-1"

    kb_index = Mock(spec=KnowledgeBaseIndexInfo)
    prov_index = Mock()
    prov_index.provider_fields.provider_id = "prov-1"
    code_index = Mock(spec=CodeIndexInfo)
    code_index.index_type = CodeIndexType.CODE.value
    code_index.repo_type = "git"

    def find_index(klass, project_name, repo_name):
        return {KnowledgeBaseIndexInfo: kb_index, ProviderIndexInfo: prov_index}[klass]

    with (
        patch.object(ToolkitService, "_find_index", side_effect=find_index) as mock_find_index,
        patch.object(ToolkitService, "_find_code_index", return_value=code_index) as mock_find_code,
        patch.object(ToolkitService, "_add_git_related_tools"),
        patch(f"{MODULE}.ElasticSearchClient.is_configured", return_value=True),
        patch(f"{MODULE}.KBToolkit.get_tools", return_value=[_tool("kb_tool")]) as mock_kb,
        patch(f"{MODULE}.CodeToolkit.get_repo_tree_tool", return_value=_tool("repo_tree")),
        patch(f"{MODULE}.CodeToolkit.search_code_tool", return_value=_tool("code_search")),
        patch(f"{MODULE}.ProviderToolkitsFactory.get_toolkits_for_provider", return_value=[provider_toolkit_cls]),
    ):
        tools = ToolkitService.add_context_tools(
            assistant=assistant, request=request, llm_model="gpt-4", user=user, request_uuid="req-1"
        )

    assert [t.name for t in tools] == ["kb_tool", "repo_tree", "code_search", "provider_tool"]
    assert mock_find_index.call_args_list[0].kwargs == {
        "klass": KnowledgeBaseIndexInfo,
        "project_name": "test-project",
        "repo_name": "kb-ds",
    }
    assert mock_find_index.call_args_list[1].kwargs == {
        "klass": ProviderIndexInfo,
        "project_name": "test-project",
        "repo_name": "prov-ds",
    }
    assert mock_find_index.call_count == 2
    mock_find_code.assert_called_once_with(project_name="test-project", repo_name="code-ds")
    mock_kb.assert_called_once_with(kb_index=kb_index, llm_model="gpt-4")
