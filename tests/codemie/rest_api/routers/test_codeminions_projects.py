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

"""CodeMinions project enablement routes: flag gate, project access, admin upsert (spec AC10-AC13)."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlmodel import SQLModel

from codemie.configs import config
from codemie.configs.customer_config import CustomerConfig
from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.codeminions_project_repository import CodeMinionsProjectRepository
from codemie.rest_api.models.codeminions import CodeMinionsProject
from codemie.rest_api.routers import codeminions_admin_projects, codeminions_projects
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.codeminions.projects import CodeMinionsProjects
from tests.codemie.sqlite_harness import constrained_sqlite_engine

USER_PATH = "/v1/codeminions/projects/p1"
ADMIN_PATH = "/v1/admin/codeminions/projects"


def _flag(enabled: bool):
    return patch.object(CustomerConfig, "is_feature_enabled", return_value=enabled)


def _user(monkeypatch, *, admin: bool = False, projects: list[str] | None = None) -> User:
    monkeypatch.setattr(config, "ENV", "dev")
    return User(id="u-1", username="u1", is_admin=admin, project_names=projects or [])


@pytest.fixture
def service():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=[CodeMinionsProject.__table__])
    yield CodeMinionsProjects(CodeMinionsProjectRepository(engine=engine), project_exists=lambda name: name == "p1")
    engine.dispose()


@pytest.fixture
def app(service) -> FastAPI:
    app = FastAPI()
    app.include_router(codeminions_projects.router)
    app.include_router(codeminions_admin_projects.router)
    app.dependency_overrides[codeminions_projects.projects_service] = lambda: service
    app.dependency_overrides[codeminions_admin_projects.projects_service] = lambda: service

    @app.exception_handler(ExtendedHTTPException)
    async def _handler(_request: Request, exc: ExtendedHTTPException):
        return JSONResponse(status_code=exc.code, content={"error": {"message": exc.message}})

    return app


def _login(app: FastAPI, user: User) -> None:
    async def _authenticate(request: Request) -> User:
        request.state.user = user
        return user

    app.dependency_overrides[authenticate] = _authenticate


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", USER_PATH, None),
        ("GET", ADMIN_PATH, None),
        ("PUT", f"{ADMIN_PATH}/p1", {"enabled": True}),
    ],
)
def test_flag_off_answers_404(app, monkeypatch, method, path, body):
    _login(app, _user(monkeypatch, admin=True))
    with _flag(False):
        assert TestClient(app).request(method, path, json=body).status_code == 404


def test_member_reads_false_without_a_row(app, monkeypatch):
    _login(app, _user(monkeypatch, projects=["p1"]))
    with _flag(True):
        response = TestClient(app).get(USER_PATH)
    assert response.status_code == 200
    assert response.json() == {"project": "p1", "enabled": False}


def test_member_reads_true_after_enablement(app, monkeypatch, service):
    service.set_enabled("p1", True, "admin-1")
    _login(app, _user(monkeypatch, projects=["p1"]))
    with _flag(True):
        assert TestClient(app).get(USER_PATH).json() == {"project": "p1", "enabled": True}


def test_non_member_is_403(app, monkeypatch):
    _login(app, _user(monkeypatch, projects=["other"]))
    with _flag(True):
        assert TestClient(app).get(USER_PATH).status_code == 403


def test_admin_put_upserts_with_the_admin_id_and_lists(app, monkeypatch):
    _login(app, _user(monkeypatch, admin=True))
    with _flag(True):
        client = TestClient(app)
        put = client.put(f"{ADMIN_PATH}/p1", json={"enabled": True})
        listed = client.get(ADMIN_PATH)
    assert put.status_code == 200
    body = put.json()
    assert (body["project"], body["enabled"], body["updated_by"]) == ("p1", True, "u-1")
    assert body["updated_at"]
    assert listed.json() == [body]


def test_put_unknown_project_is_404(app, monkeypatch):
    _login(app, _user(monkeypatch, admin=True))
    with _flag(True):
        assert TestClient(app).put(f"{ADMIN_PATH}/ghost", json={"enabled": True}).status_code == 404


def test_put_requires_a_boolean(app, monkeypatch):
    _login(app, _user(monkeypatch, admin=True))
    with _flag(True):
        assert TestClient(app).put(f"{ADMIN_PATH}/p1", json={}).status_code == 422


@pytest.mark.parametrize(("method", "path"), [("GET", ADMIN_PATH), ("PUT", f"{ADMIN_PATH}/p1")])
def test_regular_user_is_403_on_admin_routes(app, monkeypatch, method, path):
    _login(app, _user(monkeypatch, projects=["p1"]))
    with _flag(True):
        assert TestClient(app).request(method, path, json={"enabled": True}).status_code == 403
