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

"""Tools that build a model during the run use the project the agent's model was resolved for."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.tools import BaseTool

from codemie.agents.assistant_agent import AIToolsAgent
from codemie.agents.langgraph_agent import LangGraphAgent
from codemie.agents.tools.code.read_files_tools import ReadFileFromStorageWithSummaryTool
from codemie.agents.tools.code.tools import GetRepoFileTreeToolV2, SearchCodeRepoByPathsTool, SearchCodeRepoTool
from codemie.agents.tools.kb.search_kb import SearchKBTool
from codemie.core.constants import CodeIndexType
from codemie.core.models import AssistantChatRequest, CodeFields
from codemie.rest_api.models.index import IndexInfo
from codemie.rest_api.security.user import User
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.llm.model_check import ModelCheck
from codemie.service.search_and_rerank import SearchAndRerankKB
from codemie_tools.data_management.workspace.inspect_workspace_image_tool import InspectWorkspaceImageTool
from codemie_tools.git.gitlab.gitlab_openai_tools import OpenAIUpdateFileDiffTool, OpenAIUpdateFileWholeTool
from codemie_tools.git.utils import GitCredentials

CHECK = ModelCheck("team-p", router="switch")
CODE_FIELDS = CodeFields(app_name="team-p", repo_name="repo", index_type=CodeIndexType.CODE)
CODE_TOOLS = "codemie.agents.tools.code"
GITLAB = "codemie_tools.git.gitlab.gitlab_openai_tools"
WORKSPACE_IMAGE = "codemie_tools.data_management.workspace.inspect_workspace_image_tool"


class ModelTool(NamedTuple):
    """A tool, the module whose model builder it calls, and a call that makes it build the model."""

    build: Callable[[], BaseTool]
    module: str
    run: Callable[[BaseTool], object]


def _kb_tool(index_type: str) -> SearchKBTool:
    index = MagicMock(
        spec=IndexInfo,
        id="i-1",
        index_type=index_type,
        repo_name="kb",
        description="d",
        error=False,
        completed=True,
        last_reindex_triggered_at=None,
        update_date=None,
        text=None,
    )
    return SearchKBTool(index_info=index, llm_model="alpha")


def _search_kb(step: Callable[[SearchAndRerankKB], object]) -> Callable[[BaseTool], object]:
    def run(tool: BaseTool) -> object:
        with patch.object(SearchAndRerankKB, "execute", autospec=True, side_effect=step):
            return tool.execute("q")

    return run


def _search_code(tool: BaseTool) -> object:
    with patch(f"{CODE_TOOLS}.tools.SearchAndRerankCode"):
        return tool.execute(query="q", file_path=["a.py"])


def _read_tree(tool: BaseTool) -> object:
    with patch(f"{CODE_TOOLS}.tools.get_repo_tree", return_value=["a.py", "b.py"]):
        return tool.execute("q")


def _summarise_files(tool: BaseTool) -> object:
    files = [{"source": "a.py", "text": "print()", "file_name": "a.py"}]
    with patch(f"{CODE_TOOLS}.read_files_tools.get_repo_files_by_search_phrase_path", return_value=files):
        return tool.execute("a.py", "summarise")


def _gitlab_tool(tool_class: type[BaseTool]) -> BaseTool:
    credentials = GitCredentials(repo_type="gitlab", base_branch="main", repo_link="https://git.example/r", token="t")
    return tool_class(api_wrapper=None, credentials=credentials, llm_model="alpha")


def _image_tool() -> InspectWorkspaceImageTool:
    service = object.__new__(AgentWorkspaceService)
    service.get_workspace = MagicMock(return_value=SimpleNamespace(id="ws-1"))
    service.download_file = MagicMock(return_value=SimpleNamespace(content=b"\x89PNG\r\n\x1a\n"))
    return InspectWorkspaceImageTool(
        conversation_id="c-1",
        user=User(id="user-1"),
        workspace_service=service,
        workspace_id="ws-1",
        llm_model="alpha",
    )


def _inspect_image(tool: BaseTool) -> object:
    with patch(f"{WORKSPACE_IMAGE}.llm_service.get_model_details", return_value=SimpleNamespace(multimodal=True)):
        return tool.execute("a.png", "describe")


MODEL_TOOLS = {
    "kb_selector_chain": ModelTool(
        lambda: _kb_tool("kb"),
        "codemie.chains.kb_sources_selector_chain",
        _search_kb(lambda search: search.chain.generate()),
    ),
    "kb_source_routing": ModelTool(
        lambda: _kb_tool("kb"),
        "codemie.service.search_and_rerank.kb",
        _search_kb(lambda search: search._llm_routing(["s"])),
    ),
    "kb_llm_routing_index": ModelTool(
        lambda: _kb_tool("llm_routing_google"), "codemie.agents.tools.kb.search_kb", lambda tool: tool.execute("q")
    ),
    "code_search": ModelTool(
        lambda: SearchCodeRepoTool(code_fields=CODE_FIELDS, top_k=5, with_filtering=True),
        f"{CODE_TOOLS}.base_tools",
        _search_code,
    ),
    "code_search_by_paths": ModelTool(
        lambda: SearchCodeRepoByPathsTool(code_fields=CODE_FIELDS, top_k=5), f"{CODE_TOOLS}.base_tools", _search_code
    ),
    "repo_tree": ModelTool(
        lambda: GetRepoFileTreeToolV2(code_fields=CODE_FIELDS, tokens_size_limit=0), f"{CODE_TOOLS}.tools", _read_tree
    ),
    "read_with_summary": ModelTool(
        lambda: ReadFileFromStorageWithSummaryTool(code_fields=CODE_FIELDS, tokens_size_limit=1),
        f"{CODE_TOOLS}.read_files_tools",
        _summarise_files,
    ),
    "gitlab_update_file": ModelTool(
        lambda: _gitlab_tool(OpenAIUpdateFileWholeTool), GITLAB, lambda tool: tool.update_content("old", "task")
    ),
    "gitlab_update_file_diff": ModelTool(
        lambda: _gitlab_tool(OpenAIUpdateFileDiffTool), GITLAB, lambda tool: tool.update_content("old", "task")
    ),
    "workspace_image": ModelTool(_image_tool, WORKSPACE_IMAGE, _inspect_image),
}


def _agent(agent_class: type, tools: list[BaseTool]):
    """The agent, its model and executor left out."""
    with (
        patch.object(agent_class, "init_agent"),
        patch.object(agent_class, "_is_conversation_replay_v2_enabled", return_value=False),
    ):
        return agent_class(
            agent_name="helper",
            description="d",
            tools=tools,
            request=AssistantChatRequest(text="hi"),
            system_prompt="p",
            request_uuid="req-1",
            user=User(id="user-1"),
            llm_model="alpha",
            model_check=CHECK,
        )


def _configured_by(agent_class: type, tool: BaseTool) -> BaseTool:
    agent = _agent(agent_class, [tool])
    agent._configure_tools(*([[]] if agent_class is AIToolsAgent else []))
    return tool


def _model_check_used(model_tool: ModelTool, tool: BaseTool) -> ModelCheck | None:
    """The check passed to the model builder; the run ends there."""
    with (
        patch(f"{model_tool.module}.get_llm_by_credentials", side_effect=RuntimeError("stop here")) as builder,
        contextlib.suppress(Exception),
    ):
        model_tool.run(tool)
    builder.assert_called_once()
    return builder.call_args.kwargs.get("model_check")


@pytest.mark.parametrize("agent_class", [AIToolsAgent, LangGraphAgent])
class TestConfiguredByAnAgent:
    @pytest.mark.parametrize("name", MODEL_TOOLS)
    def test_the_tool_builds_its_model_with_the_agents_check(self, agent_class, name):
        tool = _configured_by(agent_class, MODEL_TOOLS[name].build())

        assert _model_check_used(MODEL_TOOLS[name], tool) == CHECK

    @pytest.mark.parametrize("name", MODEL_TOOLS)
    def test_the_check_is_not_traced_or_serialised(self, agent_class, name):
        tool = _configured_by(agent_class, MODEL_TOOLS[name].build())

        assert CHECK not in tool.metadata.values()
        assert tool.model_dump(include={"model_check"}) == {}


@pytest.mark.parametrize("name", MODEL_TOOLS)
def test_a_direct_tool_call_passes_no_check(name):
    tool = MODEL_TOOLS[name].build()
    tool.metadata = {"llm_model": "alpha"}

    assert _model_check_used(MODEL_TOOLS[name], tool) is None


class TestHistoryCompaction:
    def test_the_langgraph_hook_gets_the_agents_check(self):
        with (
            patch.object(LangGraphAgent, "init_agent"),
            patch.object(LangGraphAgent, "_is_conversation_replay_v2_enabled", return_value=True),
            patch(
                "codemie.agents.langgraph_agent.ConversationHistoryCompactionService.build_langgraph_pre_model_hook"
            ) as hook,
        ):
            LangGraphAgent(
                agent_name="helper",
                description="d",
                tools=[],
                request=AssistantChatRequest(text="hi"),
                system_prompt="p",
                request_uuid="req-1",
                user=User(id="user-1"),
                llm_model="alpha",
                model_check=CHECK,
            )

        assert hook.call_args.kwargs["model_check"] == CHECK

    def test_the_plain_agent_passes_its_check(self):
        agent = _agent(AIToolsAgent, [])
        with (
            patch.object(AIToolsAgent, "_is_conversation_replay_v2_enabled", return_value=True),
            patch.object(AIToolsAgent, "_resolve_llm_model", return_value="alpha"),
            patch(
                "codemie.agents.assistant_agent.ConversationHistoryCompactionService.compact_messages", return_value=[]
            ) as compact,
        ):
            agent._get_inputs("hi")

        assert compact.call_args.kwargs["model_check"] == CHECK
