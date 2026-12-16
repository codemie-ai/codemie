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

"""D22 with a real session: a soft-deleted workspace file's link is refused, and serves again once its path returns."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch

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
_USER_ID = "user-1"
_OWNER = f"workspace-{_WORKSPACE_ID}"


@pytest.fixture()
def repository() -> AgentWorkspaceRepository:
    engine: Engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine, tables=_TABLES)
    with Session(engine) as session:
        session.add(AgentWorkspace(id=_WORKSPACE_ID, conversation_id="conv-1", user_id=_USER_ID))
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


def _row(path: str, blob_name: str) -> AgentWorkspaceFile:
    return AgentWorkspaceFile(
        workspace_id=_WORKSPACE_ID,
        path=path,
        blob_owner=_OWNER,
        blob_name=blob_name,
        mime_type="text/plain",
        checksum="ff",
        size=3,
    )


def _link(blob_name: str) -> FileObject:
    return FileObject(name=blob_name, mime_type="text/plain", owner=_OWNER)


def test_owner_link_is_refused_after_delete_and_served_again_when_the_path_returns(
    repository: AgentWorkspaceRepository,
) -> None:
    user = User(id=_USER_ID, username="u", name="U")
    repository.save_file(_row("notes/a.txt", "notes/a.txt"))
    assert can_download(_link("notes/a.txt"), user, None, "tok", repository) is True

    assert repository.soft_delete_file(_WORKSPACE_ID, "notes/a.txt") is True
    assert can_download(_link("notes/a.txt"), user, None, "tok", repository) is False

    revived = repository.get_file(_WORKSPACE_ID, "notes/a.txt", include_deleted=True)
    revived.deleted_at = None
    repository.save_file(revived)
    assert can_download(_link("notes/a.txt"), user, None, "tok", repository) is True


def test_deleted_row_is_still_visible_to_the_unfiltered_lookup(repository: AgentWorkspaceRepository) -> None:
    row = _row("notes/b.txt", "notes/b.txt")
    row.deleted_at = datetime.now()
    repository.save_file(row)

    assert repository.find_by_blob(_WORKSPACE_ID, _OWNER, "notes/b.txt") is not None
    assert repository.find_live_by_blob(_WORKSPACE_ID, _OWNER, "notes/b.txt") is None


def test_a_source_blob_is_refused_when_the_live_row_has_another_mime_type(
    repository: AgentWorkspaceRepository, monkeypatch
) -> None:
    """Rule D2 goes through the live-record helper, so the mime check applies to a source blob too (CR-024)."""
    monkeypatch.setattr(download_rules, "is_source_owned_blob_ref", lambda file_object: True)
    user = User(id=_USER_ID, username="u", name="U")
    row = _row("skills/x.md", "skills/x.md")
    row.blob_owner = "source-owner"
    repository.save_file(row)

    as_text = FileObject(name="skills/x.md", mime_type="text/plain", owner="source-owner")
    as_pdf = FileObject(name="skills/x.md", mime_type="application/pdf", owner="source-owner")

    assert can_download(as_text, user, None, "tok", repository) is True
    assert can_download(as_pdf, user, None, "tok", repository) is False
