# EPMCDME-16778 — Write guard by recovery generation (guard core)

Base branch: `EPMCDME-16767_workflow-recovery-pod-loss` (stacked). Story: `story.md` (narrowed by the user decisions below).

## Intent

A stale executor must be refused by the database itself, inside the write (D1). This task gives the
platform the means: the column `recovery_generation`, one guarded write that compares the generation
inside a single `UPDATE`, a distinct "ownership lost" error, and set/clear operations. No writer uses
the guard yet; EPMCDME-16779 converts the writers and adds the executor stop.

## Behaviour

- **Column.** Nullable integer `recovery_generation` on `workflow_executions`; managed = not null (D12).
  New Alembic version on top of the single head `f0a1b2c3d4e5`; downgrade drops the column.
- **Normal writes never touch it.** `WorkflowExecution.update` today SETs every column from the
  in-memory copy (`workflow_execution.py:205-209`); it must leave `recovery_generation` out, as it
  leaves out `checkpoints`. `save()` on an existing row pins it as committed, as it pins `checkpoints`
  (`workflow_execution.py:193-194`). An insert writes null.
- **Guarded write.** Same column set as `update` (and a checkpoint-only variant, as `write_checkpoints`),
  plus the generation the writer holds, given as a required keyword argument `expected_generation` with
  no default; the guarded write never reads `self.recovery_generation` (every writer re-reads the row
  before it writes, `workflow_execution_service.py:583-586`, so that value is always the committed one).
  Flag on: one `UPDATE ... WHERE id = :id AND (recovery_generation
  IS NULL OR recovery_generation = :expected)`. Flag off, or no `features:workflowRecovery` component
  (`is_workflow_recovery_enabled()`, `enterprise/workflow_recovery.py:20-27`, read per call): the same
  statement as `update`, no generation condition.
- **Errors.** `rowcount == 0` → check whether the row exists: present → new `OwnershipLostError`
  (in `core/exceptions.py`, not a `StaleDataError` subclass, with `RETRYABLE = False` so
  `WorkflowRetryPolicy.custom_retry_on` does not re-run the node, `workflow_models.py:347-369`); absent → today's
  `StaleDataError("Record {id} has been deleted")`.
- **Clear.** The guarded write can set `recovery_generation` to null in the same statement as the
  caller's status change; from then on the row is unmanaged.
- **Set.** `set_recovery_generation(id, expected_previous, generation)` writes only that column, one
  `UPDATE ... WHERE id = :id AND recovery_generation IS NOT DISTINCT FROM :expected_previous`; refused
  with the row present → `OwnershipLostError`; deleted row → today's error. The caller supplies both
  values; nothing here computes N+1.
- **POST response.** `POST /v1/workflows/{id}/executions` returns the raw model (`workflow_executions.py:343`);
  its body must not carry `recovery_generation`. Other keys stay as today.

## Acceptance criteria

1. Migration applied: `workflow_executions.recovery_generation` exists, nullable integer, existing rows null; downgrade removes it (story AC1).
2. `recovery_generation` is in no API response model and not in the OpenAPI baseline (story AC2).
3. The `POST /v1/workflows/{id}/executions` body has no `recovery_generation` key and keeps all other keys; a test asserts it.
4. Managed row, writer holds the current generation: guarded write is accepted and the row has the new values (story AC3).
5. Managed row, stale writer: row unchanged, caller gets `OwnershipLostError`, not `StaleDataError` (story AC4).
6. Deleted row: guarded write raises today's `StaleDataError`, not ownership lost (story AC5).
7. After setting generation N+1, a writer with N+1 is accepted and a writer with N is rejected (story AC6).
8. A guarded write that clears the generation together with a status change leaves the row unmanaged, with the flag on and with the flag off; a later guarded write is accepted as for an unmanaged row.
9. Race on real PostgreSQL, two sessions: B raises the generation in an open transaction, A issues its guarded write with the old value (blocks), B commits, A is rejected with `OwnershipLostError` (story AC8).
10. Flag off, or no flag component: the guarded write has no generation condition in its WHERE; its SET is that of `update`, plus `recovery_generation = NULL` when the caller asks for the clear (story AC12, AC15).
11. Flag on, row with null generation (incl. rows written before this task): guarded write accepted as today (story AC13, AC14).
12. `update()` from a stale in-memory copy (other generation) does not change `recovery_generation`; same for `save()` on an existing row.
13. Alembic has one head; `make check-alembic` passes.
14. The diff contains no generation increase, no Redis record write, no table `workflow_execution_recovery`, no takeover change (story AC16).
15. A copy whose `recovery_generation` equals the row (N), called with `expected_generation` = N-1, raises `OwnershipLostError` and leaves the row unchanged.
16. `WorkflowRetryPolicy.custom_retry_on(OwnershipLostError(...))` is False.
17. `set_recovery_generation` with a stale `expected_previous` (incl. a row already cleared to null) leaves the row unchanged and raises `OwnershipLostError`.

## Non-goals

- Executor stop on rejection (story "Rejection stops the stale executor" ACs) — moved to EPMCDME-16779.
- Moving the status, step, progress and checkpoint writers onto the guard (story NG1).
- Writing generation 1 at execution start — 16779.
- The carrier of the held generation (taken at execution start or takeover and passed through `WorkflowExecutionService` and `CheckpointSaver`) — 16779.
- Edits to the service functions !4834 changes (`finish`, `fail`, `abort`, `interrupt`, `finish_state`, `on_workflow_start`).
- Generation increase, Redis recovery record, takeover and claim (story NG2).
- Thread kill from outside (story NG3).
- Any change to the `codemie-enterprise` pin (`pyproject.toml`, `poetry.lock`).

## Decisions

- Executor stop path moved to EPMCDME-16779 over doing it here; the MR records it as a deviation — user
- Keep the distinct ownership-lost error in this task over moving it with the stop path — user
- Writers stay on today's writes over converting them now — user
- No generation 1 at start over writing it at execution start — user
- `update()` and `save()` never write `recovery_generation` over writing the in-memory value — user
- Remove the column from the POST execution body, with a test, over leaving the raw model as is — user
- Keep the column out of all response models and the OpenAPI baseline over exposing it — user
- Leave the `codemie-enterprise` pin as is over moving it — user
- One Alembic head, new version on `f0a1b2c3d4e5`, over a merge revision — user
- Flag off, missing component and null row give no generation condition over a guard always on — user
- Race test on real PostgreSQL with `pg_engine` / `TEST_LOCAL_PG_URL` over a mocked race — user
- Condition `recovery_generation IS NULL OR = :expected` over `IS NOT DISTINCT FROM :expected` — a null row stays writable for every writer (AC8, AC11)
- Follow-up existence `SELECT` after `rowcount == 0` over a `RETURNING`/CTE single-statement form to tell deleted from refused — simplest
- `OwnershipLostError` as a new class in `core/exceptions.py` over a `StaleDataError` subclass — no existing `except StaleDataError` catches it by accident
- Hide the field in the POST body only over adding a `response_model` to the route — no OpenAPI or body-shape change
- A guarded checkpoint-only variant too over the full-row write only — same row, 16779 needs it for `CheckpointSaver`
- `set_recovery_generation` as a compare-and-set on `id` and `expected_previous` over an unconditional set — the generation cannot go back and a cleared row cannot be re-managed by a late set
- `expected_generation` required with no default over a default from `self.recovery_generation` — a value from the re-read row makes the guard a no-op
- `OwnershipLostError` with `RETRYABLE = False` over the default retryable class — a refused write must not re-run the node
- Guard for step rows, step inserts and child-execution rows is EPMCDME-16779's over a parent-guard helper here, by the parent-row form of `startup_recovery.py:65` (lock the root execution row, compare the generation), raising the same `OwnershipLostError`

## Constraints and risks

- `core/` already imports `codemie.enterprise` lazily (`core/errors.py:823`); the flag read in the guarded write uses a lazy import inside the function, so that no import cycle appears.
- `make check-alembic` compares with `origin/main`, not the S1 base; also run `alembic heads` against the S1 branch.
- The existence check runs after the refused `UPDATE`; a row deleted in between is reported as deleted (acceptable).
- The migration sets `SET LOCAL lock_timeout` before `op.add_column`, as `b4c8e1f2a9d3` does, so a rolling deploy does not queue table access behind the `ALTER`.
- AC9 relies on READ COMMITTED; under REPEATABLE READ the stale writer gets a serialization error instead (row still unchanged).
