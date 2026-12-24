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

"""The scheduled run of the rollup-vs-live parity check (EPMCDME-17300): when it compares, how it retries a run skipped
for a rebuild in progress, how long it may hold the job slot, and what it logs and counts. The comparison itself is
`user_rollup_parity.compare_last_30_days`; the runtime builds this job and schedules `run`."""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Callable
from datetime import UTC, datetime

import asyncpg

from codemie.repository.cli_analytics.ports import ModelRates, RatesFor
from codemie.repository.cli_analytics.postgres import user_rollup_parity
from codemie.repository.cli_analytics.postgres.engine import AnalyticsPgEngine, job_scope
from codemie.repository.cli_analytics.postgres.reader import PostgresCliAnalyticsReader
from codemie.repository.cli_analytics.postgres.settings import AnalyticsPgSettings, user_rollup_max_age_s
from codemie.repository.cli_analytics.postgres.user_rollup import PAST_DAY_HOLD_FACTOR, catalog_rate_of

logger = logging.getLogger(__name__)

# A run skipped for a rebuild in progress (a past day pending, or rebuilt while it read) tries again this many times
# instead of waiting for the next interval: where sessions are continued across days, most runs would otherwise skip.
# The retries are spread over the past-day rebuild hold plus one rollup interval (`retry_s`), so the last one comes
# after the day is rebuilt; never closer than `PARITY_RETRY_MIN_S`. Runs that do not compare this many times in a row
# are warned about.
PARITY_RETRIES = 3
PARITY_RETRY_MIN_S = 60.0
PARITY_SKIPS_WARN = 3
# A run is cut off at this share of the rollup's freshness max age at most, whatever its timeout is set to.
PARITY_MAX_AGE_SHARE = 0.5
# The first run after a start: soon, so a pod that restarts more often than the interval still compares, but not at
# once (the schema, the partitions and the first rollup builds come first), and spread so the pods of one deploy do not
# compare at the same moment.
PARITY_FIRST_RUN_S = 600
PARITY_FIRST_RUN_SPREAD_S = 300

Reporter = Callable[[str, tuple[str, ...]], None]


def _rebuild_in_progress(result: user_rollup_parity.ParityResult) -> bool:
    """A run skipped because a past day waits for its rebuild, or was rebuilt while the check read."""
    return result.status == "skipped" and result.reason in (
        user_rollup_parity.REASON_PENDING_DAY,
        user_rollup_parity.REASON_REBUILT,
    )


def first_run_s(interval_s: int) -> float:
    """Seconds from a start to the first run: `PARITY_FIRST_RUN_S` plus up to `PARITY_FIRST_RUN_SPREAD_S`, never later
    than one interval."""
    return float(min(interval_s, PARITY_FIRST_RUN_S + secrets.randbelow(PARITY_FIRST_RUN_SPREAD_S + 1)))


class ParityCheckJob:
    """The parity check's state across runs (the two-comparison memory, the runs without a comparison) and one run."""

    def __init__(self, engine: AnalyticsPgEngine, settings: AnalyticsPgSettings) -> None:
        self._engine = engine
        self._settings = settings
        self.reporter: Reporter | None = None  # counts an event in the metric; the service layer hands it in
        self._tracker = user_rollup_parity.ParityTracker()
        self.runs_without_comparison = 0  # runs in a row that skipped, timed out or failed
        self._last_end = ""  # how the last run that ended quietly ended (a timeout or a failure)
        self._rates_version: Callable[[], str] | None = None

    async def run(self, *, ready: bool, rates_version: Callable[[], str] | None, rates: RatesFor | None) -> None:
        """Compare the rollup of the last 30 days with the live statements and report a mismatch that shows on two
        consecutive comparisons. Read only: it never rebuilds a day or touches day state. A run skipped for a rebuild
        in progress tries again `PARITY_RETRIES` times, `retry_s` apart. A job slot that stays taken, or a run that
        takes too long, ends the run quietly; the next one tries again. `ready`: the schema and the partitions are."""
        self._rates_version = rates_version
        try:
            version = rates_version() if rates_version is not None else None
        except Exception as exc:  # noqa: BLE001
            # A failed run like any other: logged, counted, the next run tries again.
            self._fail(exc)
            self._count_runs_without_comparison(self._last_end)
            return
        if not ready:
            logger.info("cli_analytics: the user rollup parity check waits for the schema and the partitions")
            self._report_event(user_rollup_parity.LABEL_SKIPPED, ("schema",))
            self._count_runs_without_comparison("schema")
            return
        if not version or rates is None:
            logger.warning("cli_analytics: the user rollup parity check was skipped (rates)")
            self._report_event(user_rollup_parity.LABEL_SKIPPED, ("rates",))
            self._count_runs_without_comparison("rates")
            return
        # The rates the rollup build prices with: a fetched rate on the live side only would be a false mismatch.
        result = await self._compare_with_retries(version, catalog_rate_of(rates))
        if result is None:  # a timeout or a failure, logged and counted where it happened
            self._count_runs_without_comparison(self._last_end)
            return
        if result.status == "skipped":
            self._report_skip(result)
            self._count_runs_without_comparison(str(result.reason))
        else:
            self.runs_without_comparison = 0
        reported = self._tracker.observe(result)
        if reported is not None:
            self._report_parity(reported)
        elif result.status == "mismatch":
            # Not reported until it repeats, but kept in the log at info: the two-comparison memory is in process
            # memory, so a pod that restarts before its next comparison would otherwise leave no trace of it.
            diffs = {k: result.diffs[k] for k in user_rollup_parity.COMPARED if k in result.diffs}
            logger.info(
                f"cli_analytics: user rollup parity differs from live on one comparison "
                f"(reported if it repeats): {diffs}"
            )

    def retry_s(self) -> float:
        """The wait between two tries of a run skipped for a rebuild in progress: the tries span the past-day rebuild
        hold plus one rollup interval, the time a day marked by a change waits for its rebuild. A day found only by
        the full scan (`FULL_SCAN_SECONDS`), or a rebuild backlog, can take longer: the run is then skipped, counted
        once, and the next interval tries again."""
        hold_s = PAST_DAY_HOLD_FACTOR * self._settings.user_rollup_min_rebuild_s
        return max(PARITY_RETRY_MIN_S, (hold_s + self._settings.user_rollup_interval_s) / PARITY_RETRIES)

    async def _compare_with_retries(
        self, version: str, rate_of: Callable[[str], ModelRates]
    ) -> user_rollup_parity.ParityResult | None:
        """The comparison, tried again `PARITY_RETRIES` times `retry_s` apart while it is skipped for a rebuild in
        progress. None when a run ended quietly (see `_compare_with_live`)."""
        result = None
        for attempt in range(PARITY_RETRIES + 1):
            if attempt:
                await asyncio.sleep(self.retry_s())
                # A retry comes minutes later: it compares under the catalog as it is then, not as the run started.
                version = self._retry_version()
                if version is None:  # the read failed: a failed run, counted by `run`
                    return None
                if not version:
                    return user_rollup_parity.ParityResult("skipped", reason="rates")
            result = await self._compare_with_live(version, rate_of)
            if result is None or not _rebuild_in_progress(result):
                return result
            if attempt < PARITY_RETRIES:  # the last skip is logged once, by `run`
                logger.info(f"cli_analytics: the user rollup parity check was skipped ({result.reason}); trying again")
        return result

    def _retry_version(self) -> str | None:
        """The catalog rates version for a retry ("" when there is none); None when reading it raised, which is logged
        and counted as a failed run."""
        try:
            return self._rates_version() if self._rates_version is not None else ""
        except Exception as exc:  # noqa: BLE001
            # A failed run like any other.
            self._fail(exc)
            return None

    def _report_skip(self, result: user_rollup_parity.ParityResult) -> None:
        """A skipped run, logged and counted once whatever its retries. A past day waiting for its rebuild, or rebuilt
        while the check read, is the normal state after a change: not worth a warning on its own
        (`_count_runs_without_comparison` warns when it lasts)."""
        log_skip = logger.info if _rebuild_in_progress(result) else logger.warning
        log_skip(f"cli_analytics: the user rollup parity check was skipped ({result.reason})")
        self._report_event(user_rollup_parity.LABEL_SKIPPED, (str(result.reason),))

    def _count_runs_without_comparison(self, reason: str) -> None:
        """Warns once `PARITY_SKIPS_WARN` runs in a row have not compared (skipped, every retry included, timed out or
        failed), naming the last reason. A comparison starts the count again."""
        self.runs_without_comparison += 1
        if self.runs_without_comparison >= PARITY_SKIPS_WARN:
            logger.warning(
                "cli_analytics: the user rollup parity check has not compared for %d runs in a row (last: %s)",
                self.runs_without_comparison,
                reason,
            )

    async def _compare_with_live(
        self, version: str, rate_of: Callable[[str], ModelRates]
    ) -> user_rollup_parity.ParityResult | None:
        """One comparison on a job connection within `user_rollup_parity_timeout_s`, never longer than half the
        freshness max age; None when the run ended quietly (a taken job slot, the timeout, an error: each is logged,
        counted and the next run tries again)."""
        reader = PostgresCliAnalyticsReader(self._engine)
        reader.set_rates(self._rates_version)  # the rollup read takes its version from the reader
        max_age_s = user_rollup_max_age_s(self._settings.user_rollup_min_rebuild_s)
        # Well below the age at which the readers stop trusting today's row (which is already some age when the run
        # starts): a run that held the one job slot longer would leave `check_user_rollup` unable to confirm it, and the
        # dashboards would fall back to the live path.
        timeout_s = min(self._settings.user_rollup_parity_timeout_s, max_age_s * PARITY_MAX_AGE_SHARE)
        acquired = False  # tells a job slot that stayed taken from a comparison that ran too long
        try:
            async with asyncio.timeout(timeout_s):
                # acquire queues for a job slot (then TimeoutError): a taken slot ends the run here too
                async with self._engine.acquire(caller="job") as conn:
                    acquired = True
                    try:
                        # the reader's own acquires count as the job's, and take no second job slot
                        with job_scope():
                            return await user_rollup_parity.compare_last_30_days(
                                reader, conn, rate_of, version, datetime.now(UTC), max_age_s
                            )
                    except BaseException:
                        # A run cut off (the timeout) or failed may leave its request temp table on the connection, in
                        # a statement that was cancelled: close it, so the pool opens a clean one instead of reusing it.
                        conn.terminate()
                        raise
        except (TimeoutError, asyncpg.QueryCanceledError):
            # The server's statement_timeout cancels a live statement that runs too long: a timeout too, not a failure.
            # `slot`: the job slot stayed taken (raising the timeout does not help); `query`: the comparison ran long.
            where = user_rollup_parity.TIMEOUT_QUERY if acquired else user_rollup_parity.TIMEOUT_SLOT
            logger.warning(f"cli_analytics: the user rollup parity check timed out ({where}); the next run tries again")
            self._report_event(user_rollup_parity.LABEL_TIMEOUT, (where,))
            self._last_end = f"timeout ({where})"
        except Exception as exc:  # noqa: BLE001
            self._fail(exc)
        return None

    def _fail(self, exc: Exception) -> None:
        """A run that failed (the comparison, or the read of the rates version). A read-only check never fails the
        scheduler. Counted too, so a check that fails on every run is told apart from one that matches."""
        logger.exception("cli_analytics: the user rollup parity check failed; the next run tries again")
        self._report_event(user_rollup_parity.LABEL_FAILED, (type(exc).__name__,))
        self._last_end = f"failed ({type(exc).__name__})"

    def _report_parity(self, reported: user_rollup_parity.ReportableMismatch) -> None:
        # In the compared order, so the same figures give the same metric attribute on every pod and after a restart.
        keys = tuple(k for k in user_rollup_parity.COMPARED if k in reported.diffs)
        # The known gap is documented and not a defect of the build: it is counted by the metric, not warned about.
        log = logger.info if reported.known_gap_sessions else logger.warning
        log(
            "cli_analytics: user rollup differs from the live statements (%s) in %s over the last 30 days: %s",
            reported.label,
            ", ".join(keys),
            reported.diffs,
        )
        self._report_event(reported.label, keys)

    def _report_event(self, label: str, keys: tuple[str, ...]) -> None:
        """Count one event of the parity check (a mismatch, a skipped, timed-out or failed run) in the metric."""
        if self.reporter is not None:
            try:
                self.reporter(label, keys)
            except Exception:
                logger.exception("cli_analytics: reporting the user rollup parity check failed")
