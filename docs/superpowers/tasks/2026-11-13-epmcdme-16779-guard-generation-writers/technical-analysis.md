# Technical Research

**Task**: workflow execution recovery_generation guarded write
**Generated**: 2026-11-13
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-16779 guard, вторая часть: generation при старте и все писатели. Исполнитель при старте и при resume читает recovery_generation и дальше пишет только через guarded write из 16778. Все писатели execution (статус, state, checkpoint, update) переводятся на guarded write. Сюда же переехал путь остановки устаревшего исполнителя из 16778: если guarded write не прошёл, исполнитель останавливается и больше ничего не пишет. Ветка EPMCDME-16779 уже от origin/EPMCDME-16778 со смёрженным origin/EPMCDME-16759 (на 16759 опираться минимально — там открытые треды ревью). recovery_generation в ответ POST execution не добавлять. Alembic должен остаться с одним head (poetry run make check-alembic). Тесты на PG не идут в CI: прогонять локально с TEST_LOCAL_PG_URL. Падение теста сравнивать с origin/main.

Scope hint from caller: find the guarded write added in 16778, every execution writer (status, state, checkpoint, update), the executor start/resume paths, and the stale-executor stop path.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: refuse a stale writer inside the DB write (done in 16778).**
- `WorkflowExecution` (`src/codemie/core/workflow_models/workflow_execution.py:161`), column `recovery_generation: int | None` (:191). `_DEDICATED_COLUMNS = {checkpoints, recovery_generation}` (:38).
- `update()` (:203) and `write_checkpoints()` (:207): `guarded=False`; never SET `recovery_generation` (excluded in `_update_values`, :242).
- `update_guarded(*, expected_generation, clear_generation=False, refresh, validate, touch_timestamp)` (:211) and `write_checkpoints_guarded(*, expected_generation)` (:231). `expected_generation` is required, never read from `self`.
- `_execute_write` (:247): one UPDATE. Guard `recovery_generation IS NULL OR = expected` is added only when `is_workflow_recovery_enabled()` is true (lazy import of `codemie.enterprise.workflow_recovery`, read per call). `rowcount == 0` -> `_raise_refused_or_deleted` (:288): row present -> `OwnershipLostError`, absent -> `StaleDataError("Record {id} has been deleted")`.
- `set_recovery_generation(id, expected_previous, generation)` (:270): CAS on `IS NOT DISTINCT FROM`; flag does not apply; caller supplies both values.
- `save()` (:195) pins both dedicated columns as committed on an existing row.
- `OwnershipLostError` (`src/codemie/core/exceptions.py:130`): not a `StaleDataError`, `RETRYABLE = False`, carries `execution_id`, `expected_generation`.
- Tests: `tests/codemie/core/workflow_models/test_recovery_generation_guard.py` (52 hits of the new API; this is the only test file that uses it).
- Migration `src/external/alembic/versions/c7d2e9a4b1f6_add_workflow_execution_recovery_generation.py` (down_revision `f0a1b2c3d4e5`).
- POST response already excludes the column: `workflow_executions.py:348` `jsonable_encoder(execution, exclude={"recovery_generation"})`.
- Nothing in `src/` calls `update_guarded`, `write_checkpoints_guarded`, `set_recovery_generation` or catches `OwnershipLostError` (grep over `src` and `tests`). No code writes generation 1 or carries a held generation.

**Purpose B: every execution writer (all still unguarded).**
Row `workflow_executions` writers:
- `WorkflowExecutionService` (`src/codemie/service/workflow_execution/workflow_execution_service.py`), each does `_refresh_workflow_execution()` under `workflow_execution_lock` (RLock), mutates, then `self.workflow_execution.update(refresh=...)`:
  - `fail` :187, `abort` :254, `interrupt` :356, `mark_authentication_required` :411, `finish` :448, `finish_state` :549 (tokens_usage only, `REFRESH_WAIT_FOR`).
  - Constructor `:94` takes `(workflow_config, workflow_execution_id, user, thought_queue)`; it has no generation field (it has `_recovery_root`, `_record_recovery_progress`).
- `CheckpointSaver` (`src/codemie/workflows/checkpoint_saver.py`): `put` :114 and `update_last_checkpoint` :172 call `write_checkpoints()`. It re-finds the row itself through `_find_workflow_execution` (:174); ctor takes only `definition_update_date` (:42). Built in `WorkflowExecutor._compile_graph` (`workflow.py:428`).
- `WorkflowExecution.start_progress` (`workflow_execution.py:392`) -> `self.save()`; called in `WorkflowExecutor.on_workflow_start` resume branch (`workflow.py:1270`).
- `WorkflowService.append_user_message_on_resume` -> `execution.update(refresh=True)` (`workflow_service.py:720`), called from the resume route before the executor exists.
- `WorkflowService.create_workflow_execution` (:316): `execution_config.save(refresh=True)` (:426) inserts; for a child (`parent_execution_id`) it also does `parent_exec.active_sub_execution_id = ...; parent_exec.save()` (:431-432) - a write to the parent row.
- `WorkflowService.hydrate_execution_cost` -> `execution.update(touch_timestamp=False)` (:497), a read-path side write (not an executor writer).
Step rows `WorkflowExecutionState` (table `workflow_execution_states`, :132) written with plain `.save()`:
- `start_state` :507, `abort_state` :533, `finish_state` :569, `resume_states` :379, `_cleanup_inflight_states` :229, `_interrupt_predecessor_state` :781, `WorkflowUpdateOutputService` (`workflow_update_output_service.py:98`, an edit endpoint, not the executor).
Other rows keyed by execution id: `WorkflowExecutionTransition.save()` (`record_transition`, :623, non-raising by contract: logs and returns None - it would swallow an `OwnershipLostError`); `WorkflowExecutionStateThought` written by `ThoughtConsumer` (`thought_consumer.py:83`, own thread, drained at `workflow.py:1065`).
The 16778 spec assigns "guard for step rows, step inserts and child-execution rows" to 16779, by the parent-row form of `startup_recovery.py:65`: lock the root execution row (`select ... with_for_update`), compare the generation, raise `OwnershipLostError`.

**Purpose C: executor start / resume reads the generation.**
- `WorkflowExecutor` (`src/codemie/workflows/workflow.py:135`), ctor takes `manage_recovery` (:155, :354); `SupervisorWorkflowExecutor` (`supervisor_workflow.py:36`) subclasses it with its own ctor that forwards arguments (no `manage_recovery` in the shown signature lines 37-51).
- `_execute_workflow_stream` (:978) is the single worker entry for `stream()` (:1217) and `stream_to_client()` (:1221). Flow: thought consumer start -> `_run_workflow_execution` (:1153) -> `on_workflow_start` (:1245) -> graph. Exception arms: `RecoveryRecordExistsError` (:1053, "run nothing, touch no status or data", the existing stop-without-writes precedent), `InterruptedException` (-> `_handle_interrupt` -> `service.interrupt`), generic `Exception` (-> `_handle_task_exception` :1308, which itself calls `start_state` (:1315), `thought_queue.send`, and the service `fail`). `finally`: `finish()` only if succeeded; `_auto_delete_execution` if `delete_on_completion and not record_exists`.
- `on_workflow_start` has three branches: resume (`resume_execution and execution_id`: re-reads row, `start_progress()`, `resume_states()`); normal start with existing row (re-reads row, `_create_recovery_record_if_managed()` :1230); no execution id (`create_workflow_execution`). The row is re-read at every start/resume point: that is where the generation can be read.
- `_create_recovery_record_if_managed` (:1230): root only, skips ABORTED, `create_record` -> `EXISTS` -> `RecoveryRecordExistsError`. Redis `create` returns only CREATED/ALREADY_EXISTS (hooks.py:60-72): no generation value comes back through the hooks.
- Routes: create `POST .../executions` (`workflow_executions.py` ~:311-343, `manage_recovery=True`, two modes: streaming with DualQueue, background via `background_tasks.add_task(workflow.stream)`); resume `PUT .../resume` (:385) - `recovery_hooks.manual_resume_claim` (:413), `release_claim_on_error`, `append_user_message_on_resume`, then executor with `resume_execution=True`.
- Hooks (`src/codemie/enterprise/workflow_recovery_service/hooks.py`): fail-open wrappers over `codemie_enterprise.workflow_recovery` service; `holds()` uses `service.held_generation(execution_id)` (:54) - the held generation is known in the enterprise service in memory (return type and semantics unverified here; the package is outside this repo). Bridge/port: `bridge.py`, `port.py` in the same folder.

**Purpose D: stale executor stop path.** None exists. Nearest mechanisms: `RecoveryRecordExistsError` arm (:1053) and `OwnershipLostError.RETRYABLE=False` (so `WorkflowRetryPolicy.custom_retry_on` does not re-run a node, `workflow_models.py` ~:347-369). Generic `Exception` arm would currently route an `OwnershipLostError` into `_handle_task_exception`, which writes (`start_state`, `fail`) - the "writes nothing more" requirement contradicts that arm as it is. Node-level exceptions also pass through `BaseNode` handlers and `ThoughtConsumer`; their behaviour on this error was not read.

**Other touched code**: `startup_recovery.py` (`service/workflow_execution/`, `_mark_state_failed_if_still_stuck` :42, parent row lock pattern :64-70).

### Decisions Already in the Code
- Guard condition `IS NULL OR = expected`: null row stays writable for every writer; flag off = no generation condition (`workflow_execution.py:250-260`; 16778 spec).
- `expected_generation` is a required keyword, never derived from the re-read row (16778 spec decision; code :222).
- `update()`/`save()` never write `recovery_generation` (:199, :242). Reading the held generation therefore cannot come from `self.recovery_generation` of a refreshed row without the caller carrying it separately.
- `OwnershipLostError` is deliberately separate from `StaleDataError` and non-retryable (exceptions.py:133).
- Convention: recovery calls are fail-open and best effort (hooks.py header); `record_transition` is non-raising by contract.
- Writers always do refresh-then-mutate-then-update inside `workflow_execution_lock`; ABORTED status is never overwritten (`_is_aborted`, `fail`, `finish_state`).
- Stored -> needed direction: the generation exists as a DB column and in the enterprise service memory (`held_generation`); the task needs it handed to `WorkflowExecutionService` and `CheckpointSaver`. Neither takes it today.

### Task Statements Checked Against the Code
- "writes only through guarded write from 16778": the guarded variants exist for the full-row update and for checkpoints only. No guarded variant exists for `WorkflowExecutionState.save()`, `WorkflowExecutionTransition`, `start_progress()` (save) or the child-insert / `parent_exec.save()`. Holds for the first two, not for the rest.
- "all writers (status, state, checkpoint, update)": status/update = the six `.update(refresh=...)` calls plus `append_user_message_on_resume`; checkpoint = two `write_checkpoints()` calls; state = `WorkflowExecutionState.save()` at the seven sites above. `start_progress` uses `save()`, which pins `recovery_generation` and therefore is not an `update` call: it falls outside the literal four categories.
- "executor reads recovery_generation at start and resume": the code re-reads the row at both (`workflow.py:1269`, :1277); nothing reads the column.
- "recovery_generation not added to POST response": holds today (`workflow_executions.py:348`, exclude). Streaming mode returns a stream, not the model.
- "Alembic single head": c7d2e9a4b1f6 on f0a1b2c3d4e5 is the 16778 head; `make check-alembic` runs `scripts/check_alembic_heads.py --merge-with origin/main` (Makefile:34). No new migration is needed by anything found here.
- "stale executor stops and writes nothing more": `OwnershipLostError` currently has no handler; keeps in place the generic `except Exception` -> `_handle_task_exception` -> `start_state` + `fail` writes (see Purpose D).
- "16759 minimally": `RecoveryRecordExistsError`, `_create_recovery_record_if_managed`, `manage_recovery`, `manual_resume_claim`, `release_claim_on_error` come from the 16759/recovery stack and sit in the exact start/resume code this task edits. Unverified which of those lines are in the open review threads (outside the repo).

### Consumers of Changed Contracts
- `WorkflowExecutionService` ctor (shared): constructed in `WorkflowExecutor` and in `abort_by_conversation_id` (:290), `_abort_active_sub_execution` (:328), the abort route (`workflow_executions.py:374`), plus `workflow_evaluation_service.py` and tests (81 callers of `WorkflowExecutor` reported by codegraph; `WorkflowService` 91). Any added ctor argument reaches all of them; aborts run outside the executor and hold no generation.
- `CheckpointSaver(...)`: built at `workflow.py:428`; `get_tuple/list/put/update_last_checkpoint` also used by `WorkflowExecutionService.get_checkpoint_definition_change` (`CheckpointSaver()._deserialize`) and routers (`test_workflow_checkpoint_guards.py`).
- `WorkflowExecution.update` / `write_checkpoints` / `save`: tests that stub them: `tests/codemie/workflows/test_checkpoint_execution.py:140,202` (monkeypatches `write_checkpoints`), `test_checkpoint_saver.py:110-180` (mock `write_checkpoints` called once), `test_checkpoint_postgres_concurrency.py:136`. A switch to `write_checkpoints_guarded` breaks these stubs/asserts.
- `OwnershipLostError`: no catcher exists; callers of the guarded API: tests only.
- `WorkflowExecutionState.save` is also used by `WorkflowUpdateOutputService`, `startup_recovery.py` (separate atomic UPDATE) - non-executor writers with no generation.

### Architecture and Layers Affected
Model/repository (`core/workflow_models/workflow_execution.py`), service (`service/workflow_execution/workflow_execution_service.py`, `service/workflow_service.py`), workflow runtime (`workflows/workflow.py`, `workflows/checkpoint_saver.py`, `workflows/supervisor_workflow.py`), REST (`rest_api/routers/workflow_executions.py`), enterprise bridge (`enterprise/workflow_recovery_service/*`).

### Integration Points
`codemie_enterprise.workflow_recovery` (pinned package; Redis recovery record, `held_generation`), PostgreSQL row locks / READ COMMITTED, `ThoughtConsumer` thread, `request_summary_manager`, LangGraph checkpointer, per-sub-workflow child executions (`parent_execution_id`, `active_sub_execution_id`).

### Patterns and Conventions
`.ai-run/guides/architecture/layered-architecture.md`, `workflows/langgraph-workflows.md`, `data/database-patterns.md`. Package rule: `codemie-enterprise` never imports `codemie.*`; the backend injects through `enterprise/workflow_recovery_service` bridges. Lazy imports of `codemie.enterprise` inside `core/` to avoid cycles.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/workflows/langgraph-workflows.md` exists; not found with recovery content. 16778 artifacts: `docs/superpowers/tasks/2026-11-12-16778-recovery-generation-write-guard/{spec,plan,story,technical-analysis}.md`.

### Architectural Decisions
16778 spec "Decisions" and "Non-goals" (read above): executor stop, generation 1 at start, carrier of held generation, step/insert/child guard all assigned to 16779.

### Derived Conventions
Writers refresh before mutate; abort wins over late status writes; recovery hooks fail open; PG tests use `pg_engine` / `TEST_LOCAL_PG_URL`.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/core/workflow_models/test_recovery_generation_guard.py` - guard, CAS, clear, race, flag off.
- `tests/codemie/workflows/test_checkpoint_saver.py`, `test_checkpoint_execution.py`, `test_checkpoint_postgres_concurrency.py` (PG, `TEST_LOCAL_PG_URL`) - checkpoint writes.
- `tests/codemie/workflows/test_workflow_recovery_create.py`, `test_auto_delete_execution.py`, `test_workflow_current_user_context.py` - `_execute_workflow_stream` arms.
- `tests/codemie/service/workflow_execution/test_workflow_execution_service.py` (writers), `tests/codemie/rest_api/routers/test_workflow_executions.py`, `test_workflow_checkpoint_guards.py`, `test_workflow_execution_transitions.py`.
- `tests/enterprise/workflow_recovery_service/*` - bridge, hooks, heartbeat.

### Testing Framework and Patterns
pytest; mocks for `WorkflowExecution`; real PG via `pg_engine` fixture and `TEST_LOCAL_PG_URL` (not in CI).

### Coverage Gaps
No test for any writer using a generation, none for an executor stop, none for guarded state-row/child inserts (the code does not exist yet).

---

## 5. Configuration and Environment

### Environment Variables
`WORKFLOW_RECOVERY_*` (`src/codemie/configs/config.py:608-626`); `TEST_LOCAL_PG_URL` for PG tests.

### Configuration Files
`config.py`; `Makefile:34` `check-alembic`; `scripts/check_alembic_heads.py`.

### Feature Flags and Deployment Concerns
`is_workflow_recovery_enabled()` (`enterprise/workflow_recovery.py`, per call) gates the guard; `HAS_WORKFLOW_RECOVERY` (`enterprise/loader.py:218`). Enterprise pin in `pyproject.toml` (unchanged by 16778).

---

## 6. Risk Indicators

- Speculative: the executor, `WorkflowExecutionService` and `CheckpointSaver` have no carrier for a held generation; the service is also built outside the executor (abort route, cascade abort, conversation abort).
- Speculative: an `OwnershipLostError` raised inside a node or `ThoughtConsumer` thread reaches generic `except Exception` -> `_handle_task_exception` which itself writes (`start_state`, `fail`); `record_transition` swallows all exceptions.
- Keeps an existing mechanism in place: `RecoveryRecordExistsError` arm (`workflow.py:1053`) is the existing stop-without-writes path for a similar purpose; see Existing Implementations, Purpose D.
- Step rows (`WorkflowExecutionState`), transitions, `start_progress()`/`save()` and child insert + `parent_exec.save()` have no guarded variant; 16778 spec assigns them to 16779 but the helper does not exist.
- Unit tests that stub `write_checkpoints` / `update` (listed in Consumers) are tied to the unguarded names.
- Where the held generation value comes from at start/resume is unverified: hooks `create_record` returns only a status and `held_generation` lives in the external package.
- `codemie-enterprise` pin and the open 16759 review threads touch the same start/resume lines.
- PG-only tests skipped in CI; compare failures with origin/main.
- I could not run `git log origin/EPMCDME-16778`; 16778 contents were taken from the working tree and `docs/.../2026-11-12-16778-.../spec.md`.

---

## 7. Summary for Complexity Assessment

The 16778 guard is complete at the model layer (`update_guarded`, `write_checkpoints_guarded`, `set_recovery_generation`, `OwnershipLostError`) and unused. The surface 16779 touches is the writer set: six `update(refresh=...)` sites and `append_user_message_on_resume` in service code, two checkpoint writes in `CheckpointSaver`, seven `WorkflowExecutionState.save()` sites plus transitions, `start_progress`, and the child-execution insert/parent write; and the executor start/resume branches (`workflow.py:1245-1287`) plus the exception arms in `_execute_workflow_stream`. Layers: model, service, workflow runtime, REST route, enterprise bridge.

Novelty: no generation carrier exists, no stop path exists, and no guarded form exists for step rows or child inserts. Three shared constructors (`WorkflowExecutionService`, `CheckpointSaver`, `WorkflowExecutor`) and one external pinned package sit on the path. Test posture: the guard has dedicated tests; the writers have tests that mock the unguarded names; nothing covers the new behaviour; PG race tests run only locally.

Main risk factors: exception routing of `OwnershipLostError` through writing handlers, the abort callers with no generation, overlap with open 16759 code, and an unverified source for the held generation value.

---

## 8. External References

None named by the task. (The task names branches and tickets only: EPMCDME-16778, EPMCDME-16759; their content was not resolvable by git in this run.)
