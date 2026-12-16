# EPMCDME-16785 — Backend adapter for the recovery detector

Story: `docs/stories/2026-11-03-workflow-recovery-pod-death-takeover/children/backend-adapter/story.md` (workspace). Facts: `technical-analysis.md` in this directory. Size L (23/36).

## Intent

The enterprise detector (package 2.3.51, branch EPMCDME-16784) reads candidates and sets `RECOVERING` only through `BackendRecoveryPort`. Today both members are stubs with old signatures (`enterprise/workflow_recovery_service/port.py:83-90`). The backend must implement them against the installed Protocol, and every place that lists statuses must treat `RECOVERING` as "waiting", not as "finished" and not as "stuck".

## Behaviour

**Candidates.** `list_recovery_candidates(status)` with `status` in `"IN_PROGRESS" | "RECOVERING"` (package member names; map to `WorkflowExecutionStatusEnum` by `.name`). It returns every root row (`parent_execution_id IS NULL`) in that status with non-null `recovery_generation`, with no limit. The query selects only narrow columns (no `history`/`checkpoints`). A second query reads the `IN_PROGRESS` step rows (`workflow_execution_states`, indexed by `execution_id`) for the returned ids. `RecoveryCandidate.execution_id` is the public `execution_id` column (the same id `resume_locally.py:118` resolves). `running_step` is the `name` of the most recently started `IN_PROGRESS` step, else null. `generation` = `recovery_generation`.

**Index.** A new Alembic migration on the branch head `c7d2e9a4b1f6` adds a partial index on `workflow_executions (overall_status)` where `parent_execution_id IS NULL AND recovery_generation IS NOT NULL AND overall_status IN ('IN_PROGRESS','RECOVERING')` (the stored PG labels are member names, migration `61378ecc7214:36`). It is built `CONCURRENTLY` in a non-transactional step (`op.get_context().autocommit_block()`, `postgresql_concurrently=True`, `if_not_exists=True`); the downgrade drops it `CONCURRENTLY` with `IF EXISTS`. No write block during a deploy. The index holds only managed roots that are live or waiting, so it is bounded by the number of active runs and not by the table, also after D6 marks every root as managed (nothing clears `recovery_generation` when a run ends).

**Mark.** `mark_execution_recovering(execution_id, reason, generation) -> bool` delegates to a new column-scoped writer on `WorkflowExecution`. The writer follows the 16778 convention (`workflow_execution.py:282-321`: Core `UPDATE … WHERE`, then a `rowcount` check). It runs one statement: `SET overall_status=RECOVERING, recovery_generation=:g WHERE execution_id=:id AND recovery_generation IS NOT NULL AND ((overall_status = IN_PROGRESS AND recovery_generation < :g) OR (overall_status = RECOVERING AND recovery_generation <= :g))`. It does not depend on the flag. It returns `True` when a row matched: an `IN_PROGRESS` row below the target is moved, and a repeat on `RECOVERING` with the same generation is a no-op that is reported as applied. It returns `False` and changes nothing for an `IN_PROGRESS` row already at the target (a resumed run), any other status, a lower target generation, an unmanaged row or a missing row. `reason` is not stored, because no column holds it and it lives in the Redis record. After the write, the old owner's `update_guarded(expected=old)` is refused by the existing guard (`:246`, flag on). A status set by this writer is safe only against guarded or column-scoped writers.

**Cost settle.** `WorkflowService.hydrate_execution_cost` (`workflow_service.py:494-498`) saves a settled cost with a full-row `update()`, which also writes `overall_status` with no guard and can put `IN_PROGRESS` back over a mark. It changes to a new column-scoped writer of `tokens_usage` only (a peer of `write_checkpoints`, `workflow_execution.py:242`) that does not touch `update_date`, as today.

**Status sets.** Next to `WorkflowExecutionStatusEnum` (`workflow_execution.py:42-51`) two named sets are defined once: `ACTIVE = {IN_PROGRESS, RECOVERING}` (a pod runs the run or will run it) and `TERMINAL = {SUCCEEDED, FAILED, ABORTED, INTERRUPTED}` (the members of `startup_recovery.py:24` today). The consumers below read them; a consumer with an extra rule composes it locally. `NEEDS_TRIAGE`, `NOT_STARTED` and `AUTHENTICATION_REQUIRED` are in neither set.

**Status handling.**
- Startup recovery (`startup_recovery.py:24`): `_TERMINAL_STATUSES` reads `TERMINAL`, with the same members and no behaviour change. A test pins that `RECOVERING` rows and their steps are untouched.
- History formatter (`workflow_execution_history_formatter.py` `_get_completed_executions`): "completed" = not in `ACTIVE` and not `NOT_STARTED`, so `RECOVERING` is not "completed".
- History view (`history_materializer.py`): a run in `ACTIVE` has no final output (`:131`) and stays visible without output (`:29`). In a `RECOVERING` run, steps still `IN_PROGRESS` are marked `interrupted`, not running (`:166`). `execution_status="RECOVERING"` passes through unchanged.
- Abort by conversation id: `get_in_progress_by_conversation_id` (`workflow_execution.py:363`) is renamed `get_active_by_conversation_id` and selects `ACTIVE`. Its only caller, `abort_by_conversation_id` (`workflow_execution_service.py:290`), and its tests move to the new name. Abort by execution id already sets `ABORTED` from any status (`:262`), and a test pins this for `RECOVERING`.
- Manual resume (`rest_api/routers/workflow_executions.py:495-499`): `proceed_if_refused` returns `status not in ACTIVE or (status is IN_PROGRESS and no running pod owns it)`. A `RECOVERING` row resumes only with a granted claim; `IN_PROGRESS` and other statuses keep today's rule. No other router change and no new writer.
- None of these depend on the flag.

**Port tests.** `tests/enterprise/workflow_recovery_service/test_port.py:66` (signature parity with 2.3.51, red today) turns green. `:75` changes to the 3-argument form.

## Acceptance criteria

1. `list_recovery_candidates("IN_PROGRESS")` returns all managed root `IN_PROGRESS` rows, no limit, with no children and no other statuses (PG test).
2. `list_recovery_candidates("RECOVERING")` returns only managed root `RECOVERING` rows (PG test).
3. An `IN_PROGRESS` root with null `recovery_generation` is never returned.
4. A candidate carries `execution_id`, `status` (member name), `running_step` (latest `IN_PROGRESS` step name or null) and `generation`.
5. A mark with generation 2 on `IN_PROGRESS`/gen 1 sets `RECOVERING` and gen 2 in one statement and returns True. The old owner's next guarded write is then refused (PG test, recovery flag on).
6. A repeat mark on `RECOVERING`/gen 2 with generation 2 changes nothing, raises nothing and returns True.
7. A mark on `ABORTED` (or any status other than `IN_PROGRESS`/`RECOVERING`, or a target generation below the row's) changes nothing and returns False.
8. Startup recovery leaves `RECOVERING` rows and their steps unchanged.
9. The history formatter does not list `RECOVERING` as finished. The view shows no final output for it and shows its `IN_PROGRESS` steps as interrupted.
10. Abort by execution id and abort by conversation id both set `ABORTED` on a `RECOVERING` run.
11. Criteria 8–10 hold with the flag off.
12. Open-source edition with the flag on: the backend starts and the detector does not run (existing `test_bridge.py:154` stays green).
13. Port member parameter names match the installed 2.3.51 Protocol (`test_port.py:66` green).
14. The new migration is the single head relative to `origin/EPMCDME-16767_workflow-recovery-pod-loss`.
15. A mark with generation 2 on `IN_PROGRESS`/gen 2 changes nothing and returns False.
16. A manual resume of a `RECOVERING` run does not proceed without a granted claim: when the claim is refused, the resume is refused.
17. A cost settle after a mark leaves the row `RECOVERING` at the marked generation (PG test).
18. `ACTIVE` and `TERMINAL` are defined once next to the enum, and the formatter, the view, abort by conversation id, the manual resume router and startup recovery read them.
19. The index migration builds and drops the index `CONCURRENTLY` outside a transaction, and a repeated upgrade or downgrade is a no-op.

## Non-goals

- Writing `recovery_generation = 1` at root start (D6, EPMCDME-16777).
- Launcher, claim, slots and `resume_locally` wiring (EPMCDME-16824).
- Stall and lease rules, `NEEDS_TRIAGE` writes and its set membership, the mass-outage guard, metrics.
- Any second writer of `IN_PROGRESS` after a claim (that writer is the 16781 resume service).
- Fixing the abort-during-resume race in `resume_locally._mark_in_progress` (EPMCDME-16824).
- Moving status consumers not listed above (`hooks.py:37`, `workflow.py:1405`, `workflow_execution_service.py:39`) to the sets.
- Changes to the enterprise package or its pin.
- UI, SDK and harness changes.

## Decisions

- Port signatures exactly as the installed 2.3.51 Protocol (a status argument for both calls) over the old `limit`/2-argument stubs — user.
- Return `bool` "applied" from `mark_execution_recovering` over `None` + exception (compatible with the Protocol's `-> None`; the detector ignores the result).
- A new column-scoped status+generation writer over a combination of `update_guarded` and `set_recovery_generation` (neither covers both columns; D2 needs one write).
- A guard of "managed, and `IN_PROGRESS` with row generation < target or `RECOVERING` with row generation <= target" over "row generation <= target" for both statuses (a stale mark must not flip a resumed run at the same generation; takeover `+1` and repair `=record` still pass; the generation never goes down).
- A same-generation repeat on `RECOVERING` reported as applied over not applied (idempotent and silent, as AC 6 asks).
- `reason` dropped in Postgres over a new column (Redis holds it; no schema growth).
- A partial index on `overall_status` for managed roots in `IN_PROGRESS`/`RECOVERING` over no index, a full status index or managed roots of any status (no limit on the call; the index stays bounded by live runs after D6).
- A `CONCURRENTLY` index build in a non-transactional step over a plain build inside the migration transaction (no write block on `workflow_executions` during a deploy).
- Two narrow queries (rows, then steps by id) over loading full `WorkflowExecution` rows.
- `running_step` = the name of the latest-started `IN_PROGRESS` step over a list or `state_id` (the package field is a single string).
- Candidate `execution_id` = the public `execution_id` column over the row `id`.
- `RECOVERING` steps that are still `IN_PROGRESS` are shown as interrupted in the view only, with no write to step rows.
- D6 (generation 1 at start) recorded as a known limit over implementing it here — user.
- One place defines status sets (`ACTIVE`, `TERMINAL` next to the enum) over per-consumer status lists (a new status becomes one membership change, not a sweep).
- `NEEDS_TRIAGE` in neither set over `ACTIVE` or `TERMINAL` (no pod runs it, yet an operator may resume it; nothing writes it yet; the triage story sets it with one line).
- Startup recovery reads `TERMINAL` over keeping its own tuple (same members, one definition).
- Rename `get_in_progress_by_conversation_id` to `get_active_by_conversation_id` over keeping the old name (it now returns `RECOVERING` rows too).
- A refused manual claim on a `RECOVERING` row never proceeds over the owner-liveness rule used for `IN_PROGRESS` (only a granted claim may resume a run the platform is recovering).
- Cost settle through a column-scoped `tokens_usage` writer over the full-row `update()` (a read path must not write `overall_status` over a mark).
- The abort-during-resume race handed to EPMCDME-16824 over a fix here (the fix belongs to the resume service).

## Known limits and risks

- Without D6 (16777), no fresh run is managed, so `IN_PROGRESS` candidates stay empty at runtime except for rows resumed through `resume_locally`.
- The detector ignores the `bool` result. "Not applied" is visible only to backend callers and tests.
- The UI rendering of `execution_status="RECOVERING"` as "waiting" lives in `codemie-ui` and is unverified. SDK and harness status catalogs are not checked.
- A failed concurrent build leaves an INVALID index that `IF NOT EXISTS` then skips; the repair is a manual drop and rerun. The non-transactional step is not serialised by the `alembic_version` lock, so two pods may start it at once; `IF NOT EXISTS` is expected to make the second a no-op (unverified).
- An abort during a resume can be overwritten: `resume_locally._mark_in_progress` (`resume_locally.py:79-88`) writes `IN_PROGRESS` guarded by generation only. Abort by conversation id now reaches `RECOVERING` rows too. EPMCDME-16824 must make that write conditional on the row not being `ABORTED`.
- Other full-row `update()` callers that can run while a run is `IN_PROGRESS` are not checked; each can undo a mark like the cost settle did.
- Parallel branches can hold several `IN_PROGRESS` steps, and only one is reported.
- The enterprise pin is a git branch, not a released version, and this task does not change it.
- `NEEDS_TRIAGE` is still treated as finished by the formatter and the view until the triage story sets its membership.
