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

from datetime import datetime
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, select

from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository
from codemie.rest_api.models.agent_workspace import AgentWorkspace, AgentWorkspaceFile
from tests.codemie.repository.test_agent_workspace_repository import _create_schema, _patch_engine

STAMP = datetime(2026, 1, 2, 3, 4, 5)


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


def _add_file(engine: Engine, path: str, *, deleted_at: datetime | None = None, sync_state: str = "synced") -> str:
    with Session(engine) as session:
        if session.get(AgentWorkspace, "w1") is None:
            session.add(AgentWorkspace(id="w1", conversation_id="c-w1", user_id="u1"))
        row = AgentWorkspaceFile(
            id=str(uuid4()),
            workspace_id="w1",
            path=path,
            blob_owner="workspace-w1",
            blob_name=path,
            mime_type="text/plain",
            checksum="ab",
            size=1,
            version=1,
            deleted_at=deleted_at,
            sync_state=sync_state,
        )
        session.add(row)
        session.commit()
        return row.id


def _deleted_at(engine: Engine, file_id: str):
    with Session(engine) as session:
        return session.exec(select(AgentWorkspaceFile.deleted_at).where(AgentWorkspaceFile.id == file_id)).one()


def test_soft_delete_by_id_hides_only_that_row_of_two_at_one_path(repository, sqlite_engine):
    first = _add_file(sqlite_engine, "attachments/a.xlsx")
    second = _add_file(sqlite_engine, "attachments/a.xlsx", sync_state="pending_put")

    assert repository.soft_delete_file_by_id("w1", second, STAMP) is True

    assert _deleted_at(sqlite_engine, second) == STAMP
    assert _deleted_at(sqlite_engine, first) is None


def test_soft_delete_by_id_refuses_a_row_that_is_already_deleted(repository, sqlite_engine):
    file_id = _add_file(sqlite_engine, "attachments/a.xlsx", deleted_at=datetime(2020, 1, 1))

    assert repository.soft_delete_file_by_id("w1", file_id, STAMP) is False
    assert _deleted_at(sqlite_engine, file_id) == datetime(2020, 1, 1)


def test_restore_by_id_undeletes_only_while_the_stamp_matches(repository, sqlite_engine):
    file_id = _add_file(sqlite_engine, "attachments/a.xlsx", deleted_at=STAMP)

    assert repository.restore_file_by_id("w1", file_id, datetime(2020, 1, 1)) is False
    assert _deleted_at(sqlite_engine, file_id) == STAMP

    assert repository.restore_file_by_id("w1", file_id, STAMP) is True
    assert _deleted_at(sqlite_engine, file_id) is None


def test_restore_by_id_never_touches_another_workspace(repository, sqlite_engine):
    file_id = _add_file(sqlite_engine, "attachments/a.xlsx", deleted_at=STAMP)

    assert repository.restore_file_by_id("other-workspace", file_id, STAMP) is False
    assert _deleted_at(sqlite_engine, file_id) == STAMP
