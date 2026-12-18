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
"""The shared file text holder rides on the build context down to the file tools (EPMCDME-16938)."""

import threading
from unittest.mock import MagicMock, Mock, patch

import pytest
from codemie_tools.base.file_object import FileObject

from codemie.core.models import AssistantChatRequest
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie.service.assistant.subagent_build import BuildChannel, SubagentBuildContext
from codemie.service.assistant_service import AssistantService
from codemie.service.file_service.markdown_cache_service import MarkdownCacheService
from codemie.service.file_service.shared_file_text import SharedFileText
from codemie.service.tools.agent_tools_result import AgentToolsResult
from codemie.service.tools.toolkit_service import ToolkitService


class TestHolderOnBuildContext:
    def test_bare_context_has_no_holder(self):
        assert SubagentBuildContext().shared_file_text is None

    @pytest.mark.parametrize("channel", [None, BuildChannel.STREAM, BuildChannel.WORKFLOW])
    def test_root_creates_a_holder(self, channel):
        assert isinstance(SubagentBuildContext.root(channel).shared_file_text, SharedFileText)

    def test_child_keeps_the_holder_of_its_parent(self):
        root = SubagentBuildContext.root(BuildChannel.STREAM)

        assert root.child().shared_file_text is root.shared_file_text
        assert root.child().child().shared_file_text is root.shared_file_text

    def test_two_roots_have_different_holders(self):
        first = SubagentBuildContext.root(BuildChannel.STREAM)
        second = SubagentBuildContext.root(BuildChannel.STREAM)

        assert first.shared_file_text is not second.shared_file_text

    def test_holder_does_not_change_context_equality(self):
        assert SubagentBuildContext.root(BuildChannel.STREAM) == SubagentBuildContext.root(BuildChannel.STREAM)

    def test_child_of_bare_context_has_no_holder(self):
        assert SubagentBuildContext().child().shared_file_text is None


class TestBuildAgentHandlePassesHolder:
    @staticmethod
    def _build(build_context):
        assistant = Mock(spec=Assistant)
        assistant.id = "asst-1"
        assistant.name = "A"
        assistant.description = "d"
        assistant.system_prompt = "p"
        assistant.context = []
        assistant.toolkits = []
        assistant.llm_model_type = "claude-sonnet-4"
        assistant.temperature = 0.7
        assistant.top_p = 0.9
        assistant.project = "p"
        assistant.bedrock = None
        assistant.smart_tool_selection_enabled = False
        assistant.prompt_variables = []
        assistant.is_global = False
        assistant.mcp_servers = []
        assistant.tool_permissions = None
        assistant.headroom_config = None
        user = Mock(spec=User)
        user.id = "u1"
        user.name = "U"
        user.full_name = "U"
        user.username = "u@e.com"

        with (
            patch("codemie.service.assistant_service.Conversation.find_by_id", return_value=None),
            patch(
                "codemie.service.assistant_service.ToolkitService.collect_agent_tools",
                return_value=AgentToolsResult(tools=[]),
            ) as collect,
            patch("codemie.service.assistant_service.set_llm_context"),
            patch("codemie.service.assistant_service.build_unique_file_objects", return_value={}),
            patch(
                "codemie.service.assistant_service.BedrockOrchestratorService.is_bedrock_assistant",
                return_value=False,
            ),
            patch("codemie.service.assistant_service.AssistantService._configure_langgraph_agent"),
            patch("codemie.service.assistant_service.LangGraphAgent"),
            patch("codemie.service.assistant_service.AIToolsAgent"),
            patch("codemie.service.assistant_service.llm_service") as llm,
            patch("codemie.service.assistant_service.config") as cfg,
        ):
            llm.get_react_llms.return_value = []
            llm.default_llm_model = "claude-sonnet-4"
            cfg.ENABLE_LANGGRAPH_AITOOLS_AGENT = True
            AssistantService.build_agent_handle(
                assistant=assistant,
                request=AssistantChatRequest(text="Hello", file_names=[]),
                user=user,
                request_uuid="req-1",
                thread_generator=None,
                tool_callbacks=None,
                build_context=build_context,
            )
        return collect

    def test_collect_agent_tools_gets_the_holder_of_the_context(self):
        context = SubagentBuildContext.root(BuildChannel.STREAM)

        collect = self._build(context)

        assert collect.call_args.kwargs["shared_file_text"] is context.shared_file_text

    def test_collect_agent_tools_gets_no_holder_for_a_bare_context(self):
        collect = self._build(SubagentBuildContext())

        assert collect.call_args.kwargs["shared_file_text"] is None


class TestAddFileToolsPassesHolder:
    def test_get_preconverted_gets_the_holder(self, mocker):
        file_obj = FileObject(name="doc.html", content=b"<html/>", mime_type="text/html", owner="user1")
        cache = MagicMock()
        cache.get_preconverted.return_value = {"doc.html": "# Cached"}
        mocker.patch("codemie.service.tools.toolkit_service.MarkdownCacheService", return_value=cache)
        mocker.patch("codemie.service.tools.toolkit_service.FileAnalysisToolkit.get_toolkit")
        mocker.patch(
            "codemie.service.tools.toolkit_service.ToolkitService._initialize_llm_for_files",
            return_value=(None, True),
        )
        mocker.patch("codemie.service.tools.toolkit_service.ToolkitService._process_image_files", return_value=[])
        holder = SharedFileText()

        ToolkitService.add_file_tools(MagicMock(), [file_obj], "req", shared_file_text=holder)

        assert cache.get_preconverted.call_args.kwargs["shared"] is holder


class TestConcurrentChildrenConvertOnce:
    def test_four_children_read_the_cache_once(self):
        file_obj = FileObject(name="doc.txt", content=b"hello", mime_type="text/plain", owner="user1")
        holder = SubagentBuildContext.root(BuildChannel.STREAM).shared_file_text
        repo = MagicMock()
        repo.read_file.return_value = MagicMock(content=b"# cached")
        barrier = threading.Barrier(4)
        results: list[dict[str, str]] = []

        def child() -> None:
            barrier.wait()
            results.append(MarkdownCacheService().get_preconverted([file_obj], shared=holder))

        with patch("codemie.service.file_service.markdown_cache_service.FileRepositoryFactory") as factory:
            factory.return_value.get_current_repository.return_value = repo
            threads = [threading.Thread(target=child) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        assert results == [{"doc.txt": "# cached"}] * 4
        assert repo.read_file.call_count == 1


class TestCsvDecodedOnce:
    @staticmethod
    def _add_file_tools(csv_file, holder):
        with patch("codemie.service.file_service.markdown_cache_service.FileRepositoryFactory"):
            return ToolkitService.add_file_tools(MagicMock(), [csv_file], "req", shared_file_text=holder)

    @pytest.fixture(autouse=True)
    def _isolate_llm(self, mocker):
        mocker.patch(
            "codemie.service.tools.toolkit_service.ToolkitService._initialize_llm_for_files",
            return_value=(None, True),
        )
        mocker.patch("codemie.service.tools.toolkit_service.ToolkitService._process_image_files", return_value=[])

    def test_two_children_with_one_holder_decode_a_bytes_csv_once(self, mocker):
        csv_file = FileObject(name="people.csv", content=b"name,age\nAlice,30", mime_type="text/csv", owner="user1")
        holder = SharedFileText()
        decode = mocker.spy(FileObject, "to_string_content")

        first = self._add_file_tools(csv_file, holder)
        second = self._add_file_tools(csv_file, holder)

        assert decode.call_count == 1
        for tools in (first, second):
            csv_tool = next(t for t in tools if t.name == "csv_tool")
            assert "Alice" in csv_tool.execute(method_name="head")
        assert decode.call_count == 1

    def test_without_holder_each_child_decodes_its_own_copy(self, mocker):
        csv_file = FileObject(name="people.csv", content=b"name,age\nAlice,30", mime_type="text/csv", owner="user1")
        decode = mocker.spy(FileObject, "to_string_content")

        self._add_file_tools(csv_file, None)
        self._add_file_tools(csv_file, None)

        assert decode.call_count == 2

    def test_decoded_mapping_reaches_get_toolkit(self, mocker):
        csv_file = FileObject(name="people.csv", content=b"a,b\n1,2", mime_type="text/csv", owner="user1")
        get_toolkit = mocker.patch("codemie.service.tools.toolkit_service.FileAnalysisToolkit.get_toolkit")

        self._add_file_tools(csv_file, SharedFileText())

        assert get_toolkit.call_args.kwargs["decoded_content"] == {"people.csv": "a,b\n1,2"}


class TestHoldersAreIsolatedPerRequest:
    def test_two_root_contexts_never_share_a_holder(self):
        first = SubagentBuildContext.root(BuildChannel.STREAM)
        second = SubagentBuildContext.root(BuildChannel.STREAM)

        assert first.shared_file_text is not second.shared_file_text
        assert first.child().shared_file_text is first.shared_file_text

    def test_failed_conversion_is_retried_by_the_next_request_not_the_same_one(self):
        file_obj = FileObject(name="doc.pdf", content=b"x", mime_type="application/pdf", owner="user1")
        repo = MagicMock()
        repo.read_file.return_value = None
        first_request = SubagentBuildContext.root(BuildChannel.STREAM).shared_file_text
        next_request = SubagentBuildContext.root(BuildChannel.STREAM).shared_file_text
        path = "codemie.service.file_service.markdown_cache_service"

        with (
            patch(f"{path}.convert_file_to_markdown", side_effect=[RuntimeError("bad"), "# fixed"]) as convert,
            patch(f"{path}.FileRepositoryFactory") as factory,
        ):
            factory.return_value.get_current_repository.return_value = repo
            service = MarkdownCacheService()
            same_request = [service.get_or_convert(file_obj, repo=repo, shared=first_request) for _ in range(3)]
            retried = service.get_or_convert(file_obj, repo=repo, shared=next_request)

        assert all(text.startswith("[Conversion failed") for text in same_request)
        assert retried == "# fixed"
        assert convert.call_count == 2
        assert repo.write_file.call_count == 1
