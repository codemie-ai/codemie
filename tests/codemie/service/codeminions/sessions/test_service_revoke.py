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

"""CodeMinions admin revoke: a flag write that never bumps the version (spec section 3), and the revoke stop: a hard
stop with no snapshot for any admitted state of a revoked session."""

from __future__ import annotations

import asyncio
from uuid import UUID

import pytest
from codemie.service.codeminions.sessions.wake_policy import cleanup_only_scope
from sqlmodel import Session, SQLModel

from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_session_repository import BindActor, CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsOutboxMessage,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionState,
)
from codemie.service.codeminions.sessions.refusals import Failed
from codemie.service.codeminions.sessions.service import (
    STOP_REASON_REVOKED,
    CodeMinionsSessionService,
    SessionNotFound,
    StartRequest,
)
from codemie.service.codeminions.sessions.user_kinds import FailureReason
from tests.codemie.service.codeminions.sessions.conftest import DrainingSnapshotEngine
from tests.codemie.service.codeminions.sessions.test_settle import USER, _clear, _in_work
from tests.codemie.service.codeminions.loop_guard import watch_loop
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


def _set_state(engine, session_id: str, state: str) -> None:
    with Session(engine) as db:
        stored = db.get(CodeMinionsSession, session_id)
        stored.state = state
        db.add(stored)
        db.commit()


async def test_revoke_sets_flag_and_timestamp_without_bumping_version(service, repo):
    session = repo.insert_session(user_id="u", task="t", configuration={})

    with watch_loop():
        view = await service.revoke(session.id)

    assert view.revoked is True
    assert view.revoked_at is not None
    assert view.version == session.version
    assert repo.get(session.id).version == session.version


async def test_repeat_revoke_writes_nothing_and_keeps_revoked_at(service, repo):
    session = repo.insert_session(user_id="u", task="t", configuration={})
    first = await service.revoke(session.id)

    again = await service.revoke(session.id)

    assert again.revoked_at == first.revoked_at
    assert repo.revoke(session.id) is False


@pytest.mark.parametrize("state", [SessionState.STOPPED, SessionState.FAILED])
async def test_revoke_works_in_ended_states(service, repo, engine, state):
    session = repo.insert_session(user_id="u", task="t", configuration={})
    _set_state(engine, session.id, state)

    view = await service.revoke(session.id)

    assert view.revoked is True
    assert view.state == state


async def test_unknown_id_is_not_found(service):
    with pytest.raises(SessionNotFound):
        await service.revoke("00000000-0000-0000-0000-000000000000")


async def test_a_session_revoked_between_insert_and_bind_ends_after_the_revoke_stop(service, repo):
    session = repo.insert_session(user_id="u", task="t", configuration={}, actor_name="actor-1")
    binding = repo.binding(session.id)

    await service.revoke(session.id)
    bound = repo.bind_actor(
        session.id,
        BindActor(
            version=session.version,
            expected_state=SessionState.STARTING,
            binding_id=binding.id,
            actor_uid="uid-1",
            template=None,
        ),
    )
    assert bound is True

    await service.stop(session.id, STOP_REASON_REVOKED)

    stored = repo.get(session.id)
    assert stored.state == SessionState.STOPPED
    assert stored.stop_reason == STOP_REASON_REVOKED
    assert stored.revoked is True


# --- the revoke stop -------------------------------------------------------------------------------------------------


async def _revoked_in(state: str, service, repo, snapshots, engine, fake_port, fake_host) -> tuple[str, str]:
    """A revoked session in ``state`` with a live actor: ``starting`` straight after the start, ``work`` after setup,
    ``suspended`` written over a ``work`` session so it has no suspend snapshot row."""
    if state == SessionState.STARTING:
        view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
        session_id, actor = view.id, view.actor_name
    else:
        session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
        if state == SessionState.SUSPENDED:
            _set_state(engine, session_id, SessionState.SUSPENDED)
    assert repo.revoke(session_id)
    _clear(fake_port, fake_host)
    return session_id, actor


def _snapshot_rows(engine, session_id: str) -> int:
    with Session(engine) as db:
        rows = db.query(CodeMinionsSessionSnapshot).filter(CodeMinionsSessionSnapshot.session_id == session_id)
        return rows.count()


def _no_lost_check(monkeypatch, service) -> None:
    async def lost_check(*args, **kwargs):
        raise AssertionError("the revoke stop never reads the actor for a lost-actor replace")

    monkeypatch.setattr(service, "_unless_actor_lost", lost_check)


@pytest.mark.parametrize("stop_reason", [STOP_REASON_REVOKED, "user"])
@pytest.mark.parametrize("state", [SessionState.WORK, SessionState.SUSPENDED, SessionState.STARTING])
async def test_stop_of_revoked_session_is_hard_stop_without_snapshot(
    service, repo, snapshots, engine, fake_port, fake_host, monkeypatch, state, stop_reason
):
    session_id, actor = await _revoked_in(state, service, repo, snapshots, engine, fake_port, fake_host)
    rows_before = _snapshot_rows(engine, session_id)
    _no_lost_check(monkeypatch, service)

    await service.stop(session_id, stop_reason)

    stored = repo.get(session_id)
    assert stored.state == SessionState.STOPPED
    assert stored.stop_reason == STOP_REASON_REVOKED
    assert stored.snapshot_in_progress is None
    assert actor not in fake_port.actors
    assert _snapshot_rows(engine, session_id) == rows_before
    assert all(call[2] != "session.checkpoint" for call in fake_host.without_deliver())
    assert ("send_unrecorded", UUID(session_id), "session.stop", {}) in fake_host.calls
    assert fake_port.count("resume") == 0
    assert repo.binding(session_id).ended_at is not None


async def test_stop_of_a_revoked_resuming_session_gives_up_the_resume_at_once(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    await snapshots.checkpoint_done(actor)
    session = repo.get(session_id)
    assert repo.transition(session.id, session.version, [SessionState.SUSPENDED], SessionState.RESUMING)
    assert repo.revoke(session_id)
    _clear(fake_port, fake_host)

    with pytest.raises(Failed):
        await service.stop(session_id, STOP_REASON_REVOKED)

    stored = repo.get(session_id)
    assert stored.state == SessionState.FAILED
    assert stored.failure_reason == FailureReason.SANDBOX_FAILED.value
    assert actor not in fake_port.actors
    assert repo.open_binding(session_id) is None


async def test_the_inline_stop_and_the_reconcile_sweep_arriving_together_both_end_quietly(
    service, repo, snapshots, engine, fake_port, fake_host, monkeypatch
):
    """AC8: the admin inline revoke stop and the reconcile revoked step stop the same session at once; the loser's
    refusal is swallowed and the session ends stopped/revoked."""
    from codemie.service.codeminions.wiring import RevokedStops  # noqa: PLC0415

    session_id, actor = await _revoked_in(SessionState.WORK, service, repo, snapshots, engine, fake_port, fake_host)
    stop = service.stop
    calls: list[str] = []

    async def counted(sid, stop_reason=None, **kwargs):
        calls.append(sid)
        return await stop(sid, stop_reason=stop_reason, **kwargs)

    monkeypatch.setattr(service, "stop", counted)

    async def _inline_stop():
        import contextlib

        with contextlib.suppress(Exception):
            with cleanup_only_scope():
                await service.stop(session_id, stop_reason=STOP_REASON_REVOKED)

    await asyncio.gather(_inline_stop(), RevokedStops(service.stop).stop_one(session_id))

    assert calls == [session_id, session_id]
    stored = repo.get(session_id)
    assert stored.state == SessionState.STOPPED
    assert stored.stop_reason == STOP_REASON_REVOKED
    assert actor not in fake_port.actors


async def test_preempt_revoked_stop_handles_concurrent_failed_race_without_value_error(
    service, repo, snapshots, engine, fake_port, fake_host, monkeypatch
):
    from codemie.service.codeminions.sessions.errors import SessionConflict

    session_id, _actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    await service.revoke(session_id)
    session = repo.get(session_id)
    assert session.state == SessionState.SUSPENDING

    # Simulate end_step losing a race and leaving the session FAILED
    def _race_end_step(*_args, **_kwargs):
        with Session(engine) as db:
            row = db.get(CodeMinionsSession, session_id)
            row.state = SessionState.FAILED
            row.step_kind = None
            row.snapshot_in_progress = None
            row.snapshot_step = None
            row.step_message_id = None
            row.step_since = None
            db.add(row)
            db.commit()
        return False

    monkeypatch.setattr(snapshots, "end_step", _race_end_step)

    with pytest.raises(SessionConflict):
        with cleanup_only_scope():
            await service._preempt_revoked_stop(session)
