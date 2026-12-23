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
from datetime import datetime, UTC
from typing import TYPE_CHECKING, Any

from codemie.configs import logger, config
from codemie.enterprise.workflow_recovery import is_workflow_recovery_enabled
from codemie.core.thread_context import ContextExecutor
from codemie.triggers.bindings.run_tracking import completion_fields, in_flight, run_logs

if TYPE_CHECKING:
    from codemie.repository.scheduler_run_repository import SchedulerRunRepository
    from codemie.rest_api.models.scheduler_run import SchedulerRun
    from codemie.triggers.bindings.cron import Job


async def fail_interrupted_runs(
    in_flight_run_ids: Callable[[], Collection[str]] = tuple, tasks: set[asyncio.Task] | None = None
) -> None:
    """On leadership start, fail scheduled/claimed runs the previous leader left running.

    `in_flight_run_ids` returns the runs whose tasks are still alive in this process (leadership regained
    without a restart); their rows stay `running` until they finish or the max-duration sweep.

    A run whose linked workflow execution is still active is not failed: the workflow goes on in another pod after
    a pod loss. Its tracking is reattached here, so the row closes with the real outcome and keeps the
    single-active-run guard meanwhile. `tasks` holds the reattached tasks so they are not garbage collected.
    With workflow recovery off nothing takes over a lost workflow, so every interrupted run is failed as before.
    """
    from codemie.repository.scheduler_run_repository import SchedulerRunRepository

    repo = SchedulerRunRepository()
    try:
        # The ids are read in the worker thread, as close to the sweep SQL as possible.
        def sweep() -> tuple[int, list[SchedulerRun]]:
            alive = frozenset(in_flight_run_ids())
            recovering = repo.list_interrupted_runs_of_active_workflows(alive) if is_workflow_recovery_enabled() else []
            return repo.fail_interrupted_runs(alive | {run.id for run in recovering}), recovering

        count, recovering = await asyncio.to_thread(sweep)
        if count:
            logger.warning("Failed %d scheduler runs interrupted by trigger engine restart", count)
        for run in recovering:
            task = asyncio.create_task(reattach_run(repo, run))
            if tasks is not None:
                tasks.add(task)
                task.add_done_callback(tasks.discard)
            logger.info("Reattached tracking of a run with an active workflow: run_id=%s", run.id)
    except Exception as exc:
        logger.error("Interrupted scheduler runs sweep failed: %r", exc)


async def reattach_run(repo: SchedulerRunRepository, run: SchedulerRun) -> None:
    """Follow the workflow execution linked to a run of the previous leader and close the row with its outcome."""
    started_at = run.started_at if run.started_at.tzinfo else run.started_at.replace(tzinfo=UTC)

    async def linked_execution(**_: Any) -> dict[str, str | None]:
        return await asyncio.to_thread(dict, resource_execution_id=run.resource_execution_id)

    with in_flight(run.id):
        try:
            workflow_id = (run.input_data or {}).get("workflowId") or "workflow"
            fields = await completion_fields(linked_execution, {"workflow_id": workflow_id}, repo, run.id, started_at)
            await asyncio.to_thread(repo.update, run.id, fields)
        except Exception as exc:
            logger.error("Reattached scheduler run FAILED: run_id=%s error=%r", run.id, exc)
            finished_at = datetime.now(UTC)
            error = {"message": str(exc), "type": type(exc).__name__}
            try:
                await asyncio.to_thread(
                    repo.update,
                    run.id,
                    {
                        "status": "failed",
                        "finished_at": finished_at,
                        "duration_ms": int((finished_at - started_at).total_seconds() * 1000),
                        "error_data": error,
                        "logs": run_logs(started_at, finished_at, "failed"),
                    },
                )
            except Exception as update_exc:
                logger.error("Failed to mark reattached scheduler run failed: run_id=%s error=%r", run.id, update_exc)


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


async def pickup_manual_runs(jobs: dict[str, Job], tasks: set[asyncio.Task], executor: ContextExecutor) -> None:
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
    repo: SchedulerRunRepository,
    run_id: str,
    func: Callable[..., Any],
    kwargs: dict[str, Any],
    executor: ContextExecutor,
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
