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

"""Interaction repository: one record per (application, user), latest open wins, opens are counted, reads batched."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from codemie.repository.hosted_applications import usage_repository

INSERT_APP = text(
    "INSERT INTO hosted_applications (id, project, created_by, name, description, created_at, updated_at) "
    "VALUES (:id, 'demo', CAST('{\"id\": \"owner\"}' AS jsonb), 'App', 'Sample', now(), now())"
)

T0 = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)


async def application(connection):
    app_id = uuid4()
    await connection.execute(INSERT_APP, {"id": app_id})
    return app_id


async def make_app(engine):
    async with engine.begin() as connection:
        return await application(connection)


@pytest.mark.asyncio
async def test_first_open_creates_the_record_and_a_later_open_raises_it(database):
    engine, _ = database
    app = await make_app(engine)
    async with AsyncSession(engine) as session, session.begin():
        await usage_repository.record_open(session, app, "viewer", T0)
        assert await usage_repository.all_time(session, [app]) == {app: (1, T0)}
        await usage_repository.record_open(session, app, "viewer", T0 + timedelta(hours=2))
        assert await usage_repository.all_time(session, [app]) == {app: (1, T0 + timedelta(hours=2))}


@pytest.mark.asyncio
async def test_an_earlier_open_never_moves_the_record_back(database):
    engine, _ = database
    app = await make_app(engine)
    async with AsyncSession(engine) as session, session.begin():
        await usage_repository.record_open(session, app, "viewer", T0)
        await usage_repository.record_open(session, app, "viewer", T0 - timedelta(days=3))
        assert await usage_repository.all_time(session, [app]) == {app: (1, T0)}


@pytest.mark.asyncio
async def test_counts_are_per_application_and_come_from_one_statement(database):
    engine, _ = database
    first, second, unused = await make_app(engine), await make_app(engine), await make_app(engine)
    async with AsyncSession(engine) as session, session.begin():
        for user in ("a", "b", "a"):
            await usage_repository.record_open(session, first, user, T0)
        await usage_repository.record_open(session, second, "a", T0 + timedelta(days=1))
        executed = []

        def record(connection, cursor, statement, *args):
            executed.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", record)
        try:
            counts = await usage_repository.unique_user_counts(session, [first, second, unused])
            all_time = await usage_repository.all_time(session, [first, second, unused])
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert counts == {first: 2, second: 1}
    assert all_time == {first: (2, T0), second: (1, T0 + timedelta(days=1))}
    assert len(executed) == 2, executed


@pytest.mark.asyncio
async def test_no_applications_means_no_query(database):
    engine, _ = database
    async with AsyncSession(engine) as session, session.begin():
        assert await usage_repository.unique_user_counts(session, []) == {}
        assert await usage_repository.all_time(session, []) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("persona", "manageable"),
    [
        ("admin", {"a1": True, "a2": True, "b1": True}),
        ("auditor", {"a1": False, "a2": False, "b1": False}),
        ("padmin_a", {"a1": True, "a2": True, "b1": False}),
        ("owner_a", {"a1": True, "a2": False, "b1": False}),
        ("member_a", {"a1": False, "a2": False, "b1": False}),
    ],
)
async def test_page_details_tell_what_the_viewer_manages_in_one_statement(database, persona, manageable):
    from tests.codemie.core.hosted_applications.test_usage_scope import seed

    engine, _ = database
    names = await seed(engine)
    executed = []

    def record(connection, cursor, statement, *args):
        executed.append(statement)

    async with AsyncSession(engine) as session:
        event.listen(engine.sync_engine, "before_cursor_execute", record)
        try:
            details = await usage_repository.page_details(session, persona, list(names))
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", record)

    assert len(executed) == 1, executed
    # a3 is purging, so it is not returned for anyone
    assert {names[app_id]: row.manageable for app_id, row in details.items()} == manageable
    assert {row.name for row in details.values()} == {"a1", "a2", "b1"}
    assert {row.project for row in details.values()} == {"a", "b"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("persona", "readable"),
    [
        ("admin", {"a1": True, "a2": True, "b1": True}),
        ("padmin_a", {"a1": True, "a2": True, "b1": True}),
        ("owner_a", {"a1": True, "a2": False, "b1": True}),
        ("member_a", {"a1": True, "a2": False, "b1": True}),
        ("auditor", {"a1": True, "a2": False, "b1": True}),
    ],
)
async def test_page_details_tell_what_the_viewer_may_read_so_a_private_app_is_not_one_they_may_open(
    database, persona, readable
):
    from tests.codemie.core.hosted_applications.test_usage_scope import seed

    engine, _ = database
    names = await seed(engine)
    async with engine.begin() as connection:  # a2 stops being shared: only its managers and grant holders read it
        await connection.execute(
            text("UPDATE hosted_applications SET shared = false, is_global = false WHERE name = 'a2'")
        )

    async with AsyncSession(engine) as session:
        details = await usage_repository.page_details(session, persona, list(names))

    assert {names[app_id]: row.readable for app_id, row in details.items()} == readable


@pytest.mark.asyncio
async def test_page_details_without_ids_asks_nothing(database):
    engine, _ = database
    async with AsyncSession(engine) as session:
        assert await usage_repository.page_details(session, "admin", []) == {}
