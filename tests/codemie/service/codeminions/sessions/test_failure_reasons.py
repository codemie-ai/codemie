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

"""Every write into ``failed`` stores its ``FailureReason`` in the same guarded write, and the ``failed`` status event
carries it (spec: failure reasons)."""

from __future__ import annotations

import pytest
from sqlmodel import Session, SQLModel

from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.channel.hello import HelloRunner
from codemie.service.codeminions.sandbox.errors import ProviderError
from codemie.service.codeminions.sessions.events import make_status_recorder
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, SessionConflict, StartRequest
from codemie.service.codeminions.sessions.settle import settle_transition
from codemie.service.codeminions.sessions.user_kinds import FailureReason
from tests.codemie.service.codeminions.sessions.conftest import DrainingSnapshotEngine
from tests.codemie.service.codeminions.sessions.test_status_emission import statuses
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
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
    return CodeMinionsSessionRepository(
        engine=engine, recorder=make_status_recorder(CodeMinionsEventRepository(engine=engine))
    )


@pytest.fixture
def service(repo, fake_runtime, fake_host):
    return CodeMinionsSessionService(repo, fake_runtime, fake_host)


@pytest.fixture
def snapshots(repo, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host)


def _assert_failed_with(engine, repo, session_id: str, reason: FailureReason) -> None:
    stored = repo.get(session_id)
    assert stored.state == SessionState.FAILED
    assert stored.failure_reason == reason.value
    assert stored.stop_reason is None
    failed = [event for event in statuses(engine, session_id) if event["status"] == "failed"]
    assert len(failed) == 1
    assert failed[0]["reason"] == reason.value


async def _in_work(service, repo, snapshots, fake_port, fake_host) -> tuple[str, str]:
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    assert repo.get(view.id).state == SessionState.WORK
    repo.set_row_state(repo.latest_snapshot(view.id, reason=SnapshotReason.PHASE_SWITCH).id, SnapshotRowState.READY)
    return view.id, view.actor_name


async def _suspended(service, repo, snapshots, fake_port, fake_host) -> tuple[str, str]:
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    await snapshots.checkpoint_done(actor)
    assert repo.get(session_id).state == SessionState.SUSPENDED
    return session_id, actor


def _ready_newer_row(engine, session_id: str) -> None:
    with Session(engine) as db:
        db.add(
            CodeMinionsSessionSnapshot(
                session_id=session_id,
                tag_name="cm-ready-newer",
                reason=SnapshotReason.PHASE_SWITCH,
                state=SnapshotRowState.READY,
                template_name="tpl-a",
            )
        )
        db.commit()


async def test_failed_create_stores_sandbox_failed(service, repo, engine, fake_port):
    fake_port.fail("create", ProviderError("boom"))

    view = await service.start(USER, StartRequest("task", {}))

    _assert_failed_with(engine, repo, view.id, FailureReason.SANDBOX_FAILED)


async def test_failed_setup_stores_setup_failed(service, repo, engine, snapshots):
    view = await service.start(USER, StartRequest("task", {}))

    await snapshots.setup_done(view.actor_name, ok=False, result="boom")

    _assert_failed_with(engine, repo, view.id, FailureReason.SETUP_FAILED)


async def test_refused_resume_stores_sandbox_failed(service, repo, engine, snapshots, fake_port, fake_host):
    session_id, _ = await _suspended(service, repo, snapshots, fake_port, fake_host)
    fake_port.fail("resume", ProviderError("boom"))

    await service.resume(session_id)

    _assert_failed_with(engine, repo, session_id, FailureReason.SANDBOX_FAILED)


async def test_restore_without_source_stores_unrecoverable(service, repo, engine, snapshots, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row = repo.newest_restorable(session_id)
    repo.set_row_state(row.id, SnapshotRowState.FAILED)
    del fake_port.actors[actor]

    with pytest.raises(SessionConflict):
        await service.restore(session_id)

    _assert_failed_with(engine, repo, session_id, FailureReason.UNRECOVERABLE)


async def test_lost_actor_without_ready_row_stores_unrecoverable(
    service, repo, engine, snapshots, fake_port, fake_host
):
    session_id, actor = await _suspended(service, repo, snapshots, fake_port, fake_host)
    repo.set_row_state(repo.newest_restorable(session_id).id, SnapshotRowState.FAILED)
    del fake_port.actors[actor]

    await service.resume(session_id)

    _assert_failed_with(engine, repo, session_id, FailureReason.UNRECOVERABLE)


async def test_failed_replace_stores_sandbox_failed(service, repo, engine, snapshots, fake_port, fake_host):
    session_id, actor = await _suspended(service, repo, snapshots, fake_port, fake_host)
    _ready_newer_row(engine, session_id)
    del fake_port.actors[actor]
    fake_port.fail("create", ProviderError("boom"))

    await service.resume(session_id)

    _assert_failed_with(engine, repo, session_id, FailureReason.SANDBOX_FAILED)


async def test_failed_hello_stores_agent_failed(service, repo, engine, snapshots, fake_port, fake_host):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    runner = HelloRunner(None, None, repo, CodeMinionsEventRepository(engine=engine), engine=engine)

    runner._fail_sync(session_id)

    _assert_failed_with(engine, repo, session_id, FailureReason.AGENT_FAILED)


async def test_settle_transition_stores_the_given_reason(service, repo, engine, snapshots, fake_port, fake_host):
    session_id, _ = await _suspended(service, repo, snapshots, fake_port, fake_host)
    assert repo.transition(session_id, repo.get(session_id).version, [SessionState.SUSPENDED], SessionState.RESUMING)

    assert settle_transition(
        repo, session_id, SessionState.RESUMING, SessionState.FAILED, failure_reason=FailureReason.SANDBOX_FAILED
    )

    _assert_failed_with(engine, repo, session_id, FailureReason.SANDBOX_FAILED)
