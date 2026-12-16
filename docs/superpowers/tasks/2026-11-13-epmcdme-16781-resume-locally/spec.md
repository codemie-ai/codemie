# EPMCDME-16781: shared resume_locally service

## Problem

Manual resume is inline in the router (`rest_api/routers/workflow_executions.py:409-515`). The port stub `BackendRecoveryPort.resume_locally` (`enterprise/workflow_recovery_service/port.py:52`) raises. The later launcher (16785/16816/16824) needs the same behavior. There is no resume path from `NEEDS_TRIAGE`. IN_PROGRESS is written today by `start_progress` in `on_workflow_start` (`workflows/workflow.py:1315-1320`), inside the run, after the executor is built.

## Goals

- One service, `resume_locally`, called by manual resume now and by the launcher later. Returns `started`, `not_applied` or `error`.
- Service flow: claim, build the executor and everything that can fail, write IN_PROGRESS under the held generation, then start the run.
- Resume from `NEEDS_TRIAGE` is part of the service.
- Every row write goes through the guarded writes of 16778/16779 (`update_guarded`, `Ownership`).
- The router becomes a thin caller of the service. Its HTTP behavior is unchanged: 409 for `not_applied`, 409 for `OwnershipLostError`, 500 for `error`.

## Design

- Location: `src/codemie/service/workflow_recovery/resume_locally.py` (sync core). The port method is `async` and calls the core through `asyncio.to_thread`. The router calls the core directly (it already runs in a thread pool).
- Signature: `resume_locally(execution_id, source, start, held_generation=None) -> ResumeLocallyOutcome`. `source` is `MANUAL`, `AUTOMATIC` or `OPERATOR` (NEEDS_TRIAGE). `ResumeLocallyOutcome` carries `result` (enum `STARTED`, `NOT_APPLIED`, `ERROR`), a `reason` and the value `start` returned (the router needs it for a stream response). The router keeps its own steps before the service: permission check, the 409 liveness check of !4834, request parsing. The service starts at the claim.
- `start` callback: the caller supplies it. It only schedules or returns the run (background task, stream, launcher task); it builds nothing that can fail. Executor build, user message and summary are done by the service before the IN_PROGRESS write, through a prepare step the caller also supplies (`prepare`, run before the write). If `prepare` raises, nothing is written to the row.

### Claim and generation

One rule: the service holds one generation on every path, writes the row under it, and this pod is the record owner when the run starts.

- Manual: `hooks.manual_resume_claim` returns the claimed generation (N+1) and a three-way result `claimed`, `refused`, `unmanaged`, instead of a string. The service sets the row column to the claimed generation with `set_recovery_generation` (guarded CAS from N), then writes under it.
- Operator (NEEDS_TRIAGE): `operator_resume(execution_id, expected_generation)`, then `claim(automatic=False)` so this pod is the owner. If the second step loses, result is `not_applied` and the row stays `NEEDS_TRIAGE`. Two simultaneous resumes give one `started`: only one `operator_resume` matches the expected generation.
- Automatic: the port passes `generation`. The service uses it and does not claim again. The port raises on `error`.
- `unmanaged` (flag off, or no recovery service): plain write, no generation; `started`. A claim exception with the flag on is `error`, not an unclaimed run. With the flag off, a NEEDS_TRIAGE resume clears the generation (`clear_generation=True`, story 16778).
- `not_applied` means: claim refused, or the triage step lost. `OwnershipLostError` on the write is reported as `not_applied` with reason `ownership_lost`, no release (today's rule, router keeps 409).
- A refused claim on a row that is not IN_PROGRESS: today the run still goes on. This ticket keeps that for the manual path: `refused` with a non-IN_PROGRESS row is treated as `unmanaged` (plain write, run starts). Assumption: read from router `:437-515`; verify in the plan.
- `error`: any other failure. The claim is released through `release_claim_on_error`. That releases the Redis record only; the row is untouched because the IN_PROGRESS write is the last step before `start`.
- If the IN_PROGRESS write itself succeeds and `start` then raises, the service restores `previous_status` through `update_guarded` under the same generation, then releases the claim and returns `error`. If that restore loses ownership it is logged and left; the row is then owned by whoever holds the newer generation.

### Status writer (D10)

- The service is the only writer of IN_PROGRESS for the execution it claims. It writes it last, after `prepare`.
- `on_workflow_start` no longer writes status when the service ran the resume. The run gets a flag `progress_written` set by the service; `start_progress` is skipped when it is true.
- Callers of `resume_execution=True` in `src/`: the router `workflow_executions.py:493` (goes through the service) and `sub_workflow_node.py:97`. The sub-workflow caller resumes a child row the service did not claim; it keeps the existing `start_progress` write, with `progress_written` false. So each row gets exactly one IN_PROGRESS writer per resume: the service for the claimed execution, the parent run for its children. The plan must check tests for further callers and the `stream_executor` named in the analysis (no hit in `src/`).
- `RECOVERING` stays with `mark_execution_recovering` and `NEEDS_TRIAGE` with `mark_execution_triage`; neither is changed here.

### Other

- The service makes no liveness decision. The claim decides; the router's 409 check for a dead sub-owner is the caller's and stays as it is in !4834. This ticket neither fixes nor duplicates it.
- Port wrapper: `asyncio.to_thread` work is bounded by a semaphore sized in the plan after measuring executor build time. Capacity checks stay with the launcher. When the port's `resume_locally` changes, the other two stub signatures are aligned with the package Protocol in the same edit.
- Permission for NEEDS_TRIAGE resume: the router's existing check applies unchanged (assumption; a stricter rule is not in scope).
- Alembic: no new revision. The head stays `c7d2e9a4b1f6`; the known two heads against origin/main are not touched.

## Acceptance criteria

1. `resume_locally` returns `started` when the claim is applied, `prepare` succeeded, IN_PROGRESS is written and `start` is called.
2. It returns `not_applied` when the claim is refused (IN_PROGRESS row), and writes nothing to the row.
3. It returns `error` on an unexpected failure and releases the claim; it never raises.
4. A resume from `NEEDS_TRIAGE` ends in IN_PROGRESS, written under the generation the service holds, with this pod as record owner. If the claim after `operator_resume` loses, the result is `not_applied` and the row stays `NEEDS_TRIAGE`.
5. Two simultaneous resumes of one `NEEDS_TRIAGE` execution give one `started`.
6. Manual resume with the flag on: row column N, held N+1; the service sets the column to N+1 and writes under it without `OwnershipLostError`.
7. The IN_PROGRESS write is refused when another owner holds a different generation (`OwnershipLostError`); the service then does not start the run and reports `not_applied`.
8. IN_PROGRESS is written once per resume per row. For the claimed execution only the service writes it; `on_workflow_start` skips it when `progress_written` is true. A sub-workflow child keeps its own single write.
9. When `prepare` fails, the row keeps its previous status (a FAILED or ABORTED row stays so). When `start` fails after the write, the row returns to its previous status and the result is `error`.
10. With the recovery flag off, manual resume behaves as before; a flag-off resume from `NEEDS_TRIAGE` writes IN_PROGRESS with `clear_generation=True`. A claim exception with the flag on gives `error`.
11. Manual resume uses the service and keeps its HTTP codes and the existing router tests green.
12. `BackendRecoveryPort.resume_locally` calls the service and uses the passed generation without a second claim; `test_port.py` is updated for it. The other two stubs still raise, with signatures aligned to the package Protocol.
13. Alembic has no new revision.

## Non-goals

- Launcher and detector (16785, 16816, 16824).
- Implementing `mark_execution_recovering` and `mark_execution_triage`.
- A liveness check in the service, and the 409 for a dead sub-owner in manual resume (fixed in !4834).
- Any Alembic change or merge of the known two heads.
- Changing the guarded-write primitives of 16778/16779.
- A stricter permission rule for NEEDS_TRIAGE resume.

## Decisions

- Service writes IN_PROGRESS last, after `prepare`, over writing it before the executor is built: a failed build must not leave a false IN_PROGRESS.
- Service is the single IN_PROGRESS writer for the claimed execution and `start_progress` is skipped via a `progress_written` flag, over removing it from `on_workflow_start`: sub-workflow children (`sub_workflow_node.py:97`) are not claimed by the service and keep their writer.
- `hooks.manual_resume_claim` returns the claimed generation and a three-way result, over a string: the service must write under the generation it holds.
- Service sets the row column to the claimed generation (N+1), over writing under N: a write under N makes the guard decorative.
- NEEDS_TRIAGE: `operator_resume` then `claim(automatic=False)`, over `operator_resume` alone: the run needs an owner in Redis.
- Automatic path uses the passed generation and does not claim again, over a second claim in the service.
- `unmanaged` runs a plain write and starts only with the flag off or no service; a claim exception with the flag on is `error`, over fail-open.
- A refused claim on a non-IN_PROGRESS row keeps today's behavior (run starts) on the manual path, over silently turning it into 409.
- Sync core with an `asyncio.to_thread` wrapper for the port, over an async core: the router and executor setup are sync.
- Caller-supplied `prepare` and `start` callbacks, over the service building and starting the run itself: manual resume needs the background-task/stream choice; the launcher has its own.
- `OwnershipLostError` mapped to `not_applied` without claim release, over `error`: keeps today's 409 and no-release rule.
- No liveness rule in the service, over reading the root execution's record: avoids a second rule beside !4834.
- The two `mark_execution_*` stubs are left unimplemented, over implementing them here: they belong to the detector tickets.
- On `start` failure after the write, restore `previous_status` with a guarded write, over leaving IN_PROGRESS.

## Open risks

- `operator_resume` semantics (bumps record generation, owner null) and the pinned package version against the workspace checkout are unverified.
- Whether `set_recovery_generation` can CAS the row from N to N+1 without a new primitive; it has no caller in `src/` today.
- Further `resume_execution=True` callers in tests, and `stream_executor` named in the analysis, are unverified.
- The refused-claim-on-non-IN_PROGRESS rule is read from the router and not confirmed against tests.
- The restore after a failed `start` can itself lose ownership; the window then stays with the newer owner.
- Semaphore bound for the port wrapper is not measured.
- !4834 and D10 text are not visible in the working tree.
- Alembic head against S1 must be rechecked after rebase.
