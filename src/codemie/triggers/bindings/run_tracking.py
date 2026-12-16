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

"""Run lifecycle helpers shared by the tracked scheduler wrappers: log entries, workflow wait, in-flight registry."""

from __future__ import annotations

import asyncio
import threading
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, UTC
from typing import TYPE_CHECKING

from codemie.configs import config, logger
from codemie.core.workflow_models.workflow_execution import WorkflowExecutionStatusEnum
from codemie.triggers.actor_outcomes import ActorOutcome, InvocationResult

if TYPE_CHECKING:
    from codemie.repository.scheduler_run_repository import SchedulerRunRepository

WORKFLOW_POLL_INTERVAL_SECONDS = 5
# About a minute of failed polls; one transient DB error must not fail a run whose workflow is still going.
WORKFLOW_POLL_MAX_CONSECUTIVE_ERRORS = 12

AsyncActor = Callable[..., Awaitable[InvocationResult | ActorOutcome | None]]

# Workflow outcomes that end a scheduler run as failed: the workflow did not complete successfully.
_WORKFLOW_STOPPED_MESSAGES: dict[WorkflowExecutionStatusEnum, str] = {
    WorkflowExecutionStatusEnum.FAILED: "Workflow execution Failed",
    WorkflowExecutionStatusEnum.ABORTED: "Workflow execution Aborted",
    WorkflowExecutionStatusEnum.INTERRUPTED: "Workflow was interrupted before completing",
    WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED: (
        "Workflow requires authentication: renew the integration credentials and run again"
    ),
    WorkflowExecutionStatusEnum.NEEDS_TRIAGE: "Workflow needs manual triage after recovery",
}


# Runs still executing in this process. Leadership regain restarts this same Cron instance without
# stopping the tasks of the previous term, so the restart sweep must not fail their rows.
# Reference-counted: a run is registered by the claim/admission step and again by the tracked wrapper.
_in_flight_counts: Counter[str] = Counter()
_in_flight_lock = threading.Lock()


def in_flight_run_ids() -> frozenset[str]:
    """Snapshot of the runs executing in this process."""
    with _in_flight_lock:
        return frozenset(_in_flight_counts)


@contextmanager
def in_flight(run_id: str) -> Iterator[None]:
    with _in_flight_lock:
        _in_flight_counts[run_id] += 1
    try:
        yield
    finally:
        with _in_flight_lock:
            _in_flight_counts[run_id] -= 1
            if _in_flight_counts[run_id] <= 0:
                del _in_flight_counts[run_id]


async def wait_for_workflow(execution_id: str) -> WorkflowExecutionStatusEnum | None:
    """Block until the workflow execution leaves Not Started / In Progress / Recovering; None if its row is missing.

    The workflow endpoint answers before the workflow runs, so the scheduler run must stay 'running'
    until then, or the single-active-run guard would let a second run start on top of it.
    Bounded by SCHEDULER_RUN_MAX_DURATION, the same limit the stale-run sweep applies.
    """
    from codemie.core.workflow_models.workflow_execution import WorkflowExecution

    deadline = asyncio.get_running_loop().time() + config.SCHEDULER_RUN_MAX_DURATION
    failed_polls = 0
    while True:
        try:
            executions = await asyncio.to_thread(WorkflowExecution.get_by_execution_id, execution_id)
            failed_polls = 0
        except Exception as exc:
            failed_polls += 1
            if failed_polls >= WORKFLOW_POLL_MAX_CONSECUTIVE_ERRORS:
                raise
            logger.warning(
                "Workflow status poll failed (%d), retrying: execution_id=%s error=%r", failed_polls, execution_id, exc
            )
            await asyncio.sleep(WORKFLOW_POLL_INTERVAL_SECONDS)
            continue
        if not executions:
            return None
        if not executions[0].is_active():
            return executions[0].overall_status
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError(f"Workflow execution {execution_id} still running after the maximum run duration")
        await asyncio.sleep(WORKFLOW_POLL_INTERVAL_SECONDS)


class ActorInvocationError(Exception):
    """The assistant or workflow actor reported that its invocation was rejected."""


def run_logs(started_at: datetime, finished_at: datetime, status: str, detail: str | None = None) -> list[dict]:
    """Lifecycle entries for Run Details, in the shape SchedulerRunService._build_logs reads.

    A skipped run never started, so it gets the closing entry only. The error text of a failed run
    is added by _build_logs from error_data and is not repeated here.
    """
    level = {"failed": "ERROR", "skipped": "WARNING"}.get(status, "INFO")
    closing = {
        "timestamp": finished_at.isoformat(),
        "level": level,
        "message": f"Run {status}" + (f": {detail}" if detail else ""),
    }
    if status == "skipped":
        return [closing]
    return [{"timestamp": started_at.isoformat(), "level": "INFO", "message": "Run started"}, closing]


async def completion_fields(
    actor_fn: AsyncActor, kwargs: dict, repo: SchedulerRunRepository, run_id: str, started_at: datetime
) -> dict:
    """Run the actor and build the terminal update for its SchedulerRun row."""
    # CR-003: capture retval so conversation_id and resource_execution_id can be persisted
    retval = await actor_fn(**kwargs)
    if retval and retval.get("status") == "failed":
        raise ActorInvocationError(retval.get("reason") or "Actor invocation failed")
    execution_id = retval.get("resource_execution_id") if retval else None
    workflow_status = None
    if kwargs.get("workflow_id") and execution_id:
        repo.update(run_id, {"resource_execution_id": execution_id})
        workflow_status = await wait_for_workflow(execution_id)
    finished_at = datetime.now(UTC)
    fields: dict = {
        "status": "completed",
        "finished_at": finished_at,
        "duration_ms": int((finished_at - started_at).total_seconds() * 1000),
    }
    if workflow_status in _WORKFLOW_STOPPED_MESSAGES:
        fields["status"] = "failed"
        fields["error_data"] = {
            "message": _WORKFLOW_STOPPED_MESSAGES[workflow_status],
            "type": "WorkflowExecutionError",
        }
    fields["logs"] = run_logs(started_at, finished_at, fields["status"])
    if retval:
        for key in ("conversation_id", "resource_execution_id", "metrics"):
            if retval.get(key):
                fields[key] = retval[key]
    return fields
