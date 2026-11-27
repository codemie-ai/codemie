# Technical Research

**Task**: code_executor session sandbox workflow
**Generated**: 2026-11-20
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-12760 (Bug): workflows with code_executor steps intermittently fail with `NotOpenSessionError: Session is not open. Please call open() method before running code`. A rerun usually succeeds. Acceptance: (1) error no longer seen, session always initialised without user action; (2) clear user feedback if a session cannot be established due to consistent misconfiguration; (3) no regression in existing code execution flows. Root cause first: find every path where a session can be used before open or after close/expiry (pool reuse, concurrent steps sharing a session, timeout/cleanup racing, failed open swallowed). Starting points (verify, don't trust): src/codemie_tools/data_management/code_executor/{llm_sandbox.py (raises NotOpenSessionError ~l.62-66), session_factory.py (session.open() ~l.90, ~l.166), session_manager.py (~l.316)}; the workflow code_executor step caller.

---

## 2. Codebase Findings

### Existing Implementations
Purpose A: a code run gets an open session (all under `src/codemie_tools/data_management/code_executor/`).
- `llm_sandbox.py:61-66` — monkey-patched `BaseSession.run` (applied via `apply_llm_sandbox_patch`, :253-279). Raises `NotOpenSessionError` if `not self.container or not self.is_open`. This is the only raise site in the repo. Then `_check_session_timeout()` (:68, library) and `_handle_timeout()` on `SandboxTimeoutError` (:133, library; behaviour unverified, see Section 8).
- `session_factory.py:89-90` — `ArtifactSandboxSession(**cfg); session.open()` for new pod; `:165-166` same for existing pod. Not wrapped in try/close: if `_validate_session`/health run (:127, :213) fails after open, the opened session is dropped without `close()`. `connect_to_existing_pod` (:99-141) retries 5x on any `Exception`, each retry builds and opens a new session.
- `session_manager.py` `SandboxSessionManager` (singleton, :45-77): pool `_sessions[pod]`, `_session_timestamps`, `_session_locks`, own TTL 300s (:95) vs `CodeExecutorConfig.session_timeout` default 300.0 (`models.py:90`, env `CODE_EXECUTOR_SESSION_TIMEOUT` :395) passed to the library session (`session_factory.py:252`). Two independent 300s clocks: manager stamps after open (:444), library clock presumably starts at open.
- `session_manager.py:228-260` `get_session`: global `_pod_management_lock` covers reuse + selection only; create/connect happens outside it (:251-256). Returned session is a shared object handed to every caller of that pod.
- `session_manager.py:262-295` `_try_reuse_session` -> `_is_session_healthy` (:448-483): runs `session.run("print('health_check')")` under the global lock but NOT under the per-pod execution lock; on TTL expiry (:463), `SandboxTimeoutError` (:476) or any Exception (:480) calls `_close_session` (:485-500) which `close()`s and deletes the session that other threads may be holding.
- `session_manager.py:386-433` `_connect_to_pod_session`: holds per-pod lock, `_store_session` (:435-446) overwrites `_sessions[pod]` without closing a previous entry and mutates dicts outside the global lock. On `ToolException` it recursively calls `get_session(pod_name=None, ...)` while still holding `pod_lock`, dropping `sandbox_run`.
- `session_manager.py:189-199` `_get_or_create_lock`: `dict.setdefault` with no global lock (atomic in CPython, fine).
- `code_executor_tool.py:599-657` `_sandbox_session`/`_acquire_session` (SHARED only; docstring says JOBS dispatched earlier; `sandbox_mode` default `sandbox-jobs`, `models.py:414`). `_sandbox_session` yields and never closes/releases.
- `code_executor_tool.py:725-780` `_execute_code_sandbox`: per-pod lock `_get_or_create_lock(pod_name)` held only around `session.run(code)` (:761-765). Upload (:522-523), `is_safe` (:525), export (:534) use the same session OUTSIDE that lock. `pod_name` falls back to `"unknown_pod"` shared lock if `_codemie_pod_name` is missing (:752, :761).
- Error mapping `code_executor_tool.py:544-568`: any non-ToolException/SandboxFailure (incl. `NotOpenSessionError`) becomes `ToolException(_environment_unavailable(...))` (helper defined near :67 text "Do not retry; tell the user an administrator must set it up"). No retry on NotOpenSessionError, no session eviction at this point, so a closed session stays out of pool only if manager closed it.
- Standalone fail-fast for misconfiguration: `code_executor_tool.py:570-579` `_ensure_executor_configured` (NOT_CONFIGURED_MESSAGE) — covers "not configured", not "configured but session cannot open".

Purpose B: workflow step reaches the tool.
- `src/codemie/workflows/nodes/tool_node.py:225-251` finds the tool via `ToolsService.find_tool_from_config`, sets `tool.input_files`, runs `_execute_tool_with_args`. Workflow nodes (parallel steps / concurrent workflows) run in threads, all share the process-wide singleton manager.

Other touched code: `src/codemie_tools/data_management/workspace/workspace_script_runner.py` and `execute_workspace_script_tool.py` (matched `code_executor` grep; not read, not shown to use `get_session`).

Candidate paths where a session is used closed/unopened (code facts, not verdicts):
1. Concurrent reuse: thread A holds session S (post-`get_session`); thread B's `_is_session_healthy(S)` hits TTL/exception and closes S; A's next `S.run` hits `llm_sandbox.py:65`.
2. TTL boundary: S handed out at age <300s, run starts after manager TTL or library `session_timeout`; the two clocks differ.
3. Health-check `run` is not serialised with in-flight `run` on the same websocket-backed session (per-pod lock only in the tool), so a health-check failure can be caused by another thread's run and then closes a healthy session.
4. Library-side expiry/`_handle_timeout` on a timed-out run may close the session (unverified) while it stays in `_sessions`; next reuse's health check absorbs it, but a thread already holding S does not.
5. Failed/partial open: no close on failure paths (:90, :166, :127); recursive fallback in `_connect_to_pod_session`.
6. Duplicate sessions per pod: `_store_session` overwrite leaves orphaned unclosed sessions.

### Decisions Already in the Code
- Single shared session per pod, many callers; serialisation only per-pod at `run` (`code_executor_tool.py:761`). Reason in comment: avoid WebSocket corruption. Alternative: per-call exclusive lease. Not recorded.
- Health check by executing code, not by `is_open` (`session_manager.py:474`); any failure -> close and recreate.
- `NotOpenSessionError` is patched into `BaseSession.run` replacing library `run` (`llm_sandbox.py:279`); library version `llm-sandbox ^0.3.21` (`pyproject.toml:160`).
- Convention: user-facing failures are `ToolException` / `SandboxFailure(message, RunOutcome)` (`run_observer.py`); operator detail goes to logs, user message stays clean (`session_manager.py:354-361`).
- Convention: `.ai-run/guides/` exist (Section 3).

### Task Statements Checked Against the Code
- "raises NotOpenSessionError ~l.62-66 in llm_sandbox.py": holds (`:61-66`).
- "session.open() ~l.90, ~l.166 in session_factory.py": holds.
- "session_manager.py ~l.316": contradicted as a lifecycle site; :316 is a comment about pod counting in `_select_or_wait_for_pod`. Lifecycle sites are :228-260, :386-433, :448-500.
- "pool reuse / concurrent steps sharing a session / timeout-cleanup race / failed open swallowed": pool reuse and sharing hold (paths 1-3, 6). "Failed open swallowed": open errors are not swallowed in factory (re-raised as ToolException `:172-178`); `_connect_to_pod_session` swallows `ToolException` into a fallback (`:423-433`) and `NotOpenSessionError` is flattened into a generic environment-unavailable message (`code_executor_tool.py:554-568`).
- "workflows only": the shared pool is used by assistants and workflows alike; tool path identical. Unverified why workflows are more affected (likely parallel nodes).

### Consumers of Changed Contracts
- `SandboxSessionManager.get_session` / `_close_session` / `_is_session_healthy`: callers `code_executor_tool.py:643` only (src); tests `tests/codemie_tools/data_management/code_executor/test_session_manager.py` (27 test/thread/concurrency matches).
- `_codemie_pod_name` / `_codemie_workdir` attrs: set `session_manager.py:445-446`, read `:281, :292`, `code_executor_tool.py:752`.
- `SessionFactory.create_new_pod_session`/`connect_to_existing_pod`: only `session_manager.py:379, :416, :187`.
- `apply_llm_sandbox_patch`: grep found no call site outside module in the first search; startup call site not confirmed (not searched specifically).
- Backward-compat shims on manager (`_check_pod_exists`, `_connect_to_existing_pod`, `_k8s_client_instance` :125-187) are used by tests.

### Architecture and Layers Affected
Tool layer (`codemie_tools/data_management/code_executor`: session_manager, session_factory, llm_sandbox patch, code_executor_tool) and workflow node (`codemie/workflows/nodes/tool_node.py`) as caller. No DB/API layer.

### Integration Points
Kubernetes API via `KubernetesClientManager` (`k8s_client_manager.py`), `PodDiscoveryService` (`pod_discovery.py`), `llm_sandbox` library (`ArtifactSandboxSession`, `SandboxSession`, `BaseSession`).

### Patterns and Conventions
Singleton with double-checked lock; lazy service properties; tenacity retry on factory; `SandboxRunObserver` outcome reporting (`run_observer.py`, `RunOutcome`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists (AGENTS.md index); relevant: `development/error-handling.md`, `development/logging-patterns.md`, `testing/testing-patterns.md`, `architecture/service-layer-patterns.md`. Not read in detail.

### Architectural Decisions
None found specific to session lifecycle; inline comments only (`code_executor_tool.py:631-635`, :754-755, `session_manager.py:316-318`).

### Derived Conventions
Errors surfaced to users as `ToolException`/`SandboxFailure`; operator detail logged.

---

## 4. Testing Landscape

### Existing Coverage
`tests/codemie_tools/data_management/code_executor/`: `test_session_manager.py`, `test_code_executor_tool.py`, `test_run_observer.py`, `test_sandbox_dispatch.py`, `test_execution_modes.py`, `test_executor_not_configured.py`. No `test_session_factory.py` or `test_llm_sandbox*` file found by name.

### Testing Framework and Patterns
pytest with mocks of `SandboxSession`/factory (per file names); not inspected deeply.

### Coverage Gaps
No session_factory unit test file by name; no test of `llm_sandbox.py` patch by name; concurrency of close-while-in-use not confirmed covered.

---

## 5. Configuration and Environment

### Environment Variables
`CODE_EXECUTOR_SESSION_TIMEOUT` (300), `CODE_EXECUTOR_EXECUTION_TIMEOUT` (30), `CODE_EXECUTOR_DEFAULT_TIMEOUT` (30), `CODE_EXECUTOR_MAX_POD_POOL_SIZE` (5), `CODE_EXECUTOR_SANDBOX_MODE` (`sandbox-jobs` default), `CODE_EXECUTOR_KEEP_TEMPLATE` (true), `CODE_EXECUTOR_KUBECONFIG_PATH` — `models.py:388-416`.

### Configuration Files
`models.py` `CodeExecutorConfig.from_env`; manager TTL hardcoded 300 (`session_manager.py:95`), not configurable.

### Feature Flags and Deployment Concerns
`dynamicCodeInterpreter` customer flag, standalone only (`code_executor_tool.py:570-579`). Multi-replica deployments each hold their own pool.

---

## 6. Risk Indicators

- Speculative: fixing only the workflow caller would leave the shared pool race (paths 1-3) for assistants.
- Manager TTL (hardcoded 300) and library `session_timeout` (env 300) are independent clocks; boundary behaviour depends on library internals.
- Health check and close happen on a session other threads hold; no ref-count or lease exists.
- Unclosed sessions on failed open/validate and `_store_session` overwrite (resource leak, pod_pool accounting).
- `llm-sandbox` is not installed in the research environment; `_handle_timeout`, `is_open`, `_check_session_timeout` semantics unverified.
- Recursive `get_session` under `pod_lock` (`session_manager.py:428`) drops `sandbox_run` observer and nests locks.
- `NotOpenSessionError` is currently reported as generic "environment unavailable" (no distinction between transient and misconfiguration), relevant to acceptance (2).
- Reproduction needs concurrency; existing tests mock sessions.

---

## 7. Summary for Complexity Assessment

Layers: tool layer (code_executor package: manager, factory, llm_sandbox patch, tool) with the workflow `tool_node.py` as a caller only. All lifecycle logic is in about 3 files totalling roughly 1000 lines; no DB, API or config schema is involved in the code as it stands.

The root cause surface is a shared-session pool with no lease: sessions are handed to multiple threads, while health check, TTL expiry and close can run on a session another thread is using, and the manager TTL and library `session_timeout` are two independent 300s clocks. Failure paths also leak unclosed sessions. Library behaviour (timeout handling, `is_open`) could not be verified locally.

Test posture: `test_session_manager.py` and `test_code_executor_tool.py` exist and mock sessions; no tests found by name for `session_factory` or the `llm_sandbox` patch. Concurrency races are hard to reproduce, which is the main risk.

---

## 8. External References

None named by the task. Note: the `llm_sandbox` package (`^0.3.21`, `pyproject.toml:160`) is not importable in the available Python, so its `BaseSession` (`is_open`, `_check_session_timeout`, `_handle_timeout`, `close`) source was not read; behaviours attributed to it are unverified.
