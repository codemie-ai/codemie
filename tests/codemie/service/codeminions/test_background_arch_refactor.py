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

"""Targeted regression tests for the EPMCDME-19280 architectural refactoring (Findings 1-14)."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import Session

from codemie.clients.codeminions_contract import contract
from codemie.configs import config
from codemie.repository import codeminions_background_ingest as bg_ingest
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository, StoreResult
from codemie.repository.codeminions_session_repository import IDLE_BACKSTOP_FACTOR, CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    BackgroundTaskStatus,
    CodeMinionsBackgroundTask,
    CodeMinionsBinding,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    OutboxState,
    SessionPhase,
    SessionState,
    utcnow,
)
from codemie.service.codeminions.channel.ingest import REJECTED_KIND, _checked
from codemie.service.codeminions.event_kinds import (
    AGENT_TURN_END,
    BACKGROUND_EVENT_IGNORED,
    BACKGROUND_TASK_ENDED,
    BACKGROUND_TASK_EVENT,
    BACKGROUND_TASK_STARTED,
    BACKGROUND_TURN_ENDED,
    BACKGROUND_TURN_STARTED,
    SESSION_STATUS,
    USER_MESSAGE,
)
from codemie.service.codeminions.gateway_summary import GatewaySummaries, open_parents
from codemie.service.codeminions_chat.background_materializer import close_post_window_background_tasks
from codemie.service.codeminions_chat.background_projection import _bg_id, background_task_started
from codemie.service.codeminions_chat.chat_projection import PageContext, _bg_tool_tag
from codemie.service.codeminions_chat.feed_minion_source import _is_terminal_status
from codemie.service.codeminions_chat.frame_fold import (
    BG_MESSAGE_MAX_BYTES,
    append_background_message,
    apply_background_update,
)
from codemie.service.codeminions_chat.frame_home import resolve_event_homes
from codemie.service.codeminions_chat.page_context import page_context
from codemie.service.codeminions_chat.user_sessions import UserEvent


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_type, _compiler, **_kw):
    return "JSON"


_TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOutboxMessage.__table__,
]


@pytest.fixture()
def sqlite_engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    CodeMinionsSession.metadata.create_all(engine, tables=_TABLES)
    yield engine
    engine.dispose()


def _new_work_session(engine, *, state_since) -> str:
    sid = str(uuid4())
    with Session(engine) as db:
        db.add(
            CodeMinionsSession(
                id=sid,
                user_id="u1",
                task="t",
                state=SessionState.WORK,
                phase=SessionPhase.WORK,
                state_since=state_since,
            )
        )
        db.commit()
    return sid


def _host_ev(seq: int, kind: str, payload: dict, source: str = "agent") -> dict:
    return {"seq": seq, "time": "2026-12-24T10:00:00Z", "kind": kind, "source": source, "payload": payload}


def test_finding_3_host_ingest_rejects_backend_only_kinds_and_terminal_requires_platform():
    loaded = contract.load(1)
    sid = str(uuid4())
    for kind in (SESSION_STATUS, USER_MESSAGE, "llm.refused", "quota.warning", BACKGROUND_EVENT_IGNORED):
        raw = {
            "session": sid,
            "seq": 1,
            "time": "2026-12-24T10:00:00Z",
            "kind": kind,
            "source": "agent",
            "payload": {"status": "stopped"},
        }
        checked = _checked(raw, sid, loaded, sid)
        assert checked["kind"] == REJECTED_KIND

    spoofed = UserEvent(seq=10, time="t", kind=SESSION_STATUS, source="agent", payload={"status": "stopped"})
    legit = UserEvent(seq=11, time="t", kind=SESSION_STATUS, source="platform", payload={"status": "stopped"})
    assert _is_terminal_status(spoofed) is False
    assert _is_terminal_status(legit) is True


def test_finding_1_5_13_atomic_pending_delivery_backstop_and_stuck_autonomous_turn(sqlite_engine):
    sessions = CodeMinionsSessionRepository(engine=sqlite_engine)
    events = CodeMinionsEventRepository(engine=sqlite_engine)
    now = utcnow()
    ancient = now - timedelta(seconds=(IDLE_BACKSTOP_FACTOR + 2) * config.CODEMINIONS_IDLE_S)
    old = now - timedelta(seconds=config.CODEMINIONS_IDLE_S + 30)
    quiet_before = now - timedelta(seconds=config.CODEMINIONS_IDLE_S)
    backstop_before = now - timedelta(seconds=IDLE_BACKSTOP_FACTOR * config.CODEMINIONS_IDLE_S)

    # 1. Task ends with delivery_id -> tracked pending_delivery_id holds wakefulness indefinitely (AC2/D5) until
    #    delivered or stopped, while unbounded background_overflow_at expires at backstop_before.
    sid = _new_work_session(sqlite_engine, state_since=ancient)
    assert events.open_generation(sid, 0, "st-1", 0) is True
    assert (
        events.store_events(
            sid,
            1,
            [
                _host_ev(1, BACKGROUND_TASK_STARTED, {"task_id": "t1", "task_kind": "command"}),
                _host_ev(2, BACKGROUND_TASK_ENDED, {"task_id": "t1", "outcome": "completed", "delivery_id": "d1"}),
            ],
        )
        == StoreResult.STORED
    )
    with Session(sqlite_engine) as db:
        db.exec(update(CodeMinionsSessionEvent).where(CodeMinionsSessionEvent.session_id == sid).values(stored_at=old))
        db.exec(
            update(CodeMinionsBackgroundTask)
            .where(CodeMinionsBackgroundTask.session_id == sid)
            .values(updated_at=ancient)
        )
        db.commit()
    assert sid not in sessions.idle_candidate_ids(quiet_before, backstop_before=backstop_before)

    # Clearing pending_delivery_id + aging background_overflow_at past backstop releases the session.
    with Session(sqlite_engine) as db:
        db.exec(
            update(CodeMinionsBackgroundTask)
            .where(CodeMinionsBackgroundTask.session_id == sid)
            .values(pending_delivery_id=None)
        )
        db.exec(
            update(CodeMinionsChannelPosition)
            .where(CodeMinionsChannelPosition.session_id == sid)
            .values(background_overflow_at=ancient)
        )
        db.commit()
    assert sid in sessions.idle_candidate_ids(quiet_before, backstop_before=backstop_before)

    # 2. Stuck BACKGROUND_TURN_STARTED past 4x backstop is NOT reclaimed while a sibling monitor is running (AC1/D1),
    #    and IS reclaimed once no running background task remains.
    sid2 = _new_work_session(sqlite_engine, state_since=ancient)
    assert events.open_generation(sid2, 0, "st-2", 0) is True
    assert (
        events.store_events(
            sid2,
            1,
            [
                _host_ev(1, BACKGROUND_TASK_STARTED, {"task_id": "mon-1", "task_kind": "monitor"}),
                _host_ev(
                    2,
                    BACKGROUND_TURN_STARTED,
                    {"delivery_id": "d-hung", "deliveries": [{"delivery_id": "d-hung", "task_id": "mon-1"}]},
                ),
            ],
        )
        == StoreResult.STORED
    )
    with Session(sqlite_engine) as db:
        db.exec(
            update(CodeMinionsSessionEvent).where(CodeMinionsSessionEvent.session_id == sid2).values(stored_at=ancient)
        )
        db.commit()
    assert sid2 not in sessions.idle_candidate_ids(quiet_before, backstop_before=backstop_before)

    with Session(sqlite_engine) as db:
        db.exec(
            update(CodeMinionsBackgroundTask)
            .where(CodeMinionsBackgroundTask.session_id == sid2)
            .values(status=BackgroundTaskStatus.COMPLETED)
        )
        db.commit()
    assert sid2 in sessions.idle_candidate_ids(quiet_before, backstop_before=backstop_before)


def test_ai_review_fixes_clear_status_preservation_queued_fg_frame_home_and_post_window_progress(sqlite_engine):
    # #2: clear_active_background_tasks preserves completed/failed status while clearing pending_delivery_id.
    events = CodeMinionsEventRepository(engine=sqlite_engine)
    sessions = CodeMinionsSessionRepository(engine=sqlite_engine)
    sid = _new_work_session(sqlite_engine, state_since=utcnow())
    assert events.open_generation(sid, 0, "st-1", 0) is True
    assert (
        events.store_events(
            sid,
            1,
            [
                _host_ev(1, BACKGROUND_TASK_STARTED, {"task_id": "t-done", "task_kind": "command"}),
                _host_ev(2, BACKGROUND_TASK_ENDED, {"task_id": "t-done", "outcome": "completed", "delivery_id": "d1"}),
                _host_ev(3, BACKGROUND_TASK_STARTED, {"task_id": "t-run", "task_kind": "monitor"}),
            ],
        )
        == StoreResult.STORED
    )
    with Session(sqlite_engine) as db:
        bg_ingest.clear_active_background_tasks(db, sid)
        db.commit()
        done_row = db.get(CodeMinionsBackgroundTask, (sid, 1, "t-done"))
        run_row = db.get(CodeMinionsBackgroundTask, (sid, 1, "t-run"))
        assert done_row is not None and done_row.status == BackgroundTaskStatus.COMPLETED
        assert done_row.pending_delivery_id is None
        assert run_row is not None and run_row.status == BackgroundTaskStatus.STOPPED

    # #9: has_foreground_turn excludes a PENDING-only outbox user message or one queued behind an autonomous turn.
    sid_fg = _new_work_session(sqlite_engine, state_since=utcnow())
    assert events.open_generation(sid_fg, 0, "st-fg", 0) is True
    with events.unit_of_work() as db:
        events.insert_gateway_event_in(
            db, sid_fg, USER_MESSAGE, {"text": "queued", "message_id": "m-pending"}, "2026-12-24T10:00:00Z", "user"
        )
        db.add(
            CodeMinionsOutboxMessage(
                session_id=sid_fg, message_id="m-pending", kind="session.message", state=OutboxState.PENDING
            )
        )
        db.commit()
    assert sessions.has_foreground_turn(sid_fg, utcnow()) is False

    with Session(sqlite_engine) as db:
        db.exec(
            update(CodeMinionsOutboxMessage)
            .where(CodeMinionsOutboxMessage.session_id == sid_fg, CodeMinionsOutboxMessage.message_id == "m-pending")
            .values(state=OutboxState.ACCEPTED)
        )
        db.commit()
    assert sessions.has_foreground_turn(sid_fg, utcnow()) is True

    # #7: background.task.started and background.task.ended resolve to the same home even without ancestors on end.
    repo_stub = SimpleNamespace(
        tool_call_ordinals=lambda _sid, _ids: {"tc-outer": 2, "tc-inner": 4},
        background_task_started_ordinals_by_gen=lambda _sid, _ids: {(1, "t-nested"): 5},
    )
    ev_start = SimpleNamespace(
        seq=5,
        generation=1,
        kind=BACKGROUND_TASK_STARTED,
        payload={"task_id": "t-nested", "tool_call_id": "tc-inner", "ancestor_tool_call_ids": ["tc-outer"]},
    )
    ev_end = SimpleNamespace(
        seq=9,
        generation=1,
        kind=BACKGROUND_TASK_ENDED,
        payload={"task_id": "t-nested", "tool_call_id": "tc-inner"},
    )
    homes = resolve_event_homes(repo_stub, "s1", [ev_start, ev_end])
    assert homes[5] == 2
    assert homes[9] == 2

    # #8: close_post_window_background_tasks applies post-window progress events before ended events.
    thought = {
        "id": "agent:tc-mon",
        "in_progress": True,
        "aborted": False,
        "message": "",
        "metadata": {"background_task": {"task_id": "t-mon", "kind": "monitor", "state": "running", "exit_code": None}},
    }
    folds = {("s1", 1): SimpleNamespace(thoughts=[thought])}
    spans = {1: SimpleNamespace(start=1)}
    ev_rows_progress = [
        SimpleNamespace(
            ordinal=7,
            time="t",
            kind=BACKGROUND_TASK_EVENT,
            source="agent",
            generation=1,
            payload={"task_id": "t-mon", "task_kind": "monitor", "summary": "Tick 1"},
        )
    ]
    ev_rows_ended = [
        SimpleNamespace(
            ordinal=8,
            time="t",
            kind=BACKGROUND_TASK_ENDED,
            source="agent",
            generation=1,
            payload={"task_id": "t-mon", "task_kind": "monitor", "outcome": "completed", "summary": "Done"},
        )
    ]
    sources = SimpleNamespace(
        events=SimpleNamespace(
            background_task_events_after=lambda *_a, **_kw: ev_rows_progress,
            background_task_ended_after=lambda *_a, **_kw: ev_rows_ended,
            latest_of_kinds=lambda *_a, **_kw: {},
        )
    )
    close_post_window_background_tasks(
        sources, SimpleNamespace(id="s1", state=SessionState.WORK), folds, spans, [], upto=5
    )
    assert thought["in_progress"] is False
    assert thought["message"] == "Tick 1\nDone"
    assert thought["metadata"]["background_task"]["state"] == "completed"


def test_finding_13_autonomous_turn_rate_cap(sqlite_engine, monkeypatch):
    monkeypatch.setattr(bg_ingest, "MAX_AUTONOMOUS_TURNS_PER_WINDOW", 2)
    events = CodeMinionsEventRepository(engine=sqlite_engine)
    sid = _new_work_session(sqlite_engine, state_since=utcnow())
    assert events.open_generation(sid, 0, "st-1", 0) is True
    batch = [
        _host_ev(1, BACKGROUND_TASK_STARTED, {"task_id": "t3", "task_kind": "command"}),
        _host_ev(2, BACKGROUND_TASK_ENDED, {"task_id": "t3", "outcome": "completed", "delivery_id": "d3"}),
        _host_ev(3, BACKGROUND_TURN_STARTED, {"delivery_id": "d1", "deliveries": []}),
        _host_ev(4, BACKGROUND_TURN_STARTED, {"delivery_id": "d2", "deliveries": []}),
        _host_ev(
            5,
            BACKGROUND_TURN_STARTED,
            {"delivery_id": "d3", "deliveries": [{"delivery_id": "d3", "task_id": "t3"}]},
        ),
    ]
    assert events.store_events(sid, 1, batch) == StoreResult.STORED
    rows = events.page_after(sid, 0, 10)
    assert [r.kind for r in rows[2:]] == [BACKGROUND_TURN_STARTED, BACKGROUND_TURN_STARTED, BACKGROUND_EVENT_IGNORED]
    assert rows[4].payload["reason"] == "autonomous_turn_rate_limit"
    # Rate-limited turn still clears pending_delivery_id on t3 so the sandbox can sleep cleanly.
    with Session(sqlite_engine) as db:
        t3 = db.get(CodeMinionsBackgroundTask, (sid, 1, "t3"))
        assert t3 is not None
        assert t3.status == BackgroundTaskStatus.COMPLETED
        assert t3.pending_delivery_id is None


def test_background_task_started_and_ended_store_task_kind(sqlite_engine):
    events = CodeMinionsEventRepository(engine=sqlite_engine)
    sid = _new_work_session(sqlite_engine, state_since=utcnow())
    assert events.open_generation(sid, 0, "st-1", 0) is True
    batch = [
        _host_ev(1, BACKGROUND_TASK_STARTED, {"task_id": "t-bash", "task_kind": "bash"}),
        _host_ev(2, BACKGROUND_TASK_STARTED, {"task_id": "t-mon", "task_kind": "monitor"}),
        _host_ev(3, BACKGROUND_TASK_STARTED, {"task_id": "t-sub", "task_kind": "subagent"}),
        _host_ev(4, BACKGROUND_TASK_ENDED, {"task_id": "t-end-only", "task_kind": "subagent", "outcome": "completed"}),
    ]
    assert events.store_events(sid, 1, batch) == StoreResult.STORED
    with Session(sqlite_engine) as db:
        assert db.get(CodeMinionsBackgroundTask, (sid, 1, "t-bash")).task_kind == "bash"
        assert db.get(CodeMinionsBackgroundTask, (sid, 1, "t-mon")).task_kind == "monitor"
        assert db.get(CodeMinionsBackgroundTask, (sid, 1, "t-sub")).task_kind == "subagent"
        assert db.get(CodeMinionsBackgroundTask, (sid, 1, "t-end-only")).task_kind == "subagent"


def test_background_task_events_after_per_task_recent_tail_chronological(sqlite_engine):
    events = CodeMinionsEventRepository(engine=sqlite_engine)
    sid = _new_work_session(sqlite_engine, state_since=utcnow())
    assert events.open_generation(sid, 0, "st-1", 0) is True
    batch = [
        _host_ev(1, BACKGROUND_TASK_EVENT, {"task_id": "quiet", "event_id": "q-1", "summary": "Q1"}),
        *[
            _host_ev(i + 2, BACKGROUND_TASK_EVENT, {"task_id": "noisy", "event_id": f"n-{i}", "summary": f"N{i}"})
            for i in range(60)
        ],
        _host_ev(62, BACKGROUND_TASK_EVENT, {"task_id": "quiet", "event_id": "q-2", "summary": "Q2"}),
    ]
    assert events.store_events(sid, 1, batch) == StoreResult.STORED
    tail = events.background_task_events_after(sid, 0, ["noisy", "quiet"], per_task_limit=50)
    assert [r.ordinal for r in tail] == sorted(r.ordinal for r in tail)
    noisy_summaries = [r.payload["summary"] for r in tail if r.payload["task_id"] == "noisy"]
    quiet_summaries = [r.payload["summary"] for r in tail if r.payload["task_id"] == "quiet"]
    assert quiet_summaries == ["Q1", "Q2"]
    assert len(noisy_summaries) == 50
    assert noisy_summaries[0] == "N10"
    assert noisy_summaries[-1] == "N59"


def test_post_window_progress_byte_budget_retains_earliest_short_alerts_and_isolates_siblings(sqlite_engine):
    events = CodeMinionsEventRepository(engine=sqlite_engine)
    sid = _new_work_session(sqlite_engine, state_since=utcnow())
    assert events.open_generation(sid, 0, "st-1", 0) is True
    # 120 short alerts (> 100-row page size, all << 64 KiB) + 2 alerts on a quieter sibling monitor.
    batch = [
        _host_ev(1, BACKGROUND_TASK_STARTED, {"task_id": "noisy", "task_kind": "monitor"}),
        _host_ev(2, BACKGROUND_TASK_STARTED, {"task_id": "quiet", "task_kind": "monitor"}),
        _host_ev(3, BACKGROUND_TASK_EVENT, {"task_id": "quiet", "event_id": "q-1", "summary": "Quiet-1"}),
        *[
            _host_ev(i + 4, BACKGROUND_TASK_EVENT, {"task_id": "noisy", "event_id": f"n-{i}", "summary": f"Alert-{i}"})
            for i in range(120)
        ],
        _host_ev(124, BACKGROUND_TASK_EVENT, {"task_id": "quiet", "event_id": "q-2", "summary": "Quiet-2"}),
    ]
    assert events.store_events(sid, 1, batch) == StoreResult.STORED
    noisy_thought = {
        "id": "agent:bg:noisy",
        "in_progress": True,
        "aborted": False,
        "message": "",
        "metadata": {"background_task": {"task_id": "noisy", "kind": "monitor", "state": "running", "exit_code": None}},
    }
    quiet_thought = {
        "id": "agent:bg:quiet",
        "in_progress": True,
        "aborted": False,
        "message": "",
        "metadata": {"background_task": {"task_id": "quiet", "kind": "monitor", "state": "running", "exit_code": None}},
    }
    folds = {(sid, 1): SimpleNamespace(thoughts=[noisy_thought, quiet_thought])}
    spans = {1: SimpleNamespace(start=1)}
    sources = SimpleNamespace(events=events)
    close_post_window_background_tasks(
        sources, SimpleNamespace(id=sid, state=SessionState.WORK), folds, spans, [], upto=2
    )
    noisy_lines = noisy_thought["message"].splitlines()
    assert len(noisy_lines) == 120
    assert noisy_lines[0] == "Alert-0"
    assert noisy_lines[-1] == "Alert-119"
    assert quiet_thought["message"] == "Quiet-1\nQuiet-2"


def test_alembic_env_advisory_lock_acquire_and_release_including_on_error():
    import ast
    from contextlib import contextmanager
    from pathlib import Path

    from sqlalchemy import text as sa_text

    env_path = Path(__file__).resolve().parents[4] / "src" / "external" / "alembic" / "env.py"
    source = env_path.read_text()
    assert "pg_try_advisory_lock(hashtext(:key))" in source
    assert "pg_advisory_unlock(hashtext(:key))" in source

    calls: list[str] = []

    class FakeResult:
        def __init__(self, value):
            self._value = value

        def scalar(self):
            return self._value

    class FakeConn:
        dialect = SimpleNamespace(name="postgresql")

        def __init__(self, try_results: list[bool]):
            self._try_results = iter(try_results)

        def execute(self, stmt, params=None):
            calls.append(f"conn.execute:{stmt}:{params}")
            if "pg_try_advisory_lock" in str(stmt):
                return FakeResult(next(self._try_results))
            return FakeResult(True)

        def commit(self):
            calls.append("conn.commit")

        def rollback(self):
            calls.append("conn.rollback")

    class FakeContext:
        def __init__(self, *, fail: bool = False):
            self._fail = fail

        @contextmanager
        def begin_transaction(self):
            calls.append("begin_tx")
            yield
            calls.append("end_tx")

        def execute(self, sql):
            calls.append(f"ctx.execute:{sql}")

        def get_context(self):
            return SimpleNamespace(_ensure_version_table=lambda: calls.append("ensure_version"))

        def run_migrations(self):
            calls.append("run_migrations")
            if self._fail:
                raise RuntimeError("boom")

    ns: dict = {
        "text": sa_text,
        "codemie_config": SimpleNamespace(DEFAULT_DB_SCHEMA="codemie"),
        "time": SimpleNamespace(sleep=lambda s: calls.append(f"sleep:{s}")),
        "_ADVISORY_LOCK_POLL_SECONDS": 0.2,
    }
    tree = ast.parse(source)
    selected = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name in ("_advisory_lock_key", "_acquire_advisory_lock", "_run_with_advisory_lock")
    ]
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(env_path), "exec"), ns)  # noqa: S102

    # 1. Contended path: first try returns False -> commits immediately (drops snapshot) -> sleeps -> second try
    #    returns True -> commits -> runs migrations -> unlocks.
    ns["context"] = FakeContext(fail=False)
    ns["_run_with_advisory_lock"](FakeConn([False, True]))
    try_indices = [i for i, c in enumerate(calls) if "pg_try_advisory_lock" in c]
    assert len(try_indices) == 2
    assert calls[try_indices[0] + 1] == "conn.commit"
    assert calls[try_indices[0] + 2] == "sleep:0.2"
    assert calls[try_indices[1] + 1] == "conn.commit"
    run_idx = calls.index("run_migrations")
    unlock_idx = next(i for i, c in enumerate(calls) if "pg_advisory_unlock" in c)
    assert try_indices[1] < run_idx < unlock_idx

    # 2. Failure path: immediate lock acquired, exception in run_migrations -> rolls back and unlocks.
    calls.clear()
    ns["context"] = FakeContext(fail=True)
    with pytest.raises(RuntimeError, match="boom"):
        ns["_run_with_advisory_lock"](FakeConn([True]))
    assert any("pg_try_advisory_lock" in c for c in calls)
    assert "conn.rollback" in calls
    assert any("pg_advisory_unlock" in c for c in calls)


def test_finding_8_continued_session_older_page_closes_prior_gen_tasks():
    thought = {
        "id": "agent:tc-1",
        "in_progress": True,
        "aborted": False,
        "metadata": {
            "background_task": {"task_id": "t-gen1", "kind": "monitor", "state": "running", "exit_code": None}
        },
    }
    folds = {("s1", 1): SimpleNamespace(thoughts=[thought])}
    spans = {1: SimpleNamespace(start=1)}
    events = [
        UserEvent(
            seq=2,
            time="t",
            kind=BACKGROUND_TASK_STARTED,
            source="agent",
            payload={"task_id": "t-gen1", "task_kind": "monitor"},
            generation=1,
        )
    ]
    sources = SimpleNamespace(
        events=SimpleNamespace(
            background_task_ended_after=lambda *_a, **_kw: [],
            latest_of_kinds=lambda *_a, **_kw: {},
        )
    )
    # Session is now WORK again after Continue, in generation 2.
    session = SimpleNamespace(id="s1", state=SessionState.WORK)
    close_post_window_background_tasks(sources, session, folds, spans, events, upto=5, current_generation=2)
    assert thought["in_progress"] is False
    assert thought["aborted"] is True
    assert thought["metadata"]["background_task"]["state"] == "stopped"


def test_finding_9_gateway_summary_background_task_and_turn_ended():
    rows = [
        (1, BACKGROUND_TASK_STARTED, {"task_id": "t1", "tool_call_id": "tc-1"}),
        (1, BACKGROUND_TASK_STARTED, {"task_id": "t2"}),
        (1, BACKGROUND_TASK_ENDED, {"task_id": "t1", "tool_call_id": "tc-1"}),
    ]
    assert open_parents(rows) == {"t2"}

    summaries = GatewaySummaries(events=MagicMock(), audit=MagicMock())
    summaries._summarize_tags = MagicMock()
    summaries._turn_ended = MagicMock()

    task_row = SimpleNamespace(
        kind=BACKGROUND_TASK_ENDED, payload={"task_id": "t1", "tool_call_id": "tc-1"}, time="t", ordinal=5, generation=1
    )
    turn_row = SimpleNamespace(
        kind=BACKGROUND_TURN_ENDED, payload={"delivery_id": "d1"}, time="t", ordinal=6, generation=1
    )
    summaries._on_row("s1", task_row)
    summaries._on_row("s1", turn_row)
    summaries._summarize_tags.assert_called_once_with("s1", ["tc-1"], "t")
    summaries._turn_ended.assert_called_once_with("s1", turn_row)


def test_finding_10_page_context_counts_background_turn_ended():
    events_repo = MagicMock()
    events_repo.count_kinds_before.return_value = {
        AGENT_TURN_END: 2,
        BACKGROUND_TURN_ENDED: 3,
        "setup.done": 1,
    }
    events_repo.gateway_refusal_in_turn.return_value = False
    approvals_repo = MagicMock()
    ctx = page_context(events_repo, approvals_repo, "s1", 20, [], aliases=lambda _ids: {})
    assert ctx.turn == 5
    assert ctx.setups == 1


def test_finding_11_14_ui_alignment_parent_id_whitespace_tail_cap_and_monotonic_guard():
    # Whitespace rejected in _bg_id
    assert _bg_id("ok_id-1") == "ok_id-1"
    assert _bg_id("bad id") is None
    assert _bg_id("bad\tid") is None

    # Fallback agent:bg:<task_id> populates parent_id when parent_tool_call_id is validated in ctx.tool_calls
    ctx = PageContext(tool_calls={"tc-parent": 3})
    ev = SimpleNamespace(
        seq=5,
        kind=BACKGROUND_TASK_STARTED,
        source="agent",
        payload={"task_id": "t-sub", "task_kind": "custom_worker", "parent_tool_call_id": "tc-parent"},
    )
    frames = background_task_started(ev, ctx, _bg_tool_tag)
    assert frames is not None and frames[0].thought is not None
    assert frames[0].thought.id == "agent:bg:t-sub"
    assert frames[0].thought.parent_id == "agent:tc-parent"
    assert frames[0].thought.metadata["background_task"]["kind"] == "custom_worker"

    # 64 KiB UTF-8 tail cap with newline join
    big = "a" * BG_MESSAGE_MAX_BYTES
    tailed = append_background_message(big, "END")
    assert len(tailed.encode("utf-8")) <= BG_MESSAGE_MAX_BYTES
    assert tailed.endswith("\nEND")

    # Monotonic terminal guard: completed step ignores late running update
    current = {
        "id": "agent:tc-1",
        "in_progress": False,
        "message": "Done",
        "metadata": {"background_task": {"task_id": "t1", "kind": "monitor", "state": "completed", "exit_code": 0}},
    }
    late_running = {
        "id": "agent:bg:t1",
        "in_progress": True,
        "message": "Late tick",
        "metadata": {"background_task": {"task_id": "t1", "kind": "monitor", "state": "running", "exit_code": None}},
    }
    apply_background_update(current, late_running)
    assert current["in_progress"] is False
    assert current["message"] == "Done"
    assert current["metadata"]["background_task"]["state"] == "completed"
