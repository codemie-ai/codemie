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

"""Idle keep-awake during background holds, SQL exclusion before LIMIT, ``is_quiet``, ``has_foreground_turn``,
background_hold clearing on lifecycle transitions, and ``stop_intents`` backlog logging (runs on SQLite unconditionally
and on PostgreSQL when ``HOSTED_TEST_DATABASE_URL`` is set)."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, text, update
from sqlmodel import Session, SQLModel, select

from codemie.configs import config
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository, StoreResult
from codemie.repository.codeminions_session_repository import (
    IDLE_BACKSTOP_FACTOR,
    CodeMinionsSessionRepository,
    _idle_time_candidates,
)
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
from codemie.service.codeminions.event_kinds import (
    AGENT_STATE,
    AGENT_TURN_END,
    APPROVAL_DECIDED,
    BACKGROUND_TASK_ENDED,
    BACKGROUND_TASK_STARTED,
    BACKGROUND_TURN_ENDED,
    BACKGROUND_TURN_STARTED,
    USER_MESSAGE,
)
from codemie.service.codeminions.sessions import reconcile_channel as reconcile_channel_module
from codemie.service.codeminions.sessions.reconcile_channel import ChannelSteps
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
]

_SKIP_PG = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)


@pytest.fixture
def sqlite_engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def pg_engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_idle_background_pg'))"))
        for table in TABLES:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


def _cleanup(engine, session_ids: list[str]) -> None:
    if not session_ids:
        return
    with Session(engine) as db:
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id.in_(session_ids)))
        db.commit()


def _new_work_session(engine, *, state_since: datetime) -> str:
    repo = CodeMinionsSessionRepository(engine=engine)
    session = repo.insert_session(user_id=f"u-{uuid4().hex[:8]}", task="idle-bg", configuration={})
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == session.id)
            .values(state=SessionState.WORK, phase=SessionPhase.WORK, state_since=state_since)
        )
        db.commit()
    return session.id


def _age_events(engine, session_id: str, stored_at: datetime) -> None:
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSessionEvent)
            .where(CodeMinionsSessionEvent.session_id == session_id)
            .values(stored_at=stored_at)
        )
        db.commit()


def _ev(seq: int, kind: str, payload: dict, *, source: str = "agent") -> dict:
    return {
        "seq": seq,
        "time": f"2026-12-23T12:00:{seq:02d}Z",
        "kind": kind,
        "source": source,
        "payload": payload,
    }


def _append_gateway(
    events_repo: CodeMinionsEventRepository, session_id: str, kind: str, payload: dict, *, source: str = "user"
) -> None:
    with events_repo.unit_of_work() as db:
        events_repo.insert_gateway_event_in(db, session_id, kind, payload, "2026-12-23T12:00:00Z", source=source)
        db.commit()


def _store_host(events_repo: CodeMinionsEventRepository, session_id: str, batch: list[dict], *, generation: int = 1):
    if events_repo.position(session_id) is None:
        assert events_repo.open_generation(session_id, 0, "stream-1", 0) is True
    result = events_repo.store_events(session_id, generation, batch)
    assert result == StoreResult.STORED


def _background_hold(engine, session_id: str) -> bool:
    with Session(engine) as db:
        pos = db.exec(
            select(CodeMinionsChannelPosition).where(CodeMinionsChannelPosition.session_id == session_id)
        ).one()
        if pos.background_overflow_at is not None:
            return True
        rows = db.exec(
            select(CodeMinionsBackgroundTask).where(
                CodeMinionsBackgroundTask.session_id == session_id,
                CodeMinionsBackgroundTask.generation == pos.generation,
            )
        ).all()
        return any(r.status == "running" or r.pending_delivery_id is not None for r in rows)


# --- Shared scenario runners (run on both SQLite and PostgreSQL) ------------------------------------------------------


def _run_silent_monitor_survives_idle_and_backstop(engine) -> None:
    sessions = CodeMinionsSessionRepository(engine=engine)
    events = CodeMinionsEventRepository(engine=engine)
    now = utcnow()
    ancient = now - timedelta(seconds=(IDLE_BACKSTOP_FACTOR + 2) * config.CODEMINIONS_IDLE_S)
    quiet_before = now - timedelta(seconds=config.CODEMINIONS_IDLE_S)
    backstop_before = now - timedelta(seconds=IDLE_BACKSTOP_FACTOR * config.CODEMINIONS_IDLE_S)

    sid = _new_work_session(engine, state_since=ancient)
    try:
        _append_gateway(events, sid, USER_MESSAGE, {"text": "watch deploy", "message_id": "m-1"})
        _store_host(
            events,
            sid,
            [
                _ev(1, BACKGROUND_TASK_STARTED, {"task_id": "mon-1", "task_kind": "monitor"}),
                _ev(2, AGENT_TURN_END, {"input_message_id": "m-1"}),
            ],
        )
        _age_events(engine, sid, ancient)

        assert _background_hold(engine, sid) is True
        assert sid not in sessions.idle_candidate_ids(quiet_before, backstop_before=backstop_before)
        assert sessions.is_quiet(sid, now) is False
    finally:
        _cleanup(engine, [sid])


def _run_concurrent_tasks_and_pending_delivery_hold_then_resume(engine) -> None:
    sessions = CodeMinionsSessionRepository(engine=engine)
    events = CodeMinionsEventRepository(engine=engine)
    now = utcnow()
    old = now - timedelta(seconds=config.CODEMINIONS_IDLE_S + 120)
    quiet_before = now - timedelta(seconds=config.CODEMINIONS_IDLE_S)

    sid = _new_work_session(engine, state_since=old)
    try:
        _append_gateway(events, sid, USER_MESSAGE, {"text": "run jobs", "message_id": "m-1"})
        _store_host(
            events,
            sid,
            [
                _ev(1, BACKGROUND_TASK_STARTED, {"task_id": "t-1", "task_kind": "job"}),
                _ev(2, BACKGROUND_TASK_STARTED, {"task_id": "t-2", "task_kind": "monitor"}),
                _ev(3, AGENT_TURN_END, {"input_message_id": "m-1"}),
            ],
        )
        _age_events(engine, sid, old)
        assert _background_hold(engine, sid) is True
        assert sid not in sessions.idle_candidate_ids(quiet_before)
        assert sessions.is_quiet(sid, now) is False

        # t-1 ends, t-2 still active -> still held.
        _store_host(events, sid, [_ev(4, BACKGROUND_TASK_ENDED, {"task_id": "t-1", "task_kind": "job"})])
        _age_events(engine, sid, old)
        assert _background_hold(engine, sid) is True
        assert sid not in sessions.idle_candidate_ids(quiet_before)
        assert sessions.is_quiet(sid, now) is False

        # t-2 ends, but agent.state still has a pending delivery -> still held.
        _store_host(
            events,
            sid,
            [
                _ev(5, BACKGROUND_TASK_ENDED, {"task_id": "t-2", "task_kind": "monitor"}),
                _ev(
                    6,
                    AGENT_STATE,
                    {
                        "state": "idle",
                        "active_background_task_ids": [],
                        "pending_delivery_ids": ["del-1"],
                    },
                ),
            ],
        )
        _age_events(engine, sid, old)
        assert _background_hold(engine, sid) is True
        assert sid not in sessions.idle_candidate_ids(quiet_before)
        assert sessions.is_quiet(sid, now) is False

        # Pending delivery runs and finishes -> background_hold clears, idle resumes.
        _store_host(
            events,
            sid,
            [
                _ev(
                    7,
                    BACKGROUND_TURN_STARTED,
                    {
                        "delivery_id": "del-1",
                        "deliveries": [
                            {"delivery_id": "del-1", "task_id": "t-2", "task_kind": "monitor", "event_id": "e-1"}
                        ],
                    },
                ),
                _ev(
                    8,
                    BACKGROUND_TURN_ENDED,
                    {
                        "delivery_id": "del-1",
                        "deliveries": [
                            {"delivery_id": "del-1", "task_id": "t-2", "task_kind": "monitor", "event_id": "e-1"}
                        ],
                    },
                ),
                _ev(
                    9,
                    AGENT_STATE,
                    {
                        "state": "idle",
                        "active_background_task_ids": [],
                        "pending_delivery_ids": [],
                    },
                ),
            ],
        )
        _age_events(engine, sid, old)
        assert _background_hold(engine, sid) is False
        assert sid in sessions.idle_candidate_ids(quiet_before)
        assert sessions.is_quiet(sid, now) is True
    finally:
        _cleanup(engine, [sid])


def _run_is_quiet_false_during_background_hold(engine) -> None:
    sessions = CodeMinionsSessionRepository(engine=engine)
    events = CodeMinionsEventRepository(engine=engine)
    now = utcnow()
    old = now - timedelta(seconds=config.CODEMINIONS_IDLE_S + 60)

    sid = _new_work_session(engine, state_since=old)
    try:
        _append_gateway(events, sid, USER_MESSAGE, {"text": "start", "message_id": "m-1"})
        _store_host(
            events,
            sid,
            [
                _ev(1, BACKGROUND_TASK_STARTED, {"task_id": "bg-1", "task_kind": "monitor"}),
                _ev(2, AGENT_TURN_END, {"input_message_id": "m-1"}),
            ],
        )
        assert _background_hold(engine, sid) is True
        assert sessions.is_quiet(sid, now) is False

        # Ending the task clears background_hold; session becomes quiet immediately.
        _store_host(events, sid, [_ev(3, BACKGROUND_TASK_ENDED, {"task_id": "bg-1", "task_kind": "monitor"})])
        assert _background_hold(engine, sid) is False
        assert sessions.is_quiet(sid, now) is True
    finally:
        _cleanup(engine, [sid])


def _run_sql_excludes_background_hold_before_limit(engine) -> None:
    sessions = CodeMinionsSessionRepository(engine=engine)
    events = CodeMinionsEventRepository(engine=engine)
    now = utcnow()
    older = now - timedelta(seconds=config.CODEMINIONS_IDLE_S + 300)
    newer = now - timedelta(seconds=config.CODEMINIONS_IDLE_S + 60)
    quiet_before = now - timedelta(seconds=config.CODEMINIONS_IDLE_S)

    held_1 = _new_work_session(engine, state_since=older)
    held_2 = _new_work_session(engine, state_since=older)
    quiet_sid = _new_work_session(engine, state_since=newer)
    try:
        for held_sid in (held_1, held_2):
            _append_gateway(events, held_sid, USER_MESSAGE, {"text": "bg", "message_id": "m-1"})
            _store_host(
                events,
                held_sid,
                [
                    _ev(1, BACKGROUND_TASK_STARTED, {"task_id": "t-1", "task_kind": "job"}),
                    _ev(2, AGENT_TURN_END, {"input_message_id": "m-1"}),
                ],
            )
            _age_events(engine, held_sid, older)

        _append_gateway(events, quiet_sid, USER_MESSAGE, {"text": "fg", "message_id": "m-1"})
        _store_host(events, quiet_sid, [_ev(1, AGENT_TURN_END, {"input_message_id": "m-1"})])
        _age_events(engine, quiet_sid, newer)

        # Single SQL page with LIMIT 1 must skip held_1/held_2 before LIMIT and return quiet_sid directly.
        with Session(engine) as db:
            page = list(db.exec(_idle_time_candidates(quiet_before, 1, None)).all())
        assert [row.sid for row in page] == [quiet_sid]
        assert sessions.idle_candidate_ids(quiet_before, limit=1) == [quiet_sid]
    finally:
        _cleanup(engine, [held_1, held_2, quiet_sid])


# --- SQLite tests (always run) ----------------------------------------------------------------------------------------


def test_silent_monitor_survives_idle_and_backstop(sqlite_engine):
    _run_silent_monitor_survives_idle_and_backstop(sqlite_engine)


def test_concurrent_tasks_and_pending_delivery_hold_then_resume(sqlite_engine):
    _run_concurrent_tasks_and_pending_delivery_hold_then_resume(sqlite_engine)


def test_is_quiet_false_during_background_hold(sqlite_engine):
    _run_is_quiet_false_during_background_hold(sqlite_engine)


def test_sql_excludes_background_hold_before_limit(sqlite_engine):
    _run_sql_excludes_background_hold_before_limit(sqlite_engine)


def test_background_task_ended_does_not_mark_open_foreground_turn_quiet(sqlite_engine):
    sessions = CodeMinionsSessionRepository(engine=sqlite_engine)
    events = CodeMinionsEventRepository(engine=sqlite_engine)
    now = utcnow()
    old = now - timedelta(seconds=config.CODEMINIONS_IDLE_S + 60)
    quiet_before = now - timedelta(seconds=config.CODEMINIONS_IDLE_S)

    sid = _new_work_session(sqlite_engine, state_since=old)
    try:
        # Foreground user.message is open (no agent.turn_end); a background task starts and ends during it.
        _append_gateway(events, sid, USER_MESSAGE, {"text": "long fg turn", "message_id": "m-open"})
        _store_host(
            events,
            sid,
            [
                _ev(1, BACKGROUND_TASK_STARTED, {"task_id": "t-1", "task_kind": "job"}),
                _ev(2, BACKGROUND_TASK_ENDED, {"task_id": "t-1", "task_kind": "job"}),
            ],
        )
        _age_events(sqlite_engine, sid, old)

        assert _background_hold(sqlite_engine, sid) is False
        assert sid not in sessions.idle_candidate_ids(quiet_before)
        assert sessions.is_quiet(sid, now) is False

        # Once the foreground turn ends, idle resumes.
        _store_host(events, sid, [_ev(3, AGENT_TURN_END, {"input_message_id": "m-open"})])
        _age_events(sqlite_engine, sid, old)
        assert sid in sessions.idle_candidate_ids(quiet_before)
        assert sessions.is_quiet(sid, now) is True
    finally:
        _cleanup(sqlite_engine, [sid])


def test_has_foreground_turn_tracks_open_paired_inputs(sqlite_engine):
    sessions = CodeMinionsSessionRepository(engine=sqlite_engine)
    events = CodeMinionsEventRepository(engine=sqlite_engine)
    now = utcnow()
    sid = _new_work_session(sqlite_engine, state_since=now - timedelta(minutes=5))
    try:
        assert sessions.has_foreground_turn(sid, now) is False

        # Open user.message -> foreground turn is active.
        _append_gateway(events, sid, USER_MESSAGE, {"text": "hi", "message_id": "m-1"})
        assert sessions.has_foreground_turn(sid, now) is True

        # Foreground turn ends while background task starts -> no foreground turn despite background_hold=True.
        _store_host(
            events,
            sid,
            [
                _ev(1, BACKGROUND_TASK_STARTED, {"task_id": "t-1", "task_kind": "monitor"}),
                _ev(2, AGENT_TURN_END, {"input_message_id": "m-1"}),
            ],
        )
        assert _background_hold(sqlite_engine, sid) is True
        assert sessions.has_foreground_turn(sid, now) is False

        # Open approval.decided -> foreground turn is active again.
        _append_gateway(events, sid, APPROVAL_DECIDED, {"approval_id": "ap-1", "decision": "approved"})
        assert sessions.has_foreground_turn(sid, now) is True
    finally:
        _cleanup(sqlite_engine, [sid])


def test_retire_and_lifecycle_transitions_clear_background_hold(sqlite_engine):
    sessions = CodeMinionsSessionRepository(engine=sqlite_engine)
    events = CodeMinionsEventRepository(engine=sqlite_engine)
    now = utcnow()

    # 1. transition -> FAILED clears background_hold
    sid_fail = _new_work_session(sqlite_engine, state_since=now)
    _store_host(events, sid_fail, [_ev(1, BACKGROUND_TASK_STARTED, {"task_id": "t-1", "task_kind": "job"})])
    assert _background_hold(sqlite_engine, sid_fail) is True
    row = sessions.get(sid_fail)
    assert sessions.transition(sid_fail, row.version, [SessionState.WORK], SessionState.FAILED, failure_reason="boom")
    assert _background_hold(sqlite_engine, sid_fail) is False

    # 2. end_step -> SUSPENDED clears background_hold, and transition -> RESUMING (_retire_channel_position) clears it
    sid_susp = _new_work_session(sqlite_engine, state_since=now)
    _store_host(events, sid_susp, [_ev(1, BACKGROUND_TASK_STARTED, {"task_id": "t-2", "task_kind": "monitor"})])
    assert _background_hold(sqlite_engine, sid_susp) is True
    snap = CodeMinionsSessionSnapshot(
        session_id=sid_susp,
        tag_name=f"tag-{uuid4().hex[:8]}",
        reason=SnapshotReason.SUSPEND,
        state=SnapshotRowState.TAKING,
        template_name="tpl",
        taken_at=now,
    )
    with Session(sqlite_engine) as db:
        db.add(snap)
        db.flush()
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == sid_susp)
            .values(
                state=SessionState.SUSPENDING,
                snapshot_in_progress=snap.id,
                snapshot_step="backend",
                step_kind="session.checkpoint",
                step_message_id="msg-step-1",
                step_since=now,
            )
        )
        db.commit()
        snap_id = snap.id
    from codemie.repository.codeminions_session_repository import RowEnd

    assert sessions.end_step(
        sid_susp, "msg-step-1", SessionState.SUSPENDED, RowEnd(snap_id, SnapshotRowState.READY, "uid-1")
    )
    assert _background_hold(sqlite_engine, sid_susp) is False

    # Simulate a stale overflow hold before entering RESUMING -> _retire_channel_position clears it.
    with Session(sqlite_engine) as db:
        db.exec(
            update(CodeMinionsChannelPosition)
            .where(CodeMinionsChannelPosition.session_id == sid_susp)
            .values(background_overflow_at=now)
        )
        db.commit()
    row_susp = sessions.get(sid_susp)
    assert sessions.transition(
        sid_susp, row_susp.version, [SessionState.SUSPENDED], SessionState.RESUMING, admit=lambda *_a: None
    )
    assert _background_hold(sqlite_engine, sid_susp) is False


@pytest.mark.asyncio
async def test_stop_intents_logs_unsettled_backlog_on_budget_expiry(monkeypatch):
    warning = MagicMock()
    monkeypatch.setattr(reconcile_channel_module.logger, "warning", warning)
    repo = SimpleNamespace(stop_intent_ids=lambda: ["s-1", "s-2", "s-3"])
    settled: list[str] = []

    async def fake_settle(sid: str) -> None:
        settled.append(sid)

    snapshots = SimpleNamespace(settle=AsyncMock(side_effect=fake_settle))
    reconciler = ChannelSteps(repo, SimpleNamespace(), snapshots)
    tick_values = [0.0, 0.5, 10.0]
    tick_idx = 0

    def fake_clock() -> float:
        nonlocal tick_idx
        val = tick_values[min(tick_idx, len(tick_values) - 1)]
        tick_idx += 1
        return val

    await reconciler.stop_intents(budget_s=5.0, clock=fake_clock, concurrency=1)

    assert settled == ["s-1"]
    assert warning.call_count == 1
    msg = str(warning.call_args.args[0])
    assert "unsettled=2" in msg
    assert "settled=1" in msg
    assert "total=3" in msg
    extra = warning.call_args.kwargs.get("extra", {})
    assert extra["unsettled"] == 2
    assert extra["settled"] == 1
    assert extra["total"] == 3


def test_agent_state_does_not_set_background_hold_on_inactive_or_revoked_sessions(sqlite_engine):
    events = CodeMinionsEventRepository(engine=sqlite_engine)
    now = utcnow()
    for state, revoked in (
        (SessionState.STOPPED, False),
        (SessionState.FAILED, False),
        (SessionState.SUSPENDED, False),
        (SessionState.WORK, True),
    ):
        sid = _new_work_session(sqlite_engine, state_since=now)
        try:
            assert events.open_generation(sid, 0, "stream-1", 0) is True
            with Session(sqlite_engine) as db:
                db.exec(
                    update(CodeMinionsSession).where(CodeMinionsSession.id == sid).values(state=state, revoked=revoked)
                )
                db.commit()
            assert (
                events.store_events(
                    sid,
                    1,
                    [_ev(1, AGENT_STATE, {"state": "idle", "pending_delivery_ids": ["d-late"]})],
                )
                == StoreResult.STORED
            )
            assert _background_hold(sqlite_engine, sid) is False
        finally:
            _cleanup(sqlite_engine, [sid])


# --- PostgreSQL integration tests (run when HOSTED_TEST_DATABASE_URL is set) ------------------------------------------


@_SKIP_PG
def test_silent_monitor_survives_idle_and_backstop_pg(pg_engine):
    _run_silent_monitor_survives_idle_and_backstop(pg_engine)


@_SKIP_PG
def test_concurrent_tasks_and_pending_delivery_hold_then_resume_pg(pg_engine):
    _run_concurrent_tasks_and_pending_delivery_hold_then_resume(pg_engine)


@_SKIP_PG
def test_is_quiet_false_during_background_hold_pg(pg_engine):
    _run_is_quiet_false_during_background_hold(pg_engine)


@_SKIP_PG
def test_sql_excludes_background_hold_before_limit_pg(pg_engine):
    _run_sql_excludes_background_hold_before_limit(pg_engine)
