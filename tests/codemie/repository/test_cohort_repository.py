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

"""Cohort repository against a real (sqlite) database."""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from codemie.repository.cohort_repository import CohortRepository
from codemie.rest_api.models.cohort import (
    Cohort,
    CohortMember,
    CohortModelAssignment,
    CohortStatus,
)


@pytest_asyncio.fixture
async def engine():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _attach(dbapi_connection, _record):
        dbapi_connection.execute("ATTACH DATABASE ':memory:' AS codemie")
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    def _create(connection):
        for model in (Cohort, CohortMember, CohortModelAssignment):
            model.__table__.create(connection)

    async with engine.begin() as conn:
        await conn.run_sync(_create)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def session(engine):
    async with AsyncSession(engine, expire_on_commit=False) as s:
        yield s


@pytest.fixture
def repo():
    return CohortRepository()


@pytest.mark.asyncio
async def test_name_differing_only_by_case_is_rejected(repo, session):
    await repo.create(session, "Alpha")

    with pytest.raises(IntegrityError):
        await repo.create(session, "ALPHA")


@pytest.mark.asyncio
async def test_create_starts_in_creating_with_zero_members(repo, session):
    cohort = await repo.create(session, "Alpha")

    fetched = await repo.get(session, cohort.id)
    assert fetched.status == CohortStatus.CREATING
    assert fetched.member_count == 0


@pytest.mark.asyncio
async def test_delete_cascades_to_members(repo, session):
    cohort = await repo.create(session, "Alpha")
    await repo.add_members_batch(session, cohort.id, ["a@x.com", "b@x.com"])

    assert await repo.delete(session, cohort.id) is True

    count = (await session.execute(text("SELECT count(*) FROM codemie.cohort_member"))).scalar_one()
    assert count == 0
    assert await repo.get(session, cohort.id) is None


@pytest.mark.asyncio
async def test_mark_ready_only_applies_while_creating(repo, session):
    cohort = await repo.create(session, "Alpha")
    await repo.add_members_batch(session, cohort.id, ["a@x.com"])

    assert await repo.mark_ready(session, cohort.id, 1) is True
    assert await repo.mark_ready(session, cohort.id, 5) is False
    assert await repo.mark_failed(session, cohort.id, "late") is False

    fetched = await repo.get(session, cohort.id)
    assert (fetched.status, fetched.member_count) == (CohortStatus.READY, 1)


@pytest.mark.asyncio
async def test_mark_failed_records_reason(repo, session):
    cohort = await repo.create(session, "Alpha")

    assert await repo.mark_failed(session, cohort.id, "boom") is True

    fetched = await repo.get(session, cohort.id)
    assert (fetched.status, fetched.failure_reason) == (CohortStatus.FAILED, "boom")


@pytest.mark.asyncio
async def test_delete_members_clears_without_deleting_cohort(repo, session):
    cohort = await repo.create(session, "Alpha")
    await repo.add_members_batch(session, cohort.id, ["a@x.com"])

    await repo.delete_members(session, cohort.id)

    assert (await session.execute(text("SELECT count(*) FROM codemie.cohort_member"))).scalar_one() == 0
    assert await repo.get(session, cohort.id) is not None


@pytest.mark.asyncio
async def test_list_orders_by_name(repo, session):
    await repo.create(session, "beta")
    await repo.create(session, "Alpha")

    assert [c.name for c in await repo.list(session)] == ["Alpha", "beta"]


@pytest.mark.asyncio
async def test_assignment_round_trips_for_custom_id(repo, session):
    await repo.upsert_assignment(session, "custom", "cohort-1", None, ["m1"])
    await repo.upsert_assignment(session, "custom", "cohort-1", None, ["m1", "m2"])

    row = await repo.get_assignment(session, "custom", "cohort-1", None)
    assert row.models == ["m1", "m2"]
    assert len(await repo.list_assignments(session)) == 1


@pytest.mark.asyncio
async def test_assignment_round_trips_for_attribute_value(repo, session):
    await repo.upsert_assignment(session, "predefined", "country", "PL", ["m1"])
    await repo.upsert_assignment(session, "predefined", "country", "DE", ["m2"])

    assert (await repo.get_assignment(session, "predefined", "country", "PL")).models == ["m1"]
    assert await repo.get_assignment(session, "predefined", "country", "FR") is None

    assert await repo.delete_assignment(session, "predefined", "country", "PL") is True
    assert await repo.get_assignment(session, "predefined", "country", "PL") is None
    assert await repo.delete_assignment(session, "predefined", "country", "PL") is False


@pytest.mark.asyncio
async def test_concurrent_upsert_that_lost_the_insert_race_updates_instead(repo, session):
    await repo.upsert_assignment(session, "custom", "cohort-1", None, ["m1"])
    real_get = repo.get_assignment
    calls = {"n": 0}

    async def stale_first_read(*args, **kw):
        calls["n"] += 1
        return None if calls["n"] == 1 else await real_get(*args, **kw)

    repo.get_assignment = stale_first_read
    try:
        await repo.upsert_assignment(session, "custom", "cohort-1", None, ["m2"])
    finally:
        del repo.get_assignment

    assert (await repo.get_assignment(session, "custom", "cohort-1", None)).models == ["m2"]
