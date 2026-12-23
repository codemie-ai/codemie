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

import hashlib
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from codemie.core.exceptions import ValidationException
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.stored_file_service import (
    STORED_FILE_QUARANTINE_KIND,
    STORED_FILE_SOURCE_KIND,
    StoredFileWrite,
    save_stored_file,
    set_stored_files_quarantined,
)
from codemie_tools.base.workspace_errors import WorkspaceError

SERVICE = "codemie.service.stored_file_service.AgentWorkspaceService"
PATH = "attachments/EPMCDME-1/10001/report.xlsx"
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DATA = b"PK\x03\x04payload"
DIGEST = hashlib.sha256(DATA).hexdigest()
OTHER_DIGEST = "1" * 64


@pytest.fixture
def user():
    return Mock(id="user-1")


@pytest.fixture
def service():
    with patch(SERVICE) as service_class:
        instance = service_class.return_value
        instance.get_or_create_workspace_for_conversation.return_value.id = "ws-1"
        instance.upsert_binary_file.side_effect = lambda _ws, path, *_a, **_k: Mock(path=path)
        instance.download_raw_bytes.return_value = DATA
        instance.repository.claim_folder_owner.return_value = True
        yield instance


def _save(user, **overrides):
    fields = {"conversation_id": "conv-1", "user": user, "path": PATH, "content": DATA, "mime": MIME, **overrides}
    return save_stored_file(StoredFileWrite(**fields), vendor="Jira")


def test_save_returns_workspace_path_and_stores_given_mime(user, service):
    assert _save(user) == PATH
    service.upsert_binary_file.assert_called_once_with("ws-1", PATH, DATA, user, mime_type=MIME)


def test_save_without_conversation_raises(user, service):
    with pytest.raises(WorkspaceError, match="no active conversation"):
        _save(user, conversation_id=None)
    service.upsert_binary_file.assert_not_called()


def test_save_refuses_path_outside_protected_prefix(user, service):
    with pytest.raises(WorkspaceError):
        _save(user, path="notes/report.xlsx")
    service.upsert_binary_file.assert_not_called()


def test_mismatch_deletes_copy_and_raises(user, service):
    service.download_raw_bytes.return_value = b"corrupted"
    with pytest.raises(WorkspaceError, match="verification failed"):
        _save(user)
    service.delete_file.assert_called_once_with("ws-1", PATH, user)


def test_mismatch_with_failing_delete_logs_and_raises_without_path(user, service):
    service.download_raw_bytes.return_value = b"corrupted"
    service.delete_file.side_effect = RuntimeError("storage unavailable")
    with (
        patch("codemie.service.stored_file_service.logger") as log,
        pytest.raises(WorkspaceError, match="verification failed"),
    ):
        _save(user)
    stages = [call.args[1] for call in log.error.call_args_list]
    assert stages == ["verification", "cleanup"]


def test_save_failure_is_classified(user, service):
    service.upsert_binary_file.side_effect = ValidationException("file_path is reserved")
    with pytest.raises(WorkspaceError, match="save failed"):
        _save(user)


KEY = PATH.lower()


def test_save_records_stored_identity_before_writing(user, service):
    _save(user)
    folder = f"{KEY}#sha256={hashlib.sha256(DATA).hexdigest()}"
    service.repository.claim_folder_owner.assert_called_once_with("ws-1", STORED_FILE_SOURCE_KIND, KEY, folder)
    service.repository.release_folder_owner.assert_not_called()


def test_failed_first_save_releases_the_identity_it_created(user, service):
    service.upsert_binary_file.side_effect = RuntimeError("storage unavailable")
    with pytest.raises(WorkspaceError):
        _save(user)
    service.repository.release_folder_owner.assert_called_once_with("ws-1", STORED_FILE_SOURCE_KIND, KEY)


def test_failed_overwrite_keeps_identity_of_the_earlier_stored_file(user, service):
    service.repository.claim_folder_owner.return_value = False
    service.upsert_binary_file.side_effect = RuntimeError("storage unavailable")
    with pytest.raises(WorkspaceError):
        _save(user)
    service.repository.release_folder_owner.assert_not_called()


def test_verification_mismatch_releases_identity_only_after_the_copy_is_removed(user, service):
    service.download_raw_bytes.return_value = b"corrupted"
    with pytest.raises(WorkspaceError):
        _save(user)
    service.repository.release_folder_owner.assert_called_once()
    service.repository.release_folder_owner.reset_mock()
    service.delete_file.side_effect = RuntimeError("storage unavailable")
    with pytest.raises(WorkspaceError):
        _save(user)
    service.repository.release_folder_owner.assert_not_called()


def test_verification_reads_raw_bytes_not_decoded_file_content(user, service):
    _save(user)
    service.download_raw_bytes.assert_called_once_with("ws-1", PATH, user)
    service.download_file.assert_not_called()


def test_sharepoint_style_write_records_no_identity(user, service):
    from codemie.service.stored_file_service import write_verified_file

    write = StoredFileWrite("conv-1", user, "sharepoint/x/a.png", DATA, "image/png")
    assert write_verified_file(lambda: service, write, lambda *a, **k: RuntimeError("x")) == "sharepoint/x/a.png"
    service.repository.claim_folder_owner.assert_not_called()


class _FakeRepository:
    """In-memory workspace repository: file rows (several may share a path) with ``deleted_at``, and folder owners."""

    def __init__(self):
        self.rows: list[SimpleNamespace] = []
        self.owners: dict[tuple[str, str], SimpleNamespace] = {}

    def add_row(self, path, checksum=DIGEST):
        row = SimpleNamespace(
            id=f"row-{len(self.rows)}", workspace_id="ws-1", path=path, checksum=checksum, deleted_at=None
        )
        self.rows.append(row)
        return row

    def add_stored_document(self, path):
        """A row the stored-file flow retrieved: its bytes are the digest its identity record names."""
        row = self.add_row(path, checksum=DIGEST)
        self.claim_folder_owner("ws-1", STORED_FILE_SOURCE_KIND, path.lower(), f"{path.lower()}#sha256={DIGEST}")
        return row

    def row(self, path):
        return next(row for row in self.rows if row.path == path)

    def claim_folder_owner(self, workspace_id, kind, source_id, folder):
        if (kind, source_id) in self.owners:
            return False
        self.owners[(kind, source_id)] = SimpleNamespace(
            workspace_id=workspace_id, source_kind=kind, source_id=source_id, folder=folder
        )
        return True

    def release_folder_owner(self, workspace_id, kind, source_id):
        self.owners.pop((kind, source_id), None)

    def list_folder_owners(self, kind, workspace_id=None):
        return [o for o in list(self.owners.values()) if o.source_kind == kind]

    def list_files(self, workspace_id, include_deleted=False):
        return [f for f in self.rows if include_deleted or f.deleted_at is None]

    def soft_delete_file_by_id(self, workspace_id, file_id, deleted_at):
        row = self._by_id(file_id)
        if row.deleted_at is not None:
            return False
        row.deleted_at = deleted_at
        return True

    def restore_file_by_id(self, workspace_id, file_id, deleted_at):
        row = self._by_id(file_id)
        if row.deleted_at != deleted_at:
            return False
        row.deleted_at = None
        return True

    def _by_id(self, file_id):
        return next(row for row in self.rows if row.id == file_id)

    def user_deletes(self, path):
        self.row(path).deleted_at = datetime(2020, 1, 1)


OTHER = "attachments/EPMCDME-1/10002/other.xlsx"


@pytest.fixture
def fake_repo():
    repository = _FakeRepository()
    repository.add_stored_document(PATH)
    repository.add_stored_document(OTHER)
    with patch("codemie.service.stored_file_service.AgentWorkspaceRepository", return_value=repository):
        yield repository


def _quarantine(**kwargs):
    return set_stored_files_quarantined(quarantined=True, **kwargs)


def _restore(**kwargs):
    return set_stored_files_quarantined(quarantined=False, **kwargs)


def test_quarantine_dry_run_counts_and_changes_nothing(fake_repo):
    assert _quarantine(dry_run=True) == 2
    assert all(row.deleted_at is None for row in fake_repo.rows)
    assert not [o for o in fake_repo.owners.values() if o.source_kind == STORED_FILE_QUARANTINE_KIND]


def test_quarantine_hides_only_stored_rows_and_is_idempotent(fake_repo):
    fake_repo.add_row("attachments/ordinary.txt")
    assert _quarantine(dry_run=False) == 2
    assert fake_repo.row("attachments/ordinary.txt").deleted_at is None
    assert _quarantine(dry_run=False) == 0


def test_restore_brings_back_exactly_the_quarantined_rows_and_is_idempotent(fake_repo):
    _quarantine(dry_run=False)
    assert _restore(dry_run=True) == 2
    assert all(row.deleted_at is not None for row in fake_repo.rows)
    assert _restore(dry_run=False) == 2
    assert all(row.deleted_at is None for row in fake_repo.rows)
    assert _restore(dry_run=False) == 0


def test_restore_never_undeletes_a_document_the_user_deleted_before_the_quarantine(fake_repo):
    fake_repo.user_deletes(OTHER)
    assert _quarantine(dry_run=False) == 1
    assert _restore(dry_run=False) == 1
    assert fake_repo.row(PATH).deleted_at is None
    assert fake_repo.row(OTHER).deleted_at is not None


def test_restore_leaves_a_row_the_user_deleted_again_after_it_was_live(fake_repo):
    _quarantine(dry_run=False)
    fake_repo.row(PATH).deleted_at = None  # re-uploaded and live during the rollback window
    fake_repo.user_deletes(PATH)  # ... then deleted by the user
    assert _restore(dry_run=False) == 1
    assert fake_repo.row(PATH).deleted_at is not None
    assert fake_repo.row(OTHER).deleted_at is None


def test_second_rollback_cycle_restores_only_what_it_quarantined(fake_repo):
    _quarantine(dry_run=False)
    _restore(dry_run=False)
    fake_repo.user_deletes(PATH)
    assert _quarantine(dry_run=False) == 1
    assert _restore(dry_run=False) == 1
    assert fake_repo.row(PATH).deleted_at is not None
    assert fake_repo.row(OTHER).deleted_at is None


def test_rows_sharing_one_path_are_each_hidden_and_restored(fake_repo):
    fake_repo.add_stored_document(PATH)  # a second row at the same path, staged by a sandbox-backed workspace
    assert _quarantine(dry_run=False) == 3
    assert all(row.deleted_at is not None for row in fake_repo.rows)
    assert _restore(dry_run=False) == 3
    assert all(row.deleted_at is None for row in fake_repo.rows)


CASE_A = "attachments/EPMCDME-1/10001/Report.xlsx"
CASE_B = "attachments/EPMCDME-1/10001/report.xlsx"


@pytest.fixture
def case_repo():
    repository = _FakeRepository()
    repository.add_row(CASE_A, checksum=OTHER_DIGEST)  # an ordinary upload that differs only by case
    repository.add_stored_document(CASE_B)
    with patch("codemie.service.stored_file_service.AgentWorkspaceRepository", return_value=repository):
        yield repository


def _quarantine_ledger(repository):
    return [o for o in repository.owners.values() if o.source_kind == STORED_FILE_QUARANTINE_KIND]


def test_quarantine_hides_the_retrieved_document_and_not_its_case_variant(case_repo):
    assert _quarantine(dry_run=False) == 1
    assert case_repo.row(CASE_A).deleted_at is None
    assert case_repo.row(CASE_B).deleted_at is not None
    assert {o.source_id for o in _quarantine_ledger(case_repo)} == {case_repo.row(CASE_B).id}


def test_restore_brings_back_only_the_retrieved_document(case_repo):
    _quarantine(dry_run=False)
    assert _restore(dry_run=False) == 1
    assert all(row.deleted_at is None for row in case_repo.rows)
    assert not _quarantine_ledger(case_repo)
    assert _restore(dry_run=False) == 0


def test_restore_leaves_the_retrieved_document_the_user_deleted_hidden(case_repo):
    _quarantine(dry_run=False)
    case_repo.user_deletes(CASE_B)
    assert _restore(dry_run=False) == 0
    assert case_repo.row(CASE_B).deleted_at is not None
    assert case_repo.row(CASE_A).deleted_at is None


def test_restore_ignores_a_legacy_ledger_entry_keyed_by_stored_key(fake_repo):
    stamp = datetime(2026, 1, 2, 3, 4, 5)
    fake_repo.row(PATH).deleted_at = stamp
    fake_repo.claim_folder_owner(
        "ws-1", STORED_FILE_QUARANTINE_KIND, PATH.lower(), f"quarantine:{PATH.lower()}@{stamp.isoformat()}"
    )
    assert _restore(dry_run=False) == 0
    assert fake_repo.row(PATH).deleted_at == stamp
    assert not _quarantine_ledger(fake_repo)


def _workspace_service(folder=None):
    service = object.__new__(AgentWorkspaceService)
    service.repository = Mock()
    service.repository.get_file.return_value = None
    service.repository.save_file.side_effect = lambda workspace_file: workspace_file
    owner = None if folder is None else SimpleNamespace(folder=folder)
    service.repository.get_folder_owner.side_effect = lambda _ws, _kind, key: owner if key == KEY else None
    service.file_repository = Mock()
    service._get_blob_owner = lambda workspace_id: f"workspace-{workspace_id}"
    return service


def test_a_revision_over_a_retrieved_document_is_refused_before_any_blob_is_written():
    service = _workspace_service(folder=f"{KEY}#sha256={DIGEST}")
    with pytest.raises(ValidationException, match="cannot be replaced"):
        service._upsert_workspace_file_content("ws-1", PATH, b"revision", mime_type=MIME)
    service.file_repository.write_file.assert_not_called()
    service.repository.save_file.assert_not_called()


def test_a_case_variant_revision_over_a_retrieved_document_is_refused():
    service = _workspace_service(folder=f"{KEY}#sha256={DIGEST}")
    with pytest.raises(ValidationException, match="cannot be replaced"):
        service._upsert_workspace_file_content("ws-1", PATH.upper(), b"revision", mime_type=MIME)
    service.file_repository.write_file.assert_not_called()


def test_the_retrieved_bytes_may_be_written_again_over_a_retrieved_document():
    service = _workspace_service(folder=f"{KEY}#sha256={DIGEST}")
    service._upsert_workspace_file_content("ws-1", PATH, DATA, mime_type=MIME)
    service.file_repository.write_file.assert_called_once()
    service.repository.save_file.assert_called_once()


def test_a_retrieved_document_without_a_valid_digest_refuses_every_write():
    service = _workspace_service(folder=KEY)
    with pytest.raises(ValidationException, match="cannot be replaced"):
        service._upsert_workspace_file_content("ws-1", PATH, DATA, mime_type=MIME)
    service.file_repository.write_file.assert_not_called()


def test_an_ordinary_path_accepts_any_write():
    service = _workspace_service()
    service._upsert_workspace_file_content("ws-1", PATH, b"anything", mime_type=MIME)
    service.file_repository.write_file.assert_called_once()


def _delete(service, path, row):
    service.get_workspace = lambda _workspace_id, _user: SimpleNamespace(id="ws-1")
    service.repository.get_file.return_value = row
    service.repository.soft_delete_file.return_value = True
    return service.delete_file("ws-1", path, Mock())


def test_deleting_the_retrieved_document_frees_its_filename_for_a_revision():
    service = _workspace_service(folder=f"{KEY}#sha256={DIGEST}")
    _delete(service, PATH, SimpleNamespace(path=PATH, checksum=DIGEST))
    service.repository.release_folder_owner.assert_called_once_with("ws-1", STORED_FILE_SOURCE_KIND, KEY)

    service.repository.get_folder_owner.side_effect = None
    service.repository.get_folder_owner.return_value = None
    service.repository.get_file.return_value = None
    service._upsert_workspace_file_content("ws-1", PATH, b"revision", mime_type=MIME)
    service.file_repository.write_file.assert_called_once()


def test_deleting_an_ordinary_case_variant_keeps_the_retrieved_document_identity():
    service = _workspace_service(folder=f"{KEY}#sha256={DIGEST}")
    upper = PATH.upper()
    _delete(service, upper, SimpleNamespace(path=upper, checksum=OTHER_DIGEST))
    service.repository.release_folder_owner.assert_not_called()


def test_script_output_skips_a_retrieved_document_and_still_syncs_the_rest():
    service = _workspace_service(folder=f"{KEY}#sha256={DIGEST}")
    service.repository.list_folder_owners.return_value = [SimpleNamespace(source_id=KEY)]
    notes = "attachments/EPMCDME-1/10001/notes.txt"

    synced = service._sync_execution_files(
        "ws-1",
        [SimpleNamespace(name=PATH, content=b"revision"), SimpleNamespace(name=notes, content=b"notes")],
    )

    assert len(synced) == 1
    service.file_repository.write_file.assert_called_once()
    assert service.file_repository.write_file.call_args.kwargs["name"] == notes


def test_stored_file_folder_round_trips_its_digest_and_legacy_folders_have_none():
    from codemie.service.file_service.workspace_path_rules import stored_file_digest, stored_file_folder

    digest = hashlib.sha256(DATA).hexdigest()
    assert stored_file_digest(stored_file_folder(KEY, digest)) == digest
    assert stored_file_digest(KEY) is None
    assert stored_file_digest(f"{KEY}#sha256=short") is None
    assert stored_file_digest(f"{KEY}#sha256={'g' * 64}") is None


def test_workspace_service_decides_stored_documents_by_identity_record_not_folder():
    service = object.__new__(AgentWorkspaceService)
    service.repository = Mock()
    service.repository.list_folder_owners.return_value = [Mock(source_id="attachments/1/a.xlsx")]

    assert service.is_stored_document("ws-1", "/Attachments/1/A.xlsx") is True
    matcher = service.stored_document_matcher("ws-1")
    assert matcher("attachments/notes.txt") is False
    service.repository.list_folder_owners.assert_called_with(STORED_FILE_SOURCE_KIND, "ws-1")
