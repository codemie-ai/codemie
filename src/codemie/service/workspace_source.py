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

"""Where a workspace file's content and sync state live, resolved per row by ``row.source`` (EPMCDME-18557, D20).

Nothing branches on agent kind: a write is refused through ``can_write(row)`` on the row's source. The blob-backed
source is the default for ``source='chat'`` rows; a sandbox-backed source registers here in the sandbox slice.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.repository.repository_factory import FileRepositoryFactory
from codemie.rest_api.models.agent_workspace import AgentWorkspaceFile

SOURCE_CHAT = "chat"
SOURCE_SANDBOX = "sandbox"  # rows sync-in created from sandbox events: read-only in the chat (AC8b)
SYNC_PENDING_PUT = "pending_put"
SYNC_PENDING_DELETE = "pending_delete"
SYNC_REFUSED = "refused"  # a sandbox file the sync refused, with its reason on the row; it has no content to read
SYNC_LIMIT_REASON = "sync_limit"  # a sandbox file over the sync size limit (EPMCDME-18557, decision 3)


class UnknownWorkspaceFileSource(ValueError):
    """A row names a source that no resolver knows; it is refused, never guessed."""


PANEL_FILES_RESTART_MSG = "This session cannot take file changes: restart the session to upload or delete files"


class SandboxFilesUnsupported(Exception):
    """A panel upload or delete on a workspace whose sandbox runtime does not take files (AC18)."""


class WorkspaceFileRefused(Exception):
    """A file operation refused for a named reason (EPMCDME-18557, decision 3). ``details`` is the HTTP 422 details:
    ``reason`` (``size_limit`` or ``sync_limit``), the limit in bytes and the workspace file path."""

    def __init__(self, message: str, details: dict) -> None:
        super().__init__(message)
        self.details = details


def takes_files(binding: Any) -> bool:
    """Whether a session's stored binding takes file parts (the capability flag, EPMCDME-18557). No binding, and a
    binding not yet heard from (no hello, so no contract version), count as taking files (CR-025); a binding that said
    hello and did not advertise the ``file`` part does not. Reads the stored value only, never wakes the sandbox."""
    return binding is None or binding.contract_version is None or bool(binding.supports_files)


def sandbox_takes_files(conversation_id: str | None) -> bool:
    """Whether the conversation's sandbox may take file parts: ``takes_files`` of the newest session's binding; a
    conversation with no session is not refused either. Reads the stored binding only, never wakes the sandbox."""
    if not conversation_id:
        return True
    repository = CodeMinionsSessionRepository()
    sessions = repository.list(conversation_id=conversation_id)
    if not sessions:
        return True
    return takes_files(repository.binding(sessions[0].id))


def has_pending_workspace_files(conversation_id: str, user_id: str) -> bool:
    """True when the conversation's workspace of this user holds a row waiting for the sandbox (a put or a delete)."""
    repository = AgentWorkspaceRepository()
    workspace = repository.get_by_conversation_for_user(conversation_id, user_id)
    if workspace is None:
        return False
    return any(row.sync_state in (SYNC_PENDING_PUT, SYNC_PENDING_DELETE) for row in repository.list_files(workspace.id))


def refuse_panel_file_write_if_unsupported(conversation_id: str | None) -> None:
    """Refuse a panel upload or delete when the conversation's sandbox said hello and did not advertise the file part.
    The stored binding only; a conversation with no sandbox binding (an assistant workspace) is never refused."""
    if not sandbox_takes_files(conversation_id):
        raise SandboxFilesUnsupported(PANEL_FILES_RESTART_MSG)


@runtime_checkable
class WorkspaceFileSource(Protocol):
    accepts_upload: bool

    def list(self, workspace_id: str) -> list[AgentWorkspaceFile]: ...

    def read(self, row: AgentWorkspaceFile) -> Any: ...

    def put(self, row: AgentWorkspaceFile) -> AgentWorkspaceFile: ...

    def delete(self, row: AgentWorkspaceFile) -> bool: ...

    def can_write(self, row: AgentWorkspaceFile) -> bool: ...


class BlobWorkspaceFileSource:
    """Chat-side files held in blob storage. Their sync_state never leaves ``synced``."""

    accepts_upload = True

    def __init__(self, repository: AgentWorkspaceRepository, file_repository: Any) -> None:
        self.repository = repository
        self.file_repository = file_repository

    def list(self, workspace_id: str) -> list[AgentWorkspaceFile]:
        return list(self.repository.list_files(workspace_id))

    def read(self, row: AgentWorkspaceFile) -> Any:
        return self.file_repository.read_file(file_name=row.blob_name, owner=row.blob_owner, mime_type=row.mime_type)

    def put(self, row: AgentWorkspaceFile) -> AgentWorkspaceFile:
        # The blob write itself is done by the service; a chat-side put has no sandbox to wait for.
        return row

    def delete(self, row: AgentWorkspaceFile) -> bool:
        # A chat-side delete is immediate: the row is soft-deleted, nothing is pending.
        return self.repository.soft_delete_file(row.workspace_id, row.path)

    def can_write(self, row: AgentWorkspaceFile) -> bool:
        """Only chat rows are written from the chat; a sandbox row is the sandbox's (AC8b, D16)."""
        return row.source != SOURCE_SANDBOX


class SandboxWorkspaceFileSource(BlobWorkspaceFileSource):
    """Sandbox-created files synced into chat blob storage (D21). Read like a chat file (list, download from the blob
    copy); the chat cannot write them, so an edit or an upload over the row is refused (AC8b, D16)."""

    accepts_upload = False


def source_for(row: AgentWorkspaceFile) -> WorkspaceFileSource:
    """Resolve the source of one row. Unknown sources raise UnknownWorkspaceFileSource."""
    if row.source == SOURCE_CHAT:
        return BlobWorkspaceFileSource(AgentWorkspaceRepository(), FileRepositoryFactory.get_current_repository())
    if row.source == SOURCE_SANDBOX:
        return SandboxWorkspaceFileSource(AgentWorkspaceRepository(), FileRepositoryFactory.get_current_repository())
    raise UnknownWorkspaceFileSource(f"no workspace file source for {row.source!r}")
