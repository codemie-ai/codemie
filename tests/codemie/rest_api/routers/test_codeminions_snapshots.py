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

"""CodeMinions admin snapshot router: auth-first multi-role guards, paged list/get, scoped delete, and distinct 503s."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session, SQLModel

from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SnapshotReason,
    SnapshotRowState,
    utcnow,
)
from codemie.rest_api.models.codeminions_quota import CodeMinionsComputeUsage
from codemie.rest_api.models.user_management import UserDB, UserProject
from codemie.rest_api.routers.codeminions_snapshots import (
    admin_queries_service,
    router,
    snapshot_admin_service,
)
from codemie.rest_api.security import codeminions_admin_access as access_mod
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.codeminions import feature
from codemie.service.codeminions.sessions.admin_queries import AdminQueryService
from codemie.service.codeminions.sessions.errors import CodeMinionsUnavailable, SnapshotDeleteFailed
from codemie.service.codeminions.sessions.snapshot_admin import SnapshotAdminService
from codemie.service.codeminions.sessions.snapshots import SnapshotEngine
from tests.codemie.service.codeminions.sessions.conftest import FakeHostChannel, FakePort, FakeRuntime
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [
    UserDB.__table__,
    UserProject.__table__,
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsComputeUsage.__table__,
    CodeMinionsOutboxMessage.__table__,
]
BASE = "/v1/admin/codeminions/snapshots"
ENDPOINTS = [("GET", BASE), ("GET", f"{BASE}/some-row"), ("DELETE", f"{BASE}/some-row")]


@pytest.fixture(autouse=True)
def pin_non_local_env(monkeypatch):
    monkeypatch.setattr(config, "ENV", "dev")


@pytest.fixture
def engine():
    eng = constrained_sqlite_engine()
    SQLModel.metadata.create_all(eng, tables=TABLES)
    with eng.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS uix_user_projects_one_default"))
        conn.execute(
            text(
                "CREATE TABLE applications ("
                "id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL, display_name VARCHAR, deleted_at DATETIME)"
            )
        )
        conn.execute(text("CREATE TABLE assistants (id VARCHAR PRIMARY KEY, name VARCHAR)"))
    yield eng
    eng.dispose()


@pytest.fixture
def patch_access_db(engine, monkeypatch):
    @contextmanager
    def _get_session():
        with Session(engine) as db:
            yield db

    monkeypatch.setattr(access_mod, "get_session", _get_session)


def _seed_user(
    engine,
    user_id: str,
    *,
    is_admin: bool = False,
    is_auditor: bool = False,
    admin_projects: list[str] | None = None,
) -> User:
    with Session(engine) as db:
        db.add(
            UserDB(
                id=user_id,
                username=user_id,
                name=f"Name {user_id}",
                email=f"{user_id}@example.com",
                is_admin=is_admin,
                is_auditor=is_auditor,
            )
        )
        for proj in admin_projects or []:
            db.exec(
                text("INSERT OR IGNORE INTO applications (id, name, display_name) VALUES (:id, :name, :dn)"),
                params={"id": f"app-{proj}", "name": proj, "dn": proj},
            )
            db.add(UserProject(user_id=user_id, project_name=proj, is_project_admin=True))
        db.commit()
    return User(id=user_id, username=user_id, is_admin=is_admin)


def _flag(enabled: bool):
    return patch.object(feature, "codeminions_enabled", return_value=enabled)


@pytest.fixture
def app() -> FastAPI:
    app = FastAPI()
    app.include_router(router)

    @app.exception_handler(ExtendedHTTPException)
    async def _handler(_request: Request, exc: ExtendedHTTPException):
        return JSONResponse(status_code=exc.code, content={"error": {"message": exc.message, "details": exc.details}})

    return app


def _login(app: FastAPI, user: User) -> None:
    async def _authenticate(request: Request) -> User:
        request.state.user = user
        return user

    app.dependency_overrides[authenticate] = _authenticate


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(engine=engine)


@pytest.fixture
def queries(engine):
    return AdminQueryService(engine)


def _row(engine, session_id: str, tag: str, **fields) -> CodeMinionsSessionSnapshot:
    values = {"reason": SnapshotReason.STOP, "state": SnapshotRowState.READY, "uid": f"uid-{tag}", **fields}
    with Session(engine) as db:
        row = CodeMinionsSessionSnapshot(session_id=session_id, tag_name=tag, **values)
        db.add(row)
        db.commit()
        db.refresh(row)
        return row


# --- Auth-first multi-role and feature-flag matrix ------------------------------------------------------------------


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_unauthenticated_answers_401_even_when_flag_off(app, patch_access_db, method, path):
    async def _deny():
        raise ExtendedHTTPException(code=401, message="Unauthorized")

    app.dependency_overrides[authenticate] = _deny
    with _flag(False):
        assert TestClient(app).request(method, path).status_code == 401


def test_flag_off_allows_global_admin_and_returns_404_for_project_admin(app, engine, patch_access_db, queries):
    global_admin = _seed_user(engine, "u-global", is_admin=True)
    proj_admin = _seed_user(engine, "u-proj", admin_projects=["proj-a"])
    app.dependency_overrides[admin_queries_service] = lambda: queries

    _login(app, global_admin)
    with _flag(False):
        resp = TestClient(app).get(BASE)
        assert resp.status_code == 200
        assert resp.json()["feature_enabled"] is False

    _login(app, proj_admin)
    with _flag(False):
        assert TestClient(app).get(BASE).status_code == 404


def test_auditor_can_read_but_cannot_delete(app, engine, patch_access_db, queries):
    auditor = _seed_user(engine, "u-auditor", is_auditor=True)
    app.dependency_overrides[admin_queries_service] = lambda: queries
    _login(app, auditor)
    with _flag(True):
        assert TestClient(app).get(BASE).status_code == 200
        assert TestClient(app).delete(f"{BASE}/some-row").status_code == 403


def test_ordinary_user_gets_403_when_flag_on(app, engine, patch_access_db, queries):
    ordinary = _seed_user(engine, "u-ordinary")
    app.dependency_overrides[admin_queries_service] = lambda: queries
    _login(app, ordinary)
    with _flag(True):
        assert TestClient(app).get(BASE).status_code == 403
        assert TestClient(app).delete(f"{BASE}/some-row").status_code == 403


# --- Paged list, get, scoped delete, and distinct 503 error codes ---------------------------------------------------


def test_list_get_and_delete_for_admin(app, engine, patch_access_db, repo, queries):
    global_admin = _seed_user(engine, "u-admin", is_admin=True)
    runtime = FakeRuntime(FakePort())
    service = SnapshotAdminService(repo, runtime, SnapshotEngine(repo, runtime, FakeHostChannel()))
    app.dependency_overrides[snapshot_admin_service] = lambda: service
    app.dependency_overrides[admin_queries_service] = lambda: queries
    _login(app, global_admin)

    session = repo.insert_session(user_id="u-admin", task="t", configuration={}, project="proj-a")
    until = utcnow() + timedelta(hours=1)
    with Session(engine) as db:
        stored = db.get(CodeMinionsSession, session.id)
        stored.continue_until = until
        db.add(stored)
        db.commit()
    row = _row(engine, session.id, "tag-stop", retain_until=until)

    with _flag(True):
        client = TestClient(app)
        listed = client.get(BASE, params={"session_id": session.id, "state": ["ready"]}).json()
        assert listed["total"] == 1
        assert listed["page"] == 0
        assert listed["per_page"] == 20
        assert listed["feature_enabled"] is True
        assert [item["id"] for item in listed["items"]] == [row.id]
        assert listed["items"][0]["can_delete"] is True

        empty = client.get(BASE, params={"state": ["deleted"]}).json()
        assert empty["items"] == []
        assert empty["total"] == 0

        got = client.get(f"{BASE}/{row.id}").json()
        assert got["tag_name"] == "tag-stop"
        assert got["project"] == "proj-a"

        deleted = client.delete(f"{BASE}/{row.id}")
        assert deleted.status_code == 200
        assert deleted.json()["state"] == SnapshotRowState.DELETED
        assert deleted.json()["can_delete"] is False
        assert repo.get(session.id).continue_until is None


def test_project_admin_cannot_delete_out_of_scope_snapshot_before_calling_service(
    app, engine, patch_access_db, repo, queries
):
    proj_admin = _seed_user(engine, "u-proj-a", admin_projects=["proj-a"])
    mock_service = AsyncMock(spec=SnapshotAdminService)
    app.dependency_overrides[snapshot_admin_service] = lambda: mock_service
    app.dependency_overrides[admin_queries_service] = lambda: queries
    _login(app, proj_admin)

    session_b = repo.insert_session(user_id="u-other", task="t", configuration={}, project="proj-b")
    snap_b = _row(engine, session_b.id, "tag-b")

    with _flag(True):
        client = TestClient(app)
        assert client.get(f"{BASE}/{snap_b.id}").status_code == 404
        resp = client.delete(f"{BASE}/{snap_b.id}")
        assert resp.status_code == 404
        assert resp.json()["error"]["message"] == "Snapshot not found"

    mock_service.delete.assert_not_called()


def test_delete_of_a_taking_row_is_409(app, engine, patch_access_db, repo, queries):
    global_admin = _seed_user(engine, "u-admin", is_admin=True)
    runtime = FakeRuntime(FakePort())
    service = SnapshotAdminService(repo, runtime, SnapshotEngine(repo, runtime, FakeHostChannel()))
    app.dependency_overrides[snapshot_admin_service] = lambda: service
    app.dependency_overrides[admin_queries_service] = lambda: queries
    _login(app, global_admin)

    session = repo.insert_session(user_id="u-admin", task="t", configuration={})
    row = _row(engine, session.id, "tag-taking", state=SnapshotRowState.TAKING)
    with _flag(True):
        assert TestClient(app).delete(f"{BASE}/{row.id}").status_code == 409


def test_delete_distinct_503_codes_provider_unavailable_vs_delete_failed(app, engine, patch_access_db, repo, queries):
    global_admin = _seed_user(engine, "u-admin", is_admin=True)
    app.dependency_overrides[admin_queries_service] = lambda: queries
    _login(app, global_admin)

    session = repo.insert_session(user_id="u-admin", task="t", configuration={})
    row = _row(engine, session.id, "tag-503")

    # Pre-fence 503: CodeMinionsUnavailable -> code="provider_unavailable" (no raw exc detail)
    unavail_service = AsyncMock(spec=SnapshotAdminService)
    unavail_service.delete.side_effect = CodeMinionsUnavailable("secret internal provider detail")
    app.dependency_overrides[snapshot_admin_service] = lambda: unavail_service
    with _flag(True):
        resp = TestClient(app).delete(f"{BASE}/{row.id}")
    assert resp.status_code == 503
    assert resp.json()["error"]["details"] == {"code": "provider_unavailable"}
    assert "secret internal provider detail" not in resp.text

    # Post-fence 503: SnapshotDeleteFailed -> code="delete_failed"
    failed_service = AsyncMock(spec=SnapshotAdminService)
    failed_service.delete.side_effect = SnapshotDeleteFailed("secret internal delete failure")
    app.dependency_overrides[snapshot_admin_service] = lambda: failed_service
    with _flag(True):
        resp2 = TestClient(app).delete(f"{BASE}/{row.id}")
    assert resp2.status_code == 503
    assert resp2.json()["error"]["details"] == {"code": "delete_failed"}
    assert "secret internal delete failure" not in resp2.text


def test_delete_non_continue_source_snapshot_preserves_continue_until(app, engine, patch_access_db, repo, queries):
    global_admin = _seed_user(engine, "u-admin", is_admin=True)
    runtime = FakeRuntime(FakePort())
    service = SnapshotAdminService(repo, runtime, SnapshotEngine(repo, runtime, FakeHostChannel()))
    app.dependency_overrides[snapshot_admin_service] = lambda: service
    app.dependency_overrides[admin_queries_service] = lambda: queries
    _login(app, global_admin)

    session = repo.insert_session(user_id="u-admin", task="t", configuration={}, project="proj-a")
    until = utcnow() + timedelta(hours=2)
    with Session(engine) as db:
        stored = db.get(CodeMinionsSession, session.id)
        stored.continue_until = until
        db.add(stored)
        db.commit()
    older = _row(engine, session.id, "tag-older", taken_at=utcnow() - timedelta(minutes=10), retain_until=until)
    _newer = _row(engine, session.id, "tag-newer", taken_at=utcnow(), retain_until=until)

    with _flag(True):
        resp = TestClient(app).delete(f"{BASE}/{older.id}")
    assert resp.status_code == 200
    assert repo.get(session.id).continue_until is not None


def test_real_snapshot_admin_service_without_runtime_returns_503_leaving_ready_state(
    app, engine, patch_access_db, repo, queries
):
    global_admin = _seed_user(engine, "u-admin", is_admin=True)
    service = SnapshotAdminService(repo, None, None)
    app.dependency_overrides[snapshot_admin_service] = lambda: service
    app.dependency_overrides[admin_queries_service] = lambda: queries
    _login(app, global_admin)

    session = repo.insert_session(user_id="u-admin", task="t", configuration={}, project="proj-a")
    row = _row(engine, session.id, "tag-ready-503", state=SnapshotRowState.READY)

    with _flag(True):
        resp = TestClient(app).delete(f"{BASE}/{row.id}")
    assert resp.status_code == 503
    assert resp.json()["error"]["details"] == {"code": "provider_unavailable"}
    with Session(engine) as db:
        assert db.get(CodeMinionsSessionSnapshot, row.id).state == SnapshotRowState.READY
