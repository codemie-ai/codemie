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

"""Custom cohort creation and polling against a real (sqlite) database (EPMCDME-19240)."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import Column, MetaData, String, Table, event, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from codemie.configs.llm_config import LLMModel
from codemie.core.exceptions import NotFoundException
from codemie.repository.cohort_repository import cohort_repository
from codemie.rest_api.models.cohort import Cohort, CohortMember, CohortModelAssignment
from codemie.rest_api.models.user_management import UserDB, UserEnrichment
from codemie.service.cohort import cohort_service
from codemie.service.cohort.cohort_service import CohortValidationError, DuplicateCohortNameError


def _row(email: str, **kw) -> dict:
    base = dict.fromkeys(("first_name", "last_name", "job_title", "primary_skill", "country", "job_title_group"))
    return {"email": email, "user_id": f"id-{email}", **base, **kw}


ROWS = [
    _row("a1@x.com", country="PL"),
    _row("a2@x.com", country="PL"),
    _row("a3@x.com", country="PL"),
    _row("b1@x.com", country="DE"),
]


# A platform user Enrichment has no row for: listed and choosable by hand, never matched by a filter.
PLAIN_USER = {"id": "id-plain@x.com", "username": "plain", "email": "plain@x.com"}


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
    UserEnrichment.__table__.to_metadata(metadata)
    for model in (Cohort, CohortMember, CohortModelAssignment):
        model.__table__.to_metadata(metadata)
    metadata.create_all(connection)


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _attach(dbapi_connection, _record):
        dbapi_connection.execute("ATTACH DATABASE ':memory:' AS codemie")
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(_create_tables)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        users = Table("users", MetaData(), Column("id", String), Column("email", String), schema="codemie")
        await s.execute(insert(users), [{"id": r["user_id"], "email": r["email"]} for r in ROWS])
        platform_users = [{"id": r["user_id"], "username": r["email"], "email": r["email"]} for r in ROWS]
        await s.execute(insert(UserDB.__table__), [*platform_users, PLAIN_USER])
        await s.execute(insert(UserEnrichment.__table__), ROWS)
        await s.commit()
        yield s
    await engine.dispose()


async def _members(session, cohort_id) -> list[str]:
    result = await session.execute(select(CohortMember.email).where(CohortMember.cohort_id == cohort_id))
    return sorted(result.scalars().all())


async def _create(session, name="Team", filters=None, exceptions=None, chosen=None, **kw):
    selection = cohort_service.CohortSelection(filters or {}, exceptions or [], chosen or [])
    return await cohort_service.create_cohort(session, name, selection, **kw)


# --- validation -------------------------------------------------------------


@pytest.mark.asyncio
async def test_duplicate_custom_name_differing_by_case_is_rejected_and_nothing_stored(session):
    await _create(session, "Alpha", chosen=["a1@x.com"])

    with pytest.raises(DuplicateCohortNameError):
        await _create(session, "ALPHA", chosen=["a2@x.com"])

    assert [c.name for c in await cohort_repository.list(session)] == ["Alpha"]


@pytest.mark.asyncio
async def test_name_equal_to_a_current_predefined_value_is_rejected_case_insensitively(session):
    with pytest.raises(DuplicateCohortNameError):
        await _create(session, "pl", chosen=["a1@x.com"])

    assert await cohort_repository.list(session) == []


@pytest.mark.asyncio
async def test_selection_resolving_to_zero_users_is_rejected(session):
    with pytest.raises(CohortValidationError):
        await _create(session, filters={"country": ["PL"]}, exceptions=["a1@x.com", "a2@x.com", "a3@x.com"])

    assert await cohort_repository.list(session) == []


@pytest.mark.asyncio
async def test_unknown_chosen_ids_are_rejected(session):
    with pytest.raises(CohortValidationError):
        await _create(session, chosen=["a1@x.com", "ghost@x.com"])

    assert await cohort_repository.list(session) == []


@pytest.mark.asyncio
async def test_platform_user_without_enrichment_can_be_chosen(session):
    cohort = await _create(session, chosen=["Plain@x.com"])
    await cohort_service.populate_cohort(session, cohort.id, cohort_service.CohortSelection({}, [], ["Plain@x.com"]))

    assert await _members(session, cohort.id) == ["plain@x.com"]


@pytest.mark.asyncio
async def test_selection_over_the_maximum_is_rejected(session):
    with pytest.raises(CohortValidationError):
        await _create(session, filters={"country": ["PL"]}, max_selection=2)

    assert await cohort_repository.list(session) == []


@pytest.mark.asyncio
async def test_unsupported_filter_attribute_is_rejected(session):
    with pytest.raises(CohortValidationError):
        await _create(session, filters={"city": ["X"]})


@pytest.mark.asyncio
async def test_valid_request_returns_creating_at_once_without_members(session):
    cohort = await _create(session, filters={"country": ["PL"]}, chosen=["b1@x.com"])

    assert cohort.status == "Creating"
    assert await _members(session, cohort.id) == []


# --- background population --------------------------------------------------


@pytest.mark.asyncio
async def test_populate_resolves_filters_minus_exceptions_plus_chosen_and_marks_ready(session):
    cohort = await _create(
        session, filters={"country": ["PL"]}, exceptions=["A1@x.com"], chosen=["b1@X.com", "a2@x.com"]
    )

    selection = cohort_service.CohortSelection({"country": ["PL"]}, ["A1@x.com"], ["b1@X.com", "a2@x.com"])
    await cohort_service.populate_cohort(session, cohort.id, selection, batch_size=2)

    stored = await cohort_repository.get(session, cohort.id)
    await session.refresh(stored)
    assert stored.status == "Ready"
    assert stored.member_count == 3
    assert await _members(session, cohort.id) == ["a2@x.com", "a3@x.com", "b1@x.com"]


@pytest.mark.asyncio
async def test_error_mid_batch_leaves_zero_members_and_failed_with_reason(session):
    cohort = await _create(session, filters={"country": ["PL"]})
    cid = cohort.id
    real = cohort_repository.add_members_batch
    calls = {"n": 0}

    async def flaky(s, cohort_id, emails):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom")
        await real(s, cohort_id, emails)

    with patch.object(cohort_repository, "add_members_batch", new=flaky):
        await cohort_service.populate_cohort(
            session, cid, cohort_service.CohortSelection({"country": ["PL"]}, [], []), batch_size=2
        )

    stored = await cohort_repository.get(session, cid)
    await session.refresh(stored)
    assert stored.status == "Failed"
    assert stored.failure_reason
    assert await _members(session, cid) == []


@pytest.mark.asyncio
async def test_cohort_deleted_during_creation_stays_deleted(session):
    cohort = await _create(session, filters={"country": ["PL"]})
    await cohort_repository.delete(session, cohort.id)

    await cohort_service.populate_cohort(
        session, cohort.id, cohort_service.CohortSelection({"country": ["PL"]}, [], []), batch_size=2
    )

    assert await cohort_repository.get(session, cohort.id) is None


# --- polling ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_cohort_status_reports_ready_with_member_count(session):
    cohort = await _create(session, chosen=["a1@x.com"])
    await cohort_service.populate_cohort(session, cohort.id, cohort_service.CohortSelection({}, [], ["a1@x.com"]))

    result = await cohort_service.get_cohort_status(session, cohort.id)

    assert (result.status, result.member_count, result.failure_reason) == ("Ready", 1, None)


@pytest.mark.asyncio
async def test_get_cohort_status_unknown_id_is_not_found(session):
    with pytest.raises(NotFoundException):
        await cohort_service.get_cohort_status(session, "missing")


@pytest.mark.asyncio
async def test_interrupted_creating_reads_failed_and_partial_members_are_deleted(session):
    cohort = await _create(session, chosen=["a1@x.com"])
    await cohort_repository.add_members_batch(session, cohort.id, ["a1@x.com"])
    await session.execute(
        update(Cohort).where(Cohort.id == cohort.id).values(created_at=datetime.utcnow() - timedelta(hours=1))
    )
    await session.commit()

    result = await cohort_service.get_cohort_status(session, cohort.id, timeout_minutes=15)

    assert (result.status, result.failure_reason) == ("Failed", "interrupted")
    assert await _members(session, cohort.id) == []


# --- review fixes -----------------------------------------------------------


@pytest.mark.asyncio
async def test_too_many_selection_entries_rejected_before_resolving(session):
    with patch.object(cohort_service, "_resolve_emails") as resolve, pytest.raises(CohortValidationError):
        await _create(session, chosen=["a1@x.com", "a2@x.com"], exceptions=["a3@x.com"], max_selection=2)
    resolve.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_exception_ids_are_rejected(session):
    with pytest.raises(CohortValidationError, match="ghost@x.com"):
        await _create(session, filters={"country": ["PL"]}, exceptions=["ghost@x.com"])
    assert await cohort_repository.list(session) == []


@pytest.mark.asyncio
async def test_poll_does_not_empty_a_cohort_that_became_ready(session):
    cohort = await _create(session, chosen=["a1@x.com"])
    await cohort_repository.add_members_batch(session, cohort.id, ["a1@x.com"])
    await cohort_repository.mark_ready(session, cohort.id, 1)
    # The poll read the cohort as timed-out Creating, then the background task marked it Ready.
    stale_view = [("Failed", "interrupted"), ("Ready", None)]

    with patch.object(cohort_service, "effective_status", side_effect=stale_view):
        await cohort_service.get_cohort_status(session, cohort.id, timeout_minutes=15)

    assert await _members(session, cohort.id) == ["a1@x.com"]


@pytest.mark.asyncio
async def test_populate_stops_and_persists_failure_when_creation_timed_out(session):
    cohort = await _create(session, filters={"country": ["PL"]})
    await session.execute(
        update(Cohort).where(Cohort.id == cohort.id).values(created_at=datetime.utcnow() - timedelta(hours=1))
    )
    await session.commit()

    await cohort_service.populate_cohort(
        session, cohort.id, cohort_service.CohortSelection({"country": ["PL"]}, [], []), batch_size=2
    )

    row = (await session.execute(select(Cohort.status, Cohort.failure_reason).where(Cohort.id == cohort.id))).one()
    assert tuple(row) == ("Failed", "interrupted")
    assert await _members(session, cohort.id) == []


@pytest.mark.asyncio
async def test_populate_leaves_no_members_when_cohort_failed_mid_write(session):
    cohort = await _create(session, filters={"country": ["PL"]})
    real = cohort_repository.add_members_batch

    async def fail_after_first(s, cohort_id, emails):
        await real(s, cohort_id, emails)
        await cohort_repository.mark_failed(s, cohort_id, "interrupted")

    with patch.object(cohort_repository, "add_members_batch", new=fail_after_first):
        await cohort_service.populate_cohort(
            session, cohort.id, cohort_service.CohortSelection({"country": ["PL"]}, [], []), batch_size=10
        )

    assert await _members(session, cohort.id) == []
    status = (await session.execute(select(Cohort.status).where(Cohort.id == cohort.id))).scalar_one()
    assert status == "Failed"


@pytest.mark.asyncio
async def test_populate_fails_when_selection_grew_past_the_limit(session):
    cohort = await _create(session, filters={"country": ["PL"]})
    cid = cohort.id

    with patch.object(cohort_service.config, "COHORT_MAX_SELECTION", 1):
        await cohort_service.populate_cohort(session, cid, cohort_service.CohortSelection({"country": ["PL"]}, [], []))

    row = (await session.execute(select(Cohort.status, Cohort.failure_reason).where(Cohort.id == cid))).one()
    assert row.status == "Failed" and "maximum" in row.failure_reason
    assert await _members(session, cid) == []


@pytest.mark.asyncio
async def test_failure_reason_is_sanitised(session):
    cohort = await _create(session, filters={"country": ["PL"]})
    cid = cohort.id

    async def boom(*_a, **_k):
        raise RuntimeError("secret connection string")

    with patch.object(cohort_repository, "add_members_batch", new=boom):
        await cohort_service.populate_cohort(
            session, cid, cohort_service.CohortSelection({"country": ["PL"]}, [], []), batch_size=2
        )

    reason = (await session.execute(select(Cohort.failure_reason).where(Cohort.id == cid))).scalar_one()
    assert "secret" not in reason and "RuntimeError" in reason


@pytest.mark.asyncio
async def test_listing_persists_timed_out_creation_failure(session):
    cohort = await _create(session, chosen=["a1@x.com"])
    await cohort_repository.add_members_batch(session, cohort.id, ["a1@x.com"])
    await session.execute(
        update(Cohort).where(Cohort.id == cohort.id).values(created_at=datetime.utcnow() - timedelta(hours=1))
    )
    await session.commit()

    result = await cohort_service.list_cohorts(session, types=["custom"])

    assert [i.status for i in result.items] == ["Failed"]
    assert await _members(session, cohort.id) == []
    stored = (await session.execute(select(Cohort.status).where(Cohort.id == cohort.id))).scalar_one()
    assert stored == "Failed"


@pytest.mark.asyncio
async def test_member_and_user_search_match_user_id(session):
    rows, total = await __import__(
        "codemie.repository.user_enrichment_repository", fromlist=["x"]
    ).user_enrichment_repository.search_users(session, "id-b1", None, 0, 25)
    assert [r.email for r in rows] == ["b1@x.com"] and total == 1

    cohort = await _create(session, chosen=["a1@x.com", "b1@x.com"])
    await cohort_service.populate_cohort(
        session, cohort.id, cohort_service.CohortSelection({}, [], ["a1@x.com", "b1@x.com"])
    )
    members = await cohort_service.list_members(session, cohort.id, text="id-b1")
    assert [m.email for m in members.items] == ["b1@x.com"]


@pytest.mark.asyncio
async def test_mixed_filter_value_never_matches_mixed_cohorts():
    item = cohort_service.CohortListItem("c", "n", "custom", {"country": cohort_service.MIXED}, 2, None)
    assert cohort_service._matches(item, {"country": ["Mixed"]}) is False


@pytest.mark.asyncio
async def test_set_models_removes_assignment_when_cohort_deleted_meanwhile(session):
    cohort = await _create(session, chosen=["a1@x.com"])
    await cohort_service.populate_cohort(session, cohort.id, cohort_service.CohortSelection({}, [], ["a1@x.com"]))
    real = cohort_repository.upsert_assignment

    async def upsert_then_delete(*args, **kw):
        result = await real(*args, **kw)
        await cohort_repository.delete(session, cohort.id)
        return result

    entry = LLMModel(base_name="m", deployment_name="dep", enabled=True)
    with (
        patch.object(cohort_service, "_catalog_entry", return_value=entry),
        patch.object(cohort_repository, "upsert_assignment", new=upsert_then_delete),
        pytest.raises(NotFoundException),
    ):
        await cohort_service.set_models(session, cohort.id, ["m"], "m")

    assert await cohort_repository.list_assignments(session) == []


@pytest.mark.asyncio
async def test_by_user_tolerates_case_duplicate_enrichment_rows(session):
    users = Table("users", MetaData(), Column("id", String), Column("email", String), schema="codemie")
    await session.execute(insert(users), [{"id": "dup", "email": "A1@x.com"}])
    await session.execute(insert(UserEnrichment.__table__), [_row("A1@x.com", user_id="dup", country="PL")])
    await session.commit()

    items = await cohort_service.cohorts_for_user(session, "a1@x.com")

    assert any(i.type == "predefined" for i in items)
