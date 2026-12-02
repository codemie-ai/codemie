# EPMCDME-17988: Project-member budget sync deadlocks the default executor

## Problem

A chat start runs `_ask_assistant` on the default asyncio executor (`rest_api/routers/assistant/execution.py:205`). Model creation calls `ensure_project_member_runtime_ready_sync` (`llm_factory.py:1029`), which hands the sync coroutine to the main loop and waits with no timeout (`project_member_runtime_sync.py:407-408`). That coroutine calls `LiteLLMBudgetProvider.sync_member_allocation`, and its provider call goes back onto the same default executor through `asyncio.to_thread` (`budget_provider_adapter.py:1387`). When every default-executor thread is blocked in the bridge, the provider call never starts. Every other default-executor user in the process stalls too: `asyncio.to_thread` routes and async DNS. The coroutine also opens a DB session (`:107`). When the pool has to open a new connection, the database host name is resolved on the default executor (architecture review AR-1), so the same cycle can form without the provider call.

## Approach

1. **Single-member provider call on its own pool.** `sync_member_allocation` runs `service.sync_project_member_budget_assignment` on a second instance of `ProjectMemberSyncExecutor` (`project_member_sync_executor.py:55-118`). The instance has its own size setting and is used only by single-member syncs, so admin bulk syncs on the batch instance (`budget_provider_adapter.py:1425`) cannot queue ahead of them. It shuts down in the same lifespan hook (`main.py:1186-1207`). All callers of the method change this way; the provider interface does not. One function in `project_member_sync_executor.py` decides where the call runs: on that instance when the running loop is the registered main loop (`core/event_loop.get_main_event_loop`), on `asyncio.to_thread` otherwise. The other case is, for example, the bridges' `asyncio.run` fallback (`project_member_runtime_sync.py:354-368, 413-427`), whose default executor belongs to that loop alone. The loop-binding error (`project_member_sync_executor.py:80-84`) is therefore never reached. The module docstring stops saying the pool is for batch sync only.
2. **Bounded bridge.** `ensure_project_member_runtime_ready_sync` waits at most 30 s (one module constant) on both paths. The main-loop path calls `future.result(timeout=…)` and re-raises the timeout as `RuntimeError` naming project, category and user. The fallback path calls `join(timeout=…)`, then raises `RuntimeError` if the thread is alive, as `resync_project_member_allocations_sync` does (`:351`, `:368-371`).
3. **Timeout fails closed.** The timeout propagates like any other sync failure. Chat (`llm_factory.py:1367-1369`), embedding (`:1421-1423`) and speech-to-text re-raise it, so model creation fails and enforcement is never skipped.
4. **No cancellation.** On timeout the bridged coroutine is not cancelled. It finishes in the background and persists the member's provider metadata, so the next chat start skips the sync (`project_member_runtime_sync.py:128-143`). The bridge adds the abandoned future to `core/event_loop._background_futures` through a small `adopt_background(future)` next to `run_in_background`. It logs `budget_event=runtime_member_sync_abandoned` with the member key, and logs completion from a done callback.
5. **Single-flight per member.** On the main loop, `ensure_project_member_runtime_ready` keeps an in-flight task map keyed by (project_name, budget_category, user_id) and checks it before any session opens. A second caller awaits the existing task under `asyncio.shield` instead of starting its own. A retry after a timeout therefore joins the abandoned sync instead of queueing another one.
6. **No session held across the provider call.** The coroutine reads what the provider call needs (allocation id, effective budget id, the fields `sync_member_allocation` reads) and closes that session before awaiting the provider. It then writes the provider metadata and `effective_budget_id` in a short second session. Today `effective_budget_id` is written through the ORM object set at `:198` and committed at `:259`.
7. **Chat routes off the default executor.** `_ask_virtual_assistant`, `_ask_assistant` and `_ask_assistant_resume` (`execution.py:152/205/241`) run on a new dedicated named pool. They go through one helper next to the named pools in `rest_api/routers/utils.py:40-55`, which copies contextvars as `asyncio.to_thread` does. The pool has one new size setting in `configs/config.py`. It must not be `assistant_executor`, because the setup thread hands work to that pool. Bridge waiters from chat starts then never occupy the default executor that the bridged coroutine may need.
8. **The invariant is written down.** A comment on the bridge says that nothing a bridged coroutine awaits may use the main loop's default executor while its callers can be default-executor threads, and it names the entry points that still are (see Non-goals).

## Acceptance criteria

- AC1: The single-member provider call never queues on the default executor, and the bridge waiters of the three assistant routes do not run on it. No circular wait forms through either, and unrelated default-executor work keeps running.
- AC2: `ensure_project_member_runtime_ready_sync` returns or raises within the deadline on both paths. A timeout raises `RuntimeError` naming project, category and user, fails model creation, and never skips enforcement.
- AC3: A regression test uses a live main loop with a small fixed default executor (`loop.set_default_executor`) and stubs the budget lookup and LiteLLM service. It runs more concurrent bridge calls than the executor has threads, all needing provider work. With the provider stub returning at once, every call succeeds (none raises), and all calls plus an unrelated default-executor task complete within a test deadline shorter than the bridge deadline, which the test patches down. A variant has its callers dispatched through the new route helper and a coroutine that awaits a default-executor callable before the provider call; it also completes without hanging.
- AC4: On the main loop, `sync_member_allocation` runs the provider call on the single-member executor instance. On another loop it uses `asyncio.to_thread` and does not raise the loop-binding error. Admin batch syncs use the batch instance only. The tests reset both executor singletons and register, then clear, the main loop.
- AC5: A timed-out bridge call does not cancel the coroutine. The coroutine's metadata write still happens, in the second session, and it is logged as abandoned and then completed. Concurrent callers for the same member share one sync.
- AC6: No DB session is open while the coroutine awaits the provider call.
- AC7: Successful sync, skip when metadata is current, the own-credentials bypass (`llm_factory.py:792-809`), the existing failure-to-exception behavior and the batch path are unchanged. Existing tests pass with only the mocks updated for the new timeouts, session split and executor routing.

## Non-goals

- An end-to-end async model-construction chain.
- Moving the other model-building entry points off the default executor: IDE (`ide.py:170`), A2A (`a2a/server/codemie_task_manager.py:113, 303`), webhook (`webhook.py:85`) and conversation analysis (`conversation_analysis_service.py:181`). This is a follow-up with their owners, and `projects/crud.py:352` stays unchanged too.
- Moving the other `asyncio.to_thread` adapter methods.
- A new HTTP status for sync timeouts. Timeouts raise `RuntimeError`; the async wait raises its subclass `MemberSyncWaitTimeoutError`.
- ~~A deadline on the proxy path's await of the sync.~~ Changed after MR review: async callers of the shared sync (the LLM proxy at `proxy_router.py:1263`) now also wait at most `RUNTIME_SYNC_TIMEOUT_SECONDS` and fail closed, so AC2's bounded failure holds on every path. The shared sync keeps running after a caller's deadline.
- Health-endpoint changes, or changes to proxy httpx/DNS behavior.
- Merging the two sync bridges into one helper, or changing resync's timeout behavior.
- Setting or resizing the default executor in production code.
- A configuration setting for the deadline.

## Decisions

- Reuse the `ProjectMemberSyncExecutor` class over a new pool type or an end-to-end async rewrite: how to get the provider call off the default executor.
- Move all single-member syncs over only the chat-start path: which callers change executor. — user
- A second executor instance with its own size setting over sharing the batch instance: whether chat starts queue behind admin bulk syncs. — user, answers AR-3
- Keep `asyncio.to_thread` on non-main loops over always using the executor: how the fallback loops avoid the executor's loop-binding error.
- A fixed 30 s deadline over a configuration setting: how long the bridge waits.
- Bound both the main-loop wait and the fallback join over only the main-loop wait: which waits get the deadline.
- Raise on timeout through the existing fail-closed path over `run_coroutine_blocking`, which returns None: what a timeout does to enforcement.
- Let the abandoned sync finish in the background over cancelling it: what happens to the coroutine after a bridge timeout. — user
- Single-flight per member over one sync per caller: what a retry does while a sync for that member is in flight.
- Split the read and write sessions over one session held across the provider call: whether a pending sync holds a DB connection.
- Run the three assistant chat routes on a dedicated named pool over leaving them on the default executor: whether chat-start bridge waiters can fill the executor the bridged coroutine needs. — user, answers AR-1

## Open risks

- The other entry points (see Non-goals) still wait on the main loop from default-executor threads. The invariant comment protects them, but no test does.
- The LiteLLM admin client's own HTTP timeout and retries are unverified (external `codemie_enterprise`), so how long an abandoned sync holds a single-member slot is unknown.
- Single-flight is per process. Concurrent syncs for the same member in different pods can still duplicate provider writes, and idempotency of `sync_project_member_budget_assignment` is unverified.
- There is no per-request bound: a model build that bridges for several candidate projects can wait 30 s for each.
- On fallback timeout, the non-daemon thread keeps running, as it does for resync.
- The sizes of the two new settings (chat-route pool, single-member executor) are chosen without load data.
