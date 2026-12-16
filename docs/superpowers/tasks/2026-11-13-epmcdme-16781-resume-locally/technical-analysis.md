# Technical Research

**Task**: workflow recovery resume_locally execution claim
**Generated**: 2026-11-13
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-16781 общий resume_locally для ручного и автоматического восстановления. один сервис, его вызывают ручной resume и (позже) лаунчер. результат: started / not_applied / error. по D10 статус IN_PROGRESS пишет этот сервис после claim, второго писателя статуса не добавляй: RECOVERING пишет mark_execution_recovering, NEEDS_TRIAGE пишет mark_execution_triage. сюда же входит путь triage, то есть resume из NEEDS_TRIAGE. все записи идут через guarded write из 16778/16779. Ветка EPMCDME-16781 стеком на 16779 (MR !4852, !4838, !4834 в стеке). Лаунчер и детектор (16785, 16816, 16824) не делать. В !4834 открыт P1: ручной resume вечно отвечает 409, когда под-владелец мёртв — чинится там; не закладывать эту ошибку в общий сервис. Alembic: относительно S1 (EPMCDME-16767_workflow-recovery-pod-loss) head должен быть один.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: one service that resumes an execution on this pod (manual and automatic).
- Manual resume today lives inline in the router: `src/codemie/rest_api/routers/workflow_executions.py:409` `resume_workflow_execution` (PUT `/workflows/{id}/executions/{id}/resume`). Sync def, runs in thread pool. Order: read row -> `issued_generation = execution.recovery_generation` (:437) -> `recovery_hooks.manual_resume_claim` (:440) -> 409 if NOT_APPLIED and status IN_PROGRESS and `is_owned_by_running_pod` (:442-452) -> inside `_release_claim_unless_taken_over` (:87): create request summary, optional `append_user_message_on_resume(..., ownership=Ownership(held=issued_generation, root_execution_id=execution_id))` (:463), `WorkflowExecutor.create_executor(resume_execution=True)`, then `background_tasks.add_task(workflow.stream)` or streaming. Any Exception becomes 500 (:505). `OwnershipLostError` becomes 409 and skips the claim release (:96-104).
- Claim: `src/codemie/enterprise/workflow_recovery_service/hooks.py:112` `manual_resume_claim` -> returns `applied` / `not_applied` / `unmanaged` (no service, or any exception). Wraps package `WorkflowRecoveryService.manual_resume` (`codemie-enterprise/.../service.py:232`), which returns `ResumeResult(result, generation)`; an applied claim is held at the new generation; on `RecoveryRecordError` the record is read and held if owned by this pod. Package `claim(execution_id, generation, automatic=True)` (service.py:216) is the automatic variant; not called anywhere in the backend. `operator_resume(execution_id, expected_generation)` (service.py:249) resumes a `NEEDS_TRIAGE` record, owner stays null, this pod holds nothing afterwards; not called in the backend.
- Release on failure: `hooks.py:153` `release_claim_on_error` (terminal previous status -> `safe_release_terminal`, else `safe_release_interruption`).
- Status write on resume exists today: `workflow.py:1315-1320` `on_workflow_start` (resume branch) re-reads the row, calls `_acquire_ownership` (:1282, holds the row's `recovery_generation`; child holds its root's), then `WorkflowExecution.start_progress(ownership)` (`workflow_execution.py:447`) sets `IN_PROGRESS` via `ownership.write_row`. This runs inside `stream()` in a background task, after the HTTP handler returned. Consumers: all resume paths through `WorkflowExecutor`.
- Port stub: `src/codemie/enterprise/workflow_recovery_service/port.py:52` `BackendRecoveryPort.resume_locally(execution_id, generation)`, `:46` `mark_execution_recovering(execution_id, reason)`, `:49` `mark_execution_triage(execution_id, reason)`: all `async`, raise `WorkflowRecoveryNotImplementedError`. Only `pod_id()` is real. Tests: `tests/enterprise/workflow_recovery_service/test_port.py` (asserts all stubs raise).
- Port signature gap to the package Protocol (`codemie-enterprise/.../models.py:92-117`): package has `mark_execution_recovering(execution_id, reason, generation)`, `list_recovery_candidates(status)`, `is_execution_live(execution_id)`; the backend stub has no `generation` in `mark_execution_recovering`, takes `limit` in `list_recovery_candidates`, and has no `is_execution_live`. Pinned package version vs the workspace checkout not checked.
- Owner liveness: `hooks.py:127` `is_owned_by_running_pod` reads the private store (`service._store().get`); owner == this pod -> `held_generation is not None`; other owner -> `not reader.is_stale(owner)`. Reader: `bridge.py:167` `get_heartbeat_reader`.
- Writers of the two recovery statuses: none found in `src/` (grep `RECOVERING|NEEDS_TRIAGE`: enum `workflow_execution.py:50-51`, migration `f0a1b2c3d4e5`, tests only). Spec of 16759 and story of 16720 record "no producer".

Purpose B: write the execution row / step rows only under the held generation (16778/16779).
- `src/codemie/workflows/ownership.py:27` `Ownership(held, root_execution_id, managed)`: `write_row`, `write_checkpoints`, `save_state`, `check_step`; first `OwnershipLostError` stops every later write (`mark_stopped`). `Ownership.none()` = unguarded.
- `workflow_execution.py:246` `update_guarded(expected_generation, clear_generation=False, ...)`: single UPDATE with `recovery_generation IS NULL OR = expected` (only when `is_workflow_recovery_enabled()`); `:266` `write_checkpoints_guarded`; `:305` `set_recovery_generation(id, expected_previous, generation)` compare-and-set, ignores the flag, raises `OwnershipLostError` if row exists, `StaleDataError` if deleted; `:324` `lock_generation_for_step` (FOR SHARE on root row); `WorkflowExecutionState.save_guarded` (:137). `OwnershipLostError` (`core/exceptions.py:130`, `RETRYABLE = False`).
- `clear_generation=True` in `update_guarded` makes the row unmanaged (story 16778 names it for resume-with-flag-off from NEEDS_TRIAGE).
- Column: `WorkflowExecution.recovery_generation: int | None` (:226).

Other touched code: `bridge.py:162` `get_workflow_recovery_service` (module-level singleton `_workflow_recovery_service`, set in `attach_workflow_recovery`, `main.py:1351`); `loader.py:209` imports. Config keys `WORKFLOW_RECOVERY_*` in `src/codemie/configs/config.py:608-626` (incl. `MISSING_RECORD_ACTION = "needs_triage"`, `DEFAULT_MAX_ATTEMPTS = 3`).

### Decisions Already in the Code

- Generation read from the row at the start of the resume is the one the run holds; the resume request carries none (`workflow_executions.py:435-437`, `workflow.py:1282-1291`). Reason: comment says the guarded write refuses when a new owner holds another generation.
- Null generation = unmanaged row, writable by every writer (`workflow_execution.py:285-287`, `lock_generation_for_step` docstring).
- Guarded checks apply only while the recovery flag is on; flag off = plain writes (`workflow_execution.py:291`, `save_guarded` :153).
- Refusal is terminal for the writer and not retried; router maps it to 409 without releasing the claim (`workflow_executions.py:87-104`). Alternative (retry / release) rejected in code, reason in comment only.
- Hooks fail open: every hook swallows and logs, never raises (`hooks.py:38`); `manual_resume_claim` maps an exception to `unmanaged`, the same as no service.
- Claim result vocabulary today: `applied` / `not_applied` / `unmanaged` (hooks), `RecordResult.APPLIED/NOT_APPLIED` (package). The task result `started / not_applied / error` is a third vocabulary; none found in code.
- Only an IN_PROGRESS row can be running; an owner on any other status is a leftover and does not block resume (`workflow_executions.py:442`, comment).
- Port members are `async`; hooks and the router are sync (router runs in thread pool, `workflow_executions.py:439` comment). Direction needed by the task: the port `resume_locally` is awaited on the event loop, while manual resume is sync in a worker thread. How the shared service bridges these: none found.
- Alembic: heads are linear, `aad1456a4f17 -> f0a1b2c3d4e5 (statuses) -> c7d2e9a4b1f6 (recovery_generation)`; nothing found with `down_revision = c7d2e9a4b1f6`, so `c7d2e9a4b1f6` is the head on this branch. S1 head not checked (branch not in this checkout's view).

### Task Statements Checked Against the Code

- "один сервис, его вызывают ручной resume и (позже) лаунчер" - keeps in place the inline manual resume in the router (`workflow_executions.py:409-515`), and the port stub `resume_locally` (consumer: package detector/launcher via `RecoveryBackendPort`). Holds that no launcher/detector exists in backend `src/`.
- "по D10 статус IN_PROGRESS пишет этот сервис после claim, второго писателя статуса не добавляй" - keeps in place `start_progress` in `on_workflow_start` (`workflow.py:1319`), which already writes `IN_PROGRESS` on every resume (manual and any other `resume_execution=True`). Consumers of that path: router resume, `stream_executor`, sub-workflow resume, tests `test_workflow_recovery_create.py`, `test_checkpoint_execution.py`, `test_ownership.py`.
- "RECOVERING пишет mark_execution_recovering, NEEDS_TRIAGE пишет mark_execution_triage" - holds: both stubs exist, unimplemented (`port.py:46,49`); no other writer.
- "все записи идут через guarded write из 16778/16779" - holds: `update_guarded`, `write_checkpoints_guarded`, `save_guarded`, `set_recovery_generation` exist (HEAD `79706cd36a`, 16779 commits). `start_progress(ownership=None)` still takes the plain `save()` branch (`workflow_execution.py:450`).
- "резюм из NEEDS_TRIAGE" - no resume path for NEEDS_TRIAGE in the router or service; package `operator_resume` exists; router resume accepts any status (no status check found in the handler).
- "Alembic: head должен быть один" - holds for this checkout (single head `c7d2e9a4b1f6`); S1 head and !4834/!4838/!4852 content: unverified (outside this working tree; `git log` of S1 would settle).
- "В !4834 открыт P1: 409 когда под-владелец мёртв" - unverified (MR text not in reach). The code that yields this 409 is `workflow_executions.py:442-452` plus `is_owned_by_running_pod` (`hooks.py:127`): it reads the record owner, and a child execution's row owner is not looked up (`find_root_id` at `hooks.py:170` exists; the handler does not call it).

### Consumers of Changed Contracts

- `BackendRecoveryPort.resume_locally/mark_execution_*` : package `detector.py:276,285` (calls `mark_execution_recovering(..., generation=...)` with a keyword the backend stub does not accept); `test_port.py`; `bridge.py:129` instantiation. Tests of the manual resume: `tests/codemie/rest_api/routers/test_workflow_executions_headers.py`, `test_resume_workflow_execution.py`, `tests/codemie/workflows/test_ownership.py`, `tests/enterprise/workflow_recovery_service/test_hooks.py`, `test_execution_record_real_redis.py`.
- `manual_resume_claim` / `is_owned_by_running_pod` / `release_claim_on_error`: 8 / 11 / n callers, all in `workflow_executions.py` (blast radius of codegraph) and `test_hooks.py`.
- `WorkflowExecution.start_progress`: called from `workflow.py:1319`; any change of the IN_PROGRESS write moves all `resume_execution=True` runs.
- `WorkflowExecutionStatusEnum` RECOVERING / NEEDS_TRIAGE: read-only consumers: API response models and OpenAPI baseline, `tests/codemie/rest_api/routers/test_workflow_executions.py:1280-1332`, `tests/codemie/core/workflow_models/test_workflow_execution.py:34`. UI/SDK mirror the enum (workspace coupling note; not searched in other repos).

### Architecture and Layers Affected

Router (`rest_api/routers/workflow_executions.py`) -> workflow executor (`workflows/workflow.py`, `workflows/ownership.py`) -> model/persistence (`core/workflow_models/workflow_execution.py`) -> enterprise bridge (`enterprise/workflow_recovery_service/{bridge,hooks,port}.py`) -> package `codemie_enterprise.workflow_recovery` (Redis record, held generations).

### Integration Points

Redis recovery record (via package); Postgres `workflow_executions.recovery_generation`; package pin in `pyproject.toml` (enterprise change lands first); heartbeat reader.

### Patterns and Conventions

Hooks module = fail-open facade over the service singleton; context manager for claim release; `Ownership` object passed to writers; one UPDATE per guarded write.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/workflows/langgraph-workflows.md`, `architecture/service-layer-patterns.md`, `architecture/layered-architecture.md` (not read in depth). Prior task artifacts: `docs/superpowers/tasks/2026-11-12-16778-recovery-generation-write-guard/`, `2026-11-13-epmcdme-16779-guard-generation-writers/`, `2026-11-12-16759-workflow-recovery-execution-record-backend/`, `2026-11-12-16725-...-flag-bridge-config/` (port stub spec).

### Architectural Decisions
D-numbers (D10) are not in this repo's docs found by grep; the D10 text is unverified here.

### Derived Conventions
Services live under `src/codemie/service/`; recovery bridge code lives under `src/codemie/enterprise/workflow_recovery_service/`.

---

## 4. Testing Landscape

### Existing Coverage
`tests/enterprise/workflow_recovery_service/` (test_bridge, test_bridge_heartbeat, test_hooks, test_port, test_execution_record_real_redis), `tests/codemie/workflows/test_ownership.py`, `test_workflow_recovery_create.py`, `tests/codemie/core/workflow_models/test_recovery_generation_guard.py`, `tests/codemie/rest_api/routers/test_workflow_executions_headers.py`, `test_resume_workflow_execution.py`, `tests/codemie/migrations/test_workflow_recovery_statuses.py`.

### Testing Framework and Patterns
pytest (+ pytest-asyncio); `FakeRedis` in bridge tests; some tests need PostgreSQL (`..._without_pg` variants) and a real Redis.

### Coverage Gaps
No test for a shared resume service, a NEEDS_TRIAGE resume, or the `started / not_applied / error` result (nothing exists yet). Real-DB test `test_http_manual_resume_runs_real_executor_and_saver_with_database` covers the current manual path.

---

## 5. Configuration and Environment

### Environment Variables
`POD_NAME` (pod id), `WORKFLOW_RECOVERY_*` (`config.py:608-626`), `WORKFLOW_RECOVERY_REDIS_URL`, `PLATFORM_HEARTBEAT_*`, `WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD`.

### Configuration Files
`src/codemie/configs/config.py`; flag via `codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled()` (read once at startup).

### Feature Flags and Deployment Concerns
Recovery flag off: guards are plain writes, hooks return unmanaged. Alembic: `src/external/alembic/versions/`, head `c7d2e9a4b1f6` here.

---

## 6. Risk Indicators

- Existing mechanism kept in place: IN_PROGRESS is already written by `start_progress` inside `on_workflow_start` (`workflow.py:1319`); D10 says the service writes it after claim. See Task Statements.
- Existing mechanism kept in place: manual resume lives inline in the router; the shared service would be a second caller of the same claim/executor path (Existing Implementations, Purpose A).
- Port signatures differ from the package Protocol (`generation` arg, `status` arg, `is_execution_live`); the pinned package version decides which one applies.
- Port members are async, manual resume is sync in a thread pool: event-loop vs thread bridge has no precedent in the code.
- 409 for dead owner: `is_owned_by_running_pod` reads the record owner only; the P1 of !4834 is not visible here (unverified).
- `start_progress(ownership=None)` writes unguarded; the manual path passes `_ownership` (guarded).
- NEEDS_TRIAGE resume: package `operator_resume` leaves the owner null and this pod holding nothing, while `Ownership`/`_acquire_ownership` read the generation from the row; clearing generation needs `update_guarded(clear_generation=True)` only if flag off (story 16778).
- Hooks fail open to `unmanaged`; a Redis error and "no service" are indistinguishable to the router.
- Speculative: no new Alembic revision is evidenced as needed; if one is added, the S1 head must be rechecked after rebase (multiple-head risk).
- Test base has no cover for the new result vocabulary.

---

## 7. Summary for Complexity Assessment

Layers: router, executor/ownership, model persistence, enterprise bridge (hooks, port), and the Redis-backed package. Existing facts: the manual resume path (claim, 409 check, guarded user message, executor creation, claim release) exists inline in one router function; the port stubs for `resume_locally`, `mark_execution_recovering`, `mark_execution_triage` raise `WorkflowRecoveryNotImplementedError`; the guarded write primitives from 16778/16779 exist; no code writes RECOVERING or NEEDS_TRIAGE and no path resumes from NEEDS_TRIAGE.

Novelty: moderate. The code has no sync/async bridge for the port, the result vocabulary `started/not_applied/error` and the NEEDS_TRIAGE resume are new, and the IN_PROGRESS write already occurs elsewhere (`start_progress`). The package Protocol and backend stub signatures differ.

Test posture: good coverage for the current manual resume and guards (router, ownership, hooks, real Redis, real DB); no tests for the shared service. Key risks: the existing IN_PROGRESS writer, the unverified !4834 P1, package pin/version mismatch, and Alembic head against S1.

---

## 8. External References

None named by the task as files or paths. MR numbers (!4834, !4838, !4852), Jira keys, decision label D10 and branch `EPMCDME-16767_workflow-recovery-pod-loss` are not resolvable from the working tree: unverified. The package source read for facts: `/Users/oleg_sotnichenko/codemie-dev/codemie-enterprise/src/codemie_enterprise/workflow_recovery/` (`service.py`, `models.py`, `record.py`).
