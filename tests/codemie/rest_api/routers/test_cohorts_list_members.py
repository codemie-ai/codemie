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

"""HTTP tests for cohort list and members endpoints over a real (sqlite) database (EPMCDME-19240)."""

from __future__ import annotations

import logging
import statistics
import time
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy import Column, MetaData, String, Table, event, insert
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.cohort_repository import cohort_repository
from codemie.rest_api.models.cohort import Cohort, CohortMember, CohortModelAssignment
from codemie.rest_api.models.user_management import UserEnrichment
from codemie.rest_api.routers import cohorts as cohorts_module
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.cohort.cohort_key import predefined_id

logger = logging.getLogger(__name__)

ROLES = {
    "admin": {"is_admin": True, "is_maintainer": False},
    "user": {"is_admin": False, "is_maintainer": False},
}


@pytest.fixture(autouse=True)
def _cohorts_on():
    """These tests exercise the reads; the switch-off answer has its own test."""
    with patch.object(cohorts_module, "customer_config") as cfg:
        cfg.is_feature_enabled.return_value = True
        yield cfg


def _row(email: str, **kw) -> dict:
    base = dict.fromkeys(("first_name", "last_name", "job_title", "primary_skill", "country", "job_title_group"))
    return {"email": email, "user_id": f"id-{email}", **base, **kw}


ROWS = [
    _row("a1@x.com", first_name="Ann", last_name="Lee", country="PL", job_title="Dev", primary_skill="Py"),
    _row("a2@x.com", first_name="Bob", last_name="Kim", country="PL", job_title="QA", primary_skill="Py"),
    _row("b1@x.com", first_name="Cid", last_name="Roe", country="DE", job_title="Dev", primary_skill="Java"),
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


async def _seed(session, rows):
    users = Table("users", MetaData(), Column("id", String), Column("email", String), schema="codemie")
    for i in range(0, len(rows), 500):
        chunk = rows[i : i + 500]
        await session.execute(insert(users), [{"id": r["user_id"], "email": r["email"]} for r in chunk])
        await session.execute(insert(UserEnrichment.__table__), chunk)
    await session.commit()


async def _custom(session, name, emails, ready=True):
    cohort = await cohort_repository.create(session, name)
    await cohort_repository.add_members_batch(session, cohort.id, emails)
    if ready:
        await cohort_repository.mark_ready(session, cohort.id, len(emails))
    return cohort


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})

    @event.listens_for(engine.sync_engine, "connect")
    def _attach(dbapi_connection, _record):
        dbapi_connection.execute("ATTACH DATABASE ':memory:' AS codemie")
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(_create_tables)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        yield s
    await engine.dispose()


async def _http_exception_handler(_: Request, exc: ExtendedHTTPException) -> JSONResponse:
    return JSONResponse(status_code=exc.code, content={"error": {"message": exc.message}})


@pytest.fixture
def http(session):
    holder: dict[str, User] = {}
    app = FastAPI()
    app.include_router(cohorts_module.router)
    app.add_exception_handler(ExtendedHTTPException, _http_exception_handler)

    async def _identity(request: Request) -> User:
        request.state.user = holder["user"]
        return holder["user"]

    app.dependency_overrides[authenticate] = _identity

    @asynccontextmanager
    async def _session_cm():
        yield session

    with patch.object(config, "ENV", "dev"), patch.object(cohorts_module, "get_async_session", _session_cm):
        client = TestClient(app)

        def call(role: str, url: str):
            holder["user"] = User(id=f"{role}-1", username=role, email=f"{role}@example.com", **ROLES[role])
            return client.get(url)

        yield call


def _names(response) -> list[str]:
    return [item["name"] for item in response.json()["items"]]


# --- authorisation ----------------------------------------------------------


def test_non_admin_gets_403_on_cohort_list(http):
    assert http("user", "/v1/admin/cohorts").status_code == 403


def test_non_admin_gets_403_on_members(http):
    assert http("user", "/v1/admin/cohorts/anything/members").status_code == 403


# --- list -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_returns_predefined_and_custom_in_name_then_id_order(session, http):
    await _seed(session, ROWS)
    await _custom(session, "alpha team", ["a1@x.com"])

    response = http("admin", "/v1/admin/cohorts")

    assert response.status_code == 200, response.text
    body = response.json()
    assert _names(response) == sorted(_names(response), key=str.casefold)
    assert "alpha team" in _names(response) and "PL" in _names(response)
    assert body["page"] == 0 and body["per_page"] == 20 and body["total"] == len(body["items"])
    custom = next(i for i in body["items"] if i["name"] == "alpha team")
    assert custom["type"] == "custom" and custom["status"] == "Ready" and custom["member_count"] == 1


@pytest.mark.asyncio
async def test_list_filters_by_type(session, http):
    await _seed(session, ROWS)
    await _custom(session, "alpha team", ["a1@x.com"])

    assert _names(http("admin", "/v1/admin/cohorts?type=custom")) == ["alpha team"]
    assert "alpha team" not in _names(http("admin", "/v1/admin/cohorts?type=predefined"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query,expected",
    [
        ("country=DE", {"DE", "Java"}),
        ("country=DE&country=PL&job_title=QA", {"QA"}),
        ("job_title=Dev&primary_skill=Java", {"Java", "DE"}),
        ("primary_skill=Py", {"PL", "Py"}),
    ],
)
async def test_list_filters_on_attributes_with_multi_values(session, http, query, expected):
    await _seed(session, ROWS)

    response = http("admin", f"/v1/admin/cohorts?type=predefined&{query}")

    assert response.status_code == 200, response.text
    assert expected <= set(_names(response))


@pytest.mark.asyncio
async def test_list_filters_on_job_title_group(session, http):
    rows = [_row("g@x.com", job_title_group="Eng", country="PL"), _row("h@x.com", job_title_group="Ops", country="DE")]
    await _seed(session, rows)

    names = _names(http("admin", "/v1/admin/cohorts?type=predefined&job_title_group=Eng"))

    assert "Eng" in names and "Ops" not in names and "DE" not in names


@pytest.mark.asyncio
async def test_list_pages_are_stable_and_disjoint(session, http):
    await _seed(session, [_row(f"u{i}@x.com", country=f"C{i:03d}") for i in range(30)])

    first = http("admin", "/v1/admin/cohorts?per_page=20&page=0").json()
    second = http("admin", "/v1/admin/cohorts?per_page=20&page=1").json()

    assert first["total"] == second["total"] == 30
    assert len(first["items"]) == 20 and len(second["items"]) == 10
    ids = [i["id"] for i in first["items"] + second["items"]]
    assert len(set(ids)) == 30


@pytest.mark.asyncio
async def test_list_rejects_bad_page_size_and_unknown_type(http):
    assert http("admin", "/v1/admin/cohorts?per_page=101").status_code == 422
    assert http("admin", "/v1/admin/cohorts?type=bogus").status_code == 422


# --- members ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_predefined_members_are_live(session, http):
    await _seed(session, ROWS)
    cohort_id = predefined_id("country", "PL")

    response = http("admin", f"/v1/admin/cohorts/{cohort_id}/members")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 2
    assert [m["email"] for m in body["items"]] == ["a1@x.com", "a2@x.com"]
    assert body["items"][0]["first_name"] == "Ann" and "user_id" not in body["items"][0]
    await _seed(session, [_row("a3@x.com", country="PL")])
    assert http("admin", f"/v1/admin/cohorts/{cohort_id}/members").json()["total"] == 3


@pytest.mark.asyncio
async def test_custom_members_come_from_snapshot_with_enrichment_search_and_paging(session, http):
    await _seed(session, ROWS)
    cohort = await _custom(session, "snap", ["a1@x.com", "a2@x.com", "b1@x.com"])
    await _seed(session, [_row("later@x.com", country="PL")])

    everyone = http("admin", f"/v1/admin/cohorts/{cohort.id}/members").json()
    assert everyone["total"] == 3
    assert [m["email"] for m in everyone["items"]] == ["a1@x.com", "a2@x.com", "b1@x.com"]
    assert everyone["items"][1]["country"] == "PL"

    by_name = http("admin", f"/v1/admin/cohorts/{cohort.id}/members?q=kim").json()
    assert [m["email"] for m in by_name["items"]] == ["a2@x.com"] and by_name["total"] == 1

    by_email = http("admin", f"/v1/admin/cohorts/{cohort.id}/members?q=B1@").json()
    assert [m["email"] for m in by_email["items"]] == ["b1@x.com"]

    paged = http("admin", f"/v1/admin/cohorts/{cohort.id}/members?per_page=20&page=1").json()
    assert paged["items"] == [] and paged["total"] == 3 and paged["page"] == 1


@pytest.mark.asyncio
async def test_custom_member_missing_from_enrichment_is_still_listed(session, http):
    await _seed(session, ROWS)
    cohort = await _custom(session, "ghosts", ["a1@x.com"])
    await cohort_repository.add_members_batch(session, cohort.id, ["gone@x.com"])

    body = http("admin", f"/v1/admin/cohorts/{cohort.id}/members").json()

    assert [m["email"] for m in body["items"]] == ["a1@x.com", "gone@x.com"]
    assert body["items"][1]["first_name"] is None


@pytest.mark.asyncio
async def test_failed_cohort_has_no_members(session, http):
    await _seed(session, ROWS)
    cohort = await _custom(session, "broken", ["a1@x.com"], ready=False)
    await cohort_repository.mark_failed(session, cohort.id, "boom")

    body = http("admin", f"/v1/admin/cohorts/{cohort.id}/members").json()

    assert body["items"] == [] and body["total"] == 0


@pytest.mark.asyncio
async def test_unknown_or_malformed_cohort_members_is_404(http):
    assert http("admin", "/v1/admin/cohorts/nope/members").status_code == 404
    assert http("admin", "/v1/admin/cohorts/p.!!!/members").status_code == 404


@pytest.mark.asyncio
async def test_status_route_still_serves_custom_cohorts(session, http):
    cohort = await _custom(session, "snap", ["a1@x.com"])

    assert http("admin", f"/v1/admin/cohorts/{cohort.id}").status_code == 200


# --- performance ------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_query_p95_over_6000_rows(session, http):
    countries = [f"Country{i:02d}" for i in range(60)]
    titles = [f"Title{i:03d}" for i in range(150)]
    skills = [f"Skill{i:02d}" for i in range(40)]
    groups = [f"Group{i:02d}" for i in range(20)]
    rows = [
        _row(
            f"user{i}@x.com",
            country=countries[i % 60],
            job_title=titles[i % 150],
            primary_skill=skills[i % 40],
            job_title_group=groups[i % 20],
        )
        for i in range(6000)
    ]
    await _seed(session, rows)
    for n in range(10):
        await _custom(session, f"custom {n}", [f"user{i}@x.com" for i in range(n * 100, n * 100 + 100)])

    timings = []
    for _ in range(20):
        start = time.perf_counter()
        response = http("admin", "/v1/admin/cohorts?per_page=100")
        timings.append(time.perf_counter() - start)
        assert response.status_code == 200
    p95 = sorted(timings)[int(0.95 * len(timings)) - 1]

    message = f"COHORT_LIST_P95_MS={p95 * 1000:.1f} median_ms={statistics.median(timings) * 1000:.1f} rows=6000"
    logger.warning(message)
    assert p95 < 5.0
