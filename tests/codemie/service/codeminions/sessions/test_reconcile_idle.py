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

"""The idle step of a reconcile pass (spec AC15-19): a ``work`` session whose newest activity event is a turn end, an
open question or a pending approval, quiet for ``CODEMINIONS_IDLE_S``, is suspended through ``service.suspend``."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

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
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    utcnow,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions import wiring
from codemie.service.codeminions.approval_notice import ApprovalNotices
from codemie.service.codeminions.channel.client import ChannelClient, UnavailableTransport
from codemie.service.codeminions.sessions.errors import SessionConflict
from codemie.service.codeminions.sessions.reconcile import Reconciler
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
from codemie.service.codeminions.wiring import CodeMinionsWiring
from tests.codemie.service.codeminions.sessions.conftest import DrainingSnapshotEngine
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
FLAG = "codemie.configs.customer_config.CustomerConfig.is_feature_enabled"
QUIET = config.CODEMINIONS_IDLE_S + 60  # seconds: past the idle time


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
    return CodeMinionsSessionRepository(engine=engine)


@pytest.fixture
def service(repo, fake_runtime, fake_host):
    return CodeMinionsSessionService(repo, fake_runtime, fake_host)


@pytest.fixture
def snapshots(repo, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host)


@pytest.fixture
def reconciler(repo, fake_runtime, snapshots, service):
    return Reconciler(repo, fake_runtime, snapshots, idle_suspend=service.suspend)


async def _in_work(service, repo, snapshots, quiet: int = QUIET) -> tuple[str, str]:
    """A ``work`` session with no step and a ready phase switch row, in ``work`` since ``quiet`` seconds ago."""
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    assert repo.get(view.id).state == SessionState.WORK
    row = repo.latest_snapshot(view.id, reason=SnapshotReason.PHASE_SWITCH)
    repo.set_row_state(row.id, SnapshotRowState.READY)
    _age_state(repo._engine, view.id, quiet)
    return view.id, view.actor_name


def _age_state(engine, session_id: str, seconds: int) -> None:
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == session_id)
            .values(state_since=utcnow() - timedelta(seconds=seconds))
        )
        db.commit()


def _event(engine, session_id: str, kind: str, age: int = QUIET, payload: dict | None = None) -> None:
    """Append one backend event of ``kind`` stored ``age`` seconds ago."""
    events = CodeMinionsEventRepository(engine=engine)
    with events.unit_of_work() as db:
        row = events.insert_gateway_event_in(db, session_id, kind, payload or {}, "2026-01-01T00:00:00Z")
        db.commit()
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSessionEvent)
            .where(CodeMinionsSessionEvent.id == row.id)
            .values(stored_at=utcnow() - timedelta(seconds=age))
        )
        db.commit()


def _bare_work_session(engine) -> str:
    """A ``work`` session row (phase work, no step) with nothing else: enough for the candidate query."""
    session = CodeMinionsSession(
        user_id="u", task="t", state=SessionState.WORK, phase=SessionPhase.WORK, size="standard"
    )
    session.state_since = utcnow() - timedelta(seconds=QUIET * 3)
    with Session(engine) as db:
        db.add(session)
        db.commit()
        return session.id


# --- eligible -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kinds",
    [
        ("user.message", "agent.turn_end"),
        ("user.message", "approval.requested"),
        ("user.message", "agent.turn_end", "user.message", "agent.question"),
    ],
    ids=["after_turn_end", "with_pending_approval", "with_open_question"],
)
async def test_quiet_session_is_suspended(reconciler, service, repo, snapshots, engine, fake_host, kinds):
    session_id, _ = await _in_work(service, repo, snapshots)
    for kind in kinds:
        _event(engine, session_id, kind)

    await reconciler.run_pass()

    session = repo.get(session_id)
    assert session.state == SessionState.SUSPENDING
    assert session.step_kind is not None


# --- not eligible ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("newest", ["user.message", "user.answer", "approval.decided"])
async def test_a_turn_that_may_run_is_not_suspended(reconciler, service, repo, snapshots, engine, newest):
    session_id, _ = await _in_work(service, repo, snapshots)
    _event(engine, session_id, "agent.turn_end", age=QUIET * 2)
    _event(engine, session_id, newest)

    await reconciler.run_pass()

    assert repo.get(session_id).state == SessionState.WORK


@pytest.mark.parametrize(
    "kinds",
    [
        # the earlier turn's end is stored after the new message: the message still owes a turn
        ("user.message", "user.message", "agent.turn_end"),
        # a message queued behind a running turn: one turn end, two messages
        (
            "user.message",
            "agent.turn_end",
            "user.message",
            "agent.turn_end",
            "user.message",
            "agent.turn_end",
            "user.message",
        ),
        # the agent updated after its last turn end: a turn is live
        ("user.message", "agent.turn_end", "agent.update"),
    ],
    ids=["queued_input", "unanswered_message", "live_turn"],
)
async def test_an_input_without_its_turn_end_or_a_live_turn_is_not_suspended(
    reconciler, service, repo, snapshots, engine, kinds
):
    session_id, _ = await _in_work(service, repo, snapshots)
    for kind in kinds:
        _event(engine, session_id, kind)

    await reconciler.run_pass()

    assert repo.get(session_id).state == SessionState.WORK


async def test_a_refused_message_owes_no_turn(reconciler, service, repo, snapshots, engine):
    session_id, _ = await _in_work(service, repo, snapshots)
    _event(engine, session_id, "user.message")
    _event(engine, session_id, "user.message", payload={"message_id": "m-2"})
    _event(engine, session_id, "message.refused", payload={"message_id": "m-2"})
    _event(engine, session_id, "agent.turn_end")

    await reconciler.run_pass()

    assert repo.get(session_id).state == SessionState.SUSPENDING


async def test_no_turn_yet_is_not_suspended(reconciler, service, repo, snapshots):
    session_id, _ = await _in_work(service, repo, snapshots)

    await reconciler.run_pass()

    assert repo.get(session_id).state == SessionState.WORK


async def test_a_live_step_is_not_a_candidate(service, repo, snapshots, engine):
    session_id, _ = await _in_work(service, repo, snapshots)
    _event(engine, session_id, "agent.turn_end")
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == session_id)
            .values(step_kind="session.checkpoint", step_message_id="m-1", step_since=utcnow(), snapshot_step="host")
        )
        db.commit()

    assert repo.idle_candidate_ids(utcnow() - timedelta(seconds=config.CODEMINIONS_IDLE_S)) == []


@pytest.mark.parametrize("fresh", ["event", "state"])
async def test_not_quiet_long_enough_is_not_suspended(reconciler, service, repo, snapshots, engine, fresh):
    session_id, _ = await _in_work(service, repo, snapshots, quiet=10 if fresh == "state" else QUIET)
    _event(engine, session_id, "agent.turn_end", age=10 if fresh == "event" else QUIET)

    await reconciler.run_pass()

    assert repo.get(session_id).state == SessionState.WORK


async def test_idle_zero_disables_the_step(reconciler, service, repo, snapshots, engine):
    session_id, _ = await _in_work(service, repo, snapshots)
    _event(engine, session_id, "agent.turn_end")

    with patch.object(config, "CODEMINIONS_IDLE_S", 0):
        await reconciler.run_pass()

    assert repo.get(session_id).state == SessionState.WORK


async def test_no_suspend_hook_skips_the_step(repo, fake_runtime, snapshots, service, engine):
    session_id, _ = await _in_work(service, repo, snapshots)
    _event(engine, session_id, "agent.turn_end")

    await Reconciler(repo, fake_runtime, snapshots).run_pass()

    assert repo.get(session_id).state == SessionState.WORK


# --- the candidate query --------------------------------------------------------------------------------------------


async def test_busy_sessions_never_use_up_the_batch(reconciler, service, repo, snapshots, engine):
    for _ in range(51):
        busy = _bare_work_session(engine)
        _event(engine, busy, "agent.turn_end", age=QUIET * 3)
        _event(engine, busy, "user.message", age=QUIET * 2)  # older than the idle one's turn end: sorts first
    session_id, _ = await _in_work(service, repo, snapshots)
    _event(engine, session_id, "agent.turn_end")

    await reconciler.run_pass()

    assert repo.get(session_id).state == SessionState.SUSPENDING


def test_candidates_are_oldest_quiet_first_and_capped(engine, repo):
    ages = [QUIET + 5, QUIET + 50, QUIET + 20]
    ids = []
    for age in ages:
        session_id = _bare_work_session(engine)
        _event(engine, session_id, "agent.turn_end", age=age)
        ids.append(session_id)
    before = utcnow() - timedelta(seconds=config.CODEMINIONS_IDLE_S)

    assert repo.idle_candidate_ids(before) == [ids[1], ids[2], ids[0]]
    assert repo.idle_candidate_ids(before, limit=2) == [ids[1], ids[2]]


def test_default_batch_is_fifty(engine, repo):
    for _ in range(51):
        _event(engine, _bare_work_session(engine), "agent.turn_end")

    assert len(repo.idle_candidate_ids(utcnow() - timedelta(seconds=config.CODEMINIONS_IDLE_S))) == 50


# --- isolation and wake ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("error", [SessionConflict("busy"), RuntimeError("boom")], ids=["conflict", "unexpected"])
async def test_a_raising_suspend_never_fails_the_pass(repo, fake_runtime, snapshots, service, engine, error):
    first, _ = await _in_work(service, repo, snapshots)
    second, _ = await _in_work(service, repo, snapshots)
    _event(engine, first, "agent.turn_end", age=QUIET * 2)
    _event(engine, second, "agent.turn_end")
    attempted: list[str] = []

    async def suspend(session_id: str) -> object:
        attempted.append(session_id)
        if session_id == first:
            raise error
        return await service.suspend(session_id)

    await Reconciler(repo, fake_runtime, snapshots, idle_suspend=suspend).run_pass()

    assert attempted == [first, second]
    assert repo.get(first).state == SessionState.WORK
    assert repo.get(second).state == SessionState.SUSPENDING


async def test_a_decision_after_the_idle_suspend_wakes_through_resume(
    reconciler, service, repo, snapshots, engine, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots)
    _event(engine, session_id, "approval.requested")
    await reconciler.run_pass()
    await snapshots.checkpoint_done(actor)
    assert repo.get(session_id).state == SessionState.SUSPENDED

    notices = ApprovalNotices(repo, fake_host, service.resume, engine=engine)
    decision = SimpleNamespace(id="ap-1", session_id=session_id, kind="git_push", state="approved", scope={})
    await notices.decided(decision)

    assert repo.get(session_id).state == SessionState.WORK


async def test_production_reconciler_runs_the_idle_step(engine):
    wired = CodeMinionsWiring(None, ChannelClient(UnavailableTransport()), wiring._no_address, engine=engine)

    suspend = wired.reconciler()._idle_suspend
    assert suspend is not None
    assert suspend.__func__ is CodeMinionsSessionService.suspend


@pytest.mark.parametrize(
    "session_update",
    [
        "session_info_update",
        "available_commands_update",
        "config_option_update",
        "usage_update",
        "current_mode_update",
    ],
)
async def test_a_metadata_update_after_the_turn_end_does_not_keep_a_session_awake(
    reconciler, service, repo, snapshots, engine, session_update
):
    """Live walk B3: the ACP adapter sends session_info_update after the turn end; it is not agent work."""
    session_id, _ = await _in_work(service, repo, snapshots)
    _event(engine, session_id, "user.message")
    _event(engine, session_id, "agent.turn_end")
    _event(engine, session_id, "agent.update", payload={"update": {"sessionUpdate": session_update}})

    await reconciler.run_pass()

    assert repo.get(session_id).state == SessionState.SUSPENDING


async def test_a_content_update_after_the_turn_end_still_keeps_it_awake(reconciler, service, repo, snapshots, engine):
    session_id, _ = await _in_work(service, repo, snapshots)
    _event(engine, session_id, "user.message")
    _event(engine, session_id, "agent.turn_end")
    update = {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "x"}}}
    _event(engine, session_id, "agent.update", payload=update)

    await reconciler.run_pass()

    assert repo.get(session_id).state == SessionState.WORK


def _revoke(engine, session_id: str) -> None:
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(revoked=True))
        db.commit()


async def test_idle_never_selects_a_revoked_session(repo, engine):
    revoked = _bare_work_session(engine)
    live = _bare_work_session(engine)
    for sid in (revoked, live):
        _event(engine, sid, "agent.turn_end")
    _revoke(engine, revoked)

    ids = repo.idle_candidate_ids(utcnow() - timedelta(seconds=config.CODEMINIONS_IDLE_S))

    assert ids == [live]


# --- the pairing decides an ended turn (AC5, AC15) ------------------------------------------------------------------

BACKSTOP = 4 * config.CODEMINIONS_IDLE_S


def _host_event(engine, session_id: str, age: int, ordinal: int = 10_000) -> None:
    """One host event (a ``session.status``, no activity kind) stored ``age`` seconds ago."""
    row = CodeMinionsSessionEvent(
        session_id=session_id,
        origin="host",
        generation=1,
        seq=ordinal,
        ordinal=ordinal,
        time="2026-01-01T00:00:00Z",
        kind="session.status",
        source="host",
        payload={},
    )
    row.stored_at = utcnow() - timedelta(seconds=age)
    with Session(engine) as db:
        db.add(row)
        db.commit()


def _open_after_turn_end(engine, age: int = QUIET) -> str:
    """A bare ``work`` session whose newest activity event is a turn end that named another input: its first message
    stays open (the counts of messages and turn ends are equal)."""
    session_id = _bare_work_session(engine)
    _event(engine, session_id, "user.message", age=age)
    _event(engine, session_id, "agent.turn_end", age=age, payload={"input_message_id": "not-this-one"})
    return session_id


def _before() -> object:
    return utcnow() - timedelta(seconds=config.CODEMINIONS_IDLE_S)


def test_a_turn_end_with_an_open_opener_is_not_a_candidate(engine, repo):
    session_id = _open_after_turn_end(engine)

    assert session_id not in repo.idle_candidate_ids(_before())


def test_a_turn_end_with_every_opener_closed_is_a_candidate(engine, repo):
    session_id = _bare_work_session(engine)
    _event(engine, session_id, "user.message", payload={"message_id": "m-1"})
    _event(engine, session_id, "agent.turn_end", payload={"input_message_id": "m-1"})

    assert repo.idle_candidate_ids(_before()) == [session_id]


@pytest.mark.parametrize("quiet_kind", ["agent.question", "approval.requested"])
def test_a_session_waiting_on_a_question_or_approval_stays_a_candidate(engine, repo, quiet_kind):
    session_id = _bare_work_session(engine)
    _event(engine, session_id, "user.message")
    _event(engine, session_id, quiet_kind)

    assert repo.idle_candidate_ids(_before()) == [session_id]


@pytest.mark.parametrize(
    ("host_age", "picked"),
    [(BACKSTOP + 60, True), (QUIET, False), (None, True)],
    ids=["host_quiet_past_backstop", "host_event_recent", "no_host_event"],
)
def test_an_open_opener_past_the_backstop_is_a_candidate(engine, repo, host_age, picked):
    session_id = _open_after_turn_end(engine, age=BACKSTOP + 120)
    if host_age is not None:
        _host_event(engine, session_id, host_age)

    assert (session_id in repo.idle_candidate_ids(_before())) is picked


async def test_fifty_filtered_candidates_leave_room_for_the_fifty_first(reconciler, service, repo, snapshots, engine):
    held = [_open_after_turn_end(engine, age=QUIET * 2) for _ in range(50)]  # older: sort first
    session_id, _ = await _in_work(service, repo, snapshots)
    _event(engine, session_id, "agent.turn_end")

    with patch("codemie.repository.codeminions_session_repository.logger") as log:
        await reconciler.run_pass()

    assert repo.get(session_id).state == SessionState.SUSPENDING
    assert all(repo.get(sid).state == SessionState.WORK for sid in held)
    assert any("50" in str(call.args[0]) and "filtered" in str(call.args[0]) for call in log.info.call_args_list)


# --- is_quiet: the per-session guard of a limit stop (AC5) -------------------------------------------------------


def test_is_quiet_holds_while_a_turn_is_open_with_a_recent_host_event(engine, repo):
    session_id = _open_after_turn_end(engine)
    _host_event(engine, session_id, QUIET)

    assert repo.is_quiet(session_id, utcnow()) is False


def test_is_quiet_releases_an_open_turn_whose_host_event_is_past_the_backstop(engine, repo):
    session_id = _open_after_turn_end(engine, age=BACKSTOP + 120)
    _host_event(engine, session_id, BACKSTOP + 60)

    assert repo.is_quiet(session_id, utcnow()) is True


def test_is_quiet_answers_for_its_own_session_not_for_another_quiet_one(engine, repo):
    own = _open_after_turn_end(engine)
    _host_event(engine, own, QUIET)
    other = _bare_work_session(engine)
    _event(engine, other, "user.message", payload={"message_id": "m-1"})
    _event(engine, other, "agent.turn_end", payload={"input_message_id": "m-1"})

    assert repo.is_quiet(other, utcnow()) is True
    assert repo.is_quiet(own, utcnow()) is False
