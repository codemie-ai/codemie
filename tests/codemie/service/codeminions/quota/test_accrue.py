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

"""``accrue`` against a real (sqlite) database: month splits, idempotence, project isolation and the cursor life."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, SQLModel, select

from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
)
from codemie.rest_api.models.codeminions_quota import CodeMinionsComputeUsage
from codemie.service.codeminions.quota.accrual import accrue
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsComputeUsage.__table__,
]
MONTH_END = datetime(2026, 1, 31, 23, 0, tzinfo=UTC)


@pytest.fixture
def db():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _session(db, *, project="a", user="u1", state=SessionState.WORK, cursor=MONTH_END, bound=False, size="standard"):
    row = CodeMinionsSession(
        user_id=user, task="t", configuration={}, project=project, state=state, phase=SessionPhase.WORK, size=size
    )
    row.usage_cursor = cursor
    db.add(row)
    db.flush()
    if bound:
        db.add(CodeMinionsBinding(session_id=row.id, actor_name=f"actor-{row.id}"))
    db.commit()
    return row.id


def _usage(db) -> dict[tuple[str, str, int], float]:
    rows = db.exec(select(CodeMinionsComputeUsage)).all()
    return {(r.project, r.user_id, r.month_start.month): r.seconds for r in rows}


def _cursor(db, session_id):
    db.expire_all()
    return db.get(CodeMinionsSession, session_id).usage_cursor


def test_run_across_month_end_splits_per_month(db):
    sid = _session(db)

    accrue(db, sid, MONTH_END + timedelta(minutes=90))

    assert _usage(db) == {("a", "u1", 1): 3600.0, ("a", "u1", 2): 1800.0}


def test_second_accrue_with_same_now_adds_nothing(db):
    sid = _session(db)
    now = MONTH_END + timedelta(minutes=90)

    accrue(db, sid, now)
    accrue(db, sid, now)

    assert _usage(db) == {("a", "u1", 1): 3600.0, ("a", "u1", 2): 1800.0}


def test_projects_do_not_touch_each_other(db):
    a = _session(db, project="a")
    _session(db, project="b", cursor=MONTH_END + timedelta(minutes=30))

    accrue(db, a, MONTH_END + timedelta(minutes=10))

    assert _usage(db) == {("a", "u1", 1): 600.0}


def test_members_of_one_project_have_their_own_rows(db):
    one = _session(db, user="u1")
    two = _session(db, user="u2")
    now = MONTH_END + timedelta(minutes=10)

    accrue(db, one, now)
    accrue(db, two, now)

    assert _usage(db) == {("a", "u1", 1): 600.0, ("a", "u2", 1): 600.0}


def test_session_outside_compute_states_accrues_nothing_and_clears_cursor_after_final_seconds(db):
    sid = _session(db, state=SessionState.SUSPENDED)

    accrue(db, sid, MONTH_END + timedelta(minutes=10))

    assert _usage(db) == {("a", "u1", 1): 600.0}  # the final seconds up to the transition
    assert _cursor(db, sid) is None

    accrue(db, sid, MONTH_END + timedelta(minutes=20))

    assert _usage(db) == {("a", "u1", 1): 600.0}


def test_sleeping_session_with_an_open_binding_accrues_zero_and_gets_no_cursor(db):
    sid = _session(db, state=SessionState.SUSPENDED, bound=True, cursor=None)

    accrue(db, sid, MONTH_END + timedelta(minutes=10))

    assert _usage(db) == {}
    assert _cursor(db, sid) is None


def test_sleeping_session_with_an_open_binding_loses_its_cursor_on_next_accrue(db):
    sid = _session(db, state=SessionState.SUSPENDED, bound=True)

    accrue(db, sid, MONTH_END + timedelta(minutes=5))

    assert _cursor(db, sid) is None
    assert _usage(db) == {("a", "u1", 1): 300.0}


def test_compute_state_keeps_accruing_after_its_binding_ended_outside_transition(db):
    sid = _session(db, state=SessionState.WORK, bound=True)
    binding = db.exec(select(CodeMinionsBinding).where(CodeMinionsBinding.session_id == sid)).one()
    binding.ended_at = datetime(2026, 1, 31, 23, 6)
    db.add(binding)
    db.commit()

    accrue(db, sid, MONTH_END + timedelta(minutes=8))

    assert _cursor(db, sid) is not None  # the state, not the binding, decides
    assert _usage(db) == {("a", "u1", 1): 480.0}


def test_slot_holder_without_cursor_gets_initial_cursor_and_no_usage(db):
    sid = _session(db, cursor=None)
    now = MONTH_END + timedelta(minutes=5)

    accrue(db, sid, now)

    assert _usage(db) == {}
    assert _cursor(db, sid).replace(tzinfo=UTC) == now


def test_session_without_project_accrues_nothing(db):
    sid = _session(db, project=None)

    accrue(db, sid, MONTH_END + timedelta(minutes=10))

    assert _usage(db) == {}


def test_two_sizes_accrue_to_two_rows_of_plain_seconds(db):
    small = _session(db, size="standard")
    other = _session(db, size="large")
    now = MONTH_END + timedelta(minutes=10)

    accrue(db, small, now)
    accrue(db, other, now)

    rows = db.exec(select(CodeMinionsComputeUsage)).all()
    assert {(r.size, r.seconds) for r in rows} == {("standard", 600.0), ("large", 600.0)}
