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

import functools
import hashlib
import mimetypes
import time
from collections.abc import Callable, Sequence
from pathlib import PurePosixPath
from typing import Any, NamedTuple
from uuid import uuid4

from sqlalchemy.exc import IntegrityError

from codemie.configs import config, logger
from codemie.core.constants import ChatRole
from codemie.core.exceptions import ValidationException
from codemie.core.models import UserEntity
from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository, WorkspaceSyncConflict
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.repository.repository_factory import FileRepositoryFactory
from codemie.rest_api.models.agent_workspace import (
    AgentWorkspace,
    AgentWorkspaceFile,
    AgentWorkspaceResponse,
    CreateAgentWorkspaceRequest,
    ExecuteWorkspaceScriptResponse,
    WorkspaceDeleteFileResponse,
    WorkspaceEditFileResponse,
    WorkspaceFileItemResponse,
    WorkspaceGrepMatchResponse,
)
from codemie.rest_api.security.user import User
from codemie.service.file_service.blob_ref_rules import is_safe_blob_ref, is_source_owned_blob_ref
from codemie.service.file_service.download_rules import can_download
from codemie.service.file_service.sandbox_links import SANDBOX_FILE_PREFIX
from codemie.service.file_service.workspace_path_rules import (
    is_artifact_path,
    MAX_WORKSPACE_PATH_LENGTH,
    is_reserved_workspace_path,
    STORED_FILE_SOURCE_KIND,
    stored_file_digest,
    stored_file_key,
    validate_relative_path,
)
from codemie.service.script_tool_calls.context import ScriptRunContext
from codemie.service.script_tool_calls.fanout import fan_out
from codemie.service.script_tool_calls.handler import build_tool_call_handlers
from codemie.service.script_tool_calls.observer import ScriptRunObserver
from codemie.service.script_tool_calls.outcome_metrics import ScriptCallMetricsListener
from codemie.service.codeminions import feature
from codemie.service.codeminions.channel import files_contract as fc
from codemie.service.workspace_source import (
    SOURCE_CHAT,
    SYNC_LIMIT_REASON,
    SYNC_REFUSED,
    WorkspaceFileRefused,
    refuse_panel_file_write_if_unsupported,
    sandbox_takes_files,
    source_for,
)
from codemie.service.workspace_script_bridge import resolve_tool_calling_settings
from codemie.service.workspace_archive import WorkspaceArchive, build_workspace_archive, ensure_conversation_readable
from codemie.service.workspace_send.snapshot import (
    PreparedSend,
    SendSelection,
    WorkspaceSnapshot,
    prepare_send,
    snapshot_for_send,
)
from codemie_tools.base.artifact_publishing import PublishContext
from codemie_tools.base.file_object import FileObject
from codemie_tools.base.execution_timing import SandboxRunReport, report_sandbox_run
from codemie_tools.base.stored_file_types import read_raw_bytes
from codemie_tools.data_management.code_executor.run_observer import SandboxRunObserver
from codemie_tools.data_management.code_executor.job_bridge import new_job_bridge_options
from codemie_tools.data_management.workspace.tools_vars import EXECUTE_WORKSPACE_SCRIPT_TOOL
from codemie_tools.data_management.code_executor.tool_calling_limits import ToolCallingSettings
from codemie_tools.data_management.workspace.workspace_script_runner import WorkspaceScriptRunner

MULTIPLE_OLD_STRING_ERROR = (
    "Multiple old_string are found. Please adjust old_string to be unique or set replace_all to True "
    "if all such occurences should be replaced"
)
MAX_GLOB_MATCH_PATH_LENGTH = 1024


PENDING_PUT = "pending_put"  # the sync state of a staged upload, waiting for its delivery


class WorkspaceFileContent:
    """Internal representation of workspace file content.

    This is intentionally *not* the REST response model.
    - Text files: `content` is a `str`
    - Binary files: `content` is `bytes`
    """

    def __init__(
        self,
        *,
        path: str,
        mime_type: str,
        checksum: str,
        size: int,
        version: int,
        is_binary: bool,
        content: str | bytes,
    ) -> None:
        self.path = path
        self.mime_type = mime_type
        self.checksum = checksum
        self.size = size
        self.version = version
        self.is_binary = is_binary
        self.content = content


class WorkspaceInputFiles(NamedTuple):
    """Files handed to a script run, plus a warning for every workspace file that could not be read."""

    files: list[FileObject]
    warnings: list[str]


class AgentWorkspaceService:
    def __init__(self):
        self.repository = AgentWorkspaceRepository()
        self.file_repository = FileRepositoryFactory.get_current_repository()

    def upsert_binary_file(
        self,
        workspace_id: str,
        file_path: str,
        content: bytes,
        user: User,
        *,
        mime_type: str | None = None,
    ) -> WorkspaceFileItemResponse:
        self._refuse_artifact(file_path)
        workspace = self.get_workspace(workspace_id, user)
        resolved_workspace_id = workspace.id
        if resolved_workspace_id is None:
            raise ValidationException(f"Workspace '{workspace_id}' not found")
        self._refuse_if_read_only(resolved_workspace_id, file_path)
        saved_file = self._upsert_workspace_file_content(resolved_workspace_id, file_path, content, mime_type=mime_type)
        return WorkspaceFileItemResponse.from_model(saved_file)

    def get_file_sandbox_url(self, workspace_id: str, file_path: str, user: User) -> str:
        workspace = self.get_workspace(workspace_id, user)
        if workspace.id is None:
            raise ValidationException(f"Workspace '{workspace_id}' not found")
        return self._sandbox_link(self._get_workspace_file_or_raise(workspace, file_path))

    @staticmethod
    def _sandbox_link(workspace_file: AgentWorkspaceFile) -> str:
        """The one place a workspace file's sandbox download link is built."""
        file_object = FileObject(
            name=workspace_file.blob_name,
            mime_type=workspace_file.mime_type,
            owner=workspace_file.blob_owner,
            path=workspace_file.path,
        )
        return f"{SANDBOX_FILE_PREFIX}{file_object.to_encoded_url()}"

    def publish_artifact_file(
        self, conversation_id: str, user: User | UserEntity, path: str, content: bytes, mime: str
    ) -> str:
        """The publisher's only write into ``artifacts/``; returns the blob link. Skips the immutability guard."""
        workspace = self._get_or_create_workspace(conversation_id, user)
        return self._sandbox_link(self._upsert_workspace_file_content(workspace.id, path, content, mime))

    def turn_artifact_tokens(self, conversation_id: str, user_id: str, turn_id: str) -> list[str]:
        """Encoded tokens of the files published under ``artifacts/<turn_id>/`` in the user's workspace."""
        workspace = self.repository.get_by_conversation_for_user(conversation_id, user_id)
        if workspace is None:
            return []
        folder = f"artifacts/{turn_id}/"
        return [
            self._sandbox_link(file)[len(SANDBOX_FILE_PREFIX) :]
            for file in self.repository.list_files(workspace.id)
            if file.path.startswith(folder)
        ]

    def create_workspace(self, request: CreateAgentWorkspaceRequest, user: User | UserEntity) -> AgentWorkspaceResponse:
        user_id = self._user_id(user)
        existing = self.repository.get_by_conversation_for_user(request.conversation_id, user_id)
        if existing is None:
            workspace = AgentWorkspace(
                conversation_id=request.conversation_id,
                user_id=user_id,
                name=request.name,
            )
            try:
                self.repository.save_workspace(workspace)
            except IntegrityError:
                # A concurrent caller (e.g. another bare tool state in the same workflow
                # execution) won the race to create this (conversation_id, user_id) workspace;
                # uq_agent_workspaces_conversation_user already prevents duplicate rows.
                existing = self.repository.get_by_conversation_for_user(request.conversation_id, user_id)
                if existing is None:
                    raise
            else:
                existing = workspace

        self.sync_uploaded_files(
            conversation_id=request.conversation_id,
            file_urls=self._get_conversation_uploaded_file_urls(request.conversation_id),
            user=user,
        )
        return self._workspace_response(existing)

    @staticmethod
    def _workspace_response(workspace: AgentWorkspace) -> AgentWorkspaceResponse:
        """The workspace as the API shows it (EPMCDME-18557, decisions 2 and 4): ``source`` is ``sandbox`` when the
        conversation has a minion session, and ``supports_files`` is the session binding's capability."""
        # With CodeMinions off the panel's writes are local, so the workspace shows as a chat one that takes files.
        on = feature.codeminions_enabled_fresh()
        sandboxed = on and bool(CodeMinionsSessionRepository().list(conversation_id=workspace.conversation_id))
        return AgentWorkspaceResponse.from_model(
            workspace,
            source="sandbox" if sandboxed else "chat",
            supports_files=sandbox_takes_files(workspace.conversation_id) if on else True,
        )

    def sync_uploaded_files(
        self,
        conversation_id: str,
        file_urls: list[str],
        user: User | UserEntity,
    ) -> list[WorkspaceFileItemResponse]:
        """Persist workspace metadata for uploaded chat files without copying blob content."""
        if not conversation_id or not file_urls:
            return []

        workspace = self._get_or_create_workspace(conversation_id, user)
        # AC8a: a soft-deleted row still blocks its blob, so a deleted attachment is not re-created by the next sync.
        # Paths come from live rows only, so a new upload at a deleted file's path is registered again.
        existing_files = self.repository.list_files(workspace.id, include_deleted=True)
        known_blob_keys = {key for workspace_file in existing_files for key in self._known_blob_keys(workspace_file)}
        known_paths = {workspace_file.path for workspace_file in existing_files if workspace_file.deleted_at is None}
        # An attachment of a sandbox-backed workspace waits as pending_put for the next message (CR-004, AC4): the
        # delivery puts it into the sandbox folder before the message. The sandbox is not woken here. With CodeMinions
        # off the same upload stays an ordinary local record, as the panel's writes do (_sandbox_writes).
        sandbox_backed = self._sandbox_writes(workspace.id)

        synced_files: list[WorkspaceFileItemResponse] = []
        for file_url in file_urls:
            file_object = self._decode_workspace_file_url(file_url)
            # _user_can_open logs the skip; it also refuses unsafe refs, so it runs before the source-owned check
            if (
                not file_object
                or not self._user_can_open(file_object, file_url, user)
                or not self._is_registrable_blob_ref(file_object)
            ):
                continue

            blob_key = self._blob_identity_key(file_object.owner, file_object.name, file_object.mime_type)
            workspace_path = self._try_normalize_uploaded_file_path(file_object)
            if workspace_path is None or self._upload_already_known(
                blob_key, workspace_path, known_blob_keys, known_paths, sandbox_backed
            ):
                continue

            if sandbox_backed:
                self._withdraw_unsent_uploads(workspace.id, workspace_path)
            workspace_file = self._upsert_workspace_file_reference(
                workspace.id, workspace_path, file_object, stage=sandbox_backed
            )
            if sandbox_backed:
                workspace_file = self._queue_put_for_sandbox(workspace_file)
            synced_files.append(WorkspaceFileItemResponse.from_model(workspace_file))
            known_blob_keys.add(blob_key)
            known_paths.add(workspace_path)

        return synced_files

    def _upload_already_known(
        self,
        blob_key: tuple[str, str, str],
        workspace_path: str,
        known_blob_keys: set[tuple[str, str, str]],
        known_paths: set[str],
        sandbox_backed: bool,
    ) -> bool:
        """Whether a sync skips this upload: its blob is registered (deleted rows included, AC8a), its path is live in
        a workspace that takes no staging, or the path is reserved or an artifact. A same-named upload of a
        sandbox-backed workspace is staged beside the live file (AC7)."""
        if blob_key in known_blob_keys or (workspace_path in known_paths and not sandbox_backed):
            return True
        return bool(self._skip_reserved(workspace_path) or self._skip_artifact(workspace_path))

    def register_run_files(self, execution_id: str, file_urls: Sequence[str], user: User | UserEntity) -> None:
        """Seed the workspace keyed by the execution id with the run's input files.

        Every token must be well formed, safe and backed by an existing blob; otherwise a ValidationException
        is raised before anything is persisted. Ownership is not checked here because callers hold only a
        UserEntity: the run-start route checks it with the authenticated User via ``validate_run_files``.
        Re-running with the same execution id adds nothing new. Database errors propagate.
        """
        if not file_urls:
            return

        for file_url in file_urls:
            self._assert_blob_readable(self._decode_safe_run_file(file_url))
        self.sync_uploaded_files(execution_id, list(file_urls), user)

    def validate_run_files(self, file_urls: Sequence[str], user: User, *, check_blob_exists: bool = True) -> None:
        """Raise ValidationException unless every token is well formed, safe and downloadable by the user.

        With ``check_blob_exists`` each blob must also be readable from the file repository. Share grants
        (download rule E) need a share token that a run request does not carry, so they never apply here.
        """
        for file_url in file_urls:
            file_object = self._decode_safe_run_file(file_url)
            if not can_download(file_object, user, None, self._normalize_file_url(file_url), self.repository):
                raise ValidationException(f"File '{file_object.name}' is not available to this user")
            if check_blob_exists:
                self._assert_blob_readable(file_object)

    def _decode_safe_run_file(self, file_url: str) -> FileObject:
        file_object = self._decode_workspace_file_url(file_url)
        if file_object is None:
            raise ValidationException("Invalid file reference")
        if not is_safe_blob_ref(file_object) or is_source_owned_blob_ref(file_object):
            raise ValidationException(f"File '{file_object.name}' is not available to this user")
        return file_object

    def _user_can_open(self, file_object: FileObject, file_url: str, user: User | UserEntity) -> bool:
        """A row grants its blob (workspace reads, share rule E), so only a blob the user may already open gets one."""
        requester = User(id=self._user_id(user))
        if can_download(file_object, requester, None, self._normalize_file_url(file_url), self.repository):
            return True
        logger.warning("Skipping a file reference the user may not open")
        return False

    @staticmethod
    def _is_registrable_blob_ref(file_object: FileObject) -> bool:
        """A ref a workspace row may point at: safe to resolve and not a source's blob (only its seeder links those)."""
        return is_safe_blob_ref(file_object) and not is_source_owned_blob_ref(file_object)

    def _assert_blob_readable(self, file_object: FileObject) -> None:
        try:
            self.file_repository.read_file(
                file_name=file_object.name, owner=file_object.owner, mime_type=file_object.mime_type
            )
        except Exception as exc:  # noqa: BLE001
            # Backends signal a missing blob differently (FileNotFoundError, KeyError, botocore ClientError,
            # Azure ResourceNotFoundError); none of them may surface as a 500 for a bad client reference.
            logger.warning(f"Run file blob could not be read: {type(exc).__name__}")
            raise ValidationException(f"File '{file_object.name}' was not found") from exc

    def get_workspace(self, workspace_id: str, user: User) -> AgentWorkspace:
        workspace = self.repository.get_by_id_for_user(workspace_id, user.id)
        if not workspace:
            raise ValidationException(f"Workspace '{workspace_id}' not found")
        ensure_conversation_readable(workspace, user)
        return workspace

    def get_workspace_by_conversation(self, conversation_id: str, user: User) -> AgentWorkspaceResponse:
        workspace = self.repository.get_by_conversation_for_user(conversation_id, user.id)
        if not workspace:
            raise ValidationException(f"Workspace for conversation '{conversation_id}' not found")
        ensure_conversation_readable(workspace, user)
        return self._workspace_response(workspace)

    def get_or_create_workspace_for_conversation(self, conversation_id: str, user: User) -> AgentWorkspace:
        candidate = AgentWorkspace(conversation_id=conversation_id, user_id=user.id)
        ensure_conversation_readable(candidate, user)
        workspace = self._get_or_create_workspace(conversation_id, user)
        return self.get_workspace(workspace.id, user)

    def register_generated_files(
        self,
        conversation_id: str,
        generated_file_urls: list[str],
        user: User,
        request_file_urls: list[str] | None = None,
    ) -> list[WorkspaceFileItemResponse]:
        if not conversation_id or not generated_file_urls:
            return []

        workspace = self._get_or_create_workspace(conversation_id, user)
        existing_files = self.repository.list_files(workspace.id)
        known_blob_keys = {key for workspace_file in existing_files for key in self._known_blob_keys(workspace_file)}
        request_blob_keys = self._extract_blob_keys(request_file_urls or [])
        conversation_blob_keys = {
            self._blob_identity_key(virtual_file.blob_owner, virtual_file.blob_name, virtual_file.mime_type)
            for virtual_file in self._get_conversation_uploaded_files(conversation_id)
        }

        registered_files: list[WorkspaceFileItemResponse] = []
        for generated_file_url in generated_file_urls:
            file_object = self._decode_workspace_file_url(generated_file_url)
            workspace_path = self._generated_file_path(file_object) if file_object else None
            if (
                file_object is None
                or workspace_path is None
                or not self._user_can_open(file_object, generated_file_url, user)
            ):
                continue

            blob_key = self._blob_identity_key(file_object.owner, file_object.name, file_object.mime_type)
            if blob_key in request_blob_keys or blob_key in conversation_blob_keys or blob_key in known_blob_keys:
                continue
            if self._skip_reserved(workspace_path) or self._skip_artifact(workspace_path):
                continue

            workspace_file = self._upsert_workspace_file_reference(workspace.id, workspace_path, file_object)
            registered_files.append(WorkspaceFileItemResponse.from_model(workspace_file))
            known_blob_keys.add(blob_key)

        return registered_files

    def _generated_file_path(self, file_object: FileObject) -> str | None:
        """The workspace path for a file the model's reply refers to, or None when it must not be registered."""
        if not self._is_registrable_blob_ref(file_object):
            logger.warning("Skipping unsafe file reference while registering generated files")
            return None
        try:
            return self._normalize_path(file_object.path or file_object.name)
        except ValidationException as exc:
            logger.warning(f"Skipping generated file with an invalid workspace name: {exc}")
            return None

    def list_workspaces(self, user: User) -> list[AgentWorkspaceResponse]:
        return [self._workspace_response(workspace) for workspace in self.repository.list_for_user(user.id)]

    def list_files(
        self,
        workspace_id: str,
        user: User,
        glob: str | None = None,
    ) -> list[WorkspaceFileItemResponse]:
        self._validate_glob(glob)
        workspace = self.get_workspace(workspace_id, user)
        db_files = self.repository.list_files(workspace.id)
        uploads = self._get_conversation_uploaded_files(workspace.conversation_id)
        # A row is a chat upload when it points at a blob the conversation's own uploads name; files the assistant
        # generated and skill files are registered under their own blob owners.
        upload_keys = {self._blob_identity_key(f.blob_owner, f.blob_name, f.mime_type) for f in uploads}

        existing_paths: set[str] = set()
        filtered_files = []
        for workspace_file in db_files:
            existing_paths.add(workspace_file.path)
            if not self._path_matches_glob(workspace_file.path, glob):
                continue
            row_key = self._blob_identity_key(
                workspace_file.blob_owner, workspace_file.blob_name, workspace_file.mime_type
            )
            filtered_files.append(
                WorkspaceFileItemResponse.from_model(workspace_file, uploaded_to_chat=row_key in upload_keys)
            )

        # Unlike the keys above, the virtual entries skip an upload whose workspace row was deleted (AC8a).
        for virtual_file in self._listed_uploads(workspace):
            if virtual_file.path in existing_paths:
                continue
            if not self._path_matches_glob(virtual_file.path, glob):
                continue
            filtered_files.append(WorkspaceFileItemResponse.from_model(virtual_file, uploaded_to_chat=True))

        return filtered_files

    def upsert_text_file(
        self, workspace_id: str, file_path: str, content: str, user: User
    ) -> WorkspaceFileItemResponse:
        self._refuse_artifact(file_path)
        workspace = self.get_workspace(workspace_id, user)
        self._refuse_if_read_only(workspace.id, file_path)
        saved_file = self._upsert_workspace_file_content(workspace.id, file_path, content)
        return WorkspaceFileItemResponse.from_model(saved_file)

    def get_file_content(self, workspace_id: str, file_path: str, user: User) -> WorkspaceFileContent:
        workspace = self.get_workspace(workspace_id, user)
        workspace_file = self._get_workspace_file_or_raise(workspace, file_path)
        self._refuse_if_refused(workspace_file)
        file_object = self.file_repository.read_file(
            file_name=workspace_file.blob_name,
            owner=workspace_file.blob_owner,
            mime_type=workspace_file.mime_type,
        )
        is_binary = self._is_binary_workspace_content(workspace_file.mime_type, file_object.content)
        checksum = workspace_file.checksum
        size = workspace_file.size
        raw_content: Any = file_object.content

        if not checksum and raw_content is not None:
            raw = raw_content if isinstance(raw_content, bytes) else str(raw_content).encode("utf-8")
            checksum = hashlib.sha256(raw).hexdigest()
            size = len(raw)

        # Normalize content type for callers:
        # - text: always `str`
        # - binary: always `bytes`
        if is_binary:
            if raw_content is None:
                normalized_content: bytes = b""
            elif isinstance(raw_content, bytes):
                normalized_content = raw_content
            else:
                normalized_content = str(raw_content).encode("utf-8", errors="replace")
        else:
            if raw_content is None:
                normalized_content = ""
            elif isinstance(raw_content, bytes):
                normalized_content = self._to_text_content(raw_content)
            else:
                normalized_content = str(raw_content)

        return WorkspaceFileContent(
            path=workspace_file.path,
            mime_type=workspace_file.mime_type,
            checksum=checksum,
            size=size,
            version=workspace_file.version,
            is_binary=is_binary,
            content=normalized_content,
        )

    def _is_binary_workspace_content(self, mime_type: str | None, content: object) -> bool:
        """Return True when content should be treated as binary for the REST API.

        Rules:
        - Respect explicit text-like mime types.
        - For missing/unknown/generic mime types (e.g. application/octet-stream),
          attempt UTF-8 decode. If bytes decode cleanly and contain no NUL bytes,
          treat as text.
        """
        normalized_mime = (mime_type or "").strip()
        if normalized_mime and self._is_text_mime_type(normalized_mime):
            return False

        if content is None:
            # Unknown: default to binary so callers won't assume UTF-8.
            return True

        if isinstance(content, str):
            # Repository already returned text.
            return False

        if isinstance(content, bytes):
            try:
                decoded = content.decode("utf-8")
            except Exception:
                return True
            # Guard against obvious binary blobs that happen to be UTF-8 decodable.
            return "\x00" in decoded

        return True

    def download_file(self, workspace_id: str, file_path: str, user: User):
        workspace = self.get_workspace(workspace_id, user)
        workspace_file = self._get_workspace_file_or_raise(workspace, file_path)
        self._refuse_if_refused(workspace_file)
        return self.file_repository.read_file(
            file_name=workspace_file.blob_name,
            owner=workspace_file.blob_owner,
            mime_type=workspace_file.mime_type,
        )

    def panel_upsert_text_file(
        self, workspace_id: str, file_path: str, content: str, user: User
    ) -> WorkspaceFileItemResponse:
        """A panel upload. Refused on a sandbox runtime that takes no files (AC18) before anything is written. An upload
        is not an edit (AC8b): it writes the row, and in a sandbox-backed workspace the row waits as pending_put for
        the next message (AC5, the sandbox is not woken here)."""
        self._refuse_artifact(file_path)
        workspace = self.get_workspace(workspace_id, user)
        self._refuse_panel_write_if_unsupported(workspace)
        return self._panel_write(workspace, file_path, content)

    def panel_upload_file(
        self, workspace_id: str, file_path: str, data: bytes, user: User
    ) -> WorkspaceFileItemResponse:
        """A binary panel upload (EPMCDME-18557, decision 1). The old-runtime refusal comes first, then the size limit
        ``FILES_STORAGE_MAX_UPLOAD_SIZE`` (a 422 ``size_limit`` refusal); both are checked before anything is written.
        The write itself is the panel upload path: a sandbox-backed workspace stages a ``pending_put`` row and the
        sandbox is not woken."""
        self._refuse_artifact(file_path)
        workspace = self.get_workspace(workspace_id, user)
        self._refuse_panel_write_if_unsupported(workspace)
        normalized_path = self._normalize_write_path(file_path)
        limit = config.FILES_STORAGE_MAX_UPLOAD_SIZE
        if len(data) > limit:
            raise WorkspaceFileRefused(
                f"File '{normalized_path}' is over the {limit}-byte upload limit",
                {"reason": "size_limit", "limit_bytes": limit, "file_path": normalized_path},
            )
        return self._panel_write(workspace, normalized_path, data)

    @staticmethod
    def _refuse_panel_write_if_unsupported(workspace: AgentWorkspace) -> None:
        if feature.codeminions_enabled_fresh():
            refuse_panel_file_write_if_unsupported(workspace.conversation_id)

    def _panel_write(
        self, workspace: AgentWorkspace, file_path: str, content: str | bytes
    ) -> WorkspaceFileItemResponse:
        """The write of a panel upload or text PUT, once it is allowed: staged beside a live file in a sandbox-backed
        workspace, else written as a chat row."""
        if self._sandbox_writes(workspace.id):
            # An upload is not an edit (AC8b, AC7): beside a live file of the path it is staged as its own pending row;
            # the free name is chosen at delivery, and the live file is left as it is.
            staged_file = self._stage_sandbox_upload(workspace.id, file_path, content)
            return WorkspaceFileItemResponse.from_model(staged_file)
        self._refuse_if_read_only(
            workspace.id, file_path
        )  # an overwrite is an edit; a new or recreated path is an upload
        saved_file = self._upsert_workspace_file_content(workspace.id, file_path, content)
        return WorkspaceFileItemResponse.from_model(saved_file)

    @staticmethod
    def _refuse_if_refused(workspace_file: AgentWorkspaceFile) -> None:
        """A ``refused`` sync row has no content in the workspace: a read is refused with its reason (decision 3)."""
        if workspace_file.sync_state != SYNC_REFUSED:
            return
        limit = fc.LIMITS.sync_max_bytes
        raise WorkspaceFileRefused(
            f"File '{workspace_file.path}' is over the {limit}-byte sync limit; its content is not in the workspace",
            {
                "reason": workspace_file.sync_reason or SYNC_LIMIT_REASON,
                "limit_bytes": limit,
                "file_path": workspace_file.path,
            },
        )

    def _stage_sandbox_upload(self, workspace_id: str, file_path: str, content: str | bytes) -> AgentWorkspaceFile:
        """Stage a panel upload of a sandbox-backed workspace as a new pending_put row. The blob takes the path's own
        name when no live file keeps it, else a unique name, so the live file's blob is never overwritten."""
        normalized_path = self._normalize_write_path(file_path)
        binary_content = content.encode("utf-8") if isinstance(content, str) else content
        mime_type = self._guess_mime_type(normalized_path)
        blob_owner = self._get_blob_owner(workspace_id)
        blob_name = self._withdraw_unsent_uploads(workspace_id, normalized_path)
        self.file_repository.write_file(name=blob_name, mime_type=mime_type, owner=blob_owner, content=content)
        checksum = hashlib.sha256(binary_content).hexdigest()
        # The row at a path is unique, a deleted one included: an upload over a tombstone revives it as a pending put.
        staged = self.repository.get_file(workspace_id, normalized_path, include_deleted=True)
        if staged is not None and staged.deleted_at is not None:
            self._keep_tombstone_identity(staged)
            staged.blob_owner = blob_owner
            staged.blob_name = blob_name
            staged.mime_type = mime_type
            staged.checksum = checksum
            staged.size = len(binary_content)
            staged.version += 1
            staged.deleted_at = None
            staged.reference_path = None
            staged.sync_state = PENDING_PUT
            staged.sync_reason = None
            staged.file_id = None
            staged.confirmed_sha256 = None
            staged.delivered_path = None
            staged.source = SOURCE_CHAT
        else:
            staged = AgentWorkspaceFile(
                workspace_id=workspace_id,
                path=normalized_path,
                blob_owner=blob_owner,
                blob_name=blob_name,
                mime_type=mime_type,
                checksum=checksum,
                size=len(binary_content),
                sync_state=PENDING_PUT,
            )
        return self.repository.save_file(staged)

    def _withdraw_unsent_uploads(self, workspace_id: str, normalized_path: str) -> str:
        """Withdraw the pending uploads of a path that no delivery has named yet: a new upload replaces them, so the
        same file is not delivered twice. Returns the blob name for the new upload (live rows keep their blobs)."""
        kept_live_file = False
        for row in self.repository.list_files(workspace_id):
            if row.path != normalized_path:
                continue
            if row.sync_state == PENDING_PUT and row.file_id is None:
                try:
                    self.repository.cancel_pending_put(row.id, row.version)
                except WorkspaceSyncConflict as exc:
                    raise ValidationException(f"File '{normalized_path}' is busy; try again") from exc
                continue
            kept_live_file = True
        return f"staged/{uuid4()}/{normalized_path}" if kept_live_file else normalized_path

    def panel_delete_file(self, workspace_id: str, file_path: str, user: User) -> WorkspaceDeleteFileResponse:
        """A panel delete. The user cannot delete a file of a sandbox-backed workspace: the minion's files are the
        sandbox's, and a file leaves the panel only when the minion deletes it there (scope decision, AC8b). Refused
        with a 422 ``delete_not_allowed``. A workspace without a sandbox (an assistant chat, or CodeMinions off) deletes
        locally, as before."""
        self._refuse_artifact(file_path)
        workspace = self.get_workspace(workspace_id, user)
        if self._sandbox_writes(workspace.id):
            raise WorkspaceFileRefused(
                "Files of a minion chat cannot be deleted here; the minion removes them in its sandbox",
                {"reason": "unsupported", "refusal": "delete_not_allowed", "file_path": file_path},
            )
        return self.delete_file(workspace_id, file_path, user)

    def _sandbox_writes(self, workspace_id: str) -> bool:
        """Whether the workspace's panel writes go through the sandbox: a sandbox-backed workspace while CodeMinions is
        on. With the feature off the minion's files are kept as local records, as the rest of the chat's."""
        return feature.codeminions_enabled_fresh() and self._is_sandbox_backed(workspace_id)

    def _is_sandbox_backed(self, workspace_id: str) -> bool:
        """A workspace whose conversation has a CodeMinion session: its files reach the sandbox through delivery."""
        workspace = self.repository.get_by_id(workspace_id)
        if workspace is None or not workspace.conversation_id:
            return False
        return bool(CodeMinionsSessionRepository().list(conversation_id=workspace.conversation_id))

    def queue_local_files_for_sandbox(self, conversation_id: str, user_id: str) -> int:
        """Queue the files that sit in the chat's workspace but were never in a sandbox (a panel upload made before the
        first message of a minion chat) as pending puts, so the first delivery sends them. Returns how many."""
        workspace = self.repository.get_by_conversation_for_user(conversation_id, user_id)
        if workspace is None:
            return 0
        queued = 0
        for row in self.repository.list_files(workspace.id):
            if (
                row.sync_state == "synced"
                and row.source == SOURCE_CHAT
                and row.confirmed_sha256 is None
                and row.reference_path is None
                and not is_artifact_path(row.path)
            ):
                try:
                    self.repository.mark_pending_put(row.id, row.version)
                    queued += 1
                except WorkspaceSyncConflict:
                    logger.info(f"Workspace file {row.path!r} changed meanwhile; it is queued with the next message")
        return queued

    def _queue_put_for_sandbox(self, saved_file: AgentWorkspaceFile) -> AgentWorkspaceFile:
        """The row written by a panel upload waits as pending_put; the caller's copy follows the transition."""
        try:
            self.repository.mark_pending_put(saved_file.id, saved_file.version)
        except WorkspaceSyncConflict as exc:
            raise ValidationException(f"File '{saved_file.path}' is busy; try again") from exc
        saved_file.sync_state = PENDING_PUT
        saved_file.version += 1
        return saved_file

    def stored_document_matcher(self, workspace_id: str) -> Callable[[str], bool]:
        """Predicate telling whether a path of the workspace is a stored document (one query for any number of paths).

        Decided by the persisted identity record, so ordinary files, also under ``attachments/``, are not matched.
        """
        keys = {owner.source_id for owner in self.repository.list_folder_owners(STORED_FILE_SOURCE_KIND, workspace_id)}
        return lambda path: stored_file_key(path) in keys

    def is_stored_document(self, workspace_id: str, file_path: str) -> bool:
        return self.stored_document_matcher(workspace_id)(file_path)

    def download_raw_bytes(self, workspace_id: str, file_path: str, user: User) -> bytes:
        """The stored bytes of a file exactly as written, never decoded or newline-normalized by the storage backend."""
        workspace = self.get_workspace(workspace_id, user)
        workspace_file = self._get_workspace_file_or_raise(workspace, file_path)
        self._refuse_if_refused(workspace_file)
        return read_raw_bytes(self.file_repository, workspace_file.blob_name, workspace_file.blob_owner)

    def edit_file(
        self,
        workspace_id: str,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool,
        user: User,
    ) -> WorkspaceEditFileResponse:
        self._refuse_artifact(file_path)
        file_content = self.get_file_content(workspace_id, file_path, user)
        if file_content.is_binary:
            return WorkspaceEditFileResponse(
                message=f"Cannot edit binary file '{file_content.path}'",
                updated=False,
                occurrences_replaced=0,
            )

        occurrences = file_content.content.count(old_string) if file_content.content else 0
        if occurrences == 0:
            return WorkspaceEditFileResponse(
                message=f"old_string was not found in '{file_content.path}'",
                updated=False,
                occurrences_replaced=0,
            )

        if occurrences > 1 and not replace_all:
            return WorkspaceEditFileResponse(message=MULTIPLE_OLD_STRING_ERROR, updated=False, occurrences_replaced=0)

        updated_content = (
            file_content.content.replace(old_string, new_string)
            if replace_all
            else file_content.content.replace(old_string, new_string, 1)
        )
        file_item = self.upsert_text_file(workspace_id, file_path, updated_content, user)
        occurrences_replaced = occurrences if replace_all else 1
        return WorkspaceEditFileResponse(
            message=f"Updated '{file_item.path}' successfully",
            updated=True,
            occurrences_replaced=occurrences_replaced,
        )

    def delete_file(self, workspace_id: str, file_path: str, user: User) -> WorkspaceDeleteFileResponse:
        # A delete is allowed on any row, sandbox-source included (the view, download, upload and delete stay allowed).
        self._refuse_artifact(file_path)
        workspace = self.get_workspace(workspace_id, user)
        normalized_path = self._normalize_write_path(file_path)
        row = self.repository.get_file(workspace.id, normalized_path)
        deleted = self.repository.soft_delete_file(workspace.id, normalized_path)
        if not deleted:
            return WorkspaceDeleteFileResponse(message=f"File '{normalized_path}' not found", deleted=False)
        self._retire_stored_identity(workspace.id, normalized_path, row)
        return WorkspaceDeleteFileResponse(message=f"Deleted '{normalized_path}' successfully", deleted=True)

    def _retire_stored_identity(self, workspace_id: str, normalized_path: str, deleted_row) -> None:
        """Ends the retrieved-document identity when the user deletes that document, so its filename can take a
        revision. A same-key file with other bytes is not the document and leaves the identity in place."""
        key = stored_file_key(normalized_path)
        owner = self.repository.get_folder_owner(workspace_id, STORED_FILE_SOURCE_KIND, key)
        if owner is None or deleted_row is None or stored_file_digest(owner.folder) != deleted_row.checksum:
            return
        self.repository.release_folder_owner(workspace_id, STORED_FILE_SOURCE_KIND, key)

    def grep_files(
        self,
        workspace_id: str,
        query: str,
        user: User,
        glob: str | None = None,
    ) -> list[WorkspaceGrepMatchResponse]:
        self._validate_glob(glob)
        workspace = self.get_workspace(workspace_id, user)
        matches: list[WorkspaceGrepMatchResponse] = []

        db_files = self.repository.list_files(workspace.id)
        existing_paths = {workspace_file.path for workspace_file in db_files}
        all_files = db_files + [
            virtual_file for virtual_file in self._listed_uploads(workspace) if virtual_file.path not in existing_paths
        ]

        for workspace_file in all_files:
            if self._path_matches_glob(workspace_file.path, glob) and self._is_text_mime_type(workspace_file.mime_type):
                matches.extend(self._grep_file(workspace_file, query))

        return matches

    def _grep_file(self, workspace_file: AgentWorkspaceFile, query: str) -> list[WorkspaceGrepMatchResponse]:
        """Matching lines of one file; an unreadable blob is skipped, not raised."""
        try:
            file_object = self.file_repository.read_file(
                file_name=workspace_file.blob_name,
                owner=workspace_file.blob_owner,
                mime_type=workspace_file.mime_type,
            )
        except Exception as exc:  # noqa: BLE001 - one unreadable blob must not abort the search
            logger.warning(f"Workspace file '{workspace_file.path}' skipped by grep: unreadable blob: {exc}")
            return []
        content = self._to_text_content(file_object.content)
        return [
            WorkspaceGrepMatchResponse(file_path=workspace_file.path, line_number=line_number, line=line)
            for line_number, line in enumerate(content.splitlines(), start=1)
            if query.lower() in line.lower()
        ]

    def get_workspace_input_files(self, workspace_id: str, user: User) -> WorkspaceInputFiles:
        workspace = self.get_workspace(workspace_id, user)
        input_files: list[FileObject] = []
        warnings: list[str] = []

        for workspace_file in self._workspace_source_files(workspace):
            self._collect_input_file(workspace_file, input_files, warnings)

        return WorkspaceInputFiles(input_files, warnings)

    def _workspace_source_files(
        self, workspace: AgentWorkspace, include_deleted: bool = False
    ) -> list[AgentWorkspaceFile]:
        """The files a workspace lists: its DB rows, then conversation uploads not shadowed by a DB path.

        ``include_deleted`` keeps soft-deleted rows, so a deleted file still shadows a chat upload of the same path.
        """
        db_files = list(self.repository.list_files(workspace.id, include_deleted=include_deleted))
        existing_paths = {workspace_file.path for workspace_file in db_files}
        return db_files + [
            virtual_file for virtual_file in self._listed_uploads(workspace) if virtual_file.path not in existing_paths
        ]

    def build_workspace_archive(self, workspace_id: str, user: User) -> WorkspaceArchive:
        """Zip every workspace file for download-all; see ``codemie.service.workspace_archive``."""
        return build_workspace_archive(self, workspace_id, user)

    def prepare_send(self, user: User, selection: SendSelection) -> PreparedSend:
        """Resolve and check a send's selection from row metadata, reading no file; see ``workspace_send``."""
        return prepare_send(self, user, selection)

    def snapshot_for_send(self, user: User, selection: SendSelection) -> WorkspaceSnapshot:
        """Read a file, folder or root selection once for a hosted-application send; see ``workspace_send``."""
        return snapshot_for_send(self, user, selection)

    def _collect_input_file(
        self, workspace_file: AgentWorkspaceFile, input_files: list[FileObject], warnings: list[str]
    ) -> None:
        """Read one workspace file's blob; a blob that cannot be read is skipped and reported, not raised."""
        try:
            file_object = self.file_repository.read_file(
                file_name=workspace_file.blob_name,
                owner=workspace_file.blob_owner,
                mime_type=workspace_file.mime_type,
            )
        except Exception as exc:  # noqa: BLE001 - storage backends raise different not-found errors
            logger.warning(
                f"Workspace file '{workspace_file.path}' skipped: blob "
                f"'{workspace_file.blob_owner}/{workspace_file.blob_name}' is unreadable: {exc}"
            )
            warnings.append(f"Skipped '{workspace_file.path}': its stored file could not be read.")
            return
        input_files.append(
            FileObject(
                name=workspace_file.path,
                mime_type=workspace_file.mime_type,
                owner=workspace_file.blob_owner,
                path=workspace_file.path,
                content=file_object.content,
            )
        )

    def execute_workspace_script(
        self,
        workspace_id: str,
        script_path: str,
        user: User,
        export_files: list[str] | None = None,
        run_context: ScriptRunContext | None = None,
        tool_calling: ToolCallingSettings | None = None,
        observer: ScriptRunObserver | None = None,
    ) -> ExecuteWorkspaceScriptResponse:
        """Run a workspace script. ``run_context`` says which platform tools the script may call;
        without one (a direct REST run) every ``tool.call`` is answered ``no_context``. ``tool_calling`` is the run's
        tool-calling settings as the caller already read them; without them the settings are read here.

        ``observer`` collects the run's call facts; a caller that wants to read them afterwards passes its own, any
        other run gets one made here. The observer is closed when the run ends, whatever the ending.
        """
        workspace = self.get_workspace(workspace_id, user)
        input_files = self.get_workspace_input_files(workspace_id, user)
        settings = tool_calling if tool_calling is not None else resolve_tool_calling_settings()
        context = run_context or ScriptRunContext.without_context(user)
        run_observer = observer if observer is not None else ScriptRunObserver()
        run_observer.set_attribution(context)
        run_observer.set_response_cap_tokens(self._response_cap_tokens(context, settings))
        sandbox_run = SandboxRunObserver()
        executor: WorkspaceScriptRunner | None = None
        started = time.monotonic()
        try:
            bridge = (
                None
                if settings is None
                else new_job_bridge_options(
                    settings,
                    build_tool_call_handlers(
                        context, max_payload_bytes=settings.max_payload_bytes, observer=run_observer
                    ),
                    on_settled=fan_out(run_observer, ScriptCallMetricsListener(run_observer)),
                )
            )
            from codemie.service.artifact_publisher import ArtifactPublisherService  # imports this module

            executor = WorkspaceScriptRunner(
                file_repository=self.file_repository,
                user_id=user.id,
                input_files=input_files.files,
                conversation_id=workspace.conversation_id,
                bridge=bridge,
                sandbox_run=sandbox_run,
                artifact_publisher=ArtifactPublisherService(self.file_repository, self),
                # A script run has no chat turn of its own: each run publishes into its own artifacts folder.
                publish_context=PublishContext.for_turn(user.id, workspace.conversation_id, None),
            )
            output = executor.execute_script(script_path=script_path, export_files=export_files)
            synced_files = self._sync_execution_files(workspace.id, executor.last_execution_files)
        except BaseException as error:  # a cancelled run is an ended run too: its outcome must match run_ok
            sandbox_run.fail(error)
            raise
        finally:
            snapshot = run_observer.close()
            # A run that failed before its runner was built is a run too (mode unknown): counting it keeps the runs
            # counter equal to the number of scripts started.
            report_sandbox_run(
                SandboxRunReport(
                    tool_name=EXECUTE_WORKSPACE_SCRIPT_TOOL.name,
                    sandbox_mode=executor.config.sandbox_mode.value if executor is not None else "unknown",
                    sandbox_run=sandbox_run,
                    elapsed_seconds=time.monotonic() - started,
                    metadata=context.to_metadata(),
                    user_id=context.user_id,
                    calls=snapshot,
                )
            )
        return ExecuteWorkspaceScriptResponse(
            message="Workspace script executed successfully",
            output=output,
            workspace_files=synced_files,
            warnings=input_files.warnings,
        )

    @staticmethod
    def _response_cap_tokens(context: ScriptRunContext, settings: ToolCallingSettings | None) -> int | None:
        """The most one inner call may add to the savings estimate: what a direct call of the tool would have shown
        the model, the assistant's output limit in tokens when known, else the bridge's payload bound in tokens."""
        limit = context.tools_tokens_size_limit
        if limit:
            return limit
        return settings.max_payload_bytes // 4 if settings is not None else None

    def _sync_execution_files(
        self, workspace_id: str, execution_files: list[FileObject]
    ) -> list[WorkspaceFileItemResponse]:
        synced_files: list[WorkspaceFileItemResponse] = []
        is_stored_document = self.stored_document_matcher(workspace_id)

        for execution_file in execution_files:
            try:
                normalized_name = self._normalize_path(execution_file.name)
                if self._skip_reserved(normalized_name) or self._skip_artifact(normalized_name):
                    continue
            except ValidationException as exc:
                logger.warning(f"Skipping execution file with an invalid workspace name: {exc}")
                continue
            if is_stored_document(normalized_name):
                logger.warning("Skipping execution file that would replace a retrieved document")
                continue
            saved_file = self._upsert_workspace_file_content(
                workspace_id, execution_file.name, execution_file.content or b""
            )
            synced_files.append(WorkspaceFileItemResponse.from_model(saved_file))

        return synced_files

    def _upsert_workspace_file_content(
        self, workspace_id: str, file_path: str, content: str | bytes, mime_type: str | None = None
    ) -> AgentWorkspaceFile:
        normalized_path = self._normalize_write_path(file_path)
        binary_content = content.encode("utf-8") if isinstance(content, str) else content
        checksum = hashlib.sha256(binary_content).hexdigest()
        self._refuse_stored_document_rewrite(workspace_id, normalized_path, checksum)
        mime_type = mime_type or self._guess_mime_type(normalized_path)
        blob_owner = self._get_blob_owner(workspace_id)

        self.file_repository.write_file(
            name=normalized_path,
            mime_type=mime_type,
            owner=blob_owner,
            content=content,
        )

        # The row at a path is unique, a deleted one included: an upload over a tombstone revives it, and the
        # tombstone's blob identity is kept as its origin, so history still cannot re-create what was deleted (AC8a).
        workspace_file = self.repository.get_file(workspace_id, normalized_path, include_deleted=True)
        if workspace_file:
            self._keep_tombstone_identity(workspace_file)
            workspace_file.blob_owner = blob_owner
            workspace_file.blob_name = normalized_path
            workspace_file.mime_type = mime_type
            workspace_file.checksum = checksum
            workspace_file.size = len(binary_content)
            workspace_file.version += 1
            workspace_file.deleted_at = None
            workspace_file.reference_path = None  # a written file is its own record, never a card's reference
            workspace_file.source = SOURCE_CHAT  # a local upload over a tombstone makes the row the chat's own
            if workspace_file.sync_state == SYNC_REFUSED:  # the refusal was about the old bytes, not these
                workspace_file.sync_state = "synced"
                workspace_file.sync_reason = None
        else:
            workspace_file = AgentWorkspaceFile(
                workspace_id=workspace_id,
                path=normalized_path,
                blob_owner=blob_owner,
                blob_name=normalized_path,
                mime_type=mime_type,
                checksum=checksum,
                size=len(binary_content),
            )

        return self.repository.save_file(workspace_file)

    def _upsert_workspace_file_reference(
        self, workspace_id: str, file_path: str, file_object: FileObject, *, stage: bool = False
    ) -> AgentWorkspaceFile:
        """A row pointing at an upload's blob. ``stage`` always adds a new row (a sandbox-backed upload beside a live
        file of its path, AC7); otherwise a live row of the path is updated and a deleted one is never revived
        (AC8a)."""
        if not self._is_registrable_blob_ref(file_object):
            raise ValidationException(f"File '{file_object.name}' cannot be referenced from a workspace")
        # Keep uploaded chat files in their original storage location and persist only
        # workspace metadata that points to that blob.
        normalized_path = self._normalize_write_path(file_path)
        try:
            repository_file = self.file_repository.read_file(
                file_name=file_object.name,
                owner=file_object.owner,
                mime_type=file_object.mime_type,
            )
        except FileNotFoundError:
            repository_file = None

        raw_content = repository_file.content if repository_file and repository_file.content is not None else b""
        binary_content = raw_content if isinstance(raw_content, bytes) else raw_content.encode("utf-8")
        checksum = hashlib.sha256(binary_content).hexdigest()
        size = len(binary_content)

        if size == 0:
            size = getattr(file_object, "size", 0) or 0

        # A deleted row at the path is revived (the key is unique), keeping the identity it stood for (AC8a).
        workspace_file = (
            None if stage else self.repository.get_file(workspace_id, normalized_path, include_deleted=True)
        )
        if workspace_file:
            self._keep_tombstone_identity(workspace_file)
            workspace_file.blob_owner = file_object.owner
            workspace_file.blob_name = file_object.name
            workspace_file.mime_type = file_object.mime_type
            workspace_file.checksum = checksum
            workspace_file.size = size
            workspace_file.version += 1
            workspace_file.deleted_at = None
        else:
            workspace_file = AgentWorkspaceFile(
                workspace_id=workspace_id,
                path=normalized_path,
                blob_owner=file_object.owner,
                blob_name=file_object.name,
                mime_type=file_object.mime_type,
                checksum=checksum,
                size=size,
            )

        try:
            return self.repository.save_file(workspace_file)
        except IntegrityError:
            # A concurrent sync (e.g. parallel subagent builds) inserted this path first.
            existing = self.repository.get_file(workspace_id, normalized_path, include_deleted=True)
            if existing is None:
                raise
            return existing

    def _get_workspace_file_or_raise(self, workspace: AgentWorkspace, file_path: str) -> AgentWorkspaceFile:
        normalized_path = self._normalize_path(file_path)
        workspace_file = self.repository.get_file(workspace.id, normalized_path)
        if workspace_file:
            return workspace_file
        for virtual_file in self._listed_uploads(workspace):
            if virtual_file.path == normalized_path:
                return virtual_file
        raise ValidationException(f"File '{normalized_path}' not found")

    def _listed_uploads(self, workspace: AgentWorkspace) -> list[AgentWorkspaceFile]:
        """The chat uploads a workspace lists beside its rows. A sandbox-backed workspace does not list again an upload
        whose row was deleted, so a file the minion removed stays removed (AC8a); other chats list every upload."""
        if self._sandbox_writes(workspace.id):
            return self._get_conversation_uploaded_files(workspace.conversation_id, workspace.id)
        return self._get_conversation_uploaded_files(workspace.conversation_id)

    def _get_conversation_uploaded_files(
        self, conversation_id: str, workspace_id: str | None = None
    ) -> list[AgentWorkspaceFile]:
        """Return virtual AgentWorkspaceFile entries for files uploaded in the conversation.

        These records are not persisted — blob_owner/blob_name point to the original
        upload blobs so reads are served directly from there without copying content.
        Workspace-native files (from the DB) always shadow these when paths collide.
        With ``workspace_id``, an upload whose workspace row was soft-deleted is not listed again (AC8a).
        """
        deleted_keys = self._deleted_blob_keys(workspace_id) if workspace_id else set()
        seen_paths: set[str] = set()
        virtual_files: list[AgentWorkspaceFile] = []

        for encoded_url in self._get_conversation_uploaded_file_urls(conversation_id):
            try:
                file_obj = FileObject.from_encoded_url(encoded_url)
            except Exception:
                continue
            # Hiding, not registration: source blobs and unsafe refs never become virtual workspace files.
            visible = is_safe_blob_ref(file_obj) and not is_source_owned_blob_ref(file_obj)
            path = self._try_normalize_uploaded_file_path(file_obj) if visible else None
            if path is None or path in seen_paths or self._skip_reserved(path):
                continue
            if self._blob_identity_key(file_obj.owner, file_obj.name, file_obj.mime_type) in deleted_keys:
                continue
            seen_paths.add(path)
            virtual_files.append(
                AgentWorkspaceFile(
                    workspace_id="",
                    path=path,
                    blob_owner=file_obj.owner,
                    blob_name=file_obj.name,
                    mime_type=file_obj.mime_type,
                    checksum="",
                    size=0,
                    version=0,
                )
            )

        return virtual_files

    def _deleted_blob_keys(self, workspace_id: str) -> set[tuple[str, str, str]]:
        """Blob identities of the workspace's soft-deleted rows (unfiltered lookup, AC8a). A delivered attachment's row
        stands for the upload too, so a deleted one is not listed again from the message."""
        return {
            key
            for row in self.repository.list_files(workspace_id, include_deleted=True)
            if row.deleted_at is not None
            for key in self._known_blob_keys(row)
        }

    @classmethod
    def _known_blob_keys(cls, row: AgentWorkspaceFile) -> set[tuple[str, str, str]]:
        """The blob identities a row stands for: its own blob and, once it was delivered as a workspace copy (D23), the
        uploader's blob it came from (AC8a)."""
        keys = {cls._blob_identity_key(row.blob_owner, row.blob_name, row.mime_type)}
        if row.origin_blob_owner is not None or row.origin_blob_name is not None:
            keys.add(
                cls._blob_identity_key(
                    row.origin_blob_owner or row.blob_owner, row.origin_blob_name or row.blob_name, row.mime_type
                )
            )
        return keys

    @staticmethod
    def _keep_tombstone_identity(row: AgentWorkspaceFile) -> None:
        """Before a tombstone is revived by an upload at its path, its blob identity becomes the row's origin, so the
        history listing still suppresses the upload it stood for (AC8a). A row that already has an origin keeps it."""
        if row.deleted_at is None or row.origin_blob_owner is not None or row.origin_blob_name is not None:
            return
        row.origin_blob_owner = row.blob_owner
        row.origin_blob_name = row.blob_name

    @staticmethod
    def _get_conversation_uploaded_file_urls(conversation_id: str) -> list[str]:
        from codemie.rest_api.models.conversation import Conversation

        conversation = Conversation.find_by_id(conversation_id)
        if not conversation:
            return []

        file_urls: list[str] = []
        for message in conversation.history or []:
            if message.role == ChatRole.USER:  # an assistant message's file_names are files it published
                file_urls.extend(message.file_names or [])
        return file_urls

    def _get_or_create_workspace(self, conversation_id: str, user: User | UserEntity) -> AgentWorkspace:
        user_id = self._user_id(user)
        workspace = self.repository.get_by_conversation_for_user(conversation_id, user_id)
        if workspace:
            return workspace

        self.create_workspace(CreateAgentWorkspaceRequest(conversation_id=conversation_id), user)
        workspace = self.repository.get_by_conversation_for_user(conversation_id, user_id)
        if not workspace:
            raise ValidationException(f"Workspace for conversation '{conversation_id}' not found")
        return workspace

    @staticmethod
    def _user_id(user: User | UserEntity) -> str:
        return user.user_id if isinstance(user, UserEntity) else user.id

    @staticmethod
    def _normalize_file_url(file_url: str) -> str:
        if not file_url:
            return ""
        return file_url[len(SANDBOX_FILE_PREFIX) :] if file_url.startswith(SANDBOX_FILE_PREFIX) else file_url

    @classmethod
    def _decode_workspace_file_url(cls, file_url: str) -> FileObject | None:
        normalized_url = cls._normalize_file_url(file_url)
        if not normalized_url:
            return None
        try:
            return FileObject.from_encoded_url(normalized_url)
        except Exception:
            return None

    @classmethod
    def _extract_blob_keys(cls, file_urls: list[str]) -> set[tuple[str, str, str]]:
        blob_keys: set[tuple[str, str, str]] = set()
        for file_url in file_urls:
            file_object = cls._decode_workspace_file_url(file_url)
            if not file_object:
                continue
            blob_keys.add(cls._blob_identity_key(file_object.owner, file_object.name, file_object.mime_type))
        return blob_keys

    @staticmethod
    def _blob_identity_key(owner: str, name: str, mime_type: str) -> tuple[str, str, str]:
        return owner, name, mime_type

    @classmethod
    def _normalize_uploaded_file_path(cls, file_object: FileObject) -> str:
        # Upload names are our own basename derivation, so edge whitespace is trimmed here rather than refused.
        return cls._normalize_path(PurePosixPath(file_object.name).name.strip())

    @classmethod
    def _try_normalize_uploaded_file_path(cls, file_object: FileObject) -> str | None:
        """Batch paths skip an upload whose name is not a valid workspace path instead of failing the whole batch."""
        try:
            return cls._normalize_uploaded_file_path(file_object)
        except ValidationException as exc:
            logger.warning(f"Skipping uploaded file with an invalid workspace name: {exc}")
            return None

    @classmethod
    def _normalize_write_path(cls, file_path: str) -> str:
        """Normalize a path a file is about to be written or deleted; the script runtime's own paths are refused."""
        normalized = cls._normalize_path(file_path)
        if is_reserved_workspace_path(normalized):
            raise ValidationException(f"file_path is reserved: {normalized!r} is used by the script runtime")
        return normalized

    def _refuse_if_read_only(self, workspace_id: str, file_path: str) -> None:
        """Refuse an edit of a live file: a row its source does not allow, and any live file of a sandbox-backed
        workspace (AC8b, CR-002). A deleted path has no live row, so recreating it is an upload (CR-005)."""
        row = self.repository.get_file(workspace_id, self._normalize_write_path(file_path))
        if row is None:
            return
        if source_for(row).can_write(row) and not self._sandbox_writes(workspace_id):
            return
        raise ValidationException(f"file_path is read-only in this workspace: {row.path!r}")

    def _refuse_stored_document_rewrite(self, workspace_id: str, normalized_path: str, checksum: str) -> None:
        """A path of a retrieved document accepts only the bytes it was retrieved with. Refused before the blob is
        written, so the copy stays verifiable and a revision has to be saved under another name."""
        key = stored_file_key(normalized_path)
        owner = self.repository.get_folder_owner(workspace_id, STORED_FILE_SOURCE_KIND, key)
        if owner is None or stored_file_digest(owner.folder) == checksum:
            return
        raise ValidationException(
            f"file_path is a retrieved document and cannot be replaced: {normalized_path!r}. "
            "Save the revision under a different name."
        )

    @classmethod
    def _refuse_artifact(cls, file_path: str) -> None:
        if is_artifact_path(cls._normalize_path(file_path)):
            raise ValidationException("file_path is a published artifact and cannot be changed")

    @staticmethod
    def _skip_artifact(normalized_path: str) -> bool:
        """Script output never overwrites a published artifact."""
        if is_artifact_path(normalized_path):
            logger.warning(f"Skipping published artifact path {normalized_path!r}")
            return True
        return False

    @staticmethod
    def _skip_reserved(normalized_path: str) -> bool:
        """Batch writes drop a reserved file instead of failing the whole batch."""
        if is_reserved_workspace_path(normalized_path):
            logger.warning(f"Skipping reserved workspace path {normalized_path!r}")
            return True
        return False

    @staticmethod
    def _normalize_path(file_path: str) -> str:
        try:
            return validate_relative_path(file_path, MAX_WORKSPACE_PATH_LENGTH)
        except ValueError as exc:
            raise ValidationException(f"file_path is invalid: {exc}") from exc

    @staticmethod
    def _guess_mime_type(file_path: str) -> str:
        guessed_mime_type, _ = mimetypes.guess_type(file_path)
        return guessed_mime_type or "text/plain"

    @staticmethod
    def _is_text_mime_type(mime_type: str) -> bool:
        text_like_mime_types = {
            "application/json",
            "application/javascript",
            "application/x-python-code",
            "application/x-sh",
            "application/x-yaml",
            "application/xml",
        }
        return mime_type.startswith("text/") or mime_type in text_like_mime_types

    @staticmethod
    @functools.lru_cache(maxsize=1024)
    def _split_glob_segments(glob: str) -> tuple[str, ...]:
        """Split a glob into path segments.

        We intentionally avoid compiling regexes from user-controlled patterns.
        Regex-based glob matching can be vulnerable to catastrophic backtracking
        when exercised against long non-matching strings.
        """
        normalized = glob.replace("\\", "/")
        return tuple(normalized.split("/"))

    @staticmethod
    @functools.lru_cache(maxsize=4096)
    def _match_segment(text: str, pattern: str) -> bool:
        """Match a single path segment against a glob segment (* and ?)."""
        if "*" not in pattern and "?" not in pattern:
            return text == pattern

        ti = 0
        pi = 0
        last_star_pi = -1
        last_star_ti = 0

        while ti < len(text):
            if pi < len(pattern) and (pattern[pi] == "?" or pattern[pi] == text[ti]):
                ti += 1
                pi += 1
                continue

            if pi < len(pattern) and pattern[pi] == "*":
                last_star_pi = pi
                pi += 1
                last_star_ti = ti
                continue

            if last_star_pi != -1:
                # Backtrack to the last '*' (linear within a segment).
                last_star_ti += 1
                ti = last_star_ti
                pi = last_star_pi + 1
                continue

            return False

        while pi < len(pattern) and pattern[pi] == "*":
            pi += 1

        return pi == len(pattern)

    @staticmethod
    def _match_path_segments(path_segments: tuple[str, ...], glob_segments: tuple[str, ...]) -> bool:
        """Match normalized path segments against glob segments.

        Semantics:
        - `*` and `?` match within a single segment (never cross '/').
        - `**` matches zero or more segments.
        - Pattern must match the whole path (left-anchored).
        """

        @functools.lru_cache(maxsize=None)
        def _match(pi: int, gi: int) -> bool:
            if gi >= len(glob_segments):
                return pi >= len(path_segments)

            glob_seg = glob_segments[gi]
            if glob_seg == "**":
                return _match(pi, gi + 1) or (pi < len(path_segments) and _match(pi + 1, gi))

            if pi >= len(path_segments):
                return False

            if not AgentWorkspaceService._match_segment(path_segments[pi], glob_seg):
                return False

            return _match(pi + 1, gi + 1)

        return _match(0, 0)

    @staticmethod
    def _path_matches_glob(file_path: str, glob: str | None) -> bool:
        if glob is None:
            return True
        # Bound the amount of work performed per file. (File paths can be attacker-controlled
        # via uploads; globs are user-controlled.)
        if len(file_path) > MAX_GLOB_MATCH_PATH_LENGTH:
            return False

        normalized_path = file_path.replace("\\", "/")
        path_segments = tuple(segment for segment in normalized_path.split("/") if segment)
        glob_segments = AgentWorkspaceService._split_glob_segments(glob)
        return AgentWorkspaceService._match_path_segments(path_segments, glob_segments)

    @staticmethod
    def _validate_glob(glob: str | None) -> None:
        if glob is None:
            return
        if not glob.strip():
            raise ValidationException("glob must not be an empty string")
        normalized = glob.replace("\\", "/")
        # Guard against ReDoS by limiting the size/complexity of user-controlled patterns.
        # This prevents crafted globs (e.g. many wildcards with interleaved literals) from
        # producing regexes that take exponential time to fail-match across many files.
        if len(normalized) > 256:
            raise ValidationException("glob is too long (max 256 characters)")
        if normalized.count("*") + normalized.count("?") > 8:
            raise ValidationException("glob is too complex (max 8 wildcard characters)")
        if normalized.startswith("/"):
            raise ValidationException("glob must be a relative pattern, not an absolute path")
        for part in normalized.split("/"):
            if part.strip() == "..":
                raise ValidationException("glob must not contain path traversal components")

    @staticmethod
    def _get_blob_owner(workspace_id: str) -> str:
        return f"workspace-{workspace_id}"

    @staticmethod
    def _to_text_content(content: str | bytes) -> str:
        if isinstance(content, bytes):
            return content.decode("utf-8", errors="replace")
        return content
