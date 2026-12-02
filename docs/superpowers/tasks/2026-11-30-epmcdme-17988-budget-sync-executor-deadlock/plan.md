# EPMCDME-17988 Budget-Sync Executor Deadlock Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Break the circular wait between default-executor threads blocked in the project-member sync bridge and the bridged coroutine's own default-executor needs, with a bounded, fail-closed bridge.

**Architecture:** Single-member provider calls move to a second `ProjectMemberSyncExecutor` instance (main loop only). The bridge gets a 30 s deadline that raises and leaves the coroutine running in the background. The coroutine gains per-member single-flight and stops holding a DB session across the provider await. The three assistant chat routes leave the default executor for a named pool.

**Tech Stack:** Python 3.12, asyncio, SQLAlchemy async, FastAPI, pytest + pytest-asyncio.

**Spec:** `docs/superpowers/tasks/2026-11-30-epmcdme-17988-budget-sync-executor-deadlock/spec.md`

Commit per task using the repository's existing convention. Run tests with `poetry run pytest <path> -v`.

## Global Constraints

- Bridge deadline: one module constant, 30 s, in `project_member_runtime_sync.py`. No config setting for it.
- Timeouts raise `RuntimeError` naming project, budget category and user. No new error type or HTTP status. Never `run_coroutine_blocking` (it returns None and would skip enforcement).
- A timed-out bridged coroutine is never cancelled (`future.cancel()` is not called).
- Production code never calls `loop.set_default_executor`.
- Untouched: resync bridge (`project_member_runtime_sync.py:337-373`), other adapter `asyncio.to_thread` methods, `proxy_router.py`, health endpoint, IDE/A2A/webhook/conversation-analysis entry points, `projects/crud.py:352`.
- New settings follow the `LITELLM_PROJECT_MEMBER_SYNC_WORKERS` precedent: `Field(default=..., ge=1, le=...)` in `configs/config.py` plus a bounds test in `tests/codemie/configs/test_config.py:257-270`.
- Tests touching executors reset both executor singletons (`_executor` convention, `test_project_member_sync_executor.py:336`) and register, then clear, the main loop via `set_main_event_loop`.

## Review Focus

- A single-flight waiter cancelled (proxy client disconnect) must not cancel the shared task. T4.
- Detached ORM objects after the read session closes: the adapter may read only loaded columns. T5.
- Single-flight off the main loop (bridge fallback `asyncio.run`) must not share tasks across loops. T4.
- A failing shared task fails every joined caller and clears its map entry so the next call retries. T4.
- Lifespan shutdown closes both executor instances. T1.

---

### Task 1: Single-member executor instance and main-loop routing helper

**Files:**
- Modify: `src/codemie/enterprise/litellm/project_member_sync_executor.py:15-24, 58-72, 105-118`
- Modify: `src/codemie/configs/config.py:976`
- Modify: `src/codemie/rest_api/main.py:1186-1191`
- Test: `tests/enterprise/litellm/test_project_member_sync_executor.py`, `tests/codemie/configs/test_config.py`

**Interfaces:**
- Produces: `get_single_member_sync_executor() -> ProjectMemberSyncExecutor`; `async def run_member_sync_call[T](fn: Callable[..., T], /, **kwargs) -> T`; `ProjectMemberSyncExecutor(workers=None, thread_name_prefix="litellm-project-member-sync")`; setting `LITELLM_PROJECT_MEMBER_SINGLE_SYNC_WORKERS: int = Field(default=8, ge=1, le=32)`.

Test-first: yes — `run_member_sync_call` on the registered main loop runs `fn` on a thread named `litellm-project-member-single-sync*`; on a loop that is not the registered main loop it runs via `asyncio.to_thread` without the loop-binding error; `shutdown_project_member_sync_executor()` closes both instances; the new setting rejects 0 and 33.

- [ ] Write the four failing tests; run, expect FAIL (names undefined).
- [ ] Add the `thread_name_prefix` constructor parameter, the setting, the second singleton (prefix `litellm-project-member-single-sync`, size from the new setting) and `run_member_sync_call`: single-member instance when `asyncio.get_running_loop() is get_main_event_loop()` (`core/event_loop.py:39`), else `asyncio.to_thread`. Extend `shutdown_project_member_sync_executor` to shut both down, so the lifespan hook at `main.py:1186-1191` needs only its log line adjusted. Rewrite the module docstring: batch instance plus single-member instance, and the main-loop rule.
- [ ] Run the two test files, expect PASS.

### Task 2: Route `sync_member_allocation` through the helper

**Files:**
- Modify: `src/codemie/enterprise/litellm/budget_provider_adapter.py:1387`
- Test: `tests/enterprise/litellm/test_budget_provider_adapter.py`

**Interfaces:** Consumes `run_member_sync_call` (T1).

Test-first: yes — on the registered main loop, the stubbed `service.sync_project_member_budget_assignment` records a thread name starting with `litellm-project-member-single-sync`; on another loop it runs off-loop and does not raise; a batch `sync_member_allocations` call never touches the single-member instance (`_RecordingPool` pattern).

- [ ] Write the failing tests; run, expect FAIL (thread name is `asyncio_*`).
- [ ] Replace `asyncio.to_thread(` at `:1387` with `run_member_sync_call(`; keyword arguments unchanged.
- [ ] Run the adapter test file, expect PASS.

### Task 3: Bounded, fail-closed bridge with abandoned-sync tracking

**Files:**
- Modify: `src/codemie/enterprise/litellm/project_member_runtime_sync.py:376-430`
- Modify: `src/codemie/core/event_loop.py:43-68`
- Test: `tests/enterprise/litellm/test_project_member_runtime_sync.py:721-805`, `tests/codemie/core/test_event_loop.py`

**Interfaces:**
- Produces: `RUNTIME_SYNC_TIMEOUT_SECONDS: float = 30.0` (module constant, patched down by T7); `adopt_background(future: asyncio.Future | concurrent.futures.Future) -> None` in `core/event_loop.py`.

Test-first: yes — main-loop path: with the deadline patched to 0.2 s and a coroutine blocked on an event, the bridge raises `RuntimeError` containing project, category and user within 1 s; the future is not cancelled, is in `_background_futures`, and `budget_event=runtime_member_sync_abandoned` is logged; once the event is set the coroutine reaches its final step (stand-in for the metadata write) and `budget_event=runtime_member_sync_abandoned_completed` is logged. Fallback path: `join` receives the deadline and an alive thread raises `RuntimeError`. `adopt_background` adds the future and discards it on completion.

- [ ] Write the failing tests; update the existing `join()`-with-no-args assertions to expect the timeout. Run, expect FAIL.
- [ ] Add `adopt_background` beside `run_in_background` (same add + `discard` callback). In the bridge: `future.result(timeout=RUNTIME_SYNC_TIMEOUT_SECONDS)`; on `TimeoutError` call `adopt_background(future)`, log abandoned with the member key, add a done callback logging completion, raise `RuntimeError(...) from None`. Fallback: `join(timeout=...)`, raise `RuntimeError` when alive, as resync does at `:368-371`. Do not touch resync or share a helper with it.
- [ ] Write the invariant comment on the bridge (spec Approach 8): nothing a bridged coroutine awaits may use the main loop's default executor while callers can be default-executor threads; name the IDE, A2A, webhook and conversation-analysis entry points that still are.
- [ ] Run both test files, expect PASS.

### Task 4: Single-flight per member

**Files:**
- Modify: `src/codemie/enterprise/litellm/project_member_runtime_sync.py:93-107`
- Test: `tests/enterprise/litellm/test_project_member_runtime_sync.py`

**Interfaces:** `ensure_project_member_runtime_ready` keeps its signature; its current body moves to `_ensure_project_member_runtime_ready_once` (same keyword arguments). Module map `_inflight: dict[tuple[str, str, str], asyncio.Task[None]]` keyed `(project_name, budget_category.value, user_id)`.

Test-first: yes — on the registered main loop, two concurrent calls for one member invoke `_ensure_project_member_runtime_ready_once` once and both return; two different users invoke it twice; cancelling one waiter leaves the task running and the other waiter completes; a raising `_once` propagates `RuntimeError` to both waiters and a later call runs `_once` again; on a non-main loop `_inflight` is never written.

- [ ] Write the failing tests; run, expect FAIL.
- [ ] Implement: on the main loop, reuse or create the task (`loop.create_task`), register a done callback that pops the key only if it still maps to that task, then `await asyncio.shield(task)`; off the main loop, await `_once` directly. The check runs before any session opens.
- [ ] Run the test file, expect PASS.

### Task 5: No DB session across the provider call

**Files:**
- Modify: `src/codemie/enterprise/litellm/project_member_runtime_sync.py:107-268`
- Modify: `src/codemie/repository/project_budget_repository.py:714-734`
- Test: `tests/enterprise/litellm/test_project_member_runtime_sync.py`

**Interfaces:** `update_provider_metadata(..., budget_reset_at=None, effective_budget_id: str | None = None)` sets `row.effective_budget_id` only when not None; existing callers unchanged.

Test-first: yes — with `get_async_session` replaced by a counting async context manager, the provider stub asserts zero open sessions when called and reads every attribute `sync_member_allocation` reads from `allocation` and `budget`; afterwards a second session receives `update_provider_metadata(..., effective_budget_id=<expected>)` and `commit`; skip-when-current, missing allocation/budget/budget id, provider failure and bad status raise or return as before.

- [ ] Write the failing tests; update existing mocks that assume one session. Run, expect FAIL.
- [ ] Split `_once`: the first session covers `:107-198` (resolve, skip check, allocation, budget, effective budget id set in memory at `:198`) and closes without committing; the provider await and status checks run with no session; a second short session calls `update_provider_metadata` with `effective_budget_id`, pops `_resolution_cache`, commits. Log lines keep their `budget_event` names.
- [ ] Run the test file and `tests/enterprise/litellm/test_llm_factory.py`, expect PASS.

### Task 6: Assistant chat routes on a dedicated named pool

**Files:**
- Modify: `src/codemie/rest_api/routers/utils.py:40-55`
- Modify: `src/codemie/rest_api/routers/assistant/execution.py:152, 205, 241`
- Modify: `src/codemie/configs/config.py:545-546`
- Test: `tests/codemie/rest_api/routers/test_assistant_chat_executor.py` (new), `tests/codemie/configs/test_config.py`

**Interfaces:**
- Produces: `assistant_chat_executor` (`ThreadPoolExecutor`, prefix `assistant-chat`); `async def run_in_assistant_chat_executor[T](fn: Callable[..., T], /, *args) -> T`; setting `ASSISTANT_CHAT_THREAD_POOL_MAX_WORKERS: int = Field(default=32, ge=1, le=256)`.

Test-first: yes — the helper runs `fn` on a thread named `assistant-chat*` and `fn` sees a contextvar set by the caller; seam tests, one per route (`_ask_virtual_assistant`, `_ask_assistant`, `_ask_assistant_resume`), patch the helper in `execution` and assert it receives that function and the route's positional arguments; the setting rejects 0.

- [ ] Write the failing tests; run, expect FAIL.
- [ ] Add the pool beside the others (not `assistant_executor`: the setup thread hands work to it) and the helper (`loop.run_in_executor(pool, functools.partial(contextvars.copy_context().run, fn, *args))`, as `asyncio.to_thread` does). Replace the three `asyncio.to_thread(` calls; arguments unchanged.
- [ ] Run both test files and `tests/codemie/rest_api/routers/test_assistant_execution_model_selection.py`, expect PASS.

### Task 7: Concurrent deadlock regression test (AC3)

**Files:**
- Create: `tests/enterprise/litellm/test_project_member_runtime_sync_concurrency.py`

**Interfaces:** Consumes T1-T6.

Test-first: no — this task is the AC3 regression test itself; before committing, confirm it fails with `:1387` temporarily reverted to `asyncio.to_thread`, then restore.

- [ ] Write two async tests on a live loop registered as main, with `loop.set_default_executor(ThreadPoolExecutor(2))` (restored and shut down in teardown), `RUNTIME_SYNC_TIMEOUT_SECONDS` patched to 10 s and executor singletons reset. Stub `get_async_session`, `budget_resolution_service.resolve` and the repositories so each call needs sync (distinct users); `get_active_provider()` returns a real `LiteLLMBudgetProvider` whose `_get_service()` returns a stub answering at once. (a) Four bridge calls via `loop.run_in_executor(None, ...)` plus one unrelated default-executor callable: all complete inside `asyncio.wait_for(..., 5)`, none raises. (b) Same, with callers dispatched via `run_in_assistant_chat_executor` and a `resolve` stub that first awaits `loop.run_in_executor(None, ...)`: all complete within 5 s.
- [ ] Run the file, expect PASS; run the revert check above, expect FAIL; restore.
