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

"""Lifecycle of the PostgreSQL analytics storage: startup, background jobs, shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import threading
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.configs.config import Config
from codemie.repository.cli_analytics.ports import CliAnalyticsRuntime
from codemie.repository.cli_analytics.postgres import runtime as runtime_module
from codemie.repository.cli_analytics.postgres import user_rollup_parity_job as parity_job
from codemie.repository.cli_analytics.postgres.maintenance import MaintenanceReport
from codemie.repository.cli_analytics.postgres.runtime import PostgresAnalyticsRuntime
from codemie.repository.cli_analytics.postgres.settings import AnalyticsPgSettings
from tests.codemie.repository.cli_analytics.postgres.test_engine import SETTINGS


class LockingEngine:
    """Grants or refuses the advisory lock; records which locks were requested."""

    def __init__(self, leader: bool = True) -> None:
        self.settings = SETTINGS
        self.leader = leader
        self.locks: list[str] = []
        self.close = AsyncMock()
        self.lock_connection = MagicMock(name="connection holding the lock")

    @asynccontextmanager
    async def advisory_lock(self, name: str):
        self.locks.append(name)
        yield self.lock_connection if self.leader else None


def _runtime(engine: LockingEngine, migrate=None) -> tuple[PostgresAnalyticsRuntime, MagicMock, MagicMock]:
    migrate = migrate or MagicMock()
    runtime = PostgresAnalyticsRuntime(engine, SETTINGS, migrate=migrate)  # type: ignore[arg-type]
    runtime._refresher = MagicMock(refresh=AsyncMock(return_value=0), backlog=AsyncMock(return_value=(0, None)))
    runtime._maintainer = MagicMock(run=AsyncMock(return_value=MaintenanceReport(defaults_ready=True)))
    return runtime, migrate, runtime._maintainer


def test_runtime_implements_the_runtime_port():
    assert isinstance(PostgresAnalyticsRuntime(LockingEngine(), SETTINGS, migrate=MagicMock()), CliAnalyticsRuntime)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_start_migrates_then_prepares_partitions():
    runtime, migrate, maintainer = _runtime(LockingEngine())

    await runtime.start()

    migrate.assert_called_once_with(SETTINGS)
    maintainer.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failed_migration_is_logged_not_raised_and_retried_by_the_next_refresh():
    migrate = MagicMock(side_effect=[OSError("database is down"), OSError("still down"), None])
    runtime, _, maintainer = _runtime(LockingEngine(), migrate)

    await runtime.start()  # must not raise: the application keeps starting
    maintainer.run.assert_not_awaited()
    await runtime.refresh_rollups()  # retries the schema; nothing to refresh while it is missing
    runtime._refresher.refresh.assert_not_awaited()

    await runtime.refresh_rollups()  # 30 s later, not an hour later

    assert migrate.call_count == 3
    maintainer.run.assert_awaited_once()
    runtime._refresher.refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_migration_waiting_for_another_pods_lock_does_not_hold_up_shutdown():
    # A migration waits up to 2 minutes for another pod's migration lock. The event loop and the
    # interpreter join their executor threads on exit, so a stopping pod must not wait for it.
    entered, release, threads = threading.Event(), threading.Event(), []

    def migrate(_settings) -> None:
        threads.append(threading.current_thread())
        entered.set()
        release.wait(10)

    runtime, _, _ = _runtime(LockingEngine(), migrate)
    startup = asyncio.create_task(runtime.start())
    try:
        while not entered.is_set():
            await asyncio.sleep(0.01)
        startup.cancel()  # the application stops while the migration waits
        with contextlib.suppress(asyncio.CancelledError):
            await startup

        await asyncio.wait_for(asyncio.get_running_loop().shutdown_default_executor(), timeout=1)
        assert threads[0].daemon  # nor does the interpreter wait for it at exit
    finally:
        release.set()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")  # the thread's death is the point
@pytest.mark.asyncio
async def test_a_migration_thread_that_dies_counts_as_a_failed_migration():
    runtime, _, maintainer = _runtime(LockingEngine(), MagicMock(side_effect=SystemExit))

    await runtime.start()

    maintainer.run.assert_not_awaited()  # the schema is not assumed ready; the next job retries


@pytest.mark.asyncio
async def test_a_failed_partitioning_is_retried_by_the_next_refresh_not_the_next_maintenance():
    # Without DEFAULT partitions ingest has nowhere to write: 503 until partitioning succeeds.
    runtime, _, maintainer = _runtime(LockingEngine())
    maintainer.run.side_effect = [MaintenanceReport(defaults_ready=False), MaintenanceReport(defaults_ready=True)]

    await runtime.start()
    await runtime.refresh_rollups()  # partitions again, then refreshes
    await runtime.refresh_rollups()  # ready: only refreshes

    assert maintainer.run.await_count == 2
    assert runtime._refresher.refresh.await_count == 2


@pytest.mark.asyncio
async def test_a_maintenance_failure_before_a_refresh_does_not_stop_the_refresh():
    runtime, _, maintainer = _runtime(LockingEngine())
    maintainer.run = AsyncMock(side_effect=TimeoutError())  # e.g. an unexpected client-side timeout

    with patch.object(runtime_module, "logger"):
        await runtime.start()
        await runtime.refresh_rollups()  # retries maintenance first, as partitions are not ready

    runtime._refresher.refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_each_job_works_on_the_connection_holding_its_lock():
    # A job that held its lock connection while waiting for a second one could deadlock a small pool.
    engine = LockingEngine()
    runtime, _, maintainer = _runtime(engine)
    await runtime.start()

    await runtime.refresh_rollups()
    await runtime.run_maintenance()

    runtime._refresher.refresh.assert_awaited_with(engine.lock_connection)
    runtime._refresher.backlog.assert_awaited_with(engine.lock_connection)
    maintainer.run.assert_awaited_with(engine.lock_connection)


@pytest.mark.asyncio
async def test_start_never_fails_the_application_startup():
    runtime, _, maintainer = _runtime(LockingEngine())
    maintainer.run.side_effect = ConnectionRefusedError("database went away")

    with patch.object(runtime_module, "logger") as logger:
        await runtime.start()

    logger.exception.assert_called_once()


@pytest.mark.asyncio
async def test_refresh_runs_only_on_the_pod_holding_the_lock():
    leader, follower = LockingEngine(leader=True), LockingEngine(leader=False)
    lead, _, _ = _runtime(leader)
    follow, _, _ = _runtime(follower)
    await lead.start()
    await follow.start()

    await lead.refresh_rollups()
    await follow.refresh_rollups()

    lead._refresher.refresh.assert_awaited_once()
    follow._refresher.refresh.assert_not_awaited()
    assert leader.locks[-1] == "rollup-refresher"


@pytest.mark.asyncio
async def test_maintenance_runs_only_on_the_pod_holding_the_lock():
    runtime, _, maintainer = _runtime(LockingEngine(leader=False))
    runtime._schema_ready = True

    await runtime.run_maintenance()

    maintainer.run.assert_not_awaited()


@pytest.mark.parametrize(("purged_rows", "logged"), [(10, True), (0, False)])
@pytest.mark.asyncio
async def test_a_maintenance_run_that_only_purges_rows_is_logged(purged_rows: int, logged: bool) -> None:
    runtime, _, maintainer = _runtime(LockingEngine())
    runtime._schema_ready = True
    maintainer.run.return_value = MaintenanceReport(purged_rows=purged_rows, defaults_ready=True)

    with patch.object(runtime_module, "logger") as logger:
        await runtime.run_maintenance()

    lines = [c.args for c in logger.info.call_args_list if c.args[0].startswith("cli_analytics: partitions created")]
    assert lines == (
        [("cli_analytics: partitions created=%d dropped=%d moved_rows=%d purged_rows=%d", 0, 0, 0, 10)]
        if logged
        else []
    )


@pytest.mark.asyncio
async def test_a_stale_rollup_queue_is_reported_by_the_refresh_job_within_minutes():
    # The refresh job runs every 30 s, so a frozen queue shows up minutes after it froze, not hours.
    runtime, _, _ = _runtime(LockingEngine())
    runtime._schema_ready = True
    runtime._refresher.backlog = AsyncMock(return_value=(12_000, 900.0))

    with patch.object(runtime_module, "logger") as logger:
        await runtime.refresh_rollups()

    assert "rollup queue" in logger.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_the_stale_queue_warning_repeats_at_most_every_five_minutes():
    runtime, _, _ = _runtime(LockingEngine())
    runtime._schema_ready = True
    runtime._refresher.backlog = AsyncMock(return_value=(12_000, 900.0))
    clock = iter([1000.0, 1030.0, 1300.1])

    with patch.object(runtime_module.time, "monotonic", side_effect=lambda: next(clock)):
        with patch.object(runtime_module, "logger") as logger:
            for _ in range(3):
                await runtime.refresh_rollups()

    assert logger.warning.call_count == 2  # at 1000 s and again past 1300 s


@pytest.mark.asyncio
async def test_a_queue_that_keeps_up_is_not_reported():
    runtime, _, _ = _runtime(LockingEngine())
    runtime._schema_ready = True
    runtime._refresher.backlog = AsyncMock(return_value=(40, 12.0))

    with patch.object(runtime_module, "logger") as logger:
        await runtime.refresh_rollups()

    logger.warning.assert_not_called()


def test_jobs_follow_the_configured_intervals():
    settings = dataclasses.replace(SETTINGS, rollup_refresh_seconds=15, maintenance_interval_minutes=10)
    runtime = PostgresAnalyticsRuntime(LockingEngine(), settings, migrate=MagicMock())  # type: ignore[arg-type]

    jobs = {job.job_id: job for job in runtime.jobs()}

    assert jobs["cli_analytics_rollup_refresh"].interval_seconds == 15
    assert jobs["cli_analytics_rollup_refresh"].run == runtime.refresh_rollups
    assert jobs["cli_analytics_maintenance"].interval_seconds == 600
    assert jobs["cli_analytics_maintenance"].run == runtime.run_maintenance


@pytest.mark.asyncio
async def test_close_releases_the_pool():
    engine = LockingEngine()
    runtime, _, _ = _runtime(engine)

    await runtime.aclose()

    engine.close.assert_awaited_once()


def test_runtime_hands_its_classifier_to_the_refresher() -> None:
    # The service layer hands classify_delivery_framework in before the jobs start: the
    # repository layer never imports it. The refresher then builds delivery_framework with it.
    def classify(skill_names: list[str]) -> str:
        return "Pure chat"

    with patch.object(runtime_module, "RollupRefresher") as refresher_type:
        runtime = PostgresAnalyticsRuntime(LockingEngine(), SETTINGS, migrate=MagicMock())  # type: ignore[arg-type]
        assert refresher_type.call_args.kwargs["classify"] is None

        runtime.set_classifier(classify)

    assert refresher_type.call_args.kwargs["classify"] is classify
    assert runtime._refresher is refresher_type.return_value
    assert refresher_type.call_args.kwargs["raw_retention_days"] == SETTINGS.raw_retention_days


# --- the rollup-vs-live parity job (EPMCDME-17300) ---

from datetime import datetime  # noqa: E402

from codemie.repository.cli_analytics.postgres import user_rollup_parity  # noqa: E402
from codemie.repository.cli_analytics.postgres.user_rollup_parity import ParityResult  # noqa: E402


class _JobEngine(LockingEngine):
    """Also hands out the connection of a job's `acquire`; `acquire_error` makes the wait for a slot time out."""

    def __init__(self, acquire_error: Exception | None = None) -> None:
        super().__init__()
        self.acquire_error = acquire_error
        self.acquired: list[str | None] = []
        self.connection = MagicMock(name="job connection")

    @asynccontextmanager
    async def acquire(self, timeout=None, *, caller=None, own_connection=False):
        self.acquired.append(caller)
        if self.acquire_error is not None:
            raise self.acquire_error
        yield self.connection


def _parity_runtime(engine: _JobEngine, **changes):
    runtime = PostgresAnalyticsRuntime(
        engine,
        dataclasses.replace(SETTINGS, **changes),
        migrate=MagicMock(),  # type: ignore[arg-type]
    )
    runtime._schema_ready = True
    runtime._partitions_ready = True
    runtime.set_rates(lambda: "v1", rates=lambda models: {m: MagicMock() for m in models})
    return runtime


_MISMATCH = ParityResult("mismatch", diffs={"sessions": (3, 4)})


@pytest.mark.parametrize(("parity_s", "scheduled"), [(900, True), (0, False)])
def test_the_parity_interval_and_its_off_switch_come_from_the_config(parity_s, scheduled):
    cfg = Config(
        CLI_ANALYTICS_PG_URL="postgresql://u:p@h/d",
        CLI_ANALYTICS_USER_ROLLUP_ENABLED=True,
        CLI_ANALYTICS_USER_ROLLUP_PARITY_S=parity_s,
        CLI_ANALYTICS_USER_ROLLUP_PARITY_TIMEOUT_S=45.0,
    )
    settings = AnalyticsPgSettings.from_config(cfg)
    runtime = PostgresAnalyticsRuntime(LockingEngine(), settings, migrate=MagicMock())  # type: ignore[arg-type]

    assert settings.user_rollup_parity_s == parity_s
    assert settings.user_rollup_parity_timeout_s == 45.0  # the cut-off of one check is configurable too
    jobs = {job.job_id: job for job in runtime.jobs()}
    assert ("cli_analytics_user_rollup_parity" in jobs) is scheduled
    if scheduled:
        assert jobs["cli_analytics_user_rollup_parity"].interval_seconds == parity_s


def test_the_parity_job_is_scheduled_only_while_the_rollup_and_the_parity_interval_are_on():
    def ids(**changes):
        runtime = PostgresAnalyticsRuntime(
            LockingEngine(),
            dataclasses.replace(SETTINGS, **changes),
            migrate=MagicMock(),  # type: ignore[arg-type]
        )
        return {job.job_id: job for job in runtime.jobs()}

    on = ids(user_rollup_enabled=True, user_rollup_parity_s=14400)
    assert on["cli_analytics_user_rollup_parity"].interval_seconds == 14400
    assert "cli_analytics_user_rollup_parity" not in ids(user_rollup_enabled=True, user_rollup_parity_s=0)
    assert "cli_analytics_user_rollup_parity" not in ids(user_rollup_enabled=False, user_rollup_parity_s=14400)


def test_the_parity_job_runs_first_soon_after_the_start_spread_and_never_later_than_its_interval():
    # Its two-comparison memory lives in the process: a pod restarted more often than the interval would never compare.
    def jobs_of(parity_s):
        runtime = PostgresAnalyticsRuntime(
            LockingEngine(),
            dataclasses.replace(SETTINGS, user_rollup_enabled=True, user_rollup_parity_s=parity_s),
            migrate=MagicMock(),  # type: ignore[arg-type]
        )
        return {job.job_id: job for job in runtime.jobs()}

    jobs = jobs_of(14400)
    first = jobs["cli_analytics_user_rollup_parity"].first_run_s
    low = parity_job.PARITY_FIRST_RUN_S
    assert low <= first <= low + parity_job.PARITY_FIRST_RUN_SPREAD_S
    assert jobs_of(300)["cli_analytics_user_rollup_parity"].first_run_s == 300.0  # never after one interval
    assert all(job.first_run_s is None for job_id, job in jobs.items() if job_id != "cli_analytics_user_rollup_parity")
    with patch.object(parity_job.secrets, "randbelow", return_value=0):
        assert parity_job.first_run_s(14400) == float(parity_job.PARITY_FIRST_RUN_S)


@pytest.mark.asyncio
async def test_a_mismatch_seen_twice_is_warned_and_reported_once():
    engine = _JobEngine()
    runtime = _parity_runtime(engine)
    reporter = MagicMock()
    runtime.set_parity_reporter(reporter)

    with (
        patch.object(user_rollup_parity, "compare_last_30_days", AsyncMock(return_value=_MISMATCH)) as compare,
        patch.object(parity_job, "logger") as logger,
    ):
        await runtime.check_user_rollup_parity()
        reporter.assert_not_called()
        logger.warning.assert_not_called()
        # The first one is not reported but is logged at info, so a pod that restarts now still leaves a trace.
        logger.info.assert_called_once()
        assert "on one comparison" in logger.info.call_args.args[0] and "sessions" in logger.info.call_args.args[0]
        await runtime.check_user_rollup_parity()

    assert engine.acquired == ["job", "job"]
    assert compare.await_args.args[1] is engine.connection
    assert compare.await_args.args[3] == "v1"
    assert isinstance(compare.await_args.args[4], datetime)
    logger.warning.assert_called_once()
    reporter.assert_called_once_with("rollup_mismatch", ("sessions",))


@pytest.mark.asyncio
async def test_a_skip_for_a_pending_day_is_logged_at_info_and_any_other_skip_at_warning():
    for reason, level in (
        (user_rollup_parity.REASON_PENDING_DAY, "info"),
        (user_rollup_parity.REASON_REBUILT, "info"),
        ("rates", "warning"),
    ):
        with (
            patch.object(
                user_rollup_parity,
                "compare_last_30_days",
                AsyncMock(return_value=ParityResult("skipped", reason=reason)),
            ),
            patch.object(parity_job, "logger") as logger,
            patch.object(parity_job, "PARITY_RETRIES", 0),  # one attempt: the retries have their own test
        ):
            await _parity_runtime(_JobEngine()).check_user_rollup_parity()  # a fresh one: no earlier skips counted
        called = logger.info if level == "info" else logger.warning
        other = logger.warning if level == "info" else logger.info
        called.assert_called_once()
        other.assert_not_called()


@pytest.mark.asyncio
async def test_the_known_gap_is_reported_by_the_metric_and_logged_below_a_warning():
    runtime = _parity_runtime(_JobEngine())
    reporter = MagicMock()
    runtime.set_parity_reporter(reporter)
    gap = ParityResult("mismatch", diffs={"sessions": (3, 4)}, known_gap_sessions=1)

    with (
        patch.object(user_rollup_parity, "compare_last_30_days", AsyncMock(return_value=gap)),
        patch.object(parity_job, "logger") as logger,
    ):
        await runtime.check_user_rollup_parity()
        await runtime.check_user_rollup_parity()

    logger.warning.assert_not_called()
    first, report = logger.info.call_args_list  # the first comparison, then the report of the repeat
    assert "on one comparison" in first.args[0] and "on one comparison" not in report.args[0]
    reporter.assert_called_once_with("rollup_known_gap", ("sessions",))


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [ParityResult("match")])
async def test_a_match_stays_silent(result):
    runtime = _parity_runtime(_JobEngine())
    reporter = MagicMock()
    runtime.set_parity_reporter(reporter)

    with (
        patch.object(user_rollup_parity, "compare_last_30_days", AsyncMock(return_value=result)),
        patch.object(parity_job, "logger") as logger,
    ):
        for _ in range(3):
            await runtime.check_user_rollup_parity()

    reporter.assert_not_called()
    logger.warning.assert_not_called()


@pytest.mark.asyncio
async def test_a_slow_comparison_is_given_up_quietly():
    runtime = _parity_runtime(_JobEngine(), user_rollup_parity_timeout_s=0.01)
    reporter = MagicMock()
    runtime.set_parity_reporter(reporter)

    async def slow(*_args):
        await asyncio.sleep(5)

    with (
        patch.object(user_rollup_parity, "compare_last_30_days", slow),
        patch.object(parity_job, "logger") as logger,
    ):
        await runtime.check_user_rollup_parity()

    assert "timed out" in logger.warning.call_args.args[0]  # a warning, not an error: the next run tries again
    logger.exception.assert_not_called()
    # and counted, so a check that never ends is seen; `query`: the slot was taken, the comparison ran too long
    reporter.assert_called_once_with("rollup_parity_timeout", ("query",))


@pytest.mark.asyncio
async def test_a_skipped_comparison_and_a_timed_out_one_are_logged_as_warnings():
    runtime = _parity_runtime(_JobEngine(), user_rollup_parity_timeout_s=0.01)
    reporter = MagicMock()
    runtime.set_parity_reporter(reporter)
    skipped = ParityResult("skipped", reason="rollup_refused")

    with (
        patch.object(user_rollup_parity, "compare_last_30_days", AsyncMock(return_value=skipped)),
        patch.object(parity_job, "logger") as logger,
    ):
        await runtime.check_user_rollup_parity()
    assert "rollup_refused" in logger.warning.call_args.args[0]
    reporter.assert_called_once_with("rollup_parity_skipped", ("rollup_refused",))  # counted as well

    async def slow(*_args):
        await asyncio.sleep(5)

    with (
        patch.object(user_rollup_parity, "compare_last_30_days", slow),
        patch.object(parity_job, "logger") as logger,
    ):
        await runtime.check_user_rollup_parity()
    assert "timed out" in logger.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_the_comparison_gets_the_request_path_max_age():
    runtime = _parity_runtime(_JobEngine())
    with patch.object(
        user_rollup_parity, "compare_last_30_days", AsyncMock(return_value=ParityResult("match"))
    ) as compare:
        await runtime.check_user_rollup_parity()
    from codemie.service.analytics.dashboard_cache import rollup_max_age_s

    assert compare.await_args.args[-1] == rollup_max_age_s()


@pytest.mark.asyncio
async def test_a_taken_job_slot_skips_the_run():
    engine = _JobEngine(acquire_error=TimeoutError())
    runtime = _parity_runtime(engine)

    with patch.object(user_rollup_parity, "compare_last_30_days", AsyncMock()) as compare:
        await runtime.check_user_rollup_parity()

    compare.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_parity_job_waits_until_the_schema_and_the_rates_are_ready():
    engine = _JobEngine()
    runtime = _parity_runtime(engine)
    runtime._schema_ready = False

    with patch.object(user_rollup_parity, "compare_last_30_days", AsyncMock()) as compare:
        await runtime.check_user_rollup_parity()

    compare.assert_not_awaited()
    assert engine.acquired == []


@pytest.mark.asyncio
async def test_a_parity_check_that_cannot_run_yet_says_why():
    # A check that never runs must be visible in the log: the schema or partitions not ready (info: a deploy in
    # progress), no rates (warning).
    runtime = _parity_runtime(_JobEngine())
    runtime._schema_ready = False
    with patch.object(parity_job, "logger") as logger:
        await runtime.check_user_rollup_parity()
    logger.info.assert_called_once()
    logger.warning.assert_not_called()

    no_rates = _parity_runtime(_JobEngine())
    no_rates.set_rates(lambda: None, rates=None)
    with patch.object(parity_job, "logger") as logger:
        await no_rates.check_user_rollup_parity()
    assert "rates" in logger.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_a_comparison_that_is_cut_off_closes_its_connection_instead_of_releasing_it_to_the_pool():
    # The comparison keeps a request temp table on its connection: a statement cancelled by the timeout may leave it
    # there, so the connection is closed and the pool opens a clean one.
    engine = _JobEngine()
    runtime = _parity_runtime(engine, user_rollup_parity_timeout_s=0.01)

    async def slow(*_args):
        await asyncio.sleep(5)

    with (
        patch.object(user_rollup_parity, "compare_last_30_days", slow),
    ):
        await runtime.check_user_rollup_parity()
    engine.connection.terminate.assert_called_once()

    ok = _JobEngine()
    with patch.object(user_rollup_parity, "compare_last_30_days", AsyncMock(return_value=ParityResult("match"))):
        await _parity_runtime(ok).check_user_rollup_parity()
    ok.connection.terminate.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("db gone"), KeyError("model")])
async def test_any_error_of_the_comparison_ends_the_run_and_is_logged(error):
    runtime = _parity_runtime(_JobEngine())
    reporter = MagicMock()
    runtime.set_parity_reporter(reporter)

    with (
        patch.object(user_rollup_parity, "compare_last_30_days", AsyncMock(side_effect=error)),
        patch.object(parity_job, "logger") as logger,
    ):
        await runtime.check_user_rollup_parity()  # never raises: a read-only check

    logger.exception.assert_called_once()
    # Counted, so a check that fails on every run is not mistaken for one that matches.
    reporter.assert_called_once_with("rollup_parity_failed", (type(error).__name__,))


def test_the_freshness_max_age_is_three_rebuild_holds_and_two_minutes_with_a_floor_of_five_minutes():
    from codemie.repository.cli_analytics.postgres.settings import user_rollup_max_age_s

    assert user_rollup_max_age_s(120) == 480.0
    assert user_rollup_max_age_s(60) == 300.0  # 3 * 60 + 120: the floor
    assert user_rollup_max_age_s(0) == 300.0


@pytest.mark.asyncio
async def test_a_rates_version_that_raises_on_the_run_is_counted_as_a_failed_run():
    runtime = _parity_runtime(_JobEngine())
    reporter = MagicMock()
    runtime.set_parity_reporter(reporter)

    def broken() -> str:
        raise RuntimeError("catalog gone")

    runtime.set_rates(broken, rates=lambda models: {m: MagicMock() for m in models})
    compare = AsyncMock(return_value=ParityResult("match"))
    with (
        patch.object(user_rollup_parity, "compare_last_30_days", compare),
        patch.object(parity_job, "logger") as logger,
    ):
        await runtime.check_user_rollup_parity()  # never raises: a read-only check

    compare.assert_not_awaited()
    logger.exception.assert_called_once()
    reporter.assert_called_once_with("rollup_parity_failed", ("RuntimeError",))
    assert runtime._parity_job.runs_without_comparison == 1


@pytest.mark.asyncio
async def test_a_rates_version_that_raises_on_a_retry_is_counted_as_a_failed_run():
    runtime = _parity_runtime(_JobEngine())
    reporter = MagicMock()
    runtime.set_parity_reporter(reporter)
    reads = iter([None])

    def version() -> str:
        if next(reads, "raise") == "raise":
            raise RuntimeError("catalog gone")
        return "v1"

    runtime.set_rates(version, rates=lambda models: {m: MagicMock() for m in models})
    pending = ParityResult("skipped", reason=user_rollup_parity.REASON_PENDING_DAY)
    with (
        patch.object(user_rollup_parity, "compare_last_30_days", AsyncMock(return_value=pending)),
        patch.object(runtime_module.asyncio, "sleep", AsyncMock()),
        patch.object(parity_job, "logger"),
    ):
        await runtime.check_user_rollup_parity()

    assert reporter.call_args_list[-1].args == ("rollup_parity_failed", ("RuntimeError",))
    assert runtime._parity_job.runs_without_comparison == 1


@pytest.mark.asyncio
async def test_the_parity_timeout_is_held_below_the_freshness_max_age():
    # A run that held the one job slot past the max age would leave today's row unconfirmed (and it is already some age
    # when the run starts): a timeout set higher is cut to half the max age.
    from codemie.repository.cli_analytics.postgres.settings import user_rollup_max_age_s

    runtime = _parity_runtime(_JobEngine(), user_rollup_parity_timeout_s=10_000.0)
    seen: list[float] = []
    real_timeout = asyncio.timeout

    def recorded(delay):
        seen.append(delay)
        return real_timeout(delay)

    with (
        patch.object(runtime_module.asyncio, "timeout", recorded),
        patch.object(user_rollup_parity, "compare_last_30_days", AsyncMock(return_value=ParityResult("match"))),
    ):
        await runtime.check_user_rollup_parity()

    assert seen == [user_rollup_max_age_s(SETTINGS.user_rollup_min_rebuild_s) * 0.5]


def test_the_default_parity_timeout_stays_under_the_wait_of_the_other_jobs():
    # The parity check holds the one job slot; the other jobs wait for it at most `ACQUIRE_TIMEOUT_S`, as the rollup
    # job's run (25 s) is kept under it.
    from codemie.repository.cli_analytics.postgres.engine import ACQUIRE_TIMEOUT_S

    assert (
        AnalyticsPgSettings.from_config(
            Config(CLI_ANALYTICS_PG_URL="postgresql://u:p@h/d")
        ).user_rollup_parity_timeout_s
        < ACQUIRE_TIMEOUT_S
    )


def test_the_parity_job_is_on_by_default_every_four_hours():
    settings = AnalyticsPgSettings.from_config(
        Config(CLI_ANALYTICS_PG_URL="postgresql://u:p@h/d", CLI_ANALYTICS_USER_ROLLUP_ENABLED=True)
    )
    runtime = PostgresAnalyticsRuntime(LockingEngine(), settings, migrate=MagicMock())  # type: ignore[arg-type]

    assert {job.job_id: job.interval_seconds for job in runtime.jobs()}["cli_analytics_user_rollup_parity"] == 14400


@pytest.mark.asyncio
async def test_a_run_skipped_for_a_rebuild_in_progress_tries_again_soon_then_compares():
    runtime = _parity_runtime(_JobEngine())
    reporter = MagicMock()
    runtime.set_parity_reporter(reporter)
    pending = ParityResult("skipped", reason=user_rollup_parity.REASON_PENDING_DAY)
    compare = AsyncMock(side_effect=[pending, pending, ParityResult("match")])
    sleep = AsyncMock()

    with (
        patch.object(user_rollup_parity, "compare_last_30_days", compare),
        patch.object(runtime_module.asyncio, "sleep", sleep),
    ):
        await runtime.check_user_rollup_parity()

    assert compare.await_count == 3
    # spread over the past-day rebuild hold plus one rollup interval, so the last try comes after the rebuild
    hold_s = 10 * SETTINGS.user_rollup_min_rebuild_s + SETTINGS.user_rollup_interval_s
    spacing = max(parity_job.PARITY_RETRY_MIN_S, hold_s / parity_job.PARITY_RETRIES)
    assert [c.args[0] for c in sleep.await_args_list] == [spacing] * 2
    assert runtime._parity_job.runs_without_comparison == 0  # it compared in the end
    reporter.assert_not_called()  # no skip is counted for a run that compared in the end


@pytest.mark.asyncio
async def test_other_skips_are_not_retried():
    runtime = _parity_runtime(_JobEngine())
    compare = AsyncMock(return_value=ParityResult("skipped", reason="rollup_refused"))

    with (
        patch.object(user_rollup_parity, "compare_last_30_days", compare),
        patch.object(runtime_module.asyncio, "sleep", AsyncMock()) as sleep,
        patch.object(parity_job, "logger"),
    ):
        await runtime.check_user_rollup_parity()

    assert compare.await_count == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_runs_that_never_compare_for_a_rebuild_in_progress_are_warned_about():
    runtime = _parity_runtime(_JobEngine())
    rebuilt = ParityResult("skipped", reason=user_rollup_parity.REASON_REBUILT)

    with (
        patch.object(user_rollup_parity, "compare_last_30_days", AsyncMock(return_value=rebuilt)) as compare,
        patch.object(runtime_module.asyncio, "sleep", AsyncMock()),
        patch.object(parity_job, "logger") as logger,
    ):
        for _ in range(parity_job.PARITY_SKIPS_WARN - 1):
            await runtime.check_user_rollup_parity()
        logger.warning.assert_not_called()
        await runtime.check_user_rollup_parity()

    assert compare.await_count == parity_job.PARITY_SKIPS_WARN * (parity_job.PARITY_RETRIES + 1)
    assert "has not compared" in logger.warning.call_args.args[0]
    assert logger.warning.call_args.args[2] == user_rollup_parity.REASON_REBUILT  # names the last reason


@pytest.mark.asyncio
async def test_a_skipped_run_is_counted_once_whatever_its_retries():
    runtime = _parity_runtime(_JobEngine())
    reporter = MagicMock()
    runtime.set_parity_reporter(reporter)
    pending = ParityResult("skipped", reason=user_rollup_parity.REASON_PENDING_DAY)

    with (
        patch.object(user_rollup_parity, "compare_last_30_days", AsyncMock(return_value=pending)) as compare,
        patch.object(runtime_module.asyncio, "sleep", AsyncMock()),
        patch.object(parity_job, "logger"),
    ):
        await runtime.check_user_rollup_parity()

    assert compare.await_count == parity_job.PARITY_RETRIES + 1
    reporter.assert_called_once_with("rollup_parity_skipped", (user_rollup_parity.REASON_PENDING_DAY,))


@pytest.mark.asyncio
async def test_runs_that_time_out_count_towards_the_warning_too():
    runtime = _parity_runtime(_JobEngine(acquire_error=TimeoutError()))

    with patch.object(parity_job, "logger") as logger:
        for _ in range(parity_job.PARITY_SKIPS_WARN):
            await runtime.check_user_rollup_parity()

    warned = [c for c in logger.warning.call_args_list if "has not compared" in c.args[0]]
    assert len(warned) == 1 and warned[0].args[2] == "timeout (slot)"


@pytest.mark.asyncio
async def test_a_job_slot_that_stays_taken_is_told_apart_from_a_slow_comparison():
    # Raising the timeout helps a slow comparison, not a slot another job holds: the metric key says which it was.
    runtime = _parity_runtime(_JobEngine(acquire_error=TimeoutError()))
    reporter = MagicMock()
    runtime.set_parity_reporter(reporter)

    with patch.object(parity_job, "logger") as logger:
        await runtime.check_user_rollup_parity()

    reporter.assert_called_once_with("rollup_parity_timeout", ("slot",))
    assert "(slot)" in logger.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_the_parity_job_prices_a_model_with_only_a_fetched_rate_at_nothing():
    # The rollup build prices with the catalog alone: the job hands the comparison the same rates.
    from codemie.repository.cli_analytics.ports import ModelRates

    runtime = _parity_runtime(_JobEngine())
    catalog = ModelRates("catalog-model", input=0.001, output=0.002)
    fetched = ModelRates("fetched-model", input=0.003, output=0.004, fetched=True)
    runtime.set_rates(
        lambda: "v1", rates=lambda models: {m: {"catalog-model": catalog}.get(m, fetched) for m in models}
    )

    with patch.object(
        user_rollup_parity, "compare_last_30_days", AsyncMock(return_value=ParityResult("match"))
    ) as compare:
        await runtime.check_user_rollup_parity()

    rate_of = compare.await_args.args[2]
    assert rate_of("fetched-model") == ModelRates("fetched-model")
    assert rate_of("catalog-model") == catalog


@pytest.mark.asyncio
async def test_a_check_that_cannot_run_yet_is_counted_by_the_metric():
    waiting = _parity_runtime(_JobEngine())
    waiting._schema_ready = False
    no_rates = _parity_runtime(_JobEngine())
    no_rates.set_rates(lambda: None, rates=None)

    for runtime, reason in ((waiting, "schema"), (no_rates, "rates")):
        reporter = MagicMock()
        runtime.set_parity_reporter(reporter)
        with patch.object(parity_job, "logger"):
            await runtime.check_user_rollup_parity()
        reporter.assert_called_once_with("rollup_parity_skipped", (reason,))


@pytest.mark.asyncio
async def test_a_statement_the_server_cancels_is_counted_as_a_timeout_not_a_failure():
    import asyncpg

    runtime = _parity_runtime(_JobEngine())
    reporter = MagicMock()
    runtime.set_parity_reporter(reporter)

    with (
        patch.object(
            user_rollup_parity,
            "compare_last_30_days",
            AsyncMock(side_effect=asyncpg.QueryCanceledError("canceling statement due to statement timeout")),
        ),
        patch.object(parity_job, "logger") as logger,
    ):
        await runtime.check_user_rollup_parity()

    reporter.assert_called_once_with("rollup_parity_timeout", ("query",))
    logger.exception.assert_not_called()


@pytest.mark.asyncio
async def test_a_reported_mismatch_lists_its_figures_in_the_compared_order():
    # The same figures give the same metric attribute on every pod and after a restart (a set's order does not).
    runtime = _parity_runtime(_JobEngine())
    reporter = MagicMock()
    runtime.set_parity_reporter(reporter)
    figures = ("turns", "cost", "sessions", "cache_read_cost")
    result = ParityResult("mismatch", diffs={k: (2, 1) for k in reversed(figures)})

    with patch.object(user_rollup_parity, "compare_last_30_days", AsyncMock(return_value=result)):
        await runtime.check_user_rollup_parity()
        await runtime.check_user_rollup_parity()

    reporter.assert_called_once_with("rollup_mismatch", ("sessions", "cost", "turns", "cache_read_cost"))


def test_the_parity_job_is_not_scheduled_when_the_rollup_keeps_fewer_days_than_it_compares():
    runtime = PostgresAnalyticsRuntime(
        LockingEngine(),
        dataclasses.replace(SETTINGS, user_rollup_enabled=True, user_rollup_parity_s=14400, user_rollup_days=7),
        migrate=MagicMock(),  # type: ignore[arg-type]
    )

    with patch.object(runtime_module, "logger") as logger:
        jobs = {job.job_id for job in runtime.jobs()}

    assert "cli_analytics_user_rollup_parity" not in jobs and "cli_analytics_user_rollup" in jobs
    assert "not scheduled" in logger.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_a_check_that_cannot_run_yet_counts_towards_the_warning():
    runtime = _parity_runtime(_JobEngine())
    runtime._schema_ready = False

    with patch.object(parity_job, "logger") as logger:
        for _ in range(parity_job.PARITY_SKIPS_WARN):
            await runtime.check_user_rollup_parity()

    warned = [c for c in logger.warning.call_args_list if "has not compared" in c.args[0]]
    assert len(warned) == 1 and warned[0].args[2] == "schema"


@pytest.mark.asyncio
async def test_a_comparison_starts_the_count_of_runs_without_one_again():
    runtime = _parity_runtime(_JobEngine())
    refused = ParityResult("skipped", reason="rollup_refused")
    results = [refused] * (parity_job.PARITY_SKIPS_WARN - 1) + [ParityResult("match"), refused]

    with (
        patch.object(user_rollup_parity, "compare_last_30_days", AsyncMock(side_effect=results)),
        patch.object(parity_job, "logger") as logger,
    ):
        for _ in results:
            await runtime.check_user_rollup_parity()

    assert not [c for c in logger.warning.call_args_list if "has not compared" in c.args[0]]
    assert runtime._parity_job.runs_without_comparison == 1


@pytest.mark.asyncio
async def test_a_retry_compares_under_the_rates_version_of_its_own_time():
    runtime = _parity_runtime(_JobEngine())
    versions = iter(["v1", "v2"])  # read by the run, then by its retry
    runtime.set_rates(lambda: next(versions), rates=lambda models: {m: MagicMock() for m in models})
    pending = ParityResult("skipped", reason=user_rollup_parity.REASON_PENDING_DAY)
    compare = AsyncMock(side_effect=[pending, ParityResult("match")])

    with (
        patch.object(user_rollup_parity, "compare_last_30_days", compare),
        patch.object(runtime_module.asyncio, "sleep", AsyncMock()),
    ):
        await runtime.check_user_rollup_parity()

    assert [c.args[3] for c in compare.await_args_list] == ["v1", "v2"]


@pytest.mark.asyncio
async def test_the_comparison_reads_the_rollup_under_the_current_rates_version():
    runtime = _parity_runtime(_JobEngine())

    with patch.object(
        user_rollup_parity, "compare_last_30_days", AsyncMock(return_value=ParityResult("match"))
    ) as compare:
        await runtime.check_user_rollup_parity()

    assert compare.await_args.args[0]._rates_version() == "v1"  # the reader the rollup read takes its version from


def test_the_parity_job_is_not_scheduled_when_the_pool_leaves_one_shared_connection():
    # The check holds its job connection while the rollup read acquires another: with one it would wait on itself.
    runtime = PostgresAnalyticsRuntime(
        LockingEngine(),
        dataclasses.replace(
            SETTINGS, user_rollup_enabled=True, user_rollup_parity_s=14400, pool_size=3, ingest_reserve=2
        ),
        migrate=MagicMock(),  # type: ignore[arg-type]
    )

    with patch.object(runtime_module, "logger") as logger:
        jobs = {job.job_id for job in runtime.jobs()}

    assert "cli_analytics_user_rollup_parity" not in jobs
    assert "needs 2" in logger.warning.call_args.args[0]
