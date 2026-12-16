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

"""Read the bytes of a workspace selection once, so the hosted version holds what was there at send start."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from codemie.core.exceptions import ValidationException
from codemie.rest_api.models.agent_workspace import AgentWorkspace, AgentWorkspaceFile
from codemie.rest_api.security.user import User
from codemie.service.file_service.workspace_path_rules import is_reserved_workspace_path
from codemie.service.workspace_archive import ensure_conversation_readable
from codemie.service.workspace_send.packer import (
    ZipPacker,
    normalize_folder,
    normalize_path,
    select_entries,
)

if TYPE_CHECKING:
    from codemie.service.agent_workspace_service import AgentWorkspaceService

# Mirrors the limits the hosted capabilities route publishes; a test keeps the two in step.
HTML_BYTES = 20 * 1024**2
ZIP_BYTES = 100 * 1024**2
EXPANDED_BYTES = 500 * 1024**2
FILE_BYTES = 50 * 1024**2
MAX_FILES = 5000


class SendSelection(BaseModel):
    conversation_id: str
    mode: Literal["file", "folder"]
    folder: str = ""
    paths: list[str] = Field(default_factory=list)


@dataclass
class WorkspaceSnapshot:
    filename: str
    artifact_kind: Literal["html", "zip"]
    data: bytes
    sha256: str
    excluded: list[str]


def _limit_error(what: str, limit: int) -> ValidationException:
    return ValidationException(f"{what} exceeds the limit of {limit // 1024**2} MiB")


def _check_metadata(rows: list[AgentWorkspaceFile]) -> None:
    if len(rows) > MAX_FILES:
        raise ValidationException(f"The selection has {len(rows)} files; the limit is {MAX_FILES} files")
    total = 0
    for row in rows:
        if row.size > FILE_BYTES:
            raise _limit_error(f"File '{row.path}'", FILE_BYTES)
        total += row.size
    if total > EXPANDED_BYTES:
        raise _limit_error("The selected files together", EXPANDED_BYTES)


def _read(service: AgentWorkspaceService, row: AgentWorkspaceFile) -> bytes:
    """The stored bytes (octet-stream so no backend decodes text); the real size is checked by the caller."""
    try:
        file_object = service.file_repository.read_file(
            file_name=row.blob_name, owner=row.blob_owner, mime_type="application/octet-stream"
        )
    except Exception as exc:  # noqa: BLE001 - storage backends raise different not-found errors
        raise ValidationException(f"File '{row.path}' could not be read") from exc
    return file_object.bytes_content() or b""


def _find_workspace(service: AgentWorkspaceService, user: User, conversation_id: str) -> AgentWorkspace:
    workspace = service.repository.get_by_conversation_for_user(conversation_id, user.id)
    if not workspace:
        raise ValidationException(f"Workspace for conversation '{conversation_id}' not found")
    ensure_conversation_readable(workspace, user)
    return workspace


@dataclass
class PreparedSend:
    """A selection that passed every check made from row metadata; ``read`` then reads and packs its bytes."""

    artifact_kind: Literal["html", "zip"]
    # The smallest size the artifact can have, known before any read: a single HTML file's recorded size, or the
    # mandatory records of a ZIP. None when nothing is known (a chat upload has no recorded size).
    min_bytes: int | None
    read: Callable[[], WorkspaceSnapshot]


def _prepare_html(service: AgentWorkspaceService, rows: list[AgentWorkspaceFile], path: str) -> PreparedSend:
    name = path.rsplit("/", 1)[-1]
    lowered = name.casefold()
    if lowered.endswith(".zip"):
        raise ValidationException("A ZIP file cannot be sent as is; send its contents as a folder")
    if not lowered.endswith((".html", ".htm")):
        raise ValidationException("Only an .html or .htm file can be sent as a single file")
    row = next((r for r in rows if r.path == path and r.deleted_at is None), None)
    if row is None or is_reserved_workspace_path(path):
        raise ValidationException(f"File '{path}' was not found in the workspace")
    if row.size > HTML_BYTES:
        raise _limit_error(f"HTML file '{path}'", HTML_BYTES)
    return PreparedSend("html", row.size or None, lambda: _read_html(service, row, name))


def _read_html(service: AgentWorkspaceService, row: AgentWorkspaceFile, name: str) -> WorkspaceSnapshot:
    data = _read(service, row)
    if not data:
        raise ValidationException(f"File '{row.path}' is empty")
    if len(data) > HTML_BYTES:
        raise _limit_error(f"HTML file '{row.path}'", HTML_BYTES)
    return WorkspaceSnapshot(name, "html", data, hashlib.sha256(data).hexdigest(), [])


# Every ZIP entry has a local header and a central directory record, each holding its name, and the archive ends
# with one end-of-central-directory record: no packing of any content can make the archive smaller than that.
_ZIP_LOCAL_HEADER = 30
_ZIP_CENTRAL_RECORD = 46
_ZIP_END_RECORD = 22


def _zip_minimum_bytes(entries: list[tuple[str, AgentWorkspaceFile]]) -> int:
    names = sum(len(relative.encode("utf-8")) for relative, _ in entries)
    return _ZIP_END_RECORD + len(entries) * (_ZIP_LOCAL_HEADER + _ZIP_CENTRAL_RECORD) + 2 * names


def _prepare_zip(
    service: AgentWorkspaceService, rows: list[AgentWorkspaceFile], selection: SendSelection
) -> PreparedSend:
    folder = normalize_folder(selection.folder)
    entries, excluded = select_entries(rows, folder, selection.paths)
    if not entries:
        raise ValidationException("Nothing to send: every selected file is excluded")
    _check_metadata([row for _, row in entries])
    return PreparedSend("zip", _zip_minimum_bytes(entries), lambda: _read_zip(service, folder, entries, excluded))


def _read_zip(
    service: AgentWorkspaceService,
    folder: str,
    entries: list[tuple[str, AgentWorkspaceFile]],
    excluded: list[str],
) -> WorkspaceSnapshot:
    # Each file is packed as soon as it is read and then dropped: the peak is the compressed archive (stopped as
    # soon as it passes the ZIP limit) plus one file, not every raw file at once.
    packer = ZipPacker()
    total = 0
    for relative, row in entries:
        data = _read(service, row)
        if len(data) > FILE_BYTES:
            raise _limit_error(f"File '{row.path}'", FILE_BYTES)
        total += len(data)
        if total > EXPANDED_BYTES:
            raise _limit_error("The selected files together", EXPANDED_BYTES)
        packer.add(relative, data)
        del data
        if packer.size > ZIP_BYTES:
            raise _limit_error("The ZIP", ZIP_BYTES)
    packed = packer.finish()
    if len(packed) > ZIP_BYTES:
        raise _limit_error("The ZIP", ZIP_BYTES)
    stem = folder.rsplit("/", 1)[-1] if folder else "workspace"
    return WorkspaceSnapshot(f"{stem}.zip", "zip", packed, hashlib.sha256(packed).hexdigest(), excluded)


def _sendable(rows: list[AgentWorkspaceFile], paths: list[str]) -> list[AgentWorkspaceFile]:
    """The rows a send may read. A file over the sync limit has no content in the workspace, so selecting it (or a
    turn card of it) is refused, as its download is. A staged upload that waits beside a live file of the same path
    is left out: the path names the live file, as in a read (EPMCDME-18557)."""
    live = [row for row in rows if row.deleted_at is None]
    refused = {row.path for row in live if row.sync_state == "refused"}
    refused |= {row.path for row in live if row.reference_path in refused}
    for path in (normalize_path(raw) for raw in paths):
        if path in refused:
            raise ValidationException(f"File '{path}' is over the sync limit and cannot be sent")
    held = {row.path for row in live if row.sync_state != "pending_put"}
    return [row for row in rows if not (row.sync_state == "pending_put" and row.path in held)]


def prepare_send(service: AgentWorkspaceService, user: User, selection: SendSelection) -> PreparedSend:
    """Check a selection against the rows and limits, reading no file; refusals are ValidationException."""
    if not selection.paths:
        raise ValidationException("Select at least one file to send")
    workspace = _find_workspace(service, user, selection.conversation_id)
    # Deleted rows are kept so a deleted file still shadows a chat upload of the same path and is refused.
    rows = _sendable(service._workspace_source_files(workspace, include_deleted=True), selection.paths)
    if selection.mode == "file":
        if len(selection.paths) != 1:
            raise ValidationException("Send one file at a time, or send a folder")
        return _prepare_html(service, rows, normalize_path(selection.paths[0]))
    return _prepare_zip(service, rows, selection)


def snapshot_for_send(service: AgentWorkspaceService, user: User, selection: SendSelection) -> WorkspaceSnapshot:
    """Read the selection into memory and return the HTML bytes or the packed ZIP; refusals are ValidationException."""
    return prepare_send(service, user, selection).read()
