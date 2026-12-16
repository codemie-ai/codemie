# EPMCDME-16778 Write Guard by Recovery Generation — Implementation Plan

> **For agentic workers:** implement task by task. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Add `workflow_executions.recovery_generation`, a guarded single-`UPDATE` write, a compare-and-set for the column and a distinct `OwnershipLostError`. No writer uses them yet.

**Architecture:** All writes on `WorkflowExecution` go through one private statement builder. A `_DEDICATED_COLUMNS` constant keeps `checkpoints` and `recovery_generation` out of the normal full-row SET and out of the `save()` write. The guarded variants add the generation condition only when `is_workflow_recovery_enabled()` is true. `rowcount == 0` followed by an existence `SELECT` tells "refused" from "deleted".

**Tech Stack:** Python, SQLModel/SQLAlchemy, Alembic, PostgreSQL, pytest.

**Spec:** `docs/superpowers/tasks/2026-11-12-16778-recovery-generation-write-guard/spec.md`

## Global Constraints

- Repo `codemie`, branch `EPMCDME-16778`, base `origin/EPMCDME-16767_workflow-recovery-pod-loss`.
- Commit per task using the repository's existing convention (`EPMCDME-16778: <Imperative subject>`).
- Do not edit `finish`, `fail`, `abort`, `interrupt`, `finish_state`, `on_workflow_start` in `workflow_execution_service.py`. Do not edit the writers in `checkpoint_saver.py`. Do not call the new methods from any existing writer.
- Do not touch `pyproject.toml` / `poetry.lock`.
- Real-PostgreSQL tests use the `pg_engine` fixture from `tests/codemie/workflows/test_checkpoint_postgres_concurrency.py:38-78` (import it, as `test_checkpoint_response_contract.py:27` does). They skip without `TEST_LOCAL_PG_URL`.
- Flag read: lazy `from codemie.enterprise.workflow_recovery import is_workflow_recovery_enabled` inside the builder (as at `core/errors.py:823`). Tests patch `codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled`.

## Review Focus

- `expected_generation=None` with the flag on: accepted only on a null row (condition `IS NULL OR = NULL`). Task 2 test `test_none_expected_rejected_on_managed_row`.
- A row cleared to null, then a late `set_recovery_generation(id, N, N+1)`: refused (AC17). Task 3.
- The unguarded `update()` keeps today's behaviour exactly: no existence `SELECT`, `StaleDataError` on `rowcount == 0`. Task 1 keeps the existing `test_update_deleted_execution_still_raises` green.
- `write_checkpoints_guarded` on a stale writer: `checkpoints` unchanged. Task 2.
- The POST body keeps every key it has today, with the same JSON encoding of datetimes and nested models. Task 4.

---

### Task 1: Column, migration and dedicated columns

**Files:**
- Modify: `src/codemie/core/workflow_models/workflow_execution.py:157-225`
- Create: `src/external/alembic/versions/<rev>_add_workflow_execution_recovery_generation.py`
- Test: `tests/codemie/core/workflow_models/test_recovery_generation_guard.py` (new)

**Interfaces:**
- Produces: field `recovery_generation: Optional[int] = SQLField(default=None, nullable=True)`; module constant `_DEDICATED_COLUMNS = frozenset({"checkpoints", "recovery_generation"})`; private `_execute_write(self, values: dict[str, Any], *, guarded: bool, expected_generation: int | None = None) -> None`. It builds `sql_update(type(self)).where(id == self.id).values(**values)`. Unguarded: `rowcount == 0` raises `StaleDataError(f"Record {self.id} has been deleted")`, as today. Task 2 adds the guarded branch.

Test-first: yes — `update()` and `save()` from a copy with `recovery_generation = 99` leave the committed value (7) unchanged (pg_engine). Also a unit test: the compiled SET of `update()` has no `recovery_generation` and no `checkpoints`.

- [ ] Step 1: Write tests `test_update_does_not_write_recovery_generation`, `test_save_existing_does_not_write_recovery_generation`, `test_insert_writes_null_generation`, `test_update_set_excludes_dedicated_columns`. To set up the committed value 7, use a raw `UPDATE`.
- [ ] Step 2: Run `poetry run pytest tests/codemie/core/workflow_models/test_recovery_generation_guard.py -v`. Expected: FAIL (no attribute `recovery_generation`).
- [ ] Step 3: Add the field. Make `update` (lines 205-213) and `write_checkpoints` (217-225) build their values and call `_execute_write(..., guarded=False)`. `update` leaves out `{"id"} | _DEDICATED_COLUMNS`. The `save()` pin (line 193-194) calls `set_committed_value` for each column in `_DEDICATED_COLUMNS`.
- [ ] Step 4: Add the migration: `down_revision = "f0a1b2c3d4e5"`. Upgrade runs `op.execute("SET LOCAL lock_timeout = ...")` as in `b4c8e1f2a9d3_add_conversation_pause_tables.py:147`, then `op.add_column("workflow_executions", sa.Column("recovery_generation", sa.Integer(), nullable=True))`. Downgrade runs `op.drop_column`.
- [ ] Step 5: Run the new tests and `tests/codemie/workflows/test_checkpoint_postgres_concurrency.py`. Expected: PASS. Run `cd src/external/alembic && poetry run alembic heads` (one head: the new revision) and `make check-alembic`. Expected: pass.

### Task 2: OwnershipLostError and guarded writes

**Files:**
- Modify: `src/codemie/core/exceptions.py` (after line 130), `src/codemie/core/workflow_models/workflow_execution.py`
- Test: `tests/codemie/core/workflow_models/test_recovery_generation_guard.py`

**Interfaces:**
- Consumes: `_execute_write`, `_DEDICATED_COLUMNS` (Task 1).
- Produces:

```python
class OwnershipLostError(Exception):  # NOT a StaleDataError subclass
    RETRYABLE = False
    def __init__(self, execution_id: str, expected_generation: int | None): ...

def update_guarded(self, *, expected_generation: int | None, clear_generation: bool = False,
                   refresh: bool = False, validate: bool = True, touch_timestamp: bool = True) -> PostResponse
def write_checkpoints_guarded(self, *, expected_generation: int | None) -> None
```

`expected_generation` has no default. The guarded methods never read `self.recovery_generation`. The SET of `update_guarded` is the SET of `update`, plus `recovery_generation=None` when `clear_generation` is true. In the guarded branch, `_execute_write` adds `or_(col.is_(None), col == expected_generation)` only when the flag is on. On `rowcount == 0` it runs `select(id).where(id == self.id)` in the same session: a row is present → `OwnershipLostError`, no row → `StaleDataError`.

Test-first: yes — on a managed row (generation 5), `update_guarded(expected_generation=4)` raises `OwnershipLostError` and the row is unchanged.

- [ ] Step 1: Write the tests (pg_engine, flag patched on unless stated otherwise):
  - `test_current_generation_accepted` (AC4)
  - `test_stale_generation_rejected` (AC5): the error is `OwnershipLostError` and not a `StaleDataError`, and status and output are unchanged
  - `test_deleted_row_raises_stale_data_error` (AC6)
  - `test_copy_equal_to_row_with_n_minus_1_rejected` (AC15)
  - `test_none_expected_rejected_on_managed_row`
  - `test_null_row_accepted_flag_on` (AC11)
  - `test_clear_with_status_unmanages[flag_on, flag_off]` (AC8): a later guarded write with any value is accepted
  - `test_flag_off_where_has_no_generation_condition` (AC10): capture with `before_cursor_execute`, as in the concurrency test. The WHERE has only `id`. The SET equals the SET of `update`, plus `recovery_generation` only with the clear.
  - `test_checkpoints_guarded_stale_rejected`
  - `test_retry_policy_skips_ownership_lost` (AC16): `WorkflowRetryPolicy.custom_retry_on(OwnershipLostError("x", 1)) is False`
  - `test_race_two_sessions` (AC9): session B runs `UPDATE ... SET recovery_generation = 2` in an open transaction. Thread A runs `update_guarded(expected_generation=1)` and blocks. B commits after a `threading.Barrier` plus a short wait. A raises `OwnershipLostError`. Use the thread and Barrier pattern of `test_checkpoint_postgres_concurrency.py`.
- [ ] Step 2: Run the file. Expected: FAIL (ImportError `OwnershipLostError`).
- [ ] Step 3: Implement the error class and the two methods. Extend `_execute_write` with the guarded branch.
- [ ] Step 4: Run the file plus `tests/codemie/core/workflow_models` (the retry policy tests). Expected: PASS.

### Task 3: set_recovery_generation compare-and-set

**Files:**
- Modify: `src/codemie/core/workflow_models/workflow_execution.py`
- Test: `tests/codemie/core/workflow_models/test_recovery_generation_guard.py`

**Interfaces:**
- Consumes: `OwnershipLostError` (Task 2).
- Produces: `@classmethod set_recovery_generation(cls, id: str, expected_previous: int | None, generation: int | None) -> None`. It runs `UPDATE ... SET recovery_generation = :generation WHERE id = :id AND recovery_generation IS NOT DISTINCT FROM :expected_previous` (`col.is_not_distinct_from(expected_previous)`). The flag does not apply. Refused with the row present → `OwnershipLostError`, deleted row → `StaleDataError`. Nothing computes N+1.

Test-first: yes — `set_recovery_generation(id, 3, 4)` on a row cleared to null raises `OwnershipLostError`, and the value stays null.

- [ ] Step 1: Write the tests:
  - `test_set_from_null` (null → 1)
  - `test_set_then_new_accepted_old_rejected` (AC7: after setting N+1, `update_guarded(N+1)` is accepted and `update_guarded(N)` is rejected)
  - `test_set_stale_previous_rejected` and `test_set_on_cleared_row_rejected` (AC17)
  - `test_set_deleted_row_raises_stale_data_error`
  - `test_set_writes_only_generation` (the captured SET has one column)
- [ ] Step 2: Run. Expected: FAIL (no attribute).
- [ ] Step 3: Implement it. Reuse the existence check of `_execute_write` (factor it into `_raise_refused_or_deleted(session, id, expected)`).
- [ ] Step 4: Run the file. Expected: PASS.

### Task 4: Hide recovery_generation from the POST execution body

**Files:**
- Modify: `src/codemie/rest_api/routers/workflow_executions.py:343`
- Test: `tests/codemie/rest_api/routers/test_workflow_executions.py`

**Interfaces:**
- Consumes: field `recovery_generation` (Task 1).
- Produces: the route returns `jsonable_encoder(execution, exclude={"recovery_generation"})`. This is the same encoder FastAPI applies today to a route that has no `response_model`. So the other keys and their encoding stay the same. Do not add a `response_model`.

Test-first: yes — the POST `/v1/workflows/{id}/executions` response JSON has no `recovery_generation` key. Its key set equals `set(jsonable_encoder(execution)) - {"recovery_generation"}` for the mocked execution.

- [ ] Step 1: Write `test_create_execution_body_hides_recovery_generation`. Follow the existing POST tests in that file for the mocks.
- [ ] Step 2: Run it. Expected: FAIL (the key is present).
- [ ] Step 3: Change line 343.
- [ ] Step 4: Run it plus `tests/codemie/rest_api/routers/test_checkpoint_response_contract.py` and `tests/codemie/rest_api/router_guards/test_openapi_snapshot.py`. Expected: PASS with no baseline change (AC2).

---

## Negative-constraint pass

- No edit to the !4834 service functions or the `checkpoint_saver` writers: no task touches `workflow_execution_service.py` or `checkpoint_saver.py`.
- No writer moved onto the guard, and no generation 1 at start: the new methods have no callers, and `create_workflow_execution` is unchanged (an insert writes null, Task 1).
- No generation increase, Redis record, recovery table, takeover or thread kill: `set_recovery_generation` takes both values from its caller (Task 3).
- The guarded write never reads `self.recovery_generation`: `expected_generation` is required (Task 2, AC15 test).
- `OwnershipLostError` is not a `StaleDataError` subclass (Task 2 test).
- No `response_model` on the POST route, and no OpenAPI change (Task 4).
- One Alembic head on `f0a1b2c3d4e5`, no merge revision (Task 1).
- Pin unchanged: no task touches `pyproject.toml` or `poetry.lock`.
