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

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from langchain_core.tools import ToolException

from codemie.rest_api.security.user import User
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie_tools.data_management.workspace.tools import ReadWorkspaceFileTool

STORED_KEYS = ["attachments/1001/report.xlsx", "attachments/x.pdf", "attachments/1/a.xlsx", "attachments/1/a.pdf"]


def _wire_stored_decision(service):
    """The tools ask the service whether a path is stored; run its real decision over the mocked identity records."""
    service.stored_document_matcher.side_effect = lambda wid: AgentWorkspaceService.stored_document_matcher(
        service, wid
    )
    service.is_stored_document.side_effect = lambda wid, path: AgentWorkspaceService.is_stored_document(
        service, wid, path
    )


def _tool(file_content) -> tuple[ReadWorkspaceFileTool, MagicMock]:
    service = MagicMock(spec=AgentWorkspaceService)
    service.get_file_content.return_value = file_content
    service.repository = MagicMock()
    service.repository.list_folder_owners.return_value = [Mock(source_id=key) for key in STORED_KEYS]
    _wire_stored_decision(service)
    tool = ReadWorkspaceFileTool(
        conversation_id="c-1", user=User(id="u-1"), workspace_service=service, workspace_id="w-1"
    )
    return tool, service


@pytest.mark.parametrize("path", ["attachments/1001/report.xlsx", "attachments/x.pdf", "./attachments/1/a.xlsx"])
def test_refuses_stored_attachment_without_reading_or_returning_bytes(path):
    tool, service = _tool(SimpleNamespace(is_binary=True, content=b"SECRETBYTES", path=path))
    with pytest.raises(ToolException) as exc:
        tool.execute(path)
    assert "stored_file_analysis" in str(exc.value)
    assert base64.b64encode(b"SECRETBYTES").decode() not in str(exc.value)
    service.get_file_content.assert_not_called()


def test_other_binary_still_returned_as_base64():
    content = SimpleNamespace(is_binary=True, content=b"abc", path="out/a.bin", mime_type="x/y", size=3)
    tool, _ = _tool(content)
    assert base64.b64encode(b"abc").decode() in tool.execute("out/a.bin")


@pytest.mark.parametrize(
    "path", ["/attachments/1/a.pdf", "Attachments/1/a.pdf", "//attachments/1/a.pdf", "x/../attachments/1/a.pdf"]
)
def test_read_refuses_leading_slash_case_and_dotdot_variants(path):
    tool, service = _tool(SimpleNamespace(is_binary=True, content=b"SECRETBYTES", path=path))
    with pytest.raises(ToolException):
        tool.execute(path)
    service.get_file_content.assert_not_called()


@pytest.mark.parametrize("path", ["attachments/1/a.xlsx", "/attachments/1/a.xlsx", "Attachments/1/a.xlsx"])
def test_write_edit_delete_refuse_stored_attachments(path):
    from codemie_tools.data_management.workspace.tools import (
        DeleteWorkspaceFileTool,
        EditWorkspaceFileTool,
        WriteWorkspaceFileTool,
    )

    service = MagicMock(spec=AgentWorkspaceService)
    service.repository = MagicMock()
    service.repository.list_folder_owners.return_value = [Mock(source_id="attachments/1/a.xlsx")]
    _wire_stored_decision(service)
    kwargs = {"conversation_id": "c-1", "user": User(id="u-1"), "workspace_service": service, "workspace_id": "w-1"}
    with pytest.raises(ToolException, match="stored document"):
        WriteWorkspaceFileTool(**kwargs).execute(path, "x")
    with pytest.raises(ToolException, match="stored document"):
        EditWorkspaceFileTool(**kwargs).execute(path, "a", "b")
    with pytest.raises(ToolException, match="stored document"):
        DeleteWorkspaceFileTool(**kwargs).execute(path)
    service.upsert_text_file.assert_not_called()
    service.edit_file.assert_not_called()
    service.delete_file.assert_not_called()


def _service_with_stored(*keys):
    service = MagicMock(spec=AgentWorkspaceService)
    service.repository = MagicMock()
    service.repository.list_folder_owners.return_value = [Mock(source_id=key) for key in keys]
    _wire_stored_decision(service)
    return service


def _kwargs(service):
    return {"conversation_id": "c-1", "user": User(id="u-1"), "workspace_service": service, "workspace_id": "w-1"}


@pytest.mark.parametrize("path", ["notes/a.txt", "attachments/notes.txt", "attachments/old/report.csv"])
def test_ordinary_files_keep_read_write_edit_delete_even_under_attachments(path):
    from codemie_tools.data_management.workspace.tools import (
        DeleteWorkspaceFileTool,
        EditWorkspaceFileTool,
        WriteWorkspaceFileTool,
    )

    service = _service_with_stored("attachments/1/a.xlsx")
    service.upsert_text_file.return_value = {"path": path}
    service.edit_file.return_value = {"updated": True}
    service.delete_file.return_value = {"deleted": True}
    service.get_file_content.return_value = SimpleNamespace(is_binary=False, content="hello", path=path)
    kwargs = _kwargs(service)

    assert "hello" in ReadWorkspaceFileTool(**kwargs).execute(path)
    WriteWorkspaceFileTool(**kwargs).execute(path, "x")
    EditWorkspaceFileTool(**kwargs).execute(path, "a", "b")
    DeleteWorkspaceFileTool(**kwargs).execute(path)
    service.upsert_text_file.assert_called_once()
    service.edit_file.assert_called_once()
    service.delete_file.assert_called_once()


def test_conversation_without_any_stored_file_is_unrestricted():
    from codemie_tools.data_management.workspace.tools import WriteWorkspaceFileTool

    service = _service_with_stored()
    service.upsert_text_file.return_value = {"path": "attachments/a.txt"}
    WriteWorkspaceFileTool(**_kwargs(service)).execute("attachments/a.txt", "x")
    service.upsert_text_file.assert_called_once()


def test_stored_csv_is_not_readable_as_text_but_same_named_ordinary_csv_is():
    service = _service_with_stored("attachments/1/data.csv")
    service.get_file_content.return_value = SimpleNamespace(
        is_binary=False, content="a,b", path="attachments/2/data.csv"
    )
    tool = ReadWorkspaceFileTool(**_kwargs(service))
    with pytest.raises(ToolException, match="stored document"):
        tool.execute("attachments/1/data.csv")
    assert "a,b" in tool.execute("attachments/2/data.csv")


def test_grep_drops_matches_in_stored_documents_only():
    from codemie_tools.data_management.workspace.tools import GrepWorkspaceFilesTool
    from codemie.rest_api.models.agent_workspace import WorkspaceGrepMatchResponse

    service = _service_with_stored("attachments/1/data.csv")
    service.grep_files.return_value = [
        WorkspaceGrepMatchResponse(file_path="attachments/1/data.csv", line_number=1, line="SECRETROW"),
        WorkspaceGrepMatchResponse(file_path="notes/a.txt", line_number=2, line="visible"),
    ]
    result = GrepWorkspaceFilesTool(**_kwargs(service)).execute("x")
    assert "SECRETROW" not in result
    assert "visible" in result


def test_workspace_tools_module_does_not_import_the_stored_file_service_of_the_host():
    import ast
    from pathlib import Path

    import codemie_tools.data_management.workspace.tools as tools_module

    imported = {
        node.module
        for node in ast.walk(ast.parse(Path(tools_module.__file__).read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert "codemie.service.stored_file_service" not in imported
    assert not {m for m in imported if m.startswith("codemie.service.file_service")}
