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

from uuid import uuid4

from codemie.rest_api.security.user import User
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.stored_file_service import StoredFileWrite, write_verified_file
from codemie_tools.sharepoint.workspace_errors import workspace_error


def _mime_type(content: bytes) -> str:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    return "application/octet-stream"


def save_sharepoint_file(name: str, content: bytes, user: User, conversation_id: str | None) -> str:
    if not conversation_id:
        raise workspace_error("creation", ValueError(), reason="no active conversation is available")
    if name in {".", ".."} or "/" in name or "\\" in name:
        raise workspace_error("save", ValueError(), reason="the SharePoint filename is invalid")

    write = StoredFileWrite(
        conversation_id=conversation_id,
        user=user,
        path=f"sharepoint/{uuid4().hex}/{name}",
        content=content,
        mime=_mime_type(content),
    )
    # AgentWorkspaceService is looked up at call time: tests patch this module's name
    return write_verified_file(lambda: AgentWorkspaceService(), write, workspace_error)
