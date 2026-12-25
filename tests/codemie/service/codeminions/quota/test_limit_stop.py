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

"""The limit stop (AC6, AC7, AC8): a session in an exhausted scope takes no new turn and is stopped with reason
``limit`` through the ordinary stop snapshot (no ``session.interrupt``); idle and waiting sessions stop at once, one
mid-turn when its turn is over, and a failed attempt keeps the slot and the refusal for the next pass."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel, select

from codemie.configs import config
from codemie.configs.codeminions_limits import read_limit_stop_grace_seconds
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.repository.codeminions_quota_repository import add_usage
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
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
    SessionPhase,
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
from codemie.service.codeminions.quota.admission import gate
from codemie.service.codeminions.quota.enforcement import (
    exhausted_session_ids,
    still_exhausted,
    stop_exhausted,
    turn_refusal,
)
from codemie.service.codeminions.quota.policy import (
    LIMIT_PENDING_MARGIN_SECONDS,
    SizeFactors,
    holds_slot,
    limits_for,
    period_start,
)
from codemie.service.codeminions.sessions.events import make_status_recorder
from codemie.service.codeminions.channel.content import MessageContent
from codemie.service.codeminions.sessions.messages import SessionMessages
from codemie.service.codeminions.sessions.reconcile import Reconciler
from codemie.service.codeminions.sessions.refusals import MemberQuota, ProjectQuota, QuestionClosed
from codemie.service.codeminions.sessions.user_kinds import LIMIT_REASON
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
from codemie.service.codeminions.sessions.stop_tags import _retained
from codemie.service.codeminions_chat.chat_projection import platform_note
from tests.codemie.service.codeminions.sessions.conftest import (
    DrainingSnapshotEngine,
    fake_host,
    fake_port,
    fake_runtime,
    outbox_rows,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine

__all__ = ["fake_host", "fake_port", "fake_runtime"]  # fixtures of the sessions conftest, used here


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
FLAG = "codemie.configs.customer_config.CustomerConfig.is_feature_enabled"
QUIET = 30  # seconds the newest event is old (any positive age passes the unbounded idle read)
PROJECT = "p"
LIMITS = limits_for(PROJECT)
MONTH = period_start(datetime.now(UTC))
DOUBLED = "codemie.service.codeminions.quota.usage.size_factors"


@pytest.fixture(autouse=True)
def flag_on():
    with patch(FLAG, return_value=True) as flag:
        yield flag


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
def snapshots(repo, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host)


@pytest.fixture
def service(repo, fake_runtime, fake_host, snapshots):
    service = CodeMinionsSessionService(repo, fake_runtime, fake_host, snapshots)
    snapshots.honour_stops_with(service.honour_stop_intent)
    return service


@pytest.fixture
def reconciler(repo, fake_runtime, snapshots, service):
    return Reconciler(repo, fake_runtime, snapshots, limit_stop=service.honour_stop_intent)


async def _in_work(service, repo, snapshots, engine, *, user=USER) -> tuple[str, str]:
    """A ``work`` session of ``PROJECT`` with no live step, in ``work`` for a while."""
    request = StartRequest("task", {"k": "v"}, template="tpl-a", project=PROJECT)
    view = await service.start(user, request)
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    assert repo.get(view.id).state == SessionState.WORK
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


def _use(engine, seconds: float, *, user: str = "u1", month: datetime = MONTH) -> None:
    with Session(engine) as db:
        add_usage(db, PROJECT, user, month, "standard", seconds)
        db.commit()


def _interrupts(engine, session_id: str) -> list:
    return outbox_rows(engine, session_id, kind="session.interrupt")


# --- idle and waiting sessions stop at once -------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kinds", [("user.message", "agent.turn_end"), ("user.message", "agent.question")])
async def test_idle_or_waiting_session_stops_at_once_with_reason_limit(
    kinds, reconciler, service, repo, snapshots, engine
):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    for kind in kinds:
        _event(engine, session_id, kind)
    _use(engine, LIMITS.project_compute_seconds)

    await reconciler.run_pass()

    session = repo.get(session_id)
    assert (session.state, session.stop_reason) == (SessionState.STOPPING, LIMIT_REASON)
    assert session.step_kind == "session.checkpoint"
    assert _interrupts(engine, session_id) == []


@pytest.mark.asyncio
async def test_member_cap_stops_only_that_members_sessions(reconciler, service, repo, snapshots, engine):
    mine, _ = await _in_work(service, repo, snapshots, engine)
    other, _ = await _in_work(service, repo, snapshots, engine, user=User(id="u2", username="u2"))
    for session_id in (mine, other):
        _event(engine, session_id, "agent.turn_end")
    _use(engine, LIMITS.member_compute_seconds)

    await reconciler.run_pass()

    assert repo.get(mine).state == SessionState.STOPPING
    assert repo.get(other).state == SessionState.WORK


@pytest.mark.asyncio
async def test_a_scope_under_its_cap_stops_nothing(reconciler, service, repo, snapshots, engine):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "agent.turn_end")
    _use(engine, LIMITS.member_compute_seconds - 1)

    await reconciler.run_pass()

    session = repo.get(session_id)
    assert (session.state, session.stop_requested_reason) == (SessionState.WORK, None)


# --- mid-turn: refuse new turns, stop once the turn is over ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_session_mid_turn_refuses_turns_and_stops_on_the_next_pass_without_an_interrupt(
    reconciler, service, repo, snapshots, engine
):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "user.message")  # a turn is owed: not quiet
    _use(engine, LIMITS.project_compute_seconds)

    await reconciler.run_pass()

    session = repo.get(session_id)
    assert (session.state, session.stop_requested_reason) == (SessionState.WORK, LIMIT_REASON)
    assert isinstance(turn_refusal(session, engine=engine), ProjectQuota)

    _event(engine, session_id, "agent.turn_end")  # the turn ends
    await reconciler.run_pass()

    session = repo.get(session_id)
    assert (session.state, session.stop_reason) == (SessionState.STOPPING, LIMIT_REASON)
    assert _interrupts(engine, session_id) == []


def test_turn_refusal_names_the_scope_and_skips_a_session_without_a_project(engine):
    member = CodeMinionsSession(user_id="u1", task="t", project=PROJECT, size="standard")
    assert turn_refusal(member, engine=engine) is None
    _use(engine, LIMITS.member_compute_seconds)
    assert isinstance(turn_refusal(member, engine=engine), MemberQuota)
    assert turn_refusal(CodeMinionsSession(user_id="u2", task="t", project=PROJECT), engine=engine) is None
    assert turn_refusal(CodeMinionsSession(user_id="u1", task="t"), engine=engine) is None
    _use(engine, LIMITS.project_compute_seconds, user="u3")
    assert isinstance(
        turn_refusal(CodeMinionsSession(user_id="u2", task="t", project=PROJECT), engine=engine), ProjectQuota
    )


def test_stored_seconds_are_read_with_the_size_coefficient(engine):
    _use(engine, LIMITS.member_compute_seconds * 0.6)
    with Session(engine) as db:
        row = CodeMinionsSession(
            user_id="u1", task="t", project=PROJECT, size="standard", state=SessionState.WORK, phase=SessionPhase.WORK
        )
        db.add(row)
        db.commit()
        session_id = row.id
    member = CodeMinionsSession(user_id="u1", task="t", project=PROJECT, size="standard")
    now = datetime.now(UTC)

    def exhausted() -> list[str]:
        with Session(engine) as db:
            return exhausted_session_ids(db, now)

    assert turn_refusal(member, engine=engine) is None
    assert exhausted() == []
    with patch(DOUBLED, return_value=SizeFactors(compute_coefficient=2, concurrency_weight=1)):
        assert isinstance(turn_refusal(member, engine=engine), MemberQuota)
        assert exhausted() == [session_id]


@pytest.mark.asyncio
async def test_last_month_usage_does_not_exhaust_this_month(engine):
    _use(engine, LIMITS.project_compute_seconds, month=MONTH - timedelta(days=1))
    with Session(engine) as db:
        assert exhausted_session_ids(db, datetime.now(UTC)) == []
    assert turn_refusal(CodeMinionsSession(user_id="u1", task="t", project=PROJECT), engine=engine) is None


# --- busy and failing checkpoints -----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_busy_checkpoint_of_the_limit_stop_is_retried(reconciler, service, repo, snapshots, engine):
    from codemie.service.codeminions.channel.outbox import control_message_id

    session_id, actor = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "agent.turn_end")
    _use(engine, LIMITS.project_compute_seconds)
    await reconciler.run_pass()
    stop_row_id = repo.get(session_id).snapshot_in_progress

    await snapshots.checkpoint_busy(actor, control_message_id(stop_row_id))
    await snapshots.drain()

    checkpoints = [
        r for r in outbox_rows(engine, session_id, kind="session.checkpoint") if r.snapshot_id == stop_row_id
    ]
    assert len(checkpoints) == 2  # the first and its retry
    session = repo.get(session_id)
    assert (session.state, session.stop_reason) == (SessionState.STOPPING, LIMIT_REASON)
    assert _interrupts(engine, session_id) == []


@pytest.mark.asyncio
async def test_a_limit_intent_on_a_work_session_with_a_turn_in_flight_is_not_honoured(service, repo, snapshots, engine):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "user.message")  # a turn is owed: not quiet
    assert repo.request_stop(session_id, LIMIT_REASON)

    await service.honour_stop_intent(session_id)

    session = repo.get(session_id)
    assert (session.state, session.stop_requested_reason) == (SessionState.WORK, LIMIT_REASON)


@pytest.mark.asyncio
async def test_a_limit_intent_on_a_quiet_work_session_is_honoured(service, repo, snapshots, engine):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "agent.turn_end")
    _use(engine, LIMITS.project_compute_seconds)
    assert repo.request_stop(session_id, LIMIT_REASON)

    await service.honour_stop_intent(session_id)

    assert repo.get(session_id).state == SessionState.STOPPING


@pytest.mark.asyncio
async def test_a_busy_limit_stop_goes_back_to_work_with_its_intent_and_is_never_forced(
    reconciler, service, repo, snapshots, engine
):
    from unittest.mock import AsyncMock

    from codemie.service.codeminions.channel.outbox import control_message_id

    session_id, actor = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "agent.turn_end")
    _use(engine, LIMITS.project_compute_seconds)
    await reconciler.run_pass()
    stop_row_id = repo.get(session_id).snapshot_in_progress
    _event(engine, session_id, "user.message")  # the agent took a turn meanwhile: not quiet
    since = utcnow() - timedelta(seconds=config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S + 60)
    with Session(engine) as db:  # no retry fits any more
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(step_since=since))
        db.commit()

    with patch.object(snapshots, "force_snapshot", new=AsyncMock()) as force:
        await snapshots.checkpoint_busy(actor, control_message_id(stop_row_id))
        await snapshots.drain()

    force.assert_not_called()
    session = repo.get(session_id)
    assert (session.state, session.stop_requested_reason) == (SessionState.WORK, LIMIT_REASON)
    assert (session.step_kind, session.snapshot_in_progress) == (None, None)


@pytest.mark.asyncio
async def test_a_limit_intent_pending_for_many_passes_inside_the_grace_logs_no_warning(
    repo, service, fake_runtime, snapshots, engine
):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "user.message")  # never quiet: the intent stays pending
    _use(engine, LIMITS.project_compute_seconds)
    reconciler = Reconciler(repo, fake_runtime, snapshots, limit_stop=service.honour_stop_intent)

    with patch("codemie.service.codeminions.sessions.reconcile.logger") as log:
        for _ in range(10):
            await reconciler.run_pass()

    assert repo.get(session_id).stop_requested_reason == LIMIT_REASON
    assert not [c for c in log.warning.call_args_list if session_id in str(c)]


@pytest.mark.asyncio
async def test_a_limit_intent_pending_past_the_grace_plus_margin_logs_a_warning(
    repo, service, fake_runtime, snapshots, engine
):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "user.message")  # never quiet: the intent stays pending
    _use(engine, LIMITS.project_compute_seconds)
    reconciler = Reconciler(repo, fake_runtime, snapshots, limit_stop=service.honour_stop_intent)
    await reconciler.run_pass()  # records the intent and stamps its clock
    assert repo.get(session_id).stop_requested_at is not None
    grace_s = read_limit_stop_grace_seconds()

    with patch("codemie.service.codeminions.sessions.reconcile.logger") as log:
        _backdate_stop_requested_at(engine, session_id, grace_s + LIMIT_PENDING_MARGIN_SECONDS - 5)
        await reconciler._count_pending_limits([session_id])
        assert not [c for c in log.warning.call_args_list if session_id in str(c)]
        _backdate_stop_requested_at(engine, session_id, grace_s + LIMIT_PENDING_MARGIN_SECONDS + 5)
        await reconciler._count_pending_limits([session_id])

    assert [c for c in log.warning.call_args_list if session_id in str(c)]


def _backdate_stop_requested_at(engine, session_id: str, seconds: float) -> None:
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == session_id)
            .values(stop_requested_at=utcnow() - timedelta(seconds=seconds))
        )
        db.commit()


@pytest.mark.asyncio
async def test_a_failing_stop_keeps_the_slot_and_the_refusal_and_is_retried_next_pass(
    repo, service, fake_runtime, snapshots, engine
):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "agent.turn_end")
    _use(engine, LIMITS.project_compute_seconds)
    calls: list[str] = []
    real = snapshots.settle

    async def flaky(sid: str, *args, **kwargs):
        calls.append(sid)
        if len(calls) == 1:
            raise RuntimeError("checkpoint could not be sent")
        return await real(sid, *args, **kwargs)

    reconciler = Reconciler(repo, fake_runtime, snapshots, limit_stop=service.honour_stop_intent)

    with patch.object(snapshots, "settle", new=flaky):
        await reconciler.run_pass()

    session = repo.get(session_id)
    assert (session.state, session.stop_requested_reason) == (SessionState.WORK, LIMIT_REASON)
    assert holds_slot(session.state, repo.open_binding(session_id) is not None)
    assert isinstance(turn_refusal(session, engine=engine), ProjectQuota)
    with patch.object(snapshots, "settle", new=flaky):
        await reconciler.run_pass()  # the stop intents step honours the recorded intent again

    assert repo.get(session_id).state == SessionState.STOPPING
    assert len(calls) >= 1


@pytest.mark.asyncio
async def test_an_attempt_past_the_step_deadline_is_logged_and_leaves_the_intent(
    repo, service, fake_runtime, snapshots, engine, monkeypatch
):
    import asyncio

    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "agent.turn_end")
    _use(engine, LIMITS.project_compute_seconds)
    monkeypatch.setattr(config, "CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S", 0.01)

    async def hangs(_sid: str, *args, **kwargs) -> None:
        await asyncio.sleep(5)

    with patch.object(snapshots, "settle", new=hangs):
        await Reconciler(repo, fake_runtime, snapshots, limit_stop=service.honour_stop_intent).run_pass()

    session = repo.get(session_id)
    assert (session.state, session.stop_requested_reason) == (SessionState.WORK, LIMIT_REASON)


# --- what the owner sees, retention and the next month --------------------------------------------------------------


def test_platform_note_tells_the_owner_why_a_limit_stop_happened():
    note = platform_note({"status": "stopped", "reason": "limit", "continue_until": "2027-01-10T00:00:00Z"})
    assert "compute limit" in note
    assert "2027-01-10T00:00:00Z" in note
    assert platform_note({"status": "stopped", "reason": "limit"}).startswith("The session was stopped")


@pytest.mark.parametrize("state", [SessionState.STOPPED, SessionState.FAILED])
def test_retention_treats_limit_like_any_other_stop_reason(state):
    session = CodeMinionsSession(user_id="u", task="t", state=state, stop_reason=LIMIT_REASON, size="standard")
    assert _retained(session) is True


@pytest.mark.asyncio
async def test_the_limit_stopped_event_carries_the_reason(reconciler, service, repo, snapshots, engine, fake_port):
    from sqlmodel import select

    session_id, actor = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "agent.turn_end")
    _use(engine, LIMITS.project_compute_seconds)
    await reconciler.run_pass()

    row_id = repo.get(session_id).snapshot_in_progress
    repo.set_row_state(row_id, SnapshotRowState.READY)
    await snapshots.checkpoint_done(actor)
    await snapshots.session_stopped(actor)

    session = repo.get(session_id)
    assert (session.state, session.stop_reason) == (SessionState.STOPPED, LIMIT_REASON)
    with Session(engine) as db:
        events = db.exec(
            select(CodeMinionsSessionEvent).where(
                CodeMinionsSessionEvent.session_id == session_id, CodeMinionsSessionEvent.kind == "session.status"
            )
        ).all()
    stopped = [e.payload for e in events if e.payload.get("status") == "stopped"]
    assert [p.get("reason") for p in stopped] == ["limit"]


@pytest.mark.asyncio
async def test_continue_after_a_new_utc_month_is_admitted(engine):
    _use(engine, LIMITS.project_compute_seconds)
    stopped = CodeMinionsSession(
        size="standard", user_id="u1", task="t", project=PROJECT, state=SessionState.STOPPED, stop_reason="limit"
    )
    this_month = datetime.now(UTC)
    next_month = (MONTH + timedelta(days=40)).replace(day=1)
    with Session(engine) as db:
        with pytest.raises(ProjectQuota):
            gate(db, stopped, this_month)
        gate(db, stopped, next_month)  # a new UTC month: usage is under the cap again


@pytest.mark.asyncio
async def test_a_message_to_an_exhausted_scope_is_refused_and_an_answer_is_not(
    service, repo, snapshots, engine, fake_host
):
    messages = SessionMessages(repo, CodeMinionsEventRepository(engine=engine), service, fake_host)
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _use(engine, LIMITS.project_compute_seconds)

    with pytest.raises(ProjectQuota):
        await messages.send_message(session_id, MessageContent.of_text("more work"), record=True)
    with pytest.raises(QuestionClosed):  # the answer passes the quota check and meets the question check
        await messages.send_answer(session_id, "q-1", "yes", record=True)


# --- the accrual seams: a start sets the cursor, a transition clears it, the reconcile quota step accrues -----------


def _backdate_cursor(engine, session_id: str, seconds: int) -> None:
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == session_id)
            .values(usage_cursor=utcnow() - timedelta(seconds=seconds))
        )
        db.commit()


def _used(engine) -> float:
    with Session(engine) as db:
        return sum(float(row.seconds) for row in db.exec(select(CodeMinionsComputeUsage)).all())


@pytest.mark.asyncio
async def test_a_start_sets_the_usage_cursor_and_leaving_the_compute_states_through_transition_writes_usage_and_clears_it(
    service, repo, snapshots, engine
):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    assert repo.get(session_id).usage_cursor is not None

    _backdate_cursor(engine, session_id, 100)
    session = repo.get(session_id)
    assert repo.transition(session_id, session.version, [SessionState.WORK], SessionState.FAILED)

    assert repo.get(session_id).usage_cursor is None
    assert 99 <= _used(engine) <= 200


@pytest.mark.asyncio
async def test_the_reconcile_quota_step_accrues_clears_a_finished_cursor_and_warns(
    reconciler, service, repo, snapshots, engine
):
    running, _ = await _in_work(service, repo, snapshots, engine)
    ended, _ = await _in_work(service, repo, snapshots, engine, user=User(id="u2", username="u2"))
    for session_id in (running, ended):
        _backdate_cursor(engine, session_id, 100)
    with patch("codemie.service.codeminions.sessions.reconcile.warn_quota") as warn:
        await reconciler.run_pass()
    warn.assert_called_once()
    assert repo.get(running).usage_cursor is not None
    assert _used(engine) >= 99

    with Session(engine) as db:  # a binding that ended outside ``transition``
        db.exec(update(CodeMinionsBinding).where(CodeMinionsBinding.session_id == ended).values(ended_at=utcnow()))
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == ended).values(state=SessionState.SUSPENDED))
        db.commit()

    with patch("codemie.service.codeminions.sessions.reconcile.warn_quota"):
        await reconciler._quota(None)  # the step alone: the pass would recover the lost actor first
    assert repo.get(ended).usage_cursor is None
    assert _used(engine) >= 199


@pytest.mark.asyncio
async def test_a_failed_pending_answer_apply_is_retried_then_surfaced(service, monkeypatch):
    monkeypatch.setattr("codemie.service.codeminions.sessions.service._APPLY_RETRY_DELAY_S", 0)
    calls = []

    def flaky(session_id):
        calls.append(session_id)
        if len(calls) < 3:
            raise RuntimeError("db down")
        return 0

    monkeypatch.setattr(service, "_write_pending_answers", flaky)
    await service.apply_pending_answers("s-1")
    assert len(calls) == 3

    def broken(session_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(service, "_write_pending_answers", broken)
    with pytest.raises(RuntimeError):
        await service.apply_pending_answers("s-1")


# --- suspended sessions of an exhausted scope -----------------------------------------------------------------------


async def _suspended(service, repo, snapshots, engine) -> tuple[str, str]:
    """A ``suspended`` session of ``PROJECT`` with its suspend snapshot, quiet for a while."""
    session_id, actor = await _in_work(service, repo, snapshots, engine)
    await service.suspend(session_id)
    await snapshots.checkpoint_done(actor)
    assert repo.get(session_id).state == SessionState.SUSPENDED
    return session_id, actor


@pytest.mark.asyncio
async def test_exhausted_suspended_session_is_stopped_with_limit_without_a_wake(
    reconciler, service, repo, snapshots, engine, fake_port
):
    session_id, _ = await _suspended(service, repo, snapshots, engine)
    calls_before = len(fake_port.calls)
    _use(engine, LIMITS.project_compute_seconds)

    with Session(engine) as db:
        assert exhausted_session_ids(db, utcnow()) == [session_id]
    await reconciler.run_pass()

    session = repo.get(session_id)
    assert (session.state, session.stop_reason) == (SessionState.STOPPED, LIMIT_REASON)
    assert [call for call in fake_port.calls[calls_before:] if call[0] == "resume"] == []


@pytest.mark.asyncio
async def test_suspending_session_of_an_exhausted_scope_is_listed_for_a_record_only_intent(
    service, repo, snapshots, engine
):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    await service.suspend(session_id)
    assert repo.get(session_id).state == SessionState.SUSPENDING
    _use(engine, LIMITS.project_compute_seconds)

    with Session(engine) as db:
        assert exhausted_session_ids(db, utcnow()) == [session_id]


@pytest.mark.asyncio
async def test_suspended_session_without_a_suspend_snapshot_is_skipped_not_stopped(
    reconciler, service, repo, snapshots, engine
):
    session_id, _ = await _suspended(service, repo, snapshots, engine)
    with Session(engine) as db:
        for row in db.exec(
            select(CodeMinionsSessionSnapshot).where(CodeMinionsSessionSnapshot.session_id == session_id)
        ):
            if row.reason == SnapshotReason.SUSPEND:
                db.delete(row)
        db.commit()
    _use(engine, LIMITS.project_compute_seconds)

    await reconciler.run_pass()

    session = repo.get(session_id)
    assert session.state == SessionState.SUSPENDED
    assert session.stop_requested_reason is None


# --- the kept answer is replayed after the files (AC2) -----------------------------------------------------------


SID9 = "00000000-0000-0000-0000-000000000009"


class _RowHost:
    """A host that writes the real outbox row of ``enqueue_in`` (the shared fake writes none) and delivers nothing."""

    def enqueue_in(self, db, session_id, kind, payload):
        message_id = str(uuid4())
        outbox_repo.insert_message(db, str(session_id), message_id, kind, payload)
        return message_id

    async def deliver(self, session_id):
        return None


async def _continue_with_a_kept_answer(service, engine, fake_host, **options):
    """A limit-stopped session with a kept answer, continued by ``_continue_from_stop`` (the sandbox restore itself
    replaced by a stub); the outbox kinds written so far, in insertion order."""
    with Session(engine) as db:
        row = CodeMinionsSession(
            id=SID9, user_id="u1", task="t", state=SessionState.STOPPED, stop_reason="limit", size="standard"
        )
        db.add(row)
        db.add(CodeMinionsPendingAnswer(session_id=SID9, question_id="q-1", question_text="Which?", answer="prod"))
        db.commit()
        db.refresh(row)
    ready = SimpleNamespace(state=SnapshotRowState.READY)
    service._host = _RowHost()
    with (
        patch.object(service._repo, "continue_source", return_value=ready),
        patch.object(service, "_require_served_version"),
        patch.object(service, "_replace_from", AsyncMock(return_value=None)),
    ):
        await service._continue_from_stop(row, **options)
    return row


def _kinds(engine) -> list[str]:
    return [row.kind for row in outbox_rows(engine, SID9)]


@pytest.mark.asyncio
async def test_a_plain_continue_replays_the_kept_answer(service, engine, fake_host):
    await _continue_with_a_kept_answer(service, engine, fake_host)

    assert _kinds(engine) == ["session.message"]


@pytest.mark.asyncio
async def test_a_continue_without_the_replay_puts_the_files_rows_before_the_answer_row(service, engine, fake_host):
    await _continue_with_a_kept_answer(service, engine, fake_host, apply_answers=False)
    assert _kinds(engine) == []  # nothing replayed yet

    with Session(engine) as db:  # the chat's file delivery writes its put rows now
        service._host.enqueue_in(db, SID9, "session.put", {"path": "a.txt"})
        db.commit()
    await service.apply_pending_answers(SID9)

    assert _kinds(engine) == ["session.put", "session.message"]


# --- grace: a busy session finishes its turn within the grace, then is interrupted ----------------------------------

GRACE_S = 600


def _stamp_intent(engine, session_id: str, at: datetime) -> None:
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(stop_requested_at=at))
        db.commit()


@pytest.fixture
def grace():
    with patch(
        "codemie.service.codeminions.sessions.service.read_limit_stop_grace_seconds", return_value=GRACE_S
    ) as read:
        yield read


@pytest.mark.asyncio
async def test_a_busy_session_within_the_grace_stays_in_work_and_is_not_interrupted(
    grace, service, repo, snapshots, engine
):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "user.message")  # busy
    _use(engine, LIMITS.project_compute_seconds)
    assert repo.request_stop(session_id, LIMIT_REASON)
    _stamp_intent(engine, session_id, utcnow() - timedelta(seconds=GRACE_S - 60))

    await service.honour_stop_intent(session_id)

    session = repo.get(session_id)
    assert (session.state, session.stop_requested_reason) == (SessionState.WORK, LIMIT_REASON)
    assert _interrupts(engine, session_id) == []


@pytest.mark.asyncio
async def test_an_intent_with_no_clock_is_stamped_at_first_sight_and_waits(grace, service, repo, snapshots, engine):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "user.message")
    _use(engine, LIMITS.project_compute_seconds)
    assert repo.request_stop(session_id, LIMIT_REASON)
    _stamp_intent(engine, session_id, None)

    await service.honour_stop_intent(session_id)

    session = repo.get(session_id)
    assert session.stop_requested_at is not None
    assert session.state == SessionState.WORK
    assert grace.call_count == 1


@pytest.mark.asyncio
async def test_a_busy_session_past_the_grace_is_interrupted_before_its_checkpoint(
    grace, service, repo, snapshots, engine
):
    from codemie.service.codeminions.channel.outbox import control_message_id

    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "user.message")
    _use(engine, LIMITS.project_compute_seconds)
    assert repo.request_stop(session_id, LIMIT_REASON)
    _stamp_intent(engine, session_id, utcnow() - timedelta(seconds=GRACE_S + 60))

    await service.honour_stop_intent(session_id)

    session = repo.get(session_id)
    assert (session.state, session.stop_reason) == (SessionState.STOPPING, LIMIT_REASON)
    interrupts = _interrupts(engine, session_id)
    checkpoints = outbox_rows(engine, session_id, kind="session.checkpoint")
    assert len(interrupts) == 1
    assert interrupts[0].ordinal < checkpoints[-1].ordinal
    assert repo.has_interrupt(session_id, control_message_id(session.snapshot_in_progress))


@pytest.mark.asyncio
async def test_past_the_grace_with_the_cap_restored_clears_the_intent_and_sends_nothing(
    grace, service, repo, snapshots, engine
):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "user.message")  # no usage: the scope is under its cap
    assert repo.request_stop(session_id, LIMIT_REASON)
    _stamp_intent(engine, session_id, utcnow() - timedelta(seconds=GRACE_S + 60))

    await service.honour_stop_intent(session_id)

    session = repo.get(session_id)
    assert (session.state, session.stop_requested_reason, session.stop_requested_at) == (SessionState.WORK, None, None)
    assert _interrupts(engine, session_id) == []
    assert session.step_kind is None


@pytest.mark.asyncio
async def test_a_quiet_session_stops_at_once_inside_the_grace_without_an_interrupt(
    grace, service, repo, snapshots, engine
):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "agent.turn_end")
    _use(engine, LIMITS.project_compute_seconds)
    assert repo.request_stop(session_id, LIMIT_REASON)

    await service.honour_stop_intent(session_id)

    assert repo.get(session_id).state == SessionState.STOPPING
    assert _interrupts(engine, session_id) == []


# --- transient states: the intent is recorded, nothing is stopped ----------------------------------------------------


def _force_state(engine, session_id: str, state: SessionState) -> None:
    with Session(engine) as db:
        values = {"state": state, **({"phase": SessionPhase.SETUP} if state == SessionState.STARTING else {})}
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(**values))
        db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [SessionState.STARTING, SessionState.RESUMING, SessionState.SUSPENDING])
async def test_a_transient_session_over_the_cap_records_the_limit_intent_and_is_not_stopped(
    state, service, repo, snapshots, engine
):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _force_state(engine, session_id, state)
    _use(engine, LIMITS.project_compute_seconds)

    handled = await stop_exhausted(repo)

    session = repo.get(session_id)
    assert handled == [session_id]
    assert (session.state, session.stop_requested_reason) == (state, LIMIT_REASON)
    assert session.stop_requested_at is not None


@pytest.mark.asyncio
async def test_a_transient_intent_whose_cap_is_lifted_before_honouring_does_not_stop(service, repo, snapshots, engine):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _force_state(engine, session_id, SessionState.RESUMING)
    _use(engine, LIMITS.project_compute_seconds)
    await stop_exhausted(repo)
    _use(engine, -LIMITS.project_compute_seconds)  # the cap is lifted

    handled = await stop_exhausted(repo)

    assert handled == []
    await service.honour_stop_intent(session_id)  # a resuming session is no state a stop runs from
    assert repo.get(session_id).state == SessionState.RESUMING


# --- the limit step records, the budgeted stop_intents step honours ----------------------------------------------------


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _slow_settle(snapshots, clock: _FakeClock, seconds: float, settled: list[str]):
    """``snapshots.settle`` that spends ``seconds`` of the fake clock per session and records which it settled."""
    real = snapshots.settle

    async def settle(session_id: str, *args, **kwargs):
        settled.append(session_id)
        clock.now += seconds
        return await real(session_id, *args, **kwargs)

    return settle


@pytest.mark.asyncio
async def test_stop_exhausted_records_the_intent_and_honours_none(service, repo, snapshots, engine):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "agent.turn_end")  # quiet: the old step would have stopped it
    _use(engine, LIMITS.project_compute_seconds)

    recorded = await stop_exhausted(repo)

    session = repo.get(session_id)
    assert recorded == [session_id]
    assert (session.state, session.stop_requested_reason) == (SessionState.WORK, LIMIT_REASON)


@pytest.mark.asyncio
async def test_the_limit_step_honours_none_and_stop_intents_honours_the_intent_after_it(
    reconciler, service, repo, snapshots, engine
):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "agent.turn_end")
    _use(engine, LIMITS.project_compute_seconds)
    settled: list[str] = []
    real = snapshots.settle

    async def watching(sid: str, *args, **kwargs):
        settled.append(sid)
        assert repo.get(sid).stop_requested_reason == LIMIT_REASON  # recorded by the limit step before
        return await real(sid, *args, **kwargs)

    with patch.object(snapshots, "settle", new=watching):
        await reconciler._limit(None)
        assert (repo.get(session_id).state, settled) == (SessionState.WORK, [])
        await reconciler._stop_intents(None)

    assert repo.get(session_id).state == SessionState.STOPPING
    assert settled == [session_id]


@pytest.mark.asyncio
async def test_stop_intents_starts_no_new_stop_once_the_budget_is_spent_and_the_rest_wait_for_the_next_call(
    repo, service, fake_runtime, snapshots, engine
):
    ids = [(await _in_work(service, repo, snapshots, engine))[0] for _ in range(3)]
    for session_id in ids:
        _event(engine, session_id, "agent.turn_end")
        assert repo.request_stop(session_id, LIMIT_REASON)
    _use(engine, LIMITS.project_compute_seconds)
    clock = _FakeClock()
    settled: list[str] = []
    reconciler = Reconciler(repo, fake_runtime, snapshots, limit_stop=service.honour_stop_intent, clock=clock)
    with patch.object(snapshots, "settle", new=_slow_settle(snapshots, clock, 60.0, settled)):
        with patch("codemie.service.codeminions.sessions.reconcile.LIMIT_STOP_BUDGET_S", 100.0):
            reconciler = Reconciler(repo, fake_runtime, snapshots, limit_stop=service.honour_stop_intent, clock=clock)
            await reconciler._stop_intents(None)
            assert len(settled) == 2  # started at 0 s and 60 s; at 120 s the budget (100 s) was spent
            deferred = [sid for sid in ids if sid not in settled]
            assert [repo.get(sid).state for sid in deferred] == [SessionState.WORK]

            await reconciler._stop_intents(None)  # a fresh budget

    assert sorted(settled) == sorted(ids)
    assert all(repo.get(sid).state == SessionState.STOPPING for sid in ids)


@pytest.mark.asyncio
async def test_an_intent_recorded_over_the_cap_is_withdrawn_when_the_cap_is_lifted_before_honouring(
    reconciler, service, repo, snapshots, engine
):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "user.message")  # busy: waits out the grace
    _use(engine, LIMITS.project_compute_seconds)
    await reconciler._limit(None)
    assert repo.get(session_id).stop_requested_reason == LIMIT_REASON
    _backdate_stop_requested_at(engine, session_id, read_limit_stop_grace_seconds() + 5)
    _use(engine, -LIMITS.project_compute_seconds)  # the cap is lifted

    await reconciler._stop_intents(None)

    session = repo.get(session_id)
    assert (session.state, session.stop_requested_reason) == (SessionState.WORK, None)


@pytest.mark.asyncio
async def test_a_starting_session_with_a_limit_intent_is_not_stopped_without_the_grace(
    service, repo, snapshots, engine
):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _force_state(engine, session_id, SessionState.STARTING)
    assert repo.request_stop(session_id, LIMIT_REASON)

    await service.honour_stop_intent(session_id)

    session = repo.get(session_id)
    assert (session.state, session.stop_requested_reason) == (SessionState.STARTING, LIMIT_REASON)


@pytest.mark.asyncio
async def test_a_quiet_work_intent_is_withdrawn_when_the_cap_is_lifted_before_honouring(
    service, repo, snapshots, engine
):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    _event(engine, session_id, "agent.turn_end")
    assert repo.request_stop(session_id, LIMIT_REASON)  # the cap is not exhausted any more

    await service.honour_stop_intent(session_id)

    session = repo.get(session_id)
    assert (session.state, session.stop_requested_reason) == (SessionState.WORK, None)


@pytest.mark.asyncio
async def test_a_suspended_session_with_a_stale_limit_intent_is_not_stopped(service, repo, snapshots, engine):
    session_id, _ = await _in_work(service, repo, snapshots, engine)
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(state=SessionState.SUSPENDED)
        )
        db.commit()
    assert repo.request_stop(session_id, LIMIT_REASON)  # recorded in a transient state; the cap was lifted

    await service.honour_stop_intent(session_id)

    session = repo.get(session_id)
    assert (session.state, session.stop_requested_reason) == (SessionState.SUSPENDED, None)


def test_an_unknown_size_row_in_one_project_does_not_stop_enforcement_for_another(engine):
    over = LIMITS.project_compute_seconds + 1
    with Session(engine) as db:
        for user, project in (("u1", "bad"), ("u2", "good")):
            db.add(
                CodeMinionsSession(
                    size="standard",
                    user_id=user,
                    task="t",
                    configuration={},
                    project=project,
                    state=SessionState.WORK,
                    phase=SessionPhase.WORK,
                )
            )
        add_usage(db, "bad", "u1", MONTH, "gone", 10.0)
        add_usage(db, "good", "u2", MONTH, "standard", over)
        db.commit()

    with Session(engine) as db:
        assert len(exhausted_session_ids(db, datetime.now(UTC))) == 1


def test_still_exhausted_isolates_an_unknown_size_row_per_project(engine, repo):
    over = LIMITS.project_compute_seconds + 1
    with Session(engine) as db:
        add_usage(db, "bad", "u1", MONTH, "gone", 10.0)
        add_usage(db, "good", "u2", MONTH, "standard", over)
        db.commit()
    now = datetime.now(UTC)

    assert (
        still_exhausted(repo, CodeMinionsSession(user_id="u1", task="t", project="bad", size="standard"), now) is False
    )
    assert (
        still_exhausted(repo, CodeMinionsSession(user_id="u2", task="t", project="good", size="standard"), now) is True
    )
