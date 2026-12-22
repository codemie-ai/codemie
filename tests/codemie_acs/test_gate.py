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

from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any, NoReturn

import pytest
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import app as main_app
from codemie.rest_api.security.authentication import authenticate, finish_authentication
from codemie.rest_api.security.user import User
from codemie_acs import bootstrap
from codemie_acs.legacy.adapter import LegacyAdapter
from codemie_acs.rest_api.security import Gate, anonymous_context, route_streams
from codemie_acs.service import facade
from codemie_acs.service.codes import AcsDenialError
from codemie_acs.service.context import (
    AcsChannel,
    AcsContext,
    AcsTimePart,
    SubjectType,
    get_request_context,
    make_context,
    reset_request_context,
    set_request_context,
)
from codemie_acs.service.decision import ObjectDecision
from codemie_acs.service.errors import AcsError
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.registry import named_operation
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.sync import sync
from tests.codemie_acs.acs_rows import (
    add_lifetime,
    add_member,
    add_override,
    add_project_name,
    add_subject,
    assign_permissions,
)
from tests.codemie_acs.capture import Logged, mode_reads, set_mode, statements
from codemie_acs.vocabulary import OverrideEffect

HOLDER = "holder"
PROJECT = "alpha"
ROUTE_PATH = "/v1/gate/{thing_id}"
PLATFORM_PERMISSION = "data-source:import"
CONVERSATION_ADMIN_PERMISSION = "conversation:admin-read"
OBJECT_PERMISSION = "assistant:read"
UNKNOWN_PERMISSION = "no-such:permission"


class _Refused(Exception):
    pass


def _raises_refused() -> NoReturn:
    raise _Refused("denied")


@pytest.fixture
def world(sync_engine):
    sync(SHIPPED_REGISTRY)
    set_mode(sync_engine, AcsMode.ENFORCE)
    add_subject(sync_engine, HOLDER)
    project_key = add_lifetime(sync_engine, ())
    add_project_name(sync_engine, project_key, PROJECT)
    return SimpleNamespace(engine=sync_engine, project_key=project_key)


@pytest.fixture
def request_context() -> Iterator[None]:
    token = set_request_context(make_context(User(id=HOLDER, username=HOLDER, name=HOLDER), "corr"))
    yield
    reset_request_context(token)


def _request() -> Any:
    return SimpleNamespace(scope={"route": SimpleNamespace(path=ROUTE_PATH)})


def _run(gate: Gate) -> ObjectDecision:
    return gate(_request(), User(id=HOLDER, username=HOLDER, name=HOLDER))


def _hold(world, *codes: str, project: bool = False) -> None:
    assign_permissions(world.engine, HOLDER, codes, world.project_key if project else None)


def _check_failures(records: list[Logged]) -> list[Logged]:
    return [record for record in records if record.message.startswith("acs_check_failed:")]


@pytest.mark.parametrize("permission", [PLATFORM_PERMISSION, CONVERSATION_ADMIN_PERMISSION])
def test_gate_of_a_held_permission_continues_in_enforce(world, request_context, permission):
    _hold(world, permission)

    decision = _run(Gate(permission))

    assert (decision.allowed, decision.mode) == (True, AcsMode.ENFORCE)


@pytest.mark.parametrize("permission", [PLATFORM_PERMISSION, CONVERSATION_ADMIN_PERMISSION])
def test_gate_of_a_permission_not_held_is_403_access_denied_in_enforce(world, request_context, permission):
    with pytest.raises(AcsDenialError) as caught:
        _run(Gate(permission))

    assert (caught.value.code, caught.value.details) == (403, {"acs_code": "access_denied"})


def test_gate_of_a_project_scoped_platform_assignment_is_denied_in_enforce(world, request_context):
    add_member(world.engine, world.project_key, HOLDER)
    _hold(world, PLATFORM_PERMISSION, project=True)

    with pytest.raises(AcsDenialError):
        _run(Gate(PLATFORM_PERMISSION))


def test_gate_of_a_denied_platform_permission_is_refused_in_enforce(world, request_context):
    _hold(world, PLATFORM_PERMISSION)
    add_override(world.engine, HOLDER, PLATFORM_PERMISSION, OverrideEffect.DENY)

    with pytest.raises(AcsDenialError):
        _run(Gate(PLATFORM_PERMISSION))


def test_gate_refusal_in_enforce_is_403_access_denied_even_with_a_passed_denied(world, request_context):
    with pytest.raises(AcsDenialError) as caught:
        _run(Gate(PLATFORM_PERMISSION, _raises_refused))

    assert (caught.value.code, caught.value.details) == (403, {"acs_code": "access_denied"})


@pytest.mark.parametrize("permission", [OBJECT_PERMISSION, UNKNOWN_PERMISSION])
def test_gate_of_a_permission_it_cannot_take_is_the_acs_500_before_the_mode_read(
    world, request_context, captured_logs, permission
):
    with statements() as executed, pytest.raises(AcsError) as caught:
        _run(Gate(permission))

    assert (caught.value.code, caught.value.message) == (500, "Access check failed")
    assert len(_check_failures(captured_logs)) == 1
    assert f"site={ROUTE_PATH}," in _check_failures(captured_logs)[0].message
    assert mode_reads(executed) == []


def test_equal_gate_arguments_give_equal_callables_with_equal_hashes():
    first = Gate(PLATFORM_PERMISSION, _raises_refused)
    second = Gate(PLATFORM_PERMISSION, _raises_refused)

    assert first == second
    assert hash(first) == hash(second)
    assert {first: "override"}[second] == "override"
    assert Gate(PLATFORM_PERMISSION) != Gate(PLATFORM_PERMISSION, stream=True)


def _route_of(gate: Gate) -> APIRoute:
    router = APIRouter()

    def handler(decision: ObjectDecision = Depends(gate)) -> ObjectDecision:
        return decision

    router.add_api_route(ROUTE_PATH, handler, methods=["GET"])
    return router.routes[0]


def test_a_route_with_a_streaming_gate_streams():
    assert route_streams(_route_of(Gate(PLATFORM_PERMISSION, stream=True))) is True


def test_a_route_with_a_plain_gate_does_not_stream():
    assert route_streams(_route_of(Gate(PLATFORM_PERMISSION))) is False


@pytest.fixture
def legacy_entries(world, monkeypatch) -> Callable[[dict[str, Callable[[User, Any], bool]]], None]:
    set_mode(world.engine, AcsMode.LEGACY)

    def register(checks: dict[str, Callable[[User, Any], bool]]) -> None:
        monkeypatch.setitem(facade._implementations, AcsMode.LEGACY, LegacyAdapter(checks))

    return register


def _platform_operation() -> str:
    operation = named_operation(PLATFORM_PERMISSION)
    assert operation is not None
    return operation


def test_legacy_gate_continues_when_the_entry_says_yes(legacy_entries, request_context):
    legacy_entries({_platform_operation(): lambda user, _target: True})

    decision = _run(Gate(PLATFORM_PERMISSION))

    assert (decision.allowed, decision.mode) == (True, AcsMode.LEGACY)


def test_legacy_gate_raises_the_passed_denied_when_the_entry_says_no(legacy_entries, request_context):
    legacy_entries({_platform_operation(): lambda user, _target: False})

    with pytest.raises(_Refused, match="^denied$"):
        _run(Gate(PLATFORM_PERMISSION, _raises_refused))


def test_legacy_gate_with_no_denied_is_403_access_denied_when_the_entry_says_no(legacy_entries, request_context):
    legacy_entries({_platform_operation(): lambda user, _target: False})

    with pytest.raises(AcsDenialError) as caught:
        _run(Gate(PLATFORM_PERMISSION))

    assert (caught.value.code, caught.value.details) == (403, {"acs_code": "access_denied"})


def test_legacy_gate_of_an_operation_with_no_entry_is_the_acs_500_with_one_log_line(
    legacy_entries, request_context, captured_logs
):
    legacy_entries({})

    with pytest.raises(AcsError) as caught:
        _run(Gate(PLATFORM_PERMISSION))

    assert (caught.value.code, caught.value.message) == (500, "Access check failed")
    assert len(_check_failures(captured_logs)) == 1


def test_the_api_exports_the_forms_and_the_authorize_pieces():
    from codemie_acs import api
    from codemie_acs.service.authorize import authorize
    from codemie_acs.service.decision import ObjectTarget, OwnedTarget, ProjectTarget

    assert (api.Gate, api.authorize) == (Gate, authorize)
    assert (api.ObjectTarget, api.OwnedTarget, api.ProjectTarget) == (ObjectTarget, OwnedTarget, ProjectTarget)


GATE_ROUTE = "/test-gate"
HOLDER_USER = User(id=HOLDER, username=HOLDER, name=HOLDER)


def _gate_client(authentication: Callable[[Request], Any]) -> TestClient:
    test_app = FastAPI()
    test_app.add_exception_handler(ExtendedHTTPException, main_app.exception_handlers[ExtendedHTTPException])
    bootstrap.install(test_app)
    test_app.dependency_overrides[authenticate] = authentication

    @test_app.get(GATE_ROUTE)
    def gated(decision: ObjectDecision = Depends(Gate(PLATFORM_PERMISSION))):
        return {"allowed": decision.allowed}

    return TestClient(test_app)


async def _with_context(request: Request) -> User:
    return finish_authentication(request, HOLDER_USER)


async def _with_no_context(_request: Request) -> User:
    return HOLDER_USER


def test_a_gate_route_answers_a_holder_over_http_in_enforce(world):
    _hold(world, PLATFORM_PERMISSION)

    response = _gate_client(_with_context).get(GATE_ROUTE)

    assert (response.status_code, response.json()) == (200, {"allowed": True})


def test_a_gate_route_refuses_a_non_holder_over_http_with_the_access_denied_body_in_enforce(world):
    response = _gate_client(_with_context).get(GATE_ROUTE)

    assert response.status_code == 403
    assert response.json()["error"]["message"] == "Access denied"
    assert response.json()["error"]["details"] == {"acs_code": "access_denied"}


def test_a_gate_route_with_no_request_context_is_the_acs_500_over_http(world):
    _hold(world, PLATFORM_PERMISSION)

    response = _gate_client(_with_no_context).get(GATE_ROUTE)

    assert response.status_code == 500
    assert response.json()["error"]["message"] == "Access check failed"


ANONYMOUS_PERMISSION = "public:read"
ANONYMOUS_ROUTE = "/test-anonymous-gate"
CORRELATION_ID = "corr-anonymous"
INVALID_AUTHORIZATION = {"Authorization": "Bearer not-a-valid-token"}


async def _authentication_must_not_run(_request: Request) -> User:
    raise AssertionError("authenticate was called")


def _anonymous_client(gate: Gate, seen: list[AcsContext | None], *, correlation_id: str | None) -> TestClient:
    test_app = FastAPI()
    test_app.add_exception_handler(ExtendedHTTPException, main_app.exception_handlers[ExtendedHTTPException])
    bootstrap.install(test_app)
    test_app.dependency_overrides[authenticate] = _authentication_must_not_run

    if correlation_id is not None:

        @test_app.middleware("http")
        async def correlate(request: Request, call_next):
            request.state.uuid = correlation_id
            return await call_next(request)

    @test_app.get(ANONYMOUS_ROUTE)
    def gated(decision: ObjectDecision = Depends(gate)):
        seen.append(get_request_context())
        return {"allowed": decision.allowed}

    return TestClient(test_app)


def _assert_anonymous(context: AcsContext | None) -> AcsContext:
    assert context is not None
    assert context.subject_type is SubjectType.ANONYMOUS
    assert (context.effective_subject.id, context.effective_subject.user) == ("anonymous", None)
    assert context.caller == context.effective_subject
    assert context.credential_subject is None
    assert context.channel is AcsChannel.ANONYMOUS
    return context


@pytest.mark.parametrize("mode", [AcsMode.LEGACY, AcsMode.ENFORCE])
@pytest.mark.parametrize("headers", [None, INVALID_AUTHORIZATION], ids=["no-token", "invalid-token"])
def test_an_anonymous_gate_route_answers_without_a_token_under_an_anonymous_context(world, mode, headers):
    set_mode(world.engine, mode)
    seen: list[AcsContext | None] = []

    response = _anonymous_client(Gate(ANONYMOUS_PERMISSION), seen, correlation_id=CORRELATION_ID).get(
        ANONYMOUS_ROUTE, headers=headers
    )

    assert (response.status_code, response.json()) == (200, {"allowed": True})
    context = _assert_anonymous(seen[0])
    assert context.correlation_id == CORRELATION_ID
    assert isinstance(context.time, AcsTimePart)


@pytest.mark.parametrize("mode", [AcsMode.LEGACY, AcsMode.ENFORCE])
def test_a_streaming_anonymous_gate_route_gives_a_context_with_no_time_part(world, mode):
    set_mode(world.engine, mode)
    seen: list[AcsContext | None] = []

    response = _anonymous_client(Gate(ANONYMOUS_PERMISSION, stream=True), seen, correlation_id=CORRELATION_ID).get(
        ANONYMOUS_ROUTE
    )

    assert response.status_code == 200
    assert _assert_anonymous(seen[0]).time is None


def test_an_anonymous_gate_route_with_no_request_uuid_gives_no_correlation_id(world):
    seen: list[AcsContext | None] = []

    response = _anonymous_client(Gate(ANONYMOUS_PERMISSION), seen, correlation_id=None).get(ANONYMOUS_ROUTE)

    assert response.status_code == 200
    assert _assert_anonymous(seen[0]).correlation_id is None


def _identity_calls(gate: Gate) -> list[Any]:
    form = _route_of(gate).dependant.dependencies[0]
    assert isinstance(form.call, Gate)
    return [dependency.call for dependency in form.dependencies]


def test_a_gate_of_an_anonymous_permission_depends_on_the_anonymous_context():
    assert _identity_calls(Gate(ANONYMOUS_PERMISSION)) == [anonymous_context]


@pytest.mark.parametrize("permission", [PLATFORM_PERMISSION, UNKNOWN_PERMISSION])
def test_a_gate_of_any_other_permission_depends_on_authenticate(permission):
    assert _identity_calls(Gate(permission)) == [authenticate]


def test_a_route_with_a_streaming_anonymous_gate_streams():
    assert route_streams(_route_of(Gate(ANONYMOUS_PERMISSION, stream=True))) is True


def test_equal_anonymous_gates_are_equal_with_equal_hashes():
    first = Gate(ANONYMOUS_PERMISSION)
    second = Gate(ANONYMOUS_PERMISSION)

    assert first == second
    assert hash(first) == hash(second)


def test_an_override_of_an_anonymous_gate_replaces_its_dependency():
    test_app = FastAPI()

    @test_app.get(ANONYMOUS_ROUTE)
    def gated(decision: Any = Depends(Gate(ANONYMOUS_PERMISSION))):
        return {"decision": decision}

    test_app.dependency_overrides[Gate(ANONYMOUS_PERMISSION)] = lambda: "overridden"

    response = TestClient(test_app).get(ANONYMOUS_ROUTE)

    assert (response.status_code, response.json()) == (200, {"decision": "overridden"})


def test_the_api_exports_the_anonymous_context():
    from codemie_acs import api

    assert api.anonymous_context is anonymous_context
