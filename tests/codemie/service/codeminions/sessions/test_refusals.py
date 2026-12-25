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

"""Typed refusals, the stop reason and the continue 410 of the CodeMinions session service (S1-3 task 2)."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel

from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionState,
    utcnow,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.approvals import ApprovalConflict
from codemie.service.codeminions.sessions.errors import CodeMinionsSessionError, CodeMinionsUnavailable, SessionConflict
from codemie.service.codeminions.sessions.refusals import (
    AdmissionBusy,
    Busy,
    ChatHasSession,
    Failed,
    MemberConcurrency,
    MemberQuota,
    NotStopped,
    ProjectConcurrency,
    ProjectNotEnabled,
    ProjectQuota,
    QuestionClosed,
    RetentionOver,
    SessionRevoked,
    Stopped,
    TooManySessions,
    refusal,
)
from codemie.service.codeminions_chat.http_errors import http_error
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
from tests.codemie.service.codeminions.sessions.conftest import DrainingSnapshotEngine
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOutboxMessage.__table__,
]
USER = User(id="u-1", username="user")
FUTURE = utcnow() + timedelta(days=1)
PAST = utcnow() - timedelta(seconds=1)
CLAIMED = SimpleNamespace(claimed_at=utcnow())
UNCLAIMED = SimpleNamespace(claimed_at=None)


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
def service(repo, fake_runtime, fake_host):
    return CodeMinionsSessionService(repo, fake_runtime, fake_host)


@pytest.fixture
def snapshots(repo, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host)


def _session(state: SessionState, *, step_kind=None, continue_until=None) -> CodeMinionsSession:
    return CodeMinionsSession(
        size="standard",
        id="s-1",
        user_id="u",
        task="t",
        configuration={},
        state=state,
        step_kind=step_kind,
        continue_until=continue_until,
    )


@pytest.mark.parametrize(
    ("state", "extra", "binding", "operation", "expected"),
    [
        (SessionState.WORK, {"step_kind": "checkpoint"}, CLAIMED, "message", Busy),
        (SessionState.SUSPENDING, {}, CLAIMED, "stop", Busy),
        (SessionState.RESUMING, {}, CLAIMED, "message", Busy),
        (SessionState.STOPPING, {}, CLAIMED, "continue", NotStopped),
        (SessionState.SUSPENDING, {}, CLAIMED, "continue", NotStopped),
        (SessionState.RESUMING, {}, CLAIMED, "continue", NotStopped),
        (SessionState.WORK, {"step_kind": "checkpoint"}, CLAIMED, "continue", NotStopped),
        (SessionState.STARTING, {}, UNCLAIMED, "message", Busy),
        (SessionState.STARTING, {}, None, "message", Busy),
        (SessionState.STARTING, {}, UNCLAIMED, "stop", None),
        (SessionState.STARTING, {}, CLAIMED, "message", None),
        (SessionState.WORK, {}, CLAIMED, "message", None),
        (SessionState.SUSPENDED, {}, CLAIMED, "stop", None),
        (SessionState.STOPPED, {}, None, "message", Stopped),
        (SessionState.FAILED, {}, None, "message", Failed),
        (SessionState.FAILED, {}, None, "continue", NotStopped),
        (SessionState.WORK, {}, None, "continue", NotStopped),
        (SessionState.SUSPENDED, {}, None, "continue", NotStopped),
        (SessionState.STARTING, {}, None, "continue", NotStopped),
        (SessionState.STOPPED, {"continue_until": FUTURE}, None, "continue", None),
        (SessionState.STOPPED, {"continue_until": PAST}, None, "continue", RetentionOver),
        (SessionState.STOPPED, {"continue_until": None}, None, "continue", RetentionOver),
    ],
)
async def test_refusal_by_state(state, extra, binding, operation, expected):
    result = refusal(_session(state, **extra), binding, operation)

    if expected is None:
        assert result is None
    else:
        assert type(result) is expected


def test_typed_errors_carry_their_reason_and_base():
    reasons = {
        Busy: "busy",
        Stopped: "stopped",
        Failed: "failed",
        NotStopped: "not_stopped",
        QuestionClosed: "question_closed",
        ChatHasSession: "chat_has_session",
        RetentionOver: "retention_over",
        TooManySessions: "user_session_ceiling",
        ProjectConcurrency: "project_concurrency_limit",
        MemberConcurrency: "member_concurrency_limit",
        ProjectQuota: "project_monthly_quota",
        MemberQuota: "member_monthly_quota",
        AdmissionBusy: "admission_busy",
        ProjectNotEnabled: "project_not_enabled",
        CodeMinionsUnavailable: "unavailable",
        ApprovalConflict: "approval_closed",
    }
    assert {cls: cls.reason for cls in reasons} == reasons
    for cls in (Busy, Stopped, Failed, NotStopped, QuestionClosed, ChatHasSession):
        assert issubclass(cls, SessionConflict)
    assert not issubclass(RetentionOver, SessionConflict)
    for cls in (ProjectConcurrency, MemberConcurrency, ProjectQuota, MemberQuota, AdmissionBusy):
        assert issubclass(cls, CodeMinionsSessionError) and not issubclass(cls, SessionConflict)
    assert not issubclass(ProjectConcurrency, TooManySessions)  # the per-user ceiling stays its own refusal


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (ProjectConcurrency, 422),
        (MemberConcurrency, 422),
        (ProjectQuota, 422),
        (MemberQuota, 422),
        (AdmissionBusy, 503),
        (TooManySessions, 422),
    ],
)
def test_admission_refusals_map_to_their_http_status(error, status):
    mapped = http_error(error("limit reached"))
    assert mapped.code == status
    assert mapped.details == {"reason": error.reason}


async def _in_work(service, repo, snapshots) -> str:
    view = await service.start(USER, StartRequest("task", {}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    assert repo.get(view.id).state == SessionState.WORK
    return view.id


@pytest.mark.parametrize("origin", ["work", "suspended", "starting"])
async def test_user_stop_stores_reason(service, repo, snapshots, origin):
    if origin == "starting":
        session_id = (await service.start(USER, StartRequest("task", {}, template="tpl-a"))).id
    else:
        session_id = await _in_work(service, repo, snapshots)
        if origin == "suspended":
            await service.suspend(session_id)
            await snapshots.checkpoint_done(repo.open_binding(session_id).actor_name)
            assert repo.get(session_id).state == SessionState.SUSPENDED

    view = await service.stop(session_id, stop_reason="user")

    assert view.stop_reason == "user"
    assert repo.get(session_id).stop_reason == "user"


async def test_stop_defaults_to_admin_reason(service, repo, snapshots):
    session_id = await _in_work(service, repo, snapshots)

    assert (await service.stop(session_id)).stop_reason == "admin"


async def test_stop_on_failed_raises_failed(service, repo, engine):
    session_id = repo.insert_session(user_id="u", task="t", configuration={}).id
    _set(engine, session_id, state=SessionState.FAILED)

    with pytest.raises(Failed):
        await service.stop(session_id, stop_reason="user")


async def test_continue_past_retention_raises_retention_over(service, repo, engine):
    session_id = repo.insert_session(user_id="u", task="t", configuration={}).id
    _set(engine, session_id, state=SessionState.STOPPED, continue_until=PAST)

    with pytest.raises(RetentionOver):
        await service.continue_session(session_id)


async def test_continue_on_failed_raises_not_stopped(service, repo, engine):
    session_id = repo.insert_session(user_id="u", task="t", configuration={}).id
    _set(engine, session_id, state=SessionState.FAILED)

    with pytest.raises(NotStopped):
        await service.continue_session(session_id)


async def test_continue_on_work_raises_not_stopped(service, repo, snapshots):
    session_id = await _in_work(service, repo, snapshots)

    with pytest.raises(NotStopped):
        await service.continue_session(session_id)


def _set(engine, session_id: str, **fields) -> None:
    with Session(engine) as db:
        stored = db.get(CodeMinionsSession, session_id)
        for name, value in fields.items():
            setattr(stored, name, value)
        db.add(stored)
        db.commit()


@pytest.mark.parametrize("state", [SessionState.WORK, SessionState.STOPPED, SessionState.FAILED])
def test_revoked_session_refuses_message_and_continue_with_session_revoked(state):
    session = _session(state, continue_until=utcnow() + timedelta(days=1))
    session.revoked = True

    for operation in ("message", "continue"):
        assert isinstance(refusal(session, CLAIMED, operation), SessionRevoked)
    assert not isinstance(refusal(session, CLAIMED, "stop"), SessionRevoked)
    assert issubclass(SessionRevoked, SessionConflict) and SessionRevoked.reason == "session_revoked"
