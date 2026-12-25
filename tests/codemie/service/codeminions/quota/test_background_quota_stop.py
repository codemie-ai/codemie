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

"""Quota enforcement with background work (AC7, AC8, D4) and foreground grace (EPMCDME-19131 AC6)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel, select

from codemie.configs import config
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_quota_repository import add_usage
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository, RowEnd
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsOwnerLease,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    utcnow,
)
from codemie.rest_api.models.codeminions_quota import (
    CodeMinionsComputeUsage,
    CodeMinionsPendingAnswer,
    CodeMinionsQuotaNotice,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.channel.outbox import control_message_id
from codemie.service.codeminions.quota.policy import StopDecision, limits_for, period_start, stop_policy
from codemie.service.codeminions.sessions.events import make_status_recorder
from codemie.service.codeminions.sessions.reconcile import Reconciler
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
from codemie.service.codeminions.sessions.user_kinds import LIMIT_REASON
from tests.codemie.service.codeminions.sessions.conftest import (
    DrainingSnapshotEngine,
    fake_host,
    fake_port,
    fake_runtime,
    outbox_rows,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine

__all__ = ["fake_host", "fake_port", "fake_runtime"]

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
    CodeMinionsComputeUsage.__table__,
    CodeMinionsQuotaNotice.__table__,
    CodeMinionsPendingAnswer.__table__,
]
USER = User(id="u1", username="u1")
OTHER = User(id="u2", username="u2")
FLAG = "codemie.configs.customer_config.CustomerConfig.is_feature_enabled"
QUIET = 30
GRACE_S = 600
PROJECT = "p"
LIMITS = limits_for(PROJECT)
MONTH = period_start(datetime.now(UTC))
NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def flag_on():
    with patch(FLAG, return_value=True) as flag:
        yield flag


@pytest.fixture
def grace():
    with patch("codemie.service.codeminions.sessions.service.read_limit_stop_grace_seconds", return_value=GRACE_S):
        yield


@pytest.fixture
def engine():
    eng = constrained_sqlite_engine()
    SQLModel.metadata.create_all(eng, tables=TABLES)
    yield eng
    eng.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(
        engine=engine, recorder=make_status_recorder(CodeMinionsEventRepository(engine=engine))
    )


@pytest.fixture
def snapshots(repo, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host)


@pytest.fixture
def service(repo, fake_runtime, fake_host, snapshots):
    svc = CodeMinionsSessionService(repo, fake_runtime, fake_host, snapshots)
    snapshots.honour_stops_with(svc.honour_stop_intent)
    return svc


@pytest.fixture
def reconciler(repo, fake_runtime, snapshots, service):
    return Reconciler(repo, fake_runtime, snapshots, limit_stop=service.honour_stop_intent)


async def _in_work(service, repo, snapshots, engine, *, user=USER) -> tuple[str, str]:
    request = StartRequest("task", {"k": "v"}, template="tpl-a", project=PROJECT)
    view = await service.start(user, request)
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    row = repo.latest_snapshot(view.id, reason=SnapshotReason.PHASE_SWITCH)
    repo.set_row_state(row.id, SnapshotRowState.READY)
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == view.id)
            .values(state_since=utcnow() - timedelta(seconds=QUIET))
        )
        db.commit()
    return view.id, view.actor_name


def _event(engine, session_id: str, kind: str) -> None:
    events = CodeMinionsEventRepository(engine=engine)
    with events.unit_of_work() as db:
        row = events.insert_gateway_event_in(db, session_id, kind, {}, "2026-01-01T00:00:00Z")
        db.commit()
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSessionEvent)
            .where(CodeMinionsSessionEvent.id == row.id)
            .values(stored_at=utcnow() - timedelta(seconds=QUIET))
        )
        db.commit()


def _use(engine, seconds: float, *, user: str = "u1") -> None:
    with Session(engine) as db:
        add_usage(db, PROJECT, user, MONTH, "standard", seconds)
        db.commit()


def _set_background_hold(engine, session_id: str, held: bool) -> None:
    with Session(engine) as db:
        pos = db.get(CodeMinionsChannelPosition, session_id)
        if pos is None:
            db.add(
                CodeMinionsChannelPosition(
                    session_id=session_id,
                    generation=1,
                    stream="events",
                    stored_seq=0,
                    acked_seq=0,
                )
            )
        task = db.get(CodeMinionsBackgroundTask, (session_id, 1, "bg-hold-1"))
        if held:
            if task is None:
                db.add(
                    CodeMinionsBackgroundTask(
                        session_id=session_id, generation=1, task_id="bg-hold-1", task_kind="monitor", status="running"
                    )
                )
            else:
                task.status = "running"
        elif task is not None:
            task.status = "completed"
        db.commit()


@pytest.mark.asyncio
async def test_quota_force_stops_background_keeping_foreground_grace(
    grace, reconciler, service, repo, snapshots, engine
):
    # Pure policy checks: background work without foreground turn interrupts immediately;
    # foreground turn and STARTING wait for grace.
    work_in_grace = SimpleNamespace(state=SessionState.WORK, stop_requested_at=NOW - timedelta(seconds=10))
    work_no_stamp = SimpleNamespace(state=SessionState.WORK, stop_requested_at=None)
    starting_in_grace = SimpleNamespace(state=SessionState.STARTING, stop_requested_at=NOW - timedelta(seconds=10))

    assert stop_policy(work_in_grace, NOW, GRACE_S, False, False) == StopDecision.STOP_INTERRUPT
    assert stop_policy(work_no_stamp, NOW, GRACE_S, False, False) == StopDecision.STOP_INTERRUPT
    assert stop_policy(work_in_grace, NOW, GRACE_S, False, True) == StopDecision.WAIT
    assert stop_policy(starting_in_grace, NOW, GRACE_S, False, False) == StopDecision.WAIT

    # 1. Silent monitor after agent.turn_end (background_hold=True -> is_quiet=False, has_foreground_turn=False)
    #    routes immediately to STOP_INTERRUPT inside grace, with stop_background=True.
    bg_sid, bg_actor = await _in_work(service, repo, snapshots, engine)
    _event(engine, bg_sid, "user.message")
    _event(engine, bg_sid, "agent.turn_end")
    _set_background_hold(engine, bg_sid, True)

    # 2. Foreground turn in flight (user.message open & delivered -> is_quiet=False, has_foreground_turn=True)
    #    waits for foreground grace.
    fg_sid, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, fg_sid, "user.message")
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsOutboxMessage)
            .where(CodeMinionsOutboxMessage.session_id == fg_sid)
            .values(state="accepted")
        )
        db.commit()

    _use(engine, LIMITS.project_compute_seconds)
    await reconciler.run_pass()

    bg_session = repo.get(bg_sid)
    assert (bg_session.state, bg_session.stop_reason) == (SessionState.STOPPING, LIMIT_REASON)
    bg_interrupts = outbox_rows(engine, bg_sid, kind="session.interrupt")
    assert len(bg_interrupts) == 1
    assert bg_interrupts[0].payload == {"stop_background": True, "stop_reason": "quota_limit"}
    bg_checkpoints = [
        r
        for r in outbox_rows(engine, bg_sid, kind="session.checkpoint")
        if r.snapshot_id == bg_session.snapshot_in_progress
    ]
    assert len(bg_checkpoints) == 1
    assert bg_checkpoints[0].payload == {
        "reason": SnapshotReason.STOP.value,
        "stop_background": True,
        "stop_reason": "quota_limit",
    }

    fg_session = repo.get(fg_sid)
    assert (fg_session.state, fg_session.stop_requested_reason) == (SessionState.WORK, LIMIT_REASON)
    assert outbox_rows(engine, fg_sid, kind="session.interrupt") == []

    # 3. Forced background limit stop bypasses _abort_busy_limit_stop when busy and no retry fits.
    stop_row_id = bg_session.snapshot_in_progress
    expired_since = utcnow() - timedelta(seconds=config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S + 60)
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == bg_sid).values(step_since=expired_since))
        db.commit()

    with (
        patch.object(snapshots, "force_snapshot", new=AsyncMock(return_value=True)) as force,
        patch.object(snapshots, "_abort_busy_limit_stop", new=AsyncMock()) as abort,
    ):
        await snapshots.checkpoint_busy(bg_actor, control_message_id(stop_row_id))
        await snapshots.drain()

    force.assert_awaited()
    abort.assert_not_awaited()


@pytest.mark.asyncio
async def test_member_limit_sets_limit_scope_and_status_payload_sparing_others(
    grace, reconciler, service, repo, snapshots, engine
):
    mine, mine_actor = await _in_work(service, repo, snapshots, engine, user=USER)
    other, other_actor = await _in_work(service, repo, snapshots, engine, user=OTHER)
    for sid in (mine, other):
        _event(engine, sid, "agent.turn_end")

    # Exhaust member cap for u1 only
    _use(engine, LIMITS.member_compute_seconds, user="u1")
    await reconciler.run_pass()

    assert repo.get(mine).state == SessionState.STOPPING
    assert repo.get(mine).limit_scope == "member"
    assert repo.get(other).state == SessionState.WORK
    assert repo.get(other).limit_scope is None

    # Complete stop for u1 -> STOPPED, check session.status payload carries limit_scope="member"
    row_id = repo.get(mine).snapshot_in_progress
    repo.set_row_state(row_id, SnapshotRowState.READY)
    await snapshots.checkpoint_done(mine_actor)
    await snapshots.session_stopped(mine_actor)

    assert repo.get(mine).state == SessionState.STOPPED
    assert repo.get(mine).limit_scope == "member"
    with Session(engine) as db:
        events = db.exec(
            select(CodeMinionsSessionEvent).where(
                CodeMinionsSessionEvent.session_id == mine, CodeMinionsSessionEvent.kind == "session.status"
            )
        ).all()
    stopped_payloads = [e.payload for e in events if e.payload.get("status") == "stopped"]
    assert len(stopped_payloads) == 1
    assert stopped_payloads[0]["reason"] == LIMIT_REASON
    assert stopped_payloads[0]["limit_scope"] == "member"

    # Now exhaust project cap -> u2 gets limit_scope="project" and emits limit_scope="project" on STOPPED
    _use(engine, LIMITS.project_compute_seconds, user="u3")
    await reconciler.run_pass()

    assert repo.get(other).state == SessionState.STOPPING
    assert repo.get(other).limit_scope == "project"
    other_row_id = repo.get(other).snapshot_in_progress
    repo.set_row_state(other_row_id, SnapshotRowState.READY)
    await snapshots.checkpoint_done(other_actor)
    await snapshots.session_stopped(other_actor)

    with Session(engine) as db:
        other_events = db.exec(
            select(CodeMinionsSessionEvent).where(
                CodeMinionsSessionEvent.session_id == other, CodeMinionsSessionEvent.kind == "session.status"
            )
        ).all()
    other_stopped = [e.payload for e in other_events if e.payload.get("status") == "stopped"]
    assert len(other_stopped) == 1
    assert other_stopped[0]["reason"] == LIMIT_REASON
    assert other_stopped[0]["limit_scope"] == "project"


@pytest.mark.asyncio
async def test_limit_scope_clears_on_withdraw_abort_continue(grace, service, repo, snapshots, engine):
    sid_withdraw, _ = await _in_work(service, repo, snapshots, engine)
    sid_abort, _ = await _in_work(service, repo, snapshots, engine)
    sid_cont, cont_actor = await _in_work(service, repo, snapshots, engine)

    # 1. Withdraw: clear_limit_intent clears limit_scope
    assert repo.request_stop(sid_withdraw, LIMIT_REASON, limit_scope="member")
    assert repo.get(sid_withdraw).limit_scope == "member"
    assert repo.clear_limit_intent(sid_withdraw)
    assert repo.get(sid_withdraw).limit_scope is None
    assert repo.get(sid_withdraw).stop_requested_reason is None

    # 2. Abort: end_step(STOPPING -> WORK) clears limit_scope
    _event(engine, sid_abort, "agent.turn_end")
    _use(engine, LIMITS.project_compute_seconds)
    assert repo.request_stop(sid_abort, LIMIT_REASON, limit_scope="project")
    await service.honour_stop_intent(sid_abort)
    stopping = repo.get(sid_abort)
    assert (stopping.state, stopping.limit_scope) == (SessionState.STOPPING, "project")
    assert repo.end_step(
        sid_abort,
        stopping.step_message_id,
        SessionState.WORK,
        RowEnd(stopping.snapshot_in_progress, SnapshotRowState.FAILED),
    )
    after_abort = repo.get(sid_abort)
    assert after_abort.state == SessionState.WORK
    assert after_abort.stop_reason is None
    assert after_abort.limit_scope is None

    # 3. Continue: STOPPED -> RESUMING clears limit_scope
    _event(engine, sid_cont, "agent.turn_end")
    assert repo.request_stop(sid_cont, LIMIT_REASON, limit_scope="project")
    await service.honour_stop_intent(sid_cont)
    cont_row_id = repo.get(sid_cont).snapshot_in_progress
    repo.set_row_state(cont_row_id, SnapshotRowState.READY)
    await snapshots.checkpoint_done(cont_actor)
    await snapshots.session_stopped(cont_actor)
    stopped = repo.get(sid_cont)
    assert (stopped.state, stopped.limit_scope) == (SessionState.STOPPED, "project")

    # Simulate continue transition STOPPED -> RESUMING (admit bypassed for this unit check)
    assert repo.transition(
        sid_cont,
        stopped.version,
        [SessionState.STOPPED],
        SessionState.RESUMING,
        admit=lambda *_args: None,
        continue_until=None,
    )
    resuming = repo.get(sid_cont)
    assert resuming.state == SessionState.RESUMING
    assert resuming.limit_scope is None

    # 4. Transition to FAILED clears stale limit_scope (CR-009)
    assert repo.request_stop(sid_withdraw, LIMIT_REASON, limit_scope="member")
    assert repo.get(sid_withdraw).limit_scope == "member"
    row_fail = repo.get(sid_withdraw)
    assert repo.transition(
        sid_withdraw, row_fail.version, [SessionState.WORK], SessionState.FAILED, failure_reason="sandbox_failed"
    )
    failed = repo.get(sid_withdraw)
    assert failed.state == SessionState.FAILED
    assert failed.limit_scope is None
