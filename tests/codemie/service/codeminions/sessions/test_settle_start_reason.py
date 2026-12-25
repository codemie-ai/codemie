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

"""The start deadline's failure reason, and a ``work`` session whose agent never said hello (spec C, AC13-AC14)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel

from codemie.configs import config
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
    utcnow,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.sandbox.errors import ProviderError
from codemie.service.codeminions.sessions.events import make_status_recorder
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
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


def _past():
    return utcnow() - timedelta(seconds=config.CODEMINIONS_START_DEADLINE_S + 60)


def _age_session(engine, session_id: str) -> None:
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(state_since=_past()))
        db.commit()


def _age_bindings(engine, session_id: str) -> None:
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsBinding).where(CodeMinionsBinding.session_id == session_id).values(created_at=_past())
        )
        db.commit()


def _assert_failed_with(engine, repo, session_id: str, reason: FailureReason) -> None:
    stored = repo.get(session_id)
    assert stored.state == SessionState.FAILED
    assert stored.failure_reason == reason.value
    failed = [event for event in statuses(engine, session_id) if event["status"] == "failed"]
    assert [event["reason"] for event in failed] == [reason.value]


async def _in_work(service, repo, snapshots) -> tuple[str, str]:
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    assert repo.get(view.id).state == SessionState.WORK
    repo.set_row_state(repo.latest_snapshot(view.id, reason=SnapshotReason.PHASE_SWITCH).id, SnapshotRowState.READY)
    return view.id, view.actor_name


async def _first_start_without_hello(service, repo, snapshots, engine, fake_port) -> tuple[str, str]:
    session_id, actor = await _in_work(service, repo, snapshots)
    _age_session(engine, session_id)
    _age_bindings(engine, session_id)
    fake_port.calls.clear()
    return session_id, actor


# --- starting past the start deadline -------------------------------------------------------------------------------


async def test_expired_starting_without_a_bound_actor_stores_start_timeout(repo, snapshots, engine):
    session = repo.insert_session(user_id=USER.id, task="task", configuration={}, actor_name="cm-never-bound")
    _age_session(engine, session.id)

    assert await snapshots.settle(session.id) is True

    _assert_failed_with(engine, repo, session.id, FailureReason.START_TIMEOUT)


async def test_expired_starting_with_a_bound_actor_and_no_hello_stores_agent_failed(
    service, repo, snapshots, engine, fake_port
):
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    assert repo.binding(view.id).actor_uid is not None
    _age_session(engine, view.id)

    assert await snapshots.settle(view.id) is True

    _assert_failed_with(engine, repo, view.id, FailureReason.AGENT_FAILED)
    assert view.actor_name not in fake_port.actors


# --- work without a hello -------------------------------------------------------------------------------------------


async def test_first_start_without_hello_past_the_deadline_fails_agent_failed(
    service, repo, snapshots, engine, fake_port
):
    session_id, actor = await _first_start_without_hello(service, repo, snapshots, engine, fake_port)
    assert session_id in repo.settle_candidate_ids()

    assert await snapshots.settle(session_id) is True

    _assert_failed_with(engine, repo, session_id, FailureReason.AGENT_FAILED)
    assert actor not in fake_port.actors
    assert repo.open_binding(session_id) is None


async def test_work_with_a_young_unclaimed_binding_is_no_candidate_and_not_failed(
    service, repo, snapshots, engine, fake_port
):
    session_id, actor = await _in_work(service, repo, snapshots)
    _age_session(engine, session_id)  # an old state clock alone never counts: the clock is the binding's creation

    assert session_id not in repo.settle_candidate_ids()
    assert await snapshots.settle(session_id) is False

    assert repo.get(session_id).state == SessionState.WORK
    assert actor in fake_port.actors


async def test_wake_of_a_claimed_binding_is_not_failed(service, repo, snapshots, engine, fake_port):
    session_id, actor = await _in_work(service, repo, snapshots)
    repo.record_hello(repo.open_binding(session_id).id, 1, supports_files=False)
    await service.suspend(session_id)
    await snapshots.checkpoint_done(actor)
    await service.resume(session_id)
    assert repo.get(session_id).state == SessionState.WORK
    _age_session(engine, session_id)
    _age_bindings(engine, session_id)

    assert await snapshots.settle(session_id) is False

    assert repo.get(session_id).state == SessionState.WORK
    assert actor in fake_port.actors


async def test_replace_with_a_slow_hello_is_not_failed(service, repo, snapshots, engine, fake_port):
    session_id, actor = await _in_work(service, repo, snapshots)
    repo.record_hello(repo.open_binding(session_id).id, 1, supports_files=False)
    await service.suspend(session_id)
    await snapshots.checkpoint_done(actor)
    _age_bindings(engine, session_id)  # the old binding is old; the replace opens a new one
    del fake_port.actors[actor]
    await service.resume(session_id)
    assert repo.get(session_id).state == SessionState.WORK
    replaced = repo.open_binding(session_id)
    assert replaced.actor_name != actor and replaced.claimed_at is None
    _age_session(engine, session_id)

    assert session_id not in repo.settle_candidate_ids()
    assert await snapshots.settle(session_id) is False

    assert repo.get(session_id).state == SessionState.WORK
    assert replaced.actor_name in fake_port.actors


async def test_hello_landing_before_the_reread_leaves_the_actor_and_work(service, repo, snapshots, engine, fake_port):
    session_id, actor = await _first_start_without_hello(service, repo, snapshots, engine, fake_port)
    original = repo.open_binding
    calls = []

    def open_binding(sid):
        binding = original(sid)
        if not calls:
            repo.record_hello(binding.id, 1, supports_files=False)  # the hello lands right after the candidate read
        calls.append(sid)
        return binding

    repo.open_binding = open_binding

    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.WORK
    assert actor in fake_port.actors
    assert fake_port.count("delete") == 0


async def test_hello_landing_after_the_delete_loses_the_guarded_write(service, repo, snapshots, engine, fake_port):
    """The residual window: the actor is gone, but the guarded write re-checks ``claimed_at`` and loses."""
    session_id, actor = await _first_start_without_hello(service, repo, snapshots, engine, fake_port)
    binding_id = repo.open_binding(session_id).id
    original = fake_port.delete

    async def delete(name, uid=None):
        repo.record_hello(binding_id, 1, supports_files=False)
        await original(name, uid=uid)

    fake_port.delete = delete

    assert await snapshots.settle(session_id) is False

    assert repo.get(session_id).state == SessionState.WORK
    assert repo.open_binding(session_id).id == binding_id
    assert not [event for event in statuses(engine, session_id) if event["status"] == "failed"]


async def test_failed_delete_does_not_rewrite_the_session_row_per_pass(service, repo, snapshots, engine, fake_port):
    session_id, actor = await _first_start_without_hello(service, repo, snapshots, engine, fake_port)
    fake_port.fail("delete", ProviderError("boom"), always=True)
    before = repo.get(session_id)

    for _ in range(3):
        assert await snapshots.settle(session_id) is False

    after = repo.get(session_id)
    assert after.state == SessionState.WORK
    assert (after.version, after.updated_at, after.state_since) == (
        before.version,
        before.updated_at,
        before.state_since,
    )
    assert fake_port.count("delete") == 3
    assert actor in fake_port.actors
    assert repo.open_binding(session_id) is not None
