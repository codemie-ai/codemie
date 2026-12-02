# Technical Research

**Task**: litellm budget-sync asyncio-executor project-member
**Generated**: 2026-11-30
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-17988 — Project-member budget sync can deadlock the CodeMie API worker pool

Description
Concurrent assistant requests that require project-member budget synchronization can exhaust the API process's default asyncio executor. Each occupied worker waits for a coroutine on the main event loop, while that coroutine queues provider work to the same executor. If all workers are occupied, neither side can progress.

This can stall unrelated requests in the same API process without an outage in LiteLLM or a model provider. Other API processes may remain responsive.

The code path was confirmed on backend main at commit b50befacb271009f7072c8c959c06e8c8c615241, fetched November 26, 2026.

Preconditions
Assistant model creation uses a project budget.
Member provider metadata requires synchronization.
Enough concurrent requests reach the sync path to occupy the default executor. Its size depends on the runtime; eight is not a product limit.
Personal credentials bypass project-budget enforcement, and current provider metadata can skip synchronization.

Steps to Reproduce
In an isolated Python 3.12 harness:
Use the unmodified ensure_project_member_runtime_ready_sync() and sync_member_allocation() bodies from the confirmed commit; stub budget lookup and the LiteLLM service.
Configure an eight-thread default executor and start eight concurrent sync calls requiring provider work.
Observe that all calls reach the adapter but remain blocked; the provider callable never starts.
Attempt asynchronous resolution of localhost while the executor is blocked.
Control: One sync completes when executor threads are available. No deployed API, database, or model endpoint was used in the verification.

Expected Result
Budget synchronization completes or fails within a bounded time without indefinitely blocking unrelated work. A timeout or failure must not silently bypass budget enforcement.

Actual Result
The concurrent sync calls remain blocked, and asynchronous hostname resolution reaches the test deadline. Synchronous resolution still works and the event loop remains responsive.
Assistant requests can hang before generation. Other routes using asyncio.to_thread(), such as project details, can also stall. New LiteLLM connections needing DNS may time out before reaching LiteLLM and can surface as HTTP 503. The basic health endpoint can still report healthy; it does not exercise the default executor or check live LiteLLM connectivity.

Affected Areas
Assistant execution: src/codemie/rest_api/routers/assistant/execution.py lines 165–215 and src/codemie/rest_api/routers/assistant/_ask.py lines 326–338.
Synchronous bridge: src/codemie/enterprise/litellm/llm_factory.py lines 975–1034, src/codemie/enterprise/litellm/project_member_runtime_sync.py lines 376–409, and src/codemie/rest_api/main.py lines 1315–1317.
Provider sync: src/codemie/enterprise/litellm/project_member_runtime_sync.py lines 107–147 and 200–211, and src/codemie/enterprise/litellm/budget_provider_adapter.py lines 1356–1398.
Potential collateral impact: src/codemie/rest_api/routers/projects/crud.py lines 352–358, src/codemie/enterprise/litellm/proxy_router.py lines 2023–2038 and 2061–2082, and src/codemie/rest_api/routers/common.py lines 55–67.
Possible approaches include an end-to-end async sync path or isolating blocking provider work in a separate bounded executor, with a deadline on the synchronous bridge. These are suggestions, not prescribed implementations. Increasing the default pool size alone only moves the failure threshold.

Acceptance Criteria
Concurrent project-member budget sync no longer causes the described circular wait or indefinitely stalls unrelated default-executor work.
A sync that cannot complete finishes with an appropriate failure within a bounded time, without silently bypassing budget enforcement.
Automated regression coverage exercises concurrent sync requiring provider work with a small fixed-size default executor and stubbed dependencies. It checks that the calls finish or fail within a deadline and that an unrelated default-executor task can complete.
Normal successful sync and existing budget-enforcement behavior remain intact. The implementation approach and timeout values are left to the developers.

---

## 2. Codebase Findings

Branch `EPMCDME-17988` = origin/main + nothing (no branch diff); b50befac is an ancestor of HEAD (verified with `git merge-base --is-ancestor`).

### Existing Implementations

**Purpose A — run the member-sync coroutine from synchronous model-construction code on the main loop**
- `ensure_project_member_runtime_ready_sync` — `src/codemie/enterprise/litellm/project_member_runtime_sync.py:376-430`. If main loop running and caller not on it: `run_coroutine_threadsafe(coro, loop)` then `future.result()` **with no timeout** (:407-408). Else fallback: fresh `threading.Thread` + `asyncio.run`, `worker.join()` **with no timeout** (:421-427). Single caller: `_resolve_direct_project_budget_runtime` (`llm_factory.py:1029`).
- `resync_project_member_allocations_sync` — same file :337-373. Same bridge but `future.result(timeout=30)` and `join(timeout=30)` raising `RuntimeError` on thread timeout; on future timeout it does **not** `future.cancel()`. Caller: `ProjectService._resync_member_allocations_if_needed` (`service/project/project_service.py:661-676`, called at :423).
- `run_coroutine_blocking` — `src/codemie/core/event_loop.py:71-100`. Generic bridge to main loop with `timeout=30.0` default, cancels the future on timeout, **returns None** on timeout ("callers are read paths that must degrade a figure rather than fail"). Callers: `agents/tools/platform/platform_tool.py:591,617,668`, `service/conversation_service.py:183`, `service/scheduler_run_service.py:91,120`. Not used by budget sync.
- Main-loop registry: `set_main_event_loop` called in `lifespan` at `rest_api/main.py:1322-1324` (ticket's 1315-1317 drifted).

**Purpose B — run blocking LiteLLM provider calls off the event loop without starving shared threads**
- `ProjectMemberSyncExecutor` — `src/codemie/enterprise/litellm/project_member_sync_executor.py:55-118`. Dedicated `ThreadPoolExecutor(thread_name_prefix="litellm-project-member-sync")`, size `config.LITELLM_PROJECT_MEMBER_SYNC_WORKERS` (default 8, 1..32, `configs/config.py:976`), `asyncio.BoundedSemaphore` caps in-flight calls; slot held until the worker finishes even if awaiter cancelled; copies contextvars + OTel context; bound to the first loop that calls `run` (other loop → `RuntimeError`); docstring: "Pool threads must never call `run` themselves". Singleton `get_project_member_sync_executor()`; shut down in lifespan (`main.py:42,1186-1207`). Added by EPMCDME-14996.
- Consumers: **batch** path only — `LiteLLMBudgetProvider.sync_member_allocations` (`budget_provider_adapter.py:1408+`, executor at :1425, :1457), `_run_ordered` (:220-243, runs the same `service.sync_project_member_budget_assignment`), `_assign_member` (:265-284), ensure at :330.
- **Single-member** `sync_member_allocation` (`budget_provider_adapter.py:1356-1406`) does **not** use it: `await asyncio.to_thread(service.sync_project_member_budget_assignment, ...)` (:1387) → default executor. Every other adapter method also uses `asyncio.to_thread` (~25 sites, :445-1543).

**Purpose C — the coroutine being bridged**
- `ensure_project_member_runtime_ready` — `project_member_runtime_sync.py:93-268`. Async DB session; skips when scope not PROJECT (:114-121) or provider metadata current and `enforce_limit` unchanged (:128-143); raises `RuntimeError` on missing allocation/budget id/budget row (:153-187), provider exception (:212-223), sync_status not in {OK, NOOP} (:226-236), missing provider_budget_id (:237-247); persists metadata and pops `_resolution_cache` (:250-259). Calls `SettingsService.get_enforce_member_spend_limits` (sync `retrieve_setting`, `service/settings/settings.py:1145`) directly on the loop thread (:134, :145).
- Async consumer that does not block a thread: `proxy_router._resolve_project_budget_runtime` awaits it on the loop (`proxy_router.py:1263`), but its provider call still lands on the default executor via :1387.

**Other touched code**
- `ask_assistant_by_id` → `await asyncio.to_thread(_ask_assistant, ...)` (`rest_api/routers/assistant/execution.py:205`); also `_ask_virtual_assistant` (:152) and `_ask_assistant_resume` (:241). `_ask_assistant` builds handler/agent/model on that thread (`_ask.py:329-338`).
- Model-creation chain: `get_llm_by_credentials` (`core/dependecies.py:382`, 47 call sites in 36 files: agents, tools, workflows nodes, datasource processors, services) → `get_litellm_chat_model` (`llm_factory.py:1309`, re-raises on exception :1367-1369 although docstring says "Returns None on error") → `create_litellm_chat_model` (:293) → `_configure_direct_runtime_overrides` (:769; also from embedding :1122 and `stt_client.py:63`) → own-creds bypass (:792-809) or per-candidate `_resolve_direct_project_budget_runtime` (:825, :975-1086) → `ensure_project_member_runtime_ready_sync` (:1029) → `resolve_sync` (`service/budget/budget_resolution_service.py:266`, sync DB) → `dispatch_runtime_sync` (:408).
- Named-pool convention: `rest_api/routers/utils.py:40-55` (`executor`, `producer_executor`, `assistant_executor`, `consumer_executor`; comment: separate pools "prevent cross-role starvation"). Sizes `THREAD_POOL_MAX_WORKERS=20`, `ASSISTANT_THREAD_POOL_MAX_WORKERS=60` (`config.py:545-546`).
- No `loop.set_default_executor` anywhere in `src/` (grep) — default executor size is the Python runtime default.

### Decisions Already in the Code
- Dispatch to the main loop rather than `asyncio.run` in the worker, to reuse loop-bound asyncpg pool connections — `project_member_runtime_sync.py:390-400` (recorded reason). Alternative: per-thread loop/pool (rejected in that comment).
- Guard against same-thread deadlock (caller on loop thread) — :396-406. No guard for the cross-thread circular wait.
- Unbounded wait on runtime sync (`future.result()`, `join()`) vs 30 s bound on resync and on `run_coroutine_blocking` — reason none found.
- Blocking provider calls isolated in a dedicated bounded pool for the batch path (EPMCDME-14996, `project_member_sync_executor.py:15-24`); single path left on `asyncio.to_thread` — reason none found.
- Timeout semantics differ by purpose: `run_coroutine_blocking` returns None (degrade), resync raises `RuntimeError` (thread path) / `TimeoutError` (future path, caught by caller `project_service.py:672+`). Runtime sync failure propagates as exception → request fails (no bypass), via `get_litellm_chat_model` re-raise.
- Sync failure → enforcement: exceptions from `ensure_project_member_runtime_ready` stop model creation; there is no code path that continues on sync failure.

### Task Statements Checked Against the Code
- Worker waits on loop coroutine which queues provider work to the same executor — **holds**: `execution.py:205` (default executor) → `project_member_runtime_sync.py:407-408` → `budget_provider_adapter.py:1387`.
- Personal credentials bypass — **holds** `llm_factory.py:792-809`. Current metadata skips sync — **holds** `project_member_runtime_sync.py:128-143`.
- Ticket line ranges — **hold** except `main.py` (now :1322-1324).
- Project details uses `asyncio.to_thread` — **holds** `rest_api/routers/projects/crud.py:352`.
- Proxy 503 on connect failure — **holds** `proxy_router.py:2061-2082` returns 503 on `httpx.RequestError`. That async DNS uses the default executor — **unverified** here (stdlib `loop.getaddrinfo` → `run_in_executor(None)`; httpx/anyio backend not inspected).
- Basic health endpoint does not exercise the default executor — **holds**: `common.py:56-67` is a sync `def` (runs on Starlette/anyio threadpool) returning psutil figures only.
- "Separate bounded executor" approach — **keeps/extends existing mechanism** `ProjectMemberSyncExecutor` (consumers: batch sync paths above, `ProjectBudgetService`/`BudgetService` batch callers via `provider.sync_member_allocations`).
- "Increasing default pool size alone only moves threshold" — **holds**: no code sets the default executor.
- Provider call has its own HTTP timeout — **unverified**: `service.sync_project_member_budget_assignment` lives in the external `codemie_enterprise` package (not searched; `.venv` search timed out). `LITELLM_REQUEST_TIMEOUT=5.0` exists in `config.py:972`.

### Consumers of Changed Contracts
- `ensure_project_member_runtime_ready_sync`: `llm_factory.py:1029`; tests `tests/enterprise/litellm/test_llm_factory.py` (patched at :677, :743, :785, :831, :897, :932), `test_project_member_runtime_sync.py:721-805` (patch `asyncio.get_running_loop`, `asyncio.run`, `threading.Thread` and assert `join` called once).
- `LiteLLMBudgetProvider.sync_member_allocation` (single): `project_member_runtime_sync.py:207, :301`; `service/budget/budget_service.py:1817`; `service/budget/project_budget_service.py:552, :1677`; `provider_registry.py:241-259` (registry delegation; batch fallback); `provider.py:326` (protocol). These callers run on the main loop; any change of executor for this method reaches all of them.
- `ProjectMemberSyncExecutor`: loop-binding and "pool threads must never call run" constraints; tests `test_project_member_sync_executor.py`, `test_budget_provider_adapter.py:1088-1277`, `test_unused_project_member_budget.py:36`.
- `resync_project_member_allocations_sync` shares the bridge pattern (docstring :340 says so).

### Architecture and Layers Affected
- API router: `rest_api/routers/assistant/execution.py`, `_ask.py`.
- Core infra: `core/event_loop.py`, `rest_api/main.py` lifespan.
- Enterprise LiteLLM integration: `llm_factory.py`, `project_member_runtime_sync.py`, `budget_provider_adapter.py`, `project_member_sync_executor.py`.
- Budget service: `budget_resolution_service.py`, `provider_registry.py`, `provider.py`.
- Config: `configs/config.py`.

### Integration Points
- LiteLLM admin API through `codemie_enterprise.litellm.LiteLLMService` (blocking client, called via threads).
- PostgreSQL async pool bound to the main loop (`clients/postgres.get_async_session`) — reason for the bridge.
- Downstream LiteLLM proxy httpx client (`proxy_router.py:2023-2038`).

### Patterns and Conventions
- Provider boundary: core must use `get_active_provider()`, not import enterprise LiteLLM (`budget_provider_adapter.py:15-23`).
- `budget_event=... component=...` structured log lines on every branch.
- Named, purpose-specific thread pools with `thread_name_prefix` (`routers/utils.py`, `project_member_sync_executor.py`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/development/performance-patterns.md`: "Await async clients or isolate blocking work" — generic, nothing on executors.
- `.ai-run/guides/integration/budget-attribution.md`: no mention of runtime member sync/executor (grep).
- `.ai-run/guides/workflows/langgraph-workflows.md:34`: `asyncio.to_thread(...)` around sync pipeline steps.

### Architectural Decisions
- Inline: bridge rationale `project_member_runtime_sync.py:390-400`; executor rationale `project_member_sync_executor.py:15-24`; pool separation `routers/utils.py:40-42`; `run_coroutine_blocking` rationale `core/event_loop.py:71-83`.

### Derived Conventions
- Sync→async bridges target the main loop; bounded ones use `timeout=30`.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/enterprise/litellm/test_project_member_runtime_sync.py` — async sync branches, sync-wrapper dispatch (mocked loop/thread), resync.
- `tests/enterprise/litellm/test_project_member_sync_executor.py` — in-flight cap, slot release, cancellation, contextvars/OTel, loop binding, shutdown; real threads with `threading.Event`, `WAIT_TIMEOUT=5.0`, `_wait_until` helper, `_RecordingPool` monkeypatch.
- `tests/enterprise/litellm/test_budget_provider_adapter.py` — batch path with patched executor.
- `tests/enterprise/litellm/test_llm_factory.py` — `_resolve_direct_project_budget_runtime` with the sync bridge patched.
- `tests/codemie/configs/test_config.py:257-270` — `LITELLM_PROJECT_MEMBER_SYNC_WORKERS` bounds.

### Testing Framework and Patterns
pytest ^8.3, pytest-asyncio ^1.4, pytest-mock, pytest-xdist, unittest.mock (`AsyncMock`, `patch`). No pytest-timeout plugin in `pyproject.toml`; executor tests bound waits themselves.

### Coverage Gaps
- No test runs the real bridge (`run_coroutine_threadsafe` on a live loop) from a default-executor thread, nor concurrency/starvation of the default executor.
- No test for a bounded wait on `ensure_project_member_runtime_ready_sync`.
- Single `sync_member_allocation` tests do not assert which executor runs the provider call.

---

## 5. Configuration and Environment

### Environment Variables
- `LITELLM_PROJECT_MEMBER_SYNC_WORKERS` (default 8, 1..32) — dedicated sync pool size.
- `THREAD_POOL_MAX_WORKERS` (20), `ASSISTANT_THREAD_POOL_MAX_WORKERS` (60) — named router pools.
- `LITELLM_REQUEST_TIMEOUT` (5.0 s), `LITELLM_LIST_REQUEST_TIMEOUT` (30.0 s) — `config.py:972-973`.
- No config for a runtime-sync deadline exists.

### Configuration Files
- `src/codemie/configs/config.py`.

### Feature Flags and Deployment Concerns
- Path active only when LiteLLM enabled and `LLM_PROXY_MODE == lite_llm` (`llm_factory.py:1348-1353`) and the user has project budget scopes.
- Default executor size is runtime-determined (CPU count); not set by the app.

---

## 6. Risk Indicators

- Two waits are unbounded: `future.result()` (`project_member_runtime_sync.py:408`) and fallback `worker.join()` (:427).
- The single-member provider call (`budget_provider_adapter.py:1387`) uses the default executor while the batch path uses `ProjectMemberSyncExecutor`. The "separate bounded executor" suggestion keeps the existing mechanism in place (see Task Statements). Its loop-binding and "pool threads must never call run" rules apply to any new consumer.
- `sync_member_allocation` has 6+ in-loop callers (budget_service, project_budget_service, resync, registry). Changing where it runs reaches all of them, not only the runtime path.
- `run_coroutine_blocking` returns None on timeout. If reused as-is, a timeout would bypass enforcement silently, which conflicts with the acceptance criteria.
- Speculative: cancelling a timed-out bridged coroutine mid-sync could leave the provider updated while the DB metadata is not (the commit is at :259). The next request would sync again because metadata is not current.
- Sync `SettingsService.get_enforce_member_spend_limits` DB call runs on the loop thread (:134, :145). It blocks the loop, not the executor.
- Bridge callers are not limited to the default executor. `get_llm_by_credentials` has 47 call sites (workflow nodes, tools, datasource processors) running on named pools and other threads. Those threads block but do not complete the cycle.
- Existing sync-wrapper tests assert `join` was called with no args and mock `threading.Thread`. They will need updates if the bridge changes.
- External `codemie_enterprise` HTTP timeout for `sync_project_member_budget_assignment` is unverified.
- `get_litellm_chat_model` docstring says it returns None on error, but the code re-raises (:1367-1369).

---

## 7. Summary for Complexity Assessment

The change sits in the enterprise LiteLLM integration layer: `project_member_runtime_sync.py` (sync bridge) and `budget_provider_adapter.py` (single-member provider call). It may also touch `core/event_loop.py` and config. Router files are only where the default-executor thread comes from. The cycle is confirmed in current code: `asyncio.to_thread(_ask_assistant)` at `execution.py:205` → model construction → `ensure_project_member_runtime_ready_sync` blocks on `future.result()` with no timeout → loop coroutine → `asyncio.to_thread(service.sync_project_member_budget_assignment)` at `budget_provider_adapter.py:1387`.

The work is not novel. The repository already has a dedicated bounded pool for exactly this provider call (`ProjectMemberSyncExecutor`, EPMCDME-14996), used by the batch sync path. It also has 30 s bridge deadlines in `resync_project_member_allocations_sync` and `run_coroutine_blocking`. Their timeout semantics differ: one raises, the other returns None. The single-member method has in-loop consumers beyond the runtime path (budget_service, project_budget_service, resync, registry fallback).

Unit tests exist for both the bridge and the dedicated executor. The bridge tests are mock-only, and nothing exercises a live loop plus a small fixed default executor under concurrency, which the acceptance criteria require. The executor test file already has real-thread, event-gated, deadline-bounded helpers. Key risks: keeping enforcement fail-closed on timeout, sync state after cancellation, the executor's loop-binding rule, and existing tests that mock `threading.Thread`/`join`.

---

## 8. External References

None named by the task. The ticket names only in-repo paths and commit b50befac, which is an ancestor of the current HEAD.
