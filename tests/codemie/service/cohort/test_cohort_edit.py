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

"""Editing a custom cohort against a real (sqlite) database (EPMCDME-19241)."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import Column, MetaData, String, Table, event, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from codemie.core.exceptions import NotFoundException
from codemie.repository.cohort_repository import cohort_repository
from codemie.rest_api.models.cohort import KIND_CUSTOM, Cohort, CohortMember, CohortModelAssignment
from codemie.rest_api.models.user_management import UserDB, UserEnrichment
from codemie.service.cohort import cohort_service
from codemie.service.cohort.cohort_key import predefined_id
from codemie.service.cohort.cohort_service import CohortSelection, CohortValidationError, DuplicateCohortNameError

COUNTRIES = {"a1@x.com": "PL", "a2@x.com": "PL", "a3@x.com": "PL", "b1@x.com": "DE", "b2@x.com": "DE"}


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
async def session():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _attach(dbapi_connection, _record):
        dbapi_connection.execute("ATTACH DATABASE ':memory:' AS codemie")
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(_create_tables)
    # expire_on_commit stays on, as in get_async_session.
    async with AsyncSession(engine) as s:
        users = Table("users", MetaData(), Column("id", String), Column("email", String), schema="codemie")
        await s.execute(insert(users), [{"id": e, "email": e} for e in COUNTRIES])
        await s.execute(insert(UserDB.__table__), [{"id": e, "username": e, "email": e} for e in COUNTRIES])
        await s.execute(
            insert(UserEnrichment.__table__), [{"email": e, "user_id": e, "country": c} for e, c in COUNTRIES.items()]
        )
        await s.commit()
        yield s
    await engine.dispose()


async def _cohort(session, name="Team", members=("a1@x.com", "b1@x.com"), status="Ready") -> str:
    cohort = Cohort(name=name, status=status, member_count=len(members))
    cohort_id = cohort.id
    session.add(cohort)
    await session.flush()
    session.add_all(CohortMember(cohort_id=cohort_id, email=email) for email in members)
    await session.commit()
    return cohort_id


async def _edit(session, cohort_id, name=None, filters=None, exceptions=None, chosen=None):
    selection = CohortSelection(filters or {}, exceptions or [], chosen or [])
    return await cohort_service.edit_cohort(session, cohort_id, selection, name=name)


async def _stored(session, cohort_id) -> tuple[str, str, int, list[str]]:
    row = (
        await session.execute(select(Cohort.name, Cohort.status, Cohort.member_count).where(Cohort.id == cohort_id))
    ).one()
    emails = await session.execute(
        select(CohortMember.email).where(CohortMember.cohort_id == cohort_id).order_by(CohortMember.email)
    )
    return row.name, row.status, row.member_count, list(emails.scalars().all())


class TestMembers:
    @pytest.mark.asyncio
    async def test_removes_and_adds_the_named_people_and_keeps_the_rest(self, session):
        cohort_id = await _cohort(session, members=("a1@x.com", "a2@x.com", "b1@x.com"))

        result = await _edit(session, cohort_id, exceptions=["A2@x.com"], chosen=["B2@x.com"])

        assert (result.id, result.name, result.status, result.failure_reason, result.member_count) == (
            cohort_id,
            "Team",
            "Ready",
            None,
            3,
        )
        assert await _stored(session, cohort_id) == ("Team", "Ready", 3, ["a1@x.com", "b1@x.com", "b2@x.com"])

    @pytest.mark.asyncio
    async def test_filters_add_to_the_current_members_except_the_exceptions(self, session):
        cohort_id = await _cohort(session)

        await _edit(session, cohort_id, filters={"country": ["PL"]}, exceptions=["a3@x.com"])

        assert await _stored(session, cohort_id) == ("Team", "Ready", 3, ["a1@x.com", "a2@x.com", "b1@x.com"])

    @pytest.mark.asyncio
    async def test_a_member_in_the_exceptions_is_removed_even_when_a_filter_matches(self, session):
        cohort_id = await _cohort(session)

        await _edit(session, cohort_id, filters={"country": ["PL"]}, exceptions=["a1@x.com"])

        assert (await _stored(session, cohort_id))[3] == ["a2@x.com", "a3@x.com", "b1@x.com"]

    @pytest.mark.asyncio
    async def test_a_chosen_person_wins_over_an_exception(self, session):
        cohort_id = await _cohort(session)

        await _edit(session, cohort_id, exceptions=["a1@x.com"], chosen=["a1@x.com"])

        assert (await _stored(session, cohort_id))[3] == ["a1@x.com", "b1@x.com"]

    @pytest.mark.asyncio
    async def test_a_member_without_a_platform_user_stays_until_removed(self, session):
        cohort_id = await _cohort(session, members=("a1@x.com", "nobody@x.com"))

        await _edit(session, cohort_id, chosen=["a2@x.com"])
        assert (await _stored(session, cohort_id))[3] == ["a1@x.com", "a2@x.com", "nobody@x.com"]

        await _edit(session, cohort_id, exceptions=["nobody@x.com"])
        assert (await _stored(session, cohort_id))[3] == ["a1@x.com", "a2@x.com"]

    @pytest.mark.asyncio
    async def test_removing_someone_who_is_not_a_member_changes_nothing(self, session):
        cohort_id = await _cohort(session)

        result = await _edit(session, cohort_id, exceptions=["ghost@x.com", "a3@x.com"])

        assert result.member_count == 2
        assert await _stored(session, cohort_id) == ("Team", "Ready", 2, ["a1@x.com", "b1@x.com"])

    @pytest.mark.asyncio
    async def test_other_cohorts_keep_their_members(self, session):
        other_id = await _cohort(session, name="Other")
        cohort_id = await _cohort(session)

        await _edit(session, cohort_id, exceptions=["a1@x.com"])

        assert await _stored(session, other_id) == ("Other", "Ready", 2, ["a1@x.com", "b1@x.com"])

    @pytest.mark.asyncio
    async def test_models_and_default_model_stay(self, session):
        cohort_id = await _cohort(session)
        await cohort_repository.upsert_assignment(session, KIND_CUSTOM, cohort_id, None, ["m1", "m2"], "m2")

        await _edit(session, cohort_id, name="Renamed", exceptions=["a1@x.com"], chosen=["b2@x.com"])

        row = (await session.execute(select(CohortModelAssignment.models, CohortModelAssignment.default_model))).one()
        assert tuple(row) == (["m1", "m2"], "m2")

    @pytest.mark.asyncio
    async def test_the_cohort_limits_added_people_and_frees_removed_ones(self, session):
        cohort_id = await _cohort(session)
        await cohort_repository.upsert_assignment(session, KIND_CUSTOM, cohort_id, None, ["m1"], "m1")

        await _edit(session, cohort_id, exceptions=["a1@x.com"], chosen=["b2@x.com"])

        added = await cohort_service.cohorts_for_user(session, "b2@x.com")
        removed = await cohort_service.cohorts_for_user(session, "a1@x.com")
        assert [(i.name, i.models) for i in added if i.type == "custom"] == [("Team", ["m1"])]
        assert [i for i in removed if i.type == "custom"] == []


class TestRefusedSelection:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "selection,message",
        [
            ({"exceptions": ["a1@x.com", "b1@x.com"]}, "The selection resolves to no users"),
            ({"chosen": ["ghost@x.com"]}, "Unknown users: ghost@x.com"),
            ({"filters": {"city": ["X"]}}, "Unsupported cohort attribute: city"),
        ],
    )
    async def test_is_refused_and_stores_nothing(self, session, selection, message):
        cohort_id = await _cohort(session)

        with pytest.raises(CohortValidationError) as error:
            await _edit(session, cohort_id, name="Renamed", **selection)

        assert str(error.value) == message
        assert await _stored(session, cohort_id) == ("Team", "Ready", 2, ["a1@x.com", "b1@x.com"])

    @pytest.mark.asyncio
    async def test_growing_past_the_maximum_is_refused(self, session):
        cohort_id = await _cohort(session)

        with (
            patch.object(cohort_service.config, "COHORT_MAX_SELECTION", 3),
            pytest.raises(CohortValidationError, match="The selection has 4 users; the maximum is 3"),
        ):
            await _edit(session, cohort_id, filters={"country": ["PL"]})

        assert (await _stored(session, cohort_id))[2] == 2

    @pytest.mark.asyncio
    async def test_too_many_entries_are_refused(self, session):
        cohort_id = await _cohort(session)

        with (
            patch.object(cohort_service.config, "COHORT_MAX_SELECTION", 1),
            pytest.raises(CohortValidationError, match="too many entries; the maximum is 1"),
        ):
            await _edit(session, cohort_id, exceptions=["a1@x.com"], chosen=["b2@x.com"])

    @pytest.mark.asyncio
    async def test_a_cohort_over_a_lowered_maximum_can_be_renamed_and_reduced(self, session):
        cohort_id = await _cohort(session, members=("a1@x.com", "a2@x.com", "a3@x.com", "b1@x.com"))

        with patch.object(cohort_service.config, "COHORT_MAX_SELECTION", 2):
            await _edit(session, cohort_id, name="Renamed", exceptions=["a1@x.com"])

        assert await _stored(session, cohort_id) == ("Renamed", "Ready", 3, ["a2@x.com", "a3@x.com", "b1@x.com"])

    @pytest.mark.asyncio
    async def test_a_cohort_over_a_lowered_maximum_cannot_grow(self, session):
        cohort_id = await _cohort(session, members=("a1@x.com", "a2@x.com", "a3@x.com"))

        with (
            patch.object(cohort_service.config, "COHORT_MAX_SELECTION", 2),
            pytest.raises(CohortValidationError, match="The selection has 4 users; the maximum is 2"),
        ):
            await _edit(session, cohort_id, chosen=["b1@x.com"])


class TestName:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["Core", " Core ", "TEAM"])
    async def test_renames_and_keeps_the_members(self, session, name):
        cohort_id = await _cohort(session)

        result = await _edit(session, cohort_id, name=name)

        assert result.name == name.strip()
        assert await _stored(session, cohort_id) == (name.strip(), "Ready", 2, ["a1@x.com", "b1@x.com"])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["OTHER", "pl"])
    async def test_a_name_of_another_cohort_is_refused_with_the_member_changes(self, session, name):
        await _cohort(session, name="Other")
        cohort_id = await _cohort(session)

        with pytest.raises(DuplicateCohortNameError):
            await _edit(session, cohort_id, name=name, exceptions=["a1@x.com"])

        assert await _stored(session, cohort_id) == ("Team", "Ready", 2, ["a1@x.com", "b1@x.com"])

    @pytest.mark.asyncio
    async def test_a_name_taken_between_the_check_and_the_write_is_refused(self, session):
        await _cohort(session, name="Other")
        cohort_id = await _cohort(session)

        async def unchecked(_session, name, **_kwargs):
            return name

        with patch.object(cohort_service, "_validate_name", new=unchecked), pytest.raises(DuplicateCohortNameError):
            await _edit(session, cohort_id, name="other", exceptions=["a1@x.com"])

        assert await _stored(session, cohort_id) == ("Team", "Ready", 2, ["a1@x.com", "b1@x.com"])

    @pytest.mark.asyncio
    async def test_an_unchanged_name_is_accepted_when_a_predefined_value_now_equals_it(self, session):
        cohort_id = await _cohort(session, name="PL")

        await _edit(session, cohort_id, name="PL", exceptions=["a1@x.com"])

        assert await _stored(session, cohort_id) == ("PL", "Ready", 1, ["b1@x.com"])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["   ", "x" * 201])
    async def test_a_blank_or_too_long_name_is_refused(self, session, name):
        cohort_id = await _cohort(session)

        with pytest.raises(CohortValidationError, match="Name must be 1-200 characters"):
            await _edit(session, cohort_id, name=name)


class TestRefusedCohort:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["Creating", "Failed"])
    async def test_a_cohort_that_is_not_ready_cannot_be_edited(self, session, status):
        cohort_id = await _cohort(session, status=status)

        with pytest.raises(CohortValidationError) as error:
            await _edit(session, cohort_id, name="Renamed")

        assert str(error.value) == f"Cohort is {status}; only a Ready cohort can be edited"
        assert (await _stored(session, cohort_id))[:2] == ("Team", status)

    @pytest.mark.asyncio
    async def test_an_interrupted_creation_is_reported_as_failed(self, session):
        cohort_id = await _cohort(session, status="Creating")
        long_ago = datetime(2020, 1, 1) - timedelta(hours=1)
        await session.execute(update(Cohort).where(Cohort.id == cohort_id).values(created_at=long_ago))
        await session.commit()

        with pytest.raises(CohortValidationError, match="Cohort is Failed; only a Ready cohort can be edited"):
            await _edit(session, cohort_id, name="Renamed")

    @pytest.mark.asyncio
    async def test_a_predefined_cohort_cannot_be_edited(self, session):
        with pytest.raises(CohortValidationError, match="Predefined cohorts cannot be edited"):
            await _edit(session, predefined_id("country", "PL"), name="Renamed")

    @pytest.mark.asyncio
    async def test_an_unknown_cohort_is_not_found(self, session):
        with pytest.raises(NotFoundException):
            await _edit(session, "missing", name="Renamed")


@pytest.mark.asyncio
async def test_an_error_while_members_are_written_leaves_the_cohort_as_it_was(session):
    cohort_id = await _cohort(session)

    @event.listens_for(session.bind.sync_engine, "before_cursor_execute")
    def _fail_on_member_insert(_conn, _cursor, statement, *_args):
        if statement.startswith("INSERT INTO codemie.cohort_member"):
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await _edit(session, cohort_id, name="Renamed", exceptions=["a1@x.com"], chosen=["b2@x.com"])

    assert await _stored(session, cohort_id) == ("Team", "Ready", 2, ["a1@x.com", "b1@x.com"])
