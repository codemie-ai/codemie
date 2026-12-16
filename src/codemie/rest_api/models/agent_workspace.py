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

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field
from sqlalchemy import JSON, Column, ForeignKey, String, UniqueConstraint
from sqlmodel import Field as SQLField

from codemie.core.models import BaseResponse
from codemie.rest_api.models.base import BaseModelWithSQLSupport


class AgentWorkspace(BaseModelWithSQLSupport, table=True):
    __tablename__ = "agent_workspaces"

    conversation_id: str = SQLField(index=True)
    user_id: str = SQLField(index=True)
    name: Optional[str] = None
    status: str = SQLField(default="active")
    # Notes about the sandbox's files the minion has not been told yet (EPMCDME-18557, comment 2618642): a bounded list
    # of short lines, carried in the next message's notes block and then cleared.
    pending_notes: list[str] | None = SQLField(default=None, sa_column=Column(JSON, nullable=True))


class AgentWorkspaceFile(BaseModelWithSQLSupport, table=True):
    __tablename__ = "agent_workspace_files"

    workspace_id: str = SQLField(index=True)
    path: str = SQLField(index=True)
    blob_owner: str
    blob_name: str
    mime_type: str
    checksum: str
    size: int = 0
    version: int = 1
    deleted_at: Optional[datetime] = None
    # Sandbox mirror (EPMCDME-18557). `version` stays the chat-side write counter; the sha256 of the content the
    # sandbox last confirmed is `confirmed_sha256`, set only from sandbox events.
    source: str = SQLField(default="chat", sa_column_kwargs={"server_default": "chat"})
    confirmed_sha256: str | None = None
    file_id: str | None = None
    sync_state: str = SQLField(default="synced", sa_column_kwargs={"server_default": "synced"})
    # Why a row is ``refused`` (EPMCDME-18557, decision 3): ``sync_limit`` for a sandbox file over the sync size limit.
    sync_reason: str | None = None
    delivered_path: str | None = None
    # The uploader's blob identity of a delivered attachment (D23, AC8a). The row's own blob becomes a workspace copy
    # at put confirmation; the upload stays on the user's message, and this identity keeps a deleted attachment from
    # being registered again from history.
    origin_blob_owner: str | None = None
    origin_blob_name: str | None = None
    # A turn-artifact card (D19, AC3e): the workspace path whose live record supplies the bytes. A reference row never
    # grants access by itself; its download is the referenced row's live record, so a delete revokes the card.
    reference_path: str | None = None


SOURCE_KIND_SKILL = "skill"


class AgentWorkspaceFolderOwner(BaseModelWithSQLSupport, table=True):
    """Records which source (a skill) owns a folder of a workspace, so a folder is seeded once and by one source."""

    __tablename__ = "agent_workspace_folder_owners"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "source_kind",
            "source_id",
            name="uq_agent_workspace_folder_owners_workspace_source",
        ),
        UniqueConstraint(
            "workspace_id",
            "folder",
            name="uq_agent_workspace_folder_owners_workspace_folder",
        ),
    )

    workspace_id: str = SQLField(
        sa_column=Column(
            String,
            ForeignKey("agent_workspaces.id", ondelete="CASCADE"),
            index=True,
            nullable=False,
        )
    )
    source_kind: str
    source_id: str
    folder: str


class CreateAgentWorkspaceRequest(BaseModel):
    conversation_id: str = Field(description="Conversation or session identifier that owns this workspace")
    name: Optional[str] = Field(default=None, description="Optional display name for the workspace")


class AgentWorkspaceResponse(BaseModel):
    id: str
    conversation_id: str
    user_id: str
    name: Optional[str] = None
    status: str
    date: Optional[datetime] = None
    update_date: Optional[datetime] = None
    # ``sandbox`` when the conversation has a minion sandbox (a CodeMinions session), else ``chat`` (EPMCDME-18557).
    source: Literal["sandbox", "chat"] = "chat"
    # Whether the conversation's sandbox takes file parts (decision 4): false for an old runtime that said hello without
    # the ``file`` part; true when there is no session yet or the binding has not said hello.
    supports_files: bool = True

    @classmethod
    def from_model(
        cls,
        workspace: AgentWorkspace,
        source: Literal["sandbox", "chat"] = "chat",
        supports_files: bool = True,
    ) -> "AgentWorkspaceResponse":
        return cls(
            id=workspace.id,
            conversation_id=workspace.conversation_id,
            user_id=workspace.user_id,
            name=workspace.name,
            status=workspace.status,
            date=workspace.date,
            update_date=workspace.update_date,
            source=source,
            supports_files=supports_files,
        )


class WorkspaceFileItemResponse(BaseModel):
    path: str
    mime_type: str
    checksum: str
    size: int
    version: int
    sync_state: str = "synced"
    # The reason of a ``refused`` state, e.g. ``sync_limit``; None otherwise (EPMCDME-18557, decision 3).
    reason: str | None = None
    # The sync limit a ``refused`` file went over, in bytes; None otherwise.
    limit_bytes: int | None = None
    update_date: Optional[datetime] = None
    uploaded_to_chat: bool = False

    @classmethod
    def from_model(
        cls, workspace_file: AgentWorkspaceFile, uploaded_to_chat: bool = False
    ) -> "WorkspaceFileItemResponse":
        from codemie.service.codeminions.channel import files_contract as fc  # noqa: PLC0415 - avoids an import cycle

        return cls(
            path=workspace_file.path,
            mime_type=workspace_file.mime_type,
            checksum=workspace_file.checksum,
            size=workspace_file.size,
            version=workspace_file.version,
            sync_state=workspace_file.sync_state,
            reason=workspace_file.sync_reason,
            limit_bytes=fc.LIMITS.sync_max_bytes if workspace_file.sync_state == "refused" else None,
            update_date=workspace_file.update_date,
            uploaded_to_chat=uploaded_to_chat,
        )


class UpsertWorkspaceFileRequest(BaseModel):
    file_path: str = Field(description="Workspace-relative file path")
    content: str = Field(description="UTF-8 text content to store in the workspace file")


class WorkspaceFileContentResponse(BaseModel):
    path: str
    mime_type: str
    checksum: str
    size: int
    version: int
    is_binary: bool
    content: Optional[str] = None
    content_encoding: Optional[str] = None


class WorkspaceEditFileRequest(BaseModel):
    file_path: str
    old_string: str
    new_string: str
    replace_all: bool = False


class WorkspaceEditFileResponse(BaseResponse):
    updated: bool
    occurrences_replaced: int = 0


class WorkspaceDeleteFileResponse(BaseResponse):
    deleted: bool


class WorkspaceGrepMatchResponse(BaseModel):
    file_path: str
    line_number: int
    line: str


class WorkspaceGrepResponse(BaseModel):
    matches: list[WorkspaceGrepMatchResponse]


class ExecuteWorkspaceScriptRequest(BaseModel):
    script_path: str = Field(description="Workspace-relative path to the Python script to execute")
    export_files: Optional[list[str]] = Field(
        default=None,
        description="Optional list of workspace-relative files to export from execution results",
    )


class ExecuteWorkspaceScriptResponse(BaseResponse):
    output: str
    workspace_files: list[WorkspaceFileItemResponse] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
