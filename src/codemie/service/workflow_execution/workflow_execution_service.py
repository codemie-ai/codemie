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

from typing import Any, Literal, Optional
from datetime import datetime
import threading

from codemie.chains.base import StreamedGenerationResult, WorkflowStateEvent, WorkflowStateEventType
from codemie.configs import logger
from codemie.core.exceptions import NotFoundException, OwnershipLostError
from codemie.service.workflow_execution.stop_output import clear_output_of_resolved_stop
from codemie.core.workflow_models import (
    WorkflowConfig,
    WorkflowExecution,
    WorkflowExecutionStatusEnum,
    WorkflowExecutionState,
)
from codemie.core.thread import MessageQueue
from codemie.workflows.ownership import Ownership
from codemie.enterprise.workflow_recovery_service import hooks as recovery_hooks
from codemie.core.constants import ChatRole
from codemie.core.dependecies import get_current_project
from codemie.rest_api.security.user import User
from codemie.service.request_summary_manager import request_summary_manager
from codemie.service.monitoring.headroom_monitoring_service import HeadroomMonitoringService
from codemie.service.monitoring.workflow_monitoring_service import WorkflowMonitoringService

REFRESH_WAIT_FOR = 'wait_for'
EXECUTION_ID_KEYWORD = 'execution_id.keyword'

_TERMINAL_STATUSES = {
    WorkflowExecutionStatusEnum.SUCCEEDED,
    WorkflowExecutionStatusEnum.FAILED,
    WorkflowExecutionStatusEnum.ABORTED,
}


def _load_workflow_config_for_abort(workflow_service, execution) -> Optional[WorkflowConfig]:
    try:
        return workflow_service.get_workflow(execution.workflow_id)
    except Exception as exc:
        logger.warning(
            f"Workflow config {execution.workflow_id} unavailable for execution {execution.execution_id}; "
            f"aborting without it: {exc}"
        )
        return None


class WorkflowExecutionService:
    @staticmethod
    def get_checkpoint_definition_change(
        execution_id: str,
    ) -> Literal["may_have_changed", "not_changed", "unknown"]:
        """Compare the current definition with the graph that wrote the latest checkpoint."""
        from codemie.workflows.checkpoint_saver import CheckpointSaver, WORKFLOW_DEFINITION_UPDATE_DATE

        executions = WorkflowExecution.get_by_execution_id(execution_id)
        if not executions:
            raise NotFoundException(f"Workflow execution {execution_id} not found")
        execution = executions[0]
        workflow_id = execution.workflow_id
        workflow = WorkflowConfig.find_by_id(workflow_id)
        if workflow is None:
            raise NotFoundException(f"Workflow {workflow_id} not found")
        if not execution.checkpoints:
            raise NotFoundException(f"Checkpoint for execution {execution_id} not found")

        try:
            metadata = CheckpointSaver()._deserialize(execution.checkpoints[-1].metadata)
        except Exception:
            # Serialized legacy metadata is untrusted; a decoder failure is indeterminate.
            return "unknown"
        try:
            timestamp = metadata[WORKFLOW_DEFINITION_UPDATE_DATE]
            if not isinstance(timestamp, str) or "T" not in timestamp:
                return "unknown"
            recorded = datetime.fromisoformat(timestamp)
            current = workflow.update_date
            if current == recorded:
                return "not_changed"
            if current > recorded:
                return "may_have_changed"
        except (ValueError, TypeError, KeyError, AttributeError):  # UnicodeError is a ValueError
            pass
        return "unknown"

    def __init__(
        self,
        workflow_config: WorkflowConfig,
        workflow_execution_id: str,
        user: User,
        thought_queue: Optional[MessageQueue] = None,
        ownership: Ownership | None = None,
    ):
        self._ownership = ownership if ownership is not None else Ownership.none()
        self.workflow_config = workflow_config
        self.user = user
        self.workflow_execution_id = workflow_execution_id
        self.workflow_execution_lock = threading.RLock()
        self.thought_queue = thought_queue  # For streaming state events
        self.workflow_execution = None
        self._run_attributes: dict[str, str] | None = None
        self._recovery_root: str | None = None
        # Set by WorkflowExecutor: one runtime contract checker per executor, shared by all its nodes
        self.runtime_contract_checker: Any = None
        # Set by WorkflowExecutor: False when the run has no checkpointer, so a stopped step cannot be resumed.
        self.stop_is_resumable = True
        # True once a node of this run wrote AUTHENTICATION_REQUIRED for a stop (read by the executor and finish()).
        self.stop_recorded = False
        self._refresh_workflow_execution()
        self._current_history_index = self._compute_current_history_index()

    @property
    def ownership(self) -> Ownership:
        return self._ownership

    def _is_aborted(self, action: str) -> bool:
        """True when the refreshed execution is ABORTED, so a late status write must not overwrite it."""
        if self.workflow_execution.overall_status != WorkflowExecutionStatusEnum.ABORTED:
            return False
        logger.info(
            f"Execution ID: {self.workflow_execution.execution_id} is ABORTED; "
            f"not overwriting status, skipped action = {action}"
        )
        return True

    def _is_root_execution(self) -> bool:
        return self.workflow_execution is not None and self.workflow_execution.parent_execution_id is None

    def _release_recovery_terminal(self, status: str) -> None:
        """Release the Redis recovery record of a root execution that just reached a terminal status."""
        if self._is_root_execution():
            recovery_hooks.safe_release_terminal(self.workflow_execution_id, status)

    def _release_recovery_interruption(self) -> None:
        """Release the Redis recovery record of a root execution that stopped waiting for the user."""
        if self._is_root_execution():
            recovery_hooks.safe_release_interruption(self.workflow_execution_id)

    def _release_recovery_if_aborted_elsewhere(self) -> None:
        """Release a root execution found ABORTED while this pod still holds it.

        The abort may have run before the record existed, or on another pod: either way this pod's entry is not
        dropped. A second ABORTED release applies again, drops the entry and sets the expiry.
        """
        if self._is_root_execution() and recovery_hooks.holds(self.workflow_execution_id):
            recovery_hooks.safe_release_terminal(self.workflow_execution_id, "ABORTED")

    def _record_recovery_progress(self) -> None:
        if not recovery_hooks.is_active():
            return
        if self._recovery_root is None:
            if self.workflow_execution is None:
                return  # unknown parent: do not cache this execution as its own root
            try:
                self._recovery_root = recovery_hooks.find_root_id(self.workflow_execution_id, self.workflow_execution)
            except Exception as exc:  # progress is best effort: a hook must never fail a step
                logger.warning(
                    f"Recovery progress failed for execution {self.workflow_execution_id} ({type(exc).__name__})"
                )
                return
        recovery_hooks.safe_record_progress(self._recovery_root)

    def fail(self, error_class: str, error_message: str):
        if self._ownership.stopped:
            # Another owner runs this execution: no status, metric, summary or recovery release from this attempt.
            logger.warning(
                f"Execution {self.workflow_execution_id} lost ownership; not reporting failure {error_class}"
            )
            return
        aborted = False
        with self.workflow_execution_lock:
            self._refresh_workflow_execution()
            if not self.workflow_execution:
                logger.error(
                    f"Workflow execution not found for execution_id: {self.workflow_execution_id}. "
                    "Cannot mark workflow as failed."
                )
            elif self.workflow_execution.overall_status == WorkflowExecutionStatusEnum.ABORTED:
                logger.info(
                    f"Execution ID: {self.workflow_execution.execution_id} is ABORTED; "
                    f"not overwriting status with FAILED, Reason = {error_message}"
                )
                aborted = True
            else:
                logger.warning(
                    f"Overall status for Execution ID: {self.workflow_execution.execution_id} "
                    f"set to {WorkflowExecutionStatusEnum.FAILED}, Reason = {error_message}"
                )

                self.workflow_execution.overall_status = WorkflowExecutionStatusEnum.FAILED
                self.workflow_execution.tokens_usage = self._calculate_tokens_usage(self.workflow_execution_id)
                self.workflow_execution.output = error_message  # replaces a stop payload of an earlier stop

                # Update assistant response in history
                self._update_assistant_response_in_history(error_message)

                self._ownership.write_row(self.workflow_execution, refresh=True)
                self._cleanup_inflight_states()

        if aborted:
            self._release_recovery_if_aborted_elsewhere()
            return
        if not self.workflow_execution:
            self._flush_llm_usage_metric(
                WorkflowExecutionStatusEnum.FAILED,
                additional_attributes={"error_class": error_class, "error_cause": error_message},
            )
            return

        WorkflowMonitoringService.send_workflow_execution_metric(
            workflow_config=self.workflow_config,
            workflow_execution_config=self.workflow_execution,
            user=self.user,
            request_id=self.workflow_execution_id,
            additional_attributes={"error_class": error_class, "error_cause": error_message},
            run_attributes=self._run_attributes,
        )
        self._finish_summary()
        self._release_recovery_terminal("FAILED")

    def _save_state(self, state, *, guarded: bool) -> None:
        """Save a step row through the ownership guard; an abort writes the plain row."""
        if guarded:
            self._ownership.save_state(state)
        else:
            state.save()

    def _cleanup_inflight_states(
        self, target_status: WorkflowExecutionStatusEnum = WorkflowExecutionStatusEnum.FAILED
    ) -> None:
        """Mark all in-flight step states as target_status; per-state failures are logged and skipped."""
        try:
            states = WorkflowExecutionState.get_all_by_fields(fields={EXECUTION_ID_KEYWORD: self.workflow_execution_id})
        except Exception as cleanup_exc:
            logger.error(f"Failed to query in-flight states for execution {self.workflow_execution_id}: {cleanup_exc}")
            states = []

        for state in states:
            if state.status in (
                WorkflowExecutionStatusEnum.IN_PROGRESS,
                WorkflowExecutionStatusEnum.INTERRUPTED,
            ):
                try:
                    state.status = target_status
                    state.completed_at = datetime.now()
                    self._save_state(state, guarded=target_status != WorkflowExecutionStatusEnum.ABORTED)
                except OwnershipLostError:
                    raise
                except Exception as cleanup_exc:
                    logger.error(
                        f"Failed to mark state as {target_status} for execution "
                        f"{self.workflow_execution_id}: {cleanup_exc}. Continuing cleanup."
                    )

    def abort(self):
        with self.workflow_execution_lock:
            self._refresh_workflow_execution()
            if not self.workflow_execution:
                logger.error(
                    f"Workflow execution not found for execution_id: {self.workflow_execution_id}. "
                    "Cannot abort workflow."
                )
            else:
                logger.warning(
                    f"Overall status for Execution ID: {self.workflow_execution.execution_id} "
                    f"set to {WorkflowExecutionStatusEnum.ABORTED}"
                )
                self.workflow_execution.overall_status = WorkflowExecutionStatusEnum.ABORTED
                clear_output_of_resolved_stop(self.workflow_execution, self.workflow_execution_id)
                calculated_tokens = self._calculate_tokens_usage(self.workflow_execution_id)
                if calculated_tokens is not None:
                    self.workflow_execution.tokens_usage = calculated_tokens

                self.workflow_execution.update(refresh=True)
                self._cleanup_inflight_states(WorkflowExecutionStatusEnum.ABORTED)

        if not self.workflow_execution:
            self._flush_llm_usage_metric(WorkflowExecutionStatusEnum.ABORTED)
            return

        WorkflowMonitoringService.send_workflow_execution_metric(
            workflow_config=self.workflow_config,
            workflow_execution_config=self.workflow_execution,
            user=self.user,
            request_id=self.workflow_execution_id,
            run_attributes=self._run_attributes,
        )
        self._finish_summary()
        # The status just written is ABORTED, whatever the row held before.
        self._release_recovery_terminal("ABORTED")
        self._abort_active_sub_execution()

    @staticmethod
    def abort_by_conversation_id(conversation_id: str, user: User) -> tuple[int, int]:
        """Abort all active (IN_PROGRESS or RECOVERING) executions of a conversation; returns (aborted, failed) counts.

        Failures are logged per execution so one failure does not skip the others.
        If the workflow config cannot be loaded (e.g. the workflow was deleted) the execution is
        still aborted, since abort() only needs the config for metrics.
        Uses a deferred import of WorkflowService to avoid a circular dependency
        between workflow_service and workflow_execution_service.
        """
        from codemie.service.workflow_service import WorkflowService  # deferred: avoids circular import

        aborted = 0
        failed = 0
        for execution in WorkflowExecution.get_active_by_conversation_id(conversation_id):
            try:
                workflow_config = _load_workflow_config_for_abort(WorkflowService(), execution)
                WorkflowExecutionService(
                    workflow_config=workflow_config,
                    workflow_execution_id=execution.execution_id,
                    user=user,
                ).abort()
                aborted += 1
            except Exception as exc:
                failed += 1
                logger.error(
                    f"Failed to abort workflow execution {execution.execution_id} "
                    f"for conversation {conversation_id}: {exc}"
                )
        return aborted, failed

    def _abort_active_sub_execution(self) -> None:
        """Cascade abort to the active sub-workflow child execution, if one is running.

        Uses a deferred import of WorkflowService to avoid a circular dependency
        between workflow_service and workflow_execution_service.
        """
        if not self.workflow_execution:
            return
        child_execution_id = self.workflow_execution.active_sub_execution_id
        if not child_execution_id:
            return
        try:
            from codemie.service.workflow_service import WorkflowService  # deferred: avoids circular import

            child_execution = WorkflowService.find_workflow_execution_by_id(child_execution_id)
            if not child_execution:
                logger.warning(
                    f"Sub-workflow execution {child_execution_id} not found during parent abort "
                    f"(parent: {self.workflow_execution_id}); skipping cascade."
                )
                return
            if child_execution.overall_status in _TERMINAL_STATUSES:
                return
            child_workflow_config = WorkflowService().get_workflow(child_execution.workflow_id)
            WorkflowExecutionService(
                workflow_config=child_workflow_config,
                workflow_execution_id=child_execution_id,
                user=self.user,
            ).abort()
            logger.info(
                f"Cascade-aborted sub-workflow execution {child_execution_id} (parent: {self.workflow_execution_id})."
            )
        except Exception as exc:
            logger.error(
                f"Failed to cascade-abort sub-workflow execution {child_execution_id} "
                f"(parent: {self.workflow_execution_id}): {exc}"
            )

    def interrupt(self, interrupted_state: str, checkpoint_state: Optional[dict] = None):
        if self._ownership.stopped:
            # Another owner runs this execution: no status, event or recovery release from this attempt.
            logger.warning(f"Execution {self.workflow_execution_id} lost ownership; not reporting the interruption")
            return
        with self.workflow_execution_lock:
            self._refresh_workflow_execution()
            if not self.workflow_execution:
                logger.error(
                    f"Workflow execution not found for execution_id: {self.workflow_execution_id}. "
                    "Cannot interrupt workflow."
                )
                return

            aborted = self._is_aborted("interrupt")
            if not aborted:
                self.workflow_execution.overall_status = WorkflowExecutionStatusEnum.INTERRUPTED
                self.workflow_execution.tokens_usage = self._calculate_tokens_usage(self.workflow_execution_id)
                self._ownership.write_row(self.workflow_execution, refresh=True)

                logger.warning(
                    f"Overall status for Execution ID: {self.workflow_execution.execution_id} "
                    f"set to {WorkflowExecutionStatusEnum.INTERRUPTED}"
                )

                predecessor_execution_id = None
                if interrupted_state:
                    predecessor_execution_id = self._interrupt_predecessor_state(interrupted_state, checkpoint_state)

                self._send_interrupted_event(interrupted_state, predecessor_execution_id)
        # Outside the lock and after the predecessor state and the event: a resume on another pod may claim from here.
        if aborted:
            self._release_recovery_if_aborted_elsewhere()
        else:
            self._release_recovery_interruption()

    def start_progress(self) -> WorkflowExecutionStatusEnum | None:
        """Mark the execution IN_PROGRESS unless it is ABORTED; return the status it replaced.

        Idempotent: an execution already IN_PROGRESS is left as is and IN_PROGRESS is returned.
        Returns None when the execution is missing or ABORTED, so there is nothing to revert.
        """
        with self.workflow_execution_lock:
            self._refresh_workflow_execution()
            if not self.workflow_execution:
                logger.error(
                    f"Workflow execution not found for execution_id: {self.workflow_execution_id}. "
                    "Cannot mark workflow as in progress."
                )
                return None

            if self._is_aborted("start_progress"):
                return None

            previous_status = self.workflow_execution.overall_status
            if previous_status == WorkflowExecutionStatusEnum.IN_PROGRESS:
                return previous_status

            self.workflow_execution.overall_status = WorkflowExecutionStatusEnum.IN_PROGRESS
            # Refused when another owner holds a newer recovery generation.
            self._ownership.write_row(self.workflow_execution, refresh=True)
            logger.info(
                f"Overall status for Execution ID: {self.workflow_execution.execution_id} "
                f"set to {WorkflowExecutionStatusEnum.IN_PROGRESS}"
            )
            return previous_status

    def revert_progress(self, previous_status: WorkflowExecutionStatusEnum | None) -> None:
        """Restore the status start_progress replaced, only while the execution is still IN_PROGRESS."""
        if previous_status is None or previous_status == WorkflowExecutionStatusEnum.IN_PROGRESS:
            return

        with self.workflow_execution_lock:
            self._refresh_workflow_execution()
            if not self.workflow_execution:
                return
            if self.workflow_execution.overall_status != WorkflowExecutionStatusEnum.IN_PROGRESS:
                return

            self.workflow_execution.overall_status = previous_status
            self.workflow_execution.update(refresh=True)
            logger.warning(
                f"Overall status for Execution ID: {self.workflow_execution.execution_id} "
                f"reverted to {previous_status}"
            )

    def resume_states(self):
        states = WorkflowExecutionState.get_all_by_fields(fields={EXECUTION_ID_KEYWORD: self.workflow_execution_id})
        for state in states:
            if state.status == WorkflowExecutionStatusEnum.INTERRUPTED:
                state.status = WorkflowExecutionStatusEnum.SUCCEEDED
                self._ownership.save_state(state)
            elif state.status == WorkflowExecutionStatusEnum.IN_PROGRESS and self._ownership.managed:
                # A step the lost pod left running. The run repeats it in a new row, so this row is closed now.
                # ABORTED, not INTERRUPTED: INTERRUPTED rows are turned into SUCCEEDED by this method, and startup
                # recovery fails them under a terminal execution. It leaves ABORTED rows as they are.
                state.status = WorkflowExecutionStatusEnum.ABORTED
                state.completed_at = datetime.now()
                self._ownership.save_state(state)

    def mark_authentication_required(self, output: str) -> None:
        """Set the overall workflow execution status to AUTHENTICATION_REQUIRED.

        Called by BaseNode when MCPAuthenticationRequiredException is raised,
        before the workflow graph exits. This stores the terminal status and
        output so `finish()` can preserve them later while still running shared
        cleanup such as token accounting, history updates, metrics, and summary
        clearing.

        Args:
            output: Serialized auth-required payload to persist on the overall
                workflow execution record.
        """
        with self.workflow_execution_lock:
            self._refresh_workflow_execution()
            if not self.workflow_execution:
                logger.error(
                    f"Workflow execution not found for execution_id: {self.workflow_execution_id}. "
                    "Cannot mark workflow as authentication required."
                )
                return

            aborted = self._is_aborted("mark_authentication_required")
            if not aborted:
                logger.info(
                    f"Overall status for Execution ID: {self.workflow_execution.execution_id} "
                    f"set to {WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED}"
                )
                self.workflow_execution.overall_status = WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED
                self.workflow_execution.output = output
                self._ownership.write_row(self.workflow_execution, refresh=True)
                self.stop_recorded = True
        if aborted:
            self._release_recovery_if_aborted_elsewhere()

    def clear_stop_output(self) -> None:
        """Drop the payload of an earlier stop from the output of a run that resumes, once, when it starts.

        The resumed run shows the output of its last step, as a normal run does. A new stop writes the payload again.
        """
        with self.workflow_execution_lock:
            self._refresh_workflow_execution()
            if not self.workflow_execution or not self.workflow_execution.output:
                return
            clear_output_of_resolved_stop(self.workflow_execution, self.workflow_execution_id)
            if not self.workflow_execution.output:
                self._ownership.write_row(self.workflow_execution, refresh=True)

    def finish(self):
        aborted = False
        auth_required = False
        superseded = False
        with self.workflow_execution_lock:
            self._refresh_workflow_execution()
            if not self.workflow_execution:
                logger.error(
                    f"Workflow execution not found for execution_id: {self.workflow_execution_id}. "
                    "Cannot mark workflow as finished."
                )
            elif self.workflow_execution.overall_status == WorkflowExecutionStatusEnum.ABORTED:
                aborted = True
            elif (
                self.stop_recorded
                and self.workflow_execution.overall_status != WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED
            ):
                # This run stopped, and a resume already took the row over: the row belongs to the resumed run.
                superseded = True
            else:
                self.workflow_execution.tokens_usage = self._calculate_tokens_usage(
                    self.workflow_execution_id,
                )

                if self.workflow_execution.overall_status == WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED:
                    auth_required = True
                    logger.info(
                        f"Overall status for Execution ID: {self.workflow_execution.execution_id} "
                        f"preserved as {WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED}"
                    )
                else:
                    logger.info(
                        f"Overall status for Execution ID: {self.workflow_execution.execution_id} "
                        f"set to {WorkflowExecutionStatusEnum.SUCCEEDED}"
                    )
                    self.workflow_execution.overall_status = WorkflowExecutionStatusEnum.SUCCEEDED

                # Update assistant response in history with final output
                self._update_assistant_response_in_history(self.workflow_execution.output)

                self._ownership.write_row(self.workflow_execution, refresh=True)

        if superseded:
            logger.warning(
                f"Execution {self.workflow_execution_id} was resumed while the stopped run was still ending: "
                "the stopped run writes no status"
            )
            self._finish_summary()
            return
        if aborted:
            self._release_recovery_if_aborted_elsewhere()
            return
        if not self.workflow_execution:
            self._flush_llm_usage_metric(WorkflowExecutionStatusEnum.SUCCEEDED)
            return

        WorkflowMonitoringService.send_workflow_execution_metric(
            workflow_config=self.workflow_config,
            workflow_execution_config=self.workflow_execution,
            user=self.user,
            request_id=self.workflow_execution_id,
            run_attributes=self._run_attributes,
        )
        self._finish_summary()
        if auth_required:
            self._release_recovery_interruption()
        else:
            self._release_recovery_terminal("SUCCEEDED")

    def _compute_current_history_index(self) -> int:
        """Return the history_index for states created in this execution run.

        Determined by the highest history_index of user messages in execution.history,
        which is updated by append_user_message_on_resume before the workflow restarts.
        """

        history = self.workflow_execution.history if self.workflow_execution else []
        if not history:
            return 0

        return max(
            (msg.history_index for msg in history if msg.role == ChatRole.USER.value and msg.history_index is not None),
            default=0,
        )

    def start_state(
        self,
        workflow_state_id: str,
        task: Any,
        preceding_state_ids: Optional[list[str]] = None,
        state_id: Optional[str] = None,
        iteration_number: Optional[int] = None,
    ) -> str:
        with self.workflow_execution_lock:
            started_at = datetime.now()
            state = WorkflowExecutionState(
                execution_id=self.workflow_execution_id,
                name=workflow_state_id,
                state_id=state_id or workflow_state_id,
                task=str(task),
                status=WorkflowExecutionStatusEnum.IN_PROGRESS,
                started_at=started_at,
                preceding_state_ids=preceding_state_ids,
                iteration_number=iteration_number,
                history_index=self._current_history_index,
            )
            self._ownership.save_state(state)

            # Stream state start event to client
            if self.thought_queue:
                state_event = WorkflowStateEvent(
                    id=state.id,
                    name=workflow_state_id,
                    task=str(task),
                    status=WorkflowExecutionStatusEnum.IN_PROGRESS.value,
                    event_type=WorkflowStateEventType.STATE_START,
                    started_at=started_at.isoformat(),
                )
                result = StreamedGenerationResult(workflow_state=state_event)
                self.thought_queue.send(result.model_dump_json())

            return state.id

    def abort_state(self, execution_state_id: str):
        state = WorkflowExecutionState.find_by_id(id_=execution_state_id)
        if state is None:
            logger.warning(
                f"Execution state {execution_state_id} not found when aborting — "
                "it may have been deleted by a concurrent operation."
            )
            return
        state.status = WorkflowExecutionStatusEnum.ABORTED
        state.save()

    def finish_state(
        self,
        execution_state_id: str,
        output: str,
        status: WorkflowExecutionStatusEnum,
        truncated: bool = False,
    ):
        with self.workflow_execution_lock:
            self._refresh_workflow_execution()
            if self.workflow_execution:
                if self.workflow_execution.overall_status != WorkflowExecutionStatusEnum.ABORTED:
                    calculated_tokens = self._calculate_tokens_usage(self.workflow_execution_id)
                    if calculated_tokens is not None:
                        self.workflow_execution.tokens_usage = calculated_tokens
                        self._ownership.write_row(self.workflow_execution, refresh=REFRESH_WAIT_FOR)
            else:
                logger.warning(
                    f"Workflow execution not found for execution_id: {self.workflow_execution_id}. "
                    "Skipping tokens_usage update."
                )

            state = WorkflowExecutionState.find_by_id(id_=execution_state_id)
            if state is None:
                logger.warning(
                    f"Execution state {execution_state_id} not found when finishing with status {status} — "
                    "it may have been deleted by a concurrent operation."
                )
                return
            if state.status == WorkflowExecutionStatusEnum.ABORTED and status != WorkflowExecutionStatusEnum.ABORTED:
                # An abort marked this in-flight state while the node was still finishing (abort reads and contract
                # checks are not atomic with this write); the abort wins, as it does for the execution row.
                logger.info(f"Execution state {execution_state_id} is ABORTED; keeping it instead of {status.value}")
                status = WorkflowExecutionStatusEnum.ABORTED
            state.output = output
            state.status = status
            state.truncated = truncated
            completed_at = datetime.now()
            state.completed_at = completed_at

            self._ownership.save_state(state)
            print_output = output or ""
            print_output = print_output if len(print_output) <= 100 else f"{print_output[0:50]}...{print_output[-50:]}"
            logger.debug(f"Successfuly saved state execution {execution_state_id} with output: {print_output}")

            # Stream state finish event to client
            if self.thought_queue:
                state_event = WorkflowStateEvent(
                    id=state.id,
                    name=state.name,
                    task=state.task,
                    output=output,  # Include the actual output/result
                    status=status.value,
                    event_type=WorkflowStateEventType.STATE_FINISH,
                    started_at=state.started_at.isoformat() if state.started_at else None,
                    completed_at=completed_at.isoformat(),
                    truncated=truncated,
                )
                result = StreamedGenerationResult(workflow_state=state_event)
                self.thought_queue.send(result.model_dump_json())

        # Outside the lock: on a slow Redis the write must not stall parallel branches of this execution.
        self._record_recovery_progress()

    def record_transition(
        self,
        from_state_id: Optional[str],
        to_state_id: Optional[str],
        workflow_context: dict,
    ) -> Optional[str]:
        """Record a workflow node transition with context snapshot.

        Persists a WorkflowExecutionTransition record and emits a streaming
        transition event when thought_queue is set. This method is non-raising:
        failures are logged but execution continues.

        Args:
            from_state_id: Source state ID that completed execution
            to_state_id: Target state ID to be executed next
            workflow_context: Serialized LangGraph state snapshot (JSON-safe dict)

        Returns:
            str: The new transition record ID on success, None if persistence fails
        """
        from codemie.core.workflow_models import WorkflowExecutionTransition

        try:
            with self.workflow_execution_lock:
                transition = WorkflowExecutionTransition(
                    execution_id=self.workflow_execution_id,
                    from_state_id=from_state_id,
                    to_state_id=to_state_id,
                    workflow_context=workflow_context,
                )
                transition.save()

                logger.debug(
                    f"Recorded workflow transition: {from_state_id} → {to_state_id} "
                    f"(execution_id={self.workflow_execution_id})"
                )

                return transition.id

        except Exception as e:
            # Non-raising: observability failures should never kill workflow execution
            logger.error(
                f"Failed to record workflow transition {from_state_id} → {to_state_id} "
                f"for execution_id={self.workflow_execution_id}: {e}",
                exc_info=True,
            )
            return None

    def _refresh_workflow_execution(self):
        self.workflow_execution = self.find_workflow_execution(self.workflow_execution_id)
        if self.workflow_execution:
            self._run_attributes = self.workflow_execution.attributes

    @staticmethod
    def find_workflow_execution(workflow_execution_id: str):
        try:
            execution = WorkflowExecution.get_by_execution_id(workflow_execution_id)
            return execution[0] if execution else None
        except Exception as e:
            logger.error(f"Failed to get workflow execution, execution_id: {workflow_execution_id}")
            raise e

    @staticmethod
    def _calculate_tokens_usage(workflow_execution_id: str):
        summary = request_summary_manager.get_summary(workflow_execution_id)
        return summary.tokens_usage if summary else None

    def _finish_summary(self) -> None:
        """Emit the execution's Headroom saving once, then drop the in-memory summary."""
        self._emit_headroom_metric()
        request_summary_manager.clear_summary(self.workflow_execution_id)

    def _emit_headroom_metric(self) -> None:
        """Emit headroom_compaction_usage from the request summary; the events are consumed so it never repeats."""
        try:
            summary = request_summary_manager.get_summary(self.workflow_execution_id)
            headroom = summary.tokens_usage.headroom if summary and summary.tokens_usage else None
            if headroom is None:
                return
            summary.headroom_events.clear()
            execution = self.workflow_execution
            HeadroomMonitoringService.send_compaction_metric(
                user=self.user,
                savings=headroom,
                conversation_id=getattr(execution, "conversation_id", None),
                assistant_id=None,
                project=get_current_project(fallback=self.workflow_config.project),
                request_id=self.workflow_execution_id,
            )
        except Exception as exc:
            logger.warning(f"Headroom metric skipped for workflow execution ({type(exc).__name__})")

    def _flush_llm_usage_metric(
        self, status: WorkflowExecutionStatusEnum, additional_attributes: Optional[dict] = None
    ):
        """Emit per-run LLM metrics from the in-memory summary even when the WorkflowExecution
        DB record is absent, then clear the summary to prevent a memory leak."""
        summary = request_summary_manager.get_summary(self.workflow_execution_id)
        if summary and summary.llm_runs:
            WorkflowMonitoringService.send_workflow_execution_metric(
                workflow_config=self.workflow_config,
                workflow_execution_config=None,
                user=self.user,
                request_id=self.workflow_execution_id,
                status=status,
                additional_attributes=additional_attributes,
                run_attributes=self._run_attributes,
            )
        self._finish_summary()

    def _update_assistant_response_in_history(self, assistant_response: str | None):
        """
        Update the assistant response in WorkflowExecution.history.

        This updates WorkflowExecution.history which is used for:
        1. Standalone workflow executions (not part of conversations)
        2. Direct retrieval of workflow execution results via API
        3. Backward compatibility with existing production usage

        For workflow chat conversations, the history is also stored in Conversation.history
        as a reference and materialized on retrieval from WorkflowExecutionState and
        WorkflowExecutionStateThought tables.

        This method finds the assistant message in the history (created during execution
        start) and updates it with the final output, thoughts, and token usage.

        Args:
            assistant_response: The final assistant response/output from workflow execution
        """
        from codemie.core.constants import ChatRole

        if not self.workflow_execution.history:
            logger.warning(f"No history found for workflow execution {self.workflow_execution_id}")
            return

        # Find the last assistant message in history
        assistant_message = None
        for message in reversed(self.workflow_execution.history):
            if message.role == ChatRole.ASSISTANT.value:
                assistant_message = message
                break

        if not assistant_message:
            logger.warning(f"No assistant message found in history for workflow execution {self.workflow_execution_id}")
            return

        # Update the assistant message with the final output
        assistant_message.message = assistant_response or ""

        # Get thoughts from workflow execution states
        thoughts = self._get_thoughts_from_states()
        assistant_message.thoughts = thoughts

        # Update tokens usage
        if self.workflow_execution.tokens_usage:
            assistant_message.input_tokens = self.workflow_execution.tokens_usage.input_tokens
            assistant_message.output_tokens = self.workflow_execution.tokens_usage.output_tokens
            assistant_message.cache_read_input_tokens = self.workflow_execution.tokens_usage.cached_tokens
            assistant_message.cache_creation_input_tokens = self.workflow_execution.tokens_usage.cache_creation_tokens
            assistant_message.money_spent = self.workflow_execution.tokens_usage.money_spent

        # Update response time
        if assistant_message.date:
            response_time = (datetime.now() - assistant_message.date).total_seconds()
            assistant_message.response_time = response_time

        logger.debug(
            f"Updated assistant response in history for execution {self.workflow_execution_id}, "
            f"thoughts count: {len(thoughts)}"
        )

    def _interrupt_predecessor_state(
        self, interrupted_state_id: str, checkpoint_state: Optional[dict] = None
    ) -> Optional[str]:
        """Handles the state that precedes the interrupted state.

        A predecessor that already SUCCEEDED also gets a pending transition row recorded
        so the transition viewer can resolve the edge without returning 404,
        in addition to being marked INTERRUPTED like a predecessor still IN_PROGRESS when
        the interrupt lands.

        Returns the predecessor execution-state id on success, or None when no matching
        predecessor exists or the state query failed (logged). Persist failures on the
        IN_PROGRESS path are re-raised so callers can distinguish "not found" from "found
        but save failed"; `record_transition` on the SUCCEEDED path is non-raising by its
        own contract.
        """
        predecessor_ids = {s.id for s in self.workflow_config.states if interrupted_state_id in s.next.leads_to()}
        try:
            states = WorkflowExecutionState.get_all_by_fields(
                fields={EXECUTION_ID_KEYWORD: self.workflow_execution_id}, order_by="update_date", order_desc=True
            )
        except Exception as exc:
            logger.error(
                f"Failed to query states to interrupt predecessor for execution {self.workflow_execution_id}: {exc}"
            )
            return None

        for state in states:
            if state.state_id not in predecessor_ids:
                continue

            if state.status == WorkflowExecutionStatusEnum.SUCCEEDED:
                self.record_transition(
                    from_state_id=state.id,
                    to_state_id=None,
                    workflow_context=checkpoint_state or {},
                )

            if state.state_id in predecessor_ids and state.status in (
                WorkflowExecutionStatusEnum.SUCCEEDED,
                WorkflowExecutionStatusEnum.IN_PROGRESS,
            ):
                try:
                    state.status = WorkflowExecutionStatusEnum.INTERRUPTED
                    self._ownership.save_state(state)
                except Exception as exc:
                    logger.error(
                        f"Failed to mark predecessor state as INTERRUPTED for execution "
                        f"{self.workflow_execution_id}: {exc}"
                    )
                    raise
                return state.id
        return None

    def _send_interrupted_event(self, interrupted_state_id: str, execution_state_id: Optional[str] = None) -> None:
        """Stream a STATE_INTERRUPTED event to the client with last=True to signal end-of-stream."""
        if not self.thought_queue:
            return

        predecessor_output = None
        if execution_state_id:
            try:
                predecessor_state = WorkflowExecutionState.get_by_id(id_=execution_state_id)
                if predecessor_state:
                    predecessor_output = predecessor_state.output
            except Exception as e:
                logger.warning(
                    f"Failed to fetch predecessor state output for execution_state_id {execution_state_id}: {e}"
                )

        state_config = next((s for s in self.workflow_config.states if s.id == interrupted_state_id), None)
        state_event = WorkflowStateEvent(
            id=execution_state_id,
            name=interrupted_state_id,
            task=state_config.task if state_config else None,
            status=WorkflowExecutionStatusEnum.INTERRUPTED.value,
            event_type=WorkflowStateEventType.STATE_INTERRUPTED,
        )
        self.thought_queue.send(
            StreamedGenerationResult(
                last=True,
                workflow_state=state_event,
                generated=predecessor_output,
            ).model_dump_json()
        )

    def _get_thoughts_from_states(self):
        """
        Retrieve thoughts from all workflow execution states.

        Returns:
            List of thought dictionaries with workflow state information
        """
        from codemie.core.workflow_models import WorkflowExecutionStateThought

        thoughts = []
        try:
            # Get all states for this execution
            states = WorkflowExecutionState.get_all_by_fields(fields={EXECUTION_ID_KEYWORD: self.workflow_execution_id})

            # Get thoughts for each state
            state_ids = [state.id for state in states]
            if state_ids:
                state_thoughts = WorkflowExecutionStateThought.get_root(
                    state_ids=state_ids, include_children_field=True
                )

                # Convert to thought dictionaries
                for thought in state_thoughts:
                    thoughts.append(
                        {
                            "id": thought.id,
                            "message": thought.content,
                            "author_name": thought.author_name,
                            "author_type": thought.author_type,
                            "in_progress": False,
                        }
                    )

        except Exception as e:
            logger.error(
                f"Failed to retrieve thoughts for workflow execution {self.workflow_execution_id}: {e}",
                exc_info=True,
            )

        return thoughts
