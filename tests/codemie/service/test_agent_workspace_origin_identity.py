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

"""AC8a with a delivered attachment (EPMCDME-18557, D23): the uploader's blob identity survives the move to the workspace
copy, so a deleted attachment is not listed again from message history, and not registered again by a sync."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from codemie_tools.base.file_object import FileObject
from sqlalchemy import Engine, create_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session

from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository
from codemie.rest_api.models.agent_workspace import AgentWorkspace, AgentWorkspaceFile
from codemie.service.agent_workspace_service import AgentWorkspaceService
from tests.codemie.repository.test_agent_workspace_repository import _create_schema, _patch_engine

CONVERSATION = "conv-origin"
USER = "user-origin"
UPLOAD_MIME = "text/markdown"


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


def _service(repository: AgentWorkspaceRepository) -> AgentWorkspaceService:
    service = AgentWorkspaceService.__new__(AgentWorkspaceService)
    service.repository = repository
    service.file_repository = MagicMock()
    return service


def _delivered_then_deleted(repository: AgentWorkspaceRepository, workspace: AgentWorkspace) -> None:
    """A delivered attachment whose record the user deleted: the copy is the record's blob, the upload its origin."""
    row = repository.save_file(
        AgentWorkspaceFile(
            workspace_id=workspace.id,
            path="report.md",
            blob_owner=f"workspace-{workspace.id}",
            blob_name="delivered/r1/report.md",
            mime_type=UPLOAD_MIME,
            checksum="ab" * 32,
            size=3,
            origin_blob_owner=USER,
            origin_blob_name="report.md",
            confirmed_sha256="ab" * 32,
        )
    )
    with Session(AgentWorkspaceFile.get_engine()) as session:
        stored = session.get(AgentWorkspaceFile, row.id)
        stored.deleted_at = datetime.now(UTC).replace(tzinfo=None)
        session.add(stored)
        session.commit()


def test_a_deleted_delivered_attachment_is_not_listed_again_from_its_message(
    repository: AgentWorkspaceRepository, workspace: AgentWorkspace
) -> None:
    _delivered_then_deleted(repository, workspace)
    upload_url = FileObject(name="report.md", mime_type=UPLOAD_MIME, owner=USER).to_encoded_url()
    service = _service(repository)

    with patch.object(AgentWorkspaceService, "_get_conversation_uploaded_file_urls", return_value=[upload_url]):
        listed = service._get_conversation_uploaded_files(CONVERSATION, workspace.id)

    assert listed == []


def test_the_upload_identity_is_known_to_the_sync_dedupe_through_the_origin(
    repository: AgentWorkspaceRepository, workspace: AgentWorkspace
) -> None:
    _delivered_then_deleted(repository, workspace)
    row = repository.get_file(workspace.id, "report.md", include_deleted=True)

    keys = AgentWorkspaceService._known_blob_keys(row)

    assert (USER, "report.md", UPLOAD_MIME) in keys
    assert (f"workspace-{workspace.id}", "delivered/r1/report.md", UPLOAD_MIME) in keys


def test_a_row_without_an_origin_knows_only_its_own_blob(workspace: AgentWorkspace) -> None:
    row = AgentWorkspaceFile(
        workspace_id=workspace.id,
        path="notes.md",
        blob_owner=f"workspace-{workspace.id}",
        blob_name="notes.md",
        mime_type=UPLOAD_MIME,
        checksum="cd" * 32,
        size=1,
    )

    assert AgentWorkspaceService._known_blob_keys(row) == {(f"workspace-{workspace.id}", "notes.md", UPLOAD_MIME)}
