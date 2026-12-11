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

"""AR-1: an accepted stop and a revoke close the session's still-pending approvals; a failure never fails them."""

from __future__ import annotations

import pytest
from sqlmodel import Session, SQLModel, select

from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    ApprovalKind,
    ApprovalState,
    CodeMinionsBinding,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionState,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions import approvals as approvals_module
from codemie.service.codeminions.sessions import service as service_module
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
from tests.codemie.service.codeminions.sessions.conftest import DrainingSnapshotEngine
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from codemie.rest_api.models.conversation_decision import ConversationDecision
from tests.codemie.codeminions_approval_rows import DECISION_TABLES, approval_row

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    *DECISION_TABLES,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
]
USER = User(id="admin-1", username="admin")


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
def service(repo, engine, fake_runtime, fake_host):
    closer = approvals_module.ApprovalService(CodeMinionsApprovalRepository(engine=engine), repo)
    return CodeMinionsSessionService(repo, fake_runtime, fake_host, close_pending=closer.close_pending)


@pytest.fixture
def snapshots(repo, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host)


def _pending(engine, session_id: str, digest: str) -> str:
    row = approval_row(
        session_id=session_id,
        caller="gw",
        route=None,
        kind=ApprovalKind.GIT_PUSH,
        scope={"d": digest},
        scope_hash=digest,
    )
    return CodeMinionsApprovalRepository(engine=engine).decisions.request([row])[0].id


def _states(engine, session_id: str) -> dict[str, tuple[str, str | None]]:
    with Session(engine) as db:
        rows = db.exec(select(ConversationDecision).where(ConversationDecision.session_id == session_id)).all()
        return {row.id: (row.state, row.decided_by) for row in rows}


async def _in_work(service, repo, snapshots) -> str:
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    assert repo.get(view.id).state == SessionState.WORK
    return view.id


async def test_revoke_closes_pending_approvals_and_a_repeat_is_safe(service, repo, engine):
    session = repo.insert_session(user_id="u", task="t", configuration={})
    first, second = _pending(engine, session.id, "h1"), _pending(engine, session.id, "h2")

    await service.revoke(session.id)
    again = await service.revoke(session.id)

    assert again.revoked is True
    assert _states(engine, session.id) == {
        first: (ApprovalState.CANCELLED, "session-revoked"),
        second: (ApprovalState.CANCELLED, "session-revoked"),
    }


async def test_accepted_stop_closes_pending_approvals(service, repo, snapshots, engine):
    session_id = await _in_work(service, repo, snapshots)
    approval_id = _pending(engine, session_id, "h1")

    await service.stop(session_id)

    assert _states(engine, session_id) == {approval_id: (ApprovalState.CANCELLED, "session-stopped")}


async def test_repeated_close_is_safe(service, repo, engine):
    session = repo.insert_session(user_id="u", task="t", configuration={})
    _pending(engine, session.id, "h1")
    closer = approvals_module.ApprovalService(CodeMinionsApprovalRepository(engine=engine), repo)

    await service.revoke(session.id)

    assert await closer.close_pending(session.id, "revoked") == 0


async def test_a_failing_close_never_fails_revoke_and_logs_the_type_only(
    repo, engine, fake_runtime, fake_host, monkeypatch
):
    session = repo.insert_session(user_id="u", task="t", configuration={})
    approval_id = _pending(engine, session.id, "h1")
    secret_text = "detail-" + "x" * 8
    warnings: list[str] = []

    async def broken(session_id, reason):
        raise RuntimeError(secret_text)

    service = CodeMinionsSessionService(repo, fake_runtime, fake_host, close_pending=broken)
    monkeypatch.setattr(service_module.logger, "warning", warnings.append)

    view = await service.revoke(session.id)

    assert view.revoked is True
    assert _states(engine, session.id) == {approval_id: (ApprovalState.PENDING, None)}
    (line,) = [w for w in warnings if "approvals" in w]
    assert "RuntimeError" in line and secret_text not in line


async def test_without_a_close_hook_revoke_leaves_approvals_to_the_read_side(repo, engine, fake_runtime, fake_host):
    """AR-19: the hook is injected; the default is a no-op (the approvals' read side closes them when touched)."""
    session = repo.insert_session(user_id="u", task="t", configuration={})
    approval_id = _pending(engine, session.id, "h1")

    await CodeMinionsSessionService(repo, fake_runtime, fake_host).revoke(session.id)

    assert _states(engine, session.id) == {approval_id: (ApprovalState.PENDING, None)}


async def test_the_wiring_injects_the_approval_close_hook(repo, engine, fake_runtime):
    from unittest.mock import MagicMock

    from codemie.service.codeminions.wiring import CodeMinionsWiring

    session = repo.insert_session(user_id="u", task="t", configuration={})
    approval_id = _pending(engine, session.id, "h1")
    wiring = CodeMinionsWiring(fake_runtime, MagicMock(), MagicMock(), engine=engine)

    await wiring.session_service().revoke(session.id)

    assert _states(engine, session.id) == {approval_id: (ApprovalState.CANCELLED, "session-revoked")}


def test_the_session_service_imports_no_approvals_module():
    """AR-19: no lazy import breaks a sessions-approvals cycle."""
    import inspect

    source = inspect.getsource(service_module)
    assert "codeminions.approvals" not in source and "codeminions_approval_repository" not in source
