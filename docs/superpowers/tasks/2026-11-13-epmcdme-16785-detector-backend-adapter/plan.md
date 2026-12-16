# EPMCDME-16785 Backend Recovery Adapter Implementation Plan

> **For agentic workers:** Use superpowers:subagent-driven-development or superpowers:executing-plans task-by-task. Steps use `- [ ]`.

**Goal:** Implement `BackendRecoveryPort.list_recovery_candidates` / `mark_execution_recovering` against the 2.3.51 Protocol and make every listed status consumer treat `RECOVERING` as waiting.

**Architecture:** Status sets next to the enum; narrow candidate queries and a column-scoped mark writer on the models; the port only maps rows and runs DB work in `asyncio.to_thread`; a `CONCURRENTLY` partial index migration.

**Tech Stack:** Python, SQLModel/SQLAlchemy Core, Alembic, pytest(-asyncio).

**Spec:** `docs/superpowers/tasks/2026-11-13-epmcdme-16785-detector-backend-adapter/spec.md` (technical-analysis.md beside it).

## Global Constraints

- Repo root `/Users/oleg_sotnichenko/codemie-dev/codemie-16785`. Before tool runs: `export PATH="$(poetry env info -p)/bin:$PATH"`.
- Commit per task using the repository's existing convention; every subject starts with `EPMCDME-16785: `.
- Do not touch the enterprise package, `pyproject.toml` pin or `poetry.lock`. No UI/SDK/harness changes. Do not run the test-harness.
- Package speaks member names (`"IN_PROGRESS"`, `"RECOVERING"`); map with `WorkflowExecutionStatusEnum[name]` / `.name`.
- Status handling and the mark writer never depend on the recovery flag.
- Log class names only, never messages.
- PG tests: `export TEST_LOCAL_PG_URL=postgresql://postgres:password@127.0.0.1:5432/codemie_checkpoint_disposable`. If the DB is missing, create it once: `psql postgresql://postgres:password@127.0.0.1:5432/postgres -c "CREATE DATABASE codemie_checkpoint_disposable" -c "COMMENT ON DATABASE codemie_checkpoint_disposable IS 'codemie-checkpoint-tests-disposable'"` (fixture: `tests/codemie/workflows/test_checkpoint_postgres_concurrency.py:39`). A PG test that SKIPs does not count as run.

## Review Focus

- Several `IN_PROGRESS` steps (parallel branches): `running_step` = name of the one with latest `started_at` — test in Task 3.
- Duplicate `execution_id` rows (non-unique column): mark logs when `rowcount > 1` — test in Task 4.
- Mark with a lower target than the row's generation on `RECOVERING` returns False — test in Task 4.
- Empty candidate result returns `[]` and no step query is issued — test in Task 3.
- Unknown status string to `list_recovery_candidates` raises `ValueError` (no silent empty list) — test in Task 6.

---

### Task 1: Status sets and startup recovery

**Files:** Modify `src/codemie/core/workflow_models/workflow_execution.py:42-51`, `src/codemie/service/workflow_execution/startup_recovery.py:24`. Test: `tests/codemie/service/workflow_execution/test_startup_recovery.py`, new `tests/codemie/core/workflow_models/test_status_sets.py`.

**Produces:** module constants `ACTIVE_STATUSES: frozenset[WorkflowExecutionStatusEnum] = {IN_PROGRESS, RECOVERING}`, `TERMINAL_STATUSES = {SUCCEEDED, FAILED, ABORTED, INTERRUPTED}` in `workflow_execution.py`.

Test-first: yes — `test_status_sets` asserts exact members and that `NEEDS_TRIAGE`, `NOT_STARTED`, `AUTHENTICATION_REQUIRED` are in neither; `test_startup_recovery_leaves_recovering_rows_and_steps` (flag off) asserts no state/execution write for a `RECOVERING` parent.

- [ ] Write both tests; run `poetry run pytest tests/codemie/core/workflow_models/test_status_sets.py tests/codemie/service/workflow_execution/test_startup_recovery.py -v` — set test FAILS (import).
- [ ] Add the sets; `_TERMINAL_STATUSES` in startup recovery reads `TERMINAL_STATUSES` (same members, no behaviour change).
- [ ] Re-run: PASS. Commit.

### Task 2: Partial index migration (CONCURRENTLY)

**Files:** Create `src/external/alembic/versions/<rev>_workflow_recovery_candidates_index.py` (`down_revision = "c7d2e9a4b1f6"`). Test: new `tests/codemie/migrations/test_<rev>_recovery_candidates_index.py` (follow `test_c7d2e9a4b1f6_*.py` shape).

Index `ix_workflow_executions_recovery_candidates` on `workflow_executions (overall_status)`, `postgresql_where=text("parent_execution_id IS NULL AND recovery_generation IS NOT NULL AND overall_status IN ('IN_PROGRESS','RECOVERING')")`. Upgrade: inside `with op.get_context().autocommit_block():` call `op.create_index(..., postgresql_concurrently=True, if_not_exists=True)`. Downgrade: same block, `op.drop_index(..., postgresql_concurrently=True, if_exists=True)`. No `lock_timeout` statement for this step.

Test-first: yes — test asserts `down_revision == "c7d2e9a4b1f6"`, upgrade/downgrade use the autocommit block with `concurrently` and `if_not_exists`/`if_exists`, and the predicate text; when `TEST_LOCAL_PG_URL` is set, upgrade twice and downgrade twice are no-ops.

- [ ] Write test; run it — FAILS (module missing).
- [ ] Write migration; run test — PASS.
- [ ] `poetry run alembic heads` (repo's usual invocation) shows one head = new rev; confirm no other migration in `git diff origin/EPMCDME-16767_workflow-recovery-pod-loss --name-only -- src/external/alembic/versions` has `down_revision = "c7d2e9a4b1f6"`. Ignore the two heads vs `origin/main` (known). Commit.

### Task 3: Candidate queries on the models

**Files:** Modify `src/codemie/core/workflow_models/workflow_execution.py` (beside `get_in_progress_by_conversation_id` `:363` and in `WorkflowExecutionState`). Test: new `tests/codemie/core/workflow_models/test_recovery_candidates_query.py` (PG, `pg_engine`).

**Produces:**
- `WorkflowExecution.list_managed_roots(status: WorkflowExecutionStatusEnum) -> list[tuple[str, WorkflowExecutionStatusEnum, int]]` — `(execution_id, overall_status, recovery_generation)`; selects only these columns; `parent_execution_id IS NULL AND recovery_generation IS NOT NULL AND overall_status = :status`; no limit.
- `WorkflowExecutionState.latest_in_progress_step_names(execution_ids: list[str]) -> dict[str, str]` — one query, `status = IN_PROGRESS`, per `execution_id` the `name` with max `started_at`; returns `{}` without querying for an empty list.

Test-first: yes — PG tests: managed root IN_PROGRESS returned; child, unmanaged (null generation) root and other statuses excluded; RECOVERING call returns only RECOVERING managed roots; 150 rows all returned; two IN_PROGRESS steps → later `started_at` name; no IN_PROGRESS step → key absent; empty id list → `{}`.

- [ ] Write tests; run with `TEST_LOCAL_PG_URL` set — FAIL.
- [ ] Implement both classmethods (`get_session`, Core `select` of named columns).
- [ ] Run with `TEST_LOCAL_PG_URL` — PASS (not SKIP). Commit.

### Task 4: Column-scoped mark writer

**Files:** Modify `src/codemie/core/workflow_models/workflow_execution.py` (beside `set_recovery_generation` `:305`). Test: `tests/codemie/core/workflow_models/test_recovery_generation_guard.py` (PG; reuse `flag_on`/`flag_off`).

**Produces:** `WorkflowExecution.mark_recovering(execution_id: str, generation: int) -> bool`. One Core `UPDATE … SET overall_status=RECOVERING, recovery_generation=:g WHERE execution_id=:id AND recovery_generation IS NOT NULL AND ((overall_status=IN_PROGRESS AND recovery_generation < :g) OR (overall_status=RECOVERING AND recovery_generation <= :g))`. Writes those two columns only (like `set_recovery_generation`, no `update_date`). Returns `rowcount >= 1`; logs a warning with the execution_id when `rowcount > 1`. Flag-independent.

Test-first: yes — PG: IN_PROGRESS/g1 + target 2 → True, row RECOVERING/g2, then old owner `update_guarded(expected_generation=1)` refused with `OwnershipLostError` (**flag on**); RECOVERING/g2 target 2 → True, unchanged; IN_PROGRESS/g2 target 2 → False, unchanged; ABORTED → False; RECOVERING/g3 target 2 → False; null generation → False; missing id → False; two rows same execution_id → True and warning logged.

- [ ] Write tests; run with PG URL — FAIL.
- [ ] Implement; run — PASS. Commit.

### Task 5: Cost settle writes only tokens_usage

**Files:** Modify `src/codemie/core/workflow_models/workflow_execution.py` (peer of `write_checkpoints` `:242`), `src/codemie/service/workflow_service.py:494-498`. Test: `tests/codemie/service/test_workflow_service_cost_hydration.py`, PG case in `test_recovery_generation_guard.py`.

**Produces:** `WorkflowExecution.write_tokens_usage(self) -> None` — `UPDATE … SET tokens_usage WHERE id=self.id`, no `update_date`, no other column.

Test-first: yes — unit: `hydrate_execution_cost` on settle calls `write_tokens_usage` and not `update`; PG: load row IN_PROGRESS/g1, `mark_recovering(execution_id, 2)`, then `write_tokens_usage` on the stale object → row stays RECOVERING/g2 with the new tokens_usage.

- [ ] Write tests; run — FAIL.
- [ ] Implement writer; replace `execution.update(touch_timestamp=False)` in `hydrate_execution_cost`.
- [ ] Run unit + PG — PASS. Commit.

### Task 6: Port members on the 2.3.51 Protocol

**Files:** Modify `src/codemie/enterprise/workflow_recovery_service/port.py:83-90`. Test: `tests/enterprise/workflow_recovery_service/test_port.py` (`:66` turns green, `:75` changes).

**Consumes:** Task 3 and Task 4 methods.
**Produces:** `async list_recovery_candidates(self, status: Literal["IN_PROGRESS","RECOVERING"]) -> list[RecoveryCandidate]`; `async mark_execution_recovering(self, execution_id: str, reason: str, generation: int) -> bool` (`reason` unused, not stored). Both via `asyncio.to_thread`, deferred model imports (pattern `port.py:67,103`). Candidate: `RecoveryCandidate(execution_id=…, status=row_status.name, running_step=steps.get(id), generation=gen)`. Status not in the two names → `ValueError`.

Test-first: yes — `test_port_members_match_the_installed_package_protocol` is red today; new tests: candidates mapped from mocked model methods (status as name, running_step None when absent); mark delegates `(execution_id, generation)` and returns its bool; unknown status raises `ValueError`. Drop `mark_execution_recovering` from `test_mark_execution_members_still_raise` (`:75`); other stubs keep raising.

- [ ] Update/write tests; run `poetry run pytest tests/enterprise/workflow_recovery_service -v` — FAIL.
- [ ] Implement; run — PASS (incl. `test_bridge.py:154`, AC 12). Commit.

### Task 7: History formatter and view

**Files:** Modify `src/codemie/service/workflow_execution/workflow_execution_history_formatter.py` (`_get_completed_executions` ~:90-94), `src/codemie/service/conversation/history_materializer.py` (`:29`, `:131`, `:166`). Test: `tests/codemie/service/workflow_execution/test_workflow_execution_history_formatter.py`, `tests/codemie/service/test_history_materializer.py`.

Formatter: completed = `status not in ACTIVE_STATUSES and status != NOT_STARTED`. View: `_VISIBLE_WITHOUT_OUTPUT` includes `ACTIVE_STATUSES`; `_resolve_execution_output` returns `""` for status in `ACTIVE_STATUSES`; in `_get_execution_thoughts`, for a `RECOVERING` run a state with status `IN_PROGRESS` gets `interrupted=True`, `in_progress=False`; `execution_status` passes `RECOVERING` unchanged. No step-row writes.

Test-first: yes — formatter excludes a RECOVERING execution; view: RECOVERING run → empty output, visible, its IN_PROGRESS step interrupted, `execution_status == RECOVERING`; IN_PROGRESS run unchanged.

- [ ] Write tests; run — FAIL. Implement; run — PASS. Commit.

### Task 8: Abort reaches RECOVERING

**Files:** Modify `workflow_execution.py:363` (rename to `get_active_by_conversation_id`, filter `overall_status IN ACTIVE_STATUSES`), `src/codemie/service/workflow_execution/workflow_execution_service.py:290-303`. Test: `tests/codemie/service/workflow_execution/test_workflow_execution_service.py` (move patches to the new name; `grep -rn get_in_progress_by_conversation_id src tests` empty afterwards).

Test-first: yes — `abort_by_conversation_id` aborts a RECOVERING row (flag off); `abort` by execution id on a RECOVERING row sets ABORTED (flag off); PG test in Task 3's file: `get_active_by_conversation_id` returns IN_PROGRESS and RECOVERING, not ABORTED.

- [ ] Write tests; run — FAIL. Rename + filter + caller; run — PASS. Commit.

### Task 9: Manual resume refuses RECOVERING without a claim

**Files:** Modify `src/codemie/rest_api/routers/workflow_executions.py:495-499`. Test: tests that cover `proceed_if_refused` (locate with `grep -rn proceed_if_refused tests`).

`proceed_if_refused` returns `status not in ACTIVE_STATUSES or (status == IN_PROGRESS and not is_owned_by_running_pod(execution_id))`; update the comment. No other router change, no writer.

Test-first: yes — a refused claim on a RECOVERING row → resume refused (`_resume_refused`), `is_owned_by_running_pod` not consulted; IN_PROGRESS with no live owner and other statuses keep proceeding.

- [ ] Write tests; run — FAIL. Change predicate; run — PASS. Commit.

---

## Negative constraints

| Spec constraint | Honored by / no task violates |
|---|---|
| No `recovery_generation = 1` at root start (D6) | No task writes generation outside Task 4's mark |
| No launcher/claim/slots/`resume_locally` wiring | Task 9 changes only the predicate; `bridge.py` untouched |
| No `NEEDS_TRIAGE` writes or set membership | Task 1 test pins it in neither set |
| No second `IN_PROGRESS` writer | Task 4 writes RECOVERING only; Task 5 writes tokens_usage only |
| Abort-during-resume race not fixed here | `resume_locally.py` untouched |
| `hooks.py:37`, `workflow.py:1405`, `workflow_execution_service.py:39` not moved to sets | Task 8 edits only `abort_by_conversation_id` |
| No enterprise package/pin change; no UI/SDK/harness | No task touches them |
| `reason` not stored | Task 6 drops it |
| Status handling not flag-dependent; no write block during deploy | Tasks 1/7/8/9 flag-off tests; Task 2 CONCURRENTLY |
| Cost settle does not touch `update_date` | Task 5 writer |
