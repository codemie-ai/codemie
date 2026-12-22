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

import dataclasses
import logging
from collections.abc import Iterator
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import app as main_app
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.routers.utils import raise_assistant_not_found, raise_assistant_view_denied
from codemie.rest_api.security.authentication import authenticate, finish_authentication
from codemie.rest_api.security.user import User
from codemie_acs import bootstrap
from codemie_acs.rest_api import security
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade
from codemie_acs.service.context import get_request_context, reset_request_context, set_request_context
from codemie_acs.service.decision import ListAccess, Target
from tests.codemie_acs.capture import mode_reads, set_mode, statements
from tests.codemie_acs.login import load_user
from tests.codemie_acs.seed import seed

STREAM_ROUTE = "/acs-stream/{assistant_id}"
WRAPPED_STREAM_ROUTE = "/acs-wrapped-stream/{assistant_id}"
PLAIN_ROUTE = "/acs-plain/{assistant_id}"
LIST_THEN_STREAM_ROUTE = "/acs-list-then-stream/{assistant_id}"
LIST_THEN_PLAIN_ROUTE = "/acs-list-then-plain/{assistant_id}"
NO_FORM_ROUTE = "/acs-no-form"
FLAGLESS_FORM_ROUTE = "/acs-flagless-form"
FORM_ARGUMENTS = (Assistant, "assistant.read", raise_assistant_not_found, raise_assistant_view_denied)
STREAM_FORM = security.Authorized(*FORM_ARGUMENTS, stream=True)
PLAIN_FORM = security.Authorized(*FORM_ARGUMENTS)
LIST_FORM = security.Visible(Assistant, "assistant.list")


class _FlaglessForm(security.AcsForm):
    def __call__(self, _user: Annotated[User, Depends(authenticate)]) -> None:
        return None


FLAGLESS_FORM = _FlaglessForm()


@pytest.fixture
def seeded(sync_engine):
    return seed(sync_engine)


@pytest.fixture
def owner(seeded) -> User:
    return load_user(seeded.users["O"])


@pytest.fixture
def request_context():
    token = set_request_context(None)
    yield
    reset_request_context(token)


@dataclasses.dataclass
class _Seen:
    endpoint_time_parts: list = dataclasses.field(default_factory=list)
    body_modes: list = dataclasses.field(default_factory=list)


def _client(user: User, sync_engine, seen: _Seen) -> TestClient:
    test_app = FastAPI()
    test_app.add_exception_handler(ExtendedHTTPException, main_app.exception_handlers[ExtendedHTTPException])
    bootstrap.install(test_app)

    async def with_ending(request: Request) -> User:
        return finish_authentication(request, user)

    test_app.dependency_overrides[authenticate] = with_ending

    def body(assistant_id: str) -> Iterator[bytes]:
        set_mode(sync_engine, AcsMode.ENFORCE)
        decision = facade.check(
            get_request_context(), "assistant.read", Target("assistant", assistant_id), STREAM_ROUTE, model=Assistant
        )
        seen.body_modes.append(decision.mode)
        yield b"done"

    @test_app.get(STREAM_ROUTE)
    def stream(assistant_id: str, _decision=Depends(STREAM_FORM)):
        seen.endpoint_time_parts.append(get_request_context().time)
        return StreamingResponse(body(assistant_id))

    def wrapped(decision=Depends(STREAM_FORM)):
        return decision

    @test_app.get(WRAPPED_STREAM_ROUTE)
    def wrapped_stream(assistant_id: str, _decision=Depends(wrapped)):
        seen.endpoint_time_parts.append(get_request_context().time)
        return StreamingResponse(body(assistant_id))

    @test_app.get(PLAIN_ROUTE)
    def plain(_decision=Depends(PLAIN_FORM)):
        seen.endpoint_time_parts.append(get_request_context().time)
        return {"ok": True}

    @test_app.get(LIST_THEN_STREAM_ROUTE)
    def list_then_stream(access: ListAccess = Depends(LIST_FORM), _decision=Depends(STREAM_FORM)):
        seen.endpoint_time_parts.append(get_request_context().time)
        return {"listed": isinstance(access, ListAccess)}

    @test_app.get(LIST_THEN_PLAIN_ROUTE)
    def list_then_plain(access: ListAccess = Depends(LIST_FORM), _decision=Depends(PLAIN_FORM)):
        seen.endpoint_time_parts.append(get_request_context().time)
        return {"listed": isinstance(access, ListAccess)}

    @test_app.get(NO_FORM_ROUTE)
    def no_form(_user: User = Depends(authenticate)):
        seen.endpoint_time_parts.append(get_request_context().time)
        return {"ok": True}

    @test_app.get(FLAGLESS_FORM_ROUTE)
    def flagless_form(_form=Depends(FLAGLESS_FORM)):
        seen.endpoint_time_parts.append(get_request_context().time)
        return {"ok": True}

    return TestClient(test_app)


def test_a_flagged_route_reads_the_current_mode_at_each_use(seeded, owner, sync_engine):
    seen = _Seen()
    client = _client(owner, sync_engine, seen)

    with statements() as executed:
        response = client.get(STREAM_ROUTE.format(assistant_id=seeded.assistant_id("P")))

    assert response.status_code == 200
    assert response.content == b"done"
    assert seen.endpoint_time_parts == [None]
    assert seen.body_modes == [AcsMode.ENFORCE]
    assert len(mode_reads(executed)) == 2


def test_a_flagged_form_under_a_wrapper_dependency_reads_the_current_mode_at_each_use(seeded, owner, sync_engine):
    seen = _Seen()
    client = _client(owner, sync_engine, seen)

    with statements() as executed:
        response = client.get(WRAPPED_STREAM_ROUTE.format(assistant_id=seeded.assistant_id("P")))

    assert security.route_streams(_route(client.app, WRAPPED_STREAM_ROUTE)) is True
    assert response.status_code == 200
    assert response.content == b"done"
    assert seen.endpoint_time_parts == [None]
    assert seen.body_modes == [AcsMode.ENFORCE]
    assert len(mode_reads(executed)) == 2


def test_a_list_use_before_the_flagged_check_stores_no_mode(seeded, owner, sync_engine):
    seen = _Seen()
    client = _client(owner, sync_engine, seen)

    with statements() as executed:
        response = client.get(LIST_THEN_STREAM_ROUTE.format(assistant_id=seeded.assistant_id("P")))

    assert response.status_code == 200
    assert response.json() == {"listed": True}
    assert seen.endpoint_time_parts == [None]
    assert len(mode_reads(executed)) == 2


def test_an_unflagged_route_reads_the_mode_once_for_two_uses(seeded, owner, sync_engine):
    seen = _Seen()
    client = _client(owner, sync_engine, seen)

    with statements() as executed:
        response = client.get(LIST_THEN_PLAIN_ROUTE.format(assistant_id=seeded.assistant_id("P")))

    assert response.status_code == 200
    assert len(mode_reads(executed)) == 1
    assert seen.endpoint_time_parts[0].value.mode is AcsMode.LEGACY


@pytest.mark.parametrize("route", [NO_FORM_ROUTE, FLAGLESS_FORM_ROUTE], ids=["no-acs-form", "form-without-flag"])
def test_a_route_without_the_flag_authenticates_with_no_statement_and_a_normal_context(
    route, seeded, owner, sync_engine
):
    seen = _Seen()
    client = _client(owner, sync_engine, seen)

    with statements() as executed:
        response = client.get(route)

    assert response.status_code == 200
    assert executed == []
    assert len(seen.endpoint_time_parts) == 1
    assert seen.endpoint_time_parts[0] is not None
    assert seen.endpoint_time_parts[0].value is None


def _bare_request(route: object | None = None) -> Request:
    scope = {"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""}
    if route is not None:
        scope["route"] = route
    return Request(scope)


def test_authentication_without_a_route_in_scope_makes_a_normal_context(owner, request_context):
    with statements() as executed:
        finish_authentication(_bare_request(), owner)

    assert executed == []
    assert get_request_context().time is not None


class _BrokenRoute:
    path = "/acs-broken"

    @property
    def dependant(self):
        raise RuntimeError("broken dependant")


def test_a_broken_route_makes_a_normal_context_and_logs_the_path(owner, request_context, captured_logs):
    finish_authentication(_bare_request(_BrokenRoute()), owner)

    assert get_request_context().time is not None
    errors = [r for r in captured_logs if r.level >= logging.ERROR]
    assert len(errors) == 1
    assert "/acs-broken" in errors[0].message


def _route(test_app: FastAPI, path: str) -> APIRoute:
    return next(r for r in test_app.routes if isinstance(r, APIRoute) and r.path == path)


def test_the_scan_result_stays_on_the_route(owner, sync_engine):
    test_app = _client(owner, sync_engine, _Seen()).app
    stream_route = _route(test_app, STREAM_ROUTE)
    plain_route = _route(test_app, PLAIN_ROUTE)

    assert security.route_streams(stream_route) is True
    assert security.route_streams(plain_route) is False
    stream_route.dependant = None

    assert security.route_streams(stream_route) is True
