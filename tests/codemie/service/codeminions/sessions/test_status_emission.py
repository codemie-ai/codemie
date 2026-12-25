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

"""The guarded state writers emit one ``session.status`` per real state change, through the injected recorder,
inside the writer's transaction: none for a lost guard, a state-keeping step end or a retried pass. The bodies and
fixtures other than ``engine`` are reused by ``test_status_emission_pg.py``."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import delete
from sqlmodel import Session, SQLModel, select

from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository, RowEnd, SnapshotStart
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
)
from codemie.service.codeminions.channel.outbox import agent_message, control_message_id
from codemie.service.codeminions.sessions.events import make_status_recorder
from tests.codemie.sqlite_harness import constrained_sqlite_engine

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


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def events(engine):
    return CodeMinionsEventRepository(engine=engine)


@pytest.fixture
def repo(engine, events):
    return CodeMinionsSessionRepository(engine=engine, recorder=make_status_recorder(events))


@pytest.fixture
def created(engine, repo):
    """A fresh ``starting`` session with an open binding; removed afterwards (rows cascade with it)."""
    session = repo.insert_session(user_id="u1", task="t", configuration={}, actor_name=f"cm-{id(repo)}")
    yield session
    with Session(engine) as db:
        db.exec(delete(CodeMinionsOutboxMessage).where(CodeMinionsOutboxMessage.session_id == session.id))
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == session.id))
        db.commit()


def statuses(engine, sid: str) -> list[dict[str, Any]]:
    statement = (
        select(CodeMinionsSessionEvent)
        .where(CodeMinionsSessionEvent.session_id == sid, CodeMinionsSessionEvent.kind == "session.status")
        .order_by(CodeMinionsSessionEvent.ordinal)
    )
    with Session(engine) as db:
        rows = list(db.exec(statement).all())
    assert all((row.source, row.generation) == ("platform", 0) for row in rows)
    return [row.payload for row in rows]


def to_work(repo, session: CodeMinionsSession) -> CodeMinionsSession:
    assert repo.transition(session.id, session.version, [SessionState.STARTING], SessionState.WORK, phase="work")
    return repo.get(session.id)


def to_suspended(repo, session: CodeMinionsSession) -> tuple[CodeMinionsSession, str]:
    snapshot_id = repo.begin_snapshot(
        session.id, session.version, SnapshotReason.SUSPEND, "tag-s", SnapshotStart(to_state=SessionState.SUSPENDING)
    )
    assert snapshot_id
    assert repo.end_step(
        session.id,
        control_message_id(snapshot_id),
        SessionState.SUSPENDED,
        RowEnd(snapshot_id, SnapshotRowState.READY, "uid-s"),
    )
    return repo.get(session.id), snapshot_id


def test_insert_session_emits_no_status(engine, created):
    assert statuses(engine, created.id) == []


def test_transition_emits_one_status_per_real_change(engine, repo, created):
    to_work(repo, created)
    assert statuses(engine, created.id) == [{"status": "working"}]


def test_transition_that_loses_its_guard_emits_nothing(engine, repo, created):
    assert not repo.transition(created.id, created.version + 7, [SessionState.STARTING], SessionState.FAILED)
    assert statuses(engine, created.id) == []


def test_a_retried_pass_on_the_same_version_emits_once(engine, repo, created):
    for _ in range(2):  # a reconcile pass retried with the version it read: the second loses the guard
        repo.transition(created.id, created.version, [SessionState.STARTING], SessionState.FAILED)
    assert statuses(engine, created.id) == [{"status": "failed"}]


def test_transition_with_a_message_records_the_status_too(engine, repo, created):
    binding = repo.open_binding(created.id)
    work = to_work(repo, created)
    assert repo.transition(
        work.id, work.version, [SessionState.WORK], SessionState.RESUMING, message=agent_message(binding.id, "t", 0)
    )
    assert statuses(engine, created.id) == [{"status": "working"}, {"status": "waking"}]


def test_transition_to_stopped_carries_continue_until(engine, repo, created):
    work = to_work(repo, created)
    stop_id = repo.begin_snapshot(
        work.id, work.version, SnapshotReason.STOP, "tag-x", SnapshotStart(to_state=SessionState.STOPPING)
    )
    assert repo.end_step(
        work.id, control_message_id(stop_id), SessionState.STOPPING, RowEnd(stop_id, SnapshotRowState.READY, "u")
    )
    stopping = repo.get(work.id)
    assert repo.transition(stopping.id, stopping.version, [SessionState.STOPPING], SessionState.STOPPED)

    *_, stopped = statuses(engine, created.id)
    assert stopped["status"] == "stopped"
    assert stopped["continue_until"].startswith(str(repo.get(work.id).continue_until.date()))


def test_begin_snapshot_emits_when_it_moves_the_state(engine, repo, created):
    snapshot_id = repo.begin_snapshot(
        created.id,
        created.version,
        SnapshotReason.PHASE_SWITCH,
        "tag-p",
        SnapshotStart(to_state=SessionState.WORK, phase=SessionPhase.WORK),
    )
    assert snapshot_id
    assert statuses(engine, created.id) == [{"status": "working"}]


def test_begin_snapshot_without_a_state_move_emits_nothing(engine, repo, created):
    work = to_work(repo, created)
    assert repo.begin_snapshot(work.id, work.version, SnapshotReason.PHASE_SWITCH, "tag-p")
    assert repo.begin_snapshot(work.id, work.version, SnapshotReason.PHASE_SWITCH, "tag-q") is None  # lost guard
    assert statuses(engine, created.id) == [{"status": "working"}]


def test_end_step_emits_on_change_and_not_when_it_keeps_the_state(engine, repo, created):
    work = to_work(repo, created)
    kept = repo.begin_snapshot(work.id, work.version, SnapshotReason.PHASE_SWITCH, "tag-k")
    assert repo.end_step(work.id, control_message_id(kept), SessionState.WORK, RowEnd(kept, SnapshotRowState.READY))
    suspended, snapshot_id = to_suspended(repo, repo.get(work.id))
    # The retried end of the same step loses its guard.
    assert not repo.end_step(
        suspended.id, control_message_id(snapshot_id), SessionState.SUSPENDED, RowEnd(snapshot_id, "failed")
    )
    assert statuses(engine, created.id) == [{"status": "working"}, {"status": "falling_asleep"}, {"status": "sleeping"}]


def test_stop_suspended_emits_stopping_once(engine, repo, created):
    suspended, snapshot_id = to_suspended(repo, to_work(repo, created))
    assert repo.stop_suspended(suspended.id, suspended.version, snapshot_id, stop_reason="admin")
    assert not repo.stop_suspended(suspended.id, suspended.version, snapshot_id, stop_reason="admin")
    assert statuses(engine, created.id)[-1] == {"status": "stopping"}
    assert [s["status"] for s in statuses(engine, created.id)].count("stopping") == 1


def test_a_recorder_failure_rolls_the_write_back(engine, created):
    def refuse(*_args) -> None:
        raise RuntimeError("refused")

    repo = CodeMinionsSessionRepository(engine=engine, recorder=refuse)
    with pytest.raises(RuntimeError):
        repo.transition(created.id, created.version, [SessionState.STARTING], SessionState.FAILED)
    assert repo.get(created.id).state == SessionState.STARTING


def test_the_recorder_gets_the_writes_fields(engine, created):
    seen: list[tuple[str, str, dict[str, Any]]] = []

    def record(_db, _sid, old, new, fields) -> None:
        seen.append((old, new, fields))

    repo = CodeMinionsSessionRepository(engine=engine, recorder=record)
    assert repo.transition(created.id, created.version, [SessionState.STARTING], SessionState.FAILED, phase="work")
    assert seen == [(SessionState.STARTING, SessionState.FAILED, {"phase": "work"})]
