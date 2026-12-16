# Technical Research

**Task**: workflow recovery port resume_locally slot
**Generated**: 2026-11-13
**Research path**: filesystem

---

## 1. Original Context

The story file is /Users/oleg_sotnichenko/codemie-dev/codemie-16824/docs/superpowers/tasks/2026-11-13-epmcdme-16824-backend-adapter-launch/story.md (read it in full — the acceptance criteria are there).

Extra facts from the task owner:
- The enterprise package (codemie-enterprise, branch EPMCDME-16816, read with `git -C /Users/oleg_sotnichenko/codemie-dev/codemie-enterprise show origin/EPMCDME-16816:src/codemie_enterprise/workflow_recovery/<file>`; files models.py, launcher.py, service.py) now expects from the backend port: Protocol members `reserve_slot(execution_id) -> bool` (sync, thread-safe; reserving an id that already holds a slot returns True and takes no second slot; backend releases the slot of a STARTED run when that run ends) and `release_slot(execution_id) -> None` (twice-safe); `resume_locally(execution_id, generation)` must return `StartResult.STARTED` / `StartResult.NOT_APPLIED` and raise on error; `is_draining` must return False (no NotImplementedError) until the drain story; `list_recovery_candidates` already exists. The launcher claims the Redis record and reserves the slot BEFORE calling resume_locally (through a PortCaller running coroutines on the backend event loop with a 30 s timeout).
- Today in the backend: src/codemie/enterprise/workflow_recovery_service/port.py (BackendRecoveryPort) — resume_locally holds its own asyncio semaphore (duplicate of the launcher slot), returns None, and needs a callbacks_factory that nobody wires (bridge.py builds BackendRecoveryPort() with no factory), so the automatic path cannot actually build an executor. src/codemie/service/workflow_recovery/resume_locally.py is the shared resume service (manual / automatic / operator sources); for AUTOMATIC it does not claim (uses held_generation) but `_mark_in_progress` re-reads the row and writes every column via Ownership.write_row — NOT a conditional `UPDATE ... WHERE status='RECOVERING' AND recovery_generation=:g`. The abort-between-claim-and-write race must answer not_applied.
- src/codemie/workflows/execution_registry.py is the registry of 16735 (reserve/release with Reservation objects, run() converts a pending reservation into the run entry; is_live; has_capacity). Manual resume endpoint: src/codemie/rest_api/routers/workflow_executions.py resume_workflow_execution (builds prepare/start with a request user). For the automatic path an executor must be built without a request: owner user from execution.created_by (see src/codemie/triggers/bindings/utils.py resolve_trigger_user and src/codemie/service/user/user_by_id_loader.py), workflow config from execution.workflow_id, WorkflowExecutor.create_executor(resume_execution=True, ...) in src/codemie/workflows/workflow.py, and background start (how does manual resume / normal create run `workflow.stream` in background?).
- WorkflowExecution model methods: set_recovery_generation, mark_recovering, list_managed_roots (src/codemie/core/workflow_models/workflow_execution.py), and Ownership / write guard (src/codemie/workflows/ownership.py). Abort path: WorkflowExecutionService.abort.
Research what exists, how a resumed run continues from the last checkpoint (LangGraph checkpointer, resume_execution=True), how the write guard checks generations, existing tests (tests/enterprise/workflow_recovery_service/test_port.py, tests/codemie/service/workflow_recovery/test_resume_locally.py, PG test fixtures using TEST_LOCAL_PG_URL), and the multipod demo stack (docker-compose.multipod.yml, docker/multipod/README.md).

(Story summary, from story.md: 6 backend ACs — conditional `IN_PROGRESS` write `WHERE status='RECOVERING' AND recovery_generation=:g` then start → `started`; final / NEEDS_TRIAGE / IN_PROGRESS / wrong generation → no row change, no executor, `start_progress` and `resume_states` not called, `not_applied`; abort committed between claim and write → stays ABORTED, `not_applied`; write guard accepts the run's writes at the claimed generation; `reserve_slot`/`release_slot` through the registry, refused at limit, twice-safe; resume continues after last completed step, running step re-run (R1), normal final status. Flag off / no component / open source: nothing called. No backoff, jitter, retry, drain, detector rule or generation change.)

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A — hold a local run slot for a claimed execution**
- `ExecutionRegistry.reserve(execution_id, limit) -> Reservation | None` — `src/codemie/workflows/execution_registry.py:91`. Returns None at the limit **and** when the id already has a pending reservation (line 99). Count = runs + pending (`_has_room`, :87). Works when disabled.
- `ExecutionRegistry.release(reservation)` — :105. Keyed by the Reservation **object** (identity), not by id; no-op once converted or for another object. No release-by-id exists.
- `ExecutionRegistry.run(execution_id)` — :65. Pops the pending reservation of that id into a run entry (count unchanged), removes it when the body ends. No-op when disabled or nested (contextvar `_current_run`, :45). Used only by `WorkflowExecutor._execute_workflow_stream` (`src/codemie/workflows/workflow.py:1000`).
- `reserve`/`release` have **no callers in `src/`** (grep `execution_registry.reserve|release`); only `tests/codemie/workflows/test_execution_registry.py:171-219`.
- `BackendRecoveryPort.has_local_capacity` (`port.py:71`) and `is_execution_live` (`port.py:75`) already read the registry; limit `config.WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD` (default 5, `configs/config.py:646`).
- Second slot mechanism for the same purpose: `_resume_semaphore()` in `port.py:40-51` — asyncio.Semaphore per loop, sized by the same config, held around `resume_locally` (`port.py:127`). Consumer: `test_resume_locally_calls_are_bounded_by_the_semaphore` (`test_port.py:221`).

**Purpose B — move a RECOVERING row to IN_PROGRESS and start it on this pod**
- `resume_locally(...)` service — `src/codemie/service/workflow_recovery/resume_locally.py:112`. Never raises; returns `ResumeLocallyOutcome(result=STARTED|NOT_APPLIED|ERROR, reason, value, error)`. AUTOMATIC: `_claim` returns APPLIED at `held_generation` with no Redis call (:85-87), then `set_recovery_generation(execution.id, row_generation, held)` (:146; a CAS of the same value when row == held). Then `prepare(ownership)` → `executor.progress_written = True` → `_mark_in_progress` → `start(executor)` (:161-166).
- `_mark_in_progress` — :90. Re-reads the row and writes **every non-dedicated column** through `ownership.write_row` → `update_guarded` → `_execute_write` (`workflow_execution.py:328`), whose only extra condition is `recovery_generation IS NULL OR = expected` and only when the flag is on (:349-351). **No status condition.** On refusal raises `OwnershipLostError` → service answers `NOT_APPLIED "ownership_lost"` (:168).
- On a start error after the write, `_restore_status` writes the previous status back (:102, :173).
- Callers of the service: manual endpoint `workflow_executions.py:507`; port `port.py:128`; tests.
- Closest existing conditional status write: `WorkflowExecution.mark_recovering` (`workflow_execution.py:383`) — one `UPDATE ... WHERE execution_id=:id AND generation IS NOT NULL AND (status/generation predicates)`, writes only `overall_status` + `recovery_generation`, returns `rowcount >= 1`, flag not applied. Called by `port.mark_execution_recovering` (`port.py:108`).
- `set_recovery_generation` (`:364`) — CAS on generation only, raises `OwnershipLostError` on mismatch.

**Purpose C — build an executor without an HTTP request**
- Manual `prepare`/`start` closures in `resume_workflow_execution` (`workflow_executions.py:454-495`): `create_request_summary(user=user.as_user_model())`, optional user message, `set_disable_prompt_cache`, `WorkflowExecutor.create_executor(workflow_config, user_input, user, resume_execution=True, execution_id, ...)`; `start` = `background_tasks.add_task(workflow.stream)` (FastAPI runs the sync callable in its threadpool after the response). Normal create does the same (`:376-377`).
- Owner resolution without a request: `resolve_trigger_user(user_id)` (`triggers/bindings/utils.py:24`) → `load_user_by_id(session, id, with_snapshot=True)` (`service/user/user_by_id_loader.py:66`); returns None for an inactive owner; stand-in user on local/IDP-claims mode.
- Triggers do **not** build executors in-process: `triggers/actors/workflow.py:28` posts to `/v1/workflows/{id}/executions` with `sign_internal_request(user_id)`.
- In-process executor without a request: `workflow_evaluation_service.py:148` (blocking `executor.stream()` on the caller thread).
- `execution.created_by` is a `UserEntity` (`workflow_execution.py:242`); `is_owned_by` uses `created_by.user_id` (:565).
- `port.CallbacksFactory` (`port.py:36`) — the planned seam; `BackendRecoveryPort()` is built with no factory at `bridge.py:130`.

**Purpose D — continue from the last checkpoint**
- `on_workflow_start` (`workflow.py:1343-1349`): with `resume_execution`, `inputs=None` (LangGraph resumes from last checkpoint), re-reads the row, `_acquire_ownership()` (holds the row's current generation, :1310), `start_progress` unless `progress_written`, then `resume_states()` (flips INTERRUPTED step rows to SUCCEEDED, `workflow_execution_service.py:400`).
- `CheckpointSaver` (`workflows/checkpoint_saver.py`): stores **only the last** checkpoint in the row's `checkpoints` column (`put`, :103-121, guarded via `ownership.write_checkpoints`); `put_writes` is a no-op (:123) — pending writes of an unfinished step are not kept, so that step re-runs.
- Durability: `_sync_checkpoint_durability` true when the flag is on (`workflow.py:1214`) → `stream(..., durability="sync")` (:1236).

**Purpose E — abort**
- `WorkflowExecutionService.abort` (`service/workflow_execution/workflow_execution_service.py:258`): under a process-local `threading.RLock` (:107), refresh, set ABORTED, **plain unguarded `update(refresh=True)`** (generation untouched), cleanup states, then `_release_recovery_terminal("ABORTED")` (Redis record released). Reachable for RECOVERING rows via `abort_by_conversation_id` (:296, `ACTIVE_STATUSES` includes RECOVERING) and the abort endpoint (`workflow_executions.py:398`).

**Other touched code**
- `BackendRecoveryPort.is_draining` raises `WorkflowRecoveryNotImplementedError` (`port.py:79`); `mark_execution_triage` raises (:114).
- `hooks.py:187` constructs `BackendRecoveryPort()` for `pod_id()`.
- `bridge.enable_execution_registry` (`bridge.py:163`) enables run counting only when the flag is on.

### Decisions Already in the Code
- The resume service never raises; it maps failures to `ResumeResult` (`resume_locally.py:120`). The port today maps ERROR → `RuntimeError`, NOT_APPLIED → returns None (`port.py:136-137`).
- Status writes on the execution row are full-row by convention (`update`/`update_guarded`, excluding `checkpoints`, `recovery_generation`: `_DEDICATED_COLUMNS`, `workflow_execution.py:40`). Column-scoped conditional writes exist only for recovery (`mark_recovering`, `set_recovery_generation`). Reason recorded: "ordinary full-row writes never touch" dedicated columns.
- The guard is generation-only and flag-gated; null generation is writable by anyone (`_execute_write` docstring :338-342). Abort deliberately writes unguarded.
- Registry reservations are object-keyed and refuse a duplicate id (`execution_registry.py:91-109`); the package contract is id-keyed and idempotent-True for a duplicate.
- `_mark_in_progress` re-reads the row because `prepare` may have written the user message (comment :93).
- The executor re-acquires the generation from the row at `on_workflow_start` (`workflow.py:1346`), not from the claim.
- Execution lookup by `execution_id` (`WorkflowService.find_workflow_execution_by_id` → `get_by_execution_id`, `workflow_service.py:460`, returns None when absent); generation CAS by primary key `id`.

### Task Statements Checked Against the Code
- "resume_locally holds its own asyncio semaphore, returns None, needs a callbacks_factory nobody wires" — **holds** (`port.py:40-51,117-137`, `bridge.py:130`).
- "for AUTOMATIC it does not claim; `_mark_in_progress` re-reads and writes every column via `Ownership.write_row`, not a conditional status write" — **holds** (`resume_locally.py:85-99`, `workflow_execution.py:316-326`).
- "abort between claim and write must answer not_applied" — today **contradicted**: abort keeps the generation (`workflow_execution_service.py:276`), so the generation-only guard accepts the IN_PROGRESS write over ABORTED; result STARTED.
- "registry: reserve/release with Reservation objects, run() converts a pending reservation" — **holds** (`execution_registry.py:65-109`). Duplicate-id reserve returns None — differs from the package's "returns True" contract.
- "backend releases the slot of a STARTED run when that run ends" — conversion in `registry.run` + removal at exit covers it **only while the registry is enabled** (`run` is a no-op when disabled, :67) and only when `_execute_workflow_stream` is reached.
- "`is_draining` must return False" — today raises; test `test_is_draining_still_raises` (`test_port.py:69`) asserts the raise.
- "the launcher reserves the slot before resume_locally; PortCaller 30 s timeout" — **holds** in the package (`launcher.py` `_handle` → `reserve_slot`, `_claim_and_start`; `PortCaller.call` uses `run_coroutine_threadsafe(...).result(timeout)`, `port_caller.py`; `launcher_start_timeout` default 30, `config.py:48` of the package). The backend `_build_settings` (`bridge.py:50-66`) does not pass `launcher_start_timeout`, so the default 30 applies.
- "per-pod semaphore duplicates the launcher slot" — **keeps a mechanism in place** if retained: `_resume_semaphore` (consumer `test_port.py:221`).
- "manual resume runs `workflow.stream` via BackgroundTasks" — **holds** (`workflow_executions.py:494`); no in-process non-request background pattern for workflows exists besides evaluation's blocking call.

### Consumers of Changed Contracts
- `BackendRecoveryPort.resume_locally` return value: package launcher (`launcher.py` `_claim_and_start`): STARTED → count; NOT_APPLIED → `release_interruption` + `release_slot`; any other value (incl. today's None) → logged "unknown result", **keeps claim and slot**; exception → `_fail_start` (`mark_execution_recovering(..., START_FAILED, generation)` then release claim + slot); `PortCallTimeoutError` → keeps claim and slot. Backend tests `test_port.py:172-247` assert None / RuntimeError / semaphore.
- `BackendRecoveryPort` member set: `test_port_members_match_the_installed_package_protocol` (`test_port.py:98`) compares parameter names of every Protocol member — `reserve_slot`/`release_slot` absent in the backend fails it once the 16816 package is installed. `test_bridge.py:99` asserts the port type. `hooks.py:187` and the real-Redis tests (`test_heartbeat_real_redis.py:46`, `test_execution_record_real_redis.py:37`) construct `BackendRecoveryPort()` with no args.
- Protocol `mark_execution_recovering(...) -> None`; backend returns `bool` (`port.py:108`) — launcher ignores the value.
- `resume_locally` service (`ResumeSource.AUTOMATIC` path): consumers are the port and `test_resume_locally.py:123,136,144,373`. `_mark_in_progress` is shared with MANUAL/OPERATOR (`workflow_executions.py:507`, PG tests `:353-420`).
- `ExecutionRegistry.reserve/release`: only `test_execution_registry.py`.
- Write guard (`update_guarded`, `write_checkpoints_guarded`, `save_guarded`, `lock_generation_for_step`): `Ownership` (`ownership.py:57-106`) used by executor, `CheckpointSaver`, `WorkflowExecutionService`; `tests/codemie/core/workflow_models/test_recovery_generation_guard.py`, `tests/codemie/workflows/test_ownership.py`.

### Architecture and Layers Affected
- Enterprise bridge layer: `src/codemie/enterprise/workflow_recovery_service/port.py`, `bridge.py`.
- Service layer: `src/codemie/service/workflow_recovery/resume_locally.py`; `WorkflowExecutionService` (abort, resume_states).
- Model/repository: `WorkflowExecution` (`core/workflow_models/workflow_execution.py`).
- Workflow engine: `workflows/workflow.py`, `execution_registry.py`, `ownership.py`, `checkpoint_saver.py`.
- API: `rest_api/routers/workflow_executions.py` (manual resume, shared prepare/start shape).
- Dependency pin: `pyproject.toml:57` (uncommitted change 16784 → 16816); `poetry.lock:1702-1733` already resolves `EPMCDME-16816` @ `cb6805c`, version 2.3.52.

### Integration Points
- Package → backend: `RecoveryLauncher` runs on a package thread; async port calls go through `PortCaller` onto the backend event loop; `reserve_slot`/`release_slot`/`is_draining`/`is_execution_live` are called directly on the launcher/lease threads.
- Backend → package: `hooks.py` (record claim/release helpers, `held_generation`, `TERMINAL_STATUSES`).
- Postgres (`workflow_executions`, step rows), Redis record (package).

### Patterns and Conventions
- Port members do blocking DB work via `asyncio.to_thread` (`port.py:106,112,128`).
- Deferred imports of models inside port methods (avoid import cycles).
- Logging of failures by exception class name only (`resume_locally._warn`, bridge `_off`).
- Not-yet-implemented port members raise `WorkflowRecoveryNotImplementedError`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/workflows/langgraph-workflows.md` (909 B) — generic; no recovery content. No guide covers workflow recovery.

### Architectural Decisions
- Parent decisions D1-D15 referenced by story (not in repo). Inline: D19 (generation 1 marks a root managed, `workflow.py:1306`); D8/D11 in launcher `_fail_start` docstring.

### Derived Conventions
- Recovery writes are single conditional UPDATEs returning a bool or raising `OwnershipLostError`; tests run on real PG via `pg_engine`.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/enterprise/workflow_recovery_service/test_port.py` — pod_id, capacity, live, is_draining raise, protocol parameter match, candidates, mark_recovering, resume_locally (no factory, ERROR/NOT_APPLIED mapping, semaphore).
- `tests/codemie/service/workflow_recovery/test_resume_locally.py` — mocks per source; PG tests `:353-420` (row at N/held N+1, automatic CAS, lost triage claim, two-thread triage race).
- `tests/codemie/workflows/test_execution_registry.py` (reserve/convert/release/limit/race), `test_execution_registry_run_method.py`, `test_ownership.py`, `test_checkpoint_saver.py`, `test_checkpoint_postgres_concurrency.py`, `test_workflow_recovery_create.py`; `tests/codemie/core/workflow_models/test_recovery_generation_guard.py`, `test_recovery_candidates_query.py`.

### Testing Framework and Patterns
- pytest, `unittest.mock.patch`/`MagicMock`, `pytest.importorskip("codemie_enterprise...")`.
- PG fixture `pg_engine(monkeypatch)` in `tests/codemie/workflows/test_checkpoint_postgres_concurrency.py:39`, imported by other modules (`from ... import pg_engine  # noqa: F401`); skips without `TEST_LOCAL_PG_URL`. Helpers `_insert(status, generation)` / `_read` set the generation by raw SQL (`test_resume_locally.py:328-346`).
- Flag patched via a `FLAG` patch target.

### Coverage Gaps
- No test of abort committing between claim and the IN_PROGRESS write.
- No test of an automatic resume against a RECOVERING-only condition (final / NEEDS_TRIAGE / IN_PROGRESS rows with matching generation are accepted today).
- No end-to-end automatic start (executor built without request); no test that a converted reservation is freed when a resumed run ends.

---

## 5. Configuration and Environment

### Environment Variables
- `FEATURE_WORKFLOW_RECOVERY` (multipod), `WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD` (5), `WORKFLOW_RECOVERY_LAUNCHER_INTERVAL_SECONDS` (10), `WORKFLOW_RECOVERY_MAX_LAUNCHES_PER_PASS` (5), `POD_NAME`, `TEST_LOCAL_PG_URL`, `WORKERS` (registry is per process, warning `bridge.py:166`).

### Configuration Files
- `src/codemie/configs/config.py:639-646`; `bridge._build_settings` maps them to `WorkflowRecoverySettings`.

### Feature Flags and Deployment Concerns
- Flag read once at startup (`attach_workflow_recovery`, `bridge.py:183`); off → no service, registry disabled.
- `docker-compose.multipod.yml` (pod-a/pod-b, shared PG/Redis, short intervals); `docker/multipod/README.md:63-94` demo "Blocked until EPMCDME-16785, 16816 and 16824 are merged": kill pod A after step 2, pod B continues from step 3, ends SUCCEEDED. Image installs the package from the `poetry.lock` ref; rebuild after a pin change.

---

## 6. Risk Indicators

- Abort race: abort writes ABORTED unguarded with generation unchanged (`workflow_execution_service.py:276`); generation-only guard in `_mark_in_progress` overwrites it today (see Task Statements).
- Speculative: a status-conditional write must not disturb MANUAL/OPERATOR, which share `_mark_in_progress` and its PG tests.
- Speculative: `progress_written=True` is set before the write; a not-applied answer must still skip `start_progress`/`resume_states` (both live in `on_workflow_start`, i.e. inside `start`).
- Slot semantics mismatch: registry refuses a duplicate id and releases by object; package expects id-keyed, duplicate→True, release-by-id twice-safe.
- Slot leak paths: `registry.run` is a no-op when disabled; a reservation converts only when `_execute_workflow_stream` runs; a launcher timeout keeps the slot.
- Duplicate slot mechanism `_resume_semaphore` (`port.py:40`) kept in place unless removed — Existing Implementations A.
- Port returning anything other than `StartResult` makes the launcher keep claim and slot forever ("unknown result").
- No in-process, request-free background start pattern for workflows; owner may be inactive (`resolve_trigger_user` → None). Executor work must not block the event loop that `PortCaller` targets (30 s timeout).
- `test_port_members_match_the_installed_package_protocol` and `test_is_draining_still_raises` change with the protocol.
- Enterprise pin is a git branch ref (`pyproject.toml:57`), not a release.

---

## 7. Summary for Complexity Assessment

The task touches the enterprise bridge (`port.py`, possibly `bridge.py`), the shared resume service (`resume_locally.py`), the execution model (a new column-scoped conditional status write next to `mark_recovering`), and the registry (`execution_registry.py`, id-keyed slot API). The executor, checkpoint saver, ownership guard and abort path are read, not necessarily changed. File surface: roughly 4-6 source files plus their tests and the pin.

Novelty: a request-free executor build and background start does not exist in-process today (manual uses FastAPI `BackgroundTasks`; triggers go through signed loopback HTTP). Resume-from-checkpoint already works (`inputs=None`, last-checkpoint saver, no-op `put_writes` → at-least-once). The conditional write has a direct pattern (`mark_recovering`). The registry contract differs from the package contract on duplicate ids and release keys.

Tests are good around the pieces (registry, guard, resume service with real-PG fixtures, port with protocol-signature check) but miss the abort-between race, the status-conditioned not-applied cases, and an end-to-end automatic start. Key risks: the abort race, slot leaks, sharing `_mark_in_progress` with manual/operator sources, and launcher behaviour on a non-`StartResult` return.

---

## 8. External References

- `/Users/oleg_sotnichenko/codemie-dev/codemie-16824/docs/superpowers/tasks/.../story.md` — resolved; ACs summarised in Section 1.
- `codemie-enterprise` `origin/EPMCDME-16816` (@ `cb6805c`, version 2.3.52) — resolved.
  - `models.py`: `StartResult(StrEnum)`: `STARTED="started"`, `NOT_APPLIED="not_applied"` — "Errors are raised, not returned." `RecoveryBackendPort` (runtime_checkable Protocol): `async resume_locally(execution_id, generation) -> StartResult`; `reserve_slot(execution_id) -> bool` "Sync and thread-safe. The slot is keyed by execution_id. Reserving an id that already holds a slot returns True and does not take a second slot. The backend releases the slot of a STARTED run when that run ends."; `release_slot(execution_id) -> None` "Releasing an id that holds no slot does nothing."; `async mark_execution_recovering(...) -> None`; `is_execution_live` must be thread-safe, no I/O.
  - `launcher.py`: `_run` calls `is_draining()` first (exception → error, pass ends); `_handle` checks record owner/generation, attempts, launch limit, then `reserve_slot` (False → pass ends); `_claim_and_start` claims (`automatic=True`), then `PortCaller.call(resume_locally(...))`: STARTED → count; NOT_APPLIED → release claim + slot; timeout → keep claim and slot; exception → `_fail_start` (mark RECOVERING with `START_FAILED`, release claim and slot; if that write fails, release slot only); other value → keep everything.
  - `service.py:161`: `PortCaller(asyncio.get_running_loop(), settings.launcher_start_timeout)`; `port_caller.py`: `run_coroutine_threadsafe(...).result(timeout)`, raises `PortCallTimeoutError`/`PortCallError`, refuses to run on the loop thread.
