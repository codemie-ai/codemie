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

"""Baseline (AC5) for ToolExecutionService with a KB + CODE + PROVIDER assistant, recorded on unmodified main."""

from unittest.mock import MagicMock, Mock, patch

import pytest

from codemie.agents.tools.kb.search_kb import SEARCH_KB_TOOL
from codemie.core.models import CodeFields
from codemie.rest_api.models.assistant import Assistant, Context, ContextType
from codemie.rest_api.models.index import IndexInfo, KnowledgeBaseIndexInfo
from codemie.rest_api.models.tool import DatasourceSearchInvokeRequest, ToolInvokeRequest
from codemie.rest_api.security.user import User
from codemie.service.tools.tool_execution_service import ToolExecutionService

MODULE = "codemie.service.tools.tool_execution_service"


def _context(name: str, ctx_type: ContextType) -> MagicMock:
    c = MagicMock(spec=Context)
    c.name = name
    c.context_type = ctx_type
    return c


def _assistant(first: ContextType) -> MagicMock:
    kinds = {
        ContextType.KNOWLEDGE_BASE: _context("kb-ds", ContextType.KNOWLEDGE_BASE),
        ContextType.CODE: _context("code-ds", ContextType.CODE),
        ContextType.PROVIDER: _context("prov-ds", ContextType.PROVIDER),
    }
    ordered = [kinds[first]] + [c for k, c in kinds.items() if k != first]
    a = MagicMock(spec=Assistant)
    a.id = "assistant-1"
    a.project = "proj"
    a.context = ordered
    return a


@pytest.fixture
def request_obj():
    return ToolInvokeRequest(project="proj", llm_model="gpt-4", tool_args={"query": "q"})


@pytest.fixture
def user():
    u = Mock(spec=User)
    u.id = "user-1"
    return u


def test_invoke_kb_first_builds_kb_tool_for_first_context(request_obj, user):
    kb_index = Mock(spec=KnowledgeBaseIndexInfo)
    kb_tool = Mock()
    with (
        patch(f"{MODULE}.ToolsService.find_toolkit_for_tool", return_value={"toolkit": "Research"}),
        patch(f"{MODULE}.ElasticSearchClient.is_configured", return_value=True),
        patch(f"{MODULE}.KnowledgeBaseIndexInfo.filter_by_project_and_repo", return_value=[kb_index]) as mock_filter,
        patch(f"{MODULE}.SearchKBTool", return_value=kb_tool) as mock_cls,
    ):
        result = ToolExecutionService._get_context_tools(
            _assistant(ContextType.KNOWLEDGE_BASE), request_obj, SEARCH_KB_TOOL.name, user
        )

    assert result is kb_tool
    mock_filter.assert_called_once_with(project_name="proj", repo_name="kb-ds")
    mock_cls.assert_called_once_with(index_info=kb_index, llm_model="gpt-4")


def test_invoke_provider_first_returns_no_context_tool(request_obj, user):
    with (
        patch(f"{MODULE}.ToolsService.find_toolkit_for_tool", return_value={"toolkit": "Research"}),
        patch(f"{MODULE}.ElasticSearchClient.is_configured", return_value=True),
    ):
        result = ToolExecutionService._get_context_tools(
            _assistant(ContextType.PROVIDER), request_obj, SEARCH_KB_TOOL.name, user
        )

    assert result is None


@pytest.mark.xfail(strict=True, reason="known failure on main, AC5/AR-4")
def test_invoke_code_first_resolves_code_fields_and_builds_code_tool(request_obj, user):
    code_fields = CodeFields(app_name="proj", repo_name="code-ds", index_type="code", repo_type="git")
    code_tool = Mock()
    with (
        patch(f"{MODULE}.ToolsService.find_toolkit_for_tool", return_value={"toolkit": "CodebaseTools"}),
        patch(f"{MODULE}.ElasticSearchClient.is_configured", return_value=True),
        patch.object(ToolExecutionService, "_get_code_tools", return_value=code_tool) as mock_code,
        patch(f"{MODULE}.ToolkitService._find_code_index", create=True),
    ):
        # The real AssistantService has no _get_code_fields on main, so this raises AttributeError.
        result = ToolExecutionService._get_context_tools(
            _assistant(ContextType.CODE), request_obj, "search_code_repo", user
        )

    assert result is code_tool
    mock_code.assert_called_once_with(code_fields, request_obj, "search_code_repo")


def test_datasource_search_tool_for_kb_code_and_provider_datasources():
    kb = Mock(spec=IndexInfo)
    kb.is_code_index = Mock(return_value=False)
    code = Mock(spec=IndexInfo)
    code.is_code_index = Mock(return_value=True)
    code.project_name = "proj"
    code.repo_name = "code-ds"
    code.index_type = "code"
    code.repo_type = "git"
    provider = Mock(spec=IndexInfo)
    provider.is_code_index = Mock(return_value=False)

    request = DatasourceSearchInvokeRequest(query="q", llm_model="gpt-4")

    with (
        patch(f"{MODULE}.SearchKBTool", return_value="kb_tool") as mock_kb,
        patch(f"{MODULE}.CodeToolkit.search_code_tool", return_value="code_tool") as mock_code,
    ):
        assert ToolExecutionService.get_search_tool(kb, request) == "kb_tool"
        assert ToolExecutionService.get_search_tool(provider, request) == "kb_tool"
        assert ToolExecutionService.get_search_tool(code, request) == "code_tool"

    assert mock_kb.call_args_list[0].kwargs == {"index_info": kb, "llm_model": "gpt-4"}
    assert mock_kb.call_args_list[1].kwargs == {"index_info": provider, "llm_model": "gpt-4"}
    kwargs = mock_code.call_args.kwargs
    assert kwargs["code_fields"].repo_name == "code-ds"
    assert kwargs["user_input"] == "q"
