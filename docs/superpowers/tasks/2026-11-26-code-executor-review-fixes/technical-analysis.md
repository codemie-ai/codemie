# Technical Research

**Task**: code-executor session-manager ttl pooling
**Generated**: 2026-11-26
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-12760 (NotOpenSessionError in code_executor). Address MR !4930 review comments on src/codemie_tools/data_management/code_executor/session_manager.py (branch already has the earlier fix):
(1) _store_session (~line 449) closes the previously pooled session when replaced. Workdir is per user (_get_user_workdir), _try_reuse_session doesn't reuse sessions bound to another workdir, so at pool capacity users close each other's sessions; closing the pod-creating session also deletes the pod (llm-sandbox close() -> stop_container). Required: keep main's behaviour (replaced session dropped from pool, not closed, ends by its own lifetime) -- check `git show origin/main:` version, and check what the earlier fix's evict/_close_session(expected=) paths and tests rely on.
(2) llm-sandbox starts threading.Timer(session_timeout) in open() and closes the session when it fires (CODE_EXECUTOR_SESSION_TIMEOUT default 300s, session_factory._build_session_config), same as manager's hard-coded _session_ttl_seconds=300, age counted from _store_session after open(). Required: hand out a pooled session only while remaining library lifetime covers a whole step: derive TTL from config.session_timeout minus config.execution_timeout plus margin for upload/export, count age from before open(). The TTL check lives in _is_session_healthy.
Map all callers, tests (tests/codemie_tools/data_management/code_executor/test_session_manager.py, test_session_retry.py, test_session_factory.py), config fields available, and risks.
feature_area: code-executor session-manager ttl pooling

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: a replaced pooled session must not be closed (main behaviour).
- `session_manager.py:439-455` `_store_session`: on this branch closes `previous` via `_close_session(pod, expected=previous)` (lines 449-451) before overwriting. Main (`git diff origin/main`): plain overwrite of `_sessions[pod]` and `_session_timestamps[pod]`, no close. Rest of method (timestamp, `_codemie_pod_name`, `_codemie_workdir`) identical.
- Callers of `_store_session`: `_create_new_pod_session` (:382) and `_connect_to_pod_session` (:421, under the pod lock). Both are reached only from `get_session`.
- Pool is keyed by pod name, one session per pod (`_sessions: Dict[str, SandboxSession]`). `_try_reuse_session` (:263-296) refuses a session whose `_codemie_workdir != workdir`, so a second user on the same pod gets a new session via `_connect_to_pod_session` and replaces the first in the dict.
- `_get_user_workdir` (`code_executor_tool.py:312`) = `workdir_base/<sanitized user_id>` (or `workdir_base` without user). Override in `workspace/workspace_script_runner.py:81`.
- Close side effects: pod-creating session closing deletes the pod (per task; llm-sandbox `close()` -> `stop_container`). Not re-verified in library source.
- `_close_session(pod, expected=None)` (:509-526): this branch added `expected` guard; main's had no `expected`. `_store_session` is the only caller passing `expected` besides `_evict_if_idle` (:489).

Purpose B: hand out a pooled session only while the library timer still covers a step.
- `session_manager.py:94` `_session_ttl_seconds = 300` hard-coded in `__init__` (singleton; first config wins, `_initialized` guard :85).
- `session_manager.py:453` timestamp = `time.time()` in `_store_session`, i.e. after `open()` returned (factory `create_new_pod_session` calls `session.open()` at `session_factory.py:~90`; `connect_to_existing_pod` opens in `_create_pod_connection` then runs `_validate_session` health check `session.run(...)`).
- `session_manager.py:457-481` `_is_session_healthy`: `expired = age >= _session_ttl_seconds`; if not expired and `is_open` -> True. Else `_evict_if_idle` (non-blocking try-acquire of pod lock; if lock held, returns True and leaves session). Called only from `_try_reuse_session` (:277).
- Library (llm_sandbox `core/session_base.py:99-113`): `_start_session_timer` sets `_session_start_time = time.time()` and starts daemon `threading.Timer(config.session_timeout, close)`; started from `open()` (:544). `_check_session_timeout` (:91) raises `SandboxTimeoutError` when elapsed > session_timeout. Repo's patched `run` (`llm_sandbox.py:68`) calls `_check_session_timeout()`.
- Config (`models.py:47`, `CodeExecutorConfig`): `execution_timeout` float default 30.0 (:84, env `CODE_EXECUTOR_EXECUTION_TIMEOUT`, :394), `session_timeout` float default 300.0 (:90, env `CODE_EXECUTOR_SESSION_TIMEOUT`, :395), `default_timeout` 30.0. Both `gt=0`. No existing upload/export margin field. Passed to library at `session_factory.py:267-268` (`_build_session_config`), used for both new and existing-pod sessions.
- Step length is not only `execution_timeout`: `batch_job_runner.py:267-268` and `tool_calling_limits.py:102-104` `run_budget_seconds = max(execution_timeout, run_timeout_seconds)` apply to the JOBS path, not the pooled SHARED path. Pooled step in `code_executor_tool.py:_run_in_sandbox` (:590-640): acquire -> hold pod lock -> upload files -> validate -> `_execute_code_in_locked_session` (timeout `config.execution_timeout`, :827) -> export. Upload/export have no explicit timeout found here.

Other touched code
- `code_executor_tool.py:576-580` `_run_in_sandbox_with_retry`: on `_SessionNotUsable` calls `SandboxSessionManager(config).evict(first.session)` then retries once (`replacement=True`). `:608` raises `_SessionNotUsable(session)` when `is_open` False after the pod lock is taken. `:~548` maps `NotOpenSessionError` to `SESSION_UNAVAILABLE_MESSAGE`.
- `code_executor_tool.py:681-720` `_acquire_session` -> `get_session(pod_name=None, workdir, ...)` (only production caller of `get_session`; the other is the recursive fallback inside `_connect_to_pod_session`:431).
- `code_executor_tool.py:815-822` `_execute_code_sandbox`: takes pod lock via `_get_or_create_lock`.
- `batch_job_runner.py` imports the manager module name only (grep hit); no `get_session`/`evict` calls found.
- `session_manager.py:528-532` `close_all` -> `_close_session(pod)` for each; no callers found in `src`.
- `session_factory.py` diff vs main: `_close_quietly` on unvalidated sessions (not part of the review comments).

### Decisions Already in the Code
- Session lifetime is delegated to the library timer; manager TTL is a duplicate constant 300 equal to the config default (`:94`); no recorded reason found ("5 minutes" docstring :52).
- Convention: pod lock (`_get_or_create_lock`) guards a session while in use; eviction never blocks on it (`_evict_if_idle`, :483-492).
- Convention: `_pod_management_lock` is global; session creation happens outside it; `_store_session` is called without it in `_create_new_pod_session` / under pod lock only in connect path.
- Main's health check ran `session.run("print('health_check')")`; this branch replaced it with the `is_open` flag (no code run). Reason in docstring only.
- `_session_timestamps` is stored as creation time (after open); the task needs time of `open()` start (earlier). The timestamp is set only in `_store_session`; `SessionFactory` does not return an open time and the library exposes `session._session_start_time` (private) set at `open()`.

### Task Statements Checked Against the Code
- "_store_session closes the previously pooled session" - holds (`session_manager.py:449-451`).
- "main did not close it" - holds (diff above: main overwrites).
- "_try_reuse_session doesn't reuse sessions bound to another workdir" - holds (:282-288).
- "workdir is per user" - holds (`code_executor_tool.py:312-327`).
- "closing the pod-creating session deletes the pod" - unverified here (llm_sandbox kubernetes `close()`/`stop_container` not read); library at `...\site-packages\llm_sandbox`.
- "library starts Timer(session_timeout) in open() and closes on fire" - holds (`session_base.py:99-113, 544`).
- "default 300s, session_factory._build_session_config" - holds (`models.py:90,395`; `session_factory.py:268`).
- "manager TTL hard-coded 300, age from _store_session after open()" - holds (:94, :453).
- "TTL check lives in _is_session_healthy" - holds (:472).
- "Keep main's behaviour: dropped from pool, ends by its own lifetime" - keeps in place: the dropped session's library timer still closes it. Dropped sessions are then unreachable by `evict` (`_evict_if_idle` -> `_close_session(expected=)` no-ops when it is not the pooled one) and by `close_all`.

### Consumers of Changed Contracts
- `_store_session` close behaviour: tests `test_session_manager.py:447` (`test_store_session_closes_the_session_it_replaces`) asserts the close; contradicts main behaviour and must change. No other reader of the close.
- `_close_session(expected=)`: used by `_evict_if_idle` (:489) which serves `_is_session_healthy` and `evict`. Tests relying: `test_evict_leaves_replacement_in_pool` (:417), `test_closed_session_is_evicted_and_unhealthy` (:385), `test_expired_session_is_evicted` (:403), `test_evict_closes_the_pooled_session` (:428). `expected` was added for the evict-vs-replacement race (a stale session evicted after replacement). Without the close in `_store_session` the guard is still what stops `evict(stale)` closing the replacement.
- `_session_ttl_seconds`: read only at `session_manager.py:472,476`; set at :94. Tests: grep `_session_ttl_seconds` found no test hits; tests use `_session_timestamps` ages (`test_session_manager.py:328` helper `_aged_session`, `:406` 10_000s, `test_try_reuse_session_reuses_aged_session` age 200s, expects reuse under the default config 300/30).
- `_session_timestamps`: written in `_store_session` and popped in `_close_session`; read in `_is_session_healthy`; written directly by tests (:328, :406).
- `_is_session_healthy`: called only from `_try_reuse_session`; tests at `test_session_manager.py:378-414`.
- `config.session_timeout` / `execution_timeout`: also read by `session_factory.py:267-268`, `code_executor_tool.py:827`, `batch_job_runner.py:267`, `sandbox_restrictions.py:51` (prompt text), `code_executor_tool.py:213` docstring ("expire after session_timeout").
- `test_session_factory.py` (4 tests, close-once-on-failure): independent of `_store_session`/TTL. `test_session_retry.py` (11 tests): drives the tool's retry/evict flow (`evict` at tool :580); `test_pod_lock_is_held_from_upload_to_export` (:191) relies on pod lock; no TTL or `_store_session` reference found by grep.

### Architecture and Layers Affected
- Tool layer (`code_executor_tool.py`) -> manager (`session_manager.py`) -> factory (`session_factory.py`) -> llm_sandbox library. Change surface per the task is confined to the manager, with possibly the factory if open-start time is to be returned.

### Integration Points
- llm_sandbox `SandboxSession`/Kubernetes backend (timer, `close()`), Kubernetes API via `KubernetesClientManager`/`PodDiscoveryService`.

### Patterns and Conventions
- Singleton manager; lazy service properties; per-pod locks; pytest/unittest mix with `MagicMock` sessions; log keys in `code_executor_*` style.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/` exists per AGENTS.md; no guide read specific to code executor sessions. `code_executor/README.md` exists (not read for TTL).

### Architectural Decisions
- None recorded for pool TTL / replacement closing.

### Derived Conventions
- See section 2 conventions.

---

## 4. Testing Landscape

### Existing Coverage
- `test_session_manager.py` (~520 lines, `TestSandboxSessionManager(unittest.TestCase)`; setUp resets `SandboxSessionManager._instance`; config `CodeExecutorConfig(namespace=..., max_pod_pool_size=3, ...)` so defaults 30/300). Relevant: reuse/workdir (:283-330), health (:378-414), evict (:417-445), store replace (:447), fallback/deadlock (:457-503), close (:505-532).
- `test_session_retry.py`, `test_session_factory.py` as above.

### Testing Framework and Patterns
- pytest runner, unittest.TestCase classes, `MagicMock` sessions, `_pooled` helper (sets pool entries), manual `_session_timestamps` manipulation.

### Coverage Gaps
- No test of TTL derived from config; no test of TTL boundary (age near `session_timeout - execution_timeout`); no test of the library timer.

---

## 5. Configuration and Environment

### Environment Variables
- `CODE_EXECUTOR_SESSION_TIMEOUT` (300.0), `CODE_EXECUTOR_EXECUTION_TIMEOUT` (30.0) (`models.py:394-395`).

### Configuration Files
- `CodeExecutorConfig` in `models.py` (pydantic, `gt=0` on both); no margin field exists.

### Feature Flags and Deployment Concerns
- None for this change found.

---

## 6. Risk Indicators

- Speculative: removing the close in `_store_session` leaves orphaned sessions that live until their own timer; at pool capacity each replaced session is unreachable by `evict`/`close_all`.
- Speculative: `session_timeout - execution_timeout + margin` can be <= 0 when an operator sets `session_timeout <= execution_timeout` (both only `gt=0`); the TTL would then reject every pooled session.
- Speculative: counting age from before `open()` needs the start time passed from `SessionFactory` to `_store_session` (currently only `time.time()` after open); `_store_session` signature is used by tests directly (:452).
- Manager is a singleton holding `config` from the first call (`:85-88`); a TTL derived at `__init__` would freeze the first config, while `_is_session_healthy` could read `self._config` each time.
- Existing tests assume ages 200s reuse and 10_000s expiry under default config; they remain compatible only if the derived TTL stays > 200s.
- Task statement keeping main's no-close behaviour keeps in place the drop-from-pool without close (see Task Statements), so `test_store_session_closes_the_session_it_replaces` (:447) must change.
- Close side effect on pod deletion not verified in library source.
- Upload/export have no explicit timeout, so the "margin" has no config source.

---

## 7. Summary for Complexity Assessment

Change surface is one production file (`session_manager.py`: `_store_session`, `_is_session_healthy`, `__init__` TTL, possibly `_session_timestamps` meaning) with an optional touch of `session_factory.py` if open-start time must be returned. Single caller path from the tool (`_acquire_session` -> `get_session`); `evict` and `_close_session(expected=)` from the earlier fix stay.

No novel patterns; config fields `session_timeout` and `execution_timeout` already exist. Tests: one existing test asserts the behaviour being removed (`test_session_manager.py:447`); TTL tests are timestamp-based and compatible with defaults; no coverage of config-derived TTL. Main risks: degenerate config, where the timestamp is taken, orphaned unclosed sessions.

---

## 8. External References

None named by the task. (Library source read for facts: `...\llm_sandbox\core\session_base.py` lines 91-113, 544; Kubernetes `close()` not read.)
