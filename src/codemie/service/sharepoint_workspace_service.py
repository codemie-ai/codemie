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

from codemie.core.exceptions import ValidationException
from codemie.rest_api.security.user import User
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie_tools.sharepoint.workspace_errors import workspace_error


def _mime_type(content: bytes) -> str:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    return "application/octet-stream"


def _validation_reason(error: ValidationException) -> str:
    if str(error).startswith("file_path is "):
        return "the file path is invalid or reserved"
    if str(error).startswith("Workspace '"):
        return "the workspace is unavailable or access is denied"
    return "workspace validation was rejected"


def _creation_validation_reason(error: ValidationException) -> str:
    if str(error).startswith("Workspace '"):
        return "the conversation is unavailable or access is denied"
    if str(error).startswith("Workspace for conversation '"):
        return "the workspace could not be found after creation"
    return "workspace validation was rejected"


def save_sharepoint_file(name: str, content: bytes, user: User, conversation_id: str | None) -> str:
    if not conversation_id:
        raise workspace_error("creation", ValueError(), reason="no active conversation is available")
    if name in {".", ".."} or "/" in name or "\\" in name:
        raise workspace_error("save", ValueError(), reason="the SharePoint filename is invalid")

    try:
        service = AgentWorkspaceService()
        workspace = service.get_or_create_workspace_for_conversation(conversation_id, user)
    except ValidationException as exc:
        raise workspace_error("creation", exc, reason=_creation_validation_reason(exc)) from None
    except Exception as exc:
        raise workspace_error("creation", exc) from None

    path = f"sharepoint/{uuid4().hex}/{name}"
    try:
        saved = service.upsert_binary_file(workspace.id, path, content, user, mime_type=_mime_type(content))
    except ValidationException as exc:
        raise workspace_error("save", exc, reason=_validation_reason(exc)) from None
    except Exception as exc:
        raise workspace_error("save", exc) from None

    try:
        stored = service.download_file(workspace.id, saved.path, user)
        if stored.bytes_content() != content:
            raise workspace_error("verification", ValueError(), reason="the stored bytes do not match the original")
    except Exception as exc:
        failure = workspace_error("verification", exc)
        try:
            service.delete_file(workspace.id, saved.path, user)
        except Exception as cleanup_error:
            workspace_error("cleanup", cleanup_error)
        raise failure from None
    return saved.path
