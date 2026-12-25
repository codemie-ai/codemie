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

"""Background ingest deduplication, lifecycle fencing, background_hold reconciliation, and AgentContext/UserSessionView
wiring tests (runs on SQLite unconditionally and on PostgreSQL when ``HOSTED_TEST_DATABASE_URL`` is set)."""

from __future__ import annotations

import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, text, update
from sqlmodel import Session, SQLModel, select

from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository, StoreResult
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
    SessionState,
)
from codemie.rest_api.models.conversation_decision import ConversationDecision
from codemie.service.codeminions.background_state import reconcile_background_state
from codemie.service.codeminions.event_kinds import (
    AGENT_STATE,
    BACKGROUND_EVENT_IGNORED,
    BACKGROUND_TASK_ENDED,
    BACKGROUND_TASK_EVENT,
    BACKGROUND_TASK_STARTED,
    BACKGROUND_TURN_ENDED,
    BACKGROUND_TURN_STARTED,
)
from codemie.service.codeminions.sessions.user_kinds import agent_view
from codemie.service.codeminions_chat.user_sessions import session_views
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
    ConversationDecision.__table__,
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
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_background_ingest_pg'))"))
        for table in TABLES:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


def _new_session(engine, *, state: str = SessionState.WORK, revoked: bool = False, limit_scope: str | None = None):
    repo = CodeMinionsSessionRepository(engine=engine)
    session = repo.insert_session(user_id=f"u-{uuid4().hex[:8]}", task="bg-test", configuration={})
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == session.id)
            .values(state=state, phase="work", revoked=revoked, limit_scope=limit_scope)
        )
        db.commit()
    return session.id


def _cleanup_sessions(engine, session_ids: list[str]) -> None:
    if not session_ids:
        return
    with Session(engine) as db:
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id.in_(session_ids)))
        db.commit()


def _ev(seq: int, kind: str, payload: dict, *, source: str = "agent") -> dict:
    return {
        "seq": seq,
        "time": f"2026-12-23T12:00:{seq:02d}Z",
        "kind": kind,
        "source": source,
        "payload": payload,
    }


def _task_started(seq: int, task_id: str, tool_call_id: str = "tc-1") -> dict:
    return _ev(
        seq,
        BACKGROUND_TASK_STARTED,
        {
            "task_id": task_id,
            "task_kind": "command",
            "tool_call_id": tool_call_id,
            "ancestor_tool_call_ids": [],
        },
    )


def _task_event(seq: int, task_id: str, event_id: str, tool_call_id: str = "tc-1") -> dict:
    return _ev(
        seq,
        BACKGROUND_TASK_EVENT,
        {
            "event_id": event_id,
            "task_id": task_id,
            "task_kind": "monitor",
            "tool_call_id": tool_call_id,
        },
    )


def _task_ended(seq: int, task_id: str, tool_call_id: str = "tc-1", stop_reason: str | None = None) -> dict:
    payload: dict = {
        "task_id": task_id,
        "task_kind": "command",
        "tool_call_id": tool_call_id,
        "outcome": "completed",
    }
    if stop_reason is not None:
        payload["stop_reason"] = stop_reason
    return _ev(seq, BACKGROUND_TASK_ENDED, payload)


def _turn_started(seq: int, delivery_id: str, task_id: str = "t-1") -> dict:
    return _ev(
        seq,
        BACKGROUND_TURN_STARTED,
        {
            "delivery_id": delivery_id,
            "deliveries": [{"delivery_id": delivery_id, "task_id": task_id, "task_kind": "command"}],
            "task_id": task_id,
            "task_kind": "command",
        },
    )


def _turn_ended(seq: int, delivery_id: str, task_id: str = "t-1", stop_reason: str = "end_turn") -> dict:
    return _ev(
        seq,
        BACKGROUND_TURN_ENDED,
        {
            "delivery_id": delivery_id,
            "deliveries": [{"delivery_id": delivery_id, "task_id": task_id, "task_kind": "command"}],
            "task_id": task_id,
            "task_kind": "command",
            "stopReason": stop_reason,
        },
    )


def _agent_state(
    seq: int,
    *,
    active_task_ids: list[str] | None = None,
    pending_delivery_ids: list[str] | None = None,
    background_turn_delivery_id: str | None = None,
    active_overflow: int = 0,
    pending_overflow: int = 0,
) -> dict:
    payload: dict = {
        "state": "idle",
        "turn": "idle",
        "open_question_ids": [],
        "active_background_tasks_overflow": active_overflow,
        "pending_deliveries_overflow": pending_overflow,
    }
    if active_task_ids is not None:
        payload["active_background_task_ids"] = active_task_ids
    if pending_delivery_ids is not None:
        payload["pending_delivery_ids"] = pending_delivery_ids
    if background_turn_delivery_id is not None:
        payload["background_turn_delivery_id"] = background_turn_delivery_id
    return _ev(seq, AGENT_STATE, payload)


def _all_events(engine, sid: str) -> list[CodeMinionsSessionEvent]:
    with Session(engine) as db:
        return list(
            db.exec(
                select(CodeMinionsSessionEvent)
                .where(CodeMinionsSessionEvent.session_id == sid)
                .order_by(CodeMinionsSessionEvent.generation, CodeMinionsSessionEvent.seq)
            ).all()
        )


def _run_delivery_replay_marker(engine) -> None:
    repo = CodeMinionsEventRepository(engine=engine)
    sid = _new_session(engine)
    try:
        assert repo.open_generation(sid, 0, "st-1", 0) is True
        # Gen 1: task started, duplicate task started, task event, duplicate task event,
        # turn started, same-batch cross-seq delivery replay, task ended, duplicate task ended.
        batch1 = [
            _task_started(1, "t1"),
            _task_started(2, "t1"),  # dup (gen=1, task_id=t1)
            _task_event(3, "t1", "ev1"),
            _task_event(4, "t1", "ev1"),  # dup (gen=1, task_id=t1, event_id=ev1)
            _task_event(5, "t1", "ev2"),  # new event_id
            _turn_started(6, "d1", "t1"),
            _turn_started(7, "d1", "t1"),  # cross-seq delivery_id replay in same batch
            _turn_ended(8, "d1", "t1"),
            _turn_ended(9, "d1", "t1"),  # dup turn ended delivery_id
            _task_ended(10, "t1"),
            _task_ended(11, "t1"),  # dup (gen=1, task_id=t1)
        ]
        assert repo.store_events(sid, 1, batch1) == StoreResult.STORED
        # Cross-batch replay in same generation.
        assert repo.store_events(sid, 1, [_turn_started(12, "d1", "t1"), _task_event(13, "t1", "ev2")]) == (
            StoreResult.STORED
        )
        # Re-sending exact same (gen, seq) is idempotent and does not corrupt seq 6.
        assert repo.store_events(sid, 1, [_turn_started(6, "d1", "t1")]) == StoreResult.STORED

        # Gen 2: cross-gen delivery_id replay is still ignored, while task_id=t1 in gen 2 is fresh.
        assert repo.open_generation(sid, 1, "st-2", 0) is True
        assert (
            repo.store_events(
                sid,
                2,
                [_turn_started(1, "d1", "t1"), _task_started(2, "t1"), _task_event(3, "t1", "ev1")],
            )
            == StoreResult.STORED
        )

        rows = _all_events(engine, sid)
        by_gen_seq = {(r.generation, r.seq): r.kind for r in rows}
        assert by_gen_seq[(1, 1)] == BACKGROUND_TASK_STARTED
        assert by_gen_seq[(1, 2)] == BACKGROUND_EVENT_IGNORED
        assert by_gen_seq[(1, 3)] == BACKGROUND_TASK_EVENT
        assert by_gen_seq[(1, 4)] == BACKGROUND_EVENT_IGNORED
        assert by_gen_seq[(1, 5)] == BACKGROUND_TASK_EVENT
        assert by_gen_seq[(1, 6)] == BACKGROUND_TURN_STARTED
        assert by_gen_seq[(1, 7)] == BACKGROUND_EVENT_IGNORED
        assert by_gen_seq[(1, 8)] == BACKGROUND_TURN_ENDED
        assert by_gen_seq[(1, 9)] == BACKGROUND_EVENT_IGNORED
        assert by_gen_seq[(1, 10)] == BACKGROUND_TASK_ENDED
        assert by_gen_seq[(1, 11)] == BACKGROUND_EVENT_IGNORED
        assert by_gen_seq[(1, 12)] == BACKGROUND_EVENT_IGNORED
        assert by_gen_seq[(1, 13)] == BACKGROUND_EVENT_IGNORED
        assert by_gen_seq[(2, 1)] == BACKGROUND_EVENT_IGNORED
        assert by_gen_seq[(2, 2)] == BACKGROUND_TASK_STARTED
        assert by_gen_seq[(2, 3)] == BACKGROUND_TASK_EVENT

        # Contiguous stored_seq and acked_seq on gen 2.
        assert repo.position(sid).stored_seq == 3
        assert repo.mark_acked(sid, 2, 3) == StoreResult.STORED
        assert repo.position(sid).acked_seq == 3

        # Repository helpers: background_task_started_ordinals and background_task_ended_after.
        started_ordinals = repo.background_task_started_ordinals(sid, ["t1", "missing"])
        assert list(started_ordinals.keys()) == ["t1"]
        t1_first_ord = next(r.ordinal for r in rows if (r.generation, r.seq) == (1, 1))
        assert started_ordinals["t1"] == t1_first_ord
        ended = repo.background_task_ended_after(sid, t1_first_ord)
        assert [r.payload["task_id"] for r in ended] == ["t1"]
        assert repo.background_task_ended_after(sid, ended[0].ordinal) == []
    finally:
        _cleanup_sessions(engine, [sid])


def _run_stopping_and_stopped_fencing(engine) -> None:
    repo = CodeMinionsEventRepository(engine=engine)
    s_stopping = _new_session(engine, state=SessionState.WORK)
    s_revoked = _new_session(engine, state=SessionState.STOPPING, revoked=True)
    s_stopped = _new_session(engine, state=SessionState.STOPPED)
    s_failed = _new_session(engine, state=SessionState.FAILED)
    try:
        # Start a background turn while WORK, then transition to STOPPING so its matching turn.ended is allowed,
        # while an orphaned turn.ended (d-orphan) is rewritten to BACKGROUND_EVENT_IGNORED (unmatched_turn_end).
        repo.open_generation(s_stopping, 0, "st-1", 0)
        assert repo.store_events(s_stopping, 1, [_turn_started(1, "d-open", "t1")]) == StoreResult.STORED
        with Session(engine) as db:
            db.exec(
                update(CodeMinionsSession)
                .where(CodeMinionsSession.id == s_stopping)
                .values(state=SessionState.STOPPING)
            )
            db.commit()
        stopping_batch = [
            _task_started(2, "t1"),
            _task_event(3, "t1", "e1"),
            _turn_started(4, "d-new", "t1"),
            _task_ended(5, "t1", stop_reason="session_stopping"),
            _turn_ended(6, "d-open", "t1", stop_reason="cancelled"),
            _turn_ended(7, "d-new", "t1", stop_reason="cancelled"),
        ]
        assert repo.store_events(s_stopping, 1, stopping_batch) == StoreResult.STORED
        assert repo.mark_acked(s_stopping, 1, 7) == StoreResult.STORED
        assert repo.position(s_stopping).acked_seq == 7
        stopping_rows = _all_events(engine, s_stopping)
        assert [r.kind for r in stopping_rows] == [
            BACKGROUND_TURN_STARTED,
            BACKGROUND_EVENT_IGNORED,
            BACKGROUND_EVENT_IGNORED,
            BACKGROUND_EVENT_IGNORED,
            BACKGROUND_TASK_ENDED,
            BACKGROUND_TURN_ENDED,
            BACKGROUND_EVENT_IGNORED,
        ]
        assert stopping_rows[-1].payload["reason"] == "unmatched_turn_end"

        # revoked / STOPPED / FAILED: suppress ALL 5 background kinds AND late agent.update while keeping acked_seq contiguous.
        for sid in (s_revoked, s_stopped, s_failed):
            repo.open_generation(sid, 0, "st-1", 0)
            batch = [
                _task_started(1, "t1"),
                _task_event(2, "t1", "e1"),
                _turn_started(3, "d1", "t1"),
                _task_ended(4, "t1"),
                _turn_ended(5, "d1", "t1"),
                _ev(
                    6,
                    "agent.update",
                    {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "late"}}},
                ),
            ]
            assert repo.store_events(sid, 1, batch) == StoreResult.STORED
            assert repo.mark_acked(sid, 1, 6) == StoreResult.STORED
            assert repo.position(sid).acked_seq == 6
            assert [r.kind for r in _all_events(engine, sid)] == [BACKGROUND_EVENT_IGNORED] * 6
    finally:
        _cleanup_sessions(engine, [s_stopping, s_revoked, s_stopped, s_failed])


def _has_active_bg_hold(engine, session_id: str) -> bool:
    with Session(engine) as db:
        pos = db.get(CodeMinionsChannelPosition, session_id)
        if pos is None:
            return False
        if pos.background_overflow_at is not None:
            return True
        rows = db.exec(
            select(CodeMinionsBackgroundTask).where(
                CodeMinionsBackgroundTask.session_id == session_id,
                CodeMinionsBackgroundTask.generation == pos.generation,
            )
        ).all()
        return any(r.status == "running" or r.pending_delivery_id is not None for r in rows)


def _run_background_hold_agent_state_overflow_precedence(engine) -> None:
    repo = CodeMinionsEventRepository(engine=engine)
    sid = _new_session(engine, state=SessionState.WORK)
    try:
        assert repo.open_generation(sid, 0, "st-1", 0) is True
        assert _has_active_bg_hold(engine, sid) is False

        # Start task t1 -> active background task row holds wakefulness.
        assert repo.store_events(sid, 1, [_task_started(1, "t1")]) == StoreResult.STORED
        assert _has_active_bg_hold(engine, sid) is True

        # Newer agent.state with active_background_tasks_overflow > 0 MUST NOT prune t1 even if list is empty.
        assert (
            repo.store_events(
                sid,
                1,
                [_agent_state(2, active_task_ids=[], active_overflow=2)],
            )
            == StoreResult.STORED
        )
        assert _has_active_bg_hold(engine, sid) is True
        ctx = repo.agent_contexts([sid])[sid]
        view = agent_view(ctx)
        assert view is not None
        assert view.active_background_task_ids == ("t1",)
        assert view.active_background_tasks_overflow == 2
        assert view.active_background_tasks == 3

        # Newer agent.state with active_overflow == 0 prunes stale t1, but pending_deliveries_overflow keeps hold True.
        assert (
            repo.store_events(
                sid,
                1,
                [_agent_state(3, active_task_ids=[], active_overflow=0, pending_overflow=1)],
            )
            == StoreResult.STORED
        )
        assert _has_active_bg_hold(engine, sid) is True
        view = agent_view(repo.agent_contexts([sid])[sid])
        assert view is not None
        assert view.active_background_task_ids == ()
        assert view.active_background_tasks == 0
        assert view.pending_deliveries_overflow == 1

        # Clearing pending_deliveries_overflow drops hold to False.
        assert (
            repo.store_events(
                sid,
                1,
                [_agent_state(4, active_task_ids=[], pending_delivery_ids=[], active_overflow=0, pending_overflow=0)],
            )
            == StoreResult.STORED
        )
        assert _has_active_bg_hold(engine, sid) is False

        # Starting a new task sets hold True; open_generation advances generation so old-gen tasks no longer hold.
        assert repo.store_events(sid, 1, [_task_started(5, "t2")]) == StoreResult.STORED
        assert _has_active_bg_hold(engine, sid) is True
        assert repo.open_generation(sid, 1, "st-2", 0) is True
        assert _has_active_bg_hold(engine, sid) is False
    finally:
        _cleanup_sessions(engine, [sid])


def _run_agent_contexts_and_user_session_view_background_wiring(engine) -> None:
    events_repo = CodeMinionsEventRepository(engine=engine)
    approvals_repo = CodeMinionsApprovalRepository(engine=engine)
    sessions_repo = CodeMinionsSessionRepository(engine=engine)
    sid = _new_session(engine, state=SessionState.WORK, limit_scope="project")
    try:
        events_repo.open_generation(sid, 0, "st-1", 0)
        # Gen 1 task should be excluded once gen 2 opens.
        events_repo.store_events(sid, 1, [_task_started(1, "old-gen-task")])
        events_repo.open_generation(sid, 1, "st-2", 0)
        events_repo.store_events(
            sid,
            2,
            [
                _task_started(1, "t1"),
                _task_started(2, "t2"),
                _task_ended(3, "t2"),
                _agent_state(
                    4,
                    active_task_ids=["t1"],
                    pending_delivery_ids=["d-pending"],
                    background_turn_delivery_id="d-running",
                    active_overflow=1,
                    pending_overflow=0,
                ),
            ],
        )

        session = sessions_repo.get(sid)
        assert session is not None
        [view] = session_views(approvals_repo, events_repo, [session])
        assert view.limit_scope == "project"
        assert view.agent is not None
        assert view.agent.active_background_task_ids == ("t1",)
        assert view.agent.active_background_tasks_overflow == 1
        assert view.agent.active_background_tasks == 2
        assert view.agent.pending_delivery_ids == ("d-pending",)
        assert view.agent.background_turn_delivery_id == "d-running"
        assert view.agent.pending_deliveries_overflow == 0
    finally:
        _cleanup_sessions(engine, [sid])


# --- Offline / SQLite tests (always run) ---


def test_reconcile_background_state_ordinal_and_retired_rules():
    t1 = SimpleNamespace(generation=2, seq=1, ordinal=10, kind=BACKGROUND_TASK_STARTED, payload={"task_id": "t1"})
    old_snap = SimpleNamespace(
        generation=2,
        seq=2,
        ordinal=9,
        payload={"active_background_task_ids": [], "active_background_tasks_overflow": 0},
    )
    # Snapshot ordinal <= max task ordinal must NOT prune t1.
    bg = reconcile_background_state(generation=2, task_events=[t1], snapshot=old_snap)
    assert bg.active_task_ids == ("t1",)
    assert bg.active_background_tasks == 1
    assert bg.background_hold is True

    # Retired snapshot AND pre-retirement task_events are ignored (CR-013).
    retired_snap = SimpleNamespace(
        generation=2,
        seq=5,
        ordinal=20,
        payload={"active_background_task_ids": [], "pending_delivery_ids": ["d1"], "pending_deliveries_overflow": 3},
    )
    bg_retired = reconcile_background_state(generation=2, task_events=[t1], snapshot=retired_snap, retired=(2, 5))
    assert bg_retired.active_task_ids == ()
    assert bg_retired.background_hold is False
    assert bg_retired.pending_delivery_ids == ()
    assert bg_retired.pending_deliveries_overflow == 0


def test_background_event_payloads_match_vendored_contract_schema():
    from codemie.clients.codeminions_contract import contract

    schema = contract.load(1)
    for event in (
        _task_started(1, "t1"),
        _task_event(2, "t1", "ev1"),
        _task_ended(3, "t1"),
        _turn_started(4, "d1", "t1"),
        _turn_ended(5, "d1", "t1"),
    ):
        schema.check_event_payload(event["kind"], event["payload"])


def test_is_background_delivery_conflict_detects_postgres_diag_constraint():
    from sqlalchemy.exc import IntegrityError

    from codemie.repository.codeminions_event_repository import _is_background_delivery_conflict
    from codemie.rest_api.models.codeminions import SESSION_EVENT_BACKGROUND_DELIVERY_INDEX_NAME

    fake_db = SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql")))
    orig = SimpleNamespace(diag=SimpleNamespace(constraint_name=SESSION_EVENT_BACKGROUND_DELIVERY_INDEX_NAME))
    exc = IntegrityError("INSERT", {}, orig)
    assert _is_background_delivery_conflict(fake_db, exc) is True
    other = IntegrityError("INSERT", {}, SimpleNamespace(diag=SimpleNamespace(constraint_name="other_idx")))
    assert _is_background_delivery_conflict(fake_db, other) is False


def test_store_events_delivery_replay_marker_sqlite(sqlite_engine):
    _run_delivery_replay_marker(sqlite_engine)


def test_store_events_savepoint_fallback_on_delivery_unique_index_sqlite(sqlite_engine, monkeypatch):
    """When a concurrent race bypasses the pre-check, the savepoint fallback catches
    ``uq_codeminions_events_background_delivery`` and rewrites only the colliding row."""
    from codemie.repository import codeminions_event_repository as event_repo_mod

    repo = CodeMinionsEventRepository(engine=sqlite_engine)
    sid = _new_session(sqlite_engine)
    try:
        assert repo.open_generation(sid, 0, "st-1", 0) is True
        assert repo.store_events(sid, 1, [_turn_started(1, "d-race", "t1")]) == StoreResult.STORED
        # Bypass pre-check so the bulk INSERT hits uq_codeminions_events_background_delivery directly.
        monkeypatch.setattr(event_repo_mod, "_filter_background_rows", lambda _db, _sid, _gen, rows, _st, _rev: rows)
        assert repo.store_events(sid, 1, [_turn_started(2, "d-race", "t1"), _task_started(3, "t2")]) == (
            StoreResult.STORED
        )
        by_seq = {r.seq: r.kind for r in _all_events(sqlite_engine, sid)}
        assert by_seq == {1: BACKGROUND_TURN_STARTED, 2: BACKGROUND_EVENT_IGNORED, 3: BACKGROUND_TASK_STARTED}
        assert repo.position(sid).stored_seq == 3
        assert _has_active_bg_hold(sqlite_engine, sid) is True
    finally:
        _cleanup_sessions(sqlite_engine, [sid])


def test_store_events_stopping_and_stopped_fencing_sqlite(sqlite_engine):
    _run_stopping_and_stopped_fencing(sqlite_engine)


def test_store_events_background_hold_agent_state_overflow_precedence_sqlite(sqlite_engine):
    _run_background_hold_agent_state_overflow_precedence(sqlite_engine)


def test_agent_contexts_and_user_session_view_background_wiring_sqlite(sqlite_engine):
    _run_agent_contexts_and_user_session_view_background_wiring(sqlite_engine)


# --- PostgreSQL tests (run in CI when HOSTED_TEST_DATABASE_URL is set) ---


@_SKIP_PG
def test_store_events_delivery_replay_marker_pg(pg_engine):
    _run_delivery_replay_marker(pg_engine)


@_SKIP_PG
def test_store_events_stopping_and_stopped_fencing_pg(pg_engine):
    _run_stopping_and_stopped_fencing(pg_engine)


@_SKIP_PG
def test_store_events_background_hold_agent_state_overflow_precedence_pg(pg_engine):
    _run_background_hold_agent_state_overflow_precedence(pg_engine)


@_SKIP_PG
def test_agent_contexts_and_user_session_view_background_wiring_pg(pg_engine):
    _run_agent_contexts_and_user_session_view_background_wiring(pg_engine)


@_SKIP_PG
def test_store_events_savepoint_fallback_on_delivery_unique_index_pg(pg_engine, monkeypatch):
    from codemie.repository import codeminions_event_repository as event_repo_mod

    repo = CodeMinionsEventRepository(engine=pg_engine)
    sid = _new_session(pg_engine)
    try:
        assert repo.open_generation(sid, 0, "st-1", 0) is True
        assert repo.store_events(sid, 1, [_turn_started(1, "d-race-pg", "t1")]) == StoreResult.STORED
        monkeypatch.setattr(event_repo_mod, "_filter_background_rows", lambda _db, _sid, _gen, rows, _st, _rev: rows)
        assert repo.store_events(sid, 1, [_turn_started(2, "d-race-pg", "t1"), _task_started(3, "t2")]) == (
            StoreResult.STORED
        )
        by_seq = {r.seq: r.kind for r in _all_events(pg_engine, sid)}
        assert by_seq == {1: BACKGROUND_TURN_STARTED, 2: BACKGROUND_EVENT_IGNORED, 3: BACKGROUND_TASK_STARTED}
        assert repo.position(sid).stored_seq == 3
        assert _has_active_bg_hold(sqlite_engine, sid) is True
    finally:
        _cleanup_sessions(pg_engine, [sid])
