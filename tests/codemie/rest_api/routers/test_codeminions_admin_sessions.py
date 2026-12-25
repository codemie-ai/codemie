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

"""CodeMinions admin session router (C135): flag gate, admin check, kept routes, removed routes, error mapping."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel

from codemie.configs import config
from codemie.configs.customer_config import CustomerConfig
from codemie.configs.logger import logger
from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    ApprovalKind,
    ApprovalState,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsEventCounter,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
    utcnow,
)
from codemie.rest_api.routers.codeminions_admin_sessions import (
    approval_service,
    router,
    session_messages,
    session_service,
)
from codemie.rest_api.routers import codeminions_admin_sessions as routes_module
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.codeminions import wiring
from codemie.service.codeminions.approval_notice import ApprovalNotices
from codemie.service.codeminions.approvals import ApprovalService
from codemie.service.codeminions.channel.host_channel import OutboxHostChannel
from codemie.service.codeminions.sessions.messages import InvalidCursor, SessionMessages
from codemie.service.codeminions.sessions.refusals import Busy, RetentionOver
from codemie.service.codeminions.sessions.service import (
    CodeMinionsSessionService,
    CodeMinionsUnavailable,
    SessionConflict,
    SessionNotFound,
    SessionView,
    StartRequest,
)
from tests.codemie.service.codeminions.approval_decisions import record
from tests.codemie.service.codeminions.sessions.conftest import FakeHostChannel, FakePort, FakeRuntime
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.codeminions_approval_rows import DECISION_TABLES

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOutboxMessage.__table__,
]
SID = "11111111-1111-1111-1111-111111111111"
BASE = "/v1/admin/codeminions/sessions"
ENDPOINTS = [
    ("GET", BASE, None),
    ("GET", f"{BASE}/{SID}", None),
    ("GET", f"{BASE}/{SID}/events", None),
    ("GET", f"{BASE}/{SID}/approvals", None),
    ("POST", f"{BASE}/{SID}/stop", None),
    ("POST", f"{BASE}/{SID}/stop", {"reason": "cleanup"}),
    ("POST", f"{BASE}/{SID}/revoke", None),
]
REMOVED = [
    ("POST", BASE, {"task": "t", "configuration": {}}),
    ("POST", f"{BASE}/{SID}/messages", {"text": "hi"}),
    ("POST", f"{BASE}/{SID}/answers", {"question_id": "q-1", "answer": "yes"}),
    ("POST", f"{BASE}/{SID}/approvals/a-1", {"action": "allow"}),
    ("POST", f"{BASE}/{SID}/continue", None),
    ("POST", f"{BASE}/{SID}/resume", None),
    ("POST", f"{BASE}/{SID}/restore", None),
    ("POST", f"{BASE}/{SID}/suspend", None),
]


def _flag(enabled: bool):
    return patch.object(CustomerConfig, "is_feature_enabled", return_value=enabled)


def _make_user(monkeypatch, *, admin: bool) -> User:
    # ENV=local makes every user an admin; pin a non-local mode so is_admin is what the test sets.
    monkeypatch.setattr(config, "ENV", "dev")
    return User(id="u-1", username="u1", is_admin=admin)


@pytest.fixture(autouse=True)
def egress_settings(monkeypatch):
    """The egress URLs ``session.start`` is built from; the helper that starts a session needs them."""
    monkeypatch.setattr(config, "CODEMINIONS_GATEWAY_BASE_URL", "https://gateway.example.invalid")
    monkeypatch.setattr(config, "CODEMINIONS_LLM_BASE_URL", "https://llm.example.invalid")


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


def _call(client: TestClient, method: str, path: str, body):
    return client.request(method, path, json=body)


# --- AC1: flag and admin gates ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("method", "path", "body"), ENDPOINTS)
def test_flag_off_answers_404_without_credentials(app, method, path, body):
    with _flag(False):
        response = _call(TestClient(app), method, path, body)
    assert response.status_code == 404


@pytest.mark.parametrize(("method", "path", "body"), ENDPOINTS)
def test_flag_off_answers_404_with_credentials(app, monkeypatch, method, path, body):
    _login(app, _make_user(monkeypatch, admin=True))
    with _flag(False):
        response = _call(TestClient(app), method, path, body)
    assert response.status_code == 404


@pytest.mark.parametrize(("method", "path", "body"), ENDPOINTS)
def test_flag_on_non_admin_answers_403(app, monkeypatch, method, path, body):
    _login(app, _make_user(monkeypatch, admin=False))
    with _flag(True):
        response = _call(TestClient(app), method, path, body)
    assert response.status_code == 403


def test_flag_env_override_off_answers_404(app, monkeypatch):
    monkeypatch.setenv("FEATURE_CODEMINIONS", "false")
    response = TestClient(app).get(BASE)
    assert response.status_code == 404


# --- C135: the removed routes ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(("method", "path", "body"), REMOVED)
def test_removed_admin_routes_gone(app, monkeypatch, method, path, body):
    _login(app, _make_user(monkeypatch, admin=True))
    with _flag(True):
        response = _call(TestClient(app), method, path, body)
    assert response.status_code in (404, 405)


# --- happy paths through the real service on the sqlite repository and fakes ----------------------------------------


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def host() -> FakeHostChannel:
    return FakeHostChannel()


@pytest.fixture
def service(engine, host) -> CodeMinionsSessionService:
    return CodeMinionsSessionService(CodeMinionsSessionRepository(engine=engine), FakeRuntime(FakePort()), host)


@pytest.fixture
def real_client(app, monkeypatch, service):
    app.dependency_overrides[session_service] = lambda: service
    _login(app, _make_user(monkeypatch, admin=True))
    with _flag(True):
        yield TestClient(app)


async def _start(service) -> str:
    view = await service.start(User(id="u-1", username="u1"), StartRequest("fix the build", {}, template="tpl-a"))
    return view.id


def test_get_list_and_stop_for_admin(real_client, service):
    sid = asyncio.run(_start(service))

    got = real_client.get(f"{BASE}/{sid}").json()
    assert (got["id"], got["state"], got["user_id"], got["task"]) == (
        sid,
        SessionState.STARTING,
        "u-1",
        "fix the build",
    )
    assert [item["id"] for item in real_client.get(BASE).json()] == [sid]

    stopped = real_client.post(f"{BASE}/{sid}/stop")
    assert stopped.status_code == 200
    assert stopped.json()["state"] == SessionState.STOPPED
    assert stopped.json()["stop_reason"] == "admin"


def test_stop_with_a_reason_keeps_stop_reason_admin_and_logs_the_reason(real_client, service, codemie_log):
    sid = asyncio.run(_start(service))

    stopped = real_client.post(f"{BASE}/{sid}/stop", json={"reason": "ticket 42 cleanup"})

    assert stopped.status_code == 200
    assert stopped.json()["stop_reason"] == "admin"
    assert "ticket 42 cleanup" in codemie_log.text


def test_admin_stop_reason_too_long_422(real_client, service):
    sid = asyncio.run(_start(service))

    response = real_client.post(f"{BASE}/{sid}/stop", json={"reason": "x" * 501})

    assert response.status_code == 422
    assert real_client.post(f"{BASE}/{sid}/stop", json={"reason": "x" * 500}).status_code == 200


def test_revoke_returns_the_session_view_and_takes_an_optional_reason(real_client, service, codemie_log):
    sid = asyncio.run(_start(service))
    started = real_client.get(f"{BASE}/{sid}").json()

    revoked = real_client.post(f"{BASE}/{sid}/revoke", json={"reason": "leaked token"})

    assert revoked.status_code == 200
    body = revoked.json()
    assert body["id"] == sid
    assert body["revoked"] is True
    assert body["revoked_at"] is not None
    assert body["state"] == SessionState.STOPPED
    assert body["stop_reason"] == "revoked"
    assert body["version"] > started["version"]
    assert "leaked token" in codemie_log.text
    assert real_client.post(f"{BASE}/{SID}/revoke").status_code == 404
    assert real_client.post(f"{BASE}/{sid}/revoke", json={"reason": "x" * 501}).status_code == 422


class _RevokeStopStub:
    """Service stub for the revoke route: revoke answers, then the inline stop does ``stop_effect``."""

    def __init__(self, stop_effect):
        self._stop_effect = stop_effect
        self.stop_calls: list[tuple] = []
        self.gets = 0

    async def revoke(self, session_id):
        return {"id": session_id, "revoked": True}

    async def stop(self, session_id, **kwargs):
        self.stop_calls.append((session_id, kwargs))
        return await self._stop_effect()

    def get(self, session_id):
        self.gets += 1
        return SessionView.model_construct(id=session_id, revoked=True, state=SessionState.STOPPED)


async def _stop_ok():
    return None


async def _stop_busy():
    raise Busy("Session has a snapshot in progress")


async def _stop_unavailable():
    raise CodeMinionsUnavailable("down")


async def _stop_hangs():
    await asyncio.sleep(30)


@pytest.mark.parametrize(
    "stop_effect",
    [_stop_ok, _stop_busy, _stop_unavailable, _stop_hangs],
    ids=["succeeds", "busy", "unavailable", "cut_off"],
)
def test_revoke_route_answers_200_when_inline_stop_busy_unavailable_or_cut_off(
    app, monkeypatch, codemie_log, stop_effect
):
    monkeypatch.setattr(routes_module, "REVOKE_STOP_TIMEOUT_S", 0.05)
    stub = _RevokeStopStub(stop_effect)
    app.dependency_overrides[session_service] = lambda: stub
    _login(app, _make_user(monkeypatch, admin=True))
    with _flag(True):
        response = _call(TestClient(app), "POST", f"{BASE}/{SID}/revoke", None)

    assert response.status_code == 200
    assert response.json()["revoked"] is True
    assert response.json()["state"] == SessionState.STOPPED
    assert stub.stop_calls == [(SID, {"stop_reason": "revoked"})]
    assert stub.gets == 1


def test_revoke_route_bounds_the_inline_stop_at_five_seconds():
    assert routes_module.REVOKE_STOP_TIMEOUT_S == 5


def test_unknown_session_get_is_404(real_client):
    assert real_client.get(f"{BASE}/{SID}").status_code == 404


@pytest.fixture
def codemie_log(caplog):
    """caplog wired to the project logger, which does not propagate to root; a probe line proves it captures."""
    caplog.handler.setLevel(logging.DEBUG)
    logger.addHandler(caplog.handler)
    level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.debug("codemie-log-probe")
    assert "codemie-log-probe" in caplog.text
    yield caplog
    logger.setLevel(level)
    logger.removeHandler(caplog.handler)


# --- error mapping through a stubbed service ------------------------------------------------------------------------


class _RaisingService:
    def __init__(self, exc: Exception):
        self._exc = exc

    def get(self, *_a, **_k):
        raise self._exc

    def list(self, *_a, **_k):
        raise self._exc

    async def stop(self, *_a, **_k):
        raise self._exc

    async def revoke(self, *_a, **_k):
        raise self._exc

    def events(self, *_a, **_k):
        raise self._exc

    def approvals(self, *_a, **_k):
        raise self._exc


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (SessionNotFound("nope"), 404),
        (SessionConflict("busy"), 409),
        (RetentionOver("over"), 410),
        (InvalidCursor("bad cursor"), 422),
        (CodeMinionsUnavailable("down"), 503),
    ],
)
@pytest.mark.parametrize(("method", "path", "body"), ENDPOINTS)
def test_service_errors_map_to_status(app, monkeypatch, exc, code, method, path, body):
    stub = _RaisingService(exc)
    app.dependency_overrides[session_service] = lambda: stub
    app.dependency_overrides[session_messages] = lambda: stub
    app.dependency_overrides[approval_service] = lambda: type("A", (), {"list": stub.list})()
    _login(app, _make_user(monkeypatch, admin=True))
    with _flag(True):
        response = _call(TestClient(app), method, path, body)
    assert response.status_code == code
    assert str(exc) in response.json()["error"]["message"]


# --- production wiring ----------------------------------------------------------------------------------------------


def test_session_service_builds_service_with_runtime_and_the_shared_outbox_channel():
    runtime = FakeRuntime(FakePort())
    service = session_service(runtime)
    assert isinstance(service, CodeMinionsSessionService)
    assert service._runtime is runtime
    assert isinstance(service._host, OutboxHostChannel)
    assert session_service(runtime)._host is service._host


# --- admin approvals list (read-only) -------------------------------------------------------------------------------


@pytest.fixture
def approvals_env(app, monkeypatch, engine):
    tables = [
        *TABLES,
        *DECISION_TABLES,
        CodeMinionsSessionEvent.__table__,
        CodeMinionsEventCounter.__table__,
    ]
    SQLModel.metadata.create_all(engine, tables=tables)
    sessions = CodeMinionsSessionRepository(engine=engine)
    service = ApprovalService(CodeMinionsApprovalRepository(engine=engine), sessions)
    app.dependency_overrides[approval_service] = lambda: service
    _login(app, _make_user(monkeypatch, admin=True))
    with _flag(True):
        yield TestClient(app), service, sessions


def _new_session(sessions) -> str:
    return sessions.insert_session(user_id="u1", task="t", configuration={}, actor_name=f"cm-{uuid4().hex[:8]}").id


def _new_approval(service, sid, scope=None) -> str:
    return service.request(sid, "authz", "/push", ApprovalKind.GIT_PUSH, scope=scope or {"ref": "main"}).id


def test_admin_lists_pending_approvals_with_cards(approvals_env):
    client, service, sessions = approvals_env
    sid = _new_session(sessions)
    approval_id = _new_approval(service, sid)
    response = client.get(f"{BASE}/{sid}/approvals")
    assert response.status_code == 200
    [item] = response.json()
    assert item["id"] == approval_id
    assert item["state"] == ApprovalState.PENDING
    assert item["card"]["pending_tool_call_id"] == approval_id
    assert item["card"]["tool_name"] == ApprovalKind.GIT_PUSH
    assert item["card"]["tool_args"] == {"ref": "main"}


def test_list_filters_by_state(approvals_env):
    client, service, sessions = approvals_env
    sid = _new_session(sessions)
    approval_id = _new_approval(service, sid)
    record(service, sid, approval_id, "deny", "u-1")
    assert client.get(f"{BASE}/{sid}/approvals").json() == []
    denied = client.get(f"{BASE}/{sid}/approvals", params={"state": "denied"}).json()
    assert [item["id"] for item in denied] == [approval_id]


def test_unknown_session_approvals_is_404(approvals_env):
    client, _service, _sessions = approvals_env
    assert client.get(f"{BASE}/{SID}/approvals").status_code == 404


def test_approval_service_carries_the_notice_hook_on_the_shared_channel():
    runtime = FakeRuntime(FakePort())
    built = approval_service(runtime)
    assert isinstance(built, ApprovalService)
    assert isinstance(built._hook, ApprovalNotices)
    assert built._hook._host is session_service(runtime)._host
    assert isinstance(wiring.approval_service(), ApprovalService)


# --- admin events (S0 shape) ----------------------------------------------------------------------------------------

MESSAGE_TABLES = [
    *TABLES,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsOwnerLease.__table__,
]


class _Seeded:
    """A session row with an open binding and stored events."""

    def __init__(self, engine):
        self.engine = engine
        with Session(engine) as db:
            session = CodeMinionsSession(
                user_id="u-1", task="t", state=SessionState.WORK, phase=SessionPhase.WORK, size="standard"
            )
            db.add(session)
            db.flush()
            db.add(CodeMinionsBinding(session_id=session.id, actor_name=f"actor-{session.id}", claimed_at=utcnow()))
            db.commit()
            self.id = session.id

    def events(self, *positions: tuple[int, int]) -> None:
        with Session(self.engine) as db:
            for generation, seq in positions:
                db.add(
                    CodeMinionsSessionEvent(
                        session_id=self.id,
                        origin="host",
                        generation=generation,
                        seq=seq,
                        ordinal=generation * 1_000_000 + seq,  # increases in (generation, seq) order
                        time="2026-01-01T00:00:00Z",
                        kind="agent.message",
                        source="host",
                        payload={},
                    )
                )
            db.commit()


@pytest.fixture
def message_engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=MESSAGE_TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def msg_client(app, monkeypatch, message_engine, host):
    repository = CodeMinionsSessionRepository(engine=message_engine)
    sessions = CodeMinionsSessionService(repository, FakeRuntime(FakePort()), host)
    messages = SessionMessages(repository, CodeMinionsEventRepository(engine=message_engine), sessions, host)
    app.dependency_overrides[session_service] = lambda: sessions
    app.dependency_overrides[session_messages] = lambda: messages
    _login(app, _make_user(monkeypatch, admin=True))
    with _flag(True):
        yield TestClient(app)


def test_events_of_an_unknown_session_is_404(msg_client):
    assert msg_client.get(f"{BASE}/{SID}/events").status_code == 404


def test_events_paging_across_generation_change_returns_each_row_once(msg_client, message_engine):
    seeded = _Seeded(message_engine)
    positions = [(1, 1), (1, 2), (1, 3), (2, 1), (2, 2), (2, 3), (2, 4)]
    seeded.events(*positions)

    seen, cursor = [], None
    for _ in range(10):
        params = {"limit": 3, **({"cursor": cursor} if cursor else {})}
        page = msg_client.get(f"{BASE}/{seeded.id}/events", params=params).json()
        seen.extend((row["generation"], row["seq"]) for row in page["events"])
        cursor = page["next"]
        if cursor is None:
            break
    assert seen == positions


def test_events_pages_carry_origin_and_an_ordinal_only_cursor(msg_client, message_engine):
    seeded = _Seeded(message_engine)
    seeded.events((1, 1), (1, 2))

    page = msg_client.get(f"{BASE}/{seeded.id}/events", params={"limit": 1}).json()

    assert [(row["origin"], row["seq"]) for row in page["events"]] == [("host", 1)]
    decoded = json.loads(base64.urlsafe_b64decode(page["next"] + "=" * (-len(page["next"]) % 4)))
    assert decoded == [1_000_001]


def test_events_limit_is_capped_and_empty_page_has_no_next(msg_client, message_engine, monkeypatch):
    monkeypatch.setattr(config, "CODEMINIONS_EVENTS_PAGE_MAX", 2)
    seeded = _Seeded(message_engine)
    assert msg_client.get(f"{BASE}/{seeded.id}/events").json() == {"events": [], "next": None}
    seeded.events((1, 1), (1, 2), (1, 3))
    page = msg_client.get(f"{BASE}/{seeded.id}/events", params={"limit": 50}).json()
    assert [row["seq"] for row in page["events"]] == [1, 2]
    assert page["next"] is not None


@pytest.mark.parametrize(
    "cursor",
    ["!!!", "bm90LWpzb24", "W10", "WzEsICJ4Il0", "WzEsMl0", "Wy0xXQ", "WzEuNV0", "W3RydWVd", "WzEsMiwzXQ"],
    # not base64, not JSON, [], [1, "x"], the old [1, 2], [-1], [1.5], [true], [1, 2, 3]
)
def test_events_with_an_invalid_cursor_is_422(msg_client, message_engine, cursor):
    seeded = _Seeded(message_engine)
    assert msg_client.get(f"{BASE}/{seeded.id}/events", params={"cursor": cursor}).status_code == 422
