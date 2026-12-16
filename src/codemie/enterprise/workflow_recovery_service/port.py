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

"""Backend port of the workflow recovery service.

Every member is real except mark_execution_triage, which belongs to a later recovery story and raises.

Contract with the package launcher (codemie-enterprise RecoveryBackendPort):
- reserve_slot / release_slot hold one run slot per execution id in the execution registry, under
  WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD. The launcher reserves the slot before its claim; the run takes the
  slot over when it starts, and the start thread releases it when the run ends. There is no second semaphore.
- resume_locally starts an execution that the launcher already claimed: it does not claim again. It answers
  StartResult.STARTED or StartResult.NOT_APPLIED (the conditional IN_PROGRESS write changed no row) and raises
  on an error, after it releases the slot.
- is_execution_live reads the execution registry (a run active in this process), not the held claims.
- is_draining is False until planned drain exists.
"""

from __future__ import annotations

import asyncio
import os
import socket
from typing import TYPE_CHECKING, Literal

from codemie.configs import config
from codemie.workflows.execution_registry import execution_registry

if TYPE_CHECKING:
    from codemie_enterprise.workflow_recovery.models import RecoveryCandidate, StartResult

_CANDIDATE_STATUSES = frozenset({"IN_PROGRESS", "RECOVERING"})


class WorkflowRecoveryNotImplementedError(NotImplementedError):
    """A port member that a later recovery story implements."""


class BackendRecoveryPort:
    """Implements the package RecoveryBackendPort."""

    @staticmethod
    def _not_implemented(member: str) -> WorkflowRecoveryNotImplementedError:
        return WorkflowRecoveryNotImplementedError(f"Workflow recovery port member '{member}' is not implemented yet")

    def pod_id(self) -> str:
        return os.environ.get("POD_NAME") or socket.gethostname()

    def has_local_capacity(self) -> bool:
        """True while this process runs fewer root workflow runs than the per-pod limit (read per call)."""
        return execution_registry.has_capacity(config.WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD)

    def is_execution_live(self, execution_id: str) -> bool:
        """True while a run of the execution is active in this process. Memory only; never raises."""
        return bool(execution_registry.is_live(execution_id))

    def reserve_slot(self, execution_id: str) -> bool:
        """Reserve a run slot for the execution under the per-pod limit. A held id takes no second slot."""
        return execution_registry.reserve_slot(execution_id, config.WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD)

    def release_slot(self, execution_id: str) -> None:
        """Release the slot held for the execution. Does nothing when it holds none."""
        execution_registry.release_slot(execution_id)

    def is_draining(self) -> bool:
        return False

    async def list_recovery_candidates(self, status: Literal["IN_PROGRESS", "RECOVERING"]) -> list[RecoveryCandidate]:
        """Managed root executions in `status`, each with its newest running step name and recovery generation."""
        if status not in _CANDIDATE_STATUSES:
            raise ValueError(f"Unsupported recovery candidate status: {status!r}")
        from codemie.core.workflow_models.workflow_execution import (
            WorkflowExecution,
            WorkflowExecutionState,
            WorkflowExecutionStatusEnum,
        )
        from codemie_enterprise.workflow_recovery.models import RecoveryCandidate

        def load() -> list[RecoveryCandidate]:
            roots = WorkflowExecution.list_managed_roots(WorkflowExecutionStatusEnum[status])
            steps = WorkflowExecutionState.latest_in_progress_step_names([root[0] for root in roots])
            return [
                RecoveryCandidate(
                    execution_id=execution_id,
                    status=row_status.name,
                    running_step=steps.get(execution_id),
                    generation=generation,
                )
                for execution_id, row_status, generation in roots
            ]

        return await asyncio.to_thread(load)

    async def mark_execution_recovering(self, execution_id: str, reason: str, generation: int) -> bool:  # noqa: ARG002 - port signature; the package stores the reason
        """Move the execution to RECOVERING at `generation`. `reason` is not stored. False when the row moved on."""
        from codemie.core.workflow_models.workflow_execution import WorkflowExecution

        return await asyncio.to_thread(WorkflowExecution.mark_recovering, execution_id, generation)

    async def mark_execution_triage(self, execution_id: str, reason: str) -> None:  # noqa: ARG002 - port signature; implemented by the NEEDS_TRIAGE story
        raise self._not_implemented("mark_execution_triage")

    async def resume_locally(self, execution_id: str, generation: int) -> StartResult:
        """Resume an execution the recovery service already claimed at `generation`.

        NOT_APPLIED means another owner moved on: the execution is not this pod's any more.
        Raises when the run cannot be started, after releasing the slot (a start that fails after a launcher
        timeout would otherwise leave a pending slot).
        """
        from codemie.service.workflow_recovery import automatic_resume
        from codemie.service.workflow_recovery import resume_locally as resume_service
        from codemie_enterprise.workflow_recovery.models import StartResult

        prepare, start = automatic_resume.build_callbacks(execution_id)
        outcome = await asyncio.to_thread(
            resume_service.resume_locally,
            execution_id,
            resume_service.ResumeSource.AUTOMATIC,
            prepare,
            start,
            held_generation=generation,
        )
        if outcome.result is resume_service.ResumeResult.STARTED:
            return StartResult.STARTED
        if outcome.result is resume_service.ResumeResult.NOT_APPLIED:
            return StartResult.NOT_APPLIED
        self.release_slot(execution_id)
        raise RuntimeError(f"Resume of execution {execution_id} failed ({outcome.reason})") from outcome.error
