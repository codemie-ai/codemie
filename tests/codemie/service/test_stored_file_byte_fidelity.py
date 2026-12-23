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

"""A stored CSV must come back byte for byte from every storage backend, for verification and for the handoff."""

import hashlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from codemie.repository.file_system_repository import FileSystemRepository
from codemie.repository.gcp_file_repository import GCPFileRepository
from codemie.service.file_service.workspace_path_rules import stored_file_folder
from codemie.service.generated_files_reader import WorkspaceGeneratedFiles
from codemie_tools.base.stored_file_types import read_raw_bytes

CRLF_CSV = b"id,name\r\n1,Anna\r\n2,Bob\r\n"
LATIN1_CSV = "id;name\r\n1;Zo\xeb\r\n".encode("latin-1")


@pytest.fixture
def filesystem(tmp_path):
    with patch("codemie.repository.file_system_repository.config") as cfg:
        cfg.FILES_STORAGE_DIR = str(tmp_path)
        yield FileSystemRepository()


@pytest.fixture
def gcp():
    blobs: dict[str, bytes] = {}
    blob = MagicMock()
    blob.upload_from_string.side_effect = lambda content, content_type=None: blobs.__setitem__("b", content)
    blob.download_as_bytes.side_effect = lambda: blobs["b"]
    blob.content_type = "text/csv"
    repository = object.__new__(GCPFileRepository)
    repository.client = MagicMock()
    repository._get_bucket = lambda owner: SimpleNamespace(blob=lambda name: blob)
    return repository


@pytest.mark.parametrize("content", [CRLF_CSV, LATIN1_CSV], ids=["crlf", "latin1"])
def test_filesystem_raw_read_is_byte_exact_while_text_read_is_not(filesystem, content):
    filesystem.write_file("a/b.csv", "text/csv", "workspace-1", content)
    assert read_raw_bytes(filesystem, "a/b.csv", "workspace-1") == content


def test_filesystem_text_read_normalizes_crlf_which_is_why_verification_must_not_use_it(filesystem):
    filesystem.write_file("a/b.csv", "text/csv", "workspace-1", CRLF_CSV)
    text_read = filesystem.read_file("a/b.csv", "workspace-1", "text/csv").content
    assert text_read.encode("utf-8") != CRLF_CSV


@pytest.mark.parametrize("content", [CRLF_CSV, LATIN1_CSV], ids=["crlf", "latin1"])
def test_gcp_raw_read_is_byte_exact_while_text_read_decodes(gcp, content):
    gcp.write_file("a/b.csv", "text/csv", "workspace-1", content)
    assert read_raw_bytes(gcp, "a/b.csv", "workspace-1") == content
    assert gcp.read_file("a/b.csv", "workspace-1", "text/csv").content != content


@pytest.mark.parametrize("content", [CRLF_CSV, LATIN1_CSV], ids=["crlf", "latin1"])
def test_handoff_to_analysis_tools_is_byte_exact(filesystem, content):
    filesystem.write_file("attachments/1/data.csv", "text/csv", "o", content)
    row = SimpleNamespace(
        workspace_id="ws",
        path="attachments/1/data.csv",
        size=len(content),
        update_date=None,
        blob_name="attachments/1/data.csv",
        blob_owner="o",
        mime_type="text/csv",
        checksum="c",
    )
    repository = MagicMock()
    repository.get_by_conversation_for_user.return_value = SimpleNamespace(id="ws")
    repository.list_files.return_value = [row]
    key = "attachments/1/data.csv"
    folder = stored_file_folder(key, hashlib.sha256(content).hexdigest())
    repository.list_folder_owners.return_value = [SimpleNamespace(source_id=key, folder=folder)]
    source = WorkspaceGeneratedFiles("conv", "u", repository=repository, file_repository=filesystem)
    assert source.read_stored("attachments/1/data.csv") == ("data.csv", content)
