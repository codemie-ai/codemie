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

"""Every get_llm_by_credentials call is listed as passing the project its model was resolved for, or as cohort only.

A call that forgets the project is held to the cohort, which would replace a model the project allows. So is a caller
that leaves out the optional model_check of a tool builder, so those callers are listed too.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

SRC = Path(__file__).parents[3] / "src"
BUILDER = "get_llm_by_credentials"

CallSite = tuple[str, str]

PASSES_PROJECT: dict[CallSite, int] = {
    ("codemie/agents/assistant_agent.py", "AIToolsAgent._initialize_llm"): 1,
    ("codemie/agents/tools/code/base_tools.py", "SearchCodeRepoBaseToolMixin._filter_documents_by_relevance"): 1,
    ("codemie/agents/tools/code/read_files_tools.py", "build_chain"): 1,
    ("codemie/agents/tools/code/tools.py", "GetRepoFileTreeToolV2.filter_tree_by_relevance"): 1,
    ("codemie/agents/tools/kb/search_kb.py", "SearchKBTool.process_llm_routing_index"): 1,
    ("codemie/chains/kb_sources_selector_chain.py", "KBSourcesSelectorChain._chain"): 1,
    ("codemie/core/router_chat_model.py", "build_chat_model_for"): 2,
    (
        "codemie/service/conversation/history_compaction_service.py",
        "ConversationHistoryCompactionService._summarize_text_async",
    ): 1,
    (
        "codemie/service/conversation/history_compaction_service.py",
        "ConversationHistoryCompactionService._summarize_text",
    ): 1,
    ("codemie/service/search_and_rerank/kb.py", "SearchAndRerankKB._llm_routing"): 1,
    ("codemie/service/tools/toolkit_service.py", "ToolkitService._instantiate_tool"): 1,
    ("codemie/service/tools/toolkit_service.py", "ToolkitService._build_ocr_model"): 1,
    ("codemie/service/tools/toolkit_service.py", "ToolkitService._initialize_llm_for_files"): 1,
    ("codemie/service/tools/toolkit_settings_service.py", "ToolkitSettingService.get_git_tools_with_creds"): 1,
    ("codemie/service/tools/toolkit_settings_service.py", "ToolkitSettingService._build_git_tools_for_integration"): 1,
    ("codemie/service/tools/toolkit_settings_service.py", "ToolkitSettingService.get_file_system_toolkit"): 1,
    ("codemie/workflows/nodes/result_finalizer_node.py", "ResultFinalizerNode.execute"): 1,
    ("codemie/workflows/nodes/state_processor_node.py", "StateProcessorNode.execute"): 1,
    ("codemie/workflows/nodes/summarize_conversation_node.py", "SummarizeConversationNode.execute"): 1,
    (
        "codemie/workflows/nodes/summarize_conversation_node.py",
        "SummarizeConversationCommandNode._summarize_in_batches",
    ): 1,
    ("codemie/workflows/nodes/summarize_conversation_node.py", "SummarizeConversationCommandNode._summarize_single"): 1,
    ("codemie_tools/data_management/workspace/inspect_workspace_image_tool.py", "InspectWorkspaceImageTool.execute"): 1,
    ("codemie_tools/git/gitlab/gitlab_openai_tools.py", "OpenAIUpdateFileWholeTool._chain"): 1,
    ("codemie_tools/git/gitlab/gitlab_openai_tools.py", "OpenAIUpdateFileDiffTool.update_content"): 1,
}

COHORT_ONLY: dict[CallSite, int] = {
    (
        "codemie/datasource/azure_devops_wiki/azure_devops_wiki_datasource_processor.py",
        "AzureDevOpsWikiDatasourceProcessor._init_loader",
    ): 1,
    (
        "codemie/datasource/azure_devops_work_item/azure_devops_work_item_datasource_processor.py",
        "AzureDevOpsWorkItemDatasourceProcessor._init_loader",
    ): 1,
    (
        "codemie/datasource/code/code_summary_datasource_processor.py",
        "CodeSummaryDatasourceProcessor._process_chunk",
    ): 1,
    ("codemie/datasource/code/docs_generation_service.py", "DocsGenService._generate_readme"): 1,
    ("codemie/datasource/loader/file_extraction_utils.py", "_build_images_parser"): 1,
    ("codemie/service/assistant_generator_service.py", "PromptGeneratorChain.from_prompt_template"): 1,
    ("codemie/service/chat_naming_service.py", "ChatNamingService.generate_name"): 1,
    (
        "codemie/service/conversation_analysis/conversation_analysis_service.py",
        "ConversationAnalysisService._analyze_conversation",
    ): 1,
    ("codemie/service/skill_generator_service.py", "SkillGeneratorService.generate_skill_details"): 1,
    ("codemie/service/skill_service.py", "SkillService.generate_instructions"): 1,
    ("codemie/service/tools/tool_execution_service.py", "ToolExecutionService._create_toolkit_instance"): 1,
    ("codemie/service/tools/tool_execution_service.py", "ToolExecutionService.invoke_file_analysis_tool"): 1,
    ("codemie/service/tools/toolkit_service.py", "ToolkitService._build_file_vision_model"): 1,
    ("codemie/service/tools/toolkit_settings_service.py", "ToolkitSettingService._build_image_generator"): 1,
    (
        "codemie/service/workflow_execution/workflow_output_change_request_service.py",
        "WorkflowOutputChangeRequestService.run",
    ): 1,
    ("codemie/workflows/assistant_generator/nodes/validation/base_validation_node.py", "BaseValidationNode.llm"): 1,
    ("codemie/workflows/nodes/supervisor_node.py", "SupervisorNode.execute"): 1,
    ("codemie/workflows/workflow_generator/nodes/intent_analysis.py", "IntentAnalysisNode.__call__"): 1,
    ("codemie/workflows/workflow_generator/nodes/node_generator.py", "NodeGeneratorNode._generate_node"): 1,
    ("codemie/workflows/workflow_generator/nodes/refine_planner.py", "RefinePlannerNode.__call__"): 1,
    ("codemie/workflows/workflow_generator/nodes/step_planner.py", "StepPlannerNode.__call__"): 1,
    ("codemie/workflows/workflow_generator/nodes/tools_selector.py", "ToolsSelectorNode.select_tools_for_node"): 1,
}

TOOL_BUILDERS = frozenset(
    {
        "collect_agent_tools",
        "find_tool_from_config",
        "find_tool_with_access",
        "get_core_tools",
        "get_file_system_toolkit",
        "get_git_tools_for_integration",
        "get_git_tools_with_creds",
        "get_per_call_git_tools",
        "get_toolkit_methods",
    }
)

TOOLS_HELD_TO_THE_COHORT: dict[CallSite, int] = {
    ("codemie/service/tools/tool_execution_service.py", "ToolExecutionService._get_git_tools"): 1,
    ("codemie/service/tools/tool_execution_service.py", "ToolExecutionService._get_vcs_tools"): 1,
    ("codemie/service/tools/tool_execution_service.py", "ToolExecutionService.get_tool_with_system_integration"): 1,
    ("codemie/service/tools/tool_service.py", "ToolsService.find_tool_by_invoke_request"): 2,
}


def _name(node: ast.expr) -> str | None:
    return getattr(node, "id", None) or getattr(node, "attr", None)


def _is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _passes_model_check(call: ast.Call) -> bool:
    return any(
        (keyword.arg == "model_check" and not _is_none(keyword.value))
        or (
            keyword.arg is None
            and isinstance(keyword.value, ast.Call)
            and _name(keyword.value.func) == "model_check_kwargs"
        )
        for keyword in call.keywords
    )


def _calls(node: ast.AST, builders: frozenset[str], enclosing: tuple[str, ...] = ()) -> Iterator[tuple[str, bool]]:
    """The enclosing function of each builder call below the node, and whether the call passes a model check."""
    if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
        enclosing = (*enclosing, node.name)
    if isinstance(node, ast.Call) and _name(node.func) in builders:
        yield ".".join(enclosing), _passes_model_check(node)
    for child in ast.iter_child_nodes(node):
        yield from _calls(child, builders, enclosing)


def _call_sites(builders: frozenset[str]) -> tuple[Counter[CallSite], Counter[CallSite]]:
    passing: Counter[CallSite] = Counter()
    cohort_only: Counter[CallSite] = Counter()
    for path in SRC.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if not any(builder in source for builder in builders):
            continue
        for function, passes in _calls(ast.parse(source), builders):
            (passing if passes else cohort_only)[(path.relative_to(SRC).as_posix(), function)] += 1
    return passing, cohort_only


def _differences(found: Counter[CallSite], listed: dict[CallSite, int]) -> list[str]:
    return [
        f"{path}::{function}: found {found[path, function]}, listed {listed.get((path, function), 0)}"
        for path, function in sorted(found.keys() | listed.keys())
        if found[path, function] != listed.get((path, function), 0)
    ]


def test_every_call_is_listed_by_whether_it_passes_the_project():
    passing, cohort_only = _call_sites(frozenset({BUILDER}))

    assert {
        "passes the project": _differences(passing, PASSES_PROJECT),
        "cohort only": _differences(cohort_only, COHORT_ONLY),
    } == {"passes the project": [], "cohort only": []}


def test_every_caller_of_a_tool_builder_that_leaves_out_the_project_is_listed():
    _, cohort_only = _call_sites(TOOL_BUILDERS)

    assert _differences(cohort_only, TOOLS_HELD_TO_THE_COHORT) == []


def test_a_model_check_is_recognised_as_a_keyword_or_unpacked():
    source = """
class Tool:
    def named(self):
        return get_llm_by_credentials(llm_model="m", model_check=self.check)

    def unpacked(self):
        return deps.get_llm_by_credentials(llm_model="m", **model_check_kwargs(self.check))

    def forgotten(self):
        return get_llm_by_credentials(llm_model="m", **self.kwargs)

    def none(self):
        return get_llm_by_credentials(llm_model="m", model_check=None)
"""

    assert list(_calls(ast.parse(source), frozenset({BUILDER}))) == [
        ("Tool.named", True),
        ("Tool.unpacked", True),
        ("Tool.forgotten", False),
        ("Tool.none", False),
    ]
