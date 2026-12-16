# EPMCDME-16824 Backend adapter for claim and start — Implementation Plan

> **For agentic workers:** implement task by task, TDD. Steps use `- [ ]`.

**Goal:** `BackendRecoveryPort` serves the 16816 package: id-keyed slots, a status-conditional IN_PROGRESS write, a request-free executor start, `StartResult` answers.
**Architecture:** Registry gets an id-keyed slot API; `WorkflowExecution` gets two column-scoped conditional writes next to `mark_recovering`; the AUTOMATIC branch of `resume_locally` uses them around `prepare`; a new `automatic_resume.py` builds `prepare`/`start`; the port wires it all.
**Tech Stack:** Python 3.12, SQLModel/PG, pytest, codemie-enterprise 2.3.52.
**Spec:** `spec.md` (same dir). Research: `technical-analysis.md`.

## Global Constraints
- Commit per task using the repository's existing convention (`EPMCDME-16824: <subject>`).
- Do not touch `src/codemie/rest_api/routers/workflow_executions.py`, the abort path, the launcher, `mark_execution_triage`, or `workflows/workflow.py`.
- In `resume_locally.py` change only the AUTOMATIC branch; MANUAL/OPERATOR order, `_mark_in_progress`, `_restore_status` and their tests stay as they are (AC10).
- No generation change on the automatic path; no stored tokens; no semaphore.
- Real-PG tests: reuse `pg_engine` from `tests/codemie/workflows/test_checkpoint_postgres_concurrency.py:39` (`# noqa: F401` import); run with `TEST_LOCAL_PG_URL=postgresql://postgres:password@127.0.0.1:5432/codemie_checkpoint_disposable`.
- Unit tests: `poetry run pytest <path> -v`.

## Review Focus
- Two rows share an `execution_id` (not unique): conditional writes return `rowcount >= 1` and log a warning when > 1 (Task 3).
- Abort commits between the conditional write and a failing `prepare`: row stays ABORTED (Task 4, AC13).
- Duplicate `reserve_slot` for an id that is already *running* (not only pending) takes no second slot (Task 2).
- A start that fails after a launcher timeout leaves a pending slot: port calls `release_slot` on ERROR (Task 6).
- Owner removed from the workflow's project: no run, raise (Task 5, AC12).

---

### Task 1: Commit the enterprise pin
**Files:** `pyproject.toml:57`, `poetry.lock` (already changed in the working tree).
Test-first: no — dependency pin only; the protocol test in Task 6 exercises it.
- [ ] Verify `poetry run python -c "import codemie_enterprise.workflow_recovery.models as m; print(m.StartResult.STARTED)"` prints `started`, then commit only these two files: `EPMCDME-16824: Pin codemie-enterprise to EPMCDME-16816`.

### Task 2: Id-keyed slot API in the registry
**Files:** Modify `src/codemie/workflows/execution_registry.py:91-109`; Test `tests/codemie/workflows/test_execution_registry.py:171-219`.
**Produces:** `ExecutionRegistry.reserve_slot(execution_id: str, limit: int) -> bool`, `ExecutionRegistry.release_slot(execution_id: str) -> None`.
Test-first: yes — failing test `test_reserve_slot_is_idempotent_for_a_held_id` in `test_execution_registry.py` (replaces :171-219), fails with AttributeError until `reserve_slot` exists. It and its siblings assert: `reserve_slot` returns True under the limit, True with `count()` unchanged for an id pending **or** running (inside `run(id)`), False at the limit; `release_slot` is a no-op for an unknown id, a second call, and after `run()` converted the reservation; a run's slot is gone after `run()` exits.
- [ ] Replace the tests at :171-219 with the above (keep the race test, adapted). Run, expect FAIL (no attribute).
- [ ] Replace `reserve`/`release` (no `src` callers) with the id-keyed pair. "Holds a slot" = `id in self._pending or id in self._runs.values()`. Remove `Reservation` if unused. Works when disabled (as today).
- [ ] Run the registry test files (`test_execution_registry.py`, `test_execution_registry_run_method.py`); PASS. Commit.

### Task 3: Column-scoped conditional status writes
**Files:** Modify `src/codemie/core/workflow_models/workflow_execution.py` (next to `mark_recovering`, :383); Test `tests/codemie/core/workflow_models/test_recovery_generation_guard.py` (real PG, where `mark_recovering` tests live).
**Produces:**
- `WorkflowExecution.mark_in_progress_from_recovering(execution_id: str, generation: int) -> bool` — `UPDATE ... SET overall_status='IN_PROGRESS', update_date=now WHERE execution_id=:id AND overall_status='RECOVERING' AND recovery_generation=:g`.
- `WorkflowExecution.revert_in_progress_to_recovering(execution_id: str, generation: int) -> bool` — mirror: `SET overall_status='RECOVERING' WHERE ... overall_status='IN_PROGRESS' AND recovery_generation=:g`.
Both: write only status + update date, never the generation, not flag-gated; return `rowcount >= 1`, `logger.warning` when `rowcount > 1` (mirror `mark_recovering`).
Test-first: yes — failing PG test `test_mark_in_progress_from_recovering_applies_only_to_recovering_at_generation` (parametrized) plus `test_revert_in_progress_to_recovering_keeps_aborted`, appended after the `mark_recovering` tests in `test_recovery_generation_guard.py`; fail with AttributeError until the classmethods exist. They assert: RECOVERING@g → True, row IN_PROGRESS, generation g; each of SUCCEEDED/FAILED/ABORTED/NEEDS_TRIAGE/IN_PROGRESS@g and RECOVERING@g+1 → False, row unchanged; revert: IN_PROGRESS@g → RECOVERING; ABORTED@g → False, stays ABORTED.
- [ ] Write the tests with `_insert`/`_read` helpers as in `test_resume_locally.py:328-346`; run, FAIL. Implement; run, PASS. Commit.

### Task 4: AUTOMATIC order in `resume_locally`
**Files:** Modify `src/codemie/service/workflow_recovery/resume_locally.py:135-178` (AUTOMATIC branch only); Test `tests/codemie/service/workflow_recovery/test_resume_locally.py` (mocks :123-144, :373; PG section :353+).
**Consumes:** Task 3 methods.
Behaviour for `source is AUTOMATIC` (spec Behaviour 4): skip `set_recovery_generation`; `ownership = Ownership(held=held_generation, root_execution_id=execution_id)`; call `mark_in_progress_from_recovering(execution_id, held_generation)` **before** `prepare`; False → `NOT_APPLIED "status_changed"`, `prepare`/`start` not called; True → `written = True`, then `prepare`, `executor.progress_written = True`, `start`. On a failure after the write: `revert_in_progress_to_recovering(execution_id, held_generation)` (exceptions logged via `_warn`) instead of `_restore_status`; keep the `find_refusal` → `NOT_APPLIED "ownership_lost"` mapping. Do not call `_mark_in_progress` on this path.
Test-first: yes — failing test `test_automatic_not_applied_write_builds_no_executor` in `test_resume_locally.py` (next to the AUTOMATIC mock tests at :123-144) fails today because the AUTOMATIC path calls `prepare` and `set_recovery_generation`; PG test `test_automatic_abort_between_write_and_failing_prepare_stays_aborted` (PG section :353+) fails today because `_restore_status` writes RECOVERING over ABORTED. Full set:
- mocks: AUTOMATIC with write False → `NOT_APPLIED`, reason `status_changed`, `prepare`/`start` not called, `set_recovery_generation` not called; write True → `STARTED`, call order write → prepare → start; prepare raises → ERROR and revert called, `_restore_status` not called; existing MANUAL/OPERATOR tests unchanged and green.
- PG (AC1/AC4): RECOVERING@g → STARTED, row IN_PROGRESS@g, then `Ownership(held=g).write_row(row)` is accepted.
- PG (AC2/AC3): ABORTED@g (abort committed after the claim) and NEEDS_TRIAGE@g → NOT_APPLIED, row unchanged.
- PG (AC13): `prepare` stub runs `WorkflowExecutionService`-style abort (plain update to ABORTED) then raises → ERROR, row stays ABORTED.
- [ ] Write tests, run, FAIL. Implement. Run the whole test file, PASS. Commit.

### Task 5: Request-free callbacks in `automatic_resume.py`
**Files:** Create `src/codemie/service/workflow_recovery/automatic_resume.py`; Test `tests/codemie/service/workflow_recovery/test_automatic_resume.py`.
**Produces:** `build_callbacks(execution_id: str) -> tuple[Callable[[Ownership], WorkflowExecutor], Callable[[WorkflowExecutor], None]]`.
- `prepare(ownership)`: load execution (`WorkflowService.find_workflow_execution_by_id`) and workflow config (`execution.workflow_id`); owner via `resolve_trigger_user(execution.created_by.user_id)` (deferred import; missing `created_by` or None user → raise); `Ability(user).can(Action.READ, workflow_config)` else raise; AUTONOMOUS mode → raise (copy the rule at `workflow_executions.py:429-438`); `create_request_summary` and `set_disable_prompt_cache` default as at `:456-466`; `WorkflowExecutor.create_executor(workflow_config, user_input=None, user=user, resume_execution=True, execution_id=execution_id)` — no headers, no files.
- `start(executor)`: daemon `threading.Thread` running `executor.stream()`, `finally: execution_registry.release_slot(execution_id)` (call the registry directly, not the port).
- Generation: the executor re-reads the row at start (`workflow.py:1346`), which holds g after the write; `create_executor` takes no ownership argument, so spec Behaviour 6's fallback applies — no change to `workflow.py`.
Test-first: yes — failing test `test_prepare_refuses_owner_without_read_access` in the new `test_automatic_resume.py` fails with ImportError until the module exists. The file also asserts: owner without READ → raises, `create_executor` not called (AC12); AUTONOMOUS → raises; inactive/missing owner → raises; `test_prepare_builds_executor_that_resumes_from_checkpoint` (AC6, continue-from-checkpoint half): `create_executor` called once with `resume_execution=True`, `user_input=None`, `execution_id=<id>` and no headers/files, which is what makes `on_workflow_start` (`workflow.py:1343-1344`) pass `inputs=None` so LangGraph resumes from the last checkpoint; `start` with a stub executor whose `stream` raises still frees a pending slot (`registry.count()` back to 0) (AC6). The end-to-end proof of AC6 (continue after the last completed step, re-run of the running step, normal final status) is the multipod demo (`docker/multipod/README.md:63-94`), run by the flow's verification stage.
- [ ] Write tests, run, FAIL. Implement. PASS. Commit.

### Task 6: Port contract
**Files:** Modify `src/codemie/enterprise/workflow_recovery_service/port.py` (module docstring, :36-51, :71-79, :117-137); Test `tests/enterprise/workflow_recovery_service/test_port.py` (:69, :98, :172-247).
**Consumes:** Task 2, Task 4, Task 5.
- `reserve_slot(execution_id) -> bool` / `release_slot(execution_id) -> None`: delegate to `execution_registry` with `config.WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD`.
- `is_draining() -> False`.
- `async resume_locally(execution_id, generation) -> StartResult`: remove `_resume_semaphore` and `CallbacksFactory`; `prepare, start = automatic_resume.build_callbacks(execution_id)` via a deferred import inside the method; `await asyncio.to_thread(service.resume_locally, ..., ResumeSource.AUTOMATIC, prepare, start, held_generation=generation)`; STARTED → `StartResult.STARTED`, NOT_APPLIED → `StartResult.NOT_APPLIED`, ERROR → `self.release_slot(execution_id)` then raise `RuntimeError` (plan note: slot after a timed-out build). `bridge.py`/`hooks.py` construct `BackendRecoveryPort()` unchanged.
Test-first: yes — failing test `test_port_members_match_the_installed_package_protocol` (`test_port.py:98`) already fails against 2.3.52 (no `reserve_slot`/`release_slot`), and new `test_resume_locally_returns_start_result` (replaces the None-mapping tests at :172-247) fails because the port returns None. Full set: protocol-signature test (:98) passes against 2.3.52; `is_draining()` is False (replace :69); `reserve_slot`/`release_slot` delegate with the config limit; resume returns `StartResult.STARTED`/`NOT_APPLIED`; ERROR raises and releases the slot; no semaphore (delete :221 test, add one that 6 concurrent calls are not serialised); `is_execution_live` False for an id with only a pending slot, True inside `registry.run(id)` (AC8). AC11 is already covered by `test_bridge.py:82` and `:292` — keep them green.
- [ ] Write tests, run, FAIL. Implement. Run `tests/enterprise/workflow_recovery_service/` and `tests/codemie/service/workflow_recovery/`, PASS. Commit.

## Negative-constraint pass
- Router untouched — Task 5 copies the checks instead of extracting (spec Decision AR-1); no task edits the router.
- MANUAL/OPERATOR unchanged — Task 4 limits edits to the AUTOMATIC branch; `_mark_in_progress`/`_restore_status` untouched.
- No generation change / no `set_recovery_generation` on AUTOMATIC — Tasks 3, 4.
- No semaphore — Task 6 removes it.
- No stored tokens, no triage for token workflows — Task 5 passes no headers/tokens.
- No launcher/claim/check-order/backoff/drain/detector change — no task touches the package or `is_draining` beyond `False`.
- No abort-path or `mark_execution_triage` change — none touched.
- `bridge.py` passes nothing new — Task 6 default factory.
- No `workflow.py` change — Task 5 uses the re-read fallback.
