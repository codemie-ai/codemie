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

"""CodeMinions admin snapshot router: flag gate, admin check, happy paths and error mapping."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel

from codemie.configs import config
from codemie.configs.customer_config import CustomerConfig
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
from codemie.rest_api.routers.codeminions_snapshots import router, snapshot_admin_service
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.codeminions.sessions.snapshot_admin import SnapshotAdminService
from codemie.service.codeminions.sessions.snapshots import SnapshotEngine
from tests.codemie.service.codeminions.sessions.conftest import FakeHostChannel, FakePort, FakeRuntime
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
]
SID = "11111111-1111-1111-1111-111111111111"
BASE = "/v1/admin/codeminions/snapshots"
ENDPOINTS = [("GET", BASE), ("GET", f"{BASE}/some-row"), ("DELETE", f"{BASE}/some-row")]


def _flag(enabled: bool):
    return patch.object(CustomerConfig, "is_feature_enabled", return_value=enabled)


def _make_user(monkeypatch, *, admin: bool) -> User:
    # ENV=local makes every user an admin; pin a non-local mode so is_admin is what the test sets.
    monkeypatch.setattr(config, "ENV", "dev")
    return User(id="u-1", username="u1", is_admin=admin)


@pytest.fixture
def app() -> FastAPI:
    app = FastAPI()
    app.include_router(router)

    @app.exception_handler(ExtendedHTTPException)
    async def _handler(_request: Request, exc: ExtendedHTTPException):
        return JSONResponse(status_code=exc.code, content={"error": {"message": exc.message}})

    return app


def _login(app: FastAPI, user: User) -> None:
    async def _authenticate(request: Request) -> User:
        request.state.user = user
        return user

    app.dependency_overrides[authenticate] = _authenticate


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_flag_off_answers_404_without_credentials(app, method, path):
    with _flag(False):
        assert TestClient(app).request(method, path).status_code == 404


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_flag_off_answers_404_with_credentials(app, monkeypatch, method, path):
    _login(app, _make_user(monkeypatch, admin=True))
    with _flag(False):
        assert TestClient(app).request(method, path).status_code == 404


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_flag_on_non_admin_answers_403(app, monkeypatch, method, path):
    _login(app, _make_user(monkeypatch, admin=False))
    with _flag(True):
        assert TestClient(app).request(method, path).status_code == 403


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(engine=engine)


@pytest.fixture
def real_client(app, monkeypatch, repo):
    runtime = FakeRuntime(FakePort())
    service = SnapshotAdminService(repo, runtime, SnapshotEngine(repo, runtime, FakeHostChannel()))
    app.dependency_overrides[snapshot_admin_service] = lambda: service
    _login(app, _make_user(monkeypatch, admin=True))
    with _flag(True):
        yield TestClient(app)


def _row(engine, session_id: str, tag: str, **fields) -> CodeMinionsSessionSnapshot:
    values = {"reason": SnapshotReason.STOP, "state": SnapshotRowState.READY, "uid": f"uid-{tag}", **fields}
    with Session(engine) as db:
        row = CodeMinionsSessionSnapshot(session_id=session_id, tag_name=tag, **values)
        db.add(row)
        db.commit()
        db.refresh(row)
        return row


def test_list_get_and_delete_for_admin(real_client, repo, engine):
    session = repo.insert_session(user_id="u-1", task="t", configuration={})
    until = utcnow() + timedelta(hours=1)
    with Session(engine) as db:
        stored = db.get(CodeMinionsSession, session.id)
        stored.continue_until = until
        db.add(stored)
        db.commit()
    # The stop stamps its continue source with retain_until == continue_until (spec "Continue source").
    row = _row(engine, session.id, "tag-stop", retain_until=until)

    listed = real_client.get(BASE, params={"session_id": session.id, "state": "ready"}).json()
    assert [item["id"] for item in listed] == [row.id]
    assert real_client.get(BASE, params={"state": "deleted"}).json() == []
    assert real_client.get(f"{BASE}/{row.id}").json()["tag_name"] == "tag-stop"

    deleted = real_client.delete(f"{BASE}/{row.id}")
    assert deleted.status_code == 200
    assert deleted.json()["state"] == SnapshotRowState.DELETED
    assert repo.get(session.id).continue_until is None


def test_delete_of_a_row_that_is_not_the_continue_source_keeps_the_window(real_client, repo, engine):
    session = repo.insert_session(user_id="u-1", task="t", configuration={})
    until = utcnow() + timedelta(hours=1)
    with Session(engine) as db:
        stored = db.get(CodeMinionsSession, session.id)
        stored.continue_until = until
        db.add(stored)
        db.commit()
    _row(engine, session.id, "tag-source", retain_until=until)
    other = _row(engine, session.id, "tag-other")

    deleted = real_client.delete(f"{BASE}/{other.id}")
    assert deleted.status_code == 200
    assert deleted.json()["state"] == SnapshotRowState.DELETED
    assert repo.get(session.id).continue_until is not None


def test_unknown_snapshot_is_404(real_client):
    assert real_client.get(f"{BASE}/no-such-row").status_code == 404
    assert real_client.delete(f"{BASE}/no-such-row").status_code == 404


def test_delete_of_a_taking_row_is_409(real_client, repo, engine):
    session = repo.insert_session(user_id="u-1", task="t", configuration={})
    row = _row(engine, session.id, "tag-taking", state=SnapshotRowState.TAKING)
    assert real_client.delete(f"{BASE}/{row.id}").status_code == 409


def test_delete_without_a_runtime_is_503(app, monkeypatch, repo, engine):
    service = SnapshotAdminService(repo, None, SnapshotEngine(repo, None, FakeHostChannel()))
    app.dependency_overrides[snapshot_admin_service] = lambda: service
    _login(app, _make_user(monkeypatch, admin=True))
    session = repo.insert_session(user_id="u-1", task="t", configuration={})
    row = _row(engine, session.id, "tag-stop")

    with _flag(True):
        assert TestClient(app).delete(f"{BASE}/{row.id}").status_code == 503

    assert repo.get_snapshot(row.id).state == SnapshotRowState.READY
