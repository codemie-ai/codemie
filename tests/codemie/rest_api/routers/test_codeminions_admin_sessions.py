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

"""CodeMinions admin session routers: /access, paged sessions, single/bulk actions, excluded_session_ids, and isolated events/approvals."""

from __future__ import annotations

import asyncio
import base64
import json
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session, SQLModel

from codemie.configs import config
from codemie.configs.customer_config import CustomerConfig
from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_bulk_repository import CodeMinionsBulkRepository
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    ApprovalKind,
    ApprovalState,
    CodeMinionsBackgroundTask,
    CodeMinionsBinding,
    CodeMinionsBulkOperation,
    CodeMinionsBulkOperationItem,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsOwnerLease,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionState,
)
from codemie.rest_api.models.codeminions_quota import CodeMinionsComputeUsage
from codemie.rest_api.models.user_management import UserDB, UserProject
from codemie.rest_api.routers import codeminions_admin_sessions as routes_module
from codemie.rest_api.routers.codeminions_admin_sessions import (
    access_router,
    admin_actions_service,
    admin_queries_service,
    approval_service,
    events_approvals_router,
    router,
    session_messages,
    session_service,
)
from codemie.rest_api.routers.codeminions_admin_projects import router as sibling_admin_projects_router
from codemie.rest_api.security import codeminions_admin_access as access_mod
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.codeminions import feature, wiring
from codemie.service.codeminions.approval_notice import ApprovalNotices
from codemie.service.codeminions.approvals import ApprovalService
from codemie.service.codeminions.channel.host_channel import OutboxHostChannel
from codemie.service.codeminions.sessions.admin_actions import AdminSessionActions
from codemie.service.codeminions.sessions.admin_queries import AdminQueryService
from codemie.service.codeminions.sessions.messages import SessionMessages
from codemie.service.codeminions.sessions.service import (
    CodeMinionsSessionService,
    CodeMinionsUnavailable,
    StartRequest,
)
from tests.codemie.codeminions_approval_rows import DECISION_TABLES
from tests.codemie.service.codeminions.approval_decisions import record
from tests.codemie.service.codeminions.sessions.conftest import FakeHostChannel, FakePort, FakeRuntime
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [
    UserDB.__table__,
    UserProject.__table__,
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsComputeUsage.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsBulkOperation.__table__,
    CodeMinionsBulkOperationItem.__table__,
    *DECISION_TABLES,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsOwnerLease.__table__,
]
SID = "11111111-1111-1111-1111-111111111111"
ACCESS_URL = "/v1/admin/codeminions/access"
BASE = "/v1/admin/codeminions/sessions"


@pytest.fixture(autouse=True)
def pin_env_and_egress(monkeypatch):
    monkeypatch.setattr(config, "ENV", "dev")
    monkeypatch.setattr(config, "CODEMINIONS_GATEWAY_BASE_URL", "https://gateway.example.invalid")
    monkeypatch.setattr(config, "CODEMINIONS_LLM_BASE_URL", "https://llm.example.invalid")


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


def _legacy_flag(enabled: bool):
    return patch.object(CustomerConfig, "is_feature_enabled", return_value=enabled)


@pytest.fixture
def app() -> FastAPI:
    app = FastAPI()
    app.include_router(access_router)
    app.include_router(events_approvals_router)
    app.include_router(router)
    app.include_router(sibling_admin_projects_router)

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
def host() -> FakeHostChannel:
    return FakeHostChannel()


@pytest.fixture
def runtime() -> FakeRuntime:
    return FakeRuntime(FakePort())


@pytest.fixture
def services(engine, host, runtime):
    repo = CodeMinionsSessionRepository(engine=engine)
    sess_svc = CodeMinionsSessionService(repo, runtime, host)
    bulk_repo = CodeMinionsBulkRepository(engine=engine)
    queries = AdminQueryService(engine)
    approvals = CodeMinionsApprovalRepository(engine=engine)
    actions = AdminSessionActions(
        engine=engine,
        sessions=repo,
        session_service=sess_svc,
        bulk_repo=bulk_repo,
        queries=queries,
        approvals=approvals,
        runtime=runtime,
    )
    messages = SessionMessages(repo, CodeMinionsEventRepository(engine=engine), sess_svc, host)
    approval_svc = ApprovalService(approvals, repo)
    return {
        "repo": repo,
        "session_service": sess_svc,
        "queries": queries,
        "actions": actions,
        "messages": messages,
        "approval_service": approval_svc,
    }


def _wire_services(app: FastAPI, services: dict) -> None:
    app.dependency_overrides[admin_queries_service] = lambda: services["queries"]
    app.dependency_overrides[admin_actions_service] = lambda: services["actions"]
    app.dependency_overrides[session_service] = lambda: services["session_service"]
    app.dependency_overrides[session_messages] = lambda: services["messages"]
    app.dependency_overrides[approval_service] = lambda: services["approval_service"]


def test_stop_revoked_inline_helper_removed():
    assert not hasattr(routes_module, "_stop_revoked_inline")


# --- Isolated flag-first events/approvals router & unchanged sibling router -----------------------------------------


@pytest.mark.parametrize("path", [f"{BASE}/{SID}/events", f"{BASE}/{SID}/approvals"])
def test_events_and_approvals_flag_off_unauth_answers_404(app, path):
    with _legacy_flag(False):
        assert TestClient(app).get(path).status_code == 404


@pytest.mark.parametrize("path", [f"{BASE}/{SID}/events", f"{BASE}/{SID}/approvals"])
def test_events_and_approvals_flag_on_non_global_answers_403(app, engine, path):
    proj_admin = _seed_user(engine, "u-proj", admin_projects=["proj-a"])
    _login(app, proj_admin)
    with _legacy_flag(True):
        assert TestClient(app).get(path).status_code == 403


def test_sibling_admin_projects_router_remains_404_when_flag_off(app):
    with _legacy_flag(False):
        assert TestClient(app).get("/v1/admin/codeminions/projects/proj-a/quota").status_code == 404


# --- Auth-first /access and sessions routes -------------------------------------------------------------------------


def test_access_endpoint_auth_first_and_role_capabilities(app, engine, patch_access_db, services):
    _wire_services(app, services)
    global_admin = _seed_user(engine, "u-global", is_admin=True)
    proj_admin = _seed_user(engine, "u-proj", admin_projects=["proj-a"])
    auditor = _seed_user(engine, "u-aud", is_auditor=True)
    ordinary = _seed_user(engine, "u-ord")

    # Unauthenticated -> 401 even when flag is off
    async def _unauth():
        raise ExtendedHTTPException(code=401, message="Unauthorized")

    app.dependency_overrides[authenticate] = _unauth
    with _flag(False):
        assert TestClient(app).get(ACCESS_URL).status_code == 401

    # Flag off: global admin gets 200 (feature_enabled=False), project admin gets 404
    _login(app, global_admin)
    with _flag(False):
        resp = TestClient(app).get(ACCESS_URL)
        assert resp.status_code == 200
        body = resp.json()
        assert body["feature_enabled"] is False
        assert body["show_nav_entry"] is False
        assert body["can_bulk_all"] is True

    _login(app, proj_admin)
    with _flag(False):
        assert TestClient(app).get(ACCESS_URL).status_code == 404

    # Flag on: auditor read-only, project admin project-scoped, ordinary user 403
    _login(app, auditor)
    with _flag(True):
        body = TestClient(app).get(ACCESS_URL).json()
        assert body["read_scope"] == "global"
        assert body["write_scope"] == "none"
        assert body["can_write"] is False

    _login(app, proj_admin)
    with _flag(True):
        body = TestClient(app).get(ACCESS_URL).json()
        assert body["read_scope"] == "project"
        assert body["write_scope"] == "project"
        assert body["can_bulk_all"] is False

    _login(app, ordinary)
    with _flag(True):
        assert TestClient(app).get(ACCESS_URL).status_code == 403


def test_list_get_stop_and_revoke_sessions(app, engine, patch_access_db, services):
    _wire_services(app, services)
    global_admin = _seed_user(engine, "u-admin", is_admin=True)
    _login(app, global_admin)

    started = asyncio.run(
        services["session_service"].start(
            User(id="u-admin", username="u-admin"),
            StartRequest("fix the build", {}, template="tpl-a", project="proj-a"),
        )
    )
    sid = started.id

    with _flag(True):
        client = TestClient(app)
        listed = client.get(BASE, params={"status": ["starting"], "page": 0, "per_page": 20})
        assert listed.status_code == 200
        data = listed.json()
        assert data["total"] == 1
        assert [item["id"] for item in data["items"]] == [sid]
        assert data["items"][0]["status"] == "starting"
        assert "task" not in data["items"][0]

        # Invalid status filter -> 422
        assert client.get(BASE, params={"status": ["not_a_real_status"]}).status_code == 422

        got = client.get(f"{BASE}/{sid}")
        assert got.status_code == 200
        assert got.json()["id"] == sid

        # Unknown session -> generic 404
        missing = client.get(f"{BASE}/{SID}")
        assert missing.status_code == 404
        assert missing.json()["error"]["message"] == "Session not found"

        # Stop with reason
        stopped = client.post(f"{BASE}/{sid}/stop", json={"reason": "ticket 42 cleanup"})
        assert stopped.status_code == 200
        assert stopped.json()["action"] == "stop"
        assert stopped.json()["outcome"] == "completed"
        assert stopped.json()["shutdown_confirmed"] is True

        # Start another and revoke
        started2 = asyncio.run(
            services["session_service"].start(
                User(id="u-admin", username="u-admin"),
                StartRequest("second task", {}, template="tpl-a", project="proj-a"),
            )
        )
        revoked = client.post(f"{BASE}/{started2.id}/revoke", json={"reason": "leaked token"})
        assert revoked.status_code == 200
        assert revoked.json()["action"] == "revoke"
        assert revoked.json()["outcome"] == "completed"
        assert revoked.json()["session"]["revoked"] is True


def test_stop_503_returns_fixed_provider_unavailable_code(app, engine, patch_access_db, services):
    _wire_services(app, services)
    global_admin = _seed_user(engine, "u-admin", is_admin=True)
    _login(app, global_admin)

    failing_actions = AsyncMock(spec=AdminSessionActions)
    failing_actions.stop.side_effect = CodeMinionsUnavailable("internal secret provider details")
    app.dependency_overrides[admin_actions_service] = lambda: failing_actions

    with _flag(True):
        resp = TestClient(app).post(f"{BASE}/{SID}/stop")
    assert resp.status_code == 503
    assert resp.json()["error"]["details"] == {"code": "provider_unavailable"}
    assert "internal secret provider details" not in resp.text


# --- Bulk preview (with excluded_session_ids), execute, status, retry -----------------------------------------------


def test_bulk_filtered_excludes_excluded_session_ids_and_executes(app, engine, patch_access_db, services):
    _wire_services(app, services)
    global_admin = _seed_user(engine, "u-admin", is_admin=True)
    _login(app, global_admin)

    s1 = asyncio.run(
        services["session_service"].start(
            User(id="u-admin", username="u-admin"),
            StartRequest("t1", {}, template="tpl-a", project="proj-a"),
        )
    )
    s2 = asyncio.run(
        services["session_service"].start(
            User(id="u-admin", username="u-admin"),
            StartRequest("t2", {}, template="tpl-a", project="proj-a"),
        )
    )

    with _flag(True):
        client = TestClient(app)

        # Validation: selected without session_ids -> 422
        assert client.post(f"{BASE}/bulk/preview", json={"action": "stop", "scope": "selected"}).status_code == 422

        # Validation: excluded_session_ids on non-filtered scope -> 422
        assert (
            client.post(
                f"{BASE}/bulk/preview",
                json={"action": "stop", "scope": "all", "excluded_session_ids": [s2.id]},
            ).status_code
            == 422
        )
        assert (
            client.post(
                f"{BASE}/bulk/preview",
                json={
                    "action": "stop",
                    "scope": "selected",
                    "session_ids": [s1.id],
                    "excluded_session_ids": [s2.id],
                },
            ).status_code
            == 422
        )

        # Filtered preview excluding s2
        prev = client.post(
            f"{BASE}/bulk/preview",
            json={
                "action": "stop",
                "scope": "filtered",
                "filters": {"project": "proj-a"},
                "excluded_session_ids": [s2.id],
            },
        )
        assert prev.status_code == 200
        prev_body = prev.json()
        assert prev_body["eligible_count"] == 1
        assert prev_body["ineligible_count"] == 0
        op_id = prev_body["operation_id"]

        # Execute
        exec_resp = client.post(f"{BASE}/bulk/execute", json={"operation_id": op_id, "reason": "batch cleanup"})
        assert exec_resp.status_code == 200
        exec_body = exec_resp.json()
        assert exec_body["counts"]["completed"] == 1
        assert [r["session_id"] for r in exec_body["results"]] == [s1.id]

        # Duplicate execute -> 409
        assert client.post(f"{BASE}/bulk/execute", json={"operation_id": op_id}).status_code == 409

        # Status route (ensure /bulk/{operation_id} is not shadowed by /{session_id})
        status_resp = client.get(f"{BASE}/bulk/{op_id}")
        assert status_resp.status_code == 200
        assert status_resp.json()["operation_id"] == op_id

        # Retry route
        retry_resp = client.post(f"{BASE}/bulk/{op_id}/retry", json={"reason": "retry"})
        assert retry_resp.status_code == 200
        assert retry_resp.json()["operation_id"] == op_id

        # s2 was excluded so it is still running (starting)
        assert services["repo"].get(s2.id).state == SessionState.STARTING


def test_bulk_all_forbidden_for_project_admin(app, engine, patch_access_db, services):
    _wire_services(app, services)
    proj_admin = _seed_user(engine, "u-proj", admin_projects=["proj-a"])
    _login(app, proj_admin)

    with _flag(True):
        resp = TestClient(app).post(f"{BASE}/bulk/preview", json={"action": "stop", "scope": "all"})
    assert resp.status_code == 403


# --- Existing events & approvals happy paths on isolated router -----------------------------------------------------


def test_events_and_approvals_happy_paths_for_global_admin(app, engine, patch_access_db, services):
    _wire_services(app, services)
    global_admin = _seed_user(engine, "u-global", is_admin=True)
    _login(app, global_admin)

    repo = services["repo"]
    sid = repo.insert_session(user_id="u-global", task="t", configuration={}, actor_name=f"cm-{uuid4().hex[:8]}").id
    approval_id = (
        services["approval_service"].request(sid, "authz", "/push", ApprovalKind.GIT_PUSH, scope={"ref": "main"}).id
    )
    ev_sid = repo.insert_session(user_id="u-global", task="t2", configuration={}, actor_name=f"cm-{uuid4().hex[:8]}").id
    with Session(engine) as db:
        db.add(
            CodeMinionsSessionEvent(
                session_id=ev_sid,
                origin="host",
                generation=1,
                seq=1,
                ordinal=1_000_001,
                time="2026-01-01T00:00:00Z",
                kind="agent.message",
                source="host",
                payload={},
            )
        )
        db.add(
            CodeMinionsSessionEvent(
                session_id=ev_sid,
                origin="host",
                generation=1,
                seq=2,
                ordinal=1_000_002,
                time="2026-01-01T00:00:01Z",
                kind="agent.message",
                source="host",
                payload={},
            )
        )
        db.commit()

    with _legacy_flag(True):
        client = TestClient(app)
        approvals = client.get(f"{BASE}/{sid}/approvals")
        assert approvals.status_code == 200
        assert approvals.json()[0]["id"] == approval_id
        assert approvals.json()[0]["state"] == ApprovalState.PENDING

        record(services["approval_service"], sid, approval_id, "deny", "u-global")
        assert client.get(f"{BASE}/{sid}/approvals").json() == []

        page = client.get(f"{BASE}/{ev_sid}/events", params={"limit": 1}).json()
        assert [(row["origin"], row["seq"]) for row in page["events"]] == [("host", 1)]
        decoded = json.loads(base64.urlsafe_b64decode(page["next"] + "=" * (-len(page["next"]) % 4)))
        assert decoded == [1_000_001]


def test_wiring_helpers_build_expected_services():
    rt = FakeRuntime(FakePort())
    service = session_service(rt)
    assert isinstance(service, CodeMinionsSessionService)
    assert isinstance(service._host, OutboxHostChannel)
    built_approval = approval_service(rt)
    assert isinstance(built_approval, ApprovalService)
    assert isinstance(built_approval._hook, ApprovalNotices)
    assert isinstance(wiring.approval_service(), ApprovalService)


# --- Restored behavioral router tests (CR-031) ----------------------------------------------------------------------


def test_events_cursor_422_limit_capping_and_generation_paging(app, engine, patch_access_db, services):
    _wire_services(app, services)
    global_admin = _seed_user(engine, "u-ev-admin", is_admin=True)
    _login(app, global_admin)

    repo = services["repo"]
    ev_sid = repo.insert_session(
        user_id="u-ev-admin", task="t", configuration={}, actor_name=f"cm-{uuid4().hex[:8]}"
    ).id
    with Session(engine) as db:
        for gen, seq, ordinal in [(1, 1, 1_000_001), (1, 2, 1_000_002), (2, 1, 2_000_001)]:
            db.add(
                CodeMinionsSessionEvent(
                    session_id=ev_sid,
                    origin="host",
                    generation=gen,
                    seq=seq,
                    ordinal=ordinal,
                    time="2026-01-01T00:00:00Z",
                    kind="agent.message",
                    source="host",
                    payload={},
                )
            )
        db.commit()

    with _legacy_flag(True):
        client = TestClient(app)
        # Invalid cursor -> 422
        assert client.get(f"{BASE}/{ev_sid}/events", params={"cursor": "not-valid-base64!!!"}).status_code == 422

        # Generation paging across cursors
        p1 = client.get(f"{BASE}/{ev_sid}/events", params={"limit": 2}).json()
        assert [(e["generation"], e["seq"]) for e in p1["events"]] == [(1, 1), (1, 2)]
        assert p1["next"] is not None

        p2 = client.get(f"{BASE}/{ev_sid}/events", params={"limit": 2, "cursor": p1["next"]}).json()
        assert [(e["generation"], e["seq"]) for e in p2["events"]] == [(2, 1)]

        # Limit capping (> max limit still succeeds and caps)
        capped = client.get(f"{BASE}/{ev_sid}/events", params={"limit": 9999})
        assert capped.status_code == 200
        assert len(capped.json()["events"]) == 3


def test_stop_reason_over_500_chars_returns_422_and_auditor_gets_403_on_writes(app, engine, patch_access_db, services):
    _wire_services(app, services)
    global_admin = _seed_user(engine, "u-val-admin", is_admin=True)
    auditor = _seed_user(engine, "u-val-aud", is_auditor=True)

    # Unauthenticated -> 401 on sessions/bulk
    async def _unauth():
        raise ExtendedHTTPException(code=401, message="Unauthorized")

    app.dependency_overrides[authenticate] = _unauth
    with _flag(True):
        client = TestClient(app)
        assert client.get(BASE).status_code == 401
        assert client.post(f"{BASE}/{SID}/stop").status_code == 401
        assert client.post(f"{BASE}/bulk/preview", json={"action": "stop", "scope": "all"}).status_code == 401

    # Auditor -> 403 on write & bulk routes
    _login(app, auditor)
    with _flag(True):
        client = TestClient(app)
        assert client.get(BASE).status_code == 200
        assert client.post(f"{BASE}/{SID}/stop").status_code == 403
        assert client.post(f"{BASE}/{SID}/revoke").status_code == 403
        assert client.post(f"{BASE}/bulk/preview", json={"action": "stop", "scope": "all"}).status_code == 403

    # Stop reason > 500 chars -> 422
    _login(app, global_admin)
    with _flag(True):
        assert TestClient(app).post(f"{BASE}/{SID}/stop", json={"reason": "x" * 501}).status_code == 422


def test_http_error_maps_all_session_errors():
    from codemie.service.codeminions.sessions.messages import InvalidCursor, MessageInvalid, MessageTooBig
    from codemie.service.codeminions.sessions.refusals import RetentionOver
    from codemie.service.codeminions.sessions.service import (
        InvalidStartSetup,
        SessionConflict,
        SessionNotFound,
        SessionTooLarge,
        SnapshotNotFound,
    )

    expected = [
        (SessionNotFound("x"), 404),
        (SnapshotNotFound("x"), 404),
        (SessionConflict("x"), 409),
        (RetentionOver("x"), 410),
        (MessageTooBig("x"), 413),
        (SessionTooLarge("x"), 422),
        (InvalidStartSetup("x"), 422),
        (MessageInvalid("x"), 422),
        (InvalidCursor("x"), 422),
        (CodeMinionsUnavailable("x"), 503),
    ]
    for err, code in expected:
        assert routes_module._http_error(err).code == code
