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

"""The shared resume_locally service. The PostgreSQL tests use pg_engine and skip without TEST_LOCAL_PG_URL."""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import text

from codemie.core.exceptions import OwnershipLostError
from codemie.core.workflow_models import WorkflowExecution, WorkflowExecutionStatusEnum
from codemie.enterprise.workflow_recovery_service import hooks
from codemie.service.workflow_recovery import resume_locally as module
from codemie.service.workflow_recovery.resume_locally import ResumeResult, ResumeSource, resume_locally
from codemie.workflows.ownership import Ownership
from tests.codemie.workflows.test_checkpoint_postgres_concurrency import pg_engine  # noqa: F401

FLAG = "codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled"
EXEC_ID = "exec-1"


def _row(generation=3, status=WorkflowExecutionStatusEnum.INTERRUPTED):
    return MagicMock(id="row-1", execution_id=EXEC_ID, recovery_generation=generation, overall_status=status)


@pytest.fixture
def env():
    """Mocked row store and hooks; `env.ownership` is filled by the writes."""
    row = _row()
    with (
        patch.object(module.WorkflowService, "find_workflow_execution_by_id", return_value=row) as find,
        patch.object(module.WorkflowExecution, "set_recovery_generation") as cas,
        patch.object(module.WorkflowExecution, "mark_in_progress_from_recovering", return_value=True) as mark,
        patch.object(module.WorkflowExecution, "revert_in_progress_to_recovering", return_value=True) as revert,
        patch.object(module.recovery_hooks, "manual_resume_claim") as manual,
        patch.object(module.recovery_hooks, "operator_resume_claim") as operator,
        patch.object(module.recovery_hooks, "safe_release_interruption") as release_interruption,
        patch.object(module.recovery_hooks, "safe_release_terminal") as release_terminal,
        # This pod still holds the generation the tests claim (4) unless a test says otherwise.
        patch.object(module.recovery_hooks, "held_generation", return_value=4) as held,
        patch(FLAG, return_value=True),
    ):
        # Nothing is held before a claim of this call.
        held.side_effect = lambda _id: held.return_value if (manual.called or operator.called) else None
        yield SimpleNamespace(
            row=row,
            find=find,
            cas=cas,
            mark=mark,
            revert=revert,
            manual=manual,
            operator=operator,
            release_interruption=release_interruption,
            release_terminal=release_terminal,
            held=held,
        )


def _callbacks():
    executor = SimpleNamespace(progress_written=False)
    prepare = MagicMock(return_value=executor)
    start = MagicMock(return_value="response")
    return executor, prepare, start


def test_manual_applied_moves_row_to_claimed_generation_and_starts(env):
    env.manual.return_value = hooks.ClaimOutcome("applied", 4)
    executor, prepare, start = _callbacks()

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    assert (outcome.result, outcome.value) == (ResumeResult.STARTED, "response")
    env.cas.assert_called_once_with("row-1", 3, 4)
    ownership = prepare.call_args.args[0]
    assert ownership.held == 4 and ownership.root_execution_id == EXEC_ID
    assert executor.progress_written is True
    assert env.row.overall_status == WorkflowExecutionStatusEnum.IN_PROGRESS
    env.row.update_guarded.assert_called_once()
    assert env.row.update_guarded.call_args.kwargs == {"expected_generation": 4, "root_execution_id": EXEC_ID}
    start.assert_called_once_with(executor)
    env.release_interruption.assert_not_called()


def test_operator_claims_from_the_row_generation(env):
    env.operator.return_value = hooks.ClaimOutcome("applied", 4)
    env.row.overall_status = WorkflowExecutionStatusEnum.NEEDS_TRIAGE
    _, prepare, start = _callbacks()

    outcome = resume_locally(EXEC_ID, ResumeSource.OPERATOR, prepare, start)

    assert outcome.result == ResumeResult.STARTED
    env.operator.assert_called_once_with(EXEC_ID, 3)
    env.manual.assert_not_called()
    env.cas.assert_called_once_with("row-1", 3, 4)


def test_manual_request_on_a_managed_triage_row_takes_the_operator_path_from_its_own_read(env):
    """The caller asks for a plain resume; the row read here decides the triage path (one snapshot)."""
    env.operator.return_value = hooks.ClaimOutcome("applied", 4)
    env.row.overall_status = WorkflowExecutionStatusEnum.NEEDS_TRIAGE
    _, prepare, start = _callbacks()

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start, proceed_if_refused=lambda row: True)

    assert outcome.result == ResumeResult.STARTED
    env.operator.assert_called_once_with(EXEC_ID, 3)
    env.manual.assert_not_called()


def test_manual_request_on_an_unmanaged_triage_row_stays_manual(env):
    """A NEEDS_TRIAGE row with a null generation is not managed: no operator resume at a made-up generation."""
    env.manual.return_value = hooks.ClaimOutcome("applied", 4)
    env.row.overall_status = WorkflowExecutionStatusEnum.NEEDS_TRIAGE
    env.row.recovery_generation = None
    _, prepare, start = _callbacks()

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    assert outcome.result == ResumeResult.STARTED
    env.manual.assert_called_once_with(EXEC_ID)
    env.operator.assert_not_called()


def test_operator_resume_of_a_row_without_a_generation_is_an_error(env):
    env.row.overall_status = WorkflowExecutionStatusEnum.NEEDS_TRIAGE
    env.row.recovery_generation = None
    _, prepare, start = _callbacks()

    outcome = resume_locally(EXEC_ID, ResumeSource.OPERATOR, prepare, start)

    assert outcome.result == ResumeResult.ERROR
    env.operator.assert_not_called()
    prepare.assert_not_called()


def test_refused_operator_claim_never_runs_unclaimed(env):
    env.operator.return_value = hooks.ClaimOutcome("not_applied")
    env.row.overall_status = WorkflowExecutionStatusEnum.NEEDS_TRIAGE
    predicate = MagicMock(return_value=True)
    _, prepare, start = _callbacks()

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start, proceed_if_refused=predicate)

    assert outcome.result == ResumeResult.NOT_APPLIED
    predicate.assert_not_called()
    prepare.assert_not_called()


def test_proceed_if_refused_decides_on_the_row_the_claim_was_made_for(env):
    env.manual.return_value = hooks.ClaimOutcome("not_applied")
    predicate = MagicMock(return_value=False)
    _, prepare, start = _callbacks()

    resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start, proceed_if_refused=predicate)

    predicate.assert_called_once_with(env.row)


def test_operator_with_recovery_flag_off_clears_the_generation(env):
    env.operator.return_value = hooks.ClaimOutcome("applied", 4)
    _, prepare, start = _callbacks()

    with patch(FLAG, return_value=False):
        outcome = resume_locally(EXEC_ID, ResumeSource.OPERATOR, prepare, start)

    assert outcome.result == ResumeResult.STARTED
    assert env.row.update_guarded.call_args.kwargs == {
        "expected_generation": 4,
        "root_execution_id": EXEC_ID,
        "clear_generation": True,
    }


def test_operator_unmanaged_with_recovery_flag_on_starts_nothing(env):
    """The flag is on but this pod has no recovery service: the triage record cannot be claimed here."""
    env.operator.return_value = hooks.ClaimOutcome("unmanaged")
    env.row.overall_status = WorkflowExecutionStatusEnum.NEEDS_TRIAGE
    _, prepare, start = _callbacks()

    outcome = resume_locally(EXEC_ID, ResumeSource.OPERATOR, prepare, start, proceed_if_refused=lambda row: True)

    assert (outcome.result, outcome.reason) == (ResumeResult.ERROR, "recovery_unavailable")
    prepare.assert_not_called()
    env.cas.assert_not_called()
    env.release_interruption.assert_not_called()


def test_operator_unmanaged_with_recovery_flag_off_runs_and_clears_the_generation(env):
    env.operator.return_value = hooks.ClaimOutcome("unmanaged")
    env.row.overall_status = WorkflowExecutionStatusEnum.NEEDS_TRIAGE
    _, prepare, start = _callbacks()

    with patch(FLAG, return_value=False):
        outcome = resume_locally(EXEC_ID, ResumeSource.OPERATOR, prepare, start)

    assert outcome.result == ResumeResult.STARTED
    assert env.row.update_guarded.call_args.kwargs == {
        "expected_generation": 3,
        "root_execution_id": EXEC_ID,
        "clear_generation": True,
    }


def test_automatic_takes_no_claim_and_writes_in_progress_before_prepare(env):
    executor, prepare, start = _callbacks()
    order = MagicMock()
    order.attach_mock(env.mark, "mark")
    order.attach_mock(prepare, "prepare")
    order.attach_mock(start, "start")
    prepare.return_value = executor

    outcome = resume_locally(EXEC_ID, ResumeSource.AUTOMATIC, prepare, start, held_generation=3)

    assert outcome.result == ResumeResult.STARTED
    env.manual.assert_not_called()
    env.operator.assert_not_called()
    env.cas.assert_not_called()
    env.mark.assert_called_once_with(EXEC_ID, 3)
    assert [call[0] for call in order.mock_calls] == ["mark", "prepare", "start"]
    ownership = prepare.call_args.args[0]
    assert ownership.held == 3 and ownership.root_execution_id == EXEC_ID
    assert executor.progress_written is True
    env.row.update_guarded.assert_not_called()
    env.revert.assert_not_called()


@pytest.mark.parametrize("held", [2, 4])
def test_automatic_with_a_generation_other_than_the_row_is_not_applied(env, held):
    _, prepare, start = _callbacks()

    outcome = resume_locally(EXEC_ID, ResumeSource.AUTOMATIC, prepare, start, held_generation=held)

    assert outcome.result == ResumeResult.NOT_APPLIED
    prepare.assert_not_called()
    env.cas.assert_not_called()
    env.release_interruption.assert_not_called()


def test_automatic_not_applied_write_builds_no_executor(env):
    env.mark.return_value = False
    _, prepare, start = _callbacks()

    outcome = resume_locally(EXEC_ID, ResumeSource.AUTOMATIC, prepare, start, held_generation=3)

    assert (outcome.result, outcome.reason) == (ResumeResult.NOT_APPLIED, "status_changed")
    prepare.assert_not_called()
    start.assert_not_called()
    env.cas.assert_not_called()
    env.revert.assert_not_called()


def test_automatic_prepare_failure_reverts_the_write_and_keeps_the_claim(env):
    _, prepare, start = _callbacks()
    prepare.side_effect = RuntimeError("no executor")

    outcome = resume_locally(EXEC_ID, ResumeSource.AUTOMATIC, prepare, start, held_generation=3)

    assert (outcome.result, outcome.reason) == (ResumeResult.ERROR, "start_error")
    env.revert.assert_called_once_with(EXEC_ID, 3)
    env.row.update_guarded.assert_not_called()
    env.release_interruption.assert_not_called()


def test_automatic_start_failure_reverts_the_write_and_keeps_the_launchers_claim(env):
    _, prepare, start = _callbacks()
    start.side_effect = RuntimeError("boom")

    outcome = resume_locally(EXEC_ID, ResumeSource.AUTOMATIC, prepare, start, held_generation=3)

    assert outcome.result == ResumeResult.ERROR
    env.revert.assert_called_once_with(EXEC_ID, 3)
    env.row.update_guarded.assert_not_called()
    env.release_interruption.assert_not_called()


def test_automatic_revert_exception_is_logged_and_the_error_stays(env):
    _, prepare, start = _callbacks()
    start.side_effect = RuntimeError("boom")
    env.revert.side_effect = RuntimeError("db down")

    outcome = resume_locally(EXEC_ID, ResumeSource.AUTOMATIC, prepare, start, held_generation=3)

    assert (outcome.result, outcome.reason) == (ResumeResult.ERROR, "start_error")


def test_automatic_ownership_refusal_after_the_write_is_not_applied(env):
    _, prepare, start = _callbacks()
    prepare.side_effect = OwnershipLostError(EXEC_ID, 3)

    outcome = resume_locally(EXEC_ID, ResumeSource.AUTOMATIC, prepare, start, held_generation=3)

    assert (outcome.result, outcome.reason) == (ResumeResult.NOT_APPLIED, "ownership_lost")
    env.revert.assert_not_called()


def test_automatic_without_a_generation_is_an_error(env):
    _, prepare, start = _callbacks()
    outcome = resume_locally(EXEC_ID, ResumeSource.AUTOMATIC, prepare, start)
    assert outcome.result == ResumeResult.ERROR
    prepare.assert_not_called()


def test_refused_claim_is_not_applied_and_starts_nothing(env):
    env.manual.return_value = hooks.ClaimOutcome("not_applied")
    _, prepare, start = _callbacks()

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    assert outcome.result == ResumeResult.NOT_APPLIED
    prepare.assert_not_called()
    start.assert_not_called()
    env.cas.assert_not_called()


@pytest.mark.parametrize("claim", ["not_applied", "unmanaged"])
def test_proceed_if_refused_runs_unmanaged_under_the_row_generation(env, claim):
    env.manual.return_value = hooks.ClaimOutcome(claim)
    executor, prepare, start = _callbacks()
    predicate = MagicMock(return_value=True)

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start, proceed_if_refused=predicate)

    assert outcome.result == ResumeResult.STARTED
    assert prepare.call_args.args[0].held == 3
    env.cas.assert_not_called()
    assert env.row.update_guarded.call_args.kwargs == {"expected_generation": 3, "root_execution_id": EXEC_ID}
    # A claim that was never taken is never released.
    env.release_interruption.assert_not_called()


def test_proceed_if_refused_false_keeps_the_refusal(env):
    env.manual.return_value = hooks.ClaimOutcome("not_applied")
    _, prepare, start = _callbacks()

    outcome = resume_locally(
        EXEC_ID, ResumeSource.MANUAL, prepare, start, proceed_if_refused=MagicMock(return_value=False)
    )

    assert outcome.result == ResumeResult.NOT_APPLIED


def test_claim_error_starts_nothing_and_makes_a_guarded_release(env):
    env.manual.return_value = hooks.ClaimOutcome("error")
    _, prepare, start = _callbacks()

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    assert outcome.result == ResumeResult.ERROR
    prepare.assert_not_called()
    env.cas.assert_not_called()
    env.release_interruption.assert_called_once_with(EXEC_ID)


def test_operator_prepare_failure_restores_nothing_and_releases_the_claim(env):
    env.operator.return_value = hooks.ClaimOutcome("applied", 4)
    env.row.overall_status = WorkflowExecutionStatusEnum.NEEDS_TRIAGE
    _, prepare, start = _callbacks()
    prepare.side_effect = RuntimeError("no executor")

    outcome = resume_locally(EXEC_ID, ResumeSource.OPERATOR, prepare, start)

    assert outcome.result == ResumeResult.ERROR
    env.row.update_guarded.assert_not_called()
    env.release_interruption.assert_called_once_with(EXEC_ID)


def test_operator_start_failure_restores_needs_triage_and_releases_the_claim(env):
    env.operator.return_value = hooks.ClaimOutcome("applied", 4)
    env.row.overall_status = WorkflowExecutionStatusEnum.NEEDS_TRIAGE
    _, prepare, start = _callbacks()
    start.side_effect = RuntimeError("schedule failed")

    outcome = resume_locally(EXEC_ID, ResumeSource.OPERATOR, prepare, start)

    assert outcome.result == ResumeResult.ERROR
    assert env.row.overall_status == WorkflowExecutionStatusEnum.NEEDS_TRIAGE
    assert env.row.update_guarded.call_count == 2
    env.release_interruption.assert_called_once_with(EXEC_ID)


def test_lost_row_compare_and_set_releases_the_claim_of_this_call(env):
    env.manual.return_value = hooks.ClaimOutcome("applied", 4)
    env.cas.side_effect = OwnershipLostError(EXEC_ID, 3)
    _, prepare, start = _callbacks()

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    assert (outcome.result, outcome.reason) == (ResumeResult.NOT_APPLIED, "ownership_lost")
    prepare.assert_not_called()
    env.release_interruption.assert_called_once_with(EXEC_ID)


def test_lost_row_compare_and_set_does_not_release_a_newer_hold(env):
    env.manual.return_value = hooks.ClaimOutcome("applied", 4)
    env.held.return_value = 5
    env.cas.side_effect = OwnershipLostError(EXEC_ID, 3)
    _, prepare, start = _callbacks()

    resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    env.release_interruption.assert_not_called()


def test_claim_error_on_a_run_that_is_live_here_releases_nothing(env, live_registry):
    env.manual.return_value = hooks.ClaimOutcome("error")
    _, prepare, start = _callbacks()

    with live_registry.run(EXEC_ID):
        outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    assert outcome.result == ResumeResult.ERROR
    env.release_interruption.assert_not_called()


def test_applied_claim_at_the_generation_already_held_is_a_refusal(env):
    """A lost reply: the package says applied for the record a run of this pod already holds."""
    env.row.overall_status = WorkflowExecutionStatusEnum.IN_PROGRESS
    env.manual.return_value = hooks.ClaimOutcome("applied", 4)
    env.held.side_effect = None
    _, prepare, start = _callbacks()

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start, proceed_if_refused=lambda row: False)

    assert (outcome.result, outcome.reason) == (ResumeResult.NOT_APPLIED, "claim_refused")
    prepare.assert_not_called()
    env.cas.assert_not_called()
    env.release_interruption.assert_not_called()


def test_prepare_failure_writes_nothing_and_releases_the_claim(env):
    env.manual.return_value = hooks.ClaimOutcome("applied", 4)
    _, prepare, start = _callbacks()
    prepare.side_effect = RuntimeError("no executor")

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    assert outcome.result == ResumeResult.ERROR
    assert isinstance(outcome.error, RuntimeError)
    env.row.update_guarded.assert_not_called()
    start.assert_not_called()
    env.release_interruption.assert_called_once_with(EXEC_ID)


@pytest.mark.parametrize("held", [5, None])
@pytest.mark.parametrize("fail", ["prepare", "start"])
def test_failure_releases_nothing_when_the_pod_holds_another_generation(env, held, fail):
    """A newer resume on this pod holds 5, or nothing is held any more: the claim at 4 is not released."""
    env.manual.return_value = hooks.ClaimOutcome("applied", 4)
    env.held.return_value = held
    _, prepare, start = _callbacks()
    (prepare if fail == "prepare" else start).side_effect = RuntimeError("boom")

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    assert outcome.result == ResumeResult.ERROR
    env.held.assert_called_with(EXEC_ID)
    env.release_interruption.assert_not_called()
    env.release_terminal.assert_not_called()


def test_release_of_a_terminal_execution_uses_its_status(env):
    env.row.overall_status = WorkflowExecutionStatusEnum.SUCCEEDED
    env.manual.return_value = hooks.ClaimOutcome("applied", 4)
    _, prepare, start = _callbacks()
    prepare.side_effect = RuntimeError("no executor")

    resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    env.release_terminal.assert_called_once_with(EXEC_ID, "SUCCEEDED")
    env.release_interruption.assert_not_called()


def test_start_failure_restores_status_and_releases_the_claim(env):
    env.manual.return_value = hooks.ClaimOutcome("applied", 4)
    _, prepare, start = _callbacks()
    start.side_effect = RuntimeError("schedule failed")

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    assert outcome.result == ResumeResult.ERROR
    assert env.row.overall_status == WorkflowExecutionStatusEnum.INTERRUPTED
    assert env.row.update_guarded.call_count == 2
    env.release_interruption.assert_called_once_with(EXEC_ID)


def test_start_failure_when_restore_loses_ownership_still_releases(env):
    env.manual.return_value = hooks.ClaimOutcome("applied", 4)
    _, prepare, start = _callbacks()
    start.side_effect = RuntimeError("schedule failed")
    env.row.update_guarded.side_effect = [None, OwnershipLostError(EXEC_ID, 4)]

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    assert outcome.result == ResumeResult.ERROR
    env.release_interruption.assert_called_once_with(EXEC_ID)


def test_ownership_lost_in_the_status_write_is_not_applied_without_release(env):
    env.manual.return_value = hooks.ClaimOutcome("applied", 4)
    env.row.update_guarded.side_effect = OwnershipLostError(EXEC_ID, 4)
    _, prepare, start = _callbacks()

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    assert (outcome.result, outcome.reason) == (ResumeResult.NOT_APPLIED, "ownership_lost")
    start.assert_not_called()
    env.release_interruption.assert_not_called()


def test_a_missing_row_is_an_error_not_an_exception(env):
    env.find.side_effect = RuntimeError("db down")
    _, prepare, start = _callbacks()
    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)
    assert outcome.result == ResumeResult.ERROR


# --- PostgreSQL: the real compare-and-set and the guarded write -------------------------------------


def _insert(status, generation):
    execution = WorkflowExecution(workflow_id="workflow", execution_id=uuid4().hex, overall_status=status)
    execution.save()
    WorkflowExecution.get_engine()  # the fixture patched the engine
    with WorkflowExecution.get_engine().begin() as connection:
        connection.execute(
            text("UPDATE workflow_executions SET recovery_generation = :g WHERE id = :id"),
            {"g": generation, "id": execution.id},
        )
    return execution


def _read(engine, execution):
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT recovery_generation, overall_status FROM workflow_executions WHERE id = :id"),
            {"id": execution.id},
        ).one()


def _plain_callbacks():
    return MagicMock(return_value=SimpleNamespace(progress_written=False)), MagicMock(return_value="started")


def test_pg_row_at_n_held_n_plus_one_writes_in_progress(pg_engine):  # noqa: F811
    execution = _insert(WorkflowExecutionStatusEnum.INTERRUPTED, 3)
    prepare, start = _plain_callbacks()

    with (
        patch(FLAG, return_value=True),
        patch.object(module.recovery_hooks, "manual_resume_claim", return_value=hooks.ClaimOutcome("applied", 4)),
    ):
        outcome = resume_locally(execution.execution_id, ResumeSource.MANUAL, prepare, start)

    assert outcome.result == ResumeResult.STARTED
    generation, status = _read(pg_engine, execution)
    assert generation == 4 and status == WorkflowExecutionStatusEnum.IN_PROGRESS.name


def _automatic(execution, prepare, start, generation=3):
    with patch(FLAG, return_value=True):
        return resume_locally(
            execution.execution_id, ResumeSource.AUTOMATIC, prepare, start, held_generation=generation
        )


def test_pg_automatic_recovering_at_g_writes_in_progress_and_ownership_is_accepted(pg_engine):  # noqa: F811
    execution = _insert(WorkflowExecutionStatusEnum.RECOVERING, 3)
    prepare, start = _plain_callbacks()

    outcome = _automatic(execution, prepare, start)

    assert outcome.result == ResumeResult.STARTED
    generation, status = _read(pg_engine, execution)
    assert generation == 3 and status == WorkflowExecutionStatusEnum.IN_PROGRESS.name
    row = module.WorkflowService.find_workflow_execution_by_id(execution.execution_id)
    Ownership(held=3, root_execution_id=execution.execution_id).write_row(row)


@pytest.mark.parametrize("status", [WorkflowExecutionStatusEnum.ABORTED, WorkflowExecutionStatusEnum.NEEDS_TRIAGE])
def test_pg_automatic_changed_status_is_not_applied_and_row_unchanged(pg_engine, status):  # noqa: F811
    execution = _insert(status, 3)
    prepare, start = _plain_callbacks()

    outcome = _automatic(execution, prepare, start)

    assert (outcome.result, outcome.reason) == (ResumeResult.NOT_APPLIED, "status_changed")
    assert tuple(_read(pg_engine, execution)) == (3, status.name)
    prepare.assert_not_called()
    start.assert_not_called()


def test_pg_automatic_other_generation_is_not_applied(pg_engine):  # noqa: F811
    execution = _insert(WorkflowExecutionStatusEnum.RECOVERING, 3)
    prepare, start = _plain_callbacks()

    outcome = _automatic(execution, prepare, start, generation=4)

    assert outcome.result == ResumeResult.NOT_APPLIED
    assert tuple(_read(pg_engine, execution)) == (3, WorkflowExecutionStatusEnum.RECOVERING.name)


def test_pg_automatic_abort_between_write_and_failing_prepare_stays_aborted(pg_engine):  # noqa: F811
    execution = _insert(WorkflowExecutionStatusEnum.RECOVERING, 3)
    _, start = _plain_callbacks()

    def prepare(_ownership):
        with WorkflowExecution.get_engine().begin() as connection:
            connection.execute(
                text("UPDATE workflow_executions SET overall_status = 'ABORTED' WHERE id = :id"), {"id": execution.id}
            )
        raise RuntimeError("no executor")

    outcome = _automatic(execution, MagicMock(side_effect=prepare), start)

    assert (outcome.result, outcome.reason) == (ResumeResult.ERROR, "start_error")
    assert tuple(_read(pg_engine, execution)) == (3, WorkflowExecutionStatusEnum.ABORTED.name)


def test_pg_lost_triage_claim_leaves_needs_triage(pg_engine):  # noqa: F811
    execution = _insert(WorkflowExecutionStatusEnum.NEEDS_TRIAGE, 3)
    prepare, start = _plain_callbacks()

    with (
        patch(FLAG, return_value=True),
        patch.object(module.recovery_hooks, "operator_resume_claim", return_value=hooks.ClaimOutcome("not_applied")),
    ):
        outcome = resume_locally(execution.execution_id, ResumeSource.OPERATOR, prepare, start)

    assert outcome.result == ResumeResult.NOT_APPLIED
    generation, status = _read(pg_engine, execution)
    assert generation == 3 and status == WorkflowExecutionStatusEnum.NEEDS_TRIAGE.name
    prepare.assert_not_called()


def test_pg_two_threads_resuming_one_triage_row_start_once(pg_engine):  # noqa: F811
    execution = _insert(WorkflowExecutionStatusEnum.NEEDS_TRIAGE, 3)
    barrier = threading.Barrier(2)
    results = []

    def attempt():
        prepare, start = _plain_callbacks()
        results.append(resume_locally(execution.execution_id, ResumeSource.OPERATOR, prepare, start).result)

    def claim_after_both_read_the_row(execution_id, expected_generation):
        barrier.wait(timeout=10)
        return hooks.ClaimOutcome("applied", expected_generation + 1)

    # Both claims report an applied resume at generation 4: the row compare-and-set is what lets only one through.
    with (
        patch(FLAG, return_value=True),
        patch.object(module.recovery_hooks, "operator_resume_claim", side_effect=claim_after_both_read_the_row),
    ):
        threads = [threading.Thread(target=attempt) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert sorted(results) == [ResumeResult.NOT_APPLIED, ResumeResult.STARTED]
    assert _read(pg_engine, execution)[1] == WorkflowExecutionStatusEnum.IN_PROGRESS.name


# --- A claimed manual resume is live from the claim, before its thread starts (lease_stale) ---


@pytest.fixture
def live_registry():
    from codemie.workflows.execution_registry import execution_registry

    execution_registry.set_enabled(True)
    try:
        yield execution_registry
    finally:
        execution_registry.clear_starting(EXEC_ID)
        execution_registry.set_enabled(False)


def test_manual_resume_is_live_from_the_claim_until_its_run_starts(env, live_registry):
    env.manual.return_value = hooks.ClaimOutcome("applied", 4)
    seen = {}
    executor = SimpleNamespace(progress_written=False)

    def prepare(_ownership):
        seen["at_prepare"] = live_registry.is_live(EXEC_ID)
        return executor

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, MagicMock(return_value="response"))

    assert outcome.result == ResumeResult.STARTED
    assert seen["at_prepare"] is True
    # The thread has not started: the run is still live, so the lease is kept.
    assert live_registry.is_live(EXEC_ID)
    assert live_registry.count() == 0


def test_failed_start_of_a_claimed_resume_is_no_longer_live(env, live_registry):
    env.manual.return_value = hooks.ClaimOutcome("applied", 4)
    _, prepare, start = _callbacks()
    start.side_effect = RuntimeError("boom")

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    assert outcome.result == ResumeResult.ERROR
    assert not live_registry.is_live(EXEC_ID)


def test_refused_claim_is_not_live(env, live_registry):
    env.manual.return_value = hooks.ClaimOutcome("not_applied", None)
    _, prepare, start = _callbacks()

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    assert outcome.result == ResumeResult.NOT_APPLIED
    assert not live_registry.is_live(EXEC_ID)


def test_refused_second_resume_keeps_the_marker_of_the_first(env, live_registry):
    env.manual.return_value = hooks.ClaimOutcome("applied", 4)
    _, prepare, start = _callbacks()
    resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)
    env.manual.return_value = hooks.ClaimOutcome("not_applied")

    outcome = resume_locally(EXEC_ID, ResumeSource.MANUAL, prepare, start)

    assert outcome.result == ResumeResult.NOT_APPLIED
    assert live_registry.is_live(EXEC_ID), "the first run still waits for its thread"
