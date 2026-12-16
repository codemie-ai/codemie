# EPMCDME-16779: executor holds the recovery generation, every writer is guarded

## Problem

EPMCDME-16778 added the guarded write (`update_guarded`, `write_checkpoints_guarded`, `OwnershipLostError`) at `src/codemie/core/workflow_models/workflow_execution.py:211-288`. No code uses it. A stale executor (one that lost its execution to a takeover) can still write status, state and checkpoints. This task makes the executor take the generation it runs under, write only through the guard, and stop when a write is refused.

## Behavior

1. **Held generation.** `WorkflowExecutor.on_workflow_start` (`workflow.py:1245-1287`) already re-reads the row at every start and resume branch. At that point it reads `recovery_generation` from the row and keeps it as the held generation of this run. A NULL column gives a held value of None. The held value is never re-read later in the run. A child execution (sub-workflow) holds the generation of its root row, read from the root row at child start; the child's own column is not used. (Assumption, unverified: a child run may use its own `WorkflowExecutor`.)
2. **Carrier.** One ownership object (held value plus stopped flag) is created by the executor and passed to `WorkflowExecutionService` (new optional ctor argument, default "no ownership") and to `CheckpointSaver` (`workflow.py:428`). It has one row-write method and one checkpoint-write method; writers call them instead of branching at each site. A service built without it (abort route, cascade abort, conversation abort, evaluation) writes as it does today.
3. **Execution-row writers.** With ownership, the service writes through `update_guarded` in `fail`, `interrupt`, `mark_authentication_required`, `finish`, `finish_state` (`workflow_execution_service.py` :187-549). `abort` is not in this list. `CheckpointSaver.put` and `update_last_checkpoint` use `write_checkpoints_guarded`.
4. **Step rows.** `WorkflowExecutionState` saves (`start_state`, `finish_state`, `resume_states`, `_cleanup_inflight_states`, `_interrupt_predecessor_state`, and `BaseNode._direct_state_update`, `base_node.py:358-412`) first run a guard check in one session with the write. The check locks the root execution row (the row that owns the recovery record; for a child, the root row), compares its generation with the held value, then writes the state row (lock order: execution row, then state row). On mismatch it raises `OwnershipLostError` and writes nothing. It is skipped when the flag is off; a NULL column passes, as in the 16778 guard. `abort_state` is not in this list. Lock mode and the cost of the lock on parallel nodes go to the plan.
5. **Resume check.** The resume route (`PUT .../resume`, `workflow_executions.py:385`) compares the generation read from the row with the generation under which the request was issued, carried by the resume claim/record of the request. On mismatch it refuses with `OwnershipLostError` and writes nothing: no `append_user_message_on_resume`, no status rewrite, no `start_progress`. The check runs before either write. If the request carries no generation, there is nothing to compare and the resume proceeds. `start_progress` and `append_user_message_on_resume` run only after this check passes and are then guarded by the same compared value.
6. **Stop path.** The ownership flag `stopped` is set at the point where the refusal is raised or first seen, before any failure handling. `BaseNode`'s exception handler re-raises a refusal first, before `finish_state` and `_direct_state_update`. The arm in `_execute_workflow_stream` (`workflow.py:978`) is a new `except OwnershipLostError` before the generic `except Exception`; it unwraps through `__cause__`, `__context__` and `original_exc` (nodes may wrap the error), then returns. From the flag on, the service and the checkpoint saver make no write to the guarded tables: no status, no state row (not even a FAILED one), no `fail`, no `start_state`. A stale pod never marks the run failed. `finally` skips `finish()`, `_auto_delete_execution`, `clear_workflow_trace_context` and `delete_by_execution_id` for a stopped run. The thought consumer and stream/queue are closed without a write. The `RecoveryRecordExistsError` arm (16759) is not changed.
7. `OwnershipLostError` stays non-retryable, so a node is not re-run after a refusal.

## Acceptance criteria

- AC1: At start and at resume the executor reads `recovery_generation` from the re-read row and holds it for the run; a child holds its root's generation.
- AC2: Each writer in point 3 and each step write in point 4 uses the guard with the held value when the executor owns the run. `abort` and `abort_state` never use the guard.
- AC3: Step-row writes in point 4 raise `OwnershipLostError` when the root row's generation differs from the held one, and write nothing. A child run under a root with a generation does not fail at its own steps when the generation is unchanged.
- AC4: After a refusal the executor ends the run and makes no further write to the execution, state or checkpoint rows. Tests: a refusal in the service, a refusal inside a node (including the wrapped form), and a refusal with two parallel nodes; a counter shows no write after the refusal, no FAILED state row and no `fail()`.
- AC5: A stopped run closes its stream or queue with no write, and skips trace-context clear and delete.
- AC6: A resume whose request generation differs from the row's refuses and writes nothing: no status change, no appended user message. A matching or absent request generation resumes as before.
- AC7: A run whose generation is unchanged behaves as before: same statuses, states and checkpoints.
- AC8: With the recovery flag off, no write carries a generation condition and no step check runs.
- AC9: The POST execution response does not contain `recovery_generation` (existing `exclude`, `workflow_executions.py:348`, stays).
- AC10: `poetry run make check-alembic` reports one head; no migration is added.
- AC11: Unit tests cover the writers, the carrier, the stop path, the resume check and the step check. PG race tests run locally with `TEST_LOCAL_PG_URL`; a failing test is compared with origin/main.

## Decisions

- Read the held generation from the re-read row at start and resume over taking it from the `codemie_enterprise` `held_generation` call: that package is outside this repo and its return type is unverified; the DB column is the stored truth
- Resume compares the row's generation with the generation the request was issued under, and refuses on mismatch over trusting the row alone — user
- Stopped flag set where the refusal is raised, before any failure handling, over setting it in the stream arm — user
- A stale pod never writes FAILED state or `fail()` over marking the run failed — user
- Held value None (NULL column) is passed on as is over skipping the guard: the 16778 guard lets a NULL row be written, and refuses once a generation appears
- One ownership object (held value plus stopped flag) over a branch at each writer site
- Optional ownership argument on `WorkflowExecutionService` over a required one: aborts run outside the executor and hold none
- Aborts (`abort`, `abort_state`) stay unguarded over guarding them: an abort must win over a stale or missing owner
- Step rows are guarded by a root-row lock check in the writer's session over a guarded insert/update variant per table: one helper, the form 16778 named
- A child execution holds and checks its root's generation over its own column: recovery records are root-only
- New `except OwnershipLostError` arm over reusing `_handle_task_exception`: that handler writes
- `RecoveryRecordExistsError` arm and 16759 code left unchanged over merging the two stop paths: 16759 has open review threads
- No generation 1 is written at start over writing it: 16778 decided "no generation 1 at start" — user
- `recovery_generation` stays out of the POST response over adding it — user

## Non-goals

- Writing generation 1 or any generation value at start or takeover; no use of `set_recovery_generation`.
- Adding `recovery_generation` to the POST execution response or any other response.
- Guarding `WorkflowExecutionTransition` (`record_transition` is non-raising by contract), `WorkflowExecutionStateThought`, `WorkflowUpdateOutputService`, `startup_recovery.py`, `hydrate_execution_cost`.
- Guarding the child-execution insert and the parent-row write in `create_workflow_execution`.
- Guarding abort paths.
- "Writes nothing more" covers the guarded tables only (execution, state, checkpoint rows), not transitions or thoughts.
- Changes to `codemie-enterprise`, the pin, the Redis recovery record, the SDK, UI or test harness.
- A new Alembic migration.
- Changes to 16759 code beyond the lines the held-generation read must touch.

## Risks

- Unverified: whether `TaskException` wraps the refusal on the node path; the three-way unwrap and the node test cover it.
- Unverified: what the resume claim carries and whether it holds the issue-time generation; if it carries none, the AC6 check has nothing to compare.
- Nothing writes a generation yet, so the column is NULL in practice. A later task that writes generation 1 after the executor's read would make a held None refuse its own run; that task must write before the read.
- Root-row lock wait on parallel nodes is unmeasured (p95 of `start_state` with 4 parallel nodes, flag on).
- A takeover in the same process as the stale run is unverified; the skip of trace-context clear and delete assumes it can happen.
- Two stop paths remain ("this pod must not write"): 16759's and this one. No owner is named for merging them.
- Tests that stub `write_checkpoints` or `update` (`test_checkpoint_execution.py:140,202`, `test_checkpoint_saver.py:110-180`) change with the switch.
- Transitions, thoughts, child insert and parent write stay unguarded with no follow-up owner.
