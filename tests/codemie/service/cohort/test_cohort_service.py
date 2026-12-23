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

"""Cohort key, resolver and listing service against a real (sqlite) database."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import Column, MetaData, String, Table, event, insert, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from codemie.core.exceptions import NotFoundException
from codemie.repository.cohort_repository import cohort_repository
from codemie.rest_api.models.cohort import (
    KIND_CUSTOM,
    KIND_PREDEFINED,
    Cohort,
    CohortMember,
    CohortModelAssignment,
    CohortStatus,
)
from codemie.rest_api.models.user_management import UserEnrichment
from codemie.service.cohort import cohort_service
from codemie.service.cohort.cohort_key import decode_predefined_id, predefined_id, resolve


def _row(email: str, **kw) -> dict:
    base = dict.fromkeys(("first_name", "last_name", "job_title", "primary_skill", "country", "job_title_group"))
    return {"email": email, "user_id": f"id-{email}", **base, **kw}


ROWS = [
    _row("a1@x.com", country="PL", job_title="Dev", primary_skill="Py"),
    _row("a2@x.com", country="PL", job_title="QA", primary_skill="Py"),
    _row("b1@x.com", country="DE", job_title="Dev", primary_skill="Java"),
    _row("e1@x.com", country="", job_title="Dev"),
]


def _create_tables(connection) -> None:
    metadata = MetaData()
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
        yield s
    await engine.dispose()


async def _seed_enrichment(session, rows=ROWS):
    users = Table("users", MetaData(), Column("id", String), Column("email", String), schema="codemie")
    await session.execute(insert(users), [{"id": r["user_id"], "email": r["email"]} for r in rows])
    await session.execute(insert(UserEnrichment.__table__), rows)
    await session.commit()


async def _ready_custom(session, name, emails):
    cohort = await cohort_repository.create(session, name)
    await cohort_repository.add_members_batch(session, cohort.id, emails)
    await cohort_repository.mark_ready(session, cohort.id, len(emails))
    return cohort


# --- cohort key -------------------------------------------------------------


def test_predefined_id_round_trips_to_the_same_key():
    cohort_id = predefined_id("country", "PL")

    assert decode_predefined_id(cohort_id) == ("country", "PL")


def test_predefined_id_is_deterministic_and_url_safe():
    assert predefined_id("country", "Česká / republika") == predefined_id("country", "Česká / republika")
    assert all(c.isalnum() or c in "._-" for c in predefined_id("country", "Česká / republika"))


@pytest.mark.parametrize("attribute,value", [("country", ""), ("country", "  "), ("city", "X")])
def test_predefined_id_rejects_empty_value_and_unknown_attribute(attribute, value):
    with pytest.raises(ValueError):
        predefined_id(attribute, value)


# --- resolver ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_predefined_id_returns_kind_and_key(session):
    resolved = await resolve(session, predefined_id("country", "PL"))

    assert (resolved.kind, resolved.key_a, resolved.key_b, resolved.cohort) == (KIND_PREDEFINED, "country", "PL", None)


@pytest.mark.asyncio
async def test_resolve_custom_id_returns_the_cohort(session):
    cohort = await cohort_repository.create(session, "Alpha")

    resolved = await resolve(session, cohort.id)

    assert (resolved.kind, resolved.key_a, resolved.key_b) == (KIND_CUSTOM, cohort.id, None)
    assert resolved.cohort.name == "Alpha"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", ["unknown-id", "p.", "p.!!!notbase64", "p.Y291bnRyeQ", ""])
async def test_resolve_unknown_or_malformed_id_is_not_found(session, bad_id):
    with pytest.raises(NotFoundException):
        await resolve(session, bad_id)


# --- listing ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_enrichment_gives_no_predefined_cohorts(session):
    result = await cohort_service.list_cohorts(session)

    assert result.items == [] and result.total == 0 and result.orphaned == []


@pytest.mark.asyncio
async def test_predefined_cohorts_skip_empty_values_and_show_common_or_mixed(session):
    await _seed_enrichment(session)

    result = await cohort_service.list_cohorts(session, types=["predefined"])

    by_id = {i.id: i for i in result.items}
    pl = by_id[predefined_id("country", "PL")]
    assert (pl.name, pl.type, pl.member_count) == ("PL", "predefined", 2)
    assert pl.attributes["country"] == "PL"
    assert pl.attributes["primary_skill"] == "Py"
    assert pl.attributes["job_title"] == cohort_service.MIXED
    assert not any(i.name.strip() == "" for i in result.items)
    assert predefined_id("job_title", "Dev") in by_id
    assert predefined_id("job_title", "Dev") != predefined_id("country", "Dev")


@pytest.mark.asyncio
async def test_list_merges_custom_and_predefined_sorted_by_name_then_id_and_paged(session):
    await _seed_enrichment(session)
    await _ready_custom(session, "Alpha", ["a1@x.com", "a2@x.com"])

    everything = await cohort_service.list_cohorts(session, per_page=100)
    names = [i.name for i in everything.items]
    assert names == sorted(names, key=str.casefold)
    assert everything.total == len(everything.items)

    second = await cohort_service.list_cohorts(session, page=1, per_page=2)
    assert [i.id for i in second.items] == [i.id for i in everything.items[2:4]]
    assert second.total == everything.total


@pytest.mark.asyncio
async def test_custom_cohort_attributes_show_common_value_or_mixed(session):
    await _seed_enrichment(session)
    await _ready_custom(session, "Alpha", ["a1@x.com", "a2@x.com"])

    result = await cohort_service.list_cohorts(session, types=["custom"])

    (item,) = result.items
    assert item.type == "custom" and item.member_count == 2
    assert item.attributes["country"] == "PL"
    assert item.attributes["job_title"] == cohort_service.MIXED


@pytest.mark.asyncio
async def test_list_filters_by_attribute_values_and_type(session):
    await _seed_enrichment(session)
    await _ready_custom(session, "Alpha", ["a1@x.com", "a2@x.com"])

    result = await cohort_service.list_cohorts(session, filters={"country": ["PL"]}, per_page=100)

    # predefined cohorts whose members all share country PL match too (common value)
    assert {i.name for i in result.items} == {"Alpha", "PL", "QA", "Py"}


@pytest.mark.asyncio
async def test_list_carries_models_and_reports_orphaned_assignments_separately(session):
    await _seed_enrichment(session)
    await cohort_repository.upsert_assignment(session, KIND_PREDEFINED, "country", "PL", ["gpt"])
    await cohort_repository.upsert_assignment(session, KIND_PREDEFINED, "country", "Gone", ["claude"])

    result = await cohort_service.list_cohorts(session, types=["predefined"], per_page=100)

    pl = next(i for i in result.items if i.id == predefined_id("country", "PL"))
    assert pl.models == ["gpt"]
    assert [(o.id, o.attribute, o.value, o.models) for o in result.orphaned] == [
        (predefined_id("country", "Gone"), "country", "Gone", ["claude"])
    ]
    assert all(i.name != "Gone" for i in result.items)


@pytest.mark.asyncio
async def test_list_searches_the_name_case_insensitively(session):
    await _seed_enrichment(session)
    await _ready_custom(session, "Alpha team", ["a1@x.com"])

    result = await cohort_service.list_cohorts(session, q="  TEAM ", per_page=100)

    assert [i.name for i in result.items] == ["Alpha team"] and result.total == 1


@pytest.mark.asyncio
async def test_list_gives_the_distinct_values_behind_each_mixed_attribute(session):
    await _seed_enrichment(session)
    await _ready_custom(session, "Alpha", ["a1@x.com", "a2@x.com", "b1@x.com"])

    result = await cohort_service.list_cohorts(session, per_page=100)

    by_id = {i.id: i for i in result.items}
    alpha = next(i for i in result.items if i.name == "Alpha")
    assert alpha.mixed_values == {"country": ["DE", "PL"], "job_title": ["Dev", "QA"], "primary_skill": ["Java", "Py"]}
    # the blank country of e1 is not a value
    dev = by_id[predefined_id("job_title", "Dev")]
    assert dev.mixed_values["country"] == ["DE", "PL"]
    assert "job_title" not in dev.mixed_values
    assert by_id[predefined_id("country", "DE")].mixed_values == {}


@pytest.mark.asyncio
async def test_list_rejects_unknown_filter_attribute(session):
    with pytest.raises(ValueError):
        await cohort_service.list_cohorts(session, filters={"city": ["X"]})


# --- single cohort ----------------------------------------------------------


@pytest.mark.asyncio
async def test_get_cohort_returns_a_custom_cohort_in_its_list_shape(session):
    await _seed_enrichment(session)
    cohort = await _ready_custom(session, "Alpha", ["a1@x.com", "a2@x.com"])
    await _ready_custom(session, "Beta", ["b1@x.com"])
    await cohort_repository.upsert_assignment(session, KIND_CUSTOM, cohort.id, None, ["gpt"])

    item = await cohort_service.get_cohort(session, cohort.id)

    assert (item.id, item.name, item.type, item.member_count, item.status) == (
        cohort.id,
        "Alpha",
        "custom",
        2,
        "Ready",
    )
    assert item.attributes["country"] == "PL"
    assert item.attributes["job_title"] == cohort_service.MIXED
    assert item.models == ["gpt"]


@pytest.mark.asyncio
async def test_get_cohort_returns_a_predefined_cohort_in_its_list_shape(session):
    await _seed_enrichment(session)
    pl = predefined_id("country", "PL")
    await cohort_repository.upsert_assignment(session, KIND_PREDEFINED, "country", "PL", ["gpt"])

    item = await cohort_service.get_cohort(session, pl)

    listed = next(i for i in (await cohort_service.list_cohorts(session, per_page=100)).items if i.id == pl)
    assert item == listed
    assert (item.name, item.type, item.member_count, item.models) == ("PL", "predefined", 2, ["gpt"])


@pytest.mark.asyncio
async def test_get_cohort_reads_a_creating_cohort_past_timeout_as_failed(session):
    cohort = await cohort_repository.create(session, "Alpha")
    await session.execute(
        update(Cohort).where(Cohort.id == cohort.id).values(created_at=datetime.utcnow() - timedelta(minutes=30))
    )
    await session.commit()

    item = await cohort_service.get_cohort(session, cohort.id)

    assert (item.status, item.failure_reason) == ("Failed", "interrupted")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_id", ["unknown-id", "p.!!!notbase64"])
async def test_get_cohort_unknown_id_is_not_found(session, bad_id):
    with pytest.raises(NotFoundException):
        await cohort_service.get_cohort(session, bad_id)


# --- interrupted creation ---------------------------------------------------


@pytest.mark.asyncio
async def test_creating_older_than_timeout_reads_failed_interrupted(session):
    cohort = await cohort_repository.create(session, "Alpha")
    old = datetime.utcnow() - timedelta(minutes=16)

    status, reason = cohort_service.effective_status(cohort, now=old + timedelta(minutes=16), timeout_minutes=15)
    assert (status, reason) == (CohortStatus.CREATING.value, None)

    cohort.created_at = old
    status, reason = cohort_service.effective_status(cohort, timeout_minutes=15)
    assert (status, reason) == (CohortStatus.FAILED.value, "interrupted")


@pytest.mark.asyncio
async def test_effective_status_keeps_ready_and_failed_as_stored(session):
    cohort = await cohort_repository.create(session, "Alpha")
    cohort.created_at = datetime.utcnow() - timedelta(hours=5)
    cohort.status = CohortStatus.READY.value
    assert cohort_service.effective_status(cohort)[0] == "Ready"
    cohort.status = CohortStatus.FAILED.value
    cohort.failure_reason = "boom"
    assert cohort_service.effective_status(cohort) == ("Failed", "boom")


@pytest.mark.asyncio
async def test_listed_creating_cohort_past_timeout_reads_failed(session):
    cohort = await cohort_repository.create(session, "Alpha")
    await session.execute(
        update(Cohort).where(Cohort.id == cohort.id).values(created_at=datetime.utcnow() - timedelta(minutes=30))
    )
    await session.commit()

    result = await cohort_service.list_cohorts(session, types=["custom"])

    assert (result.items[0].status, result.items[0].failure_reason) == ("Failed", "interrupted")
