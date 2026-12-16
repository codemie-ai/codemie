# EPMCDME-16779 Guarded writers: implementation plan

**Goal:** the executor holds the recovery generation it runs under, writes execution, state and checkpoint rows only through the guard, and stops without writing when a write is refused.
**Inputs:** `spec.md`, `technical-analysis.md` in this folder. Commit per task using the repository's existing convention. Tests: pytest; PG race tests run locally with `TEST_LOCAL_PG_URL` and are compared with origin/main on failure.

Existing API (do not change): `WorkflowExecution.update_guarded / write_checkpoints_guarded` (`core/workflow_models/workflow_execution.py:211-247`), `OwnershipLostError` (`core/exceptions.py:130`).

## Task 1: Verify the two open facts (resume claim, TaskException)

Test-first: yes — characterization tests that fail if the assumptions below are wrong: (a) a node raising `OwnershipLostError` through the agent path reaches `BaseNode` handler as `TaskException` with `original_exc` set; (b) `manual_resume_claim` returns a plain string.

- Already read: `agent_node.py:341` raises `TaskException(original_exc=...)`; `base_node.py:404` and `workflow_models.py:350` unwrap `original_exc`. So the wrapped form is real on the agent-node path; Task 6 and Task 7 must unwrap.
- Already read: `hooks.manual_resume_claim` (`hooks.py:112-124`) returns only "applied/not_applied/unmanaged". The claim carries no generation. Decision for Task 8: the "issue-time generation" is the `recovery_generation` of the row the route reads at `workflow_executions.py:409`; the check compares it with a re-read after the claim. Record this in the digest.
- Confirm in the tests above; if (a) or (b) differs, adapt Tasks 6-8 before coding them.
- Files: `tests/codemie/workflows/nodes/` (new test), `tests/enterprise/workflow_recovery_service/`.

## Task 2: Ownership carrier

Test-first: yes — `Ownership(held=3).write_row` calls `update_guarded(expected_generation=3)`; `Ownership.none()` calls plain `update`; after `mark_stopped()` both write methods do nothing and return; `find_refusal(exc)` finds `OwnershipLostError` through `__cause__`, `__context__` and `original_exc`.

- New file `src/codemie/workflows/ownership.py`. Class with `held`, `stopped`, `root_execution_id`; methods `write_row(execution, **update_kwargs)`, `write_checkpoints(execution)`, `check_step(session)` (Task 3), `mark_stopped()`, classmethod `none()` (writes as today). Module function `find_refusal(exc)`.
- `write_row` / `write_checkpoints` catch no error; they call `mark_stopped()` and re-raise on `OwnershipLostError` so the flag is set where the refusal is raised.

## Task 3: Step-row guard check (root-row lock)

Test-first: yes — with a PG row at generation 2, a step save under `held=1` raises `OwnershipLostError` and inserts no state row; with `held=2`, a NULL column, or the flag off, it saves; a child state under a root at generation 2 and `held=2` saves.

- `src/codemie/core/workflow_models/workflow_execution_state.py` (find the model's `save`): add `save_guarded(*, root_execution_id, expected_generation)`: one session, `select recovery_generation ... for update` on the root row (follows `startup_recovery.py:64-70`), compare, then write the state row. Skip the lock when `is_workflow_recovery_enabled()` is false. Lock order: execution row, then state row.
- Lock mode: use `FOR SHARE` so parallel nodes do not queue behind each other; a takeover's update still waits. State this in a code comment.
- PG race test beside `tests/codemie/core/workflow_models/test_recovery_generation_guard.py`.

## Task 4: Service writers use ownership

Test-first: yes — with an owning service, `fail`, `interrupt`, `mark_authentication_required`, `finish`, `finish_state` call `update_guarded` with the held value; `abort` and `abort_state` still call plain `update` / `save`; a service without ownership behaves as today; `start_state`, `finish_state`, `resume_states`, `_cleanup_inflight_states`, `_interrupt_predecessor_state` use `save_guarded`.

- `workflow_execution_service.py`: ctor gets optional `ownership: Ownership | None = None` (default `Ownership.none()`); replace the `.update(...)` calls at :187, :356, :411, :448, :549 with `self._ownership.write_row(...)`; state saves at :229, :379, :507, :569, :781 go through `save_guarded`. Leave `abort` (:254) and `abort_state` (:533) untouched.
- Do not touch `record_transition` (:623).

## Task 5: CheckpointSaver uses ownership

Test-first: yes — `put` and `update_last_checkpoint` call `write_checkpoints_guarded(expected_generation=held)` when built with ownership; without it they call `write_checkpoints()`; after `mark_stopped()` neither writes.

- `checkpoint_saver.py:42` ctor: optional `ownership`; `put` (:114) and `update_last_checkpoint` (:172) call `self._ownership.write_checkpoints(...)`.

## Task 6: BaseNode re-raises a refusal first

Test-first: yes — a node whose write raises `OwnershipLostError` (bare and wrapped in `TaskException`) re-raises it before `finish_state` and `_direct_state_update`; with two parallel nodes and a counter on writes, no write happens after the refusal, no FAILED state row is written.

- `base_node.py:358-412`: at the top of the exception handler call `find_refusal(e)`; if found, `ownership.mark_stopped()` and raise the refusal. `_direct_state_update` uses `save_guarded` when the node has ownership (pass ownership via the node's existing context, not a new global). Once stopped, node writes return without writing.

## Task 7: Executor holds the generation and stops

Test-first: yes — start and resume read `recovery_generation` from the re-read row; a child reads its root row's value; a refusal in the service and a refusal in a node (bare and wrapped) end `_execute_workflow_stream` without `_handle_task_exception`, `fail`, `start_state`, `finish`, `_auto_delete_execution`, `clear_workflow_trace_context` or `delete_by_execution_id`; the thought consumer and queue are closed; a run with an unchanged generation behaves as before; the `RecoveryRecordExistsError` arm is unchanged.

- `workflow.py` `on_workflow_start` (:1245-1287): after each re-read (:1269, :1277) set `self._ownership = Ownership(held=row.recovery_generation, root_execution_id=...)`; for a child read the root row. Build the service and `CheckpointSaver(:428)` with it. `SupervisorWorkflowExecutor` (`supervisor_workflow.py:37`) forwards nothing new; verify it inherits.
- `_execute_workflow_stream` (:978): new `except OwnershipLostError` before `except Exception`, using `find_refusal`; set the stopped flag and return. Wrap `finish()` / auto-delete / trace clear / delete in `finally` with `if not stopped`; keep closing queue and consumer.
- The generic arm must also route a wrapped refusal (`TaskException`) to the new arm: test `find_refusal` first in the generic arm.

## Task 8: Resume check in the route

Test-first: yes — a resume whose row generation changed between the first read and the check raises `OwnershipLostError` and calls neither `append_user_message_on_resume`, nor `start_progress`, nor a status write; equal generations and a NULL generation resume as before.

- `workflow_executions.py:409-438`: keep the generation of the row read at :409; after the claim re-read the row and compare, before `append_user_message_on_resume` (:438). Map the refusal to the route's existing conflict response style (HTTP 409 via `ExtendedHTTPException`).
- `start_progress` (`workflow_execution.py:392`, called at `workflow.py:1270`) and `append_user_message_on_resume` (`workflow_service.py:720`) take the compared value and use `update_guarded`; keep the `save()` pin behaviour.

## Task 9: Update tests that stub the unguarded writers

Test-first: no — adapt existing tests only; they must pass with the unchanged expectation of behavior.

- `tests/codemie/workflows/test_checkpoint_execution.py:140,202`, `test_checkpoint_saver.py:110-180`, `test_checkpoint_postgres_concurrency.py:136`: keep the no-ownership path on `write_checkpoints`, add the ownership case to Task 5's tests. Fix service tests in `tests/codemie/service/workflow_execution/test_workflow_execution_service.py` and executor tests (`test_workflow_recovery_create.py`, `test_auto_delete_execution.py`) that mock `update` or `save`.

## Negative-constraint pass

- No generation 1 and no `set_recovery_generation` call: no task writes a generation (Tasks 2-8 only read it).
- `recovery_generation` stays out of the POST response: the existing `exclude` at `workflow_executions.py:348` is untouched.
- Aborts unguarded: Task 4 leaves `abort` and `abort_state`.
- Transitions, thoughts, child insert and parent write unguarded: no task touches them.
- `RecoveryRecordExistsError` arm and 16759 code unchanged: Task 7 adds a separate arm.
- No migration: no task adds one; `make check-alembic` is run by the calling flow.
- negative-constraints covered.
