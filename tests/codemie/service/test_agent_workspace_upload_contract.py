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

"""The binary upload of a workspace file, its refusals and the workspace ``source`` (EPMCDME-18557, decisions 1-3).

An upload goes through the panel path: a sandbox-backed workspace stages it as a ``pending_put`` row and the sandbox is
not woken. A file over ``FILES_STORAGE_MAX_UPLOAD_SIZE`` and a sandbox runtime that takes no files are refused before
anything is written. A ``refused`` sync row has no content, so reading it is refused with its reason.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from codemie.rest_api.models.agent_workspace import (
    AgentWorkspace,
    AgentWorkspaceFile,
    AgentWorkspaceResponse,
    WorkspaceFileItemResponse,
)
from codemie.rest_api.security.user import User
from codemie.service import workspace_source
from codemie.service.codeminions.channel import files_contract as fc
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.workspace_source import SandboxFilesUnsupported, WorkspaceFileRefused

WORKSPACE_ID = "ws-1"
CONVERSATION_ID = "conv-1"
PATH = "notes/a.txt"
SERVICE = "codemie.service.agent_workspace_service"


def _user() -> User:
    return User(id="user-1", username="u", name="U")


def _workspace() -> AgentWorkspace:
    return AgentWorkspace(id=WORKSPACE_ID, conversation_id=CONVERSATION_ID, user_id="user-1")


@pytest.fixture
def service() -> AgentWorkspaceService:
    svc = AgentWorkspaceService.__new__(AgentWorkspaceService)
    svc.repository = MagicMock()
    svc.repository.get_folder_owner.return_value = None
    svc.file_repository = MagicMock()
    svc.get_workspace = MagicMock(  # type: ignore[method-assign]
        return_value=MagicMock(id=WORKSPACE_ID, conversation_id=CONVERSATION_ID)
    )
    svc.repository.get_by_id.return_value = MagicMock(conversation_id=CONVERSATION_ID)
    svc.repository.list_files.return_value = []
    svc.repository.get_file.return_value = None
    svc.repository.save_file.side_effect = lambda workspace_file: workspace_file
    return svc


@pytest.fixture
def feature_on():
    """CodeMinions on; the sandbox session check and the old-runtime check are patched per test."""
    with (
        patch(f"{SERVICE}.feature") as feature,
        patch(f"{SERVICE}.CodeMinionsSessionRepository") as sessions,
        patch(f"{SERVICE}.refuse_panel_file_write_if_unsupported") as refuse,
    ):
        feature.codeminions_enabled.return_value = True
        sessions.return_value.list.return_value = []
        yield {"sessions": sessions, "refuse": refuse}


@pytest.fixture
def small_upload_limit():
    with patch(f"{SERVICE}.config") as config:
        config.FILES_STORAGE_MAX_UPLOAD_SIZE = 4
        yield 4


class TestBinaryUpload:
    def test_an_upload_over_the_limit_is_refused_and_writes_nothing(self, service, feature_on, small_upload_limit):
        with pytest.raises(WorkspaceFileRefused) as raised:
            service.panel_upload_file(WORKSPACE_ID, PATH, b"12345", _user())

        assert raised.value.details == {"reason": "size_limit", "limit_bytes": 4, "file_path": PATH}
        service.file_repository.write_file.assert_not_called()
        service.repository.save_file.assert_not_called()

    def test_the_old_runtime_refusal_comes_before_the_size_check(self, service, feature_on, small_upload_limit):
        feature_on["refuse"].side_effect = SandboxFilesUnsupported("old runtime")

        with pytest.raises(SandboxFilesUnsupported):
            service.panel_upload_file(WORKSPACE_ID, PATH, b"12345", _user())

        service.file_repository.write_file.assert_not_called()

    def test_an_upload_on_a_sandbox_workspace_waits_as_pending_put(self, service, feature_on, small_upload_limit):
        feature_on["sessions"].return_value.list.return_value = [MagicMock(id="session-1")]

        response = service.panel_upload_file(WORKSPACE_ID, PATH, b"abc", _user())

        assert isinstance(response, WorkspaceFileItemResponse)
        assert (response.path, response.sync_state) == (PATH, "pending_put")

    def test_an_upload_on_an_assistant_workspace_is_synced(self, service, feature_on, small_upload_limit):
        response = service.panel_upload_file(WORKSPACE_ID, PATH, b"abc", _user())

        assert response.sync_state == "synced"
        service.file_repository.write_file.assert_called_once()

    def test_the_upload_writes_the_bytes_unchanged(self, service, feature_on, small_upload_limit):
        service.panel_upload_file(WORKSPACE_ID, PATH, b"\x00\x01", _user())

        assert service.file_repository.write_file.call_args.kwargs["content"] == b"\x00\x01"


@pytest.fixture
def sessions():
    """The session repository the workspace response reads, in the service and in the sandbox source check."""
    with (
        patch(f"{SERVICE}.CodeMinionsSessionRepository") as service_sessions,
        patch.object(workspace_source, "CodeMinionsSessionRepository") as source_sessions,
        patch(f"{SERVICE}.feature") as feature,
    ):
        feature.codeminions_enabled.return_value = True
        yield service_sessions.return_value, source_sessions.return_value


class TestWorkspaceSource:
    def test_a_workspace_whose_conversation_has_a_minion_session_is_sandbox(self, sessions):
        service_sessions, source_sessions = sessions
        service_sessions.list.return_value = [MagicMock(id="session-1")]
        source_sessions.list.return_value = [MagicMock(id="session-1")]
        source_sessions.binding.return_value = MagicMock(supports_files=True, contract_version="1")

        response = AgentWorkspaceService._workspace_response(_workspace())

        assert isinstance(response, AgentWorkspaceResponse)
        assert (response.source, response.supports_files) == ("sandbox", True)

    def test_a_workspace_without_a_minion_session_is_chat_and_supports_files(self, sessions):
        service_sessions, source_sessions = sessions
        service_sessions.list.return_value = []
        source_sessions.list.return_value = []

        response = AgentWorkspaceService._workspace_response(_workspace())

        assert (response.source, response.supports_files) == ("chat", True)

    def test_an_old_runtime_binding_reports_supports_files_false(self, sessions):
        service_sessions, source_sessions = sessions
        service_sessions.list.return_value = [MagicMock(id="session-1")]
        source_sessions.list.return_value = [MagicMock(id="session-1")]
        source_sessions.binding.return_value = MagicMock(supports_files=False, contract_version="1")

        response = AgentWorkspaceService._workspace_response(_workspace())

        assert response.supports_files is False


class TestRefusedRows:
    def test_the_item_response_carries_the_sync_state_and_its_reason(self):
        row = AgentWorkspaceFile(
            workspace_id=WORKSPACE_ID,
            path="big.bin",
            blob_owner="o",
            blob_name="big.bin",
            mime_type="application/octet-stream",
            checksum="",
            size=40,
            sync_state="refused",
            sync_reason="sync_limit",
        )

        item = WorkspaceFileItemResponse.from_model(row)

        assert (item.sync_state, item.reason) == ("refused", "sync_limit")
        assert item.limit_bytes == fc.LIMITS.sync_max_bytes

    def test_reading_a_refused_row_is_refused_with_its_reason_and_reads_no_blob(self, service):
        service.repository.get_file.return_value = AgentWorkspaceFile(
            workspace_id=WORKSPACE_ID,
            path=PATH,
            blob_owner="o",
            blob_name=PATH,
            mime_type="text/plain",
            checksum="",
            size=40,
            sync_state="refused",
            sync_reason="sync_limit",
        )

        with patch.object(workspace_source, "FileRepositoryFactory"), pytest.raises(WorkspaceFileRefused) as raised:
            service.get_file_content(WORKSPACE_ID, PATH, _user())

        assert raised.value.details["reason"] == "sync_limit"
        assert raised.value.details["file_path"] == PATH
        service.file_repository.read_file.assert_not_called()
