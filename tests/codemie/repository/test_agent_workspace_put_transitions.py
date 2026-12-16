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

"""Put and delete transitions of an upload the user removes before the sandbox has it (EPMCDME-18557, comments
2618630-2618633). A delete of a put whose file id a delivery already named is pending delete after confirmation,
never a busy refusal; a confirmation of such a put keeps the delete pending under the confirmed sha256."""

from __future__ import annotations

import hashlib

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository, WorkspaceSyncConflict
from codemie.rest_api.models.agent_workspace import AgentWorkspace, AgentWorkspaceFile
from tests.codemie.repository.test_agent_workspace_repository import _create_schema, _patch_engine

CONTENT = b"upload"
SHA = hashlib.sha256(CONTENT).hexdigest()


@pytest.fixture()
def sqlite_engine() -> Engine:
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False})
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


def _row(repository: AgentWorkspaceRepository, *, file_id: str | None, sync_state: str = "pending_put"):
    workspace = repository.save_workspace(AgentWorkspace(conversation_id="conv-1", user_id="u-1"))
    return repository.save_file(
        AgentWorkspaceFile(
            workspace_id=workspace.id,
            path="report.md",
            blob_owner=f"workspace-{workspace.id}",
            blob_name="report.md",
            mime_type="text/markdown",
            checksum=SHA,
            size=len(CONTENT),
            version=1,
            sync_state=sync_state,
            file_id=file_id,
        )
    )


def _reload(repository: AgentWorkspaceRepository, row: AgentWorkspaceFile) -> AgentWorkspaceFile:
    return repository.get_file(row.workspace_id, row.path, include_deleted=True)


def test_confirmed_put_becomes_synced_and_records_the_sandbox_path(repository):
    row = _row(repository, file_id="file-1")

    repository.mark_put_applied(row.id, SHA, "/var/work/workspace/report (2).md")

    stored = repository.get_file(row.workspace_id, "report (2).md")  # the row follows its sandbox name
    assert stored.sync_state == "synced"
    assert stored.confirmed_sha256 == SHA
    assert stored.delivered_path == "/var/work/workspace/report (2).md"


def test_confirmed_put_with_another_sha256_is_refused(repository):
    row = _row(repository, file_id="file-1")

    with pytest.raises(WorkspaceSyncConflict):
        repository.mark_put_applied(row.id, "0" * 64, "/var/work/workspace/report.md")


def test_a_confirmed_put_beside_a_live_file_of_its_path_takes_the_free_name_and_both_survive(repository):
    live = repository.save_file(
        AgentWorkspaceFile(
            workspace_id=_row(repository, file_id="file-1").workspace_id,
            path="other.md",
            blob_owner="o",
            blob_name="other.md",
            mime_type="text/markdown",
            checksum="bb",
            size=1,
            sync_state="synced",
        )
    )
    staged = repository.save_file(
        AgentWorkspaceFile(
            workspace_id=live.workspace_id,
            path="other.md",
            blob_owner="o",
            blob_name="staged/x/other.md",
            mime_type="text/markdown",
            checksum=SHA,
            size=1,
            sync_state="pending_put",
            file_id="file-2",
        )
    )

    repository.mark_put_applied(staged.id, SHA, "/var/work/workspace/other (2).md")

    assert repository.get_file(live.workspace_id, "other.md").id == live.id
    assert repository.get_file(live.workspace_id, "other (2).md").id == staged.id


def test_confirming_a_staged_put_onto_the_path_of_a_live_row_is_refused_and_writes_nothing(repository):
    staged = _row(repository, file_id="file-1")
    repository.save_file(
        AgentWorkspaceFile(
            workspace_id=staged.workspace_id,
            path="report.md",
            blob_owner=staged.blob_owner,
            blob_name="live.md",
            mime_type="text/markdown",
            checksum=SHA,
            size=len(CONTENT),
            version=1,
            sync_state="synced",
            confirmed_sha256=SHA,
        )
    )

    with pytest.raises(WorkspaceSyncConflict):
        repository.mark_put_applied(staged.id, SHA, "/var/work/workspace/report.md")

    assert {row.sync_state for row in repository.list_files(staged.workspace_id)} == {"synced", "pending_put"}
