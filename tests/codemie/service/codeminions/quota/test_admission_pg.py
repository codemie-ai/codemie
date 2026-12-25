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

"""The admission gate on PostgreSQL: the per-project advisory lock serialises activations, so concurrent ones admit
only what fits. Needs ``HOSTED_TEST_DATABASE_URL`` (an isolated database); skipped without it."""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, text
from sqlmodel import Session

from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
)
from codemie.rest_api.models.codeminions_quota import CodeMinionsComputeUsage
from codemie.configs import config
from codemie.service.codeminions.quota import admission
from codemie.service.codeminions.quota.admission import ADMISSION_LOCK_NS, gate, project_lock_key
from codemie.service.codeminions.quota.policy import limits_for
from codemie.service.codeminions.sessions.refusals import (
    AdmissionBusy,
    MemberConcurrency,
    MemberQuota,
    ProjectConcurrency,
    TooManySessions,
)

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsComputeUsage.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
]
LIMITS = limits_for("adm")
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"], pool_size=25)
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_admission_pg'))"))
        for table in TABLES:
            table.create(conn, checkfirst=True)
    yield engine
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM codeminions_sessions WHERE project LIKE 'adm%'"))
        conn.execute(text("DELETE FROM codeminions_compute_usage WHERE project = 'adm-w' AND user_id = 'u1'"))
    engine.dispose()


@pytest.fixture(autouse=True)
def roomy_ceiling(monkeypatch):
    """Keep the per-user ceiling out of the way: it equals the member cap by default and would refuse first."""
    monkeypatch.setattr(config, "CODEMINIONS_USER_LIVE_MAX", 100)


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(engine=engine)


def _insert(repo, user, project="adm"):
    return repo.insert_session(
        user_id=user, task="t", configuration={}, actor_name=f"a-{user}-{project}", project=project
    )


def _seed(engine, *, user="u1", project="adm", state=SessionState.WORK, binding=None):
    with Session(engine) as db:
        row = CodeMinionsSession(
            size="standard",
            user_id=user,
            task="t",
            configuration={},
            project=project,
            state=state,
            phase=SessionPhase.SETUP if state == SessionState.STARTING else SessionPhase.WORK,
        )
        db.add(row)
        db.flush()
        if binding is not None:
            db.add(
                CodeMinionsBinding(
                    session_id=row.id, actor_name=f"a-{row.id}", ended_at=NOW if binding == "ended" else None
                )
            )
        db.commit()
        db.refresh(row)
        return row


def _race(calls):
    """Run the callables at once, each on its own thread and connection; (results, errors) in call order."""
    barrier = threading.Barrier(len(calls))

    def run(call):
        barrier.wait()
        try:
            return call(), None
        except Exception as exc:  # noqa: BLE001  # the refusal is the outcome under test
            return None, exc

    with ThreadPoolExecutor(len(calls)) as pool:
        outcomes = list(pool.map(run, calls))
    return [r for r, _ in outcomes], [e for _, e in outcomes]


def test_two_connections_race_for_the_last_project_slot(engine, repo):
    for i in range(LIMITS.project_concurrency - 1):
        _seed(engine, user=f"fill{i}")
    results, errors = _race([lambda: _insert(repo, "racer-1"), lambda: _insert(repo, "racer-2")])
    assert sum(r is not None for r in results) == 1
    assert [type(e) for e in errors if e] == [ProjectConcurrency]


def test_twenty_concurrent_activations_never_exceed_the_cap(engine, repo):
    results, errors = _race([lambda user=f"user-{i}": _insert(repo, user) for i in range(20)])
    assert sum(r is not None for r in results) == LIMITS.project_concurrency
    assert all(isinstance(e, ProjectConcurrency) for e in errors if e)


def test_two_projects_race_for_the_last_slot_of_the_user_ceiling(engine, repo, monkeypatch):
    monkeypatch.setattr(config, "CODEMINIONS_USER_LIVE_MAX", 2)
    _seed(engine, user="ceil-u", project="adm-c0")
    results, errors = _race([lambda: _insert(repo, "ceil-u", "adm-c1"), lambda: _insert(repo, "ceil-u", "adm-c2")])
    assert sum(r is not None for r in results) == 1
    assert [type(e) for e in errors if e] == [TooManySessions]


def test_refusal_leaves_state_and_version(engine, repo):
    for _ in range(LIMITS.member_concurrency):
        _seed(engine, user="u1", project="adm-r")
    parked = _seed(engine, user="u1", project="adm-r", state=SessionState.STOPPED, binding="ended")
    with pytest.raises(MemberConcurrency):
        repo.transition(parked.id, parked.version, [SessionState.STOPPED], SessionState.RESUMING)
    after = repo.get(parked.id)
    assert (after.state, after.version) == (SessionState.STOPPED, parked.version)


def test_member_cap_leaves_another_member_admitted(engine, repo):
    for _ in range(LIMITS.member_concurrency):
        _seed(engine, user="u1", project="adm-m")
    with pytest.raises(MemberConcurrency):
        _insert(repo, "u1", "adm-m")
    assert _insert(repo, "u2", "adm-m").state == SessionState.STARTING


def test_open_binding_on_a_stopped_session_keeps_its_slot(engine, repo):
    for _ in range(LIMITS.member_concurrency):
        _seed(engine, user="u1", project="adm-b", state=SessionState.STOPPED, binding="open")
    with pytest.raises(MemberConcurrency):
        _insert(repo, "u1", "adm-b")


def test_lock_timeout_is_admission_busy(engine, monkeypatch):
    monkeypatch.setattr(admission, "LOCK_TIMEOUT_MS", 200)
    holder = engine.connect()
    holder.execute(text("BEGIN"))
    holder.execute(
        text("SELECT pg_advisory_xact_lock(:ns, :key)"), {"ns": ADMISSION_LOCK_NS, "key": project_lock_key("adm-t")}
    )
    try:
        with Session(engine) as db, pytest.raises(AdmissionBusy):
            gate(
                db, CodeMinionsSession(user_id="u1", task="t", configuration={}, project="adm-t", size="standard"), NOW
            )
    finally:
        holder.rollback()
        holder.close()


def test_different_projects_take_different_locks(engine, monkeypatch):
    monkeypatch.setattr(admission, "LOCK_TIMEOUT_MS", 200)
    assert project_lock_key("adm-a") != project_lock_key("adm-b")
    holder = engine.connect()
    holder.execute(text("BEGIN"))
    holder.execute(
        text("SELECT pg_advisory_xact_lock(:ns, :key)"), {"ns": ADMISSION_LOCK_NS, "key": project_lock_key("adm-a")}
    )
    try:
        with Session(engine) as db:
            gate(
                db, CodeMinionsSession(user_id="u1", task="t", configuration={}, project="adm-b", size="standard"), NOW
            )
        with Session(engine) as db, pytest.raises(AdmissionBusy):
            gate(
                db, CodeMinionsSession(user_id="u1", task="t", configuration={}, project="adm-a", size="standard"), NOW
            )
    finally:
        holder.rollback()
        holder.close()


def test_concurrent_wakes_of_one_users_sessions_at_an_exhausted_quota_are_all_refused(engine, repo):
    with Session(engine) as db:
        db.add(
            CodeMinionsComputeUsage(
                project="adm-w",
                user_id="u1",
                month_start=datetime(2026, 12, 1, tzinfo=UTC),
                size="standard",
                seconds=LIMITS.member_compute_seconds,
            )
        )
        db.commit()
    parked = [_seed(engine, project="adm-w", state=SessionState.SUSPENDED, binding="ended") for _ in range(3)]
    results, errors = _race(
        [lambda s=s: repo.transition(s.id, s.version, [SessionState.SUSPENDED], SessionState.RESUMING) for s in parked]
    )
    assert all(r is None for r in results)
    assert [type(e) for e in errors] == [MemberQuota] * 3
