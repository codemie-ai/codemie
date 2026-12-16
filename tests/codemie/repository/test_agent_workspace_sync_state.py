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

"""sync_state transitions of AgentWorkspaceFile (EPMCDME-18557, spec Slice 1 table).

Each transition is a compare-and-set UPDATE: it names the version the caller observed (panel writes) or the sha256
the sandbox confirmed (results and events), and raises WorkspaceSyncConflict when the row has moved on.
"""

from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository, WorkspaceSyncConflict
from codemie.rest_api.models.agent_workspace import AgentWorkspace, AgentWorkspaceFile
from tests.codemie.repository.test_agent_workspace_repository import _create_schema, _patch_engine

WORKSPACE_ID = "w1"
PATH = "notes/a.txt"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture()
def sqlite_engine() -> Engine:
    engine = create_engine("sqlite:///:memory:")
    _create_schema(engine)
    return engine


@pytest.fixture()
def repository(sqlite_engine):
    patches = _patch_engine(sqlite_engine)
    for active in patches:
        active.start()
    try:
        yield AgentWorkspaceRepository()
    finally:
        for active in patches:
            active.stop()


def _add_row(engine: Engine, **overrides) -> str:
    """Insert a workspace with one live file row; returns the file row id."""
    fields = {
        "id": str(uuid4()),
        "workspace_id": WORKSPACE_ID,
        "path": PATH,
        "blob_owner": f"workspace-{WORKSPACE_ID}",
        "blob_name": PATH,
        "mime_type": "text/plain",
        "checksum": _sha("v1"),
        "size": 2,
        "version": 1,
        **overrides,
    }
    with Session(engine) as session:
        if session.get(AgentWorkspace, WORKSPACE_ID) is None:
            session.add(AgentWorkspace(id=WORKSPACE_ID, conversation_id="c1", user_id="u1"))
        row = AgentWorkspaceFile(**fields)
        session.add(row)
        session.commit()
        return row.id


def _reload(engine: Engine, file_id: str) -> AgentWorkspaceFile:
    with Session(engine) as session:
        return session.exec(select(AgentWorkspaceFile).where(AgentWorkspaceFile.id == file_id)).one()


class TestDefaults:
    def test_chat_rows_default_to_synced_and_chat_source(self, sqlite_engine):
        file_id = _add_row(sqlite_engine)

        row = _reload(sqlite_engine, file_id)
        assert row.sync_state == "synced"
        assert row.source == "chat"
        assert row.confirmed_sha256 is None


class TestPanelWrites:
    def test_panel_put_on_synced_row_moves_to_pending_put_and_bumps_version(self, repository, sqlite_engine):
        file_id = _add_row(sqlite_engine)

        repository.mark_pending_put(file_id, expected_version=1)

        row = _reload(sqlite_engine, file_id)
        assert row.sync_state == "pending_put"
        assert row.version == 2
        assert row.deleted_at is None

    def test_panel_overwrite_of_pending_put_row_stays_pending_put(self, repository, sqlite_engine):
        file_id = _add_row(sqlite_engine)
        repository.mark_pending_put(file_id, expected_version=1)

        repository.mark_pending_put(file_id, expected_version=2)

        row = _reload(sqlite_engine, file_id)
        assert row.sync_state == "pending_put"
        assert row.version == 3

    def test_concurrent_writer_with_stale_version_loses(self, repository, sqlite_engine):
        file_id = _add_row(sqlite_engine)
        repository.mark_pending_put(file_id, expected_version=1)  # the first writer wins and bumps to 2

        with pytest.raises(WorkspaceSyncConflict):
            repository.mark_pending_put(file_id, expected_version=1)  # the second writer still holds version 1

        row = _reload(sqlite_engine, file_id)
        assert row.version == 2
        assert row.sync_state == "pending_put"


class TestSandboxConfirmations:
    def test_applied_put_moves_to_synced_and_records_confirmed_sha256(self, repository, sqlite_engine):
        file_id = _add_row(sqlite_engine, checksum=_sha("v2"))
        repository.mark_pending_put(file_id, expected_version=1)

        repository.mark_applied(file_id, sha256=_sha("v2"))

        row = _reload(sqlite_engine, file_id)
        assert row.sync_state == "synced"
        assert row.confirmed_sha256 == _sha("v2")
        assert row.version == 2  # confirmation is not a chat-side write

    def test_applied_put_for_older_content_does_not_confirm_newer_write(self, repository, sqlite_engine):
        file_id = _add_row(sqlite_engine, checksum=_sha("v2"))
        repository.mark_pending_put(file_id, expected_version=1)

        with pytest.raises(WorkspaceSyncConflict):
            repository.mark_applied(file_id, sha256=_sha("v1"))

        row = _reload(sqlite_engine, file_id)
        assert row.sync_state == "pending_put"
        assert row.confirmed_sha256 is None

    def test_confirmation_on_synced_row_is_refused(self, repository, sqlite_engine):
        file_id = _add_row(sqlite_engine)

        with pytest.raises(WorkspaceSyncConflict):
            repository.mark_applied(file_id, sha256=_sha("v1"))

    def test_list_files_returns_sync_state(self, repository, sqlite_engine):
        file_id = _add_row(sqlite_engine)
        repository.mark_pending_put(file_id, expected_version=1)

        listed = repository.list_files(WORKSPACE_ID)

        assert [(item.path, item.sync_state) for item in listed] == [(PATH, "pending_put")]


class TestCancelPendingPut:
    """A panel delete of an upload no delivery has started on withdraws it without a sandbox delete (AC5)."""

    def test_an_upload_with_no_file_id_is_withdrawn(self, sqlite_engine, repository):
        file_id = _add_row(sqlite_engine, sync_state="pending_put", version=2)

        repository.cancel_pending_put(file_id, 2)

        row = _reload(sqlite_engine, file_id)
        assert row.deleted_at is not None
        assert row.sync_state == "pending_put"

    def test_an_upload_a_delivery_already_named_is_refused(self, sqlite_engine, repository):
        from codemie.repository.agent_workspace_repository import WorkspaceSyncConflict  # noqa: PLC0415

        file_id = _add_row(sqlite_engine, sync_state="pending_put", version=2, file_id="f-1")

        with pytest.raises(WorkspaceSyncConflict):
            repository.cancel_pending_put(file_id, 2)
        assert _reload(sqlite_engine, file_id).deleted_at is None

    def test_a_stale_version_is_refused(self, sqlite_engine, repository):
        from codemie.repository.agent_workspace_repository import WorkspaceSyncConflict  # noqa: PLC0415

        file_id = _add_row(sqlite_engine, sync_state="pending_put", version=3)

        with pytest.raises(WorkspaceSyncConflict):
            repository.cancel_pending_put(file_id, 2)
        assert _reload(sqlite_engine, file_id).deleted_at is None
