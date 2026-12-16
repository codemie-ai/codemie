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

"""A delivered attachment becomes a workspace copy at put confirmation (D21, D23, comment 2618646), and a skipped sandbox
file reaches the minion in its next message (comment 2618642)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import Engine, create_engine
from sqlalchemy.pool import StaticPool

from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository
from codemie.rest_api.models.agent_workspace import AgentWorkspace, AgentWorkspaceFile
from codemie.service.codeminions.channel import files_contract as fc
from codemie.service.codeminions_chat import workspace_delivery
from codemie.service.codeminions_chat.workspace_delivery import (
    DeliveryReport,
    WorkspaceFileDelivery,
    deliver_before_message,
    notes_of,
)
from codemie.service.codeminions_chat.workspace_sync import TurnSync
from tests.codemie.repository.test_agent_workspace_repository import _create_schema, _patch_engine

ROOT = fc.WORKSPACE_ROOT
CONVERSATION = "conv-copy"
USER = "user-copy"
CONTENT = b"upload"


class FakeBlobs:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], bytes] = {}

    def write(self, *, owner: str, name: str, mime_type: str, data: bytes) -> None:
        self.store[(owner, name)] = data

    def read(self, *, owner: str, name: str, mime_type: str) -> bytes:
        return self.store[(owner, name)]

    def delete(self, *, owner: str, name: str) -> None:
        self.store.pop((owner, name), None)


class RecordingStorage:
    """A stand-in for the file repository: the writes it was asked for."""

    def __init__(self) -> None:
        self.writes: list[tuple[str, str, bytes]] = []

    def write_file(self, *, name: str, mime_type: str, owner: str, content: bytes) -> None:
        self.writes.append((owner, name, content))


@pytest.fixture()
def repository():
    engine: Engine = create_engine(
        "sqlite:///:memory:", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    _create_schema(engine)
    patches = _patch_engine(engine)
    for active in patches:
        active.start()
    try:
        yield AgentWorkspaceRepository()
    finally:
        for active in patches:
            active.stop()


@pytest.fixture()
def workspace(repository: AgentWorkspaceRepository) -> AgentWorkspace:
    return repository.save_workspace(AgentWorkspace(conversation_id=CONVERSATION, user_id=USER))


def _upload(workspace_id: str, owner: str = USER) -> AgentWorkspaceFile:
    return AgentWorkspaceFile(
        id="row-1",
        workspace_id=workspace_id,
        path="report.md",
        blob_owner=owner,
        blob_name="report.md",
        mime_type="text/markdown",
        checksum="ab" * 32,
        size=len(CONTENT),
        sync_state="pending_put",
    )


def test_a_delivered_upload_gets_a_workspace_copy_once_and_the_upload_is_kept(monkeypatch) -> None:
    storage = RecordingStorage()
    monkeypatch.setattr(workspace_delivery, "_read_blob", lambda row: CONTENT)
    monkeypatch.setattr(
        workspace_delivery,
        "FileRepositoryFactory",
        SimpleNamespace(get_current_repository=lambda: storage),
    )

    copy = workspace_delivery._adopt_workspace_copy(_upload("ws-9"))

    assert copy == ("workspace-ws-9", "delivered/row-1/report.md")
    assert storage.writes == [("workspace-ws-9", "delivered/row-1/report.md", CONTENT)]


def test_a_row_already_in_the_workspace_is_not_copied_again(monkeypatch) -> None:
    storage = RecordingStorage()
    monkeypatch.setattr(
        workspace_delivery,
        "FileRepositoryFactory",
        SimpleNamespace(get_current_repository=lambda: storage),
    )

    assert workspace_delivery._adopt_workspace_copy(_upload("ws-9", owner="workspace-ws-9")) is None
    assert storage.writes == []


def test_put_confirmation_hands_the_copy_to_the_repository() -> None:
    class RecordingRepository:
        def __init__(self) -> None:
            self.calls: list[tuple] = []

        def mark_put_applied(self, row_id, sha256, delivered_path, *, adopt=None):
            self.calls.append((row_id, sha256, delivered_path, adopt))
            return True

    repo = RecordingRepository()
    delivery = WorkspaceFileDelivery(repo, adopt=lambda row: ("workspace-ws-9", "delivered/row-1/report.md"))
    put = fc.FilePut(file_id="file-1", path=f"{ROOT}/report.md", sha256="ab" * 32)

    asyncio.run(delivery._confirm_put(_upload("ws-9"), put, DeliveryReport()))

    assert repo.calls == [("row-1", "ab" * 32, f"{ROOT}/report.md", ("workspace-ws-9", "delivered/row-1/report.md"))]


def test_a_skipped_sandbox_file_is_kept_for_the_minion_and_stored_on_the_workspace(
    repository: AgentWorkspaceRepository, workspace: AgentWorkspace
) -> None:
    turn = TurnSync(CONVERSATION, USER, repository=repository, blobs=FakeBlobs())
    notes = turn._ingest.apply(
        workspace.id, fc.EVENT_SKIPPED, {"path": f"{ROOT}/export.zip", "reason": "size", "limit": 1024}
    )

    turn._flush_minion_notes(workspace.id)

    stored = repository.take_minion_notes(workspace.id)
    assert len(notes) == 1 and "export.zip" in notes[0]
    assert stored == notes
    assert "1024" in stored[0]


def test_the_minion_notes_go_out_with_the_next_message_and_only_once(
    repository: AgentWorkspaceRepository, workspace: AgentWorkspace, monkeypatch
) -> None:
    note = "export.zip was not synced: it is over the 1024-byte sync limit"
    repository.add_minion_notes(workspace.id, [note])

    async def no_files(self, ops, workspace_id, cursor=None):
        return DeliveryReport()

    monkeypatch.setattr(WorkspaceFileDelivery, "run", no_files)
    user = SimpleNamespace(id=USER)

    first = asyncio.run(deliver_before_message(MagicMock(), user, "session-1", CONVERSATION, "analyse it"))
    second = asyncio.run(deliver_before_message(MagicMock(), user, "session-1", CONVERSATION, "again"))

    assert notes_of(first) == [note]
    assert first.parts[0].text == "analyse it"
    assert notes_of(second) == []
