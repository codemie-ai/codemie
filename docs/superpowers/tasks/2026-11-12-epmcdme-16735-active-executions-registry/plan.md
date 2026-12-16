# EPMCDME-16735 Active Executions Registry — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:subagent-driven-development or superpowers:executing-plans. Steps use `- [ ]`.

**Goal:** In-memory, per-process registry of root workflow runs with capacity check, slot reservation and live lookup, exposed through the backend recovery port.
**Architecture:** New singleton `codemie.workflows.execution_registry`; `_execute_workflow_stream` wraps its whole body in `registry.run(...)`; `BackendRecoveryPort` reads it; the bridge enables it once at the start-up flag read.
**Tech Stack:** Python, `threading.Lock`, `contextvars.ContextVar`, pytest.
**Spec:** `docs/superpowers/tasks/2026-11-12-epmcdme-16735-active-executions-registry/spec.md` (read Design before any task).

Commit per task using the repository's existing convention.

## Global Constraints

- No change in `codemie-enterprise`; the package lease-loop contract stays as is (sync, returns bool, exception = not live).
- Registry: memory only, no I/O, no Redis/DB writes, no blocking under the lock; no expiry, timeout, watchdog or thread stop.
- No launch path calls `reserve`; normal starts and resumes are never refused.
- Per-run flag read at `workflow.py:1141` is untouched; the registry never reads the flag per run.
- Logs name settings, never values.
- If a test fails, compare with `origin/main` before calling it pre-existing.

## Review Focus

- Reused `producer_executor` thread after a set-up failure: next root run must be counted (Task 2 test).
- Exception inside `is_execution_live` would be swallowed by the lease loop: port must never raise (Task 3 test).
- Release of an already converted reservation must not drop the run's entry (Task 1 test).
- Two runs of one id: id stays live until the second ends (Task 1 test).
- Bridge start failure must leave counting on (Task 4 test).

---

### Task 1: ExecutionRegistry module

**Files:** Create `src/codemie/workflows/execution_registry.py`; Test `tests/codemie/workflows/test_execution_registry.py`

**Interfaces — Produces:**
```python
@dataclass(eq=False) class RunHandle: execution_id: str
@dataclass(eq=False) class Reservation: execution_id: str   # identity-compared
class ExecutionRegistry:
    def set_enabled(self, enabled: bool) -> None
    @property enabled -> bool
    def run(self, execution_id: str) -> ContextManager[None]
    def reserve(self, execution_id: str, limit: int) -> Reservation | None
    def release(self, reservation: Reservation) -> None
    def count(self) -> int
    def is_live(self, execution_id: str) -> bool
    def has_capacity(self, limit: int) -> bool
execution_registry: ExecutionRegistry   # module singleton, disabled by default
```

State under one lock: `_runs: dict[RunHandle, str]`, `_pending: dict[str, Reservation]`. `_has_room(limit)` = `len(_runs)+len(_pending) < limit`, shared by `reserve` and `has_capacity`. Module `ContextVar[RunHandle | None]` (default `None`) is the nesting marker. `run()`: disabled or marker set -> yield, no-op. Else under lock: pop `_pending[id]` if present (conversion, count unchanged), add handle; set marker; yield; on exit remove entry in one `try`, reset token in a second `try` (spec Design order). `reserve` refuses (None) when no room or id already pending. `release` removes only if `_pending.get(id) is reservation`; else no-op. `reserve` works regardless of `enabled` (its only caller is recovery). Docstring of `reserve`: caller must `release` in `finally`.

- [ ] **Step 1: Write failing tests** — each on a fresh `ExecutionRegistry()` with `set_enabled(True)`:
  - `test_run_counts_and_is_live` — inside `run("e1")`: `count()==1`, `is_live("e1")`; after: `count()==0`, `not is_live("e1")`, `not is_live("unknown")`.
  - `test_disabled_run_is_noop` — default registry: inside `run`, `count()==0`.
  - `test_nested_run_not_counted` — `run("p")` then inner `run("c")`: `count()==1`, `not is_live("c")`.
  - `test_duplicate_id_counts_twice` — two threads in `run("e1")` (barrier): `count()==2`; after one exits `is_live("e1")`; after both, not.
  - `test_exit_on_exception_removes_entry_and_marker` — raise inside `run`; then a new `run("e2")` on the same thread is counted (`count()==1`).
  - `test_concurrent_50_runs` — 50 threads enter/exit with a sampler thread; sampled counts in `[0,50]`; final `count()==0`.
  - `test_has_capacity_strict` — 4 runs, limit 5 -> True; 5 runs -> False.
  - `test_reserve_counts_converts_releases` — `r=reserve("x",5)`: `count()==1`, `not is_live("x")`; `run("x")` inside: `count()==1`, `is_live("x")`; `release(r)` after conversion leaves count unchanged; idle `release(r2)` lowers by 1; second `release(r2)` no-op.
  - `test_reserve_refused_at_limit_and_duplicate` — count 5 / limit 5 -> None; second `reserve("x",5)` while pending -> None; `release` of a foreign `Reservation("x")` object is a no-op.
  - `test_reserve_race_one_winner` — count 4, limit 5, two threads reserve different ids via barrier: exactly one non-None.
- [ ] **Step 2:** `poetry run pytest tests/codemie/workflows/test_execution_registry.py -v` -> FAIL (import error).
- [ ] **Step 3:** Implement the module as above.
- [ ] **Step 4:** Same command -> PASS.

Test-first: yes — `test_run_counts_and_is_live` fails with ImportError of `codemie.workflows.execution_registry`.

### Task 2: Count every run in `_execute_workflow_stream`

**Files:** Modify `src/codemie/workflows/workflow.py:967-1062`; Test `tests/codemie/workflows/test_execution_registry_run_method.py`

**Consumes:** `execution_registry.run(execution_id)` from Task 1.

Make `with execution_registry.run(self.execution_id):` the first statement of `_execute_workflow_stream` (before `set_current_user` at :983); the existing body moves one indent level in, unchanged. No launcher edits.

- [ ] **Step 1: Write failing tests** (registry singleton enabled via fixture, reset after; executor built as in `tests/codemie/workflows/test_auto_delete_execution.py`, graph run patched to record `execution_registry.count()`/`is_live(id)` mid-run):
  - `test_stream_counts_run` and `test_stream_to_client_counts_run` — mid-run `count()==1`, `is_live`; after `count()==0`.
  - `test_entry_removed_on_error_and_interrupt` — graph raises `Exception` / `InterruptedException`: after, `count()==0`.
  - `test_setup_failure_releases_and_thread_reusable` — patch `set_current_user` to raise; after, `count()==0`; a second run on the same thread is counted mid-run.
  - `test_sub_workflow_child_not_counted` — parent graph calls a child executor's `stream()` (pattern of `tests/codemie/workflows/nodes/test_sub_workflow_node.py`): child-time `count()==1`.
  - `test_flag_off_no_entry` — registry disabled: mid-run `count()==0`.
  - `test_unread_streaming_response_no_entry` — call `_serve_workflow_stream` (`rest_api/routers/utils.py:229`) and do not iterate the body: `count()==0`, `stream_to_client` not called.
- [ ] **Step 2:** run the new file -> the counting tests FAIL (`count()==0` mid-run).
- [ ] **Step 3:** Add the `with` block.
- [ ] **Step 4:** run the new file plus `tests/codemie/workflows/test_workflow_current_user_context.py test_auto_delete_execution.py test_checkpoint_execution.py tests/codemie/workflows/nodes/test_sub_workflow_node.py` -> PASS.

Test-first: yes — `test_stream_counts_run` fails: mid-run count is 0.

### Task 3: Port members `has_local_capacity` and `is_execution_live`

**Files:** Modify `src/codemie/enterprise/workflow_recovery_service/port.py:15,37-38` (+ new method); Test `tests/enterprise/workflow_recovery_service/test_port.py:32-37`

`has_local_capacity()` returns `execution_registry.has_capacity(config.WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD)` (setting read per call). New `is_execution_live(self, execution_id: str) -> bool` returns `bool(execution_registry.is_live(execution_id))`; catch nothing it cannot raise — lookup is a dict check under the lock. Update the module docstring (pod_id no longer the only real member). Other stubs still raise.

- [ ] **Step 1:** Replace the test at `test_port.py:32-37` with: `test_has_local_capacity_count_below_limit` (patch limit 2: 1 run -> True, 2 runs -> False; set limit 3 without restart -> True); `test_is_execution_live` (live id True, unknown False, never raises for `""`); keep `is_draining` and async stubs asserting `WorkflowRecoveryNotImplementedError`.
- [ ] **Step 2:** `poetry run pytest tests/enterprise/workflow_recovery_service/test_port.py -v` -> FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Same command plus `test_bridge.py` -> PASS.

Test-first: yes — `test_has_local_capacity_count_below_limit` fails with WorkflowRecoveryNotImplementedError.

### Task 4: Enable registry at start-up, WORKERS warning, limit note

**Files:** Modify `src/codemie/enterprise/workflow_recovery_service/bridge.py:141-145`, `src/codemie/configs/config.py:614`; Test `tests/enterprise/workflow_recovery_service/test_bridge.py`

New `enable_execution_registry(enabled: bool) -> None` in `bridge.py`: `execution_registry.set_enabled(enabled)`; when `enabled and config.WORKERS > 1` log one warning that `WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD` is counted per process (no values). `attach_workflow_recovery` reads the flag into a local, calls the helper, then `start_workflow_recovery(flag)`. Add a comment above `config.py:614`: every root run counts (user runs and each evaluation item); a pod at or above the limit claims nothing; recovery waits until some pod drops below it.

- [ ] **Step 1:** Tests: `test_attach_enables_registry_even_if_start_fails` (flag on, `start_workflow_recovery` patched to return None after an error -> `execution_registry.enabled`); `test_attach_flag_off_leaves_registry_disabled` (no new log lines via `caplog`); `test_workers_warning_once` (WORKERS=2 -> exactly one warning); `test_no_warning_single_worker_or_flag_off`.
- [ ] **Step 2:** run `test_bridge.py` -> FAIL (helper missing).
- [ ] **Step 3:** Implement helper, attach change, config comment.
- [ ] **Step 4:** `poetry run pytest tests/enterprise/workflow_recovery_service -v` -> PASS.

Test-first: yes — `test_attach_enables_registry_even_if_start_fails` fails: registry stays disabled.

### Task 5: Pin codemie-enterprise to EPMCDME-16758

**Files:** Modify `pyproject.toml:57`, `poetry.lock`

Test-first: no — dependency pin. Change `branch = "EPMCDME-16729"` to `branch = "EPMCDME-16758"`, then run exactly `uvx --from poetry==2.4.0 poetry lock` (no other Poetry). Check the lock entry for `codemie-enterprise` shows the new branch/`resolved_reference` and version `2.3.50`, and that no other package changed unexpectedly (`git diff --stat poetry.lock`). Note for the MR description: `is_execution_live` in the package Protocol comes from codemie-enterprise !84; the pin on `EPMCDME-16758` is temporary.

---

## Negative-constraint pass

- No codemie-enterprise change / no package release — Task 5 changes only the pin; no task edits that repo.
- Lease loop contract unchanged — Task 3 keeps `is_execution_live` sync, bool, non-raising.
- No launch path calls reserve; no limit on normal starts/resumes — Task 2 adds only `run()`; Task 1 `run()` never refuses.
- No Redis/DB writes, no timeout/watchdog/thread stop, no lease renewal or claim — Task 1 is memory only; no task adds these.
- Per-run flag read at `workflow.py:1141` unchanged — Task 2 touches only the method's first statement and indent; Task 4 reads the flag once at start-up.
- `is_draining` and other stubs unchanged — Task 3 keeps them raising.
- No test-harness run, no metrics — no task.
