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

"""CodeMinions settle of an expired step (spec "Step deadline", failure table; AC12, AC15)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import UUID

import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel, select

from codemie.configs import config
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository, SnapshotStart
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
    utcnow,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, SessionConflict, StartRequest
from codemie.service.codeminions.sandbox.errors import OutcomeUnknown, ProviderError
from codemie.service.codeminions.sandbox.values import Readiness, SandboxState
from codemie.service.codeminions.channel.outbox import STOP_KIND, agent_message_id
from codemie.service.codeminions.sessions.snapshots import KIND_AGENT
from tests.codemie.service.codeminions.sessions.conftest import (
    RUNNING,
    SUSPENDED,
    DrainingSnapshotEngine,
    outbox_rows,
)
from tests.codemie.service.codeminions.loop_guard import watch_loop
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.codeminions_approval_rows import DECISION_TABLES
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
    *DECISION_TABLES,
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
def snapshots(repo, engine, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host, CodeMinionsApprovalRepository(engine=engine))


@pytest.fixture
def service(repo, fake_runtime, fake_host, snapshots):
    return CodeMinionsSessionService(repo, fake_runtime, fake_host, snapshots=snapshots)


def _clear(fake_port, fake_host) -> None:
    fake_port.calls.clear()
    fake_host.calls.clear()


def _expire(engine, session_id: str) -> None:
    """Move the session's step and state clocks past the step deadline."""
    past = utcnow() - timedelta(seconds=config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S + 60)
    with Session(engine) as db:
        session = db.get(CodeMinionsSession, session_id)
        values = {"state_since": past}
        if session.step_since is not None:
            values["step_since"] = past
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(**values))
        db.commit()


def _rows(engine, session_id) -> list[CodeMinionsSessionSnapshot]:
    with Session(engine) as db:
        statement = (
            select(CodeMinionsSessionSnapshot)
            .where(CodeMinionsSessionSnapshot.session_id == session_id)
            .order_by(CodeMinionsSessionSnapshot.taken_at)
        )
        return list(db.exec(statement).all())


def _host_events(fake_host) -> list[str]:
    return [c[2] if c[0] == "send" else c[0] for c in fake_host.calls]


async def _in_work(service, repo, snapshots, fake_port, fake_host) -> tuple[str, str]:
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


def _begin(repo, session_id: str, reason: SnapshotReason, to_state: str | None = None) -> CodeMinionsSessionSnapshot:
    session = repo.get(session_id)
    snapshot_id = repo.begin_snapshot(
        session.id, session.version, reason, f"tag-{reason}", SnapshotStart(to_state=to_state)
    )
    assert snapshot_id is not None
    return repo.latest_snapshot(session_id)


async def _cancelled_in_backend(repo, fake_port, session_id, actor, reason, to_state=None, resumed=False):
    """A run that accepted the reply, then stopped after its tag (and resume when ``resumed``)."""
    row = _begin(repo, session_id, reason, to_state)
    assert repo.accept_reply(session_id, row.id)
    suspended = await fake_port.suspend(actor, durable=True)
    await fake_port.snapshot(row.tag_name, suspended)
    if resumed:
        await fake_port.resume(actor)
    fake_port.calls.clear()
    return row


async def _stopped_by_host(repo, snapshots, session_id: str, actor: str) -> None:
    """The post-resume hello lifts the fence and the host answers session.stop."""
    session = repo.get(session_id)
    assert (session.step_kind, session.snapshot_in_progress) == (STOP_KIND, None)
    assert repo.record_hello(repo.open_binding(session_id).id, session.version, supports_files=False)
    await snapshots.session_stopped(actor)


def _assert_stopped(repo, fake_port, session_id: str, actor: str, *, window: bool) -> None:
    session = repo.get(session_id)
    assert session.state == SessionState.STOPPED
    assert session.snapshot_in_progress is None
    assert (session.continue_until is not None) is window
    assert actor not in fake_port.actors
    assert repo.binding(session_id) is None or repo.binding(session_id).ended_at is not None


def _age_step(engine, session_id: str, seconds: float) -> None:
    """Set the marker's step clock ``seconds`` into the past."""
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == session_id)
            .values(step_since=utcnow() - timedelta(seconds=seconds))
        )
        db.commit()


async def _in_stop_step(service, repo, snapshots, fake_port, fake_host, step: str) -> tuple[str, str]:
    """A work stop interrupted (a restart) in ``step``: ``prestop_host`` (no checkpoint.done), ``prestop_backend``
    (checkpoint.done accepted, nothing done yet), ``stop_host`` (session.stop not answered), ``stop_backend``
    (session.stopped accepted, no delete yet)."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    stop_row_id = repo.get(session_id).snapshot_in_progress
    if step == "prestop_backend":
        assert repo.accept_reply(session_id, stop_row_id)
    elif step in ("stop_host", "stop_backend"):
        await snapshots.checkpoint_done(actor)
        session = repo.get(session_id)
        assert (session.step_kind, session.snapshot_in_progress) == (STOP_KIND, None)
        if step == "stop_backend":
            assert repo.accept_stop_reply(session_id, session.step_message_id)
    _clear(fake_port, fake_host)
    return session_id, actor


# --- backend (AC15) -------------------------------------------------------------------------------------------------


async def test_expired_backend_interval_after_resume_settles_to_work_without_resume(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row = await _cancelled_in_backend(repo, fake_port, session_id, actor, SnapshotReason.PHASE_SWITCH, resumed=True)
    assert fake_port.actors[actor].state == RUNNING
    _expire(engine, session_id)

    assert await snapshots.settle(session_id) is True

    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    assert session.snapshot_in_progress is None
    assert fake_port.count("resume") == 0
    assert fake_host.calls[0][0] == "hello"
    stored = next(r for r in _rows(engine, session_id) if r.id == row.id)
    assert stored.state == SnapshotRowState.PENDING
    assert stored.uid is not None


async def test_expired_backend_suspend_settles_to_suspended_without_hello(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _cancelled_in_backend(repo, fake_port, session_id, actor, SnapshotReason.SUSPEND, SessionState.SUSPENDING)
    _expire(engine, session_id)

    assert await snapshots.settle(session_id) is True

    assert repo.get(session_id).state == SessionState.SUSPENDED
    assert fake_port.actors[actor].state == SUSPENDED
    assert fake_port.count("resume") == 0
    assert [c for c in fake_host.calls if c[0] == "hello"] == []


async def test_expired_backend_suspend_with_running_actor_suspends_it(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _cancelled_in_backend(
        repo, fake_port, session_id, actor, SnapshotReason.SUSPEND, SessionState.SUSPENDING, resumed=True
    )
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.SUSPENDED
    assert fake_port.actors[actor].state == SUSPENDED


async def test_expired_backend_stop_with_actor_gone_counts_as_deleted(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _cancelled_in_backend(repo, fake_port, session_id, actor, SnapshotReason.STOP, SessionState.STOPPING)
    del fake_port.actors[actor]
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    session = repo.get(session_id)
    assert session.state == SessionState.STOPPED
    assert session.snapshot_in_progress is None
    assert repo.binding(session_id).ended_at is not None


async def test_expired_backend_interval_with_actor_gone_fails_session(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _cancelled_in_backend(repo, fake_port, session_id, actor, SnapshotReason.PHASE_SWITCH)
    del fake_port.actors[actor]
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    session = repo.get(session_id)
    assert session.state == SessionState.FAILED
    assert session.snapshot_in_progress is None
    assert fake_host.calls == []


async def test_expired_backend_interval_suspended_actor_is_resumed(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _cancelled_in_backend(repo, fake_port, session_id, actor, SnapshotReason.PHASE_SWITCH)
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.WORK
    assert fake_port.count("resume") == 1
    assert fake_port.actors[actor].state == RUNNING


@pytest.mark.parametrize(
    ("tag_outcome", "row_state"),
    [("missing", SnapshotRowState.FAILED), ("error", SnapshotRowState.UNCERTAIN), ("ready", SnapshotRowState.READY)],
)
async def test_expired_backend_records_row_by_tag_read(
    tag_outcome, row_state, service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row = await _cancelled_in_backend(repo, fake_port, session_id, actor, SnapshotReason.PHASE_SWITCH, resumed=True)
    if tag_outcome == "missing":
        del fake_port.snapshots[row.tag_name]
    elif tag_outcome == "error":
        fake_port.fail("get_snapshot", ProviderError("boom"))
    else:
        fake_port.set_snapshot_readiness(row.tag_name, Readiness.READY)
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.WORK
    assert next(r for r in _rows(engine, session_id) if r.id == row.id).state == row_state


# --- host (AC12) ----------------------------------------------------------------------------------------------------


async def test_expired_host_interval_is_failed_by_next_hook(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row = _begin(repo, session_id, SnapshotReason.PHASE_SWITCH)
    _expire(engine, session_id)

    await snapshots.setup_done(actor)  # any hook ends the expired step

    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    assert session.snapshot_in_progress is None
    assert next(r for r in _rows(engine, session_id) if r.id == row.id).state == SnapshotRowState.FAILED
    assert "hello" in _host_events(fake_host)
    assert fake_port.count("snapshot") == 0


def _ready_on_tag(fake_port) -> None:
    """Make every new tag read READY as soon as it is taken."""
    original = fake_port.snapshot

    async def snapshot(name, actor):
        await original(name, actor)
        fake_port.set_snapshot_readiness(name, Readiness.READY)
        return fake_port.snapshots[name]

    fake_port.snapshot = snapshot


async def test_expired_host_suspend_is_forced_and_resume_works(service, repo, snapshots, engine, fake_port, fake_host):
    """AC9 (unanswered, 4g D3; was: resume and fail the row): a pause whose host never answers before the deadline,
    with the sandbox present, is forced like a busy refusal: durable suspend and tag with no position, ending
    ``suspended`` with a ``ready`` row; resume reaches ``work``."""
    _ready_on_tag(fake_port)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    row_id = repo.get(session_id).snapshot_in_progress
    _clear(fake_port, fake_host)
    _expire(engine, session_id)

    assert await snapshots.settle(session_id) is True
    await snapshots.drain()

    assert [c[0] for c in fake_port.calls if c[0] != "get_snapshot"] == ["suspend", "snapshot"]
    session = repo.get(session_id)
    assert (session.state, session.step_kind, session.snapshot_in_progress) == (SessionState.SUSPENDED, None, None)
    assert fake_port.actors[actor].state == SUSPENDED
    row = repo.get_snapshot(row_id)
    assert row.state == SnapshotRowState.READY
    assert (row.checkpoint_generation, row.checkpoint_seq) == (None, None)
    assert [c for c in fake_host.calls if c[0] == "hello"] == []

    view = await service.resume(session_id)
    assert view.state == SessionState.WORK
    assert fake_port.actors[actor].state == RUNNING


async def test_expired_host_stop_is_forced_and_ends_stopped_with_window(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """AC4 (4g D3; was: ``session.stop`` without a window): a stop whose host never answers the pre-stop checkpoint
    before the deadline, with the sandbox present, is forced: durable suspend, tag, resume, then the
    ``session.stop`` step. It ends ``stopped`` with a ``ready`` stop row without a position and ``continue_until``
    set; continue reaches ``work``."""
    _ready_on_tag(fake_port)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    stop_row_id = repo.get(session_id).snapshot_in_progress
    _clear(fake_port, fake_host)
    _expire(engine, session_id)

    assert await snapshots.settle(session_id) is True
    await snapshots.drain()

    assert [c[0] for c in fake_port.calls if c[0] != "get_snapshot"] == ["suspend", "snapshot", "resume"]
    session = repo.get(session_id)
    assert (session.state, session.step_kind, session.snapshot_in_progress) == (SessionState.STOPPING, STOP_KIND, None)
    await _stopped_by_host(repo, snapshots, session_id, actor)
    _assert_stopped(repo, fake_port, session_id, actor, window=True)
    stop_row = repo.get_snapshot(stop_row_id)
    assert stop_row.state == SnapshotRowState.READY
    assert (stop_row.checkpoint_generation, stop_row.checkpoint_seq) == (None, None)
    assert stop_row.retain_until == repo.get(session_id).continue_until

    view = await service.continue_session(session_id)
    assert view.state == SessionState.WORK
    assert fake_port.actors[view.actor_name].source_snapshot == stop_row.tag_name


async def test_expired_host_stop_is_forced_once_by_two_settles(service, repo, snapshots, engine, fake_port, fake_host):
    """One guarded forced move: of two settles on one expired pre-stop step, one forces it; the other does nothing."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    _clear(fake_port, fake_host)
    _expire(engine, session_id)

    results = await asyncio.gather(snapshots.settle(session_id), snapshots.settle(session_id))
    await snapshots.drain()

    assert sorted(results) == [False, True]
    assert fake_port.count("suspend") == 1


async def test_live_host_stop_is_not_forced(service, repo, snapshots, engine, fake_port, fake_host):
    """A pre-stop step inside its deadline is not forced by a settle."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    _clear(fake_port, fake_host)

    assert await snapshots.settle(session_id) is False
    await snapshots.drain()

    assert fake_port.calls == []
    assert repo.get(session_id).snapshot_step == "host"


@pytest.mark.parametrize("step", ["stop_host", "stop_backend"])
async def test_expired_stop_step_deletes_and_ends_stopped(step, service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _in_stop_step(service, repo, snapshots, fake_port, fake_host, step)
    _expire(engine, session_id)

    assert await snapshots.settle(session_id) is True

    # The pre-stop snapshot was tagged: the window stands even though the host never answered session.stop.
    _assert_stopped(repo, fake_port, session_id, actor, window=True)
    [stop_row] = _rows(engine, session_id)[-1:]
    assert stop_row.reason == SnapshotReason.STOP  # the stop step wrote no row


async def test_expired_stop_step_without_a_marker_deletes_and_ends_stopped_with_no_step(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """The ``session.stop`` step needs no marker row: its expiry is taken over on the step and settled by its kind."""
    session_id, actor = await _in_stop_step(service, repo, snapshots, fake_port, fake_host, "stop_host")
    _expire(engine, session_id)

    assert await snapshots.settle(session_id) is True

    _assert_stopped(repo, fake_port, session_id, actor, window=True)
    session = repo.get(session_id)
    assert (session.step_kind, session.step_message_id, session.step_since, session.snapshot_step) == (None,) * 4


@pytest.mark.parametrize("step", ["prestop_host", "prestop_backend", "stop_host", "stop_backend"])
async def test_restart_inside_each_stop_step_taken_over_within_one_deadline(
    step, service, repo, snapshots, engine, fake_port, fake_host
):
    deadline = config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S
    session_id, actor = await _in_stop_step(service, repo, snapshots, fake_port, fake_host, step)

    for _ in range(2):  # at most the two steps of the stop remain
        session = repo.get(session_id)
        if session.state == SessionState.STOPPED:
            break
        assert session.state == SessionState.STOPPING
        assert session.step_kind is not None
        _age_step(engine, session_id, deadline - 30)
        assert await snapshots.settle(session_id) is False  # still live within its deadline
        _age_step(engine, session_id, deadline + 1)
        assert await snapshots.settle(session_id) is True  # taken over once one deadline has passed
        await snapshots.drain()  # an expired pre-stop host step is forced (4g D3): its backend step runs in background

    # A forced pre-stop snapshot holds a tag (4g D3); the pre-stop backend step whose tag is missing still ends with a
    # window, from the pending phase_switch row (AC7; was: no window).
    _assert_stopped(repo, fake_port, session_id, actor, window=True)


async def test_live_marker_is_not_settled(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _begin(repo, session_id, SnapshotReason.PHASE_SWITCH)

    assert await snapshots.settle(session_id) is False

    assert repo.get(session_id).snapshot_in_progress is not None
    assert fake_port.calls == []


async def test_two_settles_on_one_expired_marker_settle_once(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _cancelled_in_backend(repo, fake_port, session_id, actor, SnapshotReason.PHASE_SWITCH)
    _expire(engine, session_id)

    results = await asyncio.gather(snapshots.settle(session_id), snapshots.settle(session_id))

    assert sorted(results) == [False, True]
    assert fake_port.count("resume") == 1
    assert [c for c in fake_host.calls if c[0] == "hello"] == [("hello", UUID(session_id))]


async def test_get_and_list_settle_nothing_and_make_no_port_calls(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _begin(repo, session_id, SnapshotReason.PHASE_SWITCH)
    _expire(engine, session_id)

    view = service.get(session_id)
    service.list()

    assert view.snapshot_step == "host"
    assert repo.get(session_id).snapshot_in_progress is not None
    assert fake_port.calls == []
    assert fake_host.calls == []


# --- resuming and stopping without a marker -------------------------------------------------------------------------


async def _resuming(service, repo, snapshots, engine, fake_port, fake_host) -> tuple[str, str]:
    session_id, actor = await _suspended(service, repo, snapshots, fake_port, fake_host)
    session = repo.get(session_id)
    assert repo.transition(session.id, session.version, [SessionState.SUSPENDED], SessionState.RESUMING)
    _expire(engine, session_id)
    return session_id, actor


async def test_expired_resuming_with_running_actor_goes_to_work_with_hello(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _resuming(service, repo, snapshots, engine, fake_port, fake_host)
    fake_port.set_actor_status(actor, RUNNING)

    assert await snapshots.settle(session_id) is True

    assert repo.get(session_id).state == SessionState.WORK
    assert fake_port.count("resume") == 0
    assert fake_host.calls == [("hello", UUID(session_id))]


async def test_expired_resuming_with_suspended_actor_resumes_again(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _resuming(service, repo, snapshots, engine, fake_port, fake_host)

    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.WORK
    assert fake_port.count("resume") == 1
    assert fake_host.calls == [("hello", UUID(session_id))]


async def test_expired_resuming_with_actor_gone_fails(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _resuming(service, repo, snapshots, engine, fake_port, fake_host)
    del fake_port.actors[actor]

    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.FAILED
    assert fake_host.calls == []


@pytest.mark.parametrize("actor_gone", [False, True])
async def test_expired_stopping_deletes_and_stops(actor_gone, service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    session = repo.get(session_id)
    assert repo.transition(session.id, session.version, [SessionState.WORK], SessionState.STOPPING)
    if actor_gone:
        del fake_port.actors[actor]
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.STOPPED
    assert actor not in fake_port.actors
    assert repo.binding(session_id).ended_at is not None


@pytest.mark.parametrize("error", [OutcomeUnknown("cm-x"), ProviderError("boom")])
async def test_expired_stopping_whose_delete_stays_unconfirmed_stops_and_leaves_the_actor_to_the_reconciler(
    error, service, repo, snapshots, engine, fake_port, fake_host, monkeypatch
):
    """Stand fix 1: settle reaches ``stopping`` only past the stop deadline. A delete it cannot confirm (an unknown
    outcome retried, or any other error) no longer leaves the session ``stopping`` for ever: it ends ``stopped`` and
    the binding stays open, naming the live actor, for the reconciler's stopped step."""
    monkeypatch.setattr("codemie.service.codeminions.sessions.snapshots.STOP_DELETE_BACKOFF_S", 0)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    session = repo.get(session_id)
    assert repo.transition(session.id, session.version, [SessionState.WORK], SessionState.STOPPING)
    fake_port.fail("delete", error, always=True)
    _expire(engine, session_id)

    assert await snapshots.settle(session_id) is True

    assert repo.get(session_id).state == SessionState.STOPPED
    assert actor in fake_port.actors
    assert repo.open_binding(session_id).actor_name == actor


def _uncertain_stop_row_ready_on_the_port(engine, repo, fake_port, row: CodeMinionsSessionSnapshot) -> None:
    """Relabel ``row`` as an ``uncertain`` stop row whose tag in fact exists and reads ready."""
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSessionSnapshot)
            .where(CodeMinionsSessionSnapshot.id == row.id)
            .values(reason=SnapshotReason.STOP, state=SnapshotRowState.UNCERTAIN, retain_until=None)
        )
        db.commit()
    fake_port.set_snapshot_readiness(row.tag_name, Readiness.READY)


async def test_settled_stop_rereads_an_uncertain_stop_row_before_choosing_the_continue_source(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """CR-005: settle's ``stopping -> stopped`` re-reads ``uncertain`` and ``pending`` rows first, as ``finish_stop``
    does: the stop row whose tag reads ready is the continue source."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row = repo.latest_snapshot(session_id, reason=SnapshotReason.PHASE_SWITCH)
    _uncertain_stop_row_ready_on_the_port(engine, repo, fake_port, row)
    session = repo.get(session_id)
    assert repo.transition(session.id, session.version, [SessionState.WORK], SessionState.STOPPING)
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    _assert_stopped(repo, fake_port, session_id, actor, window=True)
    source = repo.continue_source(session_id)
    assert (source.id, source.state) == (row.id, SnapshotRowState.READY)


async def test_stop_of_a_suspended_session_rereads_its_uncertain_row_before_choosing_the_continue_source(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """CR-005: the service's own ``stopping -> stopped`` (``_end_stopped``) re-reads ``uncertain`` rows too."""
    session_id, actor = await _suspended(service, repo, snapshots, fake_port, fake_host)
    row = repo.latest_snapshot(session_id, reason=SnapshotReason.SUSPEND)
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSessionSnapshot)
            .where(CodeMinionsSessionSnapshot.id == row.id)
            .values(state=SnapshotRowState.UNCERTAIN)
        )
        db.commit()
    fake_port.set_snapshot_readiness(row.tag_name, Readiness.READY)

    await service.stop(session_id)

    _assert_stopped(repo, fake_port, session_id, actor, window=True)
    source = repo.continue_source(session_id)
    assert (source.id, source.state) == (row.id, SnapshotRowState.READY)


def _continue_right_after(repo, session_id: str, to_state: str) -> None:
    """Land a continue's binding writes the moment the settle transition to ``to_state`` commits: the session reads
    ``to_state`` then, so a continue may retire the settled binding and open its own before the settle step goes on."""
    transition = repo.transition

    def transition_then_continue(*args, **kwargs):
        won = transition(*args, **kwargs)
        if won and repo.get(session_id).state == to_state:
            repo.end_binding_by_id(repo.open_binding(session_id).id)
            repo.insert_binding(session_id, "cm-continued", token_enc="sealed")
        return won

    repo.transition = transition_then_continue


async def test_a_continue_landing_right_after_a_settled_stop_keeps_its_new_binding_open(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    session = repo.get(session_id)
    assert repo.transition(session.id, session.version, [SessionState.WORK], SessionState.STOPPING)
    _expire(engine, session_id)
    _continue_right_after(repo, session_id, SessionState.STOPPED)

    await snapshots.settle(session_id)

    assert actor not in fake_port.actors
    assert repo.open_binding(session_id).actor_name == "cm-continued"


# --- admin transitions settle first ---------------------------------------------------------------------------------


async def test_admin_suspend_on_expired_host_marker_settles_then_proceeds(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row = _begin(repo, session_id, SnapshotReason.PHASE_SWITCH)
    _expire(engine, session_id)

    view = await service.suspend(session_id)

    assert view.state == SessionState.SUSPENDING
    assert view.latest_snapshot_reason == SnapshotReason.SUSPEND
    assert next(r for r in _rows(engine, session_id) if r.id == row.id).state == SnapshotRowState.FAILED


async def test_admin_suspend_on_expired_backend_suspend_settles_then_409(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _cancelled_in_backend(repo, fake_port, session_id, actor, SnapshotReason.SUSPEND, SessionState.SUSPENDING)
    _expire(engine, session_id)

    with pytest.raises(SessionConflict):
        await service.suspend(session_id)

    assert repo.get(session_id).state == SessionState.SUSPENDED


async def test_admin_stop_on_expired_resuming_settles_then_stops(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _resuming(service, repo, snapshots, engine, fake_port, fake_host)

    view = await service.stop(session_id)

    assert view.state == SessionState.STOPPING
    assert view.latest_snapshot_reason == SnapshotReason.STOP


async def test_admin_transition_on_live_marker_is_409_without_port_calls(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _begin(repo, session_id, SnapshotReason.PHASE_SWITCH)

    with pytest.raises(SessionConflict):
        await service.stop(session_id)

    assert fake_port.calls == []


# --- review fixes ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tag_outcome", "row_state"), [("missing", SnapshotRowState.FAILED), ("error", SnapshotRowState.UNCERTAIN)]
)
async def test_expired_backend_stop_with_failed_tag_goes_on_to_the_stop_step(
    tag_outcome, row_state, service, repo, snapshots, engine, fake_port, fake_host
):
    """Failure table: a failed or uncertain pre-stop tag resumes, sends session.stop and ends stopped; the window comes
    from the newest ready-or-pending row (AC7; was: no window)."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row = await _cancelled_in_backend(repo, fake_port, session_id, actor, SnapshotReason.STOP, SessionState.STOPPING)
    if tag_outcome == "missing":
        del fake_port.snapshots[row.tag_name]
    else:
        fake_port.fail("get_snapshot", ProviderError("boom"))
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    assert fake_port.actors[actor].state == RUNNING
    assert repo.get(session_id).state == SessionState.STOPPING
    assert next(r for r in _rows(engine, session_id) if r.id == row.id).state == row_state
    await _stopped_by_host(repo, snapshots, session_id, actor)
    _assert_stopped(repo, fake_port, session_id, actor, window=True)


async def test_expired_backend_suspend_with_failed_tag_resumes_and_returns_to_work(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row = await _cancelled_in_backend(
        repo, fake_port, session_id, actor, SnapshotReason.SUSPEND, SessionState.SUSPENDING
    )
    del fake_port.snapshots[row.tag_name]
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.WORK
    assert fake_port.count("resume") == 1
    assert fake_port.actors[actor].state == RUNNING
    assert "hello" in _host_events(fake_host)
    assert next(r for r in _rows(engine, session_id) if r.id == row.id).state == SnapshotRowState.FAILED


async def test_expired_backend_suspend_whose_suspend_fails_returns_to_work(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _cancelled_in_backend(
        repo, fake_port, session_id, actor, SnapshotReason.SUSPEND, SessionState.SUSPENDING, resumed=True
    )
    fake_port.fail("suspend", ProviderError("boom"))
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    assert session.snapshot_in_progress is None
    assert fake_port.actors[actor].state == RUNNING
    assert "hello" in _host_events(fake_host)


async def test_late_reply_during_host_settle_makes_no_backend_step(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row = _begin(repo, session_id, SnapshotReason.PHASE_SWITCH)
    _expire(engine, session_id)
    original_get = fake_port.get

    async def get(name):
        # The host's reply arrives while settle's fail_snapshot reads the actor.
        await snapshots.checkpoint_done(actor)
        return await original_get(name)

    fake_port.get = get

    assert await snapshots.settle(session_id) is True

    assert fake_port.count("suspend") == 0
    assert fake_port.count("snapshot") == 0
    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    assert session.snapshot_in_progress is None
    assert next(r for r in _rows(engine, session_id) if r.id == row.id).state == SnapshotRowState.FAILED


def _future_row(engine, session_id) -> None:
    """An older failed row whose ``taken_at`` reads newer than every other row (pod clock skew)."""
    with Session(engine) as db:
        db.add(
            CodeMinionsSessionSnapshot(
                session_id=session_id,
                tag_name="cm-skewed",
                reason=SnapshotReason.PHASE_SWITCH,
                state=SnapshotRowState.FAILED,
                taken_at=utcnow() + timedelta(hours=1),
            )
        )
        db.commit()


async def test_settle_finds_the_marker_row_by_id_despite_clock_skew(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row = _begin(repo, session_id, SnapshotReason.PHASE_SWITCH)
    _future_row(engine, session_id)
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    assert repo.get(session_id).snapshot_in_progress is None
    assert next(r for r in _rows(engine, session_id) if r.id == row.id).state == SnapshotRowState.FAILED


async def test_stop_of_suspended_finds_its_suspend_row_despite_clock_skew(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _suspended(service, repo, snapshots, fake_port, fake_host)
    _future_row(engine, session_id)

    view = await service.stop(session_id)

    assert view.state == SessionState.STOPPED
    assert actor not in fake_port.actors


async def test_expired_backend_with_actor_in_transition_is_left_for_a_later_settle(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _cancelled_in_backend(repo, fake_port, session_id, actor, SnapshotReason.PHASE_SWITCH)
    fake_port.set_actor_status(actor, SandboxState.UNKNOWN)
    _expire(engine, session_id)

    assert await snapshots.settle(session_id) is True

    assert repo.get(session_id).snapshot_in_progress is not None
    assert fake_port.count("resume") == 0
    assert fake_host.calls == []

    fake_port.set_actor_status(actor, SUSPENDED)
    _expire(engine, session_id)
    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.WORK
    assert repo.get(session_id).snapshot_in_progress is None
    assert fake_port.count("resume") == 1


# --- actor lost (2b-1 AC4) ------------------------------------------------------------------------------------------


def _ready_phase_switch(engine, fake_port, session_id) -> CodeMinionsSessionSnapshot:
    """The phase-switch row's tag turns READY, so the next re-read of ``pending`` rows records it ``ready``."""
    row = next(r for r in _rows(engine, session_id) if r.reason == SnapshotReason.PHASE_SWITCH)
    fake_port.set_snapshot_readiness(row.tag_name, Readiness.READY)
    return row


def _assert_replaced_from(repo, fake_port, session_id, old_actor, source) -> None:
    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    assert session.snapshot_in_progress is None
    binding = repo.open_binding(session_id)
    assert binding.actor_name != old_actor
    assert binding.actor_uid == fake_port.actors[binding.actor_name].uid
    assert fake_port.actors[binding.actor_name].source_snapshot == source.tag_name
    assert fake_port.count("create") == 1


async def test_expired_host_interval_with_actor_gone_replaces_from_newest_ready_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    source = _ready_phase_switch(engine, fake_port, session_id)
    row = _begin(repo, session_id, SnapshotReason.PHASE_SWITCH)
    del fake_port.actors[actor]
    _expire(engine, session_id)

    assert await snapshots.settle(session_id) is True

    _assert_replaced_from(repo, fake_port, session_id, actor, source)
    assert next(r for r in _rows(engine, session_id) if r.id == row.id).state == SnapshotRowState.FAILED
    assert _host_events(fake_host) == ["hello", "deliver"]
    agent = outbox_rows(engine, session_id, KIND_AGENT)[-1]
    assert agent.message_id == agent_message_id(repo.open_binding(session_id).id)


async def test_expired_host_interval_with_actor_gone_and_no_ready_row_fails(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _begin(repo, session_id, SnapshotReason.PHASE_SWITCH)
    del fake_port.actors[actor]
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    session = repo.get(session_id)
    assert session.state == SessionState.FAILED
    assert session.snapshot_in_progress is None
    assert fake_port.count("create") == 0
    assert fake_host.calls == []


async def test_expired_host_stop_with_actor_gone_stops(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _begin(repo, session_id, SnapshotReason.STOP, SessionState.STOPPING)
    del fake_port.actors[actor]
    _expire(engine, session_id)

    await snapshots.settle(session_id)
    await snapshots.drain()  # forced (4g D3): the durable suspend finds the actor gone -> the lost-actor path

    session = repo.get(session_id)
    assert session.state == SessionState.STOPPED
    assert session.snapshot_in_progress is None
    assert repo.binding(session_id).ended_at is not None
    assert fake_port.count("create") == 0


async def test_expired_backend_interval_with_actor_gone_replaces_from_newest_ready_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    source = _ready_phase_switch(engine, fake_port, session_id)
    await _cancelled_in_backend(repo, fake_port, session_id, actor, SnapshotReason.PHASE_SWITCH)
    del fake_port.actors[actor]
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    _assert_replaced_from(repo, fake_port, session_id, actor, source)


@pytest.mark.parametrize("tag_outcome", ["missing", "error"])
async def test_expired_backend_interval_with_failed_tag_and_actor_gone_replaces(
    tag_outcome, service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    source = _ready_phase_switch(engine, fake_port, session_id)
    row = await _cancelled_in_backend(repo, fake_port, session_id, actor, SnapshotReason.PHASE_SWITCH)
    if tag_outcome == "missing":
        del fake_port.snapshots[row.tag_name]
    else:
        fake_port.fail("get_snapshot", ProviderError("boom"))
    del fake_port.actors[actor]
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    _assert_replaced_from(repo, fake_port, session_id, actor, source)


async def test_expired_backend_stop_with_failed_tag_and_actor_gone_stops(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row = await _cancelled_in_backend(repo, fake_port, session_id, actor, SnapshotReason.STOP, SessionState.STOPPING)
    del fake_port.snapshots[row.tag_name]
    del fake_port.actors[actor]
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.STOPPED
    assert repo.binding(session_id).ended_at is not None


@pytest.mark.parametrize("tag_outcome", ["ready", "missing"])
async def test_expired_backend_suspend_with_actor_gone_ends_suspended(
    tag_outcome, service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _ready_phase_switch(engine, fake_port, session_id)
    row = await _cancelled_in_backend(
        repo, fake_port, session_id, actor, SnapshotReason.SUSPEND, SessionState.SUSPENDING
    )
    if tag_outcome == "missing":
        del fake_port.snapshots[row.tag_name]
    del fake_port.actors[actor]
    _expire(engine, session_id)

    await snapshots.settle(session_id)

    session = repo.get(session_id)
    assert session.state == SessionState.SUSPENDED
    assert session.snapshot_in_progress is None
    assert fake_port.count("create") == 0
    assert fake_host.calls == []


async def test_expired_resuming_with_actor_gone_replaces_without_another_resuming_update(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _resuming(service, repo, snapshots, engine, fake_port, fake_host)
    source = _ready_phase_switch(engine, fake_port, session_id)
    del fake_port.actors[actor]
    targets = []
    original = repo.transition

    def transition(session_id_, version, from_states, to, **fields):
        targets.append(to)
        return original(session_id_, version, from_states, to, **fields)

    repo.transition = transition

    await snapshots.settle(session_id)

    assert SessionState.RESUMING not in targets
    _assert_replaced_from(repo, fake_port, session_id, actor, source)


# --- replace in flight ----------------------------------------------------------------------------------------------


async def _continue_in_flight(service, repo, snapshots, engine, fake_port, fake_host) -> tuple[str, str]:
    """A continue interrupted after create: ``stopped -> resuming``, a new open binding with no uid (the old one ended),
    and the new actor created from the newest ready row."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    source = _ready_phase_switch(engine, fake_port, session_id)
    await service.stop(session_id)
    await snapshots.checkpoint_done(actor)  # the pre-stop snapshot, then the session.stop step
    await snapshots.session_stopped(actor)
    stopped = repo.get(session_id)
    assert stopped.state == SessionState.STOPPED
    assert stopped.stop_reason is not None
    assert repo.open_binding(session_id) is None
    assert repo.transition(session_id, stopped.version, [SessionState.STOPPED], SessionState.RESUMING)
    binding = repo.insert_binding(session_id, "cm-in-flight")
    await fake_port.create(binding.actor_name, template=source.template_name, snapshot=source.tag_name)
    _expire(engine, session_id)
    _clear(fake_port, fake_host)
    return session_id, binding.actor_name


async def test_expired_resuming_with_a_replace_in_flight_finishes_it_to_work(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, new_actor = await _continue_in_flight(service, repo, snapshots, engine, fake_port, fake_host)

    assert await snapshots.settle(session_id) is True

    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    assert session.stop_reason is None
    binding = repo.open_binding(session_id)
    assert binding.actor_name == new_actor
    assert binding.actor_uid == fake_port.actors[new_actor].uid
    assert fake_port.count("create") == 0
    assert fake_port.count("resume") == 1  # the create-from-tag actor starts suspended (requirement 15)
    assert fake_port.actors[new_actor].state == RUNNING
    assert fake_host.calls[0] == ("hello", UUID(session_id))


async def test_expired_resuming_with_a_replace_in_flight_whose_actor_is_gone_fails(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, new_actor = await _continue_in_flight(service, repo, snapshots, engine, fake_port, fake_host)
    del fake_port.actors[new_actor]

    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.FAILED
    assert repo.open_binding(session_id) is None
    assert fake_port.count("create") == 0
    assert fake_host.calls == []


# --- the starting deadline ------------------------------------------------------------------------------------------


def _expire_start(engine, session_id: str) -> None:
    """Move the session's state clock past the start deadline."""
    past = utcnow() - timedelta(seconds=config.CODEMINIONS_START_DEADLINE_S + 60)
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(state_since=past))
        db.commit()


async def _starting(service, repo, fake_port, fake_host) -> tuple[str, str]:
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    assert repo.get(view.id).state == SessionState.STARTING
    _clear(fake_port, fake_host)
    return view.id, view.actor_name


async def test_expired_starting_deletes_the_actor_by_uid_ends_the_binding_and_fails(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _starting(service, repo, fake_port, fake_host)
    uid = repo.binding(session_id).actor_uid
    deleted = []
    original = fake_port.delete

    async def delete(name, uid=None):
        deleted.append((name, uid))
        await original(name, uid=uid)

    fake_port.delete = delete
    _expire_start(engine, session_id)

    assert await snapshots.settle(session_id) is True

    assert repo.get(session_id).state == SessionState.FAILED
    assert repo.open_binding(session_id) is None
    assert deleted == [(actor, uid)]
    assert actor not in fake_port.actors
    assert fake_port.count("create") == 0
    assert fake_host.calls == []


async def test_expired_starting_without_uid_deletes_by_name_and_counts_not_found_as_deleted(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session = repo.insert_session(user_id=USER.id, task="task", configuration={}, actor_name="cm-never-bound")
    _expire_start(engine, session.id)

    await snapshots.settle(session.id)

    assert repo.get(session.id).state == SessionState.FAILED
    assert repo.open_binding(session.id) is None
    assert fake_port.calls == [("delete", "cm-never-bound")]


async def test_expired_starting_with_a_failed_delete_stays_starting(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _starting(service, repo, fake_port, fake_host)
    fake_port.fail("delete", ProviderError("boom"))
    _expire_start(engine, session_id)

    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.STARTING
    assert repo.open_binding(session_id) is not None
    assert actor in fake_port.actors


async def test_a_continue_landing_right_after_a_settled_start_failure_keeps_its_new_binding_open(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _starting(service, repo, fake_port, fake_host)
    _expire_start(engine, session_id)
    _continue_right_after(repo, session_id, SessionState.FAILED)

    await snapshots.settle(session_id)

    assert actor not in fake_port.actors
    assert repo.open_binding(session_id).actor_name == "cm-continued"


async def test_starting_past_the_step_deadline_but_not_the_start_deadline_is_not_settled(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _starting(service, repo, fake_port, fake_host)
    _expire(engine, session_id)

    assert await snapshots.settle(session_id) is False

    assert repo.get(session_id).state == SessionState.STARTING
    assert fake_port.calls == []


# --- off the event loop (AR-8) --------------------------------------------------------------------------------------
# Only the settle pass is watched: the sync test setup still checks out connections on the loop.


async def test_a_settle_pass_over_an_expired_marker_keeps_db_work_off_the_loop(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _cancelled_in_backend(repo, fake_port, session_id, actor, SnapshotReason.SUSPEND, SessionState.SUSPENDING)
    _expire(engine, session_id)

    with watch_loop() as guard:
        assert await snapshots.settle(session_id) is True

    guard.assert_clean()
    assert repo.get(session_id).state == SessionState.SUSPENDED


@pytest.mark.parametrize("to_state", [SessionState.STOPPING, SessionState.RESUMING])
async def test_a_settle_pass_over_an_unmarked_expired_step_keeps_db_work_off_the_loop(
    to_state, service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    session = repo.get(session_id)
    assert repo.transition(session.id, session.version, [SessionState.WORK], to_state)
    _expire(engine, session_id)

    with watch_loop() as guard:
        assert await snapshots.settle(session_id) is True

    guard.assert_clean()
    assert repo.get(session_id).state in (SessionState.STOPPED, SessionState.WORK)
