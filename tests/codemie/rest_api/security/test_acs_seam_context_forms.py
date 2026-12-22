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

from types import SimpleNamespace
from typing import NoReturn

import pytest
from fastapi import Depends, FastAPI, Request, status
from fastapi.testclient import TestClient

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import extended_http_exception_handler
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie_acs import bootstrap
from codemie_acs.api import AcsMode, ProjectTarget, authorize
from codemie_acs.rest_api.security import Gate
from codemie_acs.service.system_context import system_context
from codemie_acs.testing import acs_seam, authenticate_as

PLATFORM_PERMISSION = "data-source:import"
PLATFORM_OPERATION = "data-source.import"
PROJECT_OPERATION = "assistant.create"
ANONYMOUS_PERMISSION = "public:read"
SYSTEM_LABEL = "registry-sync"
ROUTE_BODY = {"ok": True}
HOST_DENIED_STATUS = status.HTTP_418_IM_A_TEAPOT
HOST_DENIED_BODY = {"error": {"message": "Host denial", "details": "host text", "help": None}}
DEFAULT_DENIED_BODY = {
    "error": {
        "message": "Access denied",
        "details": {"acs_code": "access_denied"},
        "help": (
            "Please ensure you have the correct role or permissions assigned to your account. "
            "If you believe this is an error, contact your system administrator."
        ),
    }
}
PASSIVE_AND_ACTIVATED = [AcsMode.LEGACY, AcsMode.ENFORCE]
ALLOWING_SEAMS = [{"verdict": True}, {"verdict": True, "verbs": set()}, {"verdict": True, "verbs": {"view"}}]
ALLOWING_SEAM_IDS = ["verdict-only", "no-verbs", "view-verb"]


def _user() -> User:
    return User(id="reader-1", username="reader", name="Reader")


def _host_denied() -> NoReturn:
    raise ExtendedHTTPException(
        code=HOST_DENIED_STATUS, message=HOST_DENIED_BODY["error"]["message"], details="host text"
    )


def _app(gate: Gate, user: User | None = None) -> TestClient:
    app = FastAPI()
    app.add_exception_handler(ExtendedHTTPException, extended_http_exception_handler)
    bootstrap.install(app)

    @app.get("/v1/gate", dependencies=[Depends(gate)])
    def read() -> dict:
        return ROUTE_BODY

    if user is not None:
        app.dependency_overrides[authenticate] = authenticate_as(user)
    return TestClient(app)


def _gate_client(denied=None) -> TestClient:
    return _app(Gate(PLATFORM_PERMISSION, denied), _user())


@pytest.mark.parametrize("seam", ALLOWING_SEAMS, ids=ALLOWING_SEAM_IDS)
@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_gate_with_a_true_verdict_runs_the_route(mode, seam):
    with acs_seam(mode=mode, **seam):
        response = _gate_client().get("/v1/gate")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == ROUTE_BODY


def test_gate_with_a_false_verdict_in_legacy_gives_the_default_403():
    with acs_seam(verdict=False, mode=AcsMode.LEGACY):
        response = _gate_client().get("/v1/gate")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json() == DEFAULT_DENIED_BODY


def test_gate_with_a_false_verdict_in_legacy_gives_the_site_denial():
    with acs_seam(verdict=False, mode=AcsMode.LEGACY):
        response = _gate_client(_host_denied).get("/v1/gate")

    assert response.status_code == HOST_DENIED_STATUS
    assert response.json() == HOST_DENIED_BODY


@pytest.mark.parametrize("denied", [None, _host_denied], ids=["no-denied", "site-denied"])
def test_gate_with_a_false_verdict_in_enforce_gives_the_acs_403(denied):
    with acs_seam(verdict=False, mode=AcsMode.ENFORCE):
        response = _gate_client(denied).get("/v1/gate")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json() == DEFAULT_DENIED_BODY


@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_gate_verdict_decides_even_when_verbs_are_given(mode):
    with acs_seam(verdict=False, verbs={"view"}, mode=mode):
        response = _gate_client().get("/v1/gate")

    assert response.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_anonymous_gate_with_a_true_verdict_runs_the_route(mode):
    with acs_seam(verdict=True, mode=mode):
        response = _app(Gate(ANONYMOUS_PERMISSION)).get("/v1/gate")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == ROUTE_BODY


def test_anonymous_gate_with_a_false_verdict_in_enforce_gives_the_acs_403():
    with acs_seam(verdict=False, mode=AcsMode.ENFORCE):
        response = _app(Gate(ANONYMOUS_PERMISSION)).get("/v1/gate")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json() == DEFAULT_DENIED_BODY


def _system_request() -> Request:
    return Request({"type": "http", "route": SimpleNamespace(path="/v1/gate")})


@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_system_context_gate_with_a_true_verdict_returns_an_allowed_decision(mode):
    with acs_seam(verdict=True, mode=mode), system_context(SYSTEM_LABEL):
        decision = Gate(PLATFORM_PERMISSION)(_system_request())

    assert decision.allowed is True


@pytest.mark.parametrize("verdict", [True, False])
@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_system_context_authorize_without_refusal_follows_the_verdict(mode, verdict):
    with acs_seam(verdict=verdict, mode=mode), system_context(SYSTEM_LABEL) as context:
        decision = authorize(context, PLATFORM_OPERATION, None, refuse=False)

    assert decision.allowed is verdict


FORM_C_TARGETS = {
    "project target": (PROJECT_OPERATION, ProjectTarget("demo")),
    "no target": (PLATFORM_OPERATION, None),
}


def _authorize_with_refusal(context, operation, target, denied=None):
    return authorize(context, operation, target, not_found=_host_not_found, denied=denied)


def _host_not_found(_object_id: str) -> NoReturn:
    raise ExtendedHTTPException(code=status.HTTP_404_NOT_FOUND, message="Host not found")


@pytest.mark.parametrize("seam", ALLOWING_SEAMS, ids=ALLOWING_SEAM_IDS)
@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
@pytest.mark.parametrize("form", sorted(FORM_C_TARGETS))
def test_authorize_with_a_true_verdict_returns_an_allowed_decision(form, mode, seam):
    operation, target = FORM_C_TARGETS[form]

    with acs_seam(mode=mode, **seam) as active:
        decision = _authorize_with_refusal(active.context(_user()), operation, target, _host_denied)

    assert decision.allowed is True


@pytest.mark.parametrize("form", sorted(FORM_C_TARGETS))
def test_authorize_with_a_false_verdict_in_legacy_raises_the_site_denial(form):
    operation, target = FORM_C_TARGETS[form]

    with acs_seam(verdict=False, mode=AcsMode.LEGACY) as active:
        with pytest.raises(ExtendedHTTPException) as caught:
            _authorize_with_refusal(active.context(_user()), operation, target, _host_denied)

    assert caught.value.code == HOST_DENIED_STATUS


@pytest.mark.parametrize("form", sorted(FORM_C_TARGETS))
def test_authorize_with_a_false_verdict_in_legacy_raises_the_default_403(form):
    operation, target = FORM_C_TARGETS[form]

    with acs_seam(verdict=False, mode=AcsMode.LEGACY) as active:
        with pytest.raises(ExtendedHTTPException) as caught:
            _authorize_with_refusal(active.context(_user()), operation, target)

    assert caught.value.code == status.HTTP_403_FORBIDDEN
    assert caught.value.message == "Access denied"
    assert caught.value.details == {"acs_code": "access_denied"}


@pytest.mark.parametrize("denied", [None, _host_denied], ids=["no-denied", "site-denied"])
@pytest.mark.parametrize("form", sorted(FORM_C_TARGETS))
def test_authorize_with_a_false_verdict_in_enforce_raises_the_acs_403(form, denied):
    operation, target = FORM_C_TARGETS[form]

    with acs_seam(verdict=False, mode=AcsMode.ENFORCE) as active:
        with pytest.raises(ExtendedHTTPException) as caught:
            _authorize_with_refusal(active.context(_user()), operation, target, denied)

    assert caught.value.code == status.HTTP_403_FORBIDDEN
    assert caught.value.details == {"acs_code": "access_denied"}


@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_authorize_verdict_decides_even_when_verbs_are_given(mode):
    with acs_seam(verdict=False, verbs={"view"}, mode=mode) as active:
        decision = authorize(active.context(_user()), PLATFORM_OPERATION, None, refuse=False)

    assert decision.allowed is False
