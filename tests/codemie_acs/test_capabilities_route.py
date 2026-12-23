# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

import inspect
from collections.abc import Iterator

import pytest
from fastapi import FastAPI, Request
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import insert, text

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import app as main_app
from codemie.rest_api.security.authentication import authenticate, finish_authentication
from codemie.rest_api.security.user import User
from codemie.service.user.authentication_service import clear_auth_token_cache
from codemie_acs import bootstrap
from codemie_acs.models import acs_subject
from codemie_acs.rest_api import routers as acs_routers
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service.registry.roles import BASELINE, DEFAULT_MEMBER, PROJECT_ADMIN
from codemie_acs.vocabulary import OverrideEffect
from tests.codemie_acs.acs_rows import add_assignment, add_lifetime, add_override, add_project_name, add_subject
from tests.codemie_acs.capture import check_failure_records, mode_reads, set_mode, statements
from tests.codemie_acs.conftest import seed_shipped_registry
from tests.codemie_acs.history_rows import set_context
from tests.codemie_acs.login import idp_headers
from tests.codemie_acs.seed import SeedUser

PATH = "/v1/acs/capabilities"
USER_ID = "reader"
ALPHA = "alpha"
BETA = "beta"
GAMMA = "gamma"
DELTA = "delta"
PLATFORM_CODE = "data-source:import"
PROJECT_CODE = "project:update"
BASELINE_CODE = "conversation:create"
CHECK_FAILED = {"error": {"message": "Access check failed", "details": None, "help": None}}
MODES = [AcsMode.LEGACY, AcsMode.ENFORCE]


def _user(*admin_projects: str) -> User:
    return User(id=USER_ID, username=USER_ID, name="Reader", admin_project_names=list(admin_projects))


def _client(user: User, *, attach_context: bool = True, raise_server_exceptions: bool = True) -> TestClient:
    test_app = FastAPI()
    test_app.add_exception_handler(ExtendedHTTPException, main_app.exception_handlers[ExtendedHTTPException])
    bootstrap.install(test_app)

    async def with_ending(request: Request) -> User:
        return finish_authentication(request, user)

    async def without_context() -> User:
        return user

    test_app.dependency_overrides[authenticate] = with_ending if attach_context else without_context
    return TestClient(test_app, raise_server_exceptions=raise_server_exceptions)


def _routes(app: FastAPI) -> list[APIRoute]:
    return [
        route for route in app.routes if isinstance(route, APIRoute) and route.path == PATH and "GET" in route.methods
    ]


def _calls(dependant: Dependant) -> Iterator[object]:
    for dependency in dependant.dependencies:
        yield dependency.call
        yield from _calls(dependency)


def _package_route() -> APIRoute:
    (route,) = [r for r in acs_routers.router.routes if isinstance(r, APIRoute) and r.path == PATH]
    return route


def _world(mode: AcsMode, sync_engine, user: User, projects: tuple[str, ...] = ()) -> None:
    if mode is AcsMode.LEGACY:
        set_mode(sync_engine, AcsMode.LEGACY)
        return
    seed_shipped_registry()
    set_mode(sync_engine, AcsMode.ENFORCE)
    add_subject(sync_engine, user.id)
    add_assignment(sync_engine, user.id, BASELINE)
    add_assignment(sync_engine, user.id, DEFAULT_MEMBER)
    for name in projects:
        project_key = add_lifetime(sync_engine, [])
        add_project_name(sync_engine, project_key, name)
        add_assignment(sync_engine, user.id, PROJECT_ADMIN, project_key)


def _read(user: User, project: str | None = None) -> dict:
    params = {} if project is None else {"project": project}
    response = _client(user).get(PATH, params=params)
    assert response.status_code == 200
    return response.json()


def test_the_package_router_holds_the_path_behind_the_login_dependency():
    route = _package_route()

    assert acs_routers.router.prefix == "/v1/acs"
    assert acs_routers.router.tags == ["ACS"]
    assert authenticate in list(_calls(route.dependant))


def test_the_real_app_serves_the_path_under_the_acs_tag_behind_the_login_dependency():
    (route,) = _routes(main_app)

    assert "ACS" in route.tags
    assert authenticate in list(_calls(route.dependant))


def test_installing_twice_on_a_fresh_app_adds_one_route():
    fresh = FastAPI()

    bootstrap.install(fresh)
    bootstrap.install(fresh)

    assert len(_routes(fresh)) == 1


def test_a_token_no_login_issued_gets_401_on_the_real_app(monkeypatch):
    clear_auth_token_cache()
    idp_headers(monkeypatch, SeedUser("O", "owner@acs.test"))

    response = TestClient(main_app).get(PATH, headers={"Authorization": "Bearer never-issued"})

    clear_auth_token_cache()
    assert response.status_code == 401


def test_the_handler_is_a_plain_function():
    assert not inspect.iscoroutinefunction(_package_route().dependant.call)


def test_a_read_writes_nothing(sync_engine):
    set_mode(sync_engine, AcsMode.LEGACY)

    with statements() as executed:
        response = _client(_user(ALPHA)).get(PATH, params={"project": ALPHA})

    assert response.status_code == 200
    assert not [s for s in executed if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]


def test_no_project_is_echoed_as_a_present_null(sync_engine):
    set_mode(sync_engine, AcsMode.LEGACY)

    body = _client(_user()).get(PATH).json()

    assert "project" in body
    assert body["project"] is None


@pytest.mark.parametrize(
    ("mode", "first_activating_epoch", "sync_started", "after_revert", "started"),
    [
        (AcsMode.LEGACY, None, False, False, False),
        (AcsMode.LEGACY, None, True, False, True),
        (AcsMode.LEGACY, 1, True, True, True),
        (AcsMode.ENFORCE, 1, True, False, True),
    ],
    ids=["legacy-no-sync", "legacy-synced", "reverted-to-legacy", "enforce"],
)
def test_the_mode_fields_come_from_one_mode_read(
    sync_engine, mode, first_activating_epoch, sync_started, after_revert, started
):
    with sync_engine.begin() as conn:
        set_context(conn)
        conn.execute(
            text(
                "UPDATE acs_mode SET mode = :mode, epoch = 3, first_activating_epoch = :first, "
                "sync_started_at = CASE WHEN :started THEN now() ELSE NULL END"
            ),
            {"mode": mode.value, "first": first_activating_epoch, "started": sync_started},
        )
    if mode is AcsMode.ENFORCE:
        seed_shipped_registry()
        with sync_engine.begin() as conn:
            set_context(conn)
            conn.execute(insert(acs_subject).values(id=USER_ID))

    with statements() as executed:
        response = _client(_user()).get(PATH)

    assert response.status_code == 200
    body = response.json()
    assert (body["mode"], body["after_revert"], body["sync_started"]) == (mode.value, after_revert, started)
    assert len(mode_reads(executed)) == 1


@pytest.mark.parametrize("mode", MODES, ids=[m.value for m in MODES])
def test_a_project_adds_the_permissions_held_in_it_and_an_unknown_one_adds_none(mode, sync_engine):
    user = _user(ALPHA)
    _world(mode, sync_engine, user, (ALPHA,))

    without = _read(user)
    known = _read(user, ALPHA)
    unknown = _read(user, "missing")

    assert without["project"] is None
    assert known["project"] == ALPHA
    assert unknown["project"] == "missing"
    assert BASELINE_CODE in without["permissions"]
    assert PROJECT_CODE not in without["permissions"]
    assert PROJECT_CODE in known["permissions"]
    assert unknown["permissions"] == without["permissions"]
    assert without["permissions"] == sorted(without["permissions"])
    assert known["permissions"] == sorted(known["permissions"])


def test_a_grant_override_at_platform_comes_with_and_without_a_project(sync_engine):
    user = _user()
    _world(AcsMode.ENFORCE, sync_engine, user)
    add_override(sync_engine, user.id, PLATFORM_CODE, OverrideEffect.GRANT)

    assert PLATFORM_CODE in _read(user)["permissions"]
    assert PLATFORM_CODE in _read(user, "missing")["permissions"]


@pytest.mark.parametrize("mode", MODES, ids=[m.value for m in MODES])
def test_a_project_admin_of_several_projects_sees_them_sorted_whatever_the_project_parameter(mode, sync_engine):
    user = _user(GAMMA, ALPHA, DELTA, BETA)
    _world(mode, sync_engine, user, (GAMMA, ALPHA, DELTA, BETA))

    scoped = _read(user)["scoped_permissions"]

    assert scoped
    assert all(entry["projects"] == [ALPHA, BETA, DELTA, GAMMA] for entry in scoped)
    assert [entry["permission"] for entry in scoped] == sorted(entry["permission"] for entry in scoped)
    assert PROJECT_CODE in [entry["permission"] for entry in scoped]
    assert _read(user, ALPHA)["scoped_permissions"] == scoped
    assert _read(user, "missing")["scoped_permissions"] == scoped


def _mode_read_fails(sync_engine):
    with sync_engine.begin() as conn:
        conn.execute(text("ALTER TABLE acs_mode RENAME TO acs_mode_gone"))
    return True


def _no_mode_row(sync_engine):
    with sync_engine.begin() as conn:
        conn.execute(text("DELETE FROM acs_mode"))
    return True


def _unknown_mode(sync_engine):
    with sync_engine.begin() as conn:
        conn.execute(text("ALTER TABLE acs_mode DROP CONSTRAINT acs_mode_mode_valid"))
        conn.execute(text("UPDATE acs_mode SET mode = 'later'"))
    return True


def _no_context(sync_engine):
    return False


@pytest.mark.parametrize(
    ("arrange", "cause"),
    [
        (_mode_read_fails, "mode read failed"),
        (_no_mode_row, "mode row missing"),
        (_unknown_mode, "unknown mode 'later'"),
        (_no_context, "no request context"),
    ],
    ids=["mode-read-fails", "mode-row-missing", "unknown-mode", "no-context"],
)
def test_a_failed_check_answers_the_plain_500_and_logs_the_cause(arrange, cause, sync_engine, captured_logs):
    attach_context = arrange(sync_engine)
    client = _client(_user(), attach_context=attach_context, raise_server_exceptions=False)

    response = client.get(PATH)

    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    assert "acs_mode" not in response.text
    failures = check_failure_records(captured_logs)
    assert len(failures) == 1
    assert failures[0].message.startswith(f"acs_check_failed: site={PATH}, cause={cause}")
