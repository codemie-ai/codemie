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

"""One resume path for a workflow execution that this pod runs now.

The manual resume endpoint calls it today; the recovery launcher calls it through the backend port later.
The service claims the record, moves the row to the claimed generation, marks it IN_PROGRESS and starts the executor.
It is sync and blocks on Redis and PostgreSQL: call it from a worker thread. It never raises.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from codemie.configs import logger
from codemie.core.exceptions import OwnershipLostError
from codemie.core.workflow_models import WorkflowExecution, WorkflowExecutionStatusEnum
from codemie.enterprise.workflow_recovery_service import hooks as recovery_hooks
from codemie.service.workflow_service import WorkflowService
from codemie.workflows.execution_registry import execution_registry
from codemie.workflows.ownership import Ownership, find_refusal


class ResumeSource(StrEnum):
    MANUAL = "manual"
    AUTOMATIC = "automatic"
    OPERATOR = "operator"


class ResumeResult(StrEnum):
    STARTED = "started"
    NOT_APPLIED = "not_applied"
    ERROR = "error"


@dataclass
class ResumeLocallyOutcome:
    result: ResumeResult
    reason: str | None = None
    value: Any = None  # what `start` returned
    error: Exception | None = None  # the exception behind an ERROR result


def _warn(action: str, execution_id: str, exc: BaseException) -> None:
    # Class name only: messages can echo connection strings.
    logger.warning(f"Workflow resume {action} failed for execution {execution_id} ({type(exc).__name__})")


def _release_own(execution_id: str, generation: int | None, previous_status: str | None) -> None:
    """Give back the claim this call took, only while this pod still holds that generation.

    The release helpers release whatever generation the pod holds now; a newer resume on this pod may hold a newer
    one, and that claim is not ours to give back.
    """
    if generation is None or recovery_hooks.held_generation(execution_id) != generation:
        return
    recovery_hooks.safe_release_claim(execution_id, previous_status)


def _release_after_claim_error(execution_id: str, source: ResumeSource, previous_status: str | None) -> None:
    """The record may be claimed although the call failed: a release (no-op when this pod holds nothing).

    Not for a run that is live on this pod: the record this pod holds is that run's.
    """
    if source is not ResumeSource.AUTOMATIC and not execution_registry.is_live(execution_id):
        recovery_hooks.safe_release_claim(execution_id, previous_status)


def _resolve_source(requested: ResumeSource, execution: WorkflowExecution) -> ResumeSource:
    """A manual request on a managed NEEDS_TRIAGE row is an operator resume (the triage task, D3).

    Decided from the row this call reads, so the path, the claim and `proceed_if_refused` see one snapshot.
    """
    if (
        requested is ResumeSource.MANUAL
        and execution.overall_status == WorkflowExecutionStatusEnum.NEEDS_TRIAGE
        and execution.recovery_generation is not None
    ):
        return ResumeSource.OPERATOR
    return requested


def _claim(execution_id: str, source: ResumeSource, row_generation: int | None, held_generation: int | None):
    if source is ResumeSource.MANUAL:
        return recovery_hooks.manual_resume_claim(execution_id)
    if source is ResumeSource.OPERATOR:
        if row_generation is None:
            raise ValueError("an operator resume needs a managed row: its recovery generation is null")
        return recovery_hooks.operator_resume_claim(execution_id, row_generation)
    if held_generation is None:
        raise ValueError("an automatic resume needs the generation held by the launcher")
    if held_generation != row_generation:
        # The launcher claims at the Postgres generation and the claim does not raise it: any other value is stale.
        return recovery_hooks.ClaimOutcome(recovery_hooks.NOT_APPLIED)
    return recovery_hooks.ClaimOutcome(recovery_hooks.APPLIED, held_generation)


def _recovery_enabled() -> bool:
    from codemie.enterprise.workflow_recovery import is_workflow_recovery_enabled

    return is_workflow_recovery_enabled()


def _mark_in_progress(execution_id: str, ownership: Ownership, source: ResumeSource) -> None:
    # Re-read: `prepare` may have written the row (the user message), and the update writes every column.
    row = WorkflowService.find_workflow_execution_by_id(execution_id)
    if row.overall_status == WorkflowExecutionStatusEnum.ABORTED:
        # An abort wins over a resume: the executor reads ABORTED and does not run the graph.
        return
    row.overall_status = WorkflowExecutionStatusEnum.IN_PROGRESS
    if source is ResumeSource.OPERATOR and not _recovery_enabled():
        ownership.write_row(row, clear_generation=True)
    else:
        ownership.write_row(row)


def _mark_in_progress_unless_written(
    execution_id: str, ownership: Ownership, source: ResumeSource, written: bool
) -> bool:
    """Manual and operator resumes write IN_PROGRESS after `prepare`; an automatic one wrote it before."""
    if not written:
        _mark_in_progress(execution_id, ownership, source)
    return True


def _restore_status(execution_id: str, ownership: Ownership, previous_status: Any) -> None:
    try:
        row = WorkflowService.find_workflow_execution_by_id(execution_id)
        row.overall_status = previous_status
        ownership.write_row(row)
    except Exception as exc:
        # Includes a lost ownership: the new owner decides the status now.
        _warn("status restore", execution_id, exc)


def _revert_automatic(execution_id: str, generation: int | None) -> None:
    """Undo the automatic IN_PROGRESS write; conditional, so a concurrent abort or triage stays as it is."""
    try:
        WorkflowExecution.revert_in_progress_to_recovering(execution_id, generation)
    except Exception as exc:
        _warn("status revert", execution_id, exc)


def _undo_in_progress(
    execution_id: str, automatic: bool, held_generation: int | None, ownership: Ownership, previous_status: Any
) -> None:
    """Take back an IN_PROGRESS write after a failed start: conditionally for an automatic resume, else restore."""
    if automatic:
        _revert_automatic(execution_id, held_generation)
    else:
        _restore_status(execution_id, ownership, previous_status)


def _claim_new(execution_id: str, source: ResumeSource, row_generation: int | None, held_generation: int | None):
    """`_claim`, but a manual claim that gives no generation above the one this pod already held is a refusal.

    After a lost reply the package reports "applied" for any record this pod owns, also when the script refused
    because a run of this pod holds it. A real manual claim always raises the generation.
    """
    if source is not ResumeSource.MANUAL:
        return _claim(execution_id, source, row_generation, held_generation)
    held_before = recovery_hooks.held_generation(execution_id)
    claim = _claim(execution_id, source, row_generation, held_generation)
    if claim.result == recovery_hooks.APPLIED and held_before is not None and claim.generation <= held_before:
        return recovery_hooks.ClaimOutcome(recovery_hooks.NOT_APPLIED)
    return claim


def resume_locally(  # noqa: PLR0913 - the arguments of the service it wraps
    execution_id: str,
    source: ResumeSource,
    prepare: Callable[[Ownership], Any],
    start: Callable[[Any], Any],
    held_generation: int | None = None,
    proceed_if_refused: Callable[[WorkflowExecution], bool] | None = None,
) -> ResumeLocallyOutcome:
    """Resume `execution_id` on this pod. Never raises. See `_resume_locally` for the arguments.

    A claimed resume counts as live from its claim until its run starts, so its lease is renewed while the run waits
    for a thread. The marker is dropped here when the run does not start.
    """
    marked: list[str] = []  # the marker this call set; another resume of the same id may hold its own
    outcome = _resume_locally(execution_id, source, prepare, start, held_generation, proceed_if_refused, marked)
    if marked and outcome.result is not ResumeResult.STARTED:
        execution_registry.clear_starting(execution_id)
    return outcome


@dataclass
class _ClaimState:
    """What the claim phase learned; the failure paths of the start phase read it."""

    claimed: bool = False  # this call took the claim and so must give it back on a failure
    claimed_generation: int | None = None
    previous_status: Any = None
    previous_status_name: str | None = None
    ownership: Ownership | None = None
    source: ResumeSource | None = None  # the source after the operator or manual resolution


def _claim_phase(  # noqa: PLR0913  # the inputs of one resume call, split out of _resume_locally
    execution_id: str,
    source: ResumeSource,
    held_generation: int | None,
    proceed_if_refused: Callable[[WorkflowExecution], bool] | None,
    marked: list[str] | None,
    state: _ClaimState,
) -> ResumeLocallyOutcome | None:
    """Take or skip the claim. Return an outcome to stop with, or None to go on with `state.ownership`."""
    execution = WorkflowService.find_workflow_execution_by_id(execution_id)
    state.previous_status = execution.overall_status
    state.previous_status_name = getattr(state.previous_status, "name", None)
    row_generation = execution.recovery_generation
    source = state.source = _resolve_source(source, execution)

    claim = _claim_new(execution_id, source, row_generation, held_generation)
    if claim.result == recovery_hooks.ERROR:
        _release_after_claim_error(execution_id, source, state.previous_status_name)
        return ResumeLocallyOutcome(ResumeResult.ERROR, "claim_error")
    if claim.result == recovery_hooks.APPLIED:
        _apply_claim(execution, source, claim.generation, marked, state)
        return None
    refused = _refused_claim_outcome(execution, source, claim.result, proceed_if_refused)
    if refused is not None:
        return refused
    state.ownership = Ownership(held=row_generation, root_execution_id=execution_id)
    return None


def _apply_claim(
    execution: WorkflowExecution,
    source: ResumeSource,
    generation: int,
    marked: list[str] | None,
    state: _ClaimState,
) -> None:
    execution_id = execution.execution_id
    row_generation = execution.recovery_generation
    state.claimed = source is not ResumeSource.AUTOMATIC
    state.claimed_generation = generation
    state.ownership = Ownership(held=generation, root_execution_id=execution_id)
    if source is ResumeSource.AUTOMATIC:
        return
    # The run may wait in a thread pool for longer than the lease lasts: it counts as live from the claim,
    # so the lease is renewed and the detector does not hand the run to another pod.
    execution_registry.mark_starting(execution_id)
    if marked is not None:
        marked.append(execution_id)
    # The record moved to the claimed generation; the row follows, or the guarded writes below are refused.
    # An automatic resume holds the generation the row already has: the detector wrote it at takeover.
    WorkflowExecution.set_recovery_generation(execution.id, row_generation, generation)


def _refused_claim_outcome(
    execution: WorkflowExecution,
    source: ResumeSource,
    claim_result: Any,
    proceed_if_refused: Callable[[WorkflowExecution], bool] | None,
) -> ResumeLocallyOutcome | None:
    if claim_result == recovery_hooks.UNMANAGED and source is ResumeSource.OPERATOR and _recovery_enabled():
        # The flag is on, but this pod's recovery service did not start: the triage record cannot be claimed
        # here, and a run without the claim could race the resume of another pod.
        return ResumeLocallyOutcome(
            ResumeResult.ERROR,
            "recovery_unavailable",
            error=RuntimeError("workflow recovery is not running on this pod, try the resume again"),
        )
    if claim_result == recovery_hooks.NOT_APPLIED and (
        source is ResumeSource.OPERATOR or not (proceed_if_refused and proceed_if_refused(execution))
    ):
        return ResumeLocallyOutcome(ResumeResult.NOT_APPLIED, "claim_refused")
    return None


def _start_phase(
    execution_id: str,
    prepare: Callable[[Ownership], Any],
    start: Callable[[Any], Any],
    held_generation: int | None,
    state: _ClaimState,
) -> ResumeLocallyOutcome:
    ownership = state.ownership
    source = state.source
    automatic = source is ResumeSource.AUTOMATIC
    written = False
    try:
        if automatic:
            # Conditional write before the executor exists: a row that is no longer RECOVERING at this generation
            # (aborted, triaged, taken over) starts nothing.
            written = WorkflowExecution.mark_in_progress_from_recovering(execution_id, held_generation)
            if not written:
                return ResumeLocallyOutcome(ResumeResult.NOT_APPLIED, "status_changed")
        executor = prepare(ownership)
        executor.progress_written = True
        written = _mark_in_progress_unless_written(execution_id, ownership, source, written)
        value = start(executor)
        return ResumeLocallyOutcome(ResumeResult.STARTED, None, value)
    except Exception as exc:
        if find_refusal(exc) is not None:
            # A new owner holds a newer generation: the claim and the status are theirs now.
            return ResumeLocallyOutcome(ResumeResult.NOT_APPLIED, "ownership_lost")
        _warn("start", execution_id, exc)
        if written:
            _undo_in_progress(execution_id, automatic, held_generation, ownership, state.previous_status)
        if state.claimed:
            # An operator resume restores NEEDS_TRIAGE on the row; the package has no triage release, so the record
            # goes back as an interruption at the claimed generation.
            _release_own(execution_id, state.claimed_generation, state.previous_status_name)
        return ResumeLocallyOutcome(ResumeResult.ERROR, "start_error", error=exc)


def _resume_locally(  # noqa: PLR0913  # one entry point for the three resume paths
    execution_id: str,
    source: ResumeSource,
    prepare: Callable[[Ownership], Any],
    start: Callable[[Any], Any],
    held_generation: int | None = None,
    proceed_if_refused: Callable[[WorkflowExecution], bool] | None = None,
    marked: list[str] | None = None,
) -> ResumeLocallyOutcome:
    """Resume `execution_id` on this pod. Never raises. See `_resume_locally` for the arguments.

    A claimed resume counts as live from its claim until its run starts, so its lease is renewed while the run waits
    for a thread. The marker is dropped here when the run does not start.
    """
    state = _ClaimState()
    try:
        early = _claim_phase(execution_id, source, held_generation, proceed_if_refused, marked, state)
    except OwnershipLostError:
        # The claim is this call's and the row write after it was refused: keeping it would block every resume.
        _release_own(execution_id, state.claimed_generation if state.claimed else None, state.previous_status_name)
        return ResumeLocallyOutcome(ResumeResult.NOT_APPLIED, "ownership_lost")
    except Exception as exc:
        _warn("claim", execution_id, exc)
        if state.claimed:
            _release_own(execution_id, state.claimed_generation, state.previous_status_name)
        return ResumeLocallyOutcome(ResumeResult.ERROR, "claim_error", error=exc)
    if early is not None:
        return early
    return _start_phase(execution_id, prepare, start, held_generation, state)
