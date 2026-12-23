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

"""Refusals of workspace writes (EPMCDME-18557, AC8b, D16, AC18).

Sandbox-source rows refuse edit and PUT through can_write(row) on every path. A panel upload or delete is refused only
when the workspace's conversation has a sandbox binding whose stored supports_files is false; that check reads the
stored value and never contacts the sandbox. Assistant workspaces (no sandbox binding) are unaffected.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import ValidationException
from codemie.rest_api.models.agent_workspace import AgentWorkspaceFile
from codemie.rest_api.security.user import User
from codemie.service import workspace_source
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.workspace_source import SandboxFilesUnsupported, WorkspaceFileRefused

WORKSPACE_ID = "ws-1"
CONVERSATION_ID = "conv-1"
PATH = "notes/a.txt"


def _user() -> User:
    return User(id="user-1", username="u", name="U")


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


def _content() -> MagicMock:
    return MagicMock(is_binary=False, content="hello old", path=PATH)


@pytest.fixture
def service() -> AgentWorkspaceService:
    svc = AgentWorkspaceService.__new__(AgentWorkspaceService)
    svc.repository = MagicMock()
    svc.repository.get_folder_owner.return_value = None
    svc.file_repository = MagicMock()
    svc.get_workspace = MagicMock(  # type: ignore[method-assign]
        return_value=MagicMock(id=WORKSPACE_ID, conversation_id=CONVERSATION_ID)
    )
    svc.repository.get_file.return_value = _row("chat")
    svc.repository.save_file.side_effect = lambda workspace_file: workspace_file
    svc.repository.soft_delete_file.return_value = True
    return svc


@pytest.fixture
def real_sources():
    """Resolve each row to its real source (sandbox rows to the read-only source), with storage stubbed out."""
    with (
        patch.object(workspace_source, "AgentWorkspaceRepository"),
        patch.object(workspace_source, "FileRepositoryFactory"),
    ):
        yield


@pytest.fixture
def sessions():
    """The CodeMinions session repository the panel check reads. Empty by default: an assistant workspace."""
    with patch.object(workspace_source, "CodeMinionsSessionRepository") as repository_class:
        repository = repository_class.return_value
        repository.list.return_value = []
        yield repository


def _with_sandbox_binding(sessions: MagicMock, supports_files: bool) -> None:
    sessions.list.return_value = [MagicMock(id="session-1")]
    sessions.binding.return_value = MagicMock(supports_files=supports_files)


@pytest.fixture
def service_sessions(sessions):
    """The service reads the same stored sessions as the source check does."""
    from codemie.service import agent_workspace_service as workspace_module  # noqa: PLC0415

    with patch.object(workspace_module, "CodeMinionsSessionRepository", return_value=sessions):
        yield


class TestSandboxRowsAreReadOnlyOnEveryPath:
    def test_edit_of_a_sandbox_row_is_refused_and_writes_nothing(self, service, real_sources):
        service.repository.get_file.return_value = _row("sandbox")

        with patch.object(AgentWorkspaceService, "get_file_content", return_value=_content()):
            with pytest.raises(ValidationException, match="read-only"):
                service.edit_file(WORKSPACE_ID, PATH, "old", "new", False, _user())

        service.file_repository.write_file.assert_not_called()

    def test_put_over_a_sandbox_row_is_refused_and_writes_nothing(self, service, real_sources):
        service.repository.get_file.return_value = _row("sandbox")

        with pytest.raises(ValidationException, match="read-only"):
            service.panel_upsert_text_file(WORKSPACE_ID, PATH, "x", _user())

        service.file_repository.write_file.assert_not_called()

    def test_edit_of_a_chat_row_is_allowed(self, service, real_sources):
        with patch.object(AgentWorkspaceService, "get_file_content", return_value=_content()):
            result = service.edit_file(WORKSPACE_ID, PATH, "old", "new", False, _user())

        assert result.updated is True
        service.file_repository.write_file.assert_called_once()

    def test_put_over_a_chat_row_is_allowed(self, service, real_sources):
        saved = service.panel_upsert_text_file(WORKSPACE_ID, PATH, "x", _user())

        assert saved.path == PATH
        service.file_repository.write_file.assert_called_once()


@pytest.fixture
def feature_on(monkeypatch):
    from codemie.service import agent_workspace_service as workspace_module  # noqa: PLC0415

    monkeypatch.setattr(workspace_module.feature, "codeminions_enabled", lambda: True)


@pytest.mark.usefixtures("feature_on")
class TestPanelWritesOnOldRuntime:
    def test_assistant_workspace_upload_is_unchanged(self, service, sessions):
        saved = service.panel_upsert_text_file(WORKSPACE_ID, PATH, "x", _user())

        assert saved.path == PATH
        service.file_repository.write_file.assert_called_once()

    def test_assistant_workspace_delete_is_unchanged(self, service, sessions):
        result = service.panel_delete_file(WORKSPACE_ID, PATH, _user())

        assert result.deleted is True
        service.repository.soft_delete_file.assert_called_once_with(WORKSPACE_ID, PATH)

    def test_session_without_a_binding_is_not_refused(self, service, sessions):
        sessions.list.return_value = [MagicMock(id="session-1")]
        sessions.binding.return_value = None

        service.panel_upsert_text_file(WORKSPACE_ID, PATH, "x", _user())

        service.file_repository.write_file.assert_called_once()

    def test_old_runtime_upload_is_refused_and_nothing_is_written(self, service, sessions):
        _with_sandbox_binding(sessions, supports_files=False)

        with pytest.raises(SandboxFilesUnsupported):
            service.panel_upsert_text_file(WORKSPACE_ID, PATH, "x", _user())

        service.file_repository.write_file.assert_not_called()
        service.repository.save_file.assert_not_called()

    def test_old_runtime_delete_is_refused_and_the_row_is_kept(self, service, sessions, service_sessions):
        _with_sandbox_binding(sessions, supports_files=False)

        with pytest.raises(WorkspaceFileRefused):
            service.panel_delete_file(WORKSPACE_ID, PATH, _user())

        service.repository.soft_delete_file.assert_not_called()

    def test_the_check_reads_only_the_stored_binding(self, service, sessions):
        _with_sandbox_binding(sessions, supports_files=False)

        with pytest.raises(SandboxFilesUnsupported):
            service.panel_upsert_text_file(WORKSPACE_ID, PATH, "x", _user())

        # Only the stored session and binding rows are read; nothing is sent to or awaited from the sandbox.
        assert {name for name, *_ in sessions.method_calls} <= {"list", "binding"}

    def test_capable_runtime_upload_proceeds(self, service, sessions):
        _with_sandbox_binding(sessions, supports_files=True)

        service.panel_upsert_text_file(WORKSPACE_ID, PATH, "x", _user())

        service.file_repository.write_file.assert_called_once()

    def test_a_sandbox_backed_delete_is_refused_with_delete_not_allowed(self, service, sessions, service_sessions):
        _with_sandbox_binding(sessions, supports_files=True)

        with pytest.raises(WorkspaceFileRefused) as refused:
            service.panel_delete_file(WORKSPACE_ID, PATH, _user())

        assert refused.value.details["reason"] == "unsupported"
        assert refused.value.details["refusal"] == "delete_not_allowed"
        service.repository.soft_delete_file.assert_not_called()

    def test_agent_edit_is_not_part_of_the_panel_refusal(self, service, sessions, real_sources):
        _with_sandbox_binding(sessions, supports_files=False)

        with patch.object(AgentWorkspaceService, "get_file_content", return_value=_content()):
            result = service.edit_file(WORKSPACE_ID, PATH, "old", "new", False, _user())

        assert result.updated is True


class TestPanelWritesWithCodeMinionsOff:
    """With the CodeMinions feature switched off, an existing minion chat's panel works on the local records, as any
    chat does: the sandbox binding is neither refused nor used (the sender refuses the feature anyway)."""

    @pytest.fixture
    def feature_off(self, monkeypatch):
        from codemie.service import agent_workspace_service as workspace_module  # noqa: PLC0415

        monkeypatch.setattr(workspace_module.feature, "codeminions_enabled", lambda: False)

    def test_a_panel_delete_on_an_old_runtime_binding_is_a_local_delete(self, service, sessions, feature_off):
        _with_sandbox_binding(sessions, supports_files=False)

        result = service.panel_delete_file(WORKSPACE_ID, PATH, _user())

        assert result.deleted is True
        service.repository.soft_delete_file.assert_called_once_with(WORKSPACE_ID, PATH)

    def test_a_panel_upload_on_an_old_runtime_binding_writes_locally(
        self, service, sessions, feature_off, real_sources
    ):
        _with_sandbox_binding(sessions, supports_files=False)

        service.panel_upsert_text_file(WORKSPACE_ID, PATH, "x", _user())

        service.file_repository.write_file.assert_called_once()
