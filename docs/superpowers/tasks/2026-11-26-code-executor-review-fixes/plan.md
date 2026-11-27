# Code executor session manager review fixes (EPMCDME-12760, MR !4930) Implementation Plan

**Goal:** Stop `_store_session` closing replaced pooled sessions, and pool a session only while its library lifetime covers a whole step.

**Architecture:** All changes in `src/codemie_tools/data_management/code_executor/session_manager.py` plus `tests/codemie_tools/data_management/code_executor/test_session_manager.py`. Factory, tool, env vars and pool size are untouched.

Commit per task using the repository's existing convention. Final verification runs the test file on Linux in docker.

---

### Task 1: `_store_session` does not close the replaced session

**Files:** `session_manager.py:439-455`; test `test_session_manager.py:447`

- [ ] Replace `test_store_session_closes_the_session_it_replaces` with a test asserting the replaced session's `close` is NOT called, the new one is pooled, and the pod is not deleted.
- [ ] Remove the `previous` lookup and `_close_session(..., expected=previous)` call (lines 449-451) and update the docstring: the replaced session is only dropped from the pool and ends by its own library timer. Keep `expected=` on `_close_session` and `_evict_if_idle` unchanged.

Test-first: yes — replaced pooled session `close` is not called after `_store_session` swaps it (fails today because it is closed).

### Task 2: Derived pool TTL, age counted from before `open()`

**Files:** `session_manager.py:94, 364-385, 413-424, 439-481`; tests in `test_session_manager.py` (health section ~378-414)

- [ ] Add module constant `_SESSION_TTL_MARGIN_SECONDS = 30.0` (upload/export margin). Drop `self._session_ttl_seconds` at line 94.
- [ ] Add a small `_pool_ttl_seconds()` helper returning `config.session_timeout - config.execution_timeout - _SESSION_TTL_MARGIN_SECONDS`, read from `self._config` at call time. Defaults give 240 s, so the existing 200 s reuse and 10_000 s expiry tests stay valid.
- [ ] `_is_session_healthy` (:470-481): use the helper. When TTL <= 0, log a warning and treat the session as expired (unhealthy, so it goes through the existing `_evict_if_idle` path); never raise. Update the reason log text.
- [ ] `_store_session(session, pod_name, workdir, opened_at: float | None = None)`: timestamp is `opened_at` or `time.time()`.
- [ ] In `_create_new_pod_session` and the pod-lock block of `_connect_to_pod_session`, capture `started = time.time()` right before the factory call and pass `opened_at=started`.

Tests to add:
- age 239 s is reused and age 241 s is evicted under the default config (derived TTL 240).
- a config with `session_timeout=100, execution_timeout=30` gives TTL 40: an age of 50 s is unhealthy.
- `session_timeout <= execution_timeout` (misconfig): session is unhealthy, no exception, warning logged.
- `get_session` / `_create_new_pod_session` with a factory mock that advances `time.time` (patched) during creation: stored timestamp equals the pre-factory time. A direct `_store_session` call without `opened_at` stores approximately now.

Test-first: yes — a session aged between the derived TTL and 300 s is currently reused, and a stored timestamp currently equals the post-open time.

---

## Negative-constraint check

- "must NOT close the replaced pooled session / pod must not be deleted": Task 1 removes the close.
- "no new env var, no change to tool_node or pool size": no task touches them. The margin is a module constant.
- "do not crash on misconfig": Task 2 falls back to unhealthy plus a warning.
- "keep the `expected=` guard": Task 1 leaves it.
- negative-constraints: all honored, no task violates them.
