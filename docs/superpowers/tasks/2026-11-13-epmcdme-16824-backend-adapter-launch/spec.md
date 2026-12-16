# EPMCDME-16824 — Backend adapter for the claim and the start (spec)

Story: `story.md`. Research: `technical-analysis.md`. Size M (20/36).

## Intent

The enterprise package (codemie-enterprise `EPMCDME-16816`, v2.3.52) claims a RECOVERING execution in Redis and reserves a slot, then calls `BackendRecoveryPort.resume_locally(execution_id, generation)`. Today the backend cannot serve this call: the port has a second slot (an asyncio semaphore, `port.py:40-51`), returns `None` (the launcher then keeps the claim and the slot for ever), has no executor factory (`bridge.py:130`), and the AUTOMATIC IN_PROGRESS write is generation-only, so an abort that commits first is overwritten (analysis §2 "Task Statements", `workflow_execution_service.py:276`). This task makes the automatic path start the run safely, once, from its last checkpoint.

## Behaviour

1. **Port contract.** `BackendRecoveryPort` matches the installed package Protocol:
   - `reserve_slot(execution_id) -> bool` and `release_slot(execution_id) -> None`, sync, delegate to the registry with `config.WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD`.
   - `async resume_locally(execution_id, generation) -> StartResult`: runs the sync service with `asyncio.to_thread`, no semaphore; STARTED → `StartResult.STARTED`, NOT_APPLIED → `StartResult.NOT_APPLIED`, ERROR → raise.
   - `is_draining()` returns `False`. `is_execution_live` keeps reading the execution registry (`port.py:75`), not the HeldExecutions record.
   - The module docstring describes this contract.
2. **Registry slot by id.** `ExecutionRegistry.reserve_slot(execution_id, limit) -> bool`: True and no second slot when the id already holds a pending reservation; False at the limit. `release_slot(execution_id) -> None`: drops the pending reservation of the id; no-op for an unknown id, a second call, or an id whose reservation `run()` already converted. A STARTED run's slot ends with the run, because `run()` converts the reservation (`execution_registry.py:65`). On NOT_APPLIED and on ERROR the launcher releases the slot; on STARTED the start thread's `finally` and the `run()` conversion do.
3. **Conditional write.** `WorkflowExecution.mark_in_progress_from_recovering(execution_id, generation) -> bool`, next to `mark_recovering` (`workflow_execution.py:383`): one `UPDATE ... SET overall_status='IN_PROGRESS', <update date> WHERE execution_id=:id AND overall_status='RECOVERING' AND recovery_generation=:g`; returns `rowcount == 1`. Writes only those two columns; the generation is not changed.
4. **Automatic order in `resume_locally.py` (source AUTOMATIC only).** No claim (as today); no `set_recovery_generation`; the conditional write runs before `prepare`. Write not applied → `NOT_APPLIED` (reason `status_changed`), no executor, `start` not called. Write applied → `written` is set at once → `prepare` → `start`. A failure after the write keeps the ERROR outcome, but the revert is a mirror conditional write (`SET overall_status='RECOVERING' WHERE execution_id=:id AND overall_status='IN_PROGRESS' AND recovery_generation=:g`), not `_restore_status`, so an abort committed in the window stays. MANUAL and OPERATOR keep their current order and write.
5. **Automatic callbacks.** New module `src/codemie/service/workflow_recovery/automatic_resume.py` builds `prepare`/`start` without an HTTP request: load the execution and its workflow config; resolve the owner from `execution.created_by.user_id` as `resolve_trigger_user` does (`triggers/bindings/utils.py:24`); a missing or inactive owner raises. Before it builds the executor it applies the manual endpoint's checks (`workflow_executions.py:429-438`): the owner has READ on the workflow config (`Ability(user).can(Action.READ, workflow_config)`) and the workflow is not AUTONOMOUS; a refusal raises (ERROR → launcher `_fail_start`). It creates the request summary and sets the prompt-cache flag to its default, as the manual `prepare` does (`:456-466`); no request headers, no files, no user input. Then `WorkflowExecutor.create_executor(..., resume_execution=True, execution_id=..., user_input=None)`. `start` runs the executor's `stream` in a daemon thread and calls `release_slot(execution_id)` in `finally`. The port uses this factory by default; `bridge.py` passes nothing new. The router is not changed.
6. **Continue from the checkpoint.** `resume_execution=True` gives `inputs=None`, so LangGraph resumes from the last stored checkpoint; the unfinished step re-runs (`put_writes` is a no-op, `checkpoint_saver.py:123`). The executor's guarded writes use the claimed generation: the plan passes the held generation (the `Ownership` given to `prepare`) into the executor if the executor/ownership API allows it; otherwise the executor's re-read of the row at start (`workflow.py:1346`), which holds g after the conditional write, is accepted, and a later takeover that refuses its writes is correct behaviour.
7. **Run identity.** An automatically resumed run has no user bearer token, as scheduled and trigger runs have none. A tool that calls out as the user fails closed, and the run ends with that failure status. No token is stored.

## Acceptance criteria

- AC1: RECOVERING row at generation g, automatic resume with g → one conditional write sets IN_PROGRESS, generation stays g, executor starts, port returns `StartResult.STARTED` (story AC1).
- AC2: Row final, NEEDS_TRIAGE, IN_PROGRESS, or at another generation → row unchanged, no executor, `start_progress`/`resume_states` not called, port returns `StartResult.NOT_APPLIED` without error (story AC2).
- AC3: Abort committed after the claim and before the write → row stays ABORTED, `NOT_APPLIED`; real-PG test (story AC3).
- AC4: After STARTED, the executor's next guarded write at the claimed generation is accepted (story AC4).
- AC5: `reserve_slot` True under the limit, True without a second slot for a held id, False at the limit; `release_slot` twice-safe and safe for an unknown id (story AC5).
- AC6: For a workflow whose steps do not need the user's request token, a resumed run continues after the last completed step, re-runs the running step, ends with its normal final status, and its slot is freed when it ends; a start that fails before `run()` frees the slot.
- AC7: Port `resume_locally` never holds its own semaphore; an ERROR outcome raises.
- AC8: `test_port` protocol-signature test passes against v2.3.52; `is_draining` test asserts False; `is_execution_live` is True only while the registry holds a live run for the id, and False for an id that has only a HeldExecutions record or only a pending slot.
- AC9: Conditional-write tests run on real PG (`pg_engine`, `TEST_LOCAL_PG_URL`).
- AC10: MANUAL and OPERATOR resume behaviour and their existing tests unchanged.
- AC11: Flag off, no `features:workflowRecovery` component, or open-source edition → recovery never calls `resume_locally` or the slot calls, no status changes; a test confirms the bridge starts nothing with the flag off (story AC7, AC8).
- AC12: An owner without READ access to the workflow config, or an AUTONOMOUS workflow → no executor, no run, the call raises.
- AC13: An abort committed between the conditional write and a `prepare` that raises → row stays ABORTED; real-PG test.

## Non-goals

- No backoff, jitter, retry time, drain logic, detector rule, or generation change (story AC9, NG1).
- No change to the launcher loop, the Redis claim, or the order of checks (story NG2).
- No `claim_stale` handling for a pod lost between claim and write (story NG1).
- Not in this task (parallel MR EPMCDME-16781-review): operator-path changes in `resume_locally.py`, double release, NULL generation on operator resume, route snapshot, dead `release_claim_on_error`, `held_generation` validation on the AUTOMATIC path.
- No change to `mark_execution_triage`, the abort path, or the manual endpoint.
- No stored user tokens; no triage for workflows that need the user's token.

## Decisions

- Slot API keyed by id in the registry over reusing object-keyed `reserve`/`release` — how the port meets the id-keyed package contract — user
- Duplicate-id reserve returns True over refusing it — what a second reserve of a held id answers — user
- New column-scoped classmethod next to `mark_recovering` over a status condition inside `_mark_in_progress` — how the abort race is closed — user
- Conditional write before `prepare` over after it, for AUTOMATIC only — whether a not-applied write may build an executor — user
- No `set_recovery_generation` on the automatic path over keeping the same-value CAS — whether the generation may change — user
- Request-free factory in a new `automatic_resume.py` used by default over a factory argument wired in `bridge.py` — where the executor is built — user
- Factory repeats the manual endpoint's READ and AUTONOMOUS checks, request summary and prompt-cache default over extracting a shared builder from the router — the parallel 16781-review MR changes the resume route, so an extraction now would conflict — user, answers AR-1
- In-process factory over a signed loopback call to the manual resume endpoint — the endpoint claims by itself (MANUAL) and would claim a second time — user, answers AR-1
- Mirror conditional revert to RECOVERING over `_restore_status` after a failure past the write — whether an abort in that window may be undone — user, answers AR-2
- `written` set right after the conditional write over after `prepare` — whether a failed `prepare` leaves IN_PROGRESS with no run — user, answers AR-2
- Claimed generation passed into the executor when the API allows it, else the re-read of the row accepted, over a new refusal in `on_workflow_start` — which generation the executor writes with — user, answers AR-3
- Run without a user token and let a token-dependent tool fail closed over sending such workflows to triage — what automatic resume does for workflows that call out as the user — user, answers AR-4
- Landing order: this MR stacks on 16785 (!4862) into S1, 16781-review lands into S1 independently, the second to land rebases, over a fixed sequence — how the two MRs share the AUTOMATIC branch of `resume_locally.py` — user
- Daemon thread with `release_slot` in `finally` over relying on `run()` alone — how a start that never reaches `run()` frees its slot — user
- Port runs the service via `asyncio.to_thread` without a semaphore over keeping the semaphore — the duplicate slot mechanism — user
- Missing `created_by` treated as an inactive owner (raise) over a stand-in user — the case the owner rule does not name

## Assumptions and risks

- This MR owns, in the AUTOMATIC branch of `resume_locally.py`: skipping `set_recovery_generation`, the conditional write before `prepare`, and the conditional revert. 16781-review owns `held_generation` validation and the operator/manual items.
- `prepare` (executor build) must finish inside the launcher's 30 s `PortCaller` timeout; a timeout keeps claim and slot (package behaviour).
- Known existing limitation: an abort that commits after the conditional write while the run goes on is overwritten by the run's later writes (abort is an unguarded full-row write); not changed here.
- The pin is a git branch ref (`pyproject.toml:57`); a release tag must replace it before merge.
