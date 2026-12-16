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

"""Turn cards and delivered attachments under the download rules (EPMCDME-18557, D22, D23, AC3e; comments 2618638 and
2618646). A card reads through its live source record: deleting the source revokes the card for the owner and for a
share holder, and a path that comes back revives it. The user's own message attachment stays served by its author."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from codemie_tools.base.file_object import FileObject
from sqlalchemy import Engine, create_engine
from sqlmodel import Session, SQLModel

from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository
from codemie.rest_api.models.agent_workspace import AgentWorkspace, AgentWorkspaceFile
from codemie.rest_api.security.user import User
from codemie.service.file_service import download_rules
from codemie.service.file_service.download_rules import can_download

_TABLES = [AgentWorkspace.__table__, AgentWorkspaceFile.__table__]
_WORKSPACE_ID = "ws-1"
_OWNER_ID = "user-1"
_SHARE_HOLDER_ID = "user-2"
_OWNER = f"workspace-{_WORKSPACE_ID}"
_SOURCE = "reports/a.md"
_CARD = "artifacts/t1/a.md"
_SHARE = "share-token"


@pytest.fixture()
def repository() -> AgentWorkspaceRepository:
    engine: Engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine, tables=_TABLES)
    with Session(engine) as session:
        session.add(AgentWorkspace(id=_WORKSPACE_ID, conversation_id="conv-1", user_id=_OWNER_ID))
        session.commit()
    patches = [
        patch.object(AgentWorkspace, "get_engine", return_value=engine),
        patch.object(AgentWorkspaceFile, "get_engine", return_value=engine),
    ]
    for active in patches:
        active.start()
    try:
        yield AgentWorkspaceRepository()
    finally:
        for active in patches:
            active.stop()


@pytest.fixture()
def shared_conversation():
    """The share token resolves to conv-1, shared by the owner; the conversation's history has no inline link."""
    shared = SimpleNamespace(conversation_id="conv-1", shared_by_user_id=_OWNER_ID)
    with (
        patch.object(download_rules.SharedConversation, "get_by_fields", return_value=shared),
        patch.object(download_rules.Conversation, "find_by_id", return_value=MagicMock(history=[])),
    ):
        yield


def _row(path: str, blob_name: str, *, reference_path: str | None = None) -> AgentWorkspaceFile:
    return AgentWorkspaceFile(
        workspace_id=_WORKSPACE_ID,
        path=path,
        blob_owner=_OWNER,
        blob_name=blob_name,
        mime_type="text/markdown",
        checksum="ff",
        size=3,
        reference_path=reference_path,
    )


def _file(owner: str, name: str) -> FileObject:
    return FileObject(name=name, mime_type="text/markdown", owner=owner)


def _owner() -> User:
    return User(id=_OWNER_ID, username="owner", name="Owner")


def _holder() -> User:
    return User(id=_SHARE_HOLDER_ID, username="holder", name="Holder")


def test_a_turn_card_is_served_while_its_source_record_is_live(repository: AgentWorkspaceRepository) -> None:
    repository.save_file(_row(_SOURCE, _SOURCE))
    repository.save_file(_row(_CARD, _SOURCE, reference_path=_SOURCE))

    assert can_download(_file(_OWNER, _SOURCE), _owner(), None, "tok", repository) is True


def test_a_deleted_source_revokes_its_card_for_the_owner_and_a_share_holder(
    repository: AgentWorkspaceRepository, shared_conversation
) -> None:
    repository.save_file(_row(_SOURCE, _SOURCE))
    repository.save_file(_row(_CARD, _SOURCE, reference_path=_SOURCE))
    assert repository.soft_delete_file(_WORKSPACE_ID, _SOURCE) is True

    assert can_download(_file(_OWNER, _SOURCE), _owner(), None, "tok", repository) is False
    assert can_download(_file(_OWNER, _SOURCE), _holder(), _SHARE, "tok", repository) is False


def test_a_card_works_again_when_its_path_comes_back(repository: AgentWorkspaceRepository) -> None:
    repository.save_file(_row(_SOURCE, _SOURCE))
    repository.save_file(_row(_CARD, _SOURCE, reference_path=_SOURCE))
    repository.soft_delete_file(_WORKSPACE_ID, _SOURCE)

    revived = repository.get_file(_WORKSPACE_ID, _SOURCE, include_deleted=True)
    revived.deleted_at = None
    repository.save_file(revived)

    assert can_download(_file(_OWNER, _SOURCE), _owner(), None, "tok", repository) is True


def test_a_delivered_attachment_stays_with_its_author_while_its_workspace_copy_is_refused(
    repository: AgentWorkspaceRepository,
) -> None:
    """D23: the upload stays on the user's message (Rule A, its author), the workspace copy is the record's blob."""
    upload = FileObject(name="report.md", mime_type="text/markdown", owner=_OWNER_ID)
    copy_name = "delivered/r1/report.md"
    record = _row("report.md", copy_name)
    record.origin_blob_owner = _OWNER_ID
    record.origin_blob_name = "report.md"
    repository.save_file(record)

    assert can_download(upload, _owner(), None, "tok", repository) is True
    assert can_download(_file(_OWNER, copy_name), _owner(), None, "tok", repository) is True

    repository.soft_delete_file(_WORKSPACE_ID, "report.md")

    assert can_download(upload, _owner(), None, "tok", repository) is True
    assert can_download(_file(_OWNER, copy_name), _owner(), None, "tok", repository) is False
