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

"""WorkspaceFileSource: resolution by row.source, the blob-backed default, and the can_write refusal (EPMCDME-18557)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from codemie.core.exceptions import ValidationException
from codemie.rest_api.models.agent_workspace import AgentWorkspaceFile
from codemie.service import agent_workspace_service as service_module
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.workspace_source import (
    BlobWorkspaceFileSource,
    SandboxWorkspaceFileSource,
    UnknownWorkspaceFileSource,
    WorkspaceFileSource,
    source_for,
)

WORKSPACE_ID = "ws-1"
PATH = "notes/a.txt"


def _row(source: str = "chat") -> AgentWorkspaceFile:
    return AgentWorkspaceFile(
        id="f1",
        workspace_id=WORKSPACE_ID,
        path=PATH,
        blob_owner=f"workspace-{WORKSPACE_ID}",
        blob_name=PATH,
        mime_type="text/plain",
        checksum="ff",
        size=2,
        version=1,
        source=source,
    )


class TestResolver:
    def test_chat_rows_resolve_to_the_blob_backed_source(self):
        source = source_for(_row("chat"))

        assert isinstance(source, BlobWorkspaceFileSource)
        assert isinstance(source, WorkspaceFileSource)

    def test_unknown_source_is_refused_not_guessed(self):
        with pytest.raises(UnknownWorkspaceFileSource):
            source_for(_row("nonsense"))


class TestBlobSource:
    @pytest.fixture
    def source(self) -> BlobWorkspaceFileSource:
        return BlobWorkspaceFileSource(repository=MagicMock(), file_repository=MagicMock())

    def test_accepts_uploads_and_allows_writes(self, source):
        assert source.accepts_upload is True
        assert source.can_write(_row("chat")) is True

    def test_list_reads_the_repository(self, source):
        source.repository.list_files.return_value = [_row()]

        assert source.list(WORKSPACE_ID) == [source.repository.list_files.return_value[0]]
        source.repository.list_files.assert_called_once_with(WORKSPACE_ID)

    def test_read_returns_the_blob_of_the_row(self, source):
        row = _row()
        source.file_repository.read_file.return_value = MagicMock(content=b"hi")

        assert source.read(row).content == b"hi"
        source.file_repository.read_file.assert_called_once_with(
            file_name=PATH, owner=f"workspace-{WORKSPACE_ID}", mime_type="text/plain"
        )

    def test_put_keeps_chat_rows_synced(self, source):
        row = _row()

        result = source.put(row)

        assert result.sync_state == "synced"
        source.repository.mark_pending_put.assert_not_called()

    def test_delete_is_a_soft_delete_for_chat_rows(self, source):
        source.repository.soft_delete_file.return_value = True

        assert source.delete(_row()) is True
        source.repository.soft_delete_file.assert_called_once_with(WORKSPACE_ID, PATH)
        source.repository.mark_pending_delete.assert_not_called()


class TestServiceRefusal:
    @pytest.fixture
    def service(self) -> AgentWorkspaceService:
        svc = AgentWorkspaceService.__new__(AgentWorkspaceService)
        svc.repository = MagicMock()
        svc.repository.get_folder_owner.return_value = None
        svc.file_repository = MagicMock()
        svc.get_workspace = MagicMock(return_value=MagicMock(id=WORKSPACE_ID))  # type: ignore[method-assign]
        svc.repository.get_file.return_value = _row()
        svc.repository.save_file.side_effect = lambda workspace_file: workspace_file
        return svc

    def _source(self, can_write: bool) -> MagicMock:
        source = MagicMock()
        source.can_write.return_value = can_write
        return source

    def test_upload_to_a_row_its_source_refuses_writes_nothing(self, service, monkeypatch):
        monkeypatch.setattr(service_module, "source_for", lambda row: self._source(False))

        with pytest.raises(ValidationException):
            service.upsert_text_file(WORKSPACE_ID, PATH, "x", MagicMock())

        service.file_repository.write_file.assert_not_called()

    def test_delete_of_a_row_its_source_refuses_is_still_allowed(self, service, monkeypatch):
        # Decision (EPMCDME-18557, CR-002): only an edit of a sandbox-backed workspace's file is refused; a delete stays.
        monkeypatch.setattr(service_module, "source_for", lambda row: self._source(False))

        service.delete_file(WORKSPACE_ID, PATH, MagicMock())

        service.repository.soft_delete_file.assert_called_once()

    def test_upload_to_a_writable_chat_row_proceeds(self, service):
        saved = service.upsert_text_file(WORKSPACE_ID, PATH, "x", MagicMock())

        service.file_repository.write_file.assert_called_once()
        assert saved.sync_state == "synced"


class TestSandboxSource:
    """Gap 4 (ruling): rows sync-in creates from sandbox events are source='sandbox'. They refuse writes (AC8b) and stay
    listable and downloadable from the blob copy."""

    def test_sandbox_rows_resolve_to_the_sandbox_source(self):
        assert isinstance(source_for(_row("sandbox")), SandboxWorkspaceFileSource)

    def test_sandbox_rows_refuse_writes_and_uploads(self):
        source = source_for(_row("sandbox"))

        assert source.can_write(_row("sandbox")) is False
        assert source.accepts_upload is False

    def test_sandbox_rows_are_still_read_from_the_blob_copy(self):
        file_repository = MagicMock()
        file_repository.read_file.return_value = MagicMock(content=b"hi")
        source = SandboxWorkspaceFileSource(repository=MagicMock(), file_repository=file_repository)

        assert source.read(_row("sandbox")).content == b"hi"
        file_repository.read_file.assert_called_once_with(
            file_name=PATH, owner=f"workspace-{WORKSPACE_ID}", mime_type="text/plain"
        )
