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

"""Manual ("Run now") scheduler run pickup and stale-run sweeps, driven by the Cron watcher."""

from __future__ import annotations

import asyncio
import functools
from contextlib import ExitStack
from collections.abc import Callable, Collection
from concurrent.futures import Executor
from datetime import datetime, UTC
from typing import TYPE_CHECKING, Any

from codemie.configs import logger, config
from codemie.triggers.bindings.run_tracking import in_flight

if TYPE_CHECKING:
    from codemie.repository.scheduler_run_repository import SchedulerRunRepository
    from codemie.triggers.bindings.cron import Job


async def fail_interrupted_runs(in_flight_run_ids: Callable[[], Collection[str]] = tuple) -> None:
    """On leadership start, fail scheduled/claimed runs the previous leader left running.

    `in_flight_run_ids` returns the runs whose tasks are still alive in this process (leadership regained
    without a restart); their rows stay `running` until they finish or the max-duration sweep.
    """
    from codemie.repository.scheduler_run_repository import SchedulerRunRepository

    repo = SchedulerRunRepository()
    try:
        # The ids are read in the worker thread, as close to the sweep SQL as possible.
        count = await asyncio.to_thread(lambda: repo.fail_interrupted_runs(in_flight_run_ids()))
        if count:
            logger.warning("Failed %d scheduler runs interrupted by trigger engine restart", count)
    except Exception as exc:
        logger.error("Interrupted scheduler runs sweep failed: %r", exc)


async def fail_stale_runs() -> None:
    """Per-tick timeout sweeps; each is isolated so one failing does not skip the other."""
    from codemie.repository.scheduler_run_repository import SchedulerRunRepository

    repo = SchedulerRunRepository()
    for name, timeout in (
        ("fail_stale_unclaimed", config.SCHEDULER_RUN_QUEUED_TIMEOUT),
        ("fail_overlong", config.SCHEDULER_RUN_MAX_DURATION),
    ):
        try:
            count = await asyncio.to_thread(getattr(repo, name), timeout)
            if count:
                logger.warning("Failed %d stale scheduler runs: sweep=%s", count, name)
        except Exception as exc:
            logger.error("Stale scheduler runs sweep failed: sweep=%s error=%r", name, exc)


async def pickup_manual_runs(jobs: dict[str, Job], tasks: set[asyncio.Task], executor: Executor) -> None:
    """Claim "Run now" runs recorded by the API and execute them with the cron job's own func/kwargs.

    `jobs` is Cron's job registry (scheduler_id -> Job); `tasks` holds the in-flight run tasks so they
    are not garbage collected; `executor` runs sync job funcs. Never touches the APScheduler job, so
    cron fire times are unaffected. A run whose job is absent is left unclaimed (the queued timeout
    fails it). Each run is isolated, so one failure does not skip the rest of the tick.
    """
    from codemie.repository.scheduler_run_repository import SchedulerRunRepository

    repo = SchedulerRunRepository()
    try:
        unclaimed = await asyncio.to_thread(repo.list_unclaimed_manual_runs)
    except Exception as exc:
        logger.error("Manual scheduler run pickup failed: %r", exc)
        return
    for run in unclaimed:
        try:
            job = jobs.get(run.scheduler_id)
            if job is None:
                continue
            # Registered before the claim is written and held until the task ends, so a leadership-start
            # sweep never sees a claimed run of this process unprotected (the registry is reference-counted).
            registration = ExitStack()
            registration.enter_context(in_flight(run.id))
            try:
                claimed = await asyncio.to_thread(repo.claim_manual_run, run.id, datetime.now(UTC))
                if not claimed:
                    registration.close()
                    continue
                task = asyncio.create_task(
                    execute_manual_run(
                        repo, run.id, job.instance.func, {**job.instance.kwargs, "run_id": run.id}, executor
                    )
                )
            except BaseException:
                registration.close()
                raise
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            task.add_done_callback(lambda _, held=registration: held.close())
            logger.info("Picked up manual scheduler run: run_id=%s scheduler_id=%s", run.id, run.scheduler_id)
        except Exception as exc:
            logger.error("Manual scheduler run pickup failed: run_id=%s error=%r", run.id, exc)


async def execute_manual_run(
    repo: SchedulerRunRepository, run_id: str, func: Callable[..., Any], kwargs: dict[str, Any], executor: Executor
) -> None:
    """Run a claimed job func. _tracked_run* normally closes the row; if the func fails before it
    does (e.g. rejects run_id), close the row here so it cannot stay `running` and block Run now.
    """
    # Registered from the start, including while a sync job waits for a free executor worker.
    with in_flight(run_id):
        try:
            if asyncio.iscoroutinefunction(func):
                await func(**kwargs)
            else:
                # Dedicated bounded pool: sync reindexes must not starve the default executor.
                await asyncio.get_running_loop().run_in_executor(executor, functools.partial(func, **kwargs))
        except Exception as exc:
            logger.error("Manual scheduler run FAILED: run_id=%s error=%r", run_id, exc)
            error = {"message": str(exc), "type": type(exc).__name__}
            try:
                # no-op when _tracked_run already closed the row (repository ignores late terminal updates)
                await asyncio.to_thread(
                    repo.update,
                    run_id,
                    {"status": "failed", "finished_at": datetime.now(UTC), "error_data": error},
                )
            except Exception as update_exc:
                logger.error("Failed to mark manual scheduler run failed: run_id=%s error=%r", run_id, update_exc)
