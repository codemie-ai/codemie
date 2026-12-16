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

"""The workspace listing marks files that came from a chat upload (EPMCDME-17250)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from codemie_tools.base.file_object import FileObject

from codemie.rest_api.models.agent_workspace import AgentWorkspace, AgentWorkspaceFile, WorkspaceFileItemResponse
from codemie.rest_api.models.conversation import ChatRole
from codemie.rest_api.security.user import User
from codemie.service.agent_workspace_service import AgentWorkspaceService

WORKSPACE_ID = "ws-1"
CONVERSATION_ID = "conv-1"
USER_ID = "user-a"


def _row(path: str, blob_owner: str, blob_name: str | None = None) -> AgentWorkspaceFile:
    return AgentWorkspaceFile(
        workspace_id=WORKSPACE_ID,
        path=path,
        blob_owner=blob_owner,
        blob_name=blob_name or path,
        mime_type="text/plain",
        checksum="abc",
        size=3,
        version=1,
    )


class _Repository:
    def __init__(self, files: list[AgentWorkspaceFile]) -> None:
        self.workspace = AgentWorkspace(id=WORKSPACE_ID, conversation_id=CONVERSATION_ID, user_id=USER_ID)
        self.files = files

    def get_by_id_for_user(self, workspace_id: str, user_id: str) -> AgentWorkspace:
        return self.workspace

    def list_files(self, workspace_id: str) -> list[AgentWorkspaceFile]:
        return self.files


def _listing(rows, uploaded_names):
    encoded = [FileObject(name=name, mime_type="text/plain", owner=USER_ID).to_encoded_url() for name in uploaded_names]
    conversation = SimpleNamespace(history=[SimpleNamespace(role=ChatRole.USER, file_names=encoded)])
    service = AgentWorkspaceService.__new__(AgentWorkspaceService)
    service.repository = _Repository(rows)  # type: ignore[assignment]
    service.file_repository = MagicMock()
    user = User(id=USER_ID, username="a", name="A")
    with (
        patch("codemie.service.workspace_archive.Ability") as ability,
        patch("codemie.rest_api.models.conversation.Conversation.find_owner_ref", return_value=conversation),
        patch("codemie.rest_api.models.conversation.Conversation.find_by_id", return_value=conversation),
    ):
        ability.return_value.can.return_value = True
        files = service.list_files(WORKSPACE_ID, user)
    return {item.path: item.uploaded_to_chat for item in files}


def test_list_files_flags_chat_uploads_only():
    flags = _listing(
        [_row("synced.txt", USER_ID), _row("written.txt", f"workspace-{WORKSPACE_ID}")],
        uploaded_names=["synced.txt", "chat.txt"],
    )
    assert flags == {"synced.txt": True, "written.txt": False, "chat.txt": True}


def test_a_generated_file_under_the_users_blob_owner_is_not_a_chat_upload():
    flags = _listing(
        [_row("synced.txt", USER_ID), _row("chart.png", USER_ID)],
        uploaded_names=["synced.txt"],
    )
    assert flags == {"synced.txt": True, "chart.png": False}


def test_a_skill_file_is_not_a_chat_upload():
    flags = _listing(
        [_row("skills/tool/a.py", "skill-sk1", blob_name="ab12/a.py"), _row("synced.txt", USER_ID)],
        uploaded_names=["synced.txt"],
    )
    assert flags == {"skills/tool/a.py": False, "synced.txt": True}


def test_a_file_with_the_same_name_as_an_upload_but_another_blob_is_not_flagged():
    flags = _listing([_row("report.txt", USER_ID, blob_name="generated/report.txt")], uploaded_names=["report.txt"])
    assert flags == {"report.txt": False}


def test_response_defaults_to_not_uploaded():
    item = WorkspaceFileItemResponse.from_model(_row("x.txt", f"workspace-{WORKSPACE_ID}"))
    assert item.uploaded_to_chat is False
