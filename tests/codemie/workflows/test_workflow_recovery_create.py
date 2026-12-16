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

"""Recovery record creation at the start of a root workflow execution."""

import contextlib
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import text

from codemie.core.exceptions import OwnershipLostError
from codemie.core.workflow_models import WorkflowExecution, WorkflowExecutionStatusEnum
from codemie.enterprise.workflow_recovery_service import hooks as real_hooks
from codemie.workflows.ownership import Ownership
from codemie.workflows.workflow import RecoveryRecordExistsError, WorkflowExecutor
from tests.codemie.workflows.test_checkpoint_postgres_concurrency import pg_engine  # noqa: F401

SET_GENERATION = "codemie.workflows.workflow.WorkflowExecution.set_recovery_generation"
FLAG = "codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled"


@contextlib.contextmanager
def _hooks(active=True):
    """Patch the Redis calls on the real hooks module; its constants stay real."""
    with (
        patch.object(real_hooks, "create_record") as create_record,
        patch.object(real_hooks, "is_active", return_value=active),
    ):
        yield create_record


def _executor(manage_recovery=True, resume=False, execution_id="exec-1", parent=None, user_input=""):
    ex = MagicMock(spec=WorkflowExecutor)
    ex.user_input = user_input
    ex.file_names = None
    ex.request_headers = None
    ex.resume_execution = resume
    ex.execution_id = execution_id
    ex.manage_recovery = manage_recovery
    ex.workflow_config = MagicMock()
    ex.workflow_execution_service = MagicMock()
    ex.user = MagicMock()
    ex._ownership = Ownership.none()
    execution = MagicMock()
    execution.parent_execution_id = parent
    ex._workflow_execution = execution
    ex._create_recovery_record_if_managed = lambda *_: WorkflowExecutor._create_recovery_record_if_managed(ex)
    return ex, execution


def _start(ex, execution):
    with patch("codemie.workflows.workflow.WorkflowService") as ws:
        ws.find_workflow_execution_by_id.return_value = execution
        return WorkflowExecutor.on_workflow_start(ex)


@pytest.mark.parametrize("outcome", ["created", "unmanaged"])
def test_root_normal_start_creates_record_and_runs(outcome):
    ex, execution = _executor()
    with _hooks() as create_record, patch(SET_GENERATION):
        create_record.return_value = outcome
        inputs = _start(ex, execution)
    create_record.assert_called_once_with("exec-1")
    assert inputs is not None


def test_existing_record_stops_the_run():
    ex, execution = _executor()
    with _hooks() as create_record:
        create_record.return_value = real_hooks.EXISTS
        with pytest.raises(RecoveryRecordExistsError):
            _start(ex, execution)


def test_generation_is_read_after_the_record_is_created():
    """The held generation comes from a row read after create_record, not from the one read before it."""
    ex, execution = _executor()
    ex._acquire_ownership = lambda *_: WorkflowExecutor._acquire_ownership(ex)
    before, after = MagicMock(parent_execution_id=None), MagicMock(parent_execution_id=None)
    before.recovery_generation, after.recovery_generation = 3, 4
    with (
        _hooks() as create_record,
        patch(SET_GENERATION),
        patch("codemie.workflows.workflow.WorkflowService") as ws,
    ):
        ws.find_workflow_execution_by_id.side_effect = [before, after]
        create_record.return_value = "created"
        WorkflowExecutor.on_workflow_start(ex)
    assert ex._ownership.held == 4
    assert ws.find_workflow_execution_by_id.call_count == 2


def test_created_record_marks_the_row_with_generation_1_before_the_ownership_read():
    """D19: "created" writes generation 1 on the root row; the row read for ownership comes after the write."""
    ex, execution = _executor()
    execution.id = "row-1"
    ex._acquire_ownership = lambda *_: WorkflowExecutor._acquire_ownership(ex)
    order = MagicMock()
    after = MagicMock(parent_execution_id=None, recovery_generation=1)
    with (
        _hooks() as create_record,
        patch(SET_GENERATION) as set_generation,
        patch("codemie.workflows.workflow.WorkflowService") as ws,
    ):
        ws.find_workflow_execution_by_id.side_effect = [execution, after]
        order.attach_mock(create_record, "create_record")
        order.attach_mock(set_generation, "set_generation")
        order.attach_mock(ws.find_workflow_execution_by_id, "read_row")
        create_record.return_value = real_hooks.CREATED
        WorkflowExecutor.on_workflow_start(ex)
    set_generation.assert_called_once_with("row-1", None, 1)
    assert [c[0] for c in order.mock_calls] == ["read_row", "create_record", "set_generation", "read_row"]
    assert ex._ownership.held == 1


@pytest.mark.parametrize("outcome", [real_hooks.UNMANAGED, real_hooks.EXISTS])
def test_record_not_created_writes_no_generation(outcome):
    ex, execution = _executor()
    with _hooks() as create_record, patch(SET_GENERATION) as set_generation:
        create_record.return_value = outcome
        with contextlib.suppress(RecoveryRecordExistsError):
            _start(ex, execution)
    set_generation.assert_not_called()


@pytest.mark.parametrize(
    "kwargs",
    [{"manage_recovery": False}, {"resume": True}, {"parent": "root-1"}],
    ids=["flag-off", "resume", "child"],
)
def test_unmanaged_resume_or_child_writes_no_generation(kwargs):
    ex, execution = _executor(**kwargs)
    with _hooks() as create_record, patch(SET_GENERATION) as set_generation:
        create_record.return_value = real_hooks.CREATED
        _start(ex, execution)
    set_generation.assert_not_called()


def test_redis_off_writes_no_generation():
    ex, execution = _executor()
    with _hooks(active=False), patch(SET_GENERATION) as set_generation:
        _start(ex, execution)
    set_generation.assert_not_called()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"manage_recovery": False},
        {"resume": True},
        {"parent": "root-1"},
    ],
    ids=["flag-off", "resume", "child"],
)
def test_no_record_for_unmanaged_resume_or_child(kwargs):
    ex, execution = _executor(**kwargs)
    with _hooks() as create_record:
        _start(ex, execution)
    create_record.assert_not_called()


def test_aborted_row_gets_no_record():
    """The abort ran before the background start: a record made now would never be released."""
    ex, execution = _executor()
    execution.overall_status = WorkflowExecutionStatusEnum.ABORTED
    with _hooks() as create_record:
        _start(ex, execution)
    create_record.assert_not_called()


@pytest.mark.parametrize("active", [True, False])
def test_missing_row_gets_no_record_and_no_error(active):
    ex, _ = _executor()
    with _hooks(active=active) as create_record:
        _start(ex, None)  # the row was deleted between the router's create and the start
    create_record.assert_not_called()


def test_recovery_off_reads_no_row_field():
    ex, execution = _executor()
    type(execution).parent_execution_id = property(lambda _self: pytest.fail("row read with recovery off"))
    with _hooks(active=False) as create_record:
        _start(ex, execution)
    create_record.assert_not_called()


def test_executor_without_execution_id_never_creates_record():
    ex, execution = _executor(execution_id=None)
    with _hooks() as create_record, patch("codemie.workflows.workflow.WorkflowService") as ws:
        ws.create_workflow_execution.return_value = execution
        WorkflowExecutor.on_workflow_start(ex)
    create_record.assert_not_called()


def test_factory_passes_flag_and_default_is_false():
    cfg = MagicMock()
    cfg.mode = "sequential"
    with patch.object(WorkflowExecutor, "__init__", return_value=None) as init:
        WorkflowExecutor.create_executor(cfg, "in", MagicMock(), execution_id="e", manage_recovery=True)
        assert init.call_args.kwargs["manage_recovery"] is True
        WorkflowExecutor.create_executor(cfg, "in", MagicMock(), execution_id="e")
        assert init.call_args.kwargs["manage_recovery"] is False


@pytest.mark.parametrize("delete_on_completion", [True, False])
def test_duplicate_start_touches_no_status_or_data(delete_on_completion):
    ex = MagicMock(spec=WorkflowExecutor)
    ex.execution_id = "exec-1"
    ex.user = MagicMock()
    ex.delete_on_completion = delete_on_completion
    ex._otel_context = None
    ex.workflow_config = MagicMock()
    ex.thought_queue = MagicMock()
    ex._run_workflow_execution.side_effect = RecoveryRecordExistsError()
    ex._start_thought_consumer_if_enabled.return_value = None
    ex.workflow_execution_service = MagicMock()
    ex._ownership = Ownership.none()
    ex._execute_span_attributes = lambda: {}
    ex._run_stream_body = lambda *args: WorkflowExecutor._run_stream_body(ex, *args)
    ex._finalize_stream = lambda *args: WorkflowExecutor._finalize_stream(ex, *args)
    with (
        patch("codemie.workflows.workflow.get_observability_provider"),
        patch("codemie.workflows.workflow.VirtualAssistantService"),
        patch("codemie.workflows.workflow.publish_origin"),
        patch("codemie.workflows.workflow.propagated_span"),
        patch("codemie.workflows.workflow.reset_origin"),
        patch("codemie.workflows.workflow.request_summary_manager") as summary,
        patch("codemie.workflows.workflow.logger") as log,
    ):
        WorkflowExecutor._execute_workflow_stream(ex)
    summary.clear_summary.assert_called_once_with("exec-1")
    assert "already exists" in log.error.call_args.args[0]
    ex._run_workflow_execution.assert_called_once()
    ex.workflow_execution_service.finish.assert_not_called()
    ex._handle_task_exception.assert_not_called()
    ex._handle_interrupt.assert_not_called()
    ex._auto_delete_execution.assert_not_called()
    ex.thought_queue.close.assert_called_once()


# --- PostgreSQL: the run holds generation 1 and its guarded writes pass ----------------------------


def _pg_root_execution():
    execution = WorkflowExecution(
        workflow_id="workflow",
        execution_id=uuid4().hex,
        overall_status=WorkflowExecutionStatusEnum.NOT_STARTED,
    )
    execution.save()
    return execution


def _pg_generation(engine, row_id):
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT recovery_generation FROM workflow_executions WHERE id = :id"), {"id": row_id}
        ).scalar_one()


def _pg_start(execution, outcome):
    ex, _ = _executor(execution_id=execution.execution_id)
    ex._acquire_ownership = lambda *_: WorkflowExecutor._acquire_ownership(ex)
    with _hooks() as create_record, patch(FLAG, return_value=True):
        create_record.return_value = outcome
        WorkflowExecutor.on_workflow_start(ex)
    return ex


def test_pg_created_record_makes_a_managed_run_with_generation_1(pg_engine):  # noqa: F811
    execution = _pg_root_execution()
    ex = _pg_start(execution, real_hooks.CREATED)
    assert _pg_generation(pg_engine, execution.id) == 1
    assert ex._ownership.held == 1
    with patch(FLAG, return_value=True):
        ex.workflow_execution_config.start_progress(ex._ownership)  # guarded write of the run passes
        with pg_engine.begin() as connection:  # a takeover moves the generation on
            connection.execute(
                text("UPDATE workflow_executions SET recovery_generation = 2 WHERE id = :id"), {"id": execution.id}
            )
        with pytest.raises(OwnershipLostError):
            ex.workflow_execution_config.start_progress(ex._ownership)


def test_pg_unmanaged_record_leaves_the_row_null_and_the_run_writes(pg_engine):  # noqa: F811
    execution = _pg_root_execution()
    ex = _pg_start(execution, real_hooks.UNMANAGED)
    assert _pg_generation(pg_engine, execution.id) is None
    assert ex._ownership.held is None
    with patch(FLAG, return_value=True):
        ex.workflow_execution_config.start_progress(ex._ownership)
