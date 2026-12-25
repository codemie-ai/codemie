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

"""The resume give-up: a ``resuming`` session past ``CODEMINIONS_RESUME_DEADLINE_S``, measured from ``resuming_since``,
deletes its actor and fails ``sandbox_failed``; a failed delete leaves it ``resuming``."""

from __future__ import annotations

from datetime import timedelta
from uuid import UUID

import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel

from codemie.configs import config
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsOutboxMessage,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionState,
    utcnow,
)
from codemie.service.codeminions.sandbox.errors import OutcomeUnknown, ProviderError
from codemie.service.codeminions.sandbox.values import SandboxState
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService
from codemie.service.codeminions.sessions.user_kinds import FailureReason
from tests.codemie.service.codeminions.sessions.conftest import DrainingSnapshotEngine
from tests.codemie.service.codeminions.sessions.test_settle import USER, _clear, _expire, _in_work  # noqa: F401
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.codeminions_approval_rows import DECISION_TABLES

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    *DECISION_TABLES,
]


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
def snapshots(repo, engine, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host, CodeMinionsApprovalRepository(engine=engine))


@pytest.fixture
def service(repo, fake_runtime, fake_host, snapshots):
    return CodeMinionsSessionService(repo, fake_runtime, fake_host, snapshots=snapshots)


def _set(engine, session_id: str, **values) -> None:
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(**values))
        db.commit()


def _since(seconds: int):
    return utcnow() - timedelta(seconds=seconds)


async def _resuming(service, repo, snapshots, engine, fake_port, fake_host) -> tuple[str, str]:
    """A ``resuming`` session whose step clock has expired but whose resume deadline has not (yet)."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    await snapshots.checkpoint_done(actor)
    session = repo.get(session_id)
    assert repo.transition(session.id, session.version, [SessionState.SUSPENDED], SessionState.RESUMING)
    assert repo.get(session_id).resuming_since is not None
    _expire(engine, session_id)
    _clear(fake_port, fake_host)
    return session_id, actor


def _past_deadline(engine, session_id: str) -> None:
    _set(engine, session_id, resuming_since=_since(config.CODEMINIONS_RESUME_DEADLINE_S + 60))


async def test_settle_resume_giveup_fails_a_stuck_unknown_resume(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _resuming(service, repo, snapshots, engine, fake_port, fake_host)
    fake_port.fail("resume", OutcomeUnknown("resume"), always=True)
    _past_deadline(engine, session_id)

    assert await snapshots.settle(session_id) is True

    stored = repo.get(session_id)
    assert stored.state == SessionState.FAILED
    assert stored.failure_reason == FailureReason.SANDBOX_FAILED.value
    assert actor not in fake_port.actors
    assert fake_port.count("resume") == 0  # given up before another resume attempt
    assert repo.open_binding(session_id) is None


async def test_settle_resume_giveup_failed_delete_stays_resuming(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _resuming(service, repo, snapshots, engine, fake_port, fake_host)
    fake_port.fail("delete", ProviderError("boom"), always=True)
    _past_deadline(engine, session_id)

    await snapshots.settle(session_id)

    stored = repo.get(session_id)
    assert stored.state == SessionState.RESUMING
    assert stored.failure_reason is None
    assert actor in fake_port.actors
    assert repo.open_binding(session_id) is not None


async def test_settle_resume_giveup_take_over_retries_do_not_extend_the_deadline(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _resuming(service, repo, snapshots, engine, fake_port, fake_host)
    stamped = repo.get(session_id).resuming_since
    fake_port.set_actor_status(actor, SandboxState.UNKNOWN, "Resuming")  # transitional: left for a later settle
    assert await snapshots.settle(session_id) is True  # take_over re-stamps state_since, never resuming_since
    assert repo.get(session_id).resuming_since == stamped

    _past_deadline(engine, session_id)
    _expire(engine, session_id)  # state_since is old again; only resuming_since decides
    fake_port.set_actor_status(actor, SandboxState.SUSPENDED)
    fake_port.fail("delete", ProviderError("boom"))  # one failed delete: still resuming, clocks re-stamped
    await snapshots.settle(session_id)
    assert repo.get(session_id).state == SessionState.RESUMING
    assert repo.get(session_id).resuming_since < _since(config.CODEMINIONS_RESUME_DEADLINE_S)

    _expire(engine, session_id)
    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.FAILED
    assert actor not in fake_port.actors


async def test_settle_resume_before_the_deadline_still_resumes(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _resuming(service, repo, snapshots, engine, fake_port, fake_host)

    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.WORK
    assert fake_port.count("delete") == 0


async def test_settle_resume_legacy_row_without_resuming_since_does_not_crash(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _resuming(service, repo, snapshots, engine, fake_port, fake_host)
    _set(engine, session_id, resuming_since=None)

    await snapshots.settle(session_id)  # falls back to state_since: young enough, so it resumes as before

    assert repo.get(session_id).state == SessionState.WORK

    session_id, actor = await _resuming(service, repo, snapshots, engine, fake_port, fake_host)
    _set(engine, session_id, resuming_since=None, state_since=_since(config.CODEMINIONS_RESUME_DEADLINE_S + 60))
    await snapshots.settle(session_id)
    assert repo.get(session_id).state == SessionState.FAILED


async def test_settle_gives_up_a_revoked_resuming_session_at_once(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _resuming(service, repo, snapshots, engine, fake_port, fake_host)
    _set(engine, session_id, state_since=utcnow(), resuming_since=utcnow())  # no deadline has passed
    assert repo.revoke(session_id)

    assert await snapshots.settle(session_id) is True

    stored = repo.get(session_id)
    assert stored.state == SessionState.FAILED
    assert stored.failure_reason == FailureReason.SANDBOX_FAILED.value
    assert actor not in fake_port.actors
    assert fake_port.count("resume") == 0
    assert repo.open_binding(session_id) is None
    assert ("hello", UUID(session_id)) not in fake_host.calls


async def test_settle_of_a_revoked_resuming_session_with_a_failed_delete_stays_resuming(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _resuming(service, repo, snapshots, engine, fake_port, fake_host)
    assert repo.revoke(session_id)
    fake_port.fail("delete", ProviderError("boom"), always=True)

    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.RESUMING  # the next pass gives up again
    assert actor in fake_port.actors
    assert ("hello", UUID(session_id)) not in fake_host.calls


async def test_settle_of_a_fresh_resuming_session_not_revoked_is_left_alone(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _resuming(service, repo, snapshots, engine, fake_port, fake_host)
    _set(engine, session_id, state_since=utcnow(), resuming_since=utcnow())

    assert await snapshots.settle(session_id) is False

    assert repo.get(session_id).state == SessionState.RESUMING
    assert fake_port.count("delete") == 0


async def test_settle_resuming_of_a_session_revoked_before_its_write_never_returns_to_work(
    service, repo, snapshots, engine, fake_port, fake_host, monkeypatch
):
    """AC8: a revoke between ``_settle_resuming``'s read and its guarded ``resuming -> work`` makes the write lose."""
    session_id, actor = await _resuming(service, repo, snapshots, engine, fake_port, fake_host)
    resume_actor = snapshots.resume_actor

    async def revoked_during_the_resume(sid, actor_name):
        outcome = await resume_actor(sid, actor_name)
        assert repo.revoke(sid)
        return outcome

    monkeypatch.setattr(snapshots, "resume_actor", revoked_during_the_resume)

    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.RESUMING
    assert ("hello", UUID(session_id)) not in fake_host.calls
