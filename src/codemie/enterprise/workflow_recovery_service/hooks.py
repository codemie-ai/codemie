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


"""Fail-open calls from the workflow code to the recovery record API of codemie-enterprise.

All calls are sync and block on Redis: call them from a worker thread, or through a thread pool from the event loop.
A Redis failure is logged once (execution id and exception class only) and the run goes on unmanaged.
"""

from __future__ import annotations

from dataclasses import dataclass

from codemie.configs import logger
from codemie.enterprise.workflow_recovery_service.bridge import get_heartbeat_reader, get_workflow_recovery_service
from codemie.enterprise.workflow_recovery_service.port import BackendRecoveryPort

CREATED = "created"
EXISTS = "exists"
UNMANAGED = "unmanaged"
APPLIED = "applied"
NOT_APPLIED = "not_applied"
ERROR = "error"
TERMINAL_STATUSES = frozenset({"SUCCEEDED", "FAILED", "ABORTED"})


def _warn(action: str, execution_id: str, exc: Exception) -> None:
    # Class name only: messages can echo the Redis URL and password.
    logger.warning(f"Workflow recovery {action} failed for execution {execution_id} ({type(exc).__name__})")


def is_active() -> bool:
    """True when the recovery service runs on this pod."""
    return get_workflow_recovery_service() is not None


def held_generation(execution_id: str) -> int | None:
    """The generation this pod holds for the execution in memory, or None. Never raises."""
    service = get_workflow_recovery_service()
    if service is None:
        return None
    try:
        return service.held_generation(execution_id)
    except Exception as exc:
        _warn("held read", execution_id, exc)
        return None


def holds(execution_id: str) -> bool:
    """True when this pod holds the execution in memory. Never raises."""
    return held_generation(execution_id) is not None


def create_record(execution_id: str) -> str:
    """Create the recovery record for a root execution. Return "created", "exists" or "unmanaged"."""
    service = get_workflow_recovery_service()
    if service is None:
        return UNMANAGED
    from codemie_enterprise.workflow_recovery import CreateResult

    try:
        result = service.create(execution_id)
    except Exception as exc:
        _warn("create", execution_id, exc)
        return UNMANAGED
    return EXISTS if result is CreateResult.ALREADY_EXISTS else CREATED


def record_progress(execution_id: str) -> None:
    service = get_workflow_recovery_service()
    if service is None:
        return
    from codemie_enterprise.workflow_recovery import RecoveryRecordError

    try:
        service.record_progress(execution_id, checkpoint=True)
    except RecoveryRecordError as exc:
        _warn("progress", execution_id, exc)


def release_terminal(execution_id: str, status: str) -> None:
    """Release the record of an ended root execution. status is SUCCEEDED, FAILED or ABORTED."""
    service = get_workflow_recovery_service()
    if service is None:
        return
    from codemie_enterprise.workflow_recovery import RecoveryRecordError

    try:
        service.release_terminal(execution_id, status)
    except RecoveryRecordError as exc:
        _warn("release", execution_id, exc)


def release_interruption(execution_id: str) -> None:
    service = get_workflow_recovery_service()
    if service is None:
        return
    from codemie_enterprise.workflow_recovery import RecoveryRecordError

    try:
        service.release_interruption(execution_id)
    except RecoveryRecordError as exc:
        _warn("release", execution_id, exc)


@dataclass(frozen=True)
class ClaimOutcome:
    """Result of a resume claim. `generation` is the claimed generation, set only when `result` is "applied"."""

    result: str
    generation: int | None = None


def manual_resume_claim(execution_id: str) -> ClaimOutcome:
    """Claim a record for a manual resume.

    Result is "applied" (with the new generation), "not_applied", "unmanaged" (no service on this pod) or "error"
    (the claim call failed: the record may or may not be claimed, the caller must not guess).
    """
    service = get_workflow_recovery_service()
    if service is None:
        return ClaimOutcome(UNMANAGED)
    from codemie_enterprise.workflow_recovery import RecordResult

    try:
        outcome = service.manual_resume(execution_id)
    except Exception as exc:
        _warn("resume claim", execution_id, exc)
        return ClaimOutcome(ERROR)
    if outcome.result is RecordResult.APPLIED:
        return ClaimOutcome(APPLIED, outcome.generation)
    return ClaimOutcome(NOT_APPLIED)


def operator_resume_claim(execution_id: str, expected_generation: int) -> ClaimOutcome:
    """Claim a NEEDS_TRIAGE record with one operator_resume from `expected_generation`.

    An applied operator_resume already holds the record on this pod at the next generation, with owner and lease;
    that generation is the claim. A refusal gives "not_applied"; an exception gives "error" (the package itself holds
    the record when a lost reply hid an applied resume).
    """
    service = get_workflow_recovery_service()
    if service is None:
        return ClaimOutcome(UNMANAGED)
    from codemie_enterprise.workflow_recovery import RecordResult

    try:
        outcome = service.operator_resume(execution_id, expected_generation)
    except Exception as exc:
        _warn("operator resume claim", execution_id, exc)
        return ClaimOutcome(ERROR)
    if outcome.result is RecordResult.APPLIED:
        return ClaimOutcome(APPLIED, outcome.generation)
    return ClaimOutcome(NOT_APPLIED)


def is_owned_by_running_pod(execution_id: str) -> bool:
    """True when the owner pod of the record still runs the execution.

    That is: this pod holds the execution, or the owner is another pod with a fresh heartbeat. An owner equal to this
    pod's id with nothing held is a leftover of an earlier process. Any read error is logged and counts as False.
    The package has no public read method yet; this is the only place that reaches the private store.
    """
    service = get_workflow_recovery_service()
    reader = get_heartbeat_reader()
    if service is None or reader is None:
        return False
    from codemie_enterprise.workflow_recovery import RecoveryRecord

    try:
        record = service._store().get(execution_id)
        if not isinstance(record, RecoveryRecord) or record.owner_pod_id is None:
            return False
        if record.owner_pod_id == BackendRecoveryPort().pod_id():
            return service.held_generation(execution_id) is not None
        return not reader.is_stale(record.owner_pod_id)
    except Exception as exc:
        _warn("owner read", execution_id, exc)
        return False


def find_root_id(execution_id: str, execution) -> str:
    """Id of the root execution above `execution` (itself when it is a root)."""
    from codemie.service.workflow_service import WorkflowService  # deferred: avoids circular import

    root_id = execution_id
    current = execution
    visited = {root_id}
    while current is not None and current.parent_execution_id and current.parent_execution_id not in visited:
        root_id = current.parent_execution_id
        visited.add(root_id)
        current = WorkflowService.find_workflow_execution_by_id(root_id)
    return root_id


def safe_release_terminal(execution_id: str, status: str) -> None:
    """release_terminal that never raises: the status is already written."""
    try:
        release_terminal(execution_id, status)
    except Exception as exc:
        _warn("release", execution_id, exc)


def safe_release_interruption(execution_id: str) -> None:
    try:
        release_interruption(execution_id)
    except Exception as exc:
        _warn("release", execution_id, exc)


def safe_release_claim(execution_id: str, previous_status: str | None) -> None:
    """Give a resume claim back. Never raises.

    A claim of a terminal execution removed the record's expiry, so it is released with that terminal status again,
    which sets the expiry. Any other claim is released as an interruption.
    """
    if previous_status in TERMINAL_STATUSES:
        safe_release_terminal(execution_id, previous_status)
    else:
        safe_release_interruption(execution_id)


def safe_record_progress(execution_id: str) -> None:
    """record_progress that never raises: progress is best effort."""
    try:
        record_progress(execution_id)
    except Exception as exc:
        _warn("progress", execution_id, exc)
