# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""Opt-in tests running the scheduler-run claim/sweep/guarded-create SQL against a real Postgres.

Skipped unless RUN_NOW_PG_TEST_URL is set to an admin connection URL (a role allowed to CREATE DATABASE),
e.g. postgresql://user:password@localhost:5432/postgres. Each test run creates a uniquely named scratch
database, creates only the scheduler_runs and workflow_executions tables in it, and always drops the database afterwards; the
database named in the URL is only used to issue CREATE/DROP DATABASE and is never otherwise touched.
"""

import asyncio
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from unittest.mock import AsyncMock, patch
from sqlalchemy import create_engine, insert, text
from sqlalchemy.engine import make_url

from codemie.core.workflow_models.workflow_execution import WorkflowExecution, WorkflowExecutionStatusEnum
from codemie.repository.scheduler_run_repository import SchedulerRunRepository
from codemie.rest_api.models.scheduler_run import SchedulerRun
from codemie.triggers.bindings import manual_runs

ADMIN_URL = os.getenv("RUN_NOW_PG_TEST_URL")

pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="RUN_NOW_PG_TEST_URL not set (opt-in real-Postgres tests)")

TABLE = "codemie.scheduler_runs"


@pytest.fixture
def pg_engine(monkeypatch):
    admin = create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    db_name = f"run_now_test_{uuid.uuid4().hex[:12]}"
    scratch = None
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{db_name}"'))
        scratch = create_engine(make_url(ADMIN_URL).set(database=db_name))
        with scratch.begin() as conn:
            conn.execute(text("CREATE SCHEMA codemie"))
        SchedulerRun.__table__.create(scratch)
        WorkflowExecution.__table__.create(scratch)
        monkeypatch.setattr(SchedulerRunRepository, "_get_engine", staticmethod(lambda: scratch))
        yield scratch
    finally:
        if scratch is not None:
            scratch.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
        admin.dispose()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _insert(engine, **overrides) -> str:
    fields = {"scheduler_id": "sched-1", "status": "running", "trigger": "manual", "started_at": _now(), **overrides}
    run = SchedulerRun(**fields)
    with engine.begin() as conn:
        conn.execute(insert(SchedulerRun.__table__).values(**run.model_dump()))
    return run.id


def _row(engine, run_id: str) -> dict:
    with engine.connect() as conn:
        return dict(conn.execute(text(f"SELECT * FROM {TABLE} WHERE id = :id"), {"id": run_id}).mappings().one())


def _race(fn_a, fn_b):
    """Run two callables truly concurrently (barrier-aligned) and return both results."""
    barrier = threading.Barrier(2)
    results: list = [None, None]

    def runner(i, fn):
        barrier.wait()
        results[i] = fn()

    threads = [threading.Thread(target=runner, args=(i, fn)) for i, fn in enumerate((fn_a, fn_b))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results


# ── claim ────────────────────────────────────────────────────────────────────


def test_claim_succeeds_once_then_loses(pg_engine):
    run_id = _insert(pg_engine, input_data={"triggeredBy": {"id": "u1"}}, started_at=_now() - timedelta(minutes=5))
    repo = SchedulerRunRepository()
    claimed_at = _now()

    assert repo.claim_manual_run(run_id, claimed_at) is True
    assert repo.claim_manual_run(run_id, _now()) is False

    row = _row(pg_engine, run_id)
    assert row["status"] == "running"
    assert row["input_data"]["claimedAt"] == claimed_at.isoformat()
    assert row["input_data"]["triggeredBy"] == {"id": "u1"}  # existing keys preserved
    assert abs(row["started_at"].replace(tzinfo=timezone.utc) - claimed_at) < timedelta(seconds=1)  # started_at reset


def test_claim_handles_null_input_data(pg_engine):
    run_id = _insert(pg_engine)

    assert SchedulerRunRepository().claim_manual_run(run_id, _now()) is True
    assert "claimedAt" in _row(pg_engine, run_id)["input_data"]


def test_claim_and_list_handle_sql_null_input_data(pg_engine):
    run_id = _insert(pg_engine)
    with pg_engine.begin() as conn:
        conn.execute(text(f"UPDATE {TABLE} SET input_data = NULL WHERE id = :id"), {"id": run_id})
    repo = SchedulerRunRepository()

    assert [r.id for r in repo.list_unclaimed_manual_runs()] == [run_id]
    assert repo.claim_manual_run(run_id, _now()) is True


def test_claim_ignores_non_running_run(pg_engine):
    run_id = _insert(pg_engine, status="failed")

    assert SchedulerRunRepository().claim_manual_run(run_id, _now()) is False


def test_concurrent_claims_have_exactly_one_winner(pg_engine):
    run_id = _insert(pg_engine)
    repo = SchedulerRunRepository()

    results = _race(lambda: repo.claim_manual_run(run_id, _now()), lambda: repo.claim_manual_run(run_id, _now()))

    assert sorted(results) == [False, True]


def test_list_unclaimed_returns_only_unclaimed_running_manual_runs(pg_engine):
    old = _insert(pg_engine, started_at=_now() - timedelta(minutes=10))
    null_input = _insert(pg_engine, input_data=None)
    _insert(pg_engine, input_data={"claimedAt": "2026-01-01T00:00:00+00:00"})
    _insert(pg_engine, trigger="scheduled")
    _insert(pg_engine, status="completed")

    ids = [r.id for r in SchedulerRunRepository().list_unclaimed_manual_runs()]

    assert ids == [old, null_input]  # ordered by started_at


# ── guarded create ───────────────────────────────────────────────────────────


def _new_run(scheduler_id="sched-1") -> SchedulerRun:
    return SchedulerRun(scheduler_id=scheduler_id, status="running", trigger="manual", started_at=_now())


def test_guarded_create_inserts_then_conflicts(pg_engine):
    repo = SchedulerRunRepository()

    assert repo.create_run_guarded(_new_run()) is None
    assert repo.create_run_guarded(_new_run()) == "Scheduler is already running"
    assert repo.create_run_guarded(_new_run("sched-2")) is None  # other schedulers unaffected


def test_guarded_create_extra_conflict_blocks_insert(pg_engine):
    run = _new_run()

    assert SchedulerRunRepository().create_run_guarded(run, lambda: "datasource busy") == "datasource busy"
    with pg_engine.connect() as conn:
        assert conn.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar_one() == 0


def test_concurrent_guarded_creates_allow_exactly_one(pg_engine):
    repo = SchedulerRunRepository()

    def slow_check():
        time.sleep(0.5)  # hold the advisory lock so the second caller must queue behind it
        return None

    results = _race(
        lambda: repo.create_run_guarded(_new_run(), slow_check),
        lambda: repo.create_run_guarded(_new_run(), slow_check),
    )

    assert sorted(results, key=lambda r: r is not None) == [None, "Scheduler is already running"]
    with pg_engine.connect() as conn:
        assert conn.execute(text(f"SELECT count(*) FROM {TABLE} WHERE status = 'running'")).scalar_one() == 1


# ── stale / interrupted sweeps ───────────────────────────────────────────────


def _assert_failed_stale(engine, run_id: str, message: str):
    row = _row(engine, run_id)
    assert row["status"] == "failed"
    assert row["finished_at"] is not None
    assert row["duration_ms"] is not None and row["duration_ms"] >= 0
    assert row["error_data"] == {"type": "Stale", "message": message}


def _assert_untouched(engine, run_id: str, status: str = "running"):
    row = _row(engine, run_id)
    assert row["status"] == status
    assert row["finished_at"] is None
    assert row["error_data"] is None


def test_fail_interrupted_runs_fails_scheduled_and_claimed_but_keeps_unclaimed_manual(pg_engine):
    old = _now() - timedelta(hours=1)
    scheduled = _insert(pg_engine, trigger="scheduled", started_at=old)
    claimed = _insert(pg_engine, input_data={"claimedAt": "x"}, started_at=old)
    unclaimed = _insert(pg_engine, started_at=old)
    unclaimed_null = _insert(pg_engine, input_data=None, started_at=old)
    done = _insert(pg_engine, trigger="scheduled", status="completed")

    count = SchedulerRunRepository().fail_interrupted_runs()

    assert count == 2
    _assert_failed_stale(pg_engine, scheduled, "Interrupted by trigger engine restart")
    _assert_failed_stale(pg_engine, claimed, "Interrupted by trigger engine restart")
    assert _row(pg_engine, claimed)["duration_ms"] == pytest.approx(3_600_000, abs=60_000)
    _assert_untouched(pg_engine, unclaimed)
    _assert_untouched(pg_engine, unclaimed_null)
    _assert_untouched(pg_engine, done, "completed")


def test_fail_interrupted_runs_spares_runs_still_executing_in_this_process(pg_engine):
    old = _now() - timedelta(hours=1)
    alive = _insert(pg_engine, trigger="scheduled", started_at=old)
    alive_claimed = _insert(pg_engine, input_data={"claimedAt": "x"}, started_at=old)
    dead = _insert(pg_engine, trigger="scheduled", started_at=old)

    count = SchedulerRunRepository().fail_interrupted_runs({alive, alive_claimed})

    assert count == 1
    _assert_failed_stale(pg_engine, dead, "Interrupted by trigger engine restart")
    _assert_untouched(pg_engine, alive)
    _assert_untouched(pg_engine, alive_claimed)


def test_fail_stale_unclaimed_fails_only_old_unclaimed_manual_runs(pg_engine):
    old = _now() - timedelta(hours=1)
    stale = _insert(pg_engine, started_at=old)
    stale_null = _insert(pg_engine, input_data=None, started_at=old)
    fresh = _insert(pg_engine)
    claimed_old = _insert(pg_engine, input_data={"claimedAt": "x"}, started_at=old)
    scheduled_old = _insert(pg_engine, trigger="scheduled", started_at=old)

    count = SchedulerRunRepository().fail_stale_unclaimed(900)

    assert count == 2
    _assert_failed_stale(pg_engine, stale, "not picked up by trigger engine")
    _assert_failed_stale(pg_engine, stale_null, "not picked up by trigger engine")
    for run_id in (fresh, claimed_old, scheduled_old):
        _assert_untouched(pg_engine, run_id)


def test_fail_overlong_fails_any_running_run_past_max_duration(pg_engine):
    old = _now() - timedelta(hours=7)
    scheduled = _insert(pg_engine, trigger="scheduled", started_at=old)
    claimed = _insert(pg_engine, input_data={"claimedAt": "x"}, started_at=old)
    fresh = _insert(pg_engine, trigger="scheduled")
    done = _insert(pg_engine, status="completed", started_at=old)

    count = SchedulerRunRepository().fail_overlong(6 * 3600)

    assert count == 2
    _assert_failed_stale(pg_engine, scheduled, "exceeded max run duration")
    _assert_failed_stale(pg_engine, claimed, "exceeded max run duration")
    _assert_untouched(pg_engine, fresh)
    _assert_untouched(pg_engine, done, "completed")


@pytest.mark.parametrize("late_status", ["completed", "failed", "skipped"])
def test_late_actor_update_does_not_overwrite_swept_run(pg_engine, late_status):
    run_id = _insert(pg_engine, input_data={"claimedAt": "x"}, started_at=_now() - timedelta(hours=7))
    repo = SchedulerRunRepository()
    assert repo.fail_overlong(6 * 3600) == 1

    repo.update(run_id, {"status": late_status, "duration_ms": 5, "result_data": {"content": "late"}})

    _assert_failed_stale(pg_engine, run_id, "exceeded max run duration")
    assert _row(pg_engine, run_id)["result_data"] is None


# ── history: a manual run is found through the history queries ──────────────


def test_manual_run_is_listed_in_history_and_readable_with_its_logs(pg_engine):
    logs = [
        {"timestamp": "2026-10-05T09:00:00+00:00", "level": "INFO", "message": "Run started"},
        {"timestamp": "2026-10-05T09:00:07+00:00", "level": "INFO", "message": "Run completed"},
    ]
    started = _now() - timedelta(seconds=7)
    run_id = _insert(
        pg_engine,
        status="completed",
        started_at=started,
        finished_at=started + timedelta(seconds=7),
        duration_ms=7000,
        conversation_id="conv-1",
        logs=logs,
    )
    _insert(pg_engine, scheduler_id="sched-2")  # another scheduler's run stays out of this history
    repo = SchedulerRunRepository()

    runs, total = repo.list_runs(scheduler_id="sched-1")
    run = repo.get_by_id(run_id)
    page, log_total = repo.get_logs_page(run_id)

    assert total == 1
    assert [r.id for r in runs] == [run_id]
    assert (run.trigger, run.status, run.duration_ms, run.conversation_id) == ("manual", "completed", 7000, "conv-1")
    # the column is timezone-naive, so compare the stored instants without tzinfo
    assert run.started_at == started.replace(tzinfo=None)
    assert run.finished_at == (started + timedelta(seconds=7)).replace(tzinfo=None)
    assert (page, log_total) == (logs, 2)


# ── interrupted runs whose workflow execution is still active ────────────────


def _insert_execution(engine, status: WorkflowExecutionStatusEnum, **columns) -> str:
    """A recovery-managed root execution by default (non-null generation, no parent); `columns` override."""
    execution_id = uuid.uuid4().hex
    values = {"recovery_generation": 1, **columns}
    with engine.begin() as conn:
        conn.execute(
            insert(WorkflowExecution.__table__).values(
                id=uuid.uuid4().hex, workflow_id="wf-1", execution_id=execution_id, overall_status=status, **values
            )
        )
    return execution_id


def _linked_run(
    engine, execution_status: WorkflowExecutionStatusEnum | None, execution_columns: dict | None = None, **overrides
) -> str:
    """A running scheduled run left by the previous leader, linked to an execution in `execution_status` (None: no link)."""
    execution_id = (
        _insert_execution(engine, execution_status, **(execution_columns or {})) if execution_status else None
    )
    fields = {"trigger": "scheduled", "started_at": _now() - timedelta(hours=1), **overrides}
    return _insert(engine, resource_execution_id=execution_id, **fields)


ACTIVE = [
    WorkflowExecutionStatusEnum.IN_PROGRESS,
    WorkflowExecutionStatusEnum.RECOVERING,
    WorkflowExecutionStatusEnum.NOT_STARTED,
]
NOT_ACTIVE = [
    WorkflowExecutionStatusEnum.SUCCEEDED,
    WorkflowExecutionStatusEnum.FAILED,
    WorkflowExecutionStatusEnum.NEEDS_TRIAGE,
]


def test_list_interrupted_runs_of_active_workflows_returns_only_runs_with_an_active_execution(pg_engine):
    active = {status: _linked_run(pg_engine, status) for status in ACTIVE}
    for status in NOT_ACTIVE:
        _linked_run(pg_engine, status)
    _linked_run(pg_engine, None)  # no linked execution
    _linked_run(pg_engine, WorkflowExecutionStatusEnum.IN_PROGRESS, status="completed")  # not running
    claimed = _linked_run(
        pg_engine, WorkflowExecutionStatusEnum.IN_PROGRESS, trigger="manual", input_data={"claimedAt": "x"}
    )
    _linked_run(
        pg_engine, WorkflowExecutionStatusEnum.IN_PROGRESS, trigger="manual"
    )  # unclaimed manual: not interrupted

    runs = SchedulerRunRepository().list_interrupted_runs_of_active_workflows()

    assert sorted(r.id for r in runs) == sorted([*active.values(), claimed])
    assert all(r.resource_execution_id for r in runs)


def test_list_interrupted_runs_of_active_workflows_ignores_executions_recovery_does_not_manage(pg_engine):
    managed = _linked_run(pg_engine, WorkflowExecutionStatusEnum.IN_PROGRESS)
    _linked_run(pg_engine, WorkflowExecutionStatusEnum.IN_PROGRESS, {"recovery_generation": None})  # no recovery record
    _linked_run(
        pg_engine, WorkflowExecutionStatusEnum.IN_PROGRESS, {"parent_execution_id": "some-parent"}
    )  # not a root

    runs = SchedulerRunRepository().list_interrupted_runs_of_active_workflows()

    assert [r.id for r in runs] == [managed]


def test_list_interrupted_runs_of_active_workflows_skips_runs_in_flight_here(pg_engine):
    alive = _linked_run(pg_engine, WorkflowExecutionStatusEnum.IN_PROGRESS)
    other = _linked_run(pg_engine, WorkflowExecutionStatusEnum.RECOVERING)

    runs = SchedulerRunRepository().list_interrupted_runs_of_active_workflows({alive})

    assert [r.id for r in runs] == [other]


def test_leadership_sweep_keeps_active_linked_runs_and_fails_the_rest(pg_engine):
    kept = [_linked_run(pg_engine, status) for status in ACTIVE]
    failed = [_linked_run(pg_engine, status) for status in NOT_ACTIVE] + [_linked_run(pg_engine, None)]
    unclaimed = _linked_run(pg_engine, None, trigger="manual")
    reattached: list[str] = []

    async def fake_reattach(repo, run):
        reattached.append(run.id)

    with (
        patch.object(manual_runs, "reattach_run", AsyncMock(side_effect=fake_reattach)),
        patch.object(manual_runs, "is_workflow_recovery_enabled", return_value=True),
    ):
        asyncio.run(manual_runs.fail_interrupted_runs())

    assert sorted(reattached) == sorted(kept)
    for run_id in kept + [unclaimed]:
        _assert_untouched(pg_engine, run_id)
    for run_id in failed:
        _assert_failed_stale(pg_engine, run_id, "Interrupted by trigger engine restart")
