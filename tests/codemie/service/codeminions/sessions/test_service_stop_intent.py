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

"""A Stop in a transitional state (EPMCDME-17754 F3): ``stop(after_step=True)`` records the intent before any sandbox
work, answers ``StopRequested`` while a step is live and ``AlreadyStopping`` while stopping, and settle (or the end of
an inline resume, or the reconcile pass) runs the stop with the stored reason once no step is live. The admin stop
(no ``after_step``) keeps its 409 and records nothing."""

from __future__ import annotations

import asyncio

import pytest
from sqlmodel import SQLModel

from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository, RowEnd, SnapshotStart
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsOutboxMessage,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
)
from codemie.service.codeminions.sessions.reconcile_channel import ChannelSteps
from codemie.service.codeminions.sessions.refusals import AlreadyStopping, Busy, StopRequested
from codemie.service.codeminions.sessions.service import STOP_REASON_USER, CodeMinionsSessionService, StartRequest
from codemie.service.codeminions.sessions.user_kinds import FailureReason
from tests.codemie.service.codeminions.sessions.conftest import CRASHED, DrainingSnapshotEngine
from tests.codemie.service.codeminions.sessions.test_service_transitions import (
    USER,
    _clear,
    _in_work,
    _ready_newer_row,
    _suspended,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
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
def snapshots(repo, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host)


@pytest.fixture
def service(repo, fake_runtime, fake_host, snapshots):
    """One engine for the service and the hooks, told to run stop intents through the service, as the wiring does."""
    service = CodeMinionsSessionService(repo, fake_runtime, fake_host, snapshots)
    snapshots.honour_stops_with(service.honour_stop_intent)
    return service


async def _user_stop(service, session_id):
    return await service.stop(session_id, STOP_REASON_USER, after_step=True)


async def _suspending(service, repo, snapshots, fake_port, fake_host) -> tuple[str, str]:
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    assert repo.get(session_id).state == SessionState.SUSPENDING
    _clear(fake_port, fake_host)
    return session_id, actor


# --- stopping -------------------------------------------------------------------------------------------------------


async def test_a_stop_while_stopping_is_already_stopping_and_changes_nothing(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    before = repo.get(session_id)
    _clear(fake_port, fake_host)

    with pytest.raises(AlreadyStopping):
        await _user_stop(service, session_id)

    after = repo.get(session_id)
    assert (after.state, after.version, after.stop_reason, after.stop_requested_reason) == (
        SessionState.STOPPING,
        before.version,
        "admin",
        None,
    )
    assert fake_port.calls == []


# --- suspending ------------------------------------------------------------------------------------------------------


async def test_a_stop_while_suspending_is_recorded_and_runs_with_its_reason_once_suspended(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _suspending(service, repo, snapshots, fake_port, fake_host)

    with pytest.raises(StopRequested):
        await _user_stop(service, session_id)
    recorded = repo.get(session_id)
    assert (recorded.state, recorded.stop_requested_reason) == (SessionState.SUSPENDING, STOP_REASON_USER)

    await snapshots.checkpoint_done(actor)  # the pause ends suspended; its settle runs the stop

    stopped = repo.get(session_id)
    assert (stopped.state, stopped.stop_reason, stopped.stop_requested_reason) == (
        SessionState.STOPPED,
        STOP_REASON_USER,
        None,
    )
    assert repo.latest_snapshot(session_id).reason == SnapshotReason.STOP  # the suspend row rewritten (stop_suspended)


async def test_a_second_stop_over_a_live_step_keeps_the_first_reason(service, repo, snapshots, fake_port, fake_host):
    session_id, _ = await _suspending(service, repo, snapshots, fake_port, fake_host)

    with pytest.raises(StopRequested):
        await _user_stop(service, session_id)
    with pytest.raises(StopRequested):
        await service.stop(session_id, "admin", after_step=True)

    assert repo.get(session_id).stop_requested_reason == STOP_REASON_USER


async def test_a_suspend_that_fails_back_to_work_runs_the_stop_and_leaves_no_intent(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _suspending(service, repo, snapshots, fake_port, fake_host)
    with pytest.raises(StopRequested):
        await _user_stop(service, session_id)

    await snapshots.checkpoint_busy(actor, repo.get(session_id).step_message_id)  # the pause is given up: work
    await snapshots.drain()

    session = repo.get(session_id)
    assert (session.state, session.stop_reason, session.stop_requested_reason) == (
        SessionState.STOPPING,
        STOP_REASON_USER,
        None,
    )
    assert repo.latest_snapshot(session_id).reason == SnapshotReason.STOP


async def test_the_admin_stop_while_suspending_keeps_its_409_and_records_nothing(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, _ = await _suspending(service, repo, snapshots, fake_port, fake_host)

    with pytest.raises(Busy) as raised:
        await service.stop(session_id)

    assert not isinstance(raised.value, StopRequested)
    assert repo.get(session_id).stop_requested_reason is None


# --- checkpointing and resuming --------------------------------------------------------------------------------------


async def test_a_stop_during_the_phase_switch_checkpoint_runs_when_it_ends(
    service, repo, snapshots, fake_port, fake_host
):
    view = await service.start(USER, StartRequest("task", {}))
    await snapshots.setup_done(view.actor_name)  # work, with the phase-switch checkpoint live
    assert repo.get(view.id).step_kind is not None

    with pytest.raises(StopRequested):
        await _user_stop(service, view.id)
    assert repo.get(view.id).stop_requested_reason == STOP_REASON_USER

    await snapshots.checkpoint_done(view.actor_name)

    session = repo.get(view.id)
    assert (session.state, session.stop_reason, session.stop_requested_reason) == (
        SessionState.STOPPING,
        STOP_REASON_USER,
        None,
    )
    assert repo.latest_snapshot(view.id).reason == SnapshotReason.STOP


async def test_a_stop_while_resuming_runs_when_the_resume_ends(service, repo, snapshots, fake_port, fake_host):
    session_id, _ = await _suspended(service, repo, snapshots, fake_port, fake_host)
    release = asyncio.Event()
    original = fake_port.resume

    async def slow_resume(name):
        await release.wait()
        return await original(name)

    fake_port.resume = slow_resume
    resume = asyncio.create_task(service.resume(session_id))
    while repo.get(session_id).state != SessionState.RESUMING:
        await asyncio.sleep(0)

    with pytest.raises(StopRequested):
        await _user_stop(service, session_id)
    release.set()
    await resume

    session = repo.get(session_id)
    assert (session.state, session.stop_reason, session.stop_requested_reason) == (
        SessionState.STOPPING,
        STOP_REASON_USER,
        None,
    )


# --- work before the lost-actor replace ------------------------------------------------------------------------------


async def test_a_work_stop_records_its_intent_before_the_lost_actor_read(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _ready_newer_row(engine, session_id)
    fake_port.set_actor_status(actor, CRASHED)
    seen: list[str | None] = []
    original = fake_port.get

    async def get(name):
        seen.append(repo.get(session_id).stop_requested_reason)
        return await original(name)

    fake_port.get = get

    with pytest.raises(AlreadyStopping):  # the admission settle ran the stop: success for the chat
        await _user_stop(service, session_id)

    assert seen[0] == STOP_REASON_USER
    session = repo.get(session_id)
    assert (session.state, session.stop_reason, session.stop_requested_reason) == (
        SessionState.STOPPING,
        STOP_REASON_USER,
        None,
    )
    assert repo.open_binding(session_id).actor_name != actor  # replaced, then the stop snapshot began


# --- clearing and the reconcile pass ---------------------------------------------------------------------------------


async def test_every_move_into_failed_clears_the_intent(service, repo, snapshots, fake_port, fake_host):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    assert repo.request_stop(session_id, STOP_REASON_USER)
    current = repo.get(session_id)

    assert repo.transition(
        session_id,
        current.version,
        [SessionState.WORK],
        SessionState.FAILED,
        failure_reason=FailureReason.UNRECOVERABLE,
    )

    assert repo.get(session_id).stop_requested_reason is None


async def test_the_intent_clock_is_written_with_the_reason_and_ends_with_the_session(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    assert repo.request_stop(session_id, STOP_REASON_USER)
    session = repo.get(session_id)
    assert session.stop_requested_at is not None

    assert repo.transition(
        session_id,
        session.version,
        [SessionState.WORK],
        SessionState.FAILED,
        failure_reason=FailureReason.UNRECOVERABLE,
    )

    session = repo.get(session_id)
    assert (session.stop_requested_reason, session.stop_requested_at) == (None, None)


async def test_a_move_into_failed_without_a_hello_clears_the_intent(service, repo, snapshots, fake_port, fake_host):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    assert repo.request_stop(session_id, STOP_REASON_USER)
    binding = repo.open_binding(session_id)

    assert repo.fail_without_hello(session_id, repo.get(session_id).version, binding.id, FailureReason.AGENT_FAILED)

    session = repo.get(session_id)
    assert (session.state, session.stop_requested_reason) == (SessionState.FAILED, None)


async def test_a_checkpoint_that_moves_into_stopping_clears_the_intent(service, repo, snapshots, fake_port, fake_host):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    assert repo.request_stop(session_id, STOP_REASON_USER)

    assert repo.begin_snapshot(
        session_id,
        repo.get(session_id).version,
        SnapshotReason.STOP,
        "tag-stop",
        SnapshotStart(to_state=SessionState.STOPPING),
        stop_reason="admin",
    )

    session = repo.get(session_id)
    assert (session.state, session.stop_requested_reason) == (SessionState.STOPPING, None)


async def test_a_step_that_ends_in_failed_clears_the_intent(service, repo, snapshots, fake_port, fake_host):
    view = await service.start(USER, StartRequest("task", {}))
    await snapshots.setup_done(view.actor_name)  # work, with the phase-switch checkpoint live
    assert repo.request_stop(view.id, STOP_REASON_USER)
    live = repo.get(view.id)

    assert repo.end_step(
        view.id,
        live.step_message_id,
        SessionState.FAILED,
        RowEnd(live.snapshot_in_progress, SnapshotRowState.FAILED),
        failure_reason=FailureReason.UNRECOVERABLE,
    )

    session = repo.get(view.id)
    assert (session.state, session.stop_requested_reason) == (SessionState.FAILED, None)


async def test_a_suspended_session_moved_to_stopping_clears_the_intent(service, repo, snapshots, fake_port, fake_host):
    session_id, _ = await _suspended(service, repo, snapshots, fake_port, fake_host)
    assert repo.request_stop(session_id, STOP_REASON_USER)

    assert repo.stop_suspended(
        session_id, repo.get(session_id).version, repo.latest_snapshot(session_id).id, stop_reason="admin"
    )

    session = repo.get(session_id)
    assert (session.state, session.stop_requested_reason) == (SessionState.STOPPING, None)


async def test_an_intent_is_recorded_once_and_only_on_a_live_session(service, repo, snapshots, fake_port, fake_host):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    version = repo.get(session_id).version

    assert repo.request_stop(session_id, STOP_REASON_USER)
    assert not repo.request_stop(session_id, "admin")

    session = repo.get(session_id)
    assert (session.stop_requested_reason, session.version) == (STOP_REASON_USER, version)


async def test_the_reconcile_pass_runs_a_stored_intent_of_a_session_with_no_live_step(
    service, repo, snapshots, fake_runtime, fake_port, fake_host
):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    other, _ = await _suspending(service, repo, snapshots, fake_port, fake_host)
    assert repo.request_stop(session_id, STOP_REASON_USER)
    assert repo.request_stop(other, STOP_REASON_USER)

    assert repo.stop_intent_ids() == [session_id]
    await ChannelSteps(repo, fake_runtime, snapshots).stop_intents()

    session = repo.get(session_id)
    assert (session.state, session.stop_reason, session.stop_requested_reason) == (
        SessionState.STOPPING,
        STOP_REASON_USER,
        None,
    )
    assert repo.get(other).state == SessionState.SUSPENDING  # its step is live: left for the step's end
