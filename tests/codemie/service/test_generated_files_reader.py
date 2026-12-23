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

import hashlib
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langchain_core.tools import ToolException

from codemie.service.file_service.workspace_path_rules import stored_file_folder
from codemie.service.generated_files_reader import WorkspaceGeneratedFiles
from codemie_tools.data_management.code_executor.reserved_paths import RUNTIME_SDK_FILE_NAME
from codemie_tools.data_management.code_executor.runtime_sdk.codemie_runtime_sdk import BRIDGE_DIR_NAME

RAW = "application/octet-stream"


def _row(path, size=3, blob="b", checksum="sum"):
    return SimpleNamespace(
        workspace_id="ws",
        path=path,
        size=size,
        update_date=datetime(2026, 1, 1),
        blob_name=blob,
        blob_owner="o",
        mime_type="application/json",
        checksum=checksum,
    )


def _repo(rows, workspace_for=("conv", "u"), stored=("attachments/1001/report.xlsx",), digest=None):
    repo = MagicMock()

    def get(conversation_id, user_id):
        return SimpleNamespace(id="ws") if (conversation_id, user_id) == workspace_for else None

    repo.get_by_conversation_for_user.side_effect = get
    repo.list_files.return_value = rows
    repo.list_folder_owners.return_value = [
        SimpleNamespace(source_id=key, folder=stored_file_folder(key, digest) if digest else key) for key in stored
    ]
    return repo


def test_lists_every_workspace_file_of_bound_conversation():
    repo = _repo(
        [
            _row("artifacts/t1/r.json"),
            _row("note.txt"),
            _row("reports/q1/out.json"),
            _row("artifacts/t1/deep/y.txt"),
        ]
    )
    infos = WorkspaceGeneratedFiles("conv", "u", repository=repo).list_generated()
    assert [(i.path, i.name, i.size) for i in infos] == [
        ("artifacts/t1/r.json", "r.json", 3),
        ("note.txt", "note.txt", 3),
        ("reports/q1/out.json", "out.json", 3),
        ("artifacts/t1/deep/y.txt", "y.txt", 3),
    ]
    repo.list_files.assert_called_once_with("ws")


def test_reserved_paths_are_not_listed():
    repo = _repo([_row(f"{BRIDGE_DIR_NAME}/x.py"), _row(RUNTIME_SDK_FILE_NAME), _row("ok.txt")])
    infos = WorkspaceGeneratedFiles("conv", "u", repository=repo).list_generated()
    assert [i.path for i in infos] == ["ok.txt"]


def test_info_carries_blob_identity():
    repo = _repo([_row("a.txt", blob="blob1")])
    info = WorkspaceGeneratedFiles("conv", "u", repository=repo).list_generated()[0]
    assert info.blob == ("o", "blob1", "application/json")


def test_info_carries_content_checksum():
    repo = _repo([_row("a.txt", checksum="abc")])
    assert WorkspaceGeneratedFiles("conv", "u", repository=repo).list_generated()[0].checksum == "abc"


def test_read_nested_file_by_info():
    repo = _repo([_row("reports/q1/out.json", blob="blob2")])
    files = MagicMock()
    files.read_file.return_value = SimpleNamespace(content=b"{}")
    src = WorkspaceGeneratedFiles("conv", "u", repository=repo, file_repository=files)
    assert src.read_generated(src.list_generated()[0]) == b"{}"
    files.read_file.assert_called_once_with(file_name="blob2", owner="o", mime_type=RAW)


def test_other_conversation_returns_empty():
    repo = _repo([_row("artifacts/t1/r.json")])
    assert WorkspaceGeneratedFiles("other", "u", repository=repo).list_generated() == []
    assert WorkspaceGeneratedFiles("conv", "intruder", repository=repo).list_generated() == []
    repo.list_files.assert_not_called()


def test_oversize_file_refused_without_read(monkeypatch):
    monkeypatch.setattr("codemie.service.generated_files_reader.config.FILES_STORAGE_MAX_UPLOAD_SIZE", 10)
    repo = _repo([_row("artifacts/t1/big.bin", size=11)])
    files = MagicMock()
    src = WorkspaceGeneratedFiles("conv", "u", repository=repo, file_repository=files)
    info = src.list_generated()[0]
    with pytest.raises(ToolException):
        src.read_generated(info)
    files.read_file.assert_not_called()


def test_missing_size_row_still_limited_after_read(monkeypatch):
    monkeypatch.setattr("codemie.service.generated_files_reader.config.FILES_STORAGE_MAX_UPLOAD_SIZE", 10)
    repo = _repo([_row("artifacts/t1/big.bin", size=None)])
    files = MagicMock()
    files.read_file.return_value = SimpleNamespace(content=b"x" * 11)
    src = WorkspaceGeneratedFiles("conv", "u", repository=repo, file_repository=files)
    info = src.list_generated()[0]
    with pytest.raises(ToolException):
        src.read_generated(info)


def test_read_returns_bytes():
    repo = _repo([_row("artifacts/t1/r.json", blob="blob1")])
    files = MagicMock()
    files.read_file.return_value = SimpleNamespace(content=b'{"a":1}')
    src = WorkspaceGeneratedFiles("conv", "u", repository=repo, file_repository=files)
    assert src.read_generated(src.list_generated()[0]) == b'{"a":1}'
    files.read_file.assert_called_once_with(file_name="blob1", owner="o", mime_type=RAW)


def test_read_stored_returns_filename_and_bytes_of_own_attachment():
    repo = _repo([_row("attachments/1001/report.xlsx", blob="blob9")], digest=hashlib.sha256(b"PK").hexdigest())
    files = MagicMock()
    files.read_file.return_value = SimpleNamespace(content=b"PK")
    src = WorkspaceGeneratedFiles("conv", "u", repository=repo, file_repository=files)
    assert src.read_stored("attachments/1001/report.xlsx") == ("report.xlsx", b"PK")
    files.read_file.assert_called_once_with(file_name="blob9", owner="o", mime_type=RAW)


def test_read_stored_refuses_a_file_without_stored_identity_even_under_attachments():
    repo = _repo([_row("attachments/ordinary.txt")], stored=())
    files = MagicMock()
    src = WorkspaceGeneratedFiles("conv", "u", repository=repo, file_repository=files)
    with pytest.raises(ToolException, match="not a stored file"):
        src.read_stored("attachments/ordinary.txt")
    files.read_file.assert_not_called()


def test_read_stored_accepts_identity_in_any_case():
    repo = _repo(
        [_row("attachments/1001/Report.XLSX")],
        stored=("attachments/1001/report.xlsx",),
        digest=hashlib.sha256(b"PK").hexdigest(),
    )
    files = MagicMock()
    files.read_file.return_value = SimpleNamespace(content=b"PK")
    src = WorkspaceGeneratedFiles("conv", "u", repository=repo, file_repository=files)
    assert src.read_stored("attachments/1001/Report.XLSX") == ("Report.XLSX", b"PK")


@pytest.mark.parametrize(
    "path",
    ["attachments/../x", "attachments/1001/../../x", "sharepoint/x.xlsx", "note.txt", "/attachments/1/a.xlsx", ""],
)
def test_read_stored_refuses_unknown_or_traversal_path(path):
    repo = _repo([_row("attachments/1001/report.xlsx"), _row("sharepoint/x.xlsx"), _row("note.txt")])
    files = MagicMock()
    src = WorkspaceGeneratedFiles("conv", "u", repository=repo, file_repository=files)
    with pytest.raises(ToolException):
        src.read_stored(path)
    files.read_file.assert_not_called()


def test_read_stored_refuses_other_conversation_and_user():
    repo = _repo([_row("attachments/1001/report.xlsx")])
    files = MagicMock()
    for conversation, user in (("other", "u"), ("conv", "intruder")):
        src = WorkspaceGeneratedFiles(conversation, user, repository=repo, file_repository=files)
        with pytest.raises(ToolException):
            src.read_stored("attachments/1001/report.xlsx")
    files.read_file.assert_not_called()


def test_read_stored_refuses_missing_file():
    repo = _repo([_row("attachments/1001/report.xlsx")])
    src = WorkspaceGeneratedFiles("conv", "u", repository=repo, file_repository=MagicMock())
    with pytest.raises(ToolException):
        src.read_stored("attachments/1002/report.xlsx")


def _stored_source(content: bytes, recorded: bytes | None):
    digest = hashlib.sha256(recorded).hexdigest() if recorded is not None else None
    repo = _repo([_row("attachments/1001/report.xlsx", blob="blob9")], digest=digest)
    files = MagicMock()
    files.read_file.return_value = SimpleNamespace(content=content)
    return WorkspaceGeneratedFiles("conv", "u", repository=repo, file_repository=files)


def test_read_stored_accepts_the_bytes_that_were_verified_on_save():
    src = _stored_source(b"PK-original", recorded=b"PK-original")
    assert src.read_stored("attachments/1001/report.xlsx") == ("report.xlsx", b"PK-original")


def test_read_stored_refuses_a_replaced_file_for_every_consumer():
    src = _stored_source(b"PK-uploaded-over-it", recorded=b"PK-original")
    with pytest.raises(ToolException, match="replaced after the retrieval"):
        src.read_stored("attachments/1001/report.xlsx")


def test_read_stored_refuses_a_record_without_a_digest():
    src = _stored_source(b"PK-anything", recorded=None)
    with pytest.raises(ToolException, match="Retrieve the attachment again"):
        src.read_stored("attachments/1001/report.xlsx")


@pytest.mark.parametrize("suffix", ["#sha256=", "#sha256=abc", "#sha256=" + "z" * 64, "#sha256=" + "a" * 65])
def test_read_stored_refuses_a_record_with_a_malformed_digest(suffix):
    repo = _repo([_row("attachments/1001/report.xlsx")])
    repo.list_folder_owners.return_value = [
        SimpleNamespace(source_id="attachments/1001/report.xlsx", folder="attachments/1001/report.xlsx" + suffix)
    ]
    files = MagicMock()
    files.read_file.return_value = SimpleNamespace(content=b"PK-anything")
    src = WorkspaceGeneratedFiles("conv", "u", repository=repo, file_repository=files)
    with pytest.raises(ToolException, match="Retrieve the attachment again"):
        src.read_stored("attachments/1001/report.xlsx")


def test_file_analysis_and_code_executor_both_fail_on_a_replaced_stored_file():
    from codemie_tools.data_management.code_executor.code_executor_tool import CodeExecutorTool
    from codemie_tools.file_analysis.stored_file_tool import StoredFileAnalysisTool

    path = "attachments/1001/report.xlsx"
    src = _stored_source(b"PK-uploaded-over-it", recorded=b"PK-original")

    with pytest.raises(ToolException, match="replaced after the retrieval"):
        StoredFileAnalysisTool(generated_files=src).execute(path)
    with pytest.raises(ToolException, match="replaced after the retrieval"):
        CodeExecutorTool._resolve_stored_inputs(SimpleNamespace(generated_files=src), [path])
