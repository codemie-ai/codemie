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

"""User enrichment read queries against a real (sqlite) database."""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import Column, MetaData, String, Table, event, insert
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from codemie.repository.user_enrichment_repository import COHORT_ATTRIBUTES, UserEnrichmentRepository
from codemie.rest_api.models.cohort import Cohort, CohortMember
from codemie.rest_api.models.user_management import UserDB, UserEnrichment


def _row(email: str, **kw) -> dict:
    base = dict.fromkeys(("first_name", "last_name", "job_title", "primary_skill", "country"))
    return {"email": email, "user_id": f"id-{email}", **base, **kw}


ROWS = [
    _row("a1@x.com", first_name="Ann", last_name="One", country="A", primary_skill="X", job_title="Dev"),
    _row("a2@x.com", first_name="Al", last_name="Two", country="A", primary_skill="Y", job_title="Dev"),
    _row("b1@x.com", first_name="Bob", last_name="Three", country="B", primary_skill="X", job_title="QA"),
    _row("b2@x.com", first_name="Bea", last_name="Four", country="B", primary_skill="X", job_title="QA"),
    _row("c1@x.com", first_name="Cy", last_name="Five", country="C", primary_skill="X", job_title="Dev"),
    _row("p%@x.com", first_name="Per%cent", last_name="Six", country="D", job_title="Dev"),
    _row("us_er@x.com", first_name="Und_er", last_name="Seven", country="D", job_title="Ops"),
    _row("usxer@x.com", first_name="Undxer", last_name="Eight", country="D", job_title="Ops"),
]


def _user(email: str, **kw) -> dict:
    # One key set for every row: an executemany insert takes its columns from the first row.
    base = {"name": None, "is_active": True, "user_type": "regular"}
    return {"id": f"id-{email}", "username": email.split("@")[0], "email": email, **base, **kw}


# Platform users: every enrichment row's user, plus users Enrichment knows nothing about.
USERS = [
    *(_user(r["email"]) for r in ROWS),
    _user("plain@x.com", name="Paula Plain"),
    _user("gone@x.com", is_active=False),
    _user("guest@x.com", user_type="external"),
]


def _create_tables(connection) -> None:
    """Create the platform users and enrichment tables, with a stub codemie.users for the enrichment foreign keys."""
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
    for model in (Cohort, CohortMember):
        model.__table__.to_metadata(metadata)
    metadata.create_all(connection)


@pytest_asyncio.fixture
async def engine():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _attach(dbapi_connection, _record):
        dbapi_connection.execute("ATTACH DATABASE ':memory:' AS codemie")

    async with engine.begin() as conn:
        await conn.run_sync(_create_tables)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def session(engine):
    async with AsyncSession(engine, expire_on_commit=False) as s:
        yield s


@pytest_asyncio.fixture
async def seeded(session):
    # Core insert: an ORM flush would need the real users table, which this sqlite fixture does not map.
    await session.execute(insert(UserDB.__table__), USERS)
    await session.execute(insert(UserEnrichment.__table__), ROWS)
    await session.commit()
    return session


@pytest.fixture
def repo():
    return UserEnrichmentRepository()


@pytest.mark.asyncio
async def test_search_filters_or_within_attribute_and_across(repo, seeded):
    rows, total = await repo.search_users(seeded, None, {"country": ["A", "B"], "primary_skill": ["X"]}, 0, 10)

    assert {r.email for r in rows} == {"a1@x.com", "b1@x.com", "b2@x.com"}
    assert total == 3


@pytest.mark.asyncio
async def test_search_pages_with_total_of_all_matches(repo, seeded):
    rows, total = await repo.search_users(seeded, None, {"country": ["A", "B"]}, 1, 2)

    assert [r.email for r in rows] == ["b1@x.com", "b2@x.com"]
    assert total == 4


@pytest.mark.asyncio
async def test_search_text_escapes_percent_and_underscore(repo, seeded):
    rows, total = await repo.search_users(seeded, "%", {}, 0, 10)
    assert [r.email for r in rows] == ["p%@x.com"]
    assert total == 1

    rows, _ = await repo.search_users(seeded, "und_er", {}, 0, 10)
    assert [r.email for r in rows] == ["us_er@x.com"]


@pytest.mark.asyncio
async def test_search_lists_active_internal_users_without_enrichment(repo, seeded):
    rows, total = await repo.search_users(seeded, None, {}, 0, 20)

    emails = [r.email for r in rows]
    assert "plain@x.com" in emails
    assert "gone@x.com" not in emails and "guest@x.com" not in emails
    assert total == len(ROWS) + 1
    plain = next(r for r in rows if r.email == "plain@x.com")
    assert (plain.name, plain.first_name, plain.country) == ("Paula Plain", None, None)
    ann = next(r for r in rows if r.email == "a1@x.com")
    assert (ann.first_name, ann.country, ann.primary_skill) == ("Ann", "A", "X")


@pytest.mark.asyncio
async def test_search_text_matches_platform_name_and_username(repo, seeded):
    rows, total = await repo.search_users(seeded, "paula", {}, 0, 10)
    assert [r.email for r in rows] == ["plain@x.com"] and total == 1

    rows, _ = await repo.search_users(seeded, "plain", {}, 0, 10)
    assert [r.email for r in rows] == ["plain@x.com"]


@pytest.mark.asyncio
async def test_search_attribute_filter_leaves_out_users_without_enrichment(repo, seeded):
    rows, _ = await repo.search_users(seeded, None, {"country": ["D"]}, 0, 10)

    assert "plain@x.com" not in [r.email for r in rows]


@pytest.mark.asyncio
async def test_existing_emails_accepts_platform_users_without_enrichment(repo, seeded):
    assert await repo.existing_emails(seeded, ["A1@x.com", "plain@x.com", "ghost@x.com"]) == {"a1@x.com", "plain@x.com"}


@pytest.mark.asyncio
async def test_distinct_values_sorted_filtered_and_limited(repo, seeded):
    assert await repo.distinct_values(seeded, "country", None, 10) == ["A", "B", "C", "D"]
    assert await repo.distinct_values(seeded, "country", None, 2) == ["A", "B"]
    assert await repo.distinct_values(seeded, "job_title", "o", 10) == ["Ops"]
    assert await repo.distinct_values(seeded, "primary_skill", None, 10) == ["X", "Y"]


@pytest.mark.asyncio
async def test_count_and_emails_by_filters(repo, seeded):
    filters = {"country": ["A", "B"], "primary_skill": ["X"]}

    assert await repo.count_by_filters(seeded, filters) == 3
    assert sorted(await repo.emails_by_filters(seeded, filters)) == ["a1@x.com", "b1@x.com", "b2@x.com"]


@pytest.mark.asyncio
async def test_filter_selection_covers_only_the_users_the_picker_lists(repo, seeded):
    # Enrichment rows for an inactive user, an external user and an address with no platform user at all.
    hidden = [
        _row("gone@x.com", country="A", primary_skill="X"),
        _row("guest@x.com", country="A", primary_skill="X"),
        _row("nobody@x.com", country="A", primary_skill="X"),
    ]
    await seeded.execute(insert(UserEnrichment.__table__), hidden)
    await seeded.commit()
    filters = {"country": ["A"], "primary_skill": ["X"]}

    rows, total = await repo.search_users(seeded, None, filters, 0, 10)

    assert [r.email for r in rows] == ["a1@x.com"]
    assert await repo.count_by_filters(seeded, filters) == total == 1
    assert await repo.emails_by_filters(seeded, filters) == ["a1@x.com"]


@pytest.mark.asyncio
async def test_emails_by_attribute_value(repo, seeded):
    assert sorted(await repo.emails_by_attribute_value(seeded, "country", "B")) == ["b1@x.com", "b2@x.com"]


@pytest.mark.asyncio
async def test_empty_table_returns_empty(repo, session):
    assert await repo.search_users(session, "x", {"country": ["A"]}, 0, 10) == ([], 0)
    assert await repo.distinct_values(session, "country", None, 10) == []
    assert await repo.count_by_filters(session, {}) == 0
    assert await repo.emails_by_filters(session, {}) == []
    assert await repo.emails_by_attribute_value(session, "country", "A") == []


@pytest.mark.asyncio
async def test_rejects_attribute_outside_allow_list(repo, session):
    assert COHORT_ATTRIBUTES == ("country", "job_title", "primary_skill", "job_title_group")
    with pytest.raises(ValueError):
        await repo.distinct_values(session, "email", None, 10)
    with pytest.raises(ValueError):
        await repo.search_users(session, None, {"city": ["X"]}, 0, 10)
    with pytest.raises(ValueError):
        await repo.count_by_filters(session, {"level": ["X"]})
    with pytest.raises(ValueError):
        await repo.emails_by_filters(session, {"level": ["X"]})
    with pytest.raises(ValueError):
        await repo.emails_by_attribute_value(session, "city", "X")


async def _cohort(session, cohort_id: str, *emails: str) -> None:
    session.add(Cohort(id=cohort_id, name=cohort_id, status="Ready"))
    await session.flush()
    session.add_all(CohortMember(cohort_id=cohort_id, email=email) for email in emails)
    await session.commit()


class TestSearchUsersForCohort:
    @pytest.mark.asyncio
    async def test_lists_members_first_then_the_others_by_email_across_pages(self, repo, seeded):
        await _cohort(seeded, "c1", "usxer@x.com", "b1@x.com")

        pages = [await repo.search_users_for_cohort(seeded, "c1", None, {}, page, 4) for page in range(3)]

        assert [(r.email, r.in_cohort) for r in pages[0].rows] == [
            ("b1@x.com", True),
            ("usxer@x.com", True),
            ("a1@x.com", False),
            ("a2@x.com", False),
        ]
        assert [r.email for p in pages[1:] for r in p.rows] == [
            "b2@x.com",
            "c1@x.com",
            "p%@x.com",
            "plain@x.com",
            "us_er@x.com",
        ]
        assert (pages[0].total, pages[0].member_total) == (9, 2)

    @pytest.mark.asyncio
    async def test_lists_members_who_are_inactive_external_or_have_no_platform_user(self, repo, seeded):
        await _cohort(seeded, "c1", "gone@x.com", "guest@x.com", "nobody@x.com")

        result = await repo.search_users_for_cohort(seeded, "c1", None, {}, 0, 3)

        assert [(r.email, r.in_cohort) for r in result.rows] == [
            ("gone@x.com", True),
            ("guest@x.com", True),
            ("nobody@x.com", True),
        ]
        assert (result.total, result.member_total) == (12, 3)

    @pytest.mark.asyncio
    async def test_marks_only_the_members_of_the_named_cohort(self, repo, seeded):
        await _cohort(seeded, "c1", "a1@x.com")
        await _cohort(seeded, "c2", "a2@x.com", "gone@x.com")

        result = await repo.search_users_for_cohort(seeded, "c1", None, {}, 0, 20)

        assert [r.email for r in result.rows if r.in_cohort] == ["a1@x.com"]
        assert "gone@x.com" not in [r.email for r in result.rows]
        assert result.total == 9

    @pytest.mark.asyncio
    async def test_filters_apply_to_members_and_to_their_total(self, repo, seeded):
        await _cohort(seeded, "c1", "a2@x.com", "b1@x.com", "nobody@x.com")

        result = await repo.search_users_for_cohort(seeded, "c1", None, {"country": ["A"]}, 0, 20)

        assert [(r.email, r.in_cohort) for r in result.rows] == [("a2@x.com", True), ("a1@x.com", False)]
        assert (result.total, result.member_total) == (2, 1)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text,emails", [("three", ["b1@x.com"]), ("nobody", ["nobody@x.com"])])
    async def test_search_text_finds_members_by_name_and_by_email(self, repo, seeded, text, emails):
        await _cohort(seeded, "c1", "b1@x.com", "nobody@x.com")

        result = await repo.search_users_for_cohort(seeded, "c1", text, {}, 0, 20)

        assert [r.email for r in result.rows] == emails

    @pytest.mark.asyncio
    async def test_marks_a_member_whose_platform_email_has_capitals(self, repo, seeded):
        await seeded.execute(insert(UserDB.__table__), [_user("Mixed.Case@x.com")])
        await _cohort(seeded, "c1", "mixed.case@x.com")

        result = await repo.search_users_for_cohort(seeded, "c1", None, {}, 0, 1)

        assert [(r.email, r.in_cohort) for r in result.rows] == [("Mixed.Case@x.com", True)]
        assert (result.total, result.member_total) == (10, 1)

    @pytest.mark.asyncio
    async def test_unknown_cohort_lists_the_users_with_nobody_marked(self, repo, seeded):
        result = await repo.search_users_for_cohort(seeded, "missing", None, {}, 0, 20)

        assert [r.in_cohort for r in result.rows] == [False] * 9
        assert (result.total, result.member_total) == (9, 0)
