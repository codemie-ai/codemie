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

"""CodeMinions admin suspend, resume and stop (spec "State machine", failure table; AC6, AC7, AC8, AC9)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import UUID

import pytest
from sqlmodel import Session, SQLModel, select, update

from codemie.configs import config
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsOutboxMessage,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    OutboxState,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    SnapshotStep,
    utcnow,
)
from codemie.rest_api.security.user import User
from codemie.repository.codeminions_outbox_repository import insert_message
from codemie.service.codeminions.channel.answers import served_versions
from codemie.service.codeminions.channel.delivery import next_deliverable
from codemie.service.codeminions.channel.outbox import agent_message_id, control_message_id
from codemie.service.codeminions.sessions.service import (
    CodeMinionsSessionService,
    CodeMinionsUnavailable,
    SessionConflict,
    StartRequest,
)
from codemie.service.codeminions.sessions.snapshots import KIND_AGENT, KIND_CHECKPOINT, LostContext
from codemie.service.codeminions.sandbox.errors import InvalidState, ProviderError
from codemie.service.codeminions.sandbox.values import Readiness, SandboxState
from tests.codemie.service.codeminions.sessions.conftest import (
    CRASHED,
    RUNNING,
    SUSPENDED,
    DrainingSnapshotEngine,
    outbox_rows,
)
from tests.codemie.service.codeminions.loop_guard import watch_loop
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from codemie.rest_api.models.codeminions_quota import CodeMinionsPendingAnswer

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsPendingAnswer.__table__,
]
USER = User(id="admin-1", username="admin")
KIND_STOP = "session.stop"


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


def _clear(fake_port, fake_host) -> None:
    fake_port.calls.clear()
    fake_host.calls.clear()


async def _in_work(service, repo, snapshots, fake_port, fake_host) -> tuple[str, str]:
    """A session past its phase switch (its ``phase_switch`` tag still ``pending``), logs cleared."""
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    assert repo.get(view.id).state == SessionState.WORK
    _clear(fake_port, fake_host)
    return view.id, view.actor_name


async def _suspended(service, repo, snapshots, fake_port, fake_host) -> tuple[str, str]:
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    await snapshots.checkpoint_done(actor)
    assert repo.get(session_id).state == SessionState.SUSPENDED
    _clear(fake_port, fake_host)
    return session_id, actor


def _rows(engine, session_id) -> list[CodeMinionsSessionSnapshot]:
    with Session(engine) as db:
        statement = (
            select(CodeMinionsSessionSnapshot)
            .where(CodeMinionsSessionSnapshot.session_id == session_id)
            .order_by(CodeMinionsSessionSnapshot.taken_at)
        )
        return list(db.exec(statement).all())


def _marker_row(engine, repo, session_id) -> CodeMinionsOutboxMessage:
    """The one outbox row of the session's live step (its own control message)."""
    session = repo.get(session_id)
    [row] = [r for r in outbox_rows(engine, session_id) if r.message_id == session.step_message_id]
    if session.snapshot_in_progress is not None:  # a snapshot's step: its own control message
        assert row.message_id == control_message_id(session.snapshot_in_progress)
    return row


def _agent_ids(engine, session_id) -> list[str]:
    return [r.message_id for r in outbox_rows(engine, session_id, KIND_AGENT)]


def _record_states(repo, monkeypatch) -> list[str]:
    """Record every state the session enters through the repository's guarded updates."""
    seen: list[str] = []
    for method in ("transition", "begin_snapshot", "end_step", "stop_suspended"):
        original = getattr(repo, method)

        def wrapper(*args, _original=original, **kwargs):
            won = _original(*args, **kwargs)
            if won:
                seen.append(repo.get(args[0]).state)
            return won

        monkeypatch.setattr(repo, method, wrapper)
    return seen


# --- suspend and resume (AC6) ---------------------------------------------------------------------------------------


async def test_suspend_killed_before_delivery_leaves_its_control_row_pending(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """AC4 kill window: the guarded update wrote the marker's own row; a failed delivery undoes nothing."""
    session_id, _actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    fake_host.deliver_raises = RuntimeError("killed")

    view = await service.suspend(session_id)

    session = repo.get(session_id)
    assert view.state == SessionState.SUSPENDING
    assert session.snapshot_step == SnapshotStep.HOST
    rows = [r for r in outbox_rows(engine, session_id) if r.snapshot_id == session.snapshot_in_progress]
    assert len(rows) == 1
    assert rows[0].kind == KIND_CHECKPOINT
    assert rows[0].state == OutboxState.PENDING
    assert rows[0].message_id == control_message_id(session.snapshot_in_progress)
    assert rows[0].payload == {"reason": SnapshotReason.SUSPEND.value}
    assert fake_host.calls == [("deliver", UUID(session_id))]


async def test_suspend_then_resume_walks_back_to_work_with_hello(
    service, repo, snapshots, engine, fake_port, fake_host, monkeypatch
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    states = _record_states(repo, monkeypatch)

    view = await service.suspend(session_id)
    assert view.state == SessionState.SUSPENDING
    assert view.snapshot_step == SnapshotStep.HOST
    row = _marker_row(engine, repo, session_id)
    assert (row.kind, row.payload) == (KIND_CHECKPOINT, {"reason": SnapshotReason.SUSPEND.value})
    assert fake_host.calls == [("deliver", UUID(session_id))]
    assert fake_port.calls == [("get", actor)]  # the bound actor is read before the guarded update

    await snapshots.checkpoint_done(actor)
    assert repo.get(session_id).state == SessionState.SUSPENDED
    assert fake_port.actors[actor].state == SUSPENDED
    assert ("hello", UUID(session_id)) not in fake_host.calls

    fake_host.calls.clear()
    view = await service.resume(session_id)

    assert view.state == SessionState.WORK
    assert fake_port.actors[actor].state == RUNNING
    assert fake_host.calls == [("hello", UUID(session_id))]
    assert states == [SessionState.SUSPENDING, SessionState.SUSPENDED, SessionState.RESUMING, SessionState.WORK]
    suspend_rows = [r for r in _rows(engine, session_id) if r.reason == SnapshotReason.SUSPEND]
    assert len(suspend_rows) == 1
    assert view.latest_snapshot_reason == SnapshotReason.SUSPEND


async def test_resume_of_a_session_revoked_at_the_wake_loses_the_entry(
    service, repo, snapshots, fake_port, fake_host, monkeypatch
):
    session_id, actor = await _suspended(service, repo, snapshots, fake_port, fake_host)
    admissible = service._admissible

    async def revoked_after_the_read(*args, **kwargs):
        session = await admissible(*args, **kwargs)
        assert repo.revoke(session_id)  # revoked between the read and the guarded update: no version bump
        return session

    monkeypatch.setattr(service, "_admissible", revoked_after_the_read)

    with pytest.raises(SessionConflict):
        await service.resume(session_id)

    assert repo.get(session_id).state == SessionState.SUSPENDED
    assert fake_port.actors[actor].state == SUSPENDED
    assert fake_host.calls == []


async def test_resume_of_a_session_revoked_while_resuming_never_returns_to_work(
    service, repo, snapshots, fake_port, fake_host, monkeypatch
):
    session_id, actor = await _suspended(service, repo, snapshots, fake_port, fake_host)
    resume_bound = service._resume_bound

    async def revoked_during_the_resume(sid):
        outcome = await resume_bound(sid)
        assert repo.revoke(sid)
        return outcome

    monkeypatch.setattr(service, "_resume_bound", revoked_during_the_resume)

    view = await service.resume(session_id)

    assert view.state == SessionState.RESUMING  # the resuming -> work race was lost; nothing revived it
    assert ("hello", UUID(session_id)) not in fake_host.calls


async def _stopped_with_a_ready_source(service, repo, snapshots, fake_port, fake_host) -> str:
    """A ``stopped`` session inside its continue window whose stop row reads ready, logs cleared."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    await snapshots.checkpoint_done(actor)
    await _stopped_by_host(repo, snapshots, session_id, actor)
    assert repo.get(session_id).state == SessionState.STOPPED
    fake_port.set_snapshot_readiness(repo.newest_stop_row(session_id).tag_name, Readiness.READY)
    _clear(fake_port, fake_host)
    return session_id


async def test_continue_of_a_session_revoked_after_its_admission_loses_the_entry(
    service, repo, snapshots, fake_port, fake_host, monkeypatch
):
    """AC8: a revoke between continue's read and its guarded ``stopped -> resuming`` makes the write lose."""
    session_id = await _stopped_with_a_ready_source(service, repo, snapshots, fake_port, fake_host)
    release = service._release_failed_attempt

    async def revoked_after_the_read(session):
        assert repo.revoke(session.id)  # after the refusal check, before the guarded update: no version bump
        await release(session)

    monkeypatch.setattr(service, "_release_failed_attempt", revoked_after_the_read)

    with pytest.raises(SessionConflict):
        await service.continue_session(session_id)

    assert repo.get(session_id).state == SessionState.STOPPED
    assert fake_port.count("create") == 0
    assert ("hello", UUID(session_id)) not in fake_host.calls


async def test_continue_of_a_session_revoked_at_the_replace_bind_never_reaches_work(
    service, repo, snapshots, fake_port, fake_host, monkeypatch
):
    """AC8: a revoke between the replace's bind write and its guarded ``resuming -> work`` makes that write lose; the
    session is left ``resuming`` for settle to give up, never revived."""
    session_id = await _stopped_with_a_ready_source(service, repo, snapshots, fake_port, fake_host)
    bind_actor = repo.bind_actor

    def revoked_after_the_bind(sid, bind):
        won = bind_actor(sid, bind)
        assert won and repo.revoke(sid)
        return won

    monkeypatch.setattr(repo, "bind_actor", revoked_after_the_bind)

    view = await service.continue_session(session_id)

    assert view.state == SessionState.RESUMING
    assert ("hello", UUID(session_id)) not in fake_host.calls
    new_actor = repo.open_binding(session_id).actor_name

    assert await snapshots.settle(session_id) is True

    stored = repo.get(session_id)
    assert stored.state == SessionState.FAILED
    assert new_actor not in fake_port.actors
    assert ("hello", UUID(session_id)) not in fake_host.calls


async def test_failed_resume_marks_session_failed(service, repo, snapshots, fake_port, fake_host):
    session_id, _ = await _suspended(service, repo, snapshots, fake_port, fake_host)
    fake_port.fail("resume", ProviderError("boom"))

    view = await service.resume(session_id)

    assert view.state == SessionState.FAILED
    assert fake_host.calls == []


async def test_failed_suspend_snapshot_resumes_sends_hello_and_returns_to_work(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    fake_port.fail("snapshot", ProviderError("tag failed"))

    await snapshots.checkpoint_done(actor)

    view = service.get(session_id)
    assert view.state == SessionState.WORK
    assert view.latest_snapshot_reason == SnapshotReason.SUSPEND
    assert view.latest_snapshot_state == SnapshotRowState.FAILED
    assert fake_port.actors[actor].state == RUNNING
    assert ("hello", UUID(session_id)) in fake_host.calls


# --- stop (AC7) -----------------------------------------------------------------------------------------------------


async def test_stop_from_work_takes_stop_snapshot_then_deletes(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    phase_switch_tag = _rows(engine, session_id)[0].tag_name

    view = await service.stop(session_id)

    assert view.state == SessionState.STOPPING
    assert view.snapshot_step == SnapshotStep.HOST
    assert view.latest_snapshot_reason == SnapshotReason.STOP
    assert view.stop_reason == "admin"
    row = _marker_row(engine, repo, session_id)
    assert (row.kind, row.payload) == (
        KIND_CHECKPOINT,
        {"reason": SnapshotReason.STOP.value, "stop_background": True, "stop_reason": "session_stopped"},
    )
    assert fake_host.calls == [("deliver", UUID(session_id))]
    # The bound actor is read first; the pending phase_switch row is re-read after entering stopping.
    assert fake_port.calls == [("get", actor), ("get_snapshot", phase_switch_tag)]

    fake_port.calls.clear()
    await snapshots.checkpoint_done(actor)
    assert _marker_row(engine, repo, session_id).kind == KIND_STOP
    assert service.get(session_id).state == SessionState.STOPPING
    await snapshots.session_stopped(actor)

    view = service.get(session_id)
    assert view.state == SessionState.STOPPED
    assert view.latest_snapshot_reason == SnapshotReason.STOP
    assert [c[0] for c in fake_port.calls if c[0] in ("suspend", "snapshot", "resume", "delete")] == [
        "suspend",
        "snapshot",
        "resume",
        "delete",
    ]
    assert actor not in fake_port.actors
    assert repo.binding(session_id) is None or repo.binding(session_id).ended_at is not None


async def test_admin_message_in_stopping_is_held_through_stopped_and_delivered_after_continue(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """CR-010: a message written while the session is stopping is held (never sent to the stopping host) and stays
    ``pending`` in ``stopped``, not marked lost: a continue restores the same session, and the message is delivered
    to it, as a message written in ``work`` and held by a suspend is delivered after resume."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    binding = repo.open_binding(session_id)
    assert repo.record_hello(
        binding.id, served_versions()[-1], supports_files=False
    )  # a contract version, not the row version
    await service.stop(session_id)
    with Session(engine) as db:
        assert insert_message(
            db,
            session_id,
            "admin-message-1",
            "session.message",
            {"content": [{"type": "text", "text": "hi"}], "options": {}},
        )
        db.commit()

    def held() -> bool:
        session, binding = repo.get(session_id), repo.open_binding(session_id)
        rows = [r for r in outbox_rows(engine, session_id) if r.state == OutboxState.PENDING]
        chosen = next_deliverable(session, binding, rows)
        return chosen is None or chosen.message_id != "admin-message-1"

    assert held()  # under the pre-stop marker
    await snapshots.checkpoint_done(actor)
    repo.record_hello(repo.open_binding(session_id).id, served_versions()[-1], supports_files=False)
    assert held()  # in the session.stop step, its session.stop deliverable
    await snapshots.session_stopped(actor)

    assert repo.get(session_id).state == SessionState.STOPPED
    [message] = [r for r in outbox_rows(engine, session_id) if r.message_id == "admin-message-1"]
    assert message.state == OutboxState.PENDING
    fake_port.set_snapshot_readiness(repo.newest_stop_row(session_id).tag_name, Readiness.READY)

    await service.continue_session(session_id)
    repo.record_hello(repo.open_binding(session_id).id, served_versions()[-1], supports_files=False)

    assert repo.get(session_id).state == SessionState.WORK
    # The fake host channel answers nothing, so the earlier control rows are still pending here; on a real host they
    # were accepted before session.stopped. The held message itself is pending and deliverable on the new binding.
    session, binding = repo.get(session_id), repo.open_binding(session_id)
    [message] = [r for r in outbox_rows(engine, session_id) if r.message_id == "admin-message-1"]
    assert message.state == OutboxState.PENDING
    assert next_deliverable(session, binding, [message]) == message


async def test_stop_from_suspended_reuses_suspend_snapshot_without_resume(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _suspended(service, repo, snapshots, fake_port, fake_host)
    suspend_row = _rows(engine, session_id)[-1]
    assert suspend_row.reason == SnapshotReason.SUSPEND

    view = await service.stop(session_id)

    assert view.state == SessionState.STOPPED
    assert view.stop_reason == "admin"
    rows = _rows(engine, session_id)
    assert len([r for r in rows if r.reason in (SnapshotReason.SUSPEND, SnapshotReason.STOP)]) == 1
    assert rows[-1].id == suspend_row.id
    assert rows[-1].reason == SnapshotReason.STOP
    assert fake_port.count("resume") == 0
    assert fake_port.count("snapshot") == 0
    assert fake_port.count("get_snapshot") >= 1  # pending rows re-read after entering stopping
    assert actor not in fake_port.actors
    assert fake_host.calls == []


async def test_stop_from_suspended_rereads_pending_suspend_row_to_ready(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, _ = await _suspended(service, repo, snapshots, fake_port, fake_host)
    suspend_row = _rows(engine, session_id)[-1]
    assert suspend_row.state == SnapshotRowState.PENDING
    fake_port.set_snapshot_readiness(suspend_row.tag_name, Readiness.READY)

    view = await service.stop(session_id)

    assert view.latest_snapshot_state == SnapshotRowState.READY
    assert view.latest_snapshot_reason == SnapshotReason.STOP


# --- failed stop snapshot (AC9) -------------------------------------------------------------------------------------


async def _stopped_by_host(repo, snapshots, session_id, actor) -> None:
    """The post-resume hello lifts the fence and the host answers session.stop."""
    session = repo.get(session_id)
    assert session.state == SessionState.STOPPING
    assert (session.step_kind, session.snapshot_in_progress) == (KIND_STOP, None)
    assert repo.record_hello(repo.open_binding(session_id).id, session.version, supports_files=False)
    await snapshots.session_stopped(actor)


async def test_failed_stop_tag_goes_on_to_session_stop_and_ends_stopped_with_the_fallback_window(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    fake_port.fail("snapshot", ProviderError("tag failed"))

    await snapshots.checkpoint_done(actor)

    assert service.get(session_id).state == SessionState.STOPPING
    assert fake_port.actors[actor].state == RUNNING  # resumed so session.stop reaches the host
    await _stopped_by_host(repo, snapshots, session_id, actor)
    view = service.get(session_id)
    assert view.state == SessionState.STOPPED
    assert view.latest_snapshot_state == SnapshotRowState.FAILED
    # AC7 (was: no window): the pending phase_switch row is the continue source.
    assert repo.continue_source(session_id).reason == SnapshotReason.PHASE_SWITCH
    assert actor not in fake_port.actors


async def test_failed_stop_durable_suspend_goes_on_to_session_stop_not_retried(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    fake_port.calls.clear()
    fake_port.fail("suspend", ProviderError("suspend failed"))

    await snapshots.checkpoint_done(actor)
    await _stopped_by_host(repo, snapshots, session_id, actor)

    assert repo.get(session_id).state == SessionState.STOPPED
    # AC7 (was: no window): the pending phase_switch row is the continue source.
    assert repo.continue_source(session_id).reason == SnapshotReason.PHASE_SWITCH
    assert fake_port.count("suspend") == 1
    assert fake_port.count("delete") == 1
    assert actor not in fake_port.actors


# --- the continue source chosen at the stop (AC7) -------------------------------------------------------------------


async def test_a_fallback_row_pending_at_the_stop_that_turns_ready_is_the_one_continued(
    service, repo, snapshots, fake_port, fake_host
):
    """The stop tag fails; the ``phase_switch`` row, pending at the stop, is the chosen source: once its tag reads
    ready, continue restores it."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    phase_switch = repo.latest_snapshot(session_id, reason=SnapshotReason.PHASE_SWITCH)
    await service.stop(session_id)
    fake_port.fail("snapshot", ProviderError("tag failed"))
    await snapshots.checkpoint_done(actor)
    await _stopped_by_host(repo, snapshots, session_id, actor)
    session = repo.get(session_id)
    assert session.state == SessionState.STOPPED
    source = repo.continue_source(session_id)
    assert (source.id, source.state) == (phase_switch.id, SnapshotRowState.PENDING)
    assert source.retain_until == session.continue_until
    fake_port.set_snapshot_readiness(phase_switch.tag_name, Readiness.READY)

    view = await service.continue_session(session_id)

    assert view.state == SessionState.WORK
    assert fake_port.actors[view.actor_name].source_snapshot == phase_switch.tag_name


async def test_a_stop_row_pending_at_the_stop_that_later_fails_continues_from_the_newest_ready_row(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    phase_switch = repo.latest_snapshot(session_id, reason=SnapshotReason.PHASE_SWITCH)
    repo.set_row_state(phase_switch.id, SnapshotRowState.READY)
    await service.stop(session_id)
    await snapshots.checkpoint_done(actor)
    await _stopped_by_host(repo, snapshots, session_id, actor)
    stop_row = repo.newest_stop_row(session_id)
    assert repo.continue_source(session_id).id == stop_row.id
    assert repo.get_snapshot(stop_row.id).state == SnapshotRowState.PENDING
    fake_port.set_snapshot_readiness(stop_row.tag_name, Readiness.FAILED)

    view = await service.continue_session(session_id)

    assert (view.state, view.continue_until) == (SessionState.WORK, None)
    assert fake_port.actors[view.actor_name].source_snapshot == phase_switch.tag_name
    assert repo.get_snapshot(stop_row.id).state == SnapshotRowState.FAILED


# --- 409 and availability (AC8) -------------------------------------------------------------------------------------


async def test_suspend_outside_work_is_409(service, fake_port, fake_host):
    view = await service.start(USER, StartRequest("task", {}))
    _clear(fake_port, fake_host)

    with pytest.raises(SessionConflict):
        await service.suspend(view.id)
    assert fake_port.calls == []
    assert fake_host.calls == []


async def test_resume_outside_suspended_is_409(service, repo, snapshots, fake_port, fake_host):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)

    with pytest.raises(SessionConflict):
        await service.resume(session_id)
    assert fake_port.calls == []
    assert repo.get(session_id).state == SessionState.WORK


@pytest.mark.parametrize("action", ["suspend", "stop"])
async def test_suspend_or_stop_while_marker_set_is_409(action, service, repo, snapshots, fake_port, fake_host):
    view = await service.start(USER, StartRequest("task", {}))
    await snapshots.setup_done(view.actor_name)  # work, marker host
    _clear(fake_port, fake_host)
    before = repo.get(view.id).version

    with pytest.raises(SessionConflict):
        await getattr(service, action)(view.id)
    assert fake_port.calls == []
    assert fake_host.calls == []
    assert repo.get(view.id).version == before


async def test_stop_during_a_stop_step_without_a_marker_is_409_as_a_step_in_progress(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    await snapshots.checkpoint_done(actor)  # the session.stop step, live
    assert (repo.get(session_id).step_kind, repo.get(session_id).snapshot_in_progress) == (KIND_STOP, None)
    _clear(fake_port, fake_host)

    with pytest.raises(SessionConflict, match="has a snapshot in progress"):
        await service.stop(session_id)
    assert fake_port.calls == []


async def test_resume_while_marker_set_is_409(service, repo, snapshots, fake_port, fake_host):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)  # suspending, marker host
    _clear(fake_port, fake_host)

    with pytest.raises(SessionConflict):
        await service.resume(session_id)
    assert fake_port.calls == []


async def test_two_concurrent_suspends_exactly_one_succeeds(
    service, repo, snapshots, engine, fake_port, fake_host, fake_runtime
):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    original = fake_runtime.availability

    async def yielding_availability():
        await asyncio.sleep(0)
        return await original()

    fake_runtime.availability = yielding_availability

    results = await asyncio.gather(service.suspend(session_id), service.suspend(session_id), return_exceptions=True)

    assert sum(1 for r in results if isinstance(r, SessionConflict)) == 1
    assert sum(1 for r in results if not isinstance(r, Exception)) == 1
    assert len([r for r in _rows(engine, session_id) if r.reason == SnapshotReason.SUSPEND]) == 1
    suspend_rows = [r for r in outbox_rows(engine, session_id, KIND_CHECKPOINT) if r.payload == {"reason": "suspend"}]
    assert len(suspend_rows) == 1


@pytest.mark.parametrize("action", ["suspend", "resume", "stop"])
async def test_lost_guarded_update_is_409(action, service, repo, snapshots, fake_port, fake_host, monkeypatch):
    if action == "resume":
        session_id, _ = await _suspended(service, repo, snapshots, fake_port, fake_host)
    else:
        session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    original_get = repo.get
    raced = []

    def get(sid):
        session = original_get(sid)
        if not raced:
            # Another caller bumps the version between this read and the guarded update.
            raced.append(repo.transition(sid, session.version, [session.state], SessionState.FAILED))
        return session

    monkeypatch.setattr(repo, "get", get)

    with pytest.raises(SessionConflict):
        await getattr(service, action)(session_id)
    assert raced == [True]
    assert fake_port.count("resume") == 0
    assert fake_host.calls == []


@pytest.mark.parametrize("action", ["suspend", "resume", "stop"])
async def test_unavailable_runtime_is_503_without_port_calls_or_state_change(
    action, service, repo, snapshots, fake_port, fake_host, fake_runtime
):
    if action == "resume":
        session_id, _ = await _suspended(service, repo, snapshots, fake_port, fake_host)
    else:
        session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    before = repo.get(session_id)
    fake_runtime.available = False

    with pytest.raises(CodeMinionsUnavailable):
        await getattr(service, action)(session_id)
    assert fake_port.calls == []
    assert fake_host.calls == []
    after = repo.get(session_id)
    assert (after.state, after.version) == (before.state, before.version)


async def test_missing_runtime_is_503(repo, fake_host):
    session = repo.insert_session(user_id="u", task="t", configuration={})
    service = CodeMinionsSessionService(repo, None, fake_host)

    for action in ("suspend", "resume", "stop"):
        with pytest.raises(CodeMinionsUnavailable):
            await getattr(service, action)(session.id)
    assert repo.get(session.id).state == SessionState.STARTING


async def test_suspend_losing_on_the_one_taking_index_is_409(service, repo, snapshots, engine, fake_port, fake_host):
    """A concurrent caller's taking row wins the partial unique index: begin_snapshot loses, suspend answers 409."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    with Session(engine) as db:
        db.add(
            CodeMinionsSessionSnapshot(
                session_id=session_id,
                tag_name="cm-concurrent",
                reason=SnapshotReason.PHASE_SWITCH,
                state=SnapshotRowState.TAKING,
            )
        )
        db.commit()

    with pytest.raises(SessionConflict):
        await service.suspend(session_id)

    assert repo.get(session_id).state == SessionState.WORK
    assert fake_port.calls == [("get", actor)]


async def test_resume_invalid_state_with_actor_not_running_fails_session(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _suspended(service, repo, snapshots, fake_port, fake_host)
    fake_port.set_actor_status(actor, SandboxState.UNKNOWN)
    fake_port.fail("resume", InvalidState(actor))

    view = await service.resume(session_id)

    assert view.state == SessionState.FAILED
    assert fake_host.calls == []


# --- a lost actor at admin resume, stop and suspend (AC4, AC6) ------------------------------------------------------


def _ready_newer_row(engine, session_id: str) -> CodeMinionsSessionSnapshot:
    """A ready ``phase_switch`` row, newer than the one the session started with, whose tag exists on the port."""
    with Session(engine) as db:
        row = CodeMinionsSessionSnapshot(
            session_id=session_id,
            tag_name="cm-ready-newer",
            reason=SnapshotReason.PHASE_SWITCH,
            state=SnapshotRowState.READY,
            template_name="tpl-a",
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row


def _lose(fake_port, actor: str, how: str) -> None:
    if how == "not_found":
        del fake_port.actors[actor]
    else:
        fake_port.set_actor_status(actor, CRASHED)


@pytest.mark.parametrize("how", ["not_found", "crashed"])
async def test_stop_from_work_with_lost_actor_replaces_then_stops_with_continue_until(
    how, service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    source = _ready_newer_row(engine, session_id)
    _lose(fake_port, actor, how)

    view = await service.stop(session_id)

    new_actor = repo.open_binding(session_id).actor_name
    assert new_actor != actor
    assert fake_port.actors[new_actor].source_snapshot == source.tag_name
    assert view.state == SessionState.STOPPING
    assert view.latest_snapshot_reason == SnapshotReason.STOP
    assert _marker_row(engine, repo, session_id).kind == KIND_CHECKPOINT
    assert agent_message_id(repo.open_binding(session_id).id) not in _agent_ids(engine, session_id)

    await snapshots.checkpoint_done(new_actor)
    assert _marker_row(engine, repo, session_id).kind == KIND_STOP
    await snapshots.session_stopped(new_actor)

    session = repo.get(session_id)
    assert session.state == SessionState.STOPPED
    assert session.continue_until is not None
    assert new_actor not in fake_port.actors


async def test_suspend_from_work_with_lost_actor_replaces_then_suspends(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _ready_newer_row(engine, session_id)
    _lose(fake_port, actor, "not_found")

    view = await service.suspend(session_id)

    new_actor = repo.open_binding(session_id).actor_name
    assert new_actor != actor
    assert view.state == SessionState.SUSPENDING
    assert _marker_row(engine, repo, session_id).kind == KIND_CHECKPOINT

    await snapshots.checkpoint_done(new_actor)
    assert repo.get(session_id).state == SessionState.SUSPENDED
    assert fake_port.actors[new_actor].state == SUSPENDED


def _ready_phase_switch_row(repo, session_id: str) -> CodeMinionsSessionSnapshot:
    """Make the session's ``phase_switch`` row the newest ready one."""
    row = repo.latest_snapshot(session_id, reason=SnapshotReason.PHASE_SWITCH)
    repo.set_row_state(row.id, SnapshotRowState.READY)
    return row


@pytest.mark.parametrize("action", ["suspend", "stop"])
async def test_admin_lost_actor_replace_from_phase_switch_row_sends_no_agent(
    action, service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    source = _ready_phase_switch_row(repo, session_id)
    _lose(fake_port, actor, "not_found")

    await getattr(service, action)(session_id)

    new_actor = repo.open_binding(session_id).actor_name
    assert new_actor != actor
    assert fake_port.actors[new_actor].source_snapshot == source.tag_name
    assert ("hello", UUID(session_id)) in fake_host.calls
    assert agent_message_id(repo.open_binding(session_id).id) not in _agent_ids(engine, session_id)


async def test_settle_driven_actor_lost_from_phase_switch_row_sends_agent(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    source = _ready_phase_switch_row(repo, session_id)
    _lose(fake_port, actor, "not_found")

    await snapshots.actor_lost(session_id, LostContext())

    assert repo.get(session_id).state == SessionState.WORK
    assert fake_port.actors[repo.open_binding(session_id).actor_name].source_snapshot == source.tag_name
    assert _agent_ids(engine, session_id).count(agent_message_id(repo.open_binding(session_id).id)) == 1


@pytest.mark.parametrize("action", ["suspend", "stop"])
async def test_stop_or_suspend_with_lost_actor_and_no_ready_row_fails_and_is_409(
    action, service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _lose(fake_port, actor, "not_found")

    with pytest.raises(SessionConflict):
        await getattr(service, action)(session_id)

    assert repo.get(session_id).state == SessionState.FAILED
    assert fake_port.count("create") == 0
    assert fake_host.sent(KIND_STOP) == []
    assert fake_host.sent(KIND_CHECKPOINT) == []


async def test_resume_with_gone_actor_replaces_from_newest_ready_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _suspended(service, repo, snapshots, fake_port, fake_host)
    source = _ready_newer_row(engine, session_id)
    _lose(fake_port, actor, "not_found")

    view = await service.resume(session_id)

    assert view.state == SessionState.WORK
    new_actor = repo.open_binding(session_id).actor_name
    assert new_actor != actor
    assert fake_port.actors[new_actor].source_snapshot == source.tag_name
    assert ("hello", UUID(session_id)) in fake_host.calls


async def test_resume_with_gone_actor_and_no_ready_row_fails(service, repo, snapshots, fake_port, fake_host):
    session_id, actor = await _suspended(service, repo, snapshots, fake_port, fake_host)
    _lose(fake_port, actor, "not_found")

    view = await service.resume(session_id)

    assert view.state == SessionState.FAILED
    assert fake_port.count("create") == 0


async def test_stop_from_suspended_with_lost_actor_stops_without_create(service, repo, snapshots, fake_port, fake_host):
    session_id, actor = await _suspended(service, repo, snapshots, fake_port, fake_host)
    _lose(fake_port, actor, "not_found")

    view = await service.stop(session_id)

    assert view.state == SessionState.STOPPED
    assert view.continue_until is not None
    assert fake_port.count("create") == 0
    assert fake_port.count("get") == 0


async def test_stop_after_settle_applied_the_start_deadline_returns_the_view(
    service, repo, engine, fake_port, fake_host
):
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    past = utcnow() - timedelta(seconds=config.CODEMINIONS_START_DEADLINE_S + 60)
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == view.id).values(state_since=past))
        db.commit()

    result = await service.stop(view.id)

    assert result.state == SessionState.FAILED
    assert view.actor_name not in fake_port.actors


# --- off the event loop (AR-8) --------------------------------------------------------------------------------------


async def test_suspend_resume_and_stop_keep_db_work_off_the_loop(service, repo, snapshots, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)

    with watch_loop() as guard:
        await service.suspend(session_id)
    guard.assert_clean()
    await snapshots.checkpoint_done(actor)

    with watch_loop() as guard:
        resumed = await service.resume(session_id)
    guard.assert_clean()
    assert resumed.state == SessionState.WORK

    with watch_loop() as guard:
        await service.stop(session_id)
    guard.assert_clean()
    assert repo.get(session_id).state == SessionState.STOPPING


async def test_stop_of_a_suspended_session_keeps_db_work_off_the_loop(service, repo, snapshots, fake_port, fake_host):
    session_id, _ = await _suspended(service, repo, snapshots, fake_port, fake_host)

    with watch_loop() as guard:
        view = await service.stop(session_id)

    guard.assert_clean()
    assert view.state == SessionState.STOPPED
