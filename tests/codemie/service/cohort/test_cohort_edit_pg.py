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

"""Editing a cohort against a real PostgreSQL: row locks, isolation and the member list query (EPMCDME-19241).

Each test runs in throwaway schemas that are dropped afterwards. Needs ``HOSTED_TEST_DATABASE_URL`` pointing at an
isolated PostgreSQL database; skipped otherwise.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import Column, MetaData, String, Table, insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from codemie.core.exceptions import NotFoundException
from codemie.repository.cohort_repository import cohort_repository
from codemie.repository.user_enrichment_repository import user_enrichment_repository
from codemie.rest_api.models.cohort import KIND_CUSTOM, Cohort, CohortMember, CohortModelAssignment
from codemie.rest_api.models.user_management import UserDB, UserEnrichment
from codemie.service.cohort import cohort_service
from codemie.service.cohort.cohort_service import CohortSelection

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

WAIT_SECONDS = 10


def _create_tables(connection) -> None:
    metadata = MetaData()
    UserDB.__table__.to_metadata(metadata)
    Table(
        "users",
        metadata,
        Column("id", String, primary_key=True),
        Column("email", String, unique=True),
        schema="codemie",
    )
    for model in (UserEnrichment, Cohort, CohortMember, CohortModelAssignment):
        model.__table__.to_metadata(metadata)
    metadata.create_all(connection)


@pytest_asyncio.fixture
async def engine():
    name = f"cohort_edit_{uuid.uuid4().hex[:12]}"
    schemas = {"codemie": name, None: f"{name}_app"}
    url = make_url(os.environ["HOSTED_TEST_DATABASE_URL"]).set(drivername="postgresql+asyncpg")
    engine = create_async_engine(
        url,
        execution_options={"schema_translate_map": dict(schemas)},
        connect_args={"server_settings": {"application_name": name}},
    )
    async with engine.begin() as conn:
        for schema in schemas.values():
            await conn.execute(text(f"CREATE SCHEMA {schema}"))
        await conn.run_sync(_create_tables)
    yield engine
    async with engine.begin() as conn:
        for schema in schemas.values():
            await conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    await engine.dispose()


async def _add_users(engine, *emails: str, country: str = "PL", **values) -> None:
    ids = [str(uuid.uuid4()) for _ in emails]
    users = [
        {"id": i, "username": e, "email": e, "is_active": True, **values} for i, e in zip(ids, emails, strict=True)
    ]
    stub = Table("users", MetaData(), Column("id", String), Column("email", String), schema="codemie")
    enrichment = [{"email": e, "user_id": i, "country": country} for i, e in zip(ids, emails, strict=True)]
    async with AsyncSession(engine) as session:
        for i in range(0, len(emails), 1000):
            await session.execute(insert(UserDB.__table__), users[i : i + 1000])
            await session.execute(insert(stub), [{"id": u["id"], "email": u["email"]} for u in users[i : i + 1000]])
            await session.execute(insert(UserEnrichment.__table__), enrichment[i : i + 1000])
        await session.commit()


async def _add_cohort(engine, *emails: str) -> str:
    cohort_id = str(uuid.uuid4())
    async with AsyncSession(engine) as session:
        session.add(Cohort(id=cohort_id, name="Team", status="Ready", member_count=len(emails)))
        await session.flush()
        for i in range(0, len(emails), 1000):
            await session.execute(
                insert(CohortMember), [{"cohort_id": cohort_id, "email": e} for e in emails[i : i + 1000]]
            )
        await session.commit()
        await cohort_repository.upsert_assignment(session, KIND_CUSTOM, cohort_id, None, ["m1"], "m1")
    return cohort_id


async def _edit(engine, cohort_id, *, filters=None, exceptions=(), chosen=()):
    async with AsyncSession(engine) as session:
        selection = CohortSelection(filters or {}, list(exceptions), list(chosen))
        return await cohort_service.edit_cohort(session, cohort_id, selection)


async def _delete(engine, cohort_id) -> None:
    async with AsyncSession(engine) as session:
        await cohort_service.delete_cohort(session, cohort_id)


async def _members(engine, cohort_id) -> list[str]:
    async with AsyncSession(engine) as session:
        return sorted(await cohort_repository.member_emails(session, cohort_id))


async def _stored_cohort(engine, cohort_id) -> tuple[str, int] | None:
    async with AsyncSession(engine) as session:
        row = (await session.execute(select(Cohort.status, Cohort.member_count).where(Cohort.id == cohort_id))).first()
        return tuple(row) if row else None


async def _until_one_waits_for_a_lock(engine) -> None:
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE application_name = current_setting('application_name') AND wait_event_type = 'Lock'"
    )
    async with asyncio.timeout(WAIT_SECONDS), engine.connect() as conn:
        while not (await conn.execute(waiting)).scalar_one():
            await conn.rollback()
            await asyncio.sleep(0.02)


class _PauseFirstCall:
    """Wraps an async function: its first call stops after the real work until `release` is set."""

    def __init__(self, function):
        self._function = function
        self._used = False
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, *args, **kwargs):
        first, self._used = not self._used, True
        result = await self._function(*args, **kwargs)
        if first:
            self.reached.set()
            await self.release.wait()
        return result


async def _overlap(engine, method: str, first, second) -> list:
    """Run `second` while `first` holds the cohort, paused after the named repository method; return the outcomes."""
    pause = _PauseFirstCall(getattr(cohort_repository, method))
    tasks = []
    with patch.object(cohort_repository, method, new=pause):
        try:
            async with asyncio.timeout(WAIT_SECONDS):
                tasks.append(asyncio.create_task(first))
                await pause.reached.wait()
                tasks.append(asyncio.create_task(second))
                await _until_one_waits_for_a_lock(engine)
                pause.release.set()
                return await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            # A paused task keeps its locks, which would block dropping the schemas.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_two_overlapping_edits_are_both_kept(engine):
    await _add_users(engine, "a1@x.com", "a2@x.com", "a3@x.com")
    cohort_id = await _add_cohort(engine, "a1@x.com", "a2@x.com")

    outcomes = await _overlap(
        engine,
        "member_emails",
        _edit(engine, cohort_id, exceptions=["a1@x.com"]),
        _edit(engine, cohort_id, chosen=["a3@x.com"]),
    )

    assert [o.member_count for o in outcomes] == [1, 2]
    assert await _members(engine, cohort_id) == ["a2@x.com", "a3@x.com"]
    assert await _stored_cohort(engine, cohort_id) == ("Ready", 2)


@pytest.mark.asyncio
async def test_a_delete_during_an_edit_waits_and_leaves_nothing(engine):
    await _add_users(engine, "a1@x.com", "a2@x.com", "a3@x.com")
    cohort_id = await _add_cohort(engine, "a1@x.com", "a2@x.com")

    outcomes = await _overlap(
        engine,
        "member_emails",
        _edit(engine, cohort_id, exceptions=["a1@x.com"], chosen=["a3@x.com"]),
        _delete(engine, cohort_id),
    )

    assert outcomes[0].member_count == 2
    assert outcomes[1] is None
    assert await _stored_cohort(engine, cohort_id) is None
    assert await _members(engine, cohort_id) == []


@pytest.mark.asyncio
async def test_an_edit_during_a_delete_waits_and_finds_no_cohort(engine):
    await _add_users(engine, "a1@x.com", "a2@x.com")
    cohort_id = await _add_cohort(engine, "a1@x.com")

    outcomes = await _overlap(engine, "lock", _delete(engine, cohort_id), _edit(engine, cohort_id, chosen=["a2@x.com"]))

    assert outcomes[0] is None
    assert isinstance(outcomes[1], NotFoundException)
    assert await _members(engine, cohort_id) == []


@pytest.mark.asyncio
async def test_the_old_members_stay_limited_until_the_edit_is_committed(engine):
    await _add_users(engine, "a1@x.com", "a2@x.com")
    cohort_id = await _add_cohort(engine, "a1@x.com")

    async def limited(email: str) -> bool:
        async with AsyncSession(engine) as session:
            items = await cohort_service.cohorts_for_user(session, email)
        return [i.models for i in items if i.type == "custom"] == [["m1"]]

    async with AsyncSession(engine) as session, asyncio.timeout(WAIT_SECONDS):
        written, release = asyncio.Event(), asyncio.Event()
        commit = session.commit

        async def paused_commit():
            written.set()
            await release.wait()
            await commit()

        session.commit = paused_commit
        selection = CohortSelection({}, ["a1@x.com"], ["a2@x.com"])
        edit = asyncio.create_task(cohort_service.edit_cohort(session, cohort_id, selection))
        await written.wait()

        during = await limited("a1@x.com"), await limited("a2@x.com"), await _stored_cohort(engine, cohort_id)
        release.set()
        await edit

    assert during == (True, False, ("Ready", 1))
    assert (await limited("a1@x.com"), await limited("a2@x.com")) == (False, True)


@pytest.mark.asyncio
async def test_the_largest_edit_replaces_every_member(engine):
    old = [f"old{i}@x.com" for i in range(9_999)]
    new = [f"new{i}@x.com" for i in range(10_000)]
    await _add_users(engine, *old, country="DE")
    await _add_users(engine, *new, country="PL")
    cohort_id = await _add_cohort(engine, *old)

    result = await _edit(engine, cohort_id, filters={"country": ["PL"]}, exceptions=old)

    assert result.member_count == 10_000
    assert await _members(engine, cohort_id) == sorted(new)


@pytest.mark.asyncio
async def test_the_user_list_marks_members_first_and_keeps_unlisted_ones(engine):
    await _add_users(engine, "Ann@x.com", "bob@x.com", "cid@x.com")
    await _add_users(engine, "gone@x.com", is_active=False)
    await _add_users(engine, "left@x.com", is_active=False)
    cohort_id = await _add_cohort(engine, "ann@x.com", "gone@x.com", "nobody@x.com")

    async with AsyncSession(engine) as session:
        everyone = await user_enrichment_repository.search_users_for_cohort(session, cohort_id, None, {}, 0, 20)
        found = await user_enrichment_repository.search_users_for_cohort(session, cohort_id, "nobody", {}, 0, 20)
        filtered = await user_enrichment_repository.search_users_for_cohort(
            session, cohort_id, None, {"country": ["PL"]}, 0, 2
        )

    assert [(r.email, r.in_cohort) for r in everyone.rows] == [
        ("Ann@x.com", True),
        ("gone@x.com", True),
        ("nobody@x.com", True),
        ("bob@x.com", False),
        ("cid@x.com", False),
    ]
    assert (everyone.total, everyone.member_total) == (5, 3)
    assert [r.email for r in found.rows] == ["nobody@x.com"]
    assert [r.email for r in filtered.rows] == ["Ann@x.com", "gone@x.com"]
    assert (filtered.total, filtered.member_total) == (4, 2)
