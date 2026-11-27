# EPMCDME-12760 code_executor NotOpenSessionError Implementation Plan

**Goal:** A pooled session closed between acquisition and `run` no longer fails a step; unrecoverable cases give an actionable error.
**Architecture:** Fix in the code_executor package only (manager, factory, tool). `tool_node.py` is untouched.
Commit per task using the repository's existing convention (subject starts `EPMCDME-12760: `). Lint with `ruff`.
Paths below are under `src/codemie_tools/data_management/code_executor/`; tests under `tests/codemie_tools/data_management/code_executor/`.

**Library assumption (spec open risk):** `llm-sandbox` 0.3.21 is not installed in the research env or the repo (no `.venv` found). Before Task 3, the implementer checks `poetry run python -c "import llm_sandbox"`. If importable, read `BaseSession.run`, `_handle_timeout`, `close` (and `is_open`). If not, proceed on the spec's assumption: `run` mid-run may close the session, so such errors are never retried, and the pre-run open check relies only on `session.is_open` / `session.container` as already used at `llm_sandbox.py:61-66`. State which case applied in the digest.

## Task 1: Identity-checked eviction in the manager
**Files:** `session_manager.py:435-446, 485-506`; test `test_session_manager.py`
- Change `_close_session(pod_name, expected=None)`: when `expected` is given, close and delete only if `self._sessions.get(pod_name) is expected`. `None` keeps the unconditional behaviour (`close_all`, existing test at `:413`).
- Add public `evict(session)`: look up the pod via `session._codemie_pod_name`, take the pod lock with `acquire(blocking=False)`; if busy, return without closing; else call `_close_session(pod, expected=session)`. Never take the global lock while waiting on a pod lock.
- `_store_session`: if `_sessions[pod_name]` holds a different object, close it before overwriting.
- Test-first: yes — a stale session passed to `evict` after the pool holds a replacement leaves the replacement open and pooled; `evict` on a session whose pod lock is held does not call `close()`; `_store_session` over an existing session closes the old one.

## Task 2: Health check without `run`; no pod-lock wait under global lock; no recursion under pod lock
**Files:** `session_manager.py:448-483` (`_is_session_healthy`), `:386-433` (`_connect_to_pod_session`), `:262-295`; test `test_session_manager.py`
- `_is_session_healthy`: drop the probe `session.run`. Healthy means age below TTL and `getattr(session, "is_open", True)` is truthy. TTL expiry and not-open results go through `evict`-style non-blocking eviction (busy pod lock means the session is in use: report it healthy-but-skip, do not close).
- `_connect_to_pod_session`: move the `ToolException` fallback (`get_session(pod_name=None, ...)`) outside `with pod_lock`, and pass `sandbox_run` through (it is currently dropped; add the parameter).
- Existing tests that assert the probe `run("print('health_check')")` must be adapted only as far as that contract change requires; note each in the digest.
- Test-first: yes — a pooled session with `is_open=False` is not reused and a replacement is created; reuse performs no `session.run`; fallback `get_session` is invoked with the pod lock released (assert `pod_lock.locked()` is False inside the mock).

## Task 3: Factory closes a session it opened when later validation fails
**Files:** `session_factory.py:89-90, 125-130, 165-166, 211-215`; new `test_session_factory.py`
- After `session.open()`, wrap the following validate/health steps in try/except that calls `session.close()` (log and swallow close errors) and re-raises. Do not change the 5x retry in `connect_to_existing_pod` (each failed attempt now cleans up).
- Test-first: yes — with `ArtifactSandboxSession` mocked and `_validate_session` raising, `close()` is called once and the original exception propagates, for both the new-pod and existing-pod paths.

## Task 4: Single retry of the sandbox block, pre-run open check, clear error
**Files:** `code_executor_tool.py:521-568` (block in `_execute_code`), `:599-609` (`_sandbox_session`), `:761-765` (`_execute_code_sandbox`); `llm_sandbox.py` (import only); test `test_code_executor_tool.py`
- New signal class `_SessionNotUsable(Exception)` in the tool module. In `_execute_code_sandbox`, under the pod lock and immediately before `session.run`, if `not getattr(session, "is_open", True)` raise `_SessionNotUsable` without running.
- Extract the `with self._sandbox_session(...)` body into a method and add a helper `_run_in_sandbox_with_retry(...)` that calls it once; on `_SessionNotUsable` it calls `SandboxSessionManager.evict(failed_session)`, logs `code_executor_session_retry`, and re-executes the whole block once (acquire, upload, validate, run, export, so input files and exports are carried). Retryable tuple holds `_SessionNotUsable` only, and it must be raised only before user code is submitted. `NotOpenSessionError` from `run` or later is not retried (falls to the existing generic handler, see below).
- Clear error: if the replacement acquire fails (`ToolException`, `SandboxFailure`) or the second attempt raises `_SessionNotUsable`, raise one `ToolException` ("code execution session could not be established ... an administrator should check the code executor pods and configuration"); pod name and original exception go to logs only. Also map `NotOpenSessionError` in the final `except Exception` branch (`:554-568`) to the same message instead of the raw text.
- Observer: pass `sandbox_run` to the first acquire only, so `mark_requested` / `set_acquire_seconds` are not double counted (confirm in `run_observer.py`; if `mark_requested` is idempotent, passing it is acceptable).
- Test-first: yes — (a) first session `is_open=False`, second open: result returned, `run` called once, `evict` called with the first session; (b) same with `input_files` and `export_files`: upload and export happen on the second session; (c) both sessions closed: `ToolException` with admin wording and no `NotOpenSessionError` text, `run` never called; (d) `run` raises `NotOpenSessionError`: no retry, `run` called once, clear message; (e) replacement acquire raises `SandboxFailure`: clear `ToolException`; (f) at most one retry.

## Task 5: Concurrency regression test for lock order
**Files:** test `test_session_manager.py`
- Add one threaded test: N threads call `get_session` while another thread evicts and a session is held under its pod lock; assert it finishes within a timeout (no deadlock) and the busy session is not closed.
- Test-first: no — covers Tasks 1-2 behaviour already implemented; single step, add the test and run it.

## Negative-constraint pass
- negative-constraints honoured: no change to `tool_node.py`, API, DB, UI (only the three package files are touched); no pool size, mode, timeout or env change (Tasks 1-4 touch none); no lease or ref-count (identity-checked eviction only, Task 1); `_ensure_executor_configured` untouched; no unbounded retry (Task 4, one retry); no probe `run` under any lock (Task 2); successful-run behaviour unchanged (retry path only on failure); existing tests unchanged except those asserting the removed probe `run` (flagged in Task 2).
