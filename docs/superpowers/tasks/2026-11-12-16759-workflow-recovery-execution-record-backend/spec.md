# EPMCDME-16759: Backend hooks for the workflow recovery execution record

Source of requirements: the approved story `docs/stories/2026-11-03-workflow-recovery-execution-record/children/workflow-recovery-execution-record-backend/story.md` (AC, D1-D24 are final). This spec only fixes the backend details the story leaves open. Research: `technical-analysis.md` (same folder).

## Goal

A root workflow execution gets a Redis recovery record when it starts, keeps it true while it runs (progress), and releases the owner when the run ends. The backend calls the package service `WorkflowRecoveryService` (branch EPMCDME-16758) directly (D20). Flag off, open-source edition, or Redis down: behavior is as today, no record.

## Behavior

- **Service access.** `bridge.py` keeps a module-level holder set by `attach_workflow_recovery` and cleared by `detach_workflow_recovery`. A new function `get_workflow_recovery_service()` returns the service or None. A new module `enterprise/workflow_recovery_service/hooks.py` holds the hook functions (create, progress, release terminal, release interruption, manual-resume claim). Each hook returns at once when the service is None, and catches `RecoveryRecordError` (fail open): one warning with execution id and exception class name only, no URL or password.
- **Root test.** Root = `parent_execution_id` is None. Create and release hooks run for roots only. Progress resolves a child to its root by walking `parent_execution_id` (cached on the `WorkflowExecutionService` instance).
- **Create at normal start.** `WorkflowExecutor` gets a flag `manage_recovery` (default False). The normal-start routes (background and streaming) pass True. In `on_workflow_start` (`workflows/workflow.py:1213`), for a root, not a resume, with the flag, call `create` before the first step. CREATED: run. ALREADY_EXISTS: do not run. Error: warn, run unmanaged. Evaluation runs (`workflow_evaluation_service.py:143`) and the executor fallback keep the default False, so they are never managed (D12).
- **Manual resume.** The resume route (`workflow_executions.py:380`) calls `manual_resume` before the `try` that wraps executor creation, so a 409 `ExtendedHTTPException` ("execution is already owned by a running pod") is not rewrapped as 500 (same place as the existing 403, :396). APPLIED: run. NOT_APPLIED: 409 only when the row is marked managed (see Decisions); otherwise run as today without a record. If starting the executor fails after APPLIED, the `except` calls release at interruption (D21).
- **Terminal and interruption.** Hooks sit inside `WorkflowExecutionService` after the Postgres write, and only on the path that really wrote:
  - `finish()` after writing SUCCEEDED: release terminal SUCCEEDED. When it keeps `AUTHENTICATION_REQUIRED`: release at interruption.
  - `fail()` after writing FAILED: release terminal FAILED.
  - `abort()` after writing ABORTED, on any pod: release terminal ABORTED (clears owner, retention set; D14).
  - `interrupt()` after writing INTERRUPTED: release at interruption.
  - Early returns on an already ABORTED row call nothing. The hook uses the status just written, so ABORTED wins by write order, and the package refuses a second release.
- **Progress.** One call in `finish_state` (`workflow_execution_service.py:480`) after the step write, with the root id, `checkpoint=True`. The package applies the throttle (D8). Parallel children call from separate threads; the package keeps the later `last_progress_at`.
- **Pin.** `pyproject.toml:57` branch changes from `EPMCDME-16729` to `EPMCDME-16758`. Lock only with `uvx --from poetry==2.4.0 poetry lock`; review that the lock diff touches `codemie-enterprise` only.

## Acceptance criteria

The story AC are the criteria, unchanged. Two are adapted:

1. "Published version" pin: here it is a git ref of branch EPMCDME-16758 (user decision).
2. Real-Redis end-to-end test (marker `real_redis`, opt-in): owner A, generation 1, release to owner null with retention, claim from pod B not applied. The `lease_renewed_at` growth part needs the registry (16735), absent today; it is asserted only if the lease loop can run.

All other tests are unit tests with a mocked service: four start paths, child no-record, child progress to root, parallel children, three writers plus ABORTED-wins, abort from non-owner, Redis down warning, 409 and unchanged status, ALREADY_EXISTS, flag off and open-source without any `codemie:workflow:recovery:` key.

## Non-goals

- No caller of claim, hand over, hand over planned, or operator resume; no detector or launcher; no `RECOVERING` or `NEEDS_TRIAGE`.
- No Postgres write and no `recovery_generation` column or write guard (16777/16779).
- No registry or `is_execution_live` (16735); no change to `BackendRecoveryPort`.
- No fix of `finish()` overwriting `fail()` (base_node:406), of `abort()` without a terminal guard, or of the single `active_sub_execution_id`.
- No harness run; no OpenAPI baseline change expected (existing exception responses are not listed).
- Evaluation runs and the executor fallback are not managed (D12).

## Decisions

- Service reached through a module-level holder in `bridge.py` over passing it through `app.state` and request objects: worker threads have no request.
- Hooks live in one new `hooks.py` over inline calls in each caller: one fail-open and logging place.
- Create runs in `on_workflow_start` on the worker thread over in the route: the Redis call is blocking and the route is async.
- `manage_recovery` executor flag (default False) over detecting evaluation by caller: simplest way to tell normal starts from evaluation and fallback (D12).
- Manual-resume claim in the route before the `try` over inside it: avoids the 500 wrapper.
- Release hooks inside the status writers after the write over in `_execute_workflow_stream`: the abort route does not go through the executor.
- ABORTED-wins by write order and early return on ABORTED, no extra check in the hook.
- Progress for a child resolves the root by walking the parent chain, cached per service instance, over adding a root id to the executor.
- NOT_APPLIED on manual resume means 409 only when the row has a non-null `recovery_generation` (read with `getattr`, None when the column is absent), because the package answers NOT_APPLIED both for "owned" and for "no record" and the marker column comes with 16777. Until then the 409 does not fire in production and the resume runs as today.
- Pin by git ref of EPMCDME-16758 over a published version — user.

---

## Amendment A1 (spec gate, user decision 2026-11-12) — closes AR-2, supersedes the `recovery_generation` condition

The 409 on a manual resume no longer depends on the `recovery_generation` column. After `manual_resume` answers NOT_APPLIED, the resume route reads the record of the execution:

- Record exists and `owner_pod_id` is not null → HTTP 409 through `ExtendedHTTPException` (execution is owned by a running pod). No run is started, the status is not changed.
- No record (execution started before the flag) → the resume goes on as today. AC2 stays true.
- The read itself fails (Redis error) → fail open: log one warning line without Redis URL or password; the resume goes on as today.

The read happens before the route's `try`, so the 409 is not rewrapped as 500. Tests cover both cases (owned → 409, no record → resume runs) plus the read error.

The package service on branch EPMCDME-16758 has no public read method (`RecoveryRecordStore.get` is reached only through the private `service._store()`). The plan must pick the least bad reader and name it: first a public accessor if one exists on the pinned ref, else the `get` of the store through one small wrapper in `hooks.py`, so that only one place touches the private member. Do not change the package in this task.

## Amendment A2 (user decision) — AR-4 is a known limitation

The lease is not renewed until the registry story 16735 lands, and a takeover on a stale lease does not exist before S3, so in S1 nothing breaks. This goes to the MR description as a known limitation. It is not a change in code. The runtime lens is not re-run.

## Amendment A3 (MR !4834 review, user decision 2026-11-13) — supersedes parts of A1 and of "Behavior"

- **409 only for a running owner (review P1).** An owner alone does not block a resume: in S1 nothing clears the owner of a dead pod, so the A1 rule gave a 409 forever after pod loss. The resume route returns 409 only when the claim is NOT_APPLIED, the Postgres row is IN_PROGRESS, and the owner still runs the execution: this pod holds it, or another pod has a fresh heartbeat (`PodHeartbeatReader.is_stale` is False). An owner equal to this pod's id with nothing held is a leftover of an earlier process. Any read error counts as not owned (fail open, as in A1). Limit: a restarted pod that gets the same `POD_NAME` (StatefulSet) and a fresh heartbeat still blocks a resume that reaches another pod; a Deployment gives a new name.
- **Lost reply on create (review P2).** Fixed in the package (MR !84, user decision): `create` reads the record after `RecoveryRecordError` and holds it when it is ours at the requested generation. This replaces "Do not change the package in this task" of A1 for this one point.
- **ABORTED early returns (review P2).** "The package refuses a second release" is false for ABORTED. When `finish`, `fail`, `interrupt` or `mark_authentication_required` find the row ABORTED and this pod still holds the root execution (abort before the record existed, or abort from another pod), they release ABORTED again. A normal start skips `create` on a row that is already ABORTED.
- **Hooks (review P3).** All hooks are fail open for any exception, not only `RecoveryRecordError`. The service, the record store and the heartbeat reader share one Redis client; the bridge keeps one copy of the service (the module holder, not `app.state`). A failed resume start after a claim of a terminal execution releases with that terminal status again, so the record keeps its expiry. `interrupt()` and the progress write call Redis outside the execution lock, after the Postgres writes and the event.
