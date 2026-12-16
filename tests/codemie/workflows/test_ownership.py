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

"""Guarded writers: the ownership carrier and the writers that hold it (EPMCDME-16779)."""

from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import InterruptedException, OwnershipLostError, TaskException
from codemie.core.workflow_models import (
    WorkflowConfig,
    WorkflowExecution,
    WorkflowExecutionState,
    WorkflowExecutionStatusEnum,
    WorkflowState,
)
from codemie.core.workflow_models.workflow_models import WorkflowNextState
from codemie.service.workflow_execution.workflow_execution_service import WorkflowExecutionService
from codemie.workflows.checkpoint_saver import CheckpointSaver
from codemie.workflows.nodes.base_node import BaseNode
from codemie.workflows.ownership import Ownership, find_refusal
from codemie.workflows.workflow import WorkflowExecutor

REFUSAL = OwnershipLostError("exec-1", 1)


# --- Task 1: the facts the design relies on ----------------------------------------------------


def test_manual_resume_claim_without_service_is_unmanaged_without_generation():
    from codemie.enterprise.workflow_recovery_service import hooks

    with patch.object(hooks, "get_workflow_recovery_service", return_value=None):
        assert hooks.manual_resume_claim("exec-1") == hooks.ClaimOutcome(hooks.UNMANAGED, None)


def test_agent_path_wraps_a_refusal_in_task_exception_with_original_exc():
    wrapped = TaskException("boom", original_exc=REFUSAL)
    assert wrapped.original_exc is REFUSAL
    assert find_refusal(wrapped) is REFUSAL


# --- Task 2: the carrier -----------------------------------------------------------------------


def test_held_ownership_writes_row_through_update_guarded():
    execution = MagicMock()
    Ownership(held=3).write_row(execution, refresh=True)
    execution.update_guarded.assert_called_once_with(expected_generation=3, root_execution_id=None, refresh=True)
    execution.update.assert_not_called()


def test_no_ownership_writes_the_plain_row():
    execution = MagicMock()
    Ownership.none().write_row(execution, refresh=True)
    execution.update.assert_called_once_with(refresh=True)
    execution.update_guarded.assert_not_called()


def test_stopped_ownership_writes_nothing():
    execution, state = MagicMock(), MagicMock(id=None)
    ownership = Ownership(held=3, root_execution_id="root")
    ownership.mark_stopped()
    ownership.write_row(execution)
    ownership.write_checkpoints(execution)
    with pytest.raises(OwnershipLostError):
        ownership.save_state(state)  # a step row starts or ends node work: a stopped run is refused, not faked
    assert execution.method_calls == []
    assert state.method_calls == []


def test_refused_write_sets_the_stop_flag_and_reraises():
    execution = MagicMock()
    execution.update_guarded.side_effect = REFUSAL
    ownership = Ownership(held=1)
    with pytest.raises(OwnershipLostError):
        ownership.write_row(execution)
    assert ownership.stopped


def test_checkpoints_use_the_guarded_writer_only_when_held():
    execution = MagicMock()
    Ownership(held=2).write_checkpoints(execution)
    execution.write_checkpoints_guarded.assert_called_once_with(expected_generation=2, root_execution_id=None)
    Ownership.none().write_checkpoints(execution)
    execution.write_checkpoints.assert_called_once_with()


def test_state_rows_use_the_guarded_save_with_the_root_id():
    state = MagicMock()
    Ownership(held=4, root_execution_id="root").save_state(state)
    state.save_guarded.assert_called_once_with(root_execution_id="root", expected_generation=4)
    Ownership.none().save_state(state)
    state.save.assert_called_once_with()


def test_two_parallel_nodes_write_nothing_after_the_first_refusal():
    import threading

    refused_once = threading.Event()
    writes = []

    def guarded_save(**kwargs):
        if not refused_once.is_set():
            refused_once.set()
            raise REFUSAL
        writes.append(kwargs)

    ownership = Ownership(held=1, root_execution_id="root")
    first, second = MagicMock(id=None), MagicMock(id=None)
    first.save_guarded.side_effect = guarded_save
    second.save_guarded.side_effect = guarded_save
    with pytest.raises(OwnershipLostError):
        ownership.save_state(first)  # node A is refused and stops the run
    refusals = []

    def save_second():
        try:
            ownership.save_state(second)
        except OwnershipLostError as refusal:
            refusals.append(refusal)

    workers = [threading.Thread(target=save_second) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    execution = MagicMock()
    ownership.write_row(execution)
    ownership.write_checkpoints(execution)
    assert writes == []
    assert len(refusals) == 2
    assert second.save_guarded.call_count == 0
    assert execution.method_calls == []
    assert ownership.stopped


def test_find_refusal_follows_cause_context_and_original_exc():
    by_cause = RuntimeError("outer")
    by_cause.__cause__ = REFUSAL
    by_context = RuntimeError("outer")
    by_context.__context__ = REFUSAL
    assert find_refusal(REFUSAL) is REFUSAL
    assert find_refusal(by_cause) is REFUSAL
    assert find_refusal(by_context) is REFUSAL
    assert find_refusal(TaskException("x", original_exc=REFUSAL)) is REFUSAL
    assert find_refusal(RuntimeError("plain")) is None


# --- Task 4: the service writes through ownership ----------------------------------------------


@pytest.fixture
def workflow_config():
    return WorkflowConfig(
        id="wf-1",
        name="wf",
        description="d",
        states=[WorkflowState(id="a", assistant_id="asst", task="", next=WorkflowNextState(state_id="end"))],
    )


def make_service(workflow_config, ownership=None):
    with (
        patch("codemie.service.workflow_execution.workflow_execution_service.WorkflowExecution.get_by_execution_id"),
        patch("codemie.service.workflow_execution.workflow_execution_service.request_summary_manager"),
    ):
        service = WorkflowExecutionService(workflow_config, "exec-1", MagicMock(), ownership=ownership)
    execution = MagicMock()
    execution.overall_status = WorkflowExecutionStatusEnum.IN_PROGRESS
    service.workflow_execution = execution
    return service, execution


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("fail", ("Error", "failed")),
        ("interrupt", ("",)),
        ("mark_authentication_required", ("auth",)),
        ("finish", ()),
    ],
)
def test_service_row_writes_are_guarded_with_the_held_generation(workflow_config, method, args):
    service, execution = make_service(workflow_config, Ownership(held=5, root_execution_id="exec-1"))
    with (
        patch.object(service, "_refresh_workflow_execution"),
        patch.object(service, "_calculate_tokens_usage", return_value=None),
        patch.object(service, "_update_assistant_response_in_history"),
        patch.object(service, "_cleanup_inflight_states"),
        patch.object(service, "_send_interrupted_event"),
        patch("codemie.service.workflow_execution.workflow_execution_service.WorkflowMonitoringService"),
        patch("codemie.service.workflow_execution.workflow_execution_service.recovery_hooks"),
    ):
        getattr(service, method)(*args)
    assert execution.update_guarded.call_args.kwargs["expected_generation"] == 5
    execution.update.assert_not_called()


def test_service_abort_stays_unguarded(workflow_config):
    service, execution = make_service(workflow_config, Ownership(held=5, root_execution_id="exec-1"))
    with (
        patch.object(service, "_refresh_workflow_execution"),
        patch.object(service, "_calculate_tokens_usage", return_value=None),
        patch.object(service, "_cleanup_inflight_states"),
        patch.object(service, "_abort_active_sub_execution"),
        patch("codemie.service.workflow_execution.workflow_execution_service.WorkflowMonitoringService"),
        patch("codemie.service.workflow_execution.workflow_execution_service.recovery_hooks"),
    ):
        service.abort()
    execution.update.assert_called_once()
    execution.update_guarded.assert_not_called()


def test_service_without_ownership_behaves_as_before(workflow_config):
    service, execution = make_service(workflow_config)
    with (
        patch.object(service, "_refresh_workflow_execution"),
        patch.object(service, "_calculate_tokens_usage", return_value=None),
        patch.object(service, "_update_assistant_response_in_history"),
        patch("codemie.service.workflow_execution.workflow_execution_service.WorkflowMonitoringService"),
        patch("codemie.service.workflow_execution.workflow_execution_service.recovery_hooks"),
    ):
        service.finish()
    execution.update.assert_called_once()


def test_service_state_rows_are_guarded_and_abort_state_is_not(workflow_config):
    service, _ = make_service(workflow_config, Ownership(held=5, root_execution_id="exec-1"))
    with (
        patch.object(WorkflowExecutionState, "save_guarded") as guarded,
        patch.object(WorkflowExecutionState, "save") as plain,
    ):
        service.start_state(workflow_state_id="a", task="t")
        assert guarded.call_args.kwargs == {"root_execution_id": "exec-1", "expected_generation": 5}
        plain.assert_not_called()
        state = WorkflowExecutionState(execution_id="exec-1", name="a", state_id="a", task="t")
        with patch.object(WorkflowExecutionState, "find_by_id", return_value=state):
            service.abort_state("state-1")
        plain.assert_called_once()
        guarded.assert_called_once()


def test_cleanup_of_inflight_states_reraises_a_refusal(workflow_config):
    service, _ = make_service(workflow_config, Ownership(held=5, root_execution_id="exec-1"))
    state = MagicMock(status=WorkflowExecutionStatusEnum.IN_PROGRESS)
    state.save_guarded.side_effect = REFUSAL
    with patch.object(WorkflowExecutionState, "get_all_by_fields", return_value=[state]):
        with pytest.raises(OwnershipLostError):
            service._cleanup_inflight_states()
        # An abort writes plain rows: a stale generation does not stop it.
        state.save_guarded.reset_mock()
        state.status = WorkflowExecutionStatusEnum.IN_PROGRESS
        service._cleanup_inflight_states(WorkflowExecutionStatusEnum.ABORTED)
    state.save.assert_called_once()


# --- Task 5: the checkpoint saver ---------------------------------------------------------------


def test_checkpoint_put_writes_guarded_with_ownership_and_plain_without():
    execution = MagicMock()
    for saver, guarded in ((CheckpointSaver(ownership=Ownership(held=2)), True), (CheckpointSaver(), False)):
        execution.reset_mock()
        with patch.object(CheckpointSaver, "_find_workflow_execution", return_value=execution):
            saver.put({"configurable": {"thread_id": "t"}}, {"ts": "1"}, {})
        assert execution.write_checkpoints_guarded.called is guarded
        assert execution.write_checkpoints.called is not guarded


def test_checkpoint_put_after_stop_writes_nothing():
    ownership = Ownership(held=2)
    ownership.mark_stopped()
    execution = MagicMock()
    with patch.object(CheckpointSaver, "_find_workflow_execution", return_value=execution):
        CheckpointSaver(ownership=ownership).put({"configurable": {"thread_id": "t"}}, {"ts": "1"}, {})
    execution.write_checkpoints_guarded.assert_not_called()
    execution.write_checkpoints.assert_not_called()


# --- Task 6: BaseNode re-raises a refusal first -------------------------------------------------


@pytest.mark.parametrize("wrap", [False, True])
def test_node_reraises_a_refusal_before_any_failure_bookkeeping(wrap):
    node = MagicMock(spec=BaseNode)
    service = MagicMock()
    service.ownership = Ownership(held=1)
    node.workflow_execution_service = service
    exc = TaskException("agent", original_exc=REFUSAL) if wrap else REFUSAL
    with pytest.raises(OwnershipLostError):
        BaseNode._handle_execution_exception(node, exc, "state-1")
    service.finish_state.assert_not_called()
    service.fail.assert_not_called()
    node._direct_state_update.assert_not_called()
    node.handle_execution_failure.assert_not_called()
    assert service.ownership.stopped


def test_node_direct_state_update_goes_through_ownership():
    node = MagicMock(spec=BaseNode)
    service = MagicMock()
    node.workflow_execution_service = service
    node.thought_queue = None
    state = MagicMock(status=WorkflowExecutionStatusEnum.IN_PROGRESS)
    with patch.object(WorkflowExecutionState, "get_by_id", return_value=state):
        BaseNode._direct_state_update(node, "state-1")
    service.ownership.save_state.assert_called_once_with(state)
    state.save.assert_not_called()


# --- Task 7: the executor holds the generation and stops ----------------------------------------

PATCHED = ("get_observability_provider", "VirtualAssistantService", "publish_origin", "propagated_span", "reset_origin")


def stream_executor(run_error=None, *, delete_on_completion=True):
    ex = MagicMock(spec=WorkflowExecutor)
    ex.execution_id = "exec-1"
    # No user: a mock user would be left in the logging ContextVars and leak into later tests' metrics.
    ex.user = None
    ex.delete_on_completion = delete_on_completion
    ex._otel_context = None
    ex.workflow_config = MagicMock()
    ex.thought_queue = MagicMock()
    ex._ownership = Ownership(held=1, root_execution_id="exec-1")
    ex._start_thought_consumer_if_enabled.return_value = "consumer"
    ex._run_workflow_execution.side_effect = run_error
    ex.workflow_execution_service = MagicMock()
    ex._stop_after_refusal = lambda refusal: WorkflowExecutor._stop_after_refusal(ex, refusal)
    ex._finish_unless_refused = lambda: WorkflowExecutor._finish_unless_refused(ex)
    ex._execute_span_attributes = lambda: {}
    ex._run_stream_body = lambda *args: WorkflowExecutor._run_stream_body(ex, *args)
    ex._finalize_stream = lambda *args: WorkflowExecutor._finalize_stream(ex, *args)
    return ex


def run_stream(ex):
    from contextlib import ExitStack

    with ExitStack() as stack:
        mocks = {name: stack.enter_context(patch(f"codemie.workflows.workflow.{name}")) for name in PATCHED}
        stack.enter_context(patch("codemie.workflows.workflow.request_summary_manager"))
        WorkflowExecutor._execute_workflow_stream(ex)
    return mocks


def assert_stopped_without_writes(ex, mocks):
    ex._handle_task_exception.assert_not_called()
    ex._handle_interrupt.assert_not_called()
    ex.workflow_execution_service.fail.assert_not_called()
    ex.workflow_execution_service.start_state.assert_not_called()
    ex.workflow_execution_service.finish.assert_not_called()
    ex._auto_delete_execution.assert_not_called()
    mocks["get_observability_provider"].return_value.clear_workflow_trace_context.assert_not_called()
    mocks["VirtualAssistantService"].delete_by_execution_id.assert_not_called()
    ex.thought_queue.close.assert_called_once()
    ex._drain_thought_consumer.assert_called_once_with("consumer")
    assert ex._ownership.stopped


@pytest.mark.parametrize("wrap", [False, True])
def test_a_refusal_in_a_node_or_the_service_stops_the_run(wrap):
    error = TaskException("agent", original_exc=REFUSAL) if wrap else REFUSAL
    ex = stream_executor(error)
    assert_stopped_without_writes(ex, run_stream(ex))


def test_a_refusal_while_handling_an_interrupt_stops_the_run():
    ex = stream_executor(InterruptedException("m", "state"))
    ex._handle_interrupt.side_effect = REFUSAL
    assert_stopped_without_writes_after_interrupt(ex, run_stream(ex))


def assert_stopped_without_writes_after_interrupt(ex, mocks):
    ex._handle_interrupt.assert_called_once()
    ex._handle_task_exception.assert_not_called()
    ex._auto_delete_execution.assert_not_called()
    mocks["VirtualAssistantService"].delete_by_execution_id.assert_not_called()
    assert ex._ownership.stopped


def test_a_refused_final_status_write_stops_the_run():
    ex = stream_executor()
    ex.workflow_execution_service.finish.side_effect = REFUSAL
    mocks = run_stream(ex)
    ex._auto_delete_execution.assert_not_called()
    mocks["VirtualAssistantService"].delete_by_execution_id.assert_not_called()
    assert ex._ownership.stopped


def test_an_owned_run_behaves_as_before():
    ex = stream_executor()
    mocks = run_stream(ex)
    ex.workflow_execution_service.finish.assert_called_once()
    ex._auto_delete_execution.assert_called_once()
    mocks["VirtualAssistantService"].delete_by_execution_id.assert_called_once_with("exec-1")
    assert not ex._ownership.stopped


def test_other_failures_still_go_through_the_task_exception_handler():
    ex = stream_executor(RuntimeError("boom"))
    run_stream(ex)
    ex._handle_task_exception.assert_called_once()
    ex._auto_delete_execution.assert_called_once()


def acquire(row, parent_row=None, execution_id="exec-1", inherited=None):
    ex = MagicMock(spec=WorkflowExecutor)
    ex.execution_id = execution_id
    ex.workflow_execution_config = row
    ex._ownership = Ownership.none()
    with (
        patch("codemie.workflows.workflow.WorkflowService") as service,
        patch("codemie.workflows.workflow.workflow_recovery_hooks") as hooks,
    ):
        service.find_workflow_execution_by_id.return_value = parent_row
        hooks.find_root_id.return_value = parent_row.execution_id if parent_row else execution_id
        WorkflowExecutor._acquire_ownership(ex, inherited)
    return ex._ownership


def test_root_run_holds_the_generation_of_its_own_row():
    row = MagicMock(recovery_generation=4, parent_execution_id=None)
    ownership = acquire(row)
    assert (ownership.held, ownership.root_execution_id, ownership.managed) == (4, "exec-1", True)


def test_resumed_root_holds_the_generation_it_claimed_not_the_one_the_row_has_now():
    """A late start: another pod took the execution over while this run waited for a thread (row 5, claimed 4)."""
    row = MagicMock(recovery_generation=5, parent_execution_id=None)

    ownership = acquire(row, inherited=Ownership(held=4, root_execution_id="exec-1"))

    assert (ownership.held, ownership.root_execution_id, ownership.managed) == (4, "exec-1", True)


def test_late_resumed_run_writes_its_progress_under_the_claimed_generation():
    """The write carries 4 while the row holds 5, so the guarded write is refused for the late run."""
    import threading

    from codemie.core.workflow_models.workflow_execution import WorkflowExecutionStatusEnum
    from codemie.service.workflow_execution.workflow_execution_service import WorkflowExecutionService

    row = MagicMock(spec=WorkflowExecution, recovery_generation=5, parent_execution_id=None)
    row.overall_status = WorkflowExecutionStatusEnum.INTERRUPTED
    row.update_guarded.side_effect = OwnershipLostError("exec-1", 4)
    ownership = acquire(row, inherited=Ownership(held=4, root_execution_id="exec-1"))
    service = WorkflowExecutionService.__new__(WorkflowExecutionService)
    service._ownership = ownership
    service.workflow_execution_id = "exec-1"
    service.workflow_execution_lock = threading.RLock()
    service.workflow_execution = row
    service._refresh_workflow_execution = MagicMock()

    with pytest.raises(OwnershipLostError):
        service.start_progress()

    assert row.update_guarded.call_args.kwargs["expected_generation"] == 4


def test_child_run_holds_the_generation_of_its_root_row():
    child = MagicMock(recovery_generation=None, parent_execution_id="root-1")
    root = MagicMock(recovery_generation=7, execution_id="root-1")
    ownership = acquire(child, parent_row=root, execution_id="child-1")
    assert (ownership.held, ownership.root_execution_id) == (7, "root-1")


def test_child_holds_the_generation_of_its_parent_not_the_one_the_root_row_has_now():
    """Parent held 4, another pod moved the root row to 5 before the child started: the child's writes carry 4."""
    child = MagicMock(recovery_generation=None, parent_execution_id="root-1")
    root = MagicMock(recovery_generation=5, execution_id="root-1")
    ownership = acquire(
        child, parent_row=root, execution_id="child-1", inherited=Ownership(held=4, root_execution_id="root-1")
    )
    assert (ownership.held, ownership.root_execution_id) == (4, "root-1")

    row = MagicMock(spec=WorkflowExecution)
    row.update_guarded.side_effect = OwnershipLostError("root-1", 4)
    with pytest.raises(OwnershipLostError):
        ownership.write_row(row)
    assert row.update_guarded.call_args.kwargs["expected_generation"] == 4


def test_unmanaged_row_holds_a_null_generation():
    ownership = acquire(MagicMock(recovery_generation=None, parent_execution_id=None))
    assert ownership.held is None


def test_resume_marks_progress_through_ownership():
    import threading

    from codemie.core.workflow_models.workflow_execution import WorkflowExecutionStatusEnum
    from codemie.service.workflow_execution.workflow_execution_service import WorkflowExecutionService

    row = MagicMock(spec=WorkflowExecution)
    row.overall_status = WorkflowExecutionStatusEnum.INTERRUPTED
    service = WorkflowExecutionService.__new__(WorkflowExecutionService)
    service._ownership = Ownership(held=2)
    service.workflow_execution_id = "exec-1"
    service.workflow_execution_lock = threading.RLock()
    service.workflow_execution = row
    service._refresh_workflow_execution = MagicMock()

    assert service.start_progress() == WorkflowExecutionStatusEnum.INTERRUPTED
    row.update_guarded.assert_called_once_with(expected_generation=2, root_execution_id=None, refresh=True)
    row.update.assert_not_called()


# --- Review a2530794: a parallel branch stopped the run, an independent error is not a failure ---


def stopped_ownership():
    ownership = Ownership(held=1, root_execution_id="exec-1")
    ownership.mark_stopped()
    return ownership


def test_executor_skips_failure_handling_for_an_independent_error_after_the_stop():
    ex = stream_executor(ValueError("independent"))
    ex._ownership = stopped_ownership()
    assert_stopped_without_writes(ex, run_stream(ex))


def test_node_raises_a_refusal_for_an_independent_error_after_the_stop():
    node = MagicMock(spec=BaseNode)
    service = MagicMock()
    service.ownership = stopped_ownership()
    node.workflow_execution_service = service
    callback = MagicMock()
    node.callbacks = [callback]
    with pytest.raises(OwnershipLostError):
        BaseNode._handle_execution_exception(node, ValueError("independent"), "state-1")
    service.finish_state.assert_not_called()
    service.fail.assert_not_called()
    node._direct_state_update.assert_not_called()
    node.handle_execution_failure.assert_not_called()
    callback.on_node_fail.assert_not_called()


def test_service_fail_does_nothing_after_the_stop(workflow_config):
    service, execution = make_service(workflow_config, stopped_ownership())
    module = "codemie.service.workflow_execution.workflow_execution_service"
    with (
        patch.object(service, "_refresh_workflow_execution") as refresh,
        patch.object(service, "_cleanup_inflight_states") as cleanup,
        patch(f"{module}.WorkflowMonitoringService") as monitoring,
        patch(f"{module}.request_summary_manager") as summary,
        patch(f"{module}.recovery_hooks") as hooks,
    ):
        service.fail("ValueError", "independent")
    refresh.assert_not_called()
    cleanup.assert_not_called()
    execution.update_guarded.assert_not_called()
    monitoring.send_workflow_execution_metric.assert_not_called()
    summary.clear_summary.assert_not_called()
    hooks.safe_release_terminal.assert_not_called()


def test_service_interrupt_does_nothing_after_the_stop(workflow_config):
    service, execution = make_service(workflow_config, stopped_ownership())
    with (
        patch.object(service, "_refresh_workflow_execution") as refresh,
        patch.object(service, "_send_interrupted_event") as event,
        patch.object(service, "_release_recovery_interruption") as release,
        patch.object(service, "_release_recovery_if_aborted_elsewhere") as release_aborted,
    ):
        service.interrupt("", None)
    refresh.assert_not_called()
    execution.update_guarded.assert_not_called()
    event.assert_not_called()
    release.assert_not_called()
    release_aborted.assert_not_called()


# --- Review 1cb91511: a stopped run starts no new node work -----------------------------------------


def test_stopped_save_state_raises_a_refusal_for_the_root():
    with pytest.raises(OwnershipLostError) as raised:
        stopped_ownership().save_state(MagicMock(id=None))
    assert (raised.value.execution_id, raised.value.expected_generation) == ("exec-1", 1)


def test_stopped_start_state_raises_and_streams_nothing(workflow_config):
    service, _ = make_service(workflow_config, stopped_ownership())
    service.thought_queue = MagicMock()
    with (
        patch.object(WorkflowExecutionState, "save_guarded") as guarded,
        patch.object(WorkflowExecutionState, "save") as plain,
    ):
        with pytest.raises(OwnershipLostError):
            service.start_state(workflow_state_id="a", task="t")
    guarded.assert_not_called()
    plain.assert_not_called()
    service.thought_queue.send.assert_not_called()


def test_stopped_node_never_calls_execute():
    node = MagicMock(spec=BaseNode)
    node._is_execution_aborted.return_value = False
    node.callbacks = []
    node.workflow_execution_service = MagicMock(ownership=stopped_ownership())
    with pytest.raises(OwnershipLostError):
        BaseNode._run_success_path(node, {}, {}, "state-1", "task", "a")
    node.execute.assert_not_called()
    node.workflow_execution_service.finish_state.assert_not_called()


# --- Review 963e160d: the carrier passes its root to row and checkpoint writes ------------------------


def test_child_row_and_checkpoint_writes_carry_the_root_execution_id():
    execution = MagicMock()
    ownership = Ownership(held=7, root_execution_id="root-1")
    ownership.write_row(execution, refresh=True)
    ownership.write_checkpoints(execution)
    execution.update_guarded.assert_called_once_with(expected_generation=7, root_execution_id="root-1", refresh=True)
    execution.write_checkpoints_guarded.assert_called_once_with(expected_generation=7, root_execution_id="root-1")
