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

"""Verified writes of external binary files (Jira attachments, SharePoint downloads) into a conversation workspace."""

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from codemie.core.exceptions import ValidationException
from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository
from codemie.rest_api.security.user import User
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.file_service.workspace_path_rules import (
    BINARY_PROTECTED_PREFIXES,
    MAX_WORKSPACE_PATH_LENGTH,
    STORED_FILE_QUARANTINE_KIND,
    STORED_FILE_SOURCE_KIND,
    stored_file_digest,
    stored_file_folder,
    stored_file_key,
    validate_relative_path,
)
from codemie_tools.base.workspace_errors import WorkspaceContext, WorkspaceError, workspace_error

logger = logging.getLogger(__name__)

# (stage, error, *, reason=None) -> WorkspaceError: how a vendor reports a failed stage
ErrorFactory = Callable[..., WorkspaceError]


@dataclass(frozen=True)
class StoredFileWrite:
    """One document to store in the workspace of ``conversation_id``."""

    conversation_id: str | None
    user: User
    path: str
    content: bytes
    mime: str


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


def _open_workspace(service_factory: Callable[[], AgentWorkspaceService], write: StoredFileWrite, fail: ErrorFactory):
    try:
        service = service_factory()
        return service, service.get_or_create_workspace_for_conversation(write.conversation_id, write.user)
    except ValidationException as exc:
        raise fail("creation", exc, reason=_creation_validation_reason(exc)) from None
    except Exception as exc:
        raise fail("creation", exc) from None


class _VerificationFailed(Exception):
    """A verification failure and whether its bad copy was removed, passed up to ``write_verified_file``."""

    def __init__(self, failure: WorkspaceError, removed: bool):
        super().__init__(str(failure))
        self.failure = failure
        self.removed = removed


def _verify_or_remove(
    service: AgentWorkspaceService, workspace_id: str, saved_path: str, write: StoredFileWrite, fail: ErrorFactory
) -> None:
    """Return when the stored raw bytes equal the original; otherwise delete the copy and raise _VerificationFailed."""
    try:
        stored = service.download_raw_bytes(workspace_id, saved_path, write.user)
        if hashlib.sha256(stored).digest() != hashlib.sha256(write.content).digest():
            raise fail("verification", ValueError(), reason="the stored bytes do not match the original")
    except Exception as exc:
        failure = fail("verification", exc)
        removed = True
        try:
            service.delete_file(workspace_id, saved_path, write.user)
        except Exception as cleanup_error:
            fail("cleanup", cleanup_error)
            removed = False
        raise _VerificationFailed(failure, removed) from None


def _release_marker(service: AgentWorkspaceService, workspace_id: str, key: str) -> None:
    try:
        service.repository.release_folder_owner(workspace_id, STORED_FILE_SOURCE_KIND, key)
    except Exception as exc:  # noqa: BLE001
        # A stale marker only protects a path that no longer holds a file.
        logger.warning(f"Stored-file marker release failed ({type(exc).__name__})")


def _claim_marker(
    service: AgentWorkspaceService, workspace_id: str, write: StoredFileWrite, key: str, fail: ErrorFactory
) -> bool:
    """Record the path as a stored document bound to the SHA-256 of its bytes; True when this call created it."""
    try:
        digest = hashlib.sha256(write.content).hexdigest()
        return service.repository.claim_folder_owner(
            workspace_id, STORED_FILE_SOURCE_KIND, key, stored_file_folder(key, digest)
        )
    except Exception as exc:
        raise fail("save", exc) from None


def _upsert_or_unmark(
    service: AgentWorkspaceService,
    workspace_id: str,
    write: StoredFileWrite,
    fail: ErrorFactory,
    *,
    unmark_on_failure: Callable[[], None],
):
    try:
        return service.upsert_binary_file(workspace_id, write.path, write.content, write.user, mime_type=write.mime)
    except ValidationException as exc:
        unmark_on_failure()
        raise fail("save", exc, reason=_validation_reason(exc)) from None
    except Exception as exc:
        unmark_on_failure()
        raise fail("save", exc) from None


def write_verified_file(
    service_factory: Callable[[], AgentWorkspaceService],
    write: StoredFileWrite,
    fail: ErrorFactory,
    *,
    mark_stored: bool = False,
) -> str:
    """Store ``write.content`` at ``write.path`` of the conversation workspace and return the stored path.

    The copy is read back as raw bytes (no decoding, no newline normalization) and compared by SHA-256; on a mismatch
    it is deleted (a failed delete is logged by ``fail``) and an error is raised, so a path is only ever returned for
    a verified copy. With ``mark_stored`` the path is first recorded as a stored document, which is what workspace
    text tools use to refuse it.
    """
    if not write.conversation_id:
        raise fail("creation", ValueError(), reason="no active conversation is available")
    service, workspace = _open_workspace(service_factory, write, fail)

    key = stored_file_key(write.path)
    newly_marked = mark_stored and _claim_marker(service, workspace.id, write, key, fail)

    def unmark() -> None:
        _release_marker(service, workspace.id, key)

    saved = _upsert_or_unmark(
        service, workspace.id, write, fail, unmark_on_failure=unmark if newly_marked else (lambda: None)
    )

    try:
        _verify_or_remove(service, workspace.id, saved.path, write, fail)
    except _VerificationFailed as outcome:
        if mark_stored and outcome.removed:
            unmark()
        raise outcome.failure from None
    return saved.path


def save_stored_file(write: StoredFileWrite, *, vendor: str) -> str:
    """Store a document under a binary-protected workspace prefix (``attachments/``) and return its workspace path."""
    context = WorkspaceContext(vendor=vendor, logger=logger)

    def fail(stage: str, error: Exception, *, reason: str | None = None) -> WorkspaceError:
        return workspace_error(stage, error, context, reason=reason)

    try:
        normalized = validate_relative_path(write.path, MAX_WORKSPACE_PATH_LENGTH)
    except ValueError as exc:
        raise fail("save", exc, reason="the file path is invalid") from None
    if not normalized.startswith(BINARY_PROTECTED_PREFIXES):
        raise fail("save", ValueError(), reason="the file path is outside the stored-file folders")
    normalized_write = StoredFileWrite(write.conversation_id, write.user, normalized, write.content, write.mime)
    return write_verified_file(lambda: AgentWorkspaceService(), normalized_write, fail, mark_stored=True)


def _quarantine_folder(row_id: str, stamp: datetime) -> str:
    return f"quarantine:{row_id}@{stamp.isoformat()}"


def _quarantine_stamp(folder: str) -> datetime | None:
    try:
        return datetime.fromisoformat(folder.rpartition("@")[2])
    except ValueError:
        return None


def _stored_rows(repository: AgentWorkspaceRepository, owner) -> list:
    """The rows holding the retrieved bytes the identity record names: same stored key and same SHA-256. A case variant
    that is an ordinary upload, or a row with other bytes, is not the document and is left alone."""
    digest = stored_file_digest(owner.folder)
    if digest is None:
        return []
    return [
        row
        for row in repository.list_files(owner.workspace_id, include_deleted=True)
        if stored_file_key(row.path) == owner.source_id and row.checksum == digest
    ]


def _quarantine_row(repository: AgentWorkspaceRepository, workspace_id: str, row) -> bool:
    """Hide one row by its id, noting it in the ledger under that id; True when this call hid it."""
    stamp = datetime.now(UTC).replace(tzinfo=None)
    # The ledger entry comes first: a crash then leaves a live row with a stale entry, never a hidden row that
    # nothing can bring back.
    repository.release_folder_owner(workspace_id, STORED_FILE_QUARANTINE_KIND, row.id)
    repository.claim_folder_owner(workspace_id, STORED_FILE_QUARANTINE_KIND, row.id, _quarantine_folder(row.id, stamp))
    return repository.soft_delete_file_by_id(workspace_id, row.id, stamp)


def _quarantine_live_rows(repository: AgentWorkspaceRepository, dry_run: bool) -> int:
    changed = 0
    for owner in repository.list_folder_owners(STORED_FILE_SOURCE_KIND):
        for row in _stored_rows(repository, owner):
            if row.deleted_at is not None:  # a tombstone, the user's own or an earlier quarantine's: never touched
                continue
            if dry_run or _quarantine_row(repository, owner.workspace_id, row):
                changed += 1
    return changed


def _ledger_rows(repository: AgentWorkspaceRepository, entry) -> list:
    """The row a ledger entry names by its row id. No other form of entry identifies a row."""
    return [row for row in repository.list_files(entry.workspace_id, include_deleted=True) if row.id == entry.source_id]


def _restore_entry(
    repository: AgentWorkspaceRepository, entry, stamp: datetime, stored: set[tuple[str, str]], dry_run: bool
) -> int:
    restored = 0
    for row in _ledger_rows(repository, entry):
        # still stamped by this quarantine, and still a stored document; live again or deleted by the user since: not
        # ours to bring back
        if row.deleted_at != stamp or (entry.workspace_id, stored_file_key(row.path)) not in stored:
            continue
        if dry_run or repository.restore_file_by_id(entry.workspace_id, row.id, stamp):
            restored += 1
    return restored


def _restore_quarantined_rows(repository: AgentWorkspaceRepository, dry_run: bool) -> int:
    changed = 0
    stored = {(o.workspace_id, o.source_id) for o in repository.list_folder_owners(STORED_FILE_SOURCE_KIND)}
    for entry in repository.list_folder_owners(STORED_FILE_QUARANTINE_KIND):
        stamp = _quarantine_stamp(entry.folder)
        if stamp is not None:
            changed += _restore_entry(repository, entry, stamp, stored, dry_run)
        if not dry_run:
            repository.release_folder_owner(entry.workspace_id, STORED_FILE_QUARANTINE_KIND, entry.source_id)
    return changed


def set_stored_files_quarantined(*, quarantined: bool, dry_run: bool = True) -> int:
    """Hide the live stored documents from the workspace (soft delete) or bring back exactly those; returns the count.

    Rollback procedure: run with ``quarantined=True`` before deploying a release without the identity-aware
    protection, and with ``quarantined=False`` once a release that has it is live again. Each hidden row is noted in a
    ledger with the ``deleted_at`` it was hidden with; a restore touches only rows that still carry that value, so a
    document the user had deleted beforehand (or deletes later) is never undeleted. Blobs are never touched.
    ``dry_run`` only counts.
    """
    repository = AgentWorkspaceRepository()
    if quarantined:
        return _quarantine_live_rows(repository, dry_run)
    return _restore_quarantined_rows(repository, dry_run)
