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

from __future__ import annotations

from contextlib import contextmanager
from typing import Annotated
from unittest.mock import patch

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from datetime import UTC, datetime

from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.user_management import UserDB, UserProject
from codemie.rest_api.security import codeminions_admin_access as access_mod
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.codeminions_admin_access import (
    AdminAccessContext,
    require_codeminions_admin_read,
    require_codeminions_admin_write,
    resolve_admin_access,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions import feature


@pytest.fixture()
def db_engine():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine, tables=[UserDB.__table__, UserProject.__table__])
    # SQLite drops the PG-only `postgresql_where` clause on partial unique indexes, turning
    # uix_user_projects_one_default into a plain UNIQUE(user_id). Drop it for multi-project SQLite tests.
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS uix_user_projects_one_default"))
        conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS applications ("
                "name TEXT PRIMARY KEY, display_name TEXT, deleted_at DATETIME)"
            )
        )
    return engine


@pytest.fixture()
def db_session(db_engine):
    with Session(db_engine) as session:
        yield session


def _ensure_app(session: Session, name: str, *, deleted_at: datetime | None = None) -> None:
    session.exec(
        text("INSERT OR IGNORE INTO applications (name, display_name, deleted_at) VALUES (:n, :d, :del)"),
        params={"n": name, "d": name, "del": deleted_at},
    )


def _seed_user(
    session: Session,
    user_id: str,
    *,
    is_admin: bool = False,
    is_maintainer: bool = False,
    is_auditor: bool = False,
    is_active: bool = True,
    deleted_at: datetime | None = None,
    admin_projects: list[str] | None = None,
    member_projects: list[str] | None = None,
) -> None:
    session.add(
        UserDB(
            id=user_id,
            username=user_id,
            email=f"{user_id}@example.com",
            is_admin=is_admin,
            is_maintainer=is_maintainer,
            is_auditor=is_auditor,
            is_active=is_active,
            deleted_at=deleted_at,
        )
    )
    for proj in admin_projects or []:
        _ensure_app(session, proj)
        session.add(UserProject(user_id=user_id, project_name=proj, is_project_admin=True))
    for proj in member_projects or []:
        _ensure_app(session, proj)
        session.add(UserProject(user_id=user_id, project_name=proj, is_project_admin=False))
    session.commit()


def test_resolve_admin_access_executes_single_db_query(monkeypatch, db_engine, db_session):
    monkeypatch.setattr(config, "ENV", "dev")
    _seed_user(db_session, "u-proj", admin_projects=["proj-a", "proj-b"], member_projects=["proj-c"])

    queries: list[str] = []

    def _count_query(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        queries.append(statement)

    event.listen(db_engine, "before_cursor_execute", _count_query)
    try:
        ctx = resolve_admin_access(db_session, "u-proj", feature_enabled=True)
    finally:
        event.remove(db_engine, "before_cursor_execute", _count_query)

    assert len(queries) == 1
    assert ctx is not None
    assert ctx.admin_projects == frozenset({"proj-a", "proj-b"})


@pytest.mark.parametrize(
    ("role_kwargs", "expected"),
    [
        (
            {"is_admin": True},
            {
                "is_global": True,
                "is_auditor": False,
                "read_scope": "global",
                "write_scope": "global",
                "can_read": True,
                "can_write": True,
                "can_bulk_all": True,
                "can_view_unassigned": True,
                "can_manage_unassigned": True,
            },
        ),
        (
            {"is_maintainer": True},
            {
                "is_global": True,
                "is_auditor": False,
                "read_scope": "global",
                "write_scope": "global",
                "can_read": True,
                "can_write": True,
                "can_bulk_all": True,
                "can_view_unassigned": True,
                "can_manage_unassigned": True,
            },
        ),
        (
            {"is_auditor": True},
            {
                "is_global": False,
                "is_auditor": True,
                "read_scope": "global",
                "write_scope": "none",
                "can_read": True,
                "can_write": False,
                "can_bulk_all": False,
                "can_view_unassigned": True,
                "can_manage_unassigned": False,
            },
        ),
        (
            {"admin_projects": ["proj-a"]},
            {
                "is_global": False,
                "is_auditor": False,
                "read_scope": "project",
                "write_scope": "project",
                "can_read": True,
                "can_write": True,
                "can_bulk_all": False,
                "can_view_unassigned": False,
                "can_manage_unassigned": False,
            },
        ),
        (
            {"is_auditor": True, "admin_projects": ["proj-a"]},
            {
                "is_global": False,
                "is_auditor": True,
                "read_scope": "global",
                "write_scope": "project",
                "can_read": True,
                "can_write": True,
                "can_bulk_all": False,
                "can_view_unassigned": True,
                "can_manage_unassigned": False,
            },
        ),
    ],
)
def test_role_matrix(monkeypatch, db_session, role_kwargs, expected):
    monkeypatch.setattr(config, "ENV", "dev")
    _seed_user(db_session, "u-role", **role_kwargs)

    ctx = resolve_admin_access(db_session, "u-role", feature_enabled=True)
    assert ctx is not None
    for attr, val in expected.items():
        assert getattr(ctx, attr) == val

    if expected["read_scope"] == "global":
        assert ctx.can_read_project("any-proj") is True
        assert ctx.can_read_project(None) is True
    else:
        assert ctx.can_read_project("proj-a") is True
        assert ctx.can_read_project("other-proj") is False
        assert ctx.can_read_project(None) is False

    if expected["write_scope"] == "global":
        assert ctx.can_write_project("any-proj") is True
        assert ctx.can_write_project(None) is True
    elif expected["write_scope"] == "project":
        assert ctx.can_write_project("proj-a") is True
        assert ctx.can_write_project("other-proj") is False
        assert ctx.can_write_project(None) is False
    else:
        assert ctx.can_write_project("proj-a") is False
        assert ctx.can_write_project(None) is False


def test_ordinary_user_has_no_admin_access(monkeypatch, db_session):
    monkeypatch.setattr(config, "ENV", "dev")
    _seed_user(db_session, "u-ordinary", member_projects=["proj-a"])

    assert resolve_admin_access(db_session, "u-ordinary", feature_enabled=True) is None


def test_inactive_soft_deleted_and_missing_users_denied_in_non_local_env(monkeypatch, db_session):
    from datetime import datetime

    monkeypatch.setattr(config, "ENV", "dev")
    db_session.add(
        UserDB(
            id="u-inactive",
            username="u-inactive",
            email="u-inactive@example.com",
            is_admin=True,
            is_active=False,
        )
    )
    db_session.add(
        UserDB(
            id="u-deleted",
            username="u-deleted",
            email="u-deleted@example.com",
            is_admin=True,
            is_active=True,
            deleted_at=datetime(2026, 1, 1, 0, 0, 0),
        )
    )
    db_session.commit()

    assert resolve_admin_access(db_session, "u-inactive", feature_enabled=True) is None
    assert resolve_admin_access(db_session, "u-deleted", feature_enabled=True) is None
    assert resolve_admin_access(db_session, "u-missing", feature_enabled=True) is None


def test_admin_access_dependencies_are_async_and_offload_db():
    import inspect

    assert inspect.iscoroutinefunction(require_codeminions_admin_read)
    assert inspect.iscoroutinefunction(require_codeminions_admin_write)
    assert not hasattr(access_mod, "require_codeminions_admin_global_write")


def test_register_fresh_refresh_hook_parameter_is_typed():
    import inspect

    param = inspect.signature(feature.register_fresh_refresh_hook).parameters["hook"]
    assert param.annotation is not inspect.Parameter.empty


def test_local_env_grants_global_admin_override(monkeypatch, db_session):
    monkeypatch.setattr(config, "ENV", "local")
    _seed_user(db_session, "u-local")

    ctx = resolve_admin_access(db_session, "u-local", feature_enabled=False)
    assert ctx is not None
    assert ctx.is_global is True
    assert ctx.read_scope == "global"
    assert ctx.write_scope == "global"
    assert ctx.can_bulk_all is True
    assert ctx.feature_enabled is False


def _make_app(db_engine, *, current_user: User | None):
    app = FastAPI()

    @app.exception_handler(ExtendedHTTPException)
    async def _handle_exc(_req, exc: ExtendedHTTPException):
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=exc.code, content={"message": exc.message})

    async def _auth():
        if current_user is None:
            raise ExtendedHTTPException(code=401, message="Authentication failed")
        return current_user

    app.dependency_overrides[authenticate] = _auth

    @app.get("/read")
    async def _read(ctx: Annotated[AdminAccessContext, Depends(require_codeminions_admin_read)]):
        return {
            "user_id": ctx.user_id,
            "read_scope": ctx.read_scope,
            "write_scope": ctx.write_scope,
            "feature_enabled": ctx.feature_enabled,
        }

    @app.post("/write")
    async def _write(ctx: Annotated[AdminAccessContext, Depends(require_codeminions_admin_write)]):
        return {"user_id": ctx.user_id, "write_scope": ctx.write_scope}

    @contextmanager
    def _fake_get_session():
        with Session(db_engine) as s:
            yield s

    return app, _fake_get_session


def test_disabled_mode_returns_401_404_200(monkeypatch, db_engine, db_session):
    monkeypatch.setattr(config, "ENV", "dev")
    monkeypatch.setattr(feature, "codeminions_enabled", lambda: False)
    _seed_user(db_session, "u-admin", is_admin=True)
    _seed_user(db_session, "u-auditor", is_auditor=True)
    _seed_user(db_session, "u-proj", admin_projects=["proj-a"])
    _seed_user(db_session, "u-hybrid", is_auditor=True, admin_projects=["proj-a"])
    _seed_user(db_session, "u-ord")

    # Unauthenticated -> 401 even when disabled
    app, fake_sess = _make_app(db_engine, current_user=None)
    with patch.object(access_mod, "get_session", fake_sess):
        client = TestClient(app)
        assert client.get("/read").status_code == 401
        assert client.post("/write").status_code == 401

    # Global admin -> 200 when disabled
    admin_user = User(id="u-admin", is_admin=True)
    app, fake_sess = _make_app(db_engine, current_user=admin_user)
    with patch.object(access_mod, "get_session", fake_sess):
        client = TestClient(app)
        r = client.get("/read")
        assert r.status_code == 200
        assert r.json()["feature_enabled"] is False
        assert client.post("/write").status_code == 200

    # Non-global roles -> 404 when disabled
    for uid in ("u-auditor", "u-proj", "u-hybrid", "u-ord"):
        app, fake_sess = _make_app(db_engine, current_user=User(id=uid))
        with patch.object(access_mod, "get_session", fake_sess):
            client = TestClient(app)
            assert client.get("/read").status_code == 404
            assert client.post("/write").status_code == 404


def test_demotion_closes_stale_auth_cache_window(monkeypatch, db_engine, db_session):
    monkeypatch.setattr(config, "ENV", "dev")
    monkeypatch.setattr(feature, "codeminions_enabled", lambda: True)
    # DB has demoted the user (is_admin=False), while cached User still says is_admin=True
    _seed_user(db_session, "u-demoted", is_admin=False)
    stale_cached_user = User(id="u-demoted", is_admin=True, is_maintainer=True)

    app, fake_sess = _make_app(db_engine, current_user=stale_cached_user)
    with patch.object(access_mod, "get_session", fake_sess):
        client = TestClient(app)
        assert client.get("/read").status_code == 403
        assert client.post("/write").status_code == 403


def test_enabled_mode_auditor_and_hybrid_write_boundaries(monkeypatch, db_engine, db_session):
    monkeypatch.setattr(config, "ENV", "dev")
    monkeypatch.setattr(feature, "codeminions_enabled", lambda: True)
    _seed_user(db_session, "u-auditor", is_auditor=True)
    _seed_user(db_session, "u-hybrid", is_auditor=True, admin_projects=["proj-a"])

    app, fake_sess = _make_app(db_engine, current_user=User(id="u-auditor"))
    with patch.object(access_mod, "get_session", fake_sess):
        client = TestClient(app)
        assert client.get("/read").status_code == 200
        assert client.post("/write").status_code == 403

    app, fake_sess = _make_app(db_engine, current_user=User(id="u-hybrid"))
    with patch.object(access_mod, "get_session", fake_sess):
        client = TestClient(app)
        assert client.get("/read").status_code == 200
        assert client.post("/write").status_code == 200


def test_local_env_never_elevates_missing_inactive_or_deleted_users(monkeypatch, db_session):
    monkeypatch.setattr(config, "ENV", "local")
    _seed_user(db_session, "u-inactive-local", is_admin=True, is_active=False)
    _seed_user(db_session, "u-deleted-local", is_admin=True, deleted_at=datetime.now(UTC).replace(tzinfo=None))

    assert resolve_admin_access(db_session, "u-missing-local", feature_enabled=True) is None
    assert resolve_admin_access(db_session, "u-inactive-local", feature_enabled=True) is None
    assert resolve_admin_access(db_session, "u-deleted-local", feature_enabled=True) is None


def test_soft_deleted_application_excluded_from_admin_projects(monkeypatch, db_session):
    monkeypatch.setattr(config, "ENV", "dev")
    _ensure_app(db_session, "active-proj")
    _ensure_app(db_session, "deleted-proj", deleted_at=datetime.now(UTC).replace(tzinfo=None))
    db_session.add(UserDB(id="u-p", username="u-p", email="up@example.com"))
    db_session.add(UserProject(user_id="u-p", project_name="active-proj", is_project_admin=True))
    db_session.add(UserProject(user_id="u-p", project_name="deleted-proj", is_project_admin=True))
    db_session.commit()

    ctx = resolve_admin_access(db_session, "u-p", feature_enabled=True)
    assert ctx is not None
    assert ctx.admin_projects == frozenset({"active-proj"})


def test_fresh_global_admin_rejects_demoted_cached_user_and_populates_audit_actor_fields(
    monkeypatch, db_engine, db_session
):
    from codemie.service.codeminions.sessions.admin_audit import emit_codeminions_admin_audit

    monkeypatch.setattr(config, "ENV", "dev")
    _seed_user(db_session, "u-demoted-global", is_admin=False)
    _seed_user(db_session, "u-real-global", is_admin=True)

    @contextmanager
    def _fake_get_session():
        with Session(db_engine) as s:
            yield s

    app = FastAPI()

    @app.exception_handler(ExtendedHTTPException)
    async def _handle_exc(_req, exc: ExtendedHTTPException):
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=exc.code, content={"message": exc.message})

    stale_user = User(id="u-demoted-global", email="demoted@example.com", name="Demoted", is_admin=True)
    app.dependency_overrides[authenticate] = lambda: stale_user

    @app.get("/fresh-global")
    async def _fresh(u: Annotated[User, Depends(access_mod.require_codeminions_fresh_global_admin)]):
        return {"id": u.id}

    with patch.object(access_mod, "get_session", _fake_get_session):
        assert TestClient(app).get("/fresh-global").status_code == 403

    real_user = User(id="u-real-global", email="real@example.com", name="Real Admin", is_admin=True)
    app.dependency_overrides[authenticate] = lambda: real_user
    with patch.object(access_mod, "get_session", _fake_get_session):
        assert TestClient(app).get("/fresh-global").status_code == 200

    record = emit_codeminions_admin_audit(
        actor_user_id="u-real-global",
        actor_email="real@example.com",
        actor_display_name="Real Admin",
        action="session.stop",
        target_type="session",
        outcome="completed",
    )
    assert record["actor_email"] == "real@example.com"
    assert record["actor_display_name"] == "Real Admin"


def test_codeminions_enabled_fresh_invokes_hook():
    called = []
    feature.register_fresh_refresh_hook(lambda: called.append(True))
    try:
        with patch.object(feature, "codeminions_enabled", return_value=True):
            assert feature.codeminions_enabled_fresh() is True
        assert called == [True]
    finally:
        feature.register_fresh_refresh_hook(None)
