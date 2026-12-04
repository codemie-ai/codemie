# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0

"""
Regression tests: toolkit governance must also restrict tools built from the assistant's
repository context (Git tools, code tools) and from its datasource contexts (knowledge-base
search, fallback code search/tree), which `add_context_tools` builds outside the
policy-filtered toolkit selection.
"""

from unittest.mock import MagicMock, Mock, patch

import pytest
from codemie_tools.base.file_object import FileObject
from codemie_tools.base.models import ToolSet
from codemie_tools.file_analysis.tool_vars import EMAIL_TOOL, FILE_ANALYSIS_TOOL, PDF_TOOL
from langchain_core.tools import StructuredTool

from codemie.agents.tools.code.tools_vars import CODE_SEARCH_TOOL, REPO_TREE_TOOL, REPO_TREE_TOOL_V2
from codemie.agents.tools.kb.search_kb import SEARCH_KB_TOOL
from codemie.core.models import AssistantChatRequest
from codemie.rest_api.models.assistant import Assistant, Context, ContextType, ToolDetails, ToolKitDetails
from codemie.rest_api.models.toolkit_governance_policy import ToolkitGovernancePolicy, ToolkitPolicyEntry
from codemie.rest_api.security.user import User
from codemie.service.toolkit_governance_warnings import get_toolkit_governance_warnings
from codemie.service.tools.toolkit_service import (
    READ_FILES_TOOL,
    TOOLKIT_GOVERNANCE_WARNINGS_METADATA_KEY,
    ToolkitService,
)

READ_TOOL = "list_branches_in_repo"
WRITE_TOOL = "create_file"
DELETE_TOOL = "delete_file"
CODEBASE_TOOLKIT = ToolSet.CODEBASE_TOOLS.value
FILE_ANALYSIS_TOOLKIT = ToolSet.FILE_ANALYSIS.value


@pytest.fixture(autouse=True)
def _no_catalog():
    with (
        patch("codemie.service.toolkit_governance_service._build_tool_owners", return_value={}),
        patch("codemie.service.toolkit_governance_service._external_toolkit_names", return_value=set()),
    ):
        yield


@pytest.fixture
def git_factory():
    """Stands in for the real Git tool factory, which returns every Git tool regardless of policy."""
    all_git_tools = [
        StructuredTool.from_function(func=lambda: "ok", name=name, description=name)
        for name in (READ_TOOL, WRITE_TOOL, DELETE_TOOL)
    ]
    with patch(
        "codemie.service.tools.toolkit_service.ToolkitSettingService.get_git_tools_with_creds",
        return_value=all_git_tools,
    ) as factory:
        yield factory


def _tool(name: str) -> StructuredTool:
    return StructuredTool.from_function(func=lambda: "ok", name=name, description=name)


@pytest.fixture
def code_toolkit():
    with patch("codemie.service.tools.toolkit_service.CodeToolkit") as mock_code_toolkit:
        mock_code_toolkit.get_repo_tree_tool.return_value = _tool(REPO_TREE_TOOL.name)
        mock_code_toolkit.search_code_tool.return_value = _tool(CODE_SEARCH_TOOL.name)
        yield mock_code_toolkit


@pytest.fixture
def kb_toolkit():
    """Stands in for the KB tool factory, which returns the search tool regardless of policy."""
    with (
        patch("codemie.service.tools.toolkit_service.KBToolkit") as mock_kb_toolkit,
        patch.object(ToolkitService, "_find_index", return_value=MagicMock()),
    ):
        mock_kb_toolkit.get_tools.return_value = [_tool(SEARCH_KB_TOOL.name)]
        yield mock_kb_toolkit


@pytest.fixture
def file_toolkit():
    """Stands in for the file-analysis factories, which build their tools regardless of policy."""
    toolkit = MagicMock()
    toolkit.get_tools.return_value = [_tool(FILE_ANALYSIS_TOOL.name), _tool(PDF_TOOL.name)]
    with (
        patch("codemie.service.tools.toolkit_service.MarkdownCacheService") as cache_service,
        patch("codemie.service.tools.toolkit_service.FileAnalysisToolkit.get_toolkit", return_value=toolkit),
        patch.object(ToolkitService, "_initialize_llm_for_files", return_value=(None, True)),
        patch(
            "codemie.service.tools.toolkit_service.EmailAnalysisTool",
            side_effect=lambda **_: _tool(EMAIL_TOOL.name),
        ),
    ):
        cache_service.return_value.get_preconverted.return_value = {}
        yield toolkit


def _document() -> FileObject:
    return FileObject(name="doc.html", content=b"<html/>", mime_type="text/html", owner="user1")


def _assistant(toolkits: list[ToolKitDetails], context_type: ContextType = ContextType.CODE) -> Assistant:
    return Assistant(
        id="assistant-1",
        name="repo-assistant",
        project="project",
        description="d",
        system_prompt="p",
        llm_model_type="gpt-4",
        toolkits=toolkits,
        context=[Context(context_type=context_type, name="repo")],
    )


def _git_toolkit(*tool_names: str) -> ToolKitDetails:
    return ToolKitDetails(toolkit=ToolSet.GIT, tools=[ToolDetails(name=name) for name in tool_names])


def _request() -> Mock:
    request = Mock(spec=AssistantChatRequest)
    request.text = "t"
    request.history = []
    request.top_k = 5
    request.tools_config = []
    request.conversation_id = "c1"
    request.history_index = None
    request.metadata = {}
    request.mcp_server_single_usage = False
    request.enable_web_search = None
    request.enable_code_interpreter = None
    request.enable_image_generation = None
    request.image_generation_model = None
    return request


def _get_tools(
    assistant: Assistant,
    policy: ToolkitGovernancePolicy | None,
    exclude_extra_context_tools: bool = True,
    request: Mock | None = None,
    file_objects: list[FileObject] | None = None,
) -> list:
    request = request or _request()
    user = Mock(spec=User)
    user.id = "u1"
    user.is_admin = False

    with (
        patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=policy),
        patch("codemie.service.tools.toolkit_service.ElasticSearchClient.is_configured", return_value=True),
        patch.object(ToolkitService, "_get_code_fields", return_value=MagicMock()),
        patch.object(ToolkitService, "get_core_tools", return_value=[]),
        patch.object(ToolkitService, "_get_tools", return_value=([], [])),
    ):
        return ToolkitService.get_tools(
            assistant=assistant,
            request=request,
            user=user,
            llm_model="gpt-4",
            request_uuid="req-1",
            exclude_extra_context_tools=exclude_extra_context_tools,
            file_objects=file_objects,
        )


def _names(tools: list) -> set[str]:
    return {tool.name for tool in tools}


def test_blocked_git_tools_are_not_rebuilt_from_repo_context(git_factory, code_toolkit):
    assistant = _assistant([_git_toolkit(READ_TOOL, WRITE_TOOL, DELETE_TOOL)])
    policy = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=[READ_TOOL])])

    tools = _get_tools(assistant, policy)

    assert _names(tools) & {READ_TOOL, WRITE_TOOL, DELETE_TOOL} == {READ_TOOL}


def test_unapproved_git_toolkit_builds_no_git_tools(git_factory, code_toolkit):
    assistant = _assistant([_git_toolkit(READ_TOOL, WRITE_TOOL)])
    policy = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="Research")])

    tools = _get_tools(assistant, policy)

    assert _names(tools) & {READ_TOOL, WRITE_TOOL, DELETE_TOOL} == set()
    git_factory.assert_not_called()


def test_blocked_code_tool_is_not_rebuilt_from_repo_context(git_factory, code_toolkit):
    assistant = _assistant([ToolKitDetails(toolkit=ToolSet.GIT, tools=[ToolDetails(name=READ_FILES_TOOL.name)])])
    policy = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=[READ_TOOL])])

    _get_tools(assistant, policy)

    code_toolkit.read_files_tool.assert_not_called()


def test_stored_assistant_toolkits_are_not_mutated(git_factory, code_toolkit):
    assistant = _assistant([_git_toolkit(READ_TOOL, WRITE_TOOL, DELETE_TOOL)])
    policy = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=[READ_TOOL])])

    _get_tools(assistant, policy)

    assert [tool.name for tool in assistant.toolkits[0].tools] == [READ_TOOL, WRITE_TOOL, DELETE_TOOL]


def test_all_git_tools_built_when_policy_off(git_factory, code_toolkit):
    assistant = _assistant([_git_toolkit(READ_TOOL, WRITE_TOOL, DELETE_TOOL)])

    tools = _get_tools(assistant, policy=None)

    assert {READ_TOOL, WRITE_TOOL, DELETE_TOOL} <= _names(tools)


def _add_smart_context_tools(assistant: Assistant, policy: ToolkitGovernancePolicy | None) -> list:
    user = Mock(spec=User)
    user.id = "u1"
    user.is_admin = False

    with (
        patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=policy),
        patch("codemie.service.tools.toolkit_service.ElasticSearchClient.is_configured", return_value=True),
        patch.object(ToolkitService, "_get_code_fields", return_value=MagicMock()),
    ):
        return ToolkitService.add_context_tools(
            assistant, _request(), "gpt-4", user, "req-1", smart_tool_selection_enabled=True
        )


def test_smart_selection_does_not_rebuild_blocked_git_tools(git_factory, code_toolkit):
    policy = _policy("Git", tools=[READ_TOOL])

    tools = _add_smart_context_tools(_assistant([]), policy)

    assert _names(tools) & {READ_TOOL, WRITE_TOOL, DELETE_TOOL} == {READ_TOOL}


def test_smart_selection_builds_no_git_tools_when_git_toolkit_is_unapproved(git_factory, code_toolkit):
    tools = _add_smart_context_tools(_assistant([]), RESEARCH_ONLY)

    assert _names(tools) & {READ_TOOL, WRITE_TOOL, DELETE_TOOL} == set()


def test_smart_selection_builds_all_git_tools_when_policy_off(git_factory, code_toolkit):
    tools = _add_smart_context_tools(_assistant([]), policy=None)

    assert {READ_TOOL, WRITE_TOOL, DELETE_TOOL} <= _names(tools)


def test_smart_selection_builds_no_code_tools_when_codebase_toolkit_is_unapproved(git_factory, code_toolkit):
    _add_smart_context_tools(_assistant([]), RESEARCH_ONLY)

    code_toolkit.search_code_by_path_tool.assert_not_called()
    code_toolkit.read_files_tool.assert_not_called()
    code_toolkit.read_files_with_summary_tool.assert_not_called()
    code_toolkit.get_repo_tree_tool.assert_not_called()
    code_toolkit.search_code_tool.assert_not_called()


def test_smart_selection_builds_only_the_approved_code_tools(git_factory, code_toolkit):
    policy = _policy(CODEBASE_TOOLKIT, tools=[READ_FILES_TOOL.name, CODE_SEARCH_TOOL.name])

    _add_smart_context_tools(_assistant([]), policy)

    code_toolkit.read_files_tool.assert_called_once()
    code_toolkit.search_code_tool.assert_called_once()
    assert code_toolkit.search_code_tool.call_args.kwargs["with_filtering"] is False
    code_toolkit.search_code_by_path_tool.assert_not_called()
    code_toolkit.read_files_with_summary_tool.assert_not_called()
    code_toolkit.get_repo_tree_tool.assert_not_called()


def test_smart_selection_does_not_build_blocked_filtering_variants(git_factory, code_toolkit):
    policy = _policy(CODEBASE_TOOLKIT, tools=[REPO_TREE_TOOL.name, CODE_SEARCH_TOOL.name])

    _add_smart_context_tools(_assistant([]), policy)

    for factory in (code_toolkit.get_repo_tree_tool, code_toolkit.search_code_tool):
        factory.assert_called_once()
        assert factory.call_args.kwargs["with_filtering"] is False


RESEARCH_ONLY = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="Research")])
CONTEXT_TOOLS = {SEARCH_KB_TOOL.name, REPO_TREE_TOOL.name, CODE_SEARCH_TOOL.name}


def _policy(toolkit: str, tools: list[str] | None = None) -> ToolkitGovernancePolicy:
    return ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit=toolkit, tools=tools)])


def test_unapproved_codebase_toolkit_builds_no_kb_search_tool(git_factory, code_toolkit, kb_toolkit):
    assistant = _assistant([], ContextType.KNOWLEDGE_BASE)

    tools = _get_tools(assistant, RESEARCH_ONLY)

    assert SEARCH_KB_TOOL.name not in _names(tools)
    kb_toolkit.get_tools.assert_not_called()


def test_approved_codebase_toolkit_builds_kb_search_tool(git_factory, code_toolkit, kb_toolkit):
    assistant = _assistant([], ContextType.KNOWLEDGE_BASE)

    tools = _get_tools(assistant, _policy(CODEBASE_TOOLKIT))

    assert SEARCH_KB_TOOL.name in _names(tools)


def test_kb_search_tool_missing_from_approved_tool_list_is_not_built(git_factory, code_toolkit, kb_toolkit):
    assistant = _assistant([], ContextType.KNOWLEDGE_BASE)

    tools = _get_tools(assistant, _policy(CODEBASE_TOOLKIT, tools=["some_other_tool"]))

    assert SEARCH_KB_TOOL.name not in _names(tools)


def test_unapproved_codebase_toolkit_builds_no_fallback_code_tools(git_factory, code_toolkit, kb_toolkit):
    assistant = _assistant([])

    tools = _get_tools(assistant, RESEARCH_ONLY, exclude_extra_context_tools=False)

    assert _names(tools) & CONTEXT_TOOLS == set()
    code_toolkit.get_repo_tree_tool.assert_not_called()
    code_toolkit.search_code_tool.assert_not_called()


def test_approved_codebase_toolkit_builds_fallback_code_tools(git_factory, code_toolkit, kb_toolkit):
    assistant = _assistant([])

    tools = _get_tools(assistant, _policy(CODEBASE_TOOLKIT), exclude_extra_context_tools=False)

    assert {REPO_TREE_TOOL.name, CODE_SEARCH_TOOL.name} <= _names(tools)


def test_only_fallback_code_tool_missing_from_approved_tool_list_is_blocked(git_factory, code_toolkit, kb_toolkit):
    assistant = _assistant([])

    tools = _get_tools(assistant, _policy(CODEBASE_TOOLKIT, tools=[CODE_SEARCH_TOOL.name]), False)

    assert _names(tools) & CONTEXT_TOOLS == {CODE_SEARCH_TOOL.name}


def test_selected_filtering_code_tool_is_built_without_the_basic_tool_being_approved(
    git_factory, code_toolkit, kb_toolkit
):
    selected = ToolKitDetails(toolkit=ToolSet.CODEBASE_TOOLS, tools=[ToolDetails(name=REPO_TREE_TOOL_V2.name)])
    assistant = _assistant([selected])

    _get_tools(assistant, _policy(CODEBASE_TOOLKIT, tools=[REPO_TREE_TOOL_V2.name]))

    code_toolkit.get_repo_tree_tool.assert_called_once()
    assert code_toolkit.get_repo_tree_tool.call_args.kwargs["with_filtering"] is True


@pytest.mark.parametrize("context_type", [ContextType.KNOWLEDGE_BASE, ContextType.CODE])
def test_context_tools_are_built_when_policy_off(git_factory, code_toolkit, kb_toolkit, context_type):
    assistant = _assistant([], context_type)

    tools = _get_tools(assistant, policy=None, exclude_extra_context_tools=False)

    expected = (
        {SEARCH_KB_TOOL.name}
        if context_type == ContextType.KNOWLEDGE_BASE
        else {
            REPO_TREE_TOOL.name,
            CODE_SEARCH_TOOL.name,
        }
    )
    assert expected <= _names(tools)


def test_blocked_context_tool_is_reported_alongside_blocked_toolkits(git_factory, code_toolkit, kb_toolkit):
    request = _request()
    assistant = _assistant([_git_toolkit(READ_TOOL)], ContextType.KNOWLEDGE_BASE)

    _get_tools(assistant, RESEARCH_ONLY, request=request)

    warnings = request.metadata[TOOLKIT_GOVERNANCE_WARNINGS_METADATA_KEY]
    assert {(warning["toolkit"], warning["tool"]) for warning in warnings} == {
        ("Git", None),
        (CODEBASE_TOOLKIT, SEARCH_KB_TOOL.name),
    }


FILE_TOOLS = {FILE_ANALYSIS_TOOL.name, PDF_TOOL.name, EMAIL_TOOL.name}


def test_unapproved_file_analysis_toolkit_builds_no_attachment_tools(git_factory, code_toolkit, file_toolkit):
    request = _request()

    tools = _get_tools(_assistant([]), RESEARCH_ONLY, request=request, file_objects=[_document()])

    assert _names(tools) & FILE_TOOLS == set()
    warnings = request.metadata[TOOLKIT_GOVERNANCE_WARNINGS_METADATA_KEY]
    assert sorted((warning["toolkit"], warning["tool"]) for warning in warnings) == sorted(
        (FILE_ANALYSIS_TOOLKIT, name) for name in FILE_TOOLS
    )


def test_approved_file_analysis_toolkit_builds_attachment_tools(git_factory, code_toolkit, file_toolkit):
    tools = _get_tools(_assistant([]), _policy(FILE_ANALYSIS_TOOLKIT), file_objects=[_document()])

    assert _names(tools) >= FILE_TOOLS


def test_only_file_tools_missing_from_approved_tool_list_are_blocked(git_factory, code_toolkit, file_toolkit):
    policy = _policy(FILE_ANALYSIS_TOOLKIT, tools=[PDF_TOOL.name])

    tools = _get_tools(_assistant([]), policy, file_objects=[_document()])

    assert _names(tools) & FILE_TOOLS == {PDF_TOOL.name}


def test_attachment_tools_are_built_when_policy_off(git_factory, code_toolkit, file_toolkit):
    tools = _get_tools(_assistant([]), policy=None, file_objects=[_document()])

    assert _names(tools) >= FILE_TOOLS


def test_image_tools_are_not_governed(git_factory, code_toolkit, file_toolkit):
    image = FileObject(name="a.png", content=b"x", mime_type="image/png", owner="user1")

    with (
        patch.object(ToolkitService, "_initialize_llm_for_files", return_value=(MagicMock(), False)),
        patch.object(ToolkitService, "_process_image_files", return_value=[_tool("image_tool")]),
    ):
        tools = _get_tools(_assistant([]), RESEARCH_ONLY, file_objects=[image])

    assert "image_tool" in _names(tools)
    assert EMAIL_TOOL.name not in _names(tools)


@pytest.mark.parametrize("tool", [READ_FILES_TOOL, REPO_TREE_TOOL_V2])
def test_builtin_code_tool_filed_under_plugin_toolkit_is_not_built(git_factory, code_toolkit, tool):
    """Context tools find their selection by tool name, so a built-in tool must not slip through
    by being filed under the exempt Plugin toolkit."""
    assistant = _assistant([ToolKitDetails(toolkit="Plugin", tools=[ToolDetails(name=tool.name)])])

    with patch(
        "codemie.service.toolkit_governance_service._build_tool_owners",
        return_value={tool.name: {CODEBASE_TOOLKIT}},
    ):
        _get_tools(assistant, RESEARCH_ONLY)

    code_toolkit.read_files_tool.assert_not_called()
    code_toolkit.get_repo_tree_tool.assert_not_called()


def test_plugin_toolkit_own_tool_is_kept_in_the_context_selection(git_factory, code_toolkit):
    assistant = _assistant([ToolKitDetails(toolkit="Plugin", tools=[ToolDetails(name="my_plugin_tool")])])
    request = _request()

    _get_tools(assistant, RESEARCH_ONLY, request=request)

    assert TOOLKIT_GOVERNANCE_WARNINGS_METADATA_KEY not in request.metadata


PLACES_TOOL = "google_places"
PLACES_FIND_NEAR_TOOL = "google_places_find_near"
RESEARCH_TOOLKIT = ToolSet.RESEARCH.value


def _build_credential_tools(assistant: Assistant, policy: ToolkitGovernancePolicy | None) -> list:
    """Run `add_tools_with_creds` against a Research factory that builds both Places tools, as the real one does."""
    user = Mock(spec=User)
    user.id = "u1"
    factory = {ToolSet.RESEARCH: lambda *_: [_tool(PLACES_TOOL), _tool(PLACES_FIND_NEAR_TOOL)]}
    with (
        patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy", return_value=policy),
        patch.object(ToolkitService, "get_toolkit_methods", return_value=factory),
    ):
        return ToolkitService.add_tools_with_creds(assistant, user, "gpt-4", "req-1", _request())


def _research_assistant() -> Assistant:
    return _assistant([ToolKitDetails(toolkit=ToolSet.RESEARCH, tools=[ToolDetails(name=PLACES_TOOL)])])


def test_tool_sharing_a_name_prefix_with_an_approved_tool_is_not_built():
    get_toolkit_governance_warnings()

    tools = _build_credential_tools(_research_assistant(), _policy(RESEARCH_TOOLKIT, tools=[PLACES_TOOL]))

    assert _names(tools) == {PLACES_TOOL}
    assert [(w["toolkit"], w["tool"]) for w in get_toolkit_governance_warnings()] == [
        (RESEARCH_TOOLKIT, PLACES_FIND_NEAR_TOOL)
    ]


def test_prefixed_tool_is_built_when_policy_approves_it():
    tools = _build_credential_tools(
        _research_assistant(), _policy(RESEARCH_TOOLKIT, tools=[PLACES_TOOL, PLACES_FIND_NEAR_TOOL])
    )

    assert _names(tools) == {PLACES_TOOL, PLACES_FIND_NEAR_TOOL}


def test_prefixed_tool_is_built_when_toolkit_has_no_tool_restriction():
    tools = _build_credential_tools(_research_assistant(), _policy(RESEARCH_TOOLKIT))

    assert _names(tools) == {PLACES_TOOL, PLACES_FIND_NEAR_TOOL}


def test_prefixed_tool_is_built_when_policy_off():
    tools = _build_credential_tools(_research_assistant(), policy=None)

    assert _names(tools) == {PLACES_TOOL, PLACES_FIND_NEAR_TOOL}


def test_credential_tool_block_is_forwarded_to_the_request():
    assistant = _research_assistant()
    request = _request()
    user = Mock(spec=User)
    user.id = "u1"
    user.is_admin = False
    factory = {ToolSet.RESEARCH: lambda *_: [_tool(PLACES_TOOL), _tool(PLACES_FIND_NEAR_TOOL)]}

    with (
        patch(
            "codemie.service.toolkit_governance_service.resolve_toolkit_policy",
            return_value=_policy(RESEARCH_TOOLKIT, tools=[PLACES_TOOL]),
        ),
        patch.object(ToolkitService, "get_toolkit_methods", return_value=factory),
        patch.object(ToolkitService, "get_core_tools", return_value=[]),
        patch.object(ToolkitService, "_get_code_fields", return_value=MagicMock()),
        patch("codemie.service.tools.toolkit_service.ElasticSearchClient.is_configured", return_value=True),
        patch("codemie.service.tools.toolkit_service.config.MCP_CONNECT_ENABLED", False),
    ):
        tools = ToolkitService.get_tools(
            assistant=assistant, request=request, user=user, llm_model="gpt-4", request_uuid="req-1"
        )

    assert PLACES_FIND_NEAR_TOOL not in _names(tools)
    forwarded = request.metadata[TOOLKIT_GOVERNANCE_WARNINGS_METADATA_KEY]
    assert (RESEARCH_TOOLKIT, PLACES_FIND_NEAR_TOOL) in [(w["toolkit"], w["tool"]) for w in forwarded]
