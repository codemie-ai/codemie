# Workflow recovery execution record (backend hooks) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** A root workflow execution gets a Redis recovery record at start, progress while running, and owner release at the end, through the package `WorkflowRecoveryService`.

**Architecture:** `bridge.py` keeps a module-level service holder. A new `hooks.py` wraps all package calls with fail-open handling. Hooks are called from `WorkflowExecutor.on_workflow_start`, the status writers and `finish_state` in `WorkflowExecutionService`, and the resume route.

**Tech Stack:** Python, FastAPI, pytest, codemie-enterprise (git ref of branch EPMCDME-16758).

**Spec:** `docs/superpowers/tasks/2026-11-12-16759-workflow-recovery-execution-record-backend/spec.md` (read Amendments A1, A2). Research: `technical-analysis.md` in the same folder.

Commit per task using the repository's existing convention.

## Global Constraints

- Do not change the package. Backend calls the package directly (D20), not through `BackendRecoveryPort`; do not change the port.
- Fail open: on `RecoveryRecordError` log ONE warning with execution id and exception class name only; never the Redis URL or password. Service None (flag off, open-source) returns at once; no `codemie:workflow:recovery:` keys.
- Root = `parent_execution_id is None`. Create and release hooks: roots only.
- No callers of claim, hand_over, hand_over_planned, operator_resume; no Postgres write; no `recovery_generation`; no registry (16735).
- Do not fix `finish()` overwriting `fail()`, `abort()` without a terminal guard, or single `active_sub_execution_id`.
- Package calls are sync and blocking: never call them from the event loop (create and progress run on worker threads; resume claim and record read in the route are the spec-fixed exception, run them via `run_in_threadpool`/`asyncio.to_thread`).
- New files carry the repo licence header. Follow `.ai-run/guides/testing/testing-patterns.md` and `quality-gates.md`.

## Review Focus

- Redis error during `create`: run goes on unmanaged, one warning, no URL/password (Task 2, 3).
- `abort()` on a row already SUCCEEDED/FAILED: hook uses the status just written; package refuses a second release (Task 4).
- Early return on an already ABORTED row calls no hook (Task 4).
- Parallel children progress on one root from several threads (Task 5).
- Evaluation runs and executor fallback never create a record (Task 3).

---

### Task 1: Pin codemie-enterprise to branch EPMCDME-16758

**Files:** Modify `pyproject.toml:57`, `poetry.lock` (codemie-enterprise block ~1702-1733).

Test-first: no — dependency pin, no behavior to test first.

- [ ] Change the `branch` value at `pyproject.toml:57` from `EPMCDME-16729` to `EPMCDME-16758`; keep the rest of the line. Run `uvx --from poetry==2.4.0 poetry lock` (only this command). Check `git diff --stat poetry.lock` and the diff: only the `codemie-enterprise` package block (version, `reference`, `resolved_reference`, possibly `content-hash`) may change; if other packages change, revert the lock and return the finding. Then install the package with the `enterprise` extra in the dev environment so later tasks import the new API; verify `python -c "from codemie_enterprise.workflow_recovery import WorkflowRecoveryService"`.

### Task 2: Service holder and fail-open hooks

**Files:**
- Modify: `src/codemie/enterprise/workflow_recovery_service/bridge.py:141-` (attach/detach).
- Create: `src/codemie/enterprise/workflow_recovery_service/hooks.py`
- Test: `tests/enterprise/workflow_recovery_service/test_hooks.py`

**Interfaces:**
- Produces in `bridge.py`: `get_workflow_recovery_service() -> WorkflowRecoveryService | None`; `attach_workflow_recovery` sets the module-level holder (besides `app.state`), `detach_workflow_recovery` clears it.
- Produces in `hooks.py` (all sync, never raise on `RecoveryRecordError`, return at once when service is None):
  - `create_record(execution_id: str) -> str` returns `"created" | "exists" | "unmanaged"` (error or no service = `"unmanaged"`).
  - `record_progress(execution_id: str) -> None` (calls `record_progress(execution_id, checkpoint=True)`).
  - `release_terminal(execution_id: str, status: str) -> None` (status SUCCEEDED/FAILED/ABORTED).
  - `release_interruption(execution_id: str) -> None`.
  - `manual_resume_claim(execution_id: str) -> str` returns `"applied" | "not_applied" | "unmanaged"` (error or no service = `"unmanaged"`).
  - `is_owned_by_running_pod(execution_id: str) -> bool` — reader per A1. Package has no public read method on the pinned ref (only `RecoveryRecordStore.get`, `record_store.py:74`, reached via private `service._store()`, `service.py:129`). This is the ONLY place that touches `_store()`: `rec = service._store().get(execution_id)`; True only when `rec` is a `RecoveryRecord` with `owner_pod_id` not None (None or `Malformed` = False); Redis error = warning, False.

- [ ] Write failing tests (mock service): holder set/cleared by attach/detach; each hook is a no-op returning the "unmanaged" value with service None; each forwards correct args to the mock; `RecoveryRecordError` side effect yields exactly one warning (`caplog`) containing the execution id and the class name and not a URL/password string; `is_owned_by_running_pod` true for owner set, false for owner None, false for no record, false plus warning on error.
- [ ] Run `pytest tests/enterprise/workflow_recovery_service/test_hooks.py -v`, expect FAIL.
- [ ] Implement per the Interfaces block.
- [ ] Re-run, expect PASS; also run `tests/enterprise/workflow_recovery_service/test_bridge.py` and `tests/codemie/rest_api/test_main_workflow_recovery.py`.

### Task 3: Create at normal start (manage_recovery)

**Files:**
- Modify: `src/codemie/workflows/workflow.py` (`create_executor` :134, `WorkflowExecutor.__init__` :330, `on_workflow_start` :1213); `src/codemie/rest_api/routers/workflow_executions.py` (normal-start branches :288-343).
- Test: `tests/codemie/workflows/test_workflow_recovery_create.py`; extend `tests/codemie/rest_api/routers/test_workflow_executions.py`.

**Interfaces:**
- Consumes: `hooks.create_record`.
- Produces: `WorkflowExecutor(..., manage_recovery: bool = False)` and `create_executor(..., manage_recovery: bool = False)` passing it through.

- [ ] Write failing tests: executor with `manage_recovery=True`, root, not resume: `create_record` called once with the execution id before the first step; `"created"` runs; `"exists"` runs no step (ALREADY_EXISTS: no second run); `"unmanaged"` runs. Default False (evaluation service path, executor fallback with no execution_id, resume), a child (`parent_execution_id` set): `create_record` never called. Route tests: both normal-start branches (background and streaming) pass `manage_recovery=True`; `workflow_evaluation_service.py:148` unchanged.
- [ ] Run to verify FAIL.
- [ ] Implement: the flag on executor and factory; `on_workflow_start` calls `create_record` on the worker thread for root, non-resume, flag True, and returns without running on `"exists"`; routes pass True.
- [ ] Run, expect PASS; run `tests/codemie/workflows/test_checkpoint_execution.py` as regression.

### Task 4: Release hooks in status writers

**Files:**
- Modify: `src/codemie/service/workflow_execution/workflow_execution_service.py` — `finish()` :367, `fail()` :120, `abort()` :195, `interrupt()` :299.
- Test: extend `tests/codemie/service/workflow_execution/test_workflow_execution_service.py` (new class `TestRecoveryRelease`).

**Interfaces:** Consumes `hooks.release_terminal`, `hooks.release_interruption`. Root check from the row's `parent_execution_id`.

- [ ] Write failing tests (patch hooks): `finish()` writing SUCCEEDED calls `release_terminal(id, "SUCCEEDED")`; `finish()` keeping AUTHENTICATION_REQUIRED calls `release_interruption`; `fail()` writing FAILED calls `release_terminal(id, "FAILED")`; `abort()` writing ABORTED calls `release_terminal(id, "ABORTED")` including when the row was SUCCEEDED/FAILED before and when the service holds no execution (non-owner pod); `interrupt()` writing INTERRUPTED calls `release_interruption`; `finish()`/`fail()`/`interrupt()` returning early on an ABORTED row call nothing; a child execution (parent id set) calls nothing in any writer.
- [ ] Run to verify FAIL.
- [ ] Implement: call the hook after the Postgres write on the path that wrote only, roots only. The cascade `_abort_active_sub_execution` children are not roots, so they call nothing.
- [ ] Run the whole test file, expect PASS.

### Task 5: Progress in finish_state (child resolves to root)

**Files:** Modify `workflow_execution_service.py:480` (`finish_state`); Test: same test file as Task 4 (class `TestRecoveryProgress`).

**Interfaces:** Consumes `hooks.record_progress`. Produces a private `_recovery_root_id()` on `WorkflowExecutionService` walking `parent_execution_id` to the root, cached on the instance.

- [ ] Write failing tests: root step completion calls `record_progress(root_id)` after the step write; a child's `finish_state` calls it with the ROOT id (two-level nesting); the parent walk runs once per instance (cache); two child services of one root on two threads both call with the root id; a hook failure never fails `finish_state`.
- [ ] Run to verify FAIL.
- [ ] Implement one call after the step write (outside the Postgres write path result; the package applies the throttle D8).
- [ ] Run, expect PASS.

### Task 6: Manual resume claim and 409

**Files:** Modify `src/codemie/rest_api/routers/workflow_executions.py` — `resume_workflow_execution` :380-461. Test: extend `tests/codemie/rest_api/routers/test_resume_workflow_execution.py`.

**Interfaces:** Consumes `hooks.manual_resume_claim`, `hooks.is_owned_by_running_pod`, `hooks.release_interruption`. Raises `ExtendedHTTPException` (`core/exceptions.py:44`, 409 precedent `service/mcp_config_service.py:626`) with message "execution is already owned by a running pod".

- [ ] Write failing tests (route via `httpx.AsyncClient`, patched `WorkflowExecutor`, patched hooks): claim `applied` runs the executor (both streaming and background) with `manage_recovery=False`; `not_applied` and `is_owned_by_running_pod` True returns 409 with body `error.message`, no executor created, row status unchanged; `not_applied` and not owned (no record) runs as today; owner read error (hook returns False after warning) runs as today; `unmanaged` runs as today; executor creation fails after `applied` calls `release_interruption(id)` and returns 500 as before.
- [ ] Run to verify FAIL.
- [ ] Implement: claim and owner read before the route's `try` (next to the 403 at :396), run in a thread; 409 raised there so it is not rewrapped as 500; release in the existing `except` only when the claim was applied.
- [ ] Run, expect PASS. Run `tests/codemie/rest_api/router_guards/test_openapi_snapshot.py` (baseline must not change; if it fails compare with origin/main before touching the baseline).

### Task 7: Real-Redis end-to-end and flag-off test

**Files:** Test: `tests/enterprise/workflow_recovery_service/test_execution_record_real_redis.py`; extend `tests/enterprise/workflow_recovery_service/test_hooks.py`.

Test-first: yes — the new tests fail until Tasks 2-4 are wired; they are the proof of the package contract.

- [ ] Real Redis (marker `real_redis`, opt-in `REQUIRE_REAL_REDIS=1`, pattern of `test_heartbeat_real_redis.py`: uuid-suffixed keys/pod ids, cleanup in `finally`): `create_record` -> `"created"`, record owner = pod A, generation 1; `release_terminal(id, "SUCCEEDED")` -> owner null, retention TTL set; claim from pod B afterwards not applied. Assert `lease_renewed_at` growth only if the lease loop can run without the registry (16735); otherwise skip that assertion with a comment.
- [ ] Unit test: with the flag off / `has_enterprise()` false / holder None, a full create-progress-release sequence through the hooks makes no Redis call and creates no `codemie:workflow:recovery:` key.
- [ ] Run unit part: `pytest tests/enterprise/workflow_recovery_service -v`, expect PASS; real-Redis part runs only when opted in.

## Spec coverage and negative constraints

- Service access, hooks, root test, create, resume, writers, progress, pin: Tasks 1-6. A1 reader: Task 2 (`is_owned_by_running_pod`) and Task 6. A2 (lease limitation): MR description only, no code task.
- negative-constraints: no caller of claim/hand-over/operator resume (hooks list has none); no Postgres write or `recovery_generation` (A1 replaces the column condition); no port or registry change; no fix of `finish`/`fail` overwrite, `abort` guard, single sub-execution id; no harness run; no OpenAPI baseline change; evaluation and fallback unmanaged (Task 3); package untouched. Each is honored by the tasks above and no task violates it.
