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

from unittest.mock import MagicMock

from codemie_tools.base.file_object import FileObject


class TestToolkitServiceAddFileTools:
    def test_add_file_tools_uses_markdown_cache_service(self, mocker):
        """add_file_tools calls MarkdownCacheService.get_preconverted for non-image files."""
        file_obj = FileObject(name="doc.html", content=b"<html/>", mime_type="text/html", owner="user1")

        mock_cache_svc = MagicMock()
        mock_cache_svc.get_preconverted.return_value = {"doc.html": "# Cached"}

        mock_toolkit = MagicMock()
        mock_toolkit.get_tools.return_value = []

        mocker.patch(
            "codemie.service.tools.toolkit_service.MarkdownCacheService",
            return_value=mock_cache_svc,
        )
        mock_get_toolkit = mocker.patch(
            "codemie.service.tools.toolkit_service.FileAnalysisToolkit.get_toolkit",
            return_value=mock_toolkit,
        )
        mocker.patch(
            "codemie.service.tools.toolkit_service.ToolkitService._initialize_llm_for_files",
            return_value=(None, True),
        )
        mocker.patch(
            "codemie.service.tools.toolkit_service.ToolkitService._process_image_files",
            return_value=[],
        )

        from codemie.service.tools.toolkit_service import ToolkitService

        assistant = MagicMock()
        ToolkitService.add_file_tools(assistant, [file_obj], "req-uuid")

        mock_cache_svc.get_preconverted.assert_called_once()
        args = mock_cache_svc.get_preconverted.call_args[0][0]
        assert file_obj in args

        mock_get_toolkit.assert_called_once()
        call_kwargs = mock_get_toolkit.call_args.kwargs
        assert call_kwargs["preconverted_content"] == {"doc.html": "# Cached"}


class TestToolkitServiceStoredFileTool:
    """The stored-file analysis tool rides with the Jira tool, whatever File Analysis the assistant has."""

    @staticmethod
    def _jira_tool():
        from codemie_tools.core.project_management.jira.tools import GenericJiraIssueTool

        return MagicMock(spec=GenericJiraIssueTool)

    def test_added_with_jira_tool_and_conversation_without_file_analysis_toolkit(self):
        from codemie.service.tools.toolkit_service import ToolkitService
        from codemie_tools.file_analysis.stored_file_tool import StoredFileAnalysisTool

        tools = [self._jira_tool()]
        result = ToolkitService._append_stored_file_tool_if_needed(tools, "user-1", "conv-1")

        stored = [t for t in result if isinstance(t, StoredFileAnalysisTool)]
        assert len(stored) == 1
        assert stored[0].generated_files is not None

    def test_absent_without_conversation(self):
        from codemie.service.tools.toolkit_service import ToolkitService

        result = ToolkitService._append_stored_file_tool_if_needed([self._jira_tool()], "user-1", None)

        assert not any(getattr(t, "name", "") == "stored_file_analysis" for t in result)

    def test_absent_without_jira_tool(self):
        from codemie.service.tools.toolkit_service import ToolkitService

        result = ToolkitService._append_stored_file_tool_if_needed([MagicMock()], "user-1", "conv-1")

        assert not any(getattr(t, "name", "") == "stored_file_analysis" for t in result)

    def test_passes_configured_uncompressed_limit(self, mocker):
        from codemie.service.tools.toolkit_service import ToolkitService
        from codemie_tools.file_analysis.stored_file_tool import StoredFileAnalysisTool

        mocker.patch("codemie.service.tools.toolkit_service.config.JIRA_ATTACHMENT_MAX_UNCOMPRESSED_BYTES", 12345)

        result = ToolkitService._append_stored_file_tool_if_needed([self._jira_tool()], "user-1", "conv-1")

        stored = next(t for t in result if isinstance(t, StoredFileAnalysisTool))
        assert stored.max_uncompressed_bytes == 12345
