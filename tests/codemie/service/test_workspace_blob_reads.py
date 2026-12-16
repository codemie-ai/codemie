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


"""The blob readers of the file delivery and the sync-in return the stored bytes of a real FileObject, whose
``bytes_content`` is a method (EPMCDME-18557)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from codemie_tools.base.file_object import FileObject

from codemie.rest_api.models.agent_workspace import AgentWorkspaceFile
from codemie.service.codeminions_chat.workspace_delivery import _read_blob
from codemie.service.codeminions_chat.workspace_sync import RepositoryBlobStore


def _stored(content: bytes) -> FileObject:
    return FileObject(name="a.txt", mime_type="text/plain", owner="o", content=content)


def test_delivery_reads_the_stored_bytes():
    row = AgentWorkspaceFile(
        workspace_id="w",
        path="a.txt",
        blob_owner="o",
        blob_name="a.txt",
        mime_type="text/plain",
        checksum="ff",
        size=5,
        version=1,
    )
    source = MagicMock()
    source.read.return_value = _stored(b"hello")
    with patch("codemie.service.codeminions_chat.workspace_delivery.source_for", return_value=source):
        assert _read_blob(row) == b"hello"


def test_sync_in_blob_store_reads_the_stored_bytes():
    repository = MagicMock()
    repository.read_file.return_value = _stored(b"hello")
    with patch("codemie.service.codeminions_chat.workspace_sync.FileRepositoryFactory") as factory:
        factory.get_current_repository.return_value = repository
        assert RepositoryBlobStore().read(owner="o", name="a.txt", mime_type="text/plain") == b"hello"
