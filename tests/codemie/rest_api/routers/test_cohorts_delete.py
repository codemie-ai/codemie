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

"""HTTP tests for DELETE /v1/admin/cohorts/{id} over a real (sqlite) database (EPMCDME-19240)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from fastapi.routing import APIRoute
from sqlalchemy import MetaData, event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.cohort_repository import cohort_repository
from codemie.rest_api.models.cohort import (
    KIND_CUSTOM,
    KIND_PREDEFINED,
    Cohort,
    CohortMember,
    CohortModelAssignment,
)
from codemie.rest_api.routers import cohorts as cohorts_module
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.cohort import cohort_service
from codemie.service.cohort.cohort_key import predefined_id

ROLES = {"admin": {"is_admin": True}, "user": {"is_admin": False}}


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})

    @event.listens_for(engine.sync_engine, "connect")
    def _attach(dbapi_connection, _record):
        dbapi_connection.execute("ATTACH DATABASE ':memory:' AS codemie")
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        metadata = MetaData()
        for model in (Cohort, CohortMember, CohortModelAssignment):
            model.__table__.to_metadata(metadata)
        await conn.run_sync(metadata.create_all)
    async with AsyncSession(engine, expire_on_commit=False) as s:
        yield s
    await engine.dispose()


async def _http_exception_handler(_: Request, exc: ExtendedHTTPException) -> JSONResponse:
    return JSONResponse(status_code=exc.code, content={"error": {"message": exc.message}})


@pytest.fixture(autouse=True)
def _cohorts_on():
    """Deleting needs Cohorts switched on; the tests never depend on customer-config.yaml."""
    with patch.object(cohorts_module, "customer_config") as cfg:
        cfg.is_feature_enabled.return_value = True
        yield cfg


@pytest.fixture
def delete(session):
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

        def call(role: str, cohort_id: str):
            holder["user"] = User(id=f"{role}-1", username=role, email=f"{role}@example.com", **ROLES[role])
            return client.delete(f"/v1/admin/cohorts/{cohort_id}")

        yield call


async def _custom(session, name="Team", state="Ready"):
    cohort = await cohort_repository.create(session, name)
    await cohort_repository.add_members_batch(session, cohort.id, ["a@x.com", "b@x.com"])
    if state == "Ready":
        await cohort_repository.mark_ready(session, cohort.id, 2)
    elif state == "Failed":
        await cohort_repository.mark_failed(session, cohort.id, "boom")
    await cohort_repository.upsert_assignment(session, KIND_CUSTOM, cohort.id, None, ["m1"])
    return cohort


async def _count(session, model) -> int:
    return (await session.execute(select(func.count()).select_from(model))).scalar_one()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["Creating", "Failed", "Ready"])
async def test_delete_removes_cohort_members_and_assignment(delete, session, state):
    cohort = await _custom(session, state=state)

    response = delete("admin", cohort.id)

    assert response.status_code == 204, response.text
    session.expire_all()
    assert await _count(session, Cohort) == 0
    assert await _count(session, CohortMember) == 0
    assert await _count(session, CohortModelAssignment) == 0


@pytest.mark.asyncio
async def test_delete_keeps_other_cohorts_and_their_assignments(delete, session):
    gone = await _custom(session, "Gone")
    kept = await _custom(session, "Kept")

    assert delete("admin", gone.id).status_code == 204

    session.expire_all()
    assert [c.id for c in await cohort_repository.list(session)] == [kept.id]
    assert await _count(session, CohortMember) == 2
    assert (await cohort_repository.get_assignment(session, KIND_CUSTOM, kept.id, None)) is not None


@pytest.mark.asyncio
async def test_creation_finishing_after_delete_does_not_resurrect_the_cohort(delete, session):
    cohort = await _custom(session, state="Creating")
    await cohort_repository.delete_members(session, cohort.id)
    assert delete("admin", cohort.id).status_code == 204

    await cohort_service.populate_cohort(session, cohort.id, cohort_service.CohortSelection({}, [], ["late@x.com"]))

    session.expire_all()
    assert await _count(session, Cohort) == 0
    assert await _count(session, CohortMember) == 0


@pytest.mark.asyncio
async def test_delete_predefined_cohort_is_refused_and_its_assignment_kept(delete, session):
    await cohort_repository.upsert_assignment(session, KIND_PREDEFINED, "country", "PL", ["m1"])

    response = delete("admin", predefined_id("country", "PL"))

    assert response.status_code == 400, response.text
    assert await _count(session, CohortModelAssignment) == 1


@pytest.mark.asyncio
async def test_delete_unknown_cohort_is_404(delete):
    assert delete("admin", "no-such-id").status_code == 404


@pytest.mark.asyncio
async def test_non_admin_gets_403_and_nothing_is_deleted(delete, session):
    cohort = await _custom(session)

    assert delete("user", cohort.id).status_code == 403

    assert await _count(session, Cohort) == 1


def test_every_route_has_the_admin_guard():
    routes = [r for r in cohorts_module.router.routes if isinstance(r, APIRoute)]
    assert {"DELETE"} <= {m for r in routes for m in r.methods}
    for route in routes:
        calls = {d.call for d in route.dependant.dependencies}
        assert authenticate in calls, route.path
