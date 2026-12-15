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

"""aget_users_by_ids against a real PostgreSQL (EPMCDME-18912).

Soft-deleted users are excluded, deactivated users are included, and non-UUID ids are ignored, including a
row whose own id is not a UUID. Each test runs in a throwaway schema that is dropped afterwards. Needs
``HOSTED_TEST_DATABASE_URL`` pointing at an isolated PostgreSQL database; skipped otherwise.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from codemie.repository.user_repository import user_repository
from codemie.rest_api.models.user_management import UserDB

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)


@pytest.fixture
def schema_name():
    return f"creator_names_{uuid.uuid4().hex[:12]}"


@pytest.fixture
def sync_engine(schema_name):
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])

    @event.listens_for(engine, "connect")
    def _search_path(dbapi_connection, _record):
        with dbapi_connection.cursor() as cursor:
            cursor.execute(f"SET search_path TO {schema_name}")

    with engine.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema_name}"))
    UserDB.__table__.create(bind=engine)
    yield engine
    with engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA {schema_name} CASCADE"))
    engine.dispose()


@pytest.fixture
def async_session_factory(schema_name):
    url = make_url(os.environ["HOSTED_TEST_DATABASE_URL"]).set(drivername="postgresql+asyncpg")
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema_name}})
    factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield factory
    engine.sync_engine.dispose()


def _user(user_id: str, username: str, *, name: str | None = None, deleted: bool = False, active: bool = True):
    return UserDB(
        id=user_id,
        username=username,
        email=f"{username}@example.com",
        name=name,
        is_active=active,
        deleted_at=datetime(2026, 1, 1, tzinfo=UTC) if deleted else None,
    )


@pytest.mark.asyncio
async def test_aget_users_by_ids_excludes_soft_deleted_keeps_deactivated_and_ignores_non_uuid(
    sync_engine, async_session_factory
):
    active_id = str(uuid.uuid4())
    deactivated_id = str(uuid.uuid4())
    deleted_id = str(uuid.uuid4())
    legacy_row_id = "legacy-not-a-uuid"

    with sessionmaker(bind=sync_engine)() as session:
        session.add_all(
            [
                _user(active_id, "alice", name="Alice Smith"),
                _user(deactivated_id, "bob", name="Bob Inactive", active=False),
                _user(deleted_id, "carol", name="Carol Gone", deleted=True),
                _user(legacy_row_id, "legacy", name="Legacy Row"),
            ]
        )
        session.commit()

    requested = {active_id, deactivated_id, deleted_id, legacy_row_id, "dana@example.com"}
    async with async_session_factory() as session:
        users = await user_repository.aget_users_by_ids(session, requested)

    assert set(users) == {active_id, deactivated_id}
    assert users[deactivated_id].is_active is False
    assert users[active_id].name == "Alice Smith"


@pytest.mark.asyncio
async def test_aget_users_by_ids_with_only_non_uuid_ids_returns_empty(sync_engine, async_session_factory):
    async with async_session_factory() as session:
        users = await user_repository.aget_users_by_ids(session, {"dana@example.com", "legacy-not-a-uuid"})

    assert users == {}


def _seed(sync_engine, rows):
    with sessionmaker(bind=sync_engine)() as session:
        session.add_all(rows)
        session.commit()


@pytest.mark.asyncio
async def test_exact_ids_returns_non_uuid_local_user_with_name(sync_engine, async_session_factory):
    _seed(sync_engine, [_user("local-dev-user", "devuser", name="Local Developer")])

    async with async_session_factory() as session:
        users = await user_repository.aget_users_by_exact_ids(session, {"local-dev-user", "dana@example.com"})

    assert set(users) == {"local-dev-user"}
    assert users["local-dev-user"].name == "Local Developer"


@pytest.mark.asyncio
async def test_exact_ids_excludes_soft_deleted_non_uuid_user(sync_engine, async_session_factory):
    _seed(sync_engine, [_user("local-gone-user", "gone", name="Gone", deleted=True)])

    async with async_session_factory() as session:
        users = await user_repository.aget_users_by_exact_ids(session, {"local-gone-user"})

    assert users == {}


@pytest.mark.asyncio
async def test_exact_ids_returns_deactivated_non_uuid_user(sync_engine, async_session_factory):
    _seed(sync_engine, [_user("local-inactive-user", "inactive", name="Inactive", active=False)])

    async with async_session_factory() as session:
        users = await user_repository.aget_users_by_exact_ids(session, {"local-inactive-user"})

    assert set(users) == {"local-inactive-user"}
    assert users["local-inactive-user"].is_active is False


@pytest.mark.asyncio
async def test_exact_ids_does_not_match_an_email_that_belongs_to_another_user_id(sync_engine, async_session_factory):
    """_user() stores email as <username>@example.com, so this row's email is carol@example.com but its id is not."""
    _seed(sync_engine, [_user(str(uuid.uuid4()), "carol", name="Carol")])

    async with async_session_factory() as session:
        users = await user_repository.aget_users_by_exact_ids(session, {"carol@example.com"})

    assert users == {}
