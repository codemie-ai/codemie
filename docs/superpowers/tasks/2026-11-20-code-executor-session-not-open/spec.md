# EPMCDME-12760: code_executor NotOpenSessionError

## Problem
Workflow steps using code_executor intermittently fail with `NotOpenSessionError`; a rerun works. Sessions are pooled one per pod and handed to every caller (`session_manager.py:228-295`). Health check, TTL expiry and close can run on a session another thread is still using (`session_manager.py:448-500`), so that thread's next call hits the guard at `llm_sandbox.py:61-66`. The error is then flattened into a generic "environment unavailable, do not retry" message (`code_executor_tool.py:544-568`). Upload, safety check, run and export all use the one session acquired by the caller (`code_executor_tool.py:521-534`). `llm_sandbox` internals are not installed in research and are unverified; the fix must not depend on them.

## Approach
Fix in the code_executor package only (manager and tool), not in the workflow node.

1. **Lock discipline in the manager.** Two rules: (a) the pod lock is never waited for while the global `_pod_management_lock` is held, and the pod lock is released before any recursive `get_session` (today `_connect_to_pod_session` calls it inside `with pod_lock`, `session_manager.py:410-433`); (b) every eviction takes the pod lock with a non-blocking try; if busy, the session is in use and is left alone.
2. **Identity-checked eviction.** `_close_session(pod_name, expected=None)`: with `expected` it closes only if the pooled object is that session; `None` keeps the old unconditional close for `close_all` and existing tests (`test_session_manager.py:413`). One public `evict(session)` is used by the TTL path, the health check, the tool retry and `_store_session` (which closes a session it replaces instead of orphaning it).
3. **Health check without `run`.** `_is_session_healthy` checks the session's open state and age, not a probe `run`. This removes the lock inversion and the cross-pod stall of a 30 s probe under the global lock.
4. **One bounded retry around the whole sandbox block.** A small helper in the tool re-executes the entire `_sandbox_session` block (acquire, upload, validate, run, export) once, so the retry carries input files and exports and may land on another pod. It runs outside the pod lock of the first attempt. Retryable: a tuple holding `NotOpenSessionError` only, and only when raised before user code was submitted. By construction: immediately before `session.run`, under the pod lock, the tool checks the session is open; if not it raises the retryable signal without running. `NotOpenSessionError` raised from `run` itself (library may close mid-run) or later (export) is ambiguous: never retried, reported with the clear error below. The failed session is passed to `evict`.
5. **Clear error when it cannot work.** If acquiring the replacement fails (including `SandboxFailure` capacity rejection from `get_session`), or the retry also hits a retryable error, raise one `ToolException`: the code execution session could not be established, cause category (pod not ready or session failed to open), an administrator should check the code executor pods and configuration. Pod name and original exception go to logs only; raw `NotOpenSessionError` text is never shown. Worst case latency is one retry times up to 5 factory open attempts.
6. **No leak on failed open.** `session_factory.py` closes a session it opened if validation or health check fails afterwards (`:90`, `:127`, `:166`, `:213`).
7. **Observability.** Each retry logs a countable marker (`code_executor_session_retry`). The retry must not be double-counted by `SandboxRunObserver` (verify in the plan).

## Ruled out
- Per-call exclusive lease or ref-counting: bigger design, changes concurrency model. Revisit if retry markers show up in logs; follow-up owner is the ticket assignee.
- Patching only `tool_node.py`: assistants share the pool and would stay broken.
- Unbounded or multiple retries: hides consistent misconfiguration.
- Retrying inside `_execute_code_sandbox` only: replaces just the run session, loses files and export.
- Serialising the health-check probe with the pod lock: inverts lock order and can deadlock.
- Aligning the two 300 s TTL clocks via config: manager TTL stays hardcoded.

## Acceptance criteria
1. A session closed or expired between acquisition and `run` no longer fails the step: the block is retried once and succeeds without user action.
2. A retried run keeps its input files and exports its output files.
3. Eviction by TTL, health check, retry or replacement never closes a session that a different pooled session has replaced, and never closes one whose pod lock is held by a running step.
4. Under parallel runs no lock-order deadlock: no path waits for a pod lock while holding the global lock, and `get_session` is not called while holding a pod lock.
5. User code is never executed twice by the retry; `NotOpenSessionError` from `run` or later is not retried.
6. When a session cannot be opened or stays unusable after one retry, the step fails with the actionable `ToolException` (no raw `NotOpenSessionError` text; says an administrator must check the code executor setup); details are logged.
7. At most one retry per run.
8. A session opened by the factory is closed if a later validation step fails.
9. Existing tests in `tests/codemie_tools/data_management/code_executor/` pass unchanged; new tests cover the repro (closed pooled session recovers), retry with input and export files, the exhausted-retry error, ambiguous `run` error not retried, stale-eviction identity, busy-lock skip, and factory cleanup.

## Non-goals
- No change to `tool_node.py`, workflow definitions, API, DB or UI.
- No change to pool size, sandbox mode, timeouts or env variables.
- No new lease or locking model for shared sessions.
- No change to the standalone "not configured" path (`_ensure_executor_configured`).
- No change to behaviour for successful runs.

## Decisions
- Retry boundary is the whole sandbox block over the single `run` call: files and export live on the acquired session.
- Retry only when the session was found not open before user code is submitted over retrying any `NotOpenSessionError`: makes "no double execution" true without reading library internals.
- Health check uses open state and age over a probe `run` under the pod lock: avoids deadlock and cross-pod stall.
- Evictions use a non-blocking pod-lock try over waiting: a busy session is in use.
- `_close_session(pod_name, expected=None)` plus public `evict(session)` over a required identity argument: keeps `close_all` and existing tests unchanged.
- Identity-checked eviction over a lease/ref-count: smallest change that removes the race; a close under a running thread via library timeout remains a known risk.
- Retry in a small helper with a tuple of retryable exceptions over inline handling.
- Error wording is generic-admin-actionable over exposing pod or library detail: matches the existing convention (`session_manager.py:354-361`).
- Fix in manager and tool over fixing in the workflow caller: all callers share the pool.

## Assumptions
- The guard at `llm_sandbox.py:61-66` raises `NotOpenSessionError` for a closed session (per analysis); library timeout/close behaviour mid-run is unverified, so such errors are not retried.
- Whether `_upload_files_to_sandbox` and the safety check raise `NotOpenSessionError` on a closed session is unverified; if they raise another type the pre-run open check still catches the case. Plan confirms by reading them and llm-sandbox 0.3.21 `run`, `_handle_timeout`, `close`.
