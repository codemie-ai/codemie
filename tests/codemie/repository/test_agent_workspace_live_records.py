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

"""Live records and attachment copies (EPMCDME-18557, D21-D23, AC3e, AC8a, comment 2618646, 2618642): a delivered
attachment moves to a workspace copy and keeps the upload as its origin; a row awaiting a sandbox delete or a turn
card is not a live record; minion notes are bounded and taken once."""

from __future__ import annotations

import hashlib

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

from codemie.repository.agent_workspace_repository import (
    MINION_NOTE_CHARS,
    MINION_NOTES_LIMIT,
    AgentWorkspaceRepository,
)
from codemie.rest_api.models.agent_workspace import AgentWorkspace, AgentWorkspaceFile
from tests.codemie.repository.test_agent_workspace_repository import _create_schema, _patch_engine

CONTENT = b"upload"
SHA = hashlib.sha256(CONTENT).hexdigest()
PATH = "/var/work/workspace/report.md"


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


@pytest.fixture()
def workspace(repository: AgentWorkspaceRepository) -> AgentWorkspace:
    return repository.save_workspace(AgentWorkspace(conversation_id="conv-1", user_id="u-1"))


def _pending_upload(repository: AgentWorkspaceRepository, workspace: AgentWorkspace) -> AgentWorkspaceFile:
    """A delivered-to-be upload: the row points at the user's own blob, as the chat writes it."""
    return repository.save_file(
        AgentWorkspaceFile(
            workspace_id=workspace.id,
            path="report.md",
            blob_owner="user-1",
            blob_name="report.md",
            mime_type="text/markdown",
            checksum=SHA,
            size=len(CONTENT),
            sync_state="pending_put",
            file_id="file-1",
        )
    )


def test_put_confirmation_moves_the_row_to_the_workspace_copy_and_keeps_the_upload_as_origin(
    repository: AgentWorkspaceRepository, workspace: AgentWorkspace
) -> None:
    row = _pending_upload(repository, workspace)
    copy_owner, copy_name = f"workspace-{workspace.id}", f"delivered/{row.id}/report.md"

    repository.mark_put_applied(row.id, SHA, PATH, adopt=(copy_owner, copy_name))

    stored = repository.get_file(workspace.id, "report.md")
    assert (stored.blob_owner, stored.blob_name) == (copy_owner, copy_name)
    assert (stored.origin_blob_owner, stored.origin_blob_name) == ("user-1", "report.md")
    assert stored.confirmed_sha256 == SHA
    assert stored.delivered_path == PATH


def test_a_second_copy_keeps_the_first_origin(repository: AgentWorkspaceRepository, workspace: AgentWorkspace) -> None:
    row = _pending_upload(repository, workspace)
    repository.mark_put_applied(row.id, SHA, PATH, adopt=(f"workspace-{workspace.id}", "delivered/a/report.md"))
    stored = repository.get_file(workspace.id, "report.md")
    stored.sync_state = "pending_put"
    repository.save_file(stored)

    repository.mark_put_applied(row.id, SHA, PATH, adopt=(f"workspace-{workspace.id}", "delivered/b/report.md"))

    again = repository.get_file(workspace.id, "report.md")
    assert (again.origin_blob_owner, again.origin_blob_name) == ("user-1", "report.md")
    assert again.blob_name == "delivered/b/report.md"


def test_a_turn_card_is_never_the_live_record_it_reads_through(
    repository: AgentWorkspaceRepository, workspace: AgentWorkspace
) -> None:
    owner = f"workspace-{workspace.id}"
    source = repository.save_file(
        AgentWorkspaceFile(
            workspace_id=workspace.id,
            path="reports/a.md",
            blob_owner=owner,
            blob_name="reports/a.md",
            mime_type="text/markdown",
            checksum=SHA,
            size=len(CONTENT),
        )
    )
    repository.save_file(
        AgentWorkspaceFile(
            workspace_id=workspace.id,
            path="artifacts/t1/a.md",
            blob_owner=owner,
            blob_name="reports/a.md",
            mime_type="text/markdown",
            checksum=SHA,
            size=len(CONTENT),
            reference_path="reports/a.md",
        )
    )

    live = repository.find_live_by_blob(workspace.id, owner, "reports/a.md")

    assert live is not None and live.id == source.id


def test_minion_notes_are_bounded_truncated_and_taken_once(
    repository: AgentWorkspaceRepository, workspace: AgentWorkspace
) -> None:
    repository.add_minion_notes(workspace.id, [f"note {n} " + "x" * 400 for n in range(MINION_NOTES_LIMIT + 5)])

    taken = repository.take_minion_notes(workspace.id)

    assert len(taken) == MINION_NOTES_LIMIT
    assert all(len(note) <= MINION_NOTE_CHARS for note in taken)
    assert taken[-1].startswith(f"note {MINION_NOTES_LIMIT + 4} ")
    assert repository.take_minion_notes(workspace.id) == []


def test_taking_notes_of_an_unknown_workspace_returns_nothing(repository: AgentWorkspaceRepository) -> None:
    repository.add_minion_notes("no-such-workspace", ["ignored"])

    assert repository.take_minion_notes("no-such-workspace") == []


def test_deleting_a_file_deletes_the_turn_cards_that_read_through_it(
    repository: AgentWorkspaceRepository, workspace: AgentWorkspace
) -> None:
    source = _pending_upload(repository, workspace)
    repository.save_file(
        AgentWorkspaceFile(
            workspace_id=workspace.id,
            path="artifacts/t1/report.md",
            blob_owner=source.blob_owner,
            blob_name=source.blob_name,
            mime_type=source.mime_type,
            checksum=source.checksum,
            size=source.size,
            reference_path=source.path,
        )
    )

    assert repository.soft_delete_file(workspace.id, source.path) is True

    assert repository.get_file(workspace.id, "artifacts/t1/report.md") is None
