# Technical Research

**Task**: workflow execution recovery generation guard alembic
**Generated**: 2026-11-12
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-16778 write guard by generation (repo: /Users/oleg_sotnichenko/codemie-dev/codemie, branch EPMCDME-16778, stacked on origin/EPMCDME-16767_workflow-recovery-pod-loss — that branch is the base, NOT main).
User brief (verbatim, Russian): "write guard по generation: колонка recovery_generation на workflow_executions, миграция alembic и примитив guarded write (сравнение ожидаемого generation в одном UPDATE). managed = колонка не null (D12). писателей в workflow_execution_service.py на guard не переводи и generation 1 при старте не пиши, это 16779, и там параллельно идёт !4834 (EPMCDME-16759, branch origin/EPMCDME-16759, recovery record backend). пин codemie-enterprise не трогай."
Approved story with full acceptance criteria: docs/superpowers/tasks/2026-11-12-16778-recovery-generation-write-guard/story.md (read it). Note: the story also includes "Rejection stops the stale executor" (executor stop path). Scope of the stop path is an open question for the user; research it too (where the executor catches errors in steps and does more writes: step failure, execution failure, cleanup), so both options can be planned.
Key facts to establish: workflow_executions SQLModel model and where it lives; how alembic migrations are laid out and the current head(s) on this branch (and whether origin/EPMCDME-16759 adds a migration that would create a second head); the base repository write path (full-row merge / update) for workflow executions and steps; the existing "row deleted" error raised on a lost race; how the flag features:workflowRecovery is read (added by EPMCDME-16725/16756 on S1); API response models and OpenAPI baseline that must NOT expose the column; existing tests that use a real PostgreSQL (for the two-session race test) and how they are marked/skipped; checkpoint_saver.py put/update_last_checkpoint (writers, out of scope to convert); make check-alembic target.
Do not use the older story-level technical-analysis.md under docs/stories as a source of truth — it predates S1.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A — a write to an execution row that applies only if the row is still in the state the writer expects.**
- `WorkflowExecution.update` — `src/codemie/core/workflow_models/workflow_execution.py:197-215`. One `UPDATE workflow_executions SET <every column except id, checkpoints> WHERE id = :id`; `rowcount == 0` raises `StaleDataError("Record {id} has been deleted")` (line 213). Rules: writes **all** table columns from the in-memory object (line 205-209), so any new column on the model is written back from the caller's copy on each call. No WHERE condition except `id`. Callers (all in-process status writers): `workflow_execution_service.py:148` (fail), `:213` (abort), `:314` (interrupt), `:365` (mark_authentication_required), `:398` (finish), `:494` (finish_state tokens), `workflow_service.py:497` (cost hydration, `touch_timestamp=False`), `workflow_service.py:720` (append_user_message_on_resume).
- `WorkflowExecution.write_checkpoints` — `workflow_execution.py:217-225`. `UPDATE ... SET checkpoints WHERE id`; same `StaleDataError` on `rowcount == 0` (line 224). Callers: `CheckpointSaver.put` (`src/codemie/workflows/checkpoint_saver.py:98-116`, line 114) and `CheckpointSaver.update_last_checkpoint` (`checkpoint_saver.py:122-172`, line 172). Both re-read the row by `execution_id` first (`_find_workflow_execution`, line 174).
- `WorkflowExecution.save` — `workflow_execution.py:190-195` → `BaseModelWithSQLSupport.save` (`src/codemie/rest_api/models/base.py:514-530`, `session.add` + commit). For an existing row it pins `checkpoints` as committed so it is not written. Callers on existing rows: `workflow_service.py:432`, `sub_workflow_node.py:135,160` (`parent_exec.active_sub_execution_id`), `start_progress` (`workflow_execution.py:324`, called at `workflow.py:1238`). Insert of a new row: `workflow_service.py:426` (`create_workflow_execution`, no generation field set).
- Base `BaseModelWithSQLSupport.update` — `base.py:532-546`: `session.get` then `session.merge` (full-row merge); raises the same `StaleDataError` text when the row is gone (line 543). `WorkflowExecution` overrides it; `WorkflowExecutionState` (steps) does not override `update`, steps are written with `save()`.
- **Conditional write precedent:** `_mark_state_failed_if_still_stuck` — `src/codemie/service/workflow_execution/startup_recovery.py:42-80`. Locks the parent `workflow_executions` row with `SELECT ... FOR UPDATE` (line 65-68), returns False if parent status differs, then `UPDATE workflow_execution_states ... WHERE id AND status = snapshot AND started_at <= cutoff` and checks `rowcount != 1` (line 75). This is the one place that guards a step write by the parent execution row in one transaction.
- `ConversationPauseRepository` single-statement writes behind `ConversationCheckpointSaver` (`src/codemie/agents/tool_confirmation/conversation_checkpoint_saver.py:31-43`): "a put drops only older writes" — a compare-in-statement pattern on another table.
- Nothing named `recovery_generation`, generation guard or "ownership lost" exists in `src/` (searched `recovery_generation|ownership|OwnershipLost`).

**Purpose B — the error a writer gets when its write did not apply.**
- `sqlalchemy.orm.exc.StaleDataError("Record {id} has been deleted")` — raised at `workflow_execution.py:213,224`, `base.py:543`, `index.py:1166`. Caught specifically only in `index.py:491` and `user_access_service.py:165`; no workflow code catches it by type. Test asserting it: `tests/codemie/workflows/test_checkpoint_postgres_concurrency.py:128-136` (`test_update_deleted_execution_still_raises`).
- Project exceptions live in `src/codemie/core/exceptions.py` (`TaskException:114`, `InterruptedException:122`, `MCPAuthenticationRequiredException:130`).

**Purpose C — an executor that stops itself cooperatively.**
- Abort is the only existing cooperative stop: `BaseNode._is_execution_aborted` (`src/codemie/workflows/nodes/base_node.py:745-764`) re-reads the row and checks `ABORTED`; `_run_success_path` raises `ExecutionAbortedException` before and checks after `execute` (`base_node.py:302-319`); `__call__` answers it with `abort_state` and routes to END (`base_node.py:262-264`). Service side: `WorkflowExecutionService._is_aborted` (`workflow_execution_service.py:110-118`) and the ABORTED checks in `fail` (129), `finish` (376), `finish_state` (490), `interrupt` (309) skip status writes.
- Retry opt-out marker: `WorkflowRetryPolicy.custom_retry_on` (`src/codemie/core/workflow_models/workflow_models.py:347-369`) returns False for any exception whose class has `RETRYABLE = False` (line 353), and for listed types.

**Purpose D — feature flag `features:workflowRecovery`.**
- `is_workflow_recovery_enabled()` — `src/codemie/enterprise/workflow_recovery.py:20-27`: False without enterprise package, else `customer_config.is_feature_enabled("workflowRecovery")`; read per call. Callers: `workflow.py:1141` (`_run_workflow_execution`, sync checkpoint durability), `bridge.py:144` (`attach_workflow_recovery`, read once at startup), `scripts/measure_workflow_checkpoints.py`. Test: `tests/enterprise/workflow_recovery_service/test_bridge_heartbeat.py` (`test_flag_follows_customer_config_feature`).

**Other touched code**
- Migrations: `src/external/alembic/versions/` (ini `src/external/alembic/alembic.ini`); a second tree `src/external/alembic_cli_analytics/` is unrelated. Current single head on the working tree: `f0a1b2c3d4e5_add_workflow_recovery_statuses.py` (revises `aad1456a4f17`; `downgrade` is `pass`); no file revises `f0a1b2c3d4e5`. Add-column precedent on this table: `a7c9e1f3b5d7_add_sub_workflow_execution_lineage.py` (`op.add_column`/`op.drop_column`).
- `make check-alembic` (`Makefile:34-35`) runs `scripts/check_alembic_heads.py --merge-with origin/main`: per tree, fails on >1 head, unknown `down_revision`, duplicate revision; `--merge-with` adds version files that exist only on the ref.

### Decisions Already in the Code
- Status writers write the full row from memory (`workflow_execution.py:205-209`) after a fresh re-read (`_refresh_workflow_execution`, `workflow_execution_service.py:583`); checkpoints alone are excluded (comment at line 191-192). Alternative: column-scoped updates (as `write_checkpoints`). Reason recorded: checkpoints must not be overwritten by stale writers (EPMCDME-16756 test `test_abort_and_checkpoint_survive_both_commit_orders`).
- Lost race on a deleted row is reported as `StaleDataError` with text "has been deleted", detected by `rowcount == 0`. A guard that adds a WHERE condition also yields `rowcount == 0`; today both cases map to the same check.
- Steps (`workflow_execution_states`) carry `execution_id` only, no generation column; the only parent-guarded step write uses `FOR UPDATE` on the parent row (`startup_recovery.py:65`).
- Flag is a function call, not a cached constant, except the recovery service which reads it once (`bridge.py:142`, "A flag change needs a restart").
- Sessions: `get_session()` joins an ambient `transactional_session()` if one is active (`src/codemie/clients/postgres.py:359-380`); commits inside it are no-ops.
- Migrations: one head per tree is enforced (`check_alembic_heads.py:149-155`); guides require running `alembic heads` before writing and before merging (`.ai-run/guides/agents/custom-tool-creation.md:54`, `.ai-run/guides/data/database-patterns.md:14-23`).

### Task Statements Checked Against the Code
- "Today no write has a condition on ownership" — holds (Purpose A; only `startup_recovery.py` conditions on status).
- "the base write is a full-row merge" — holds for `base.py:544`; for `WorkflowExecution` it is a full-row `UPDATE` by id (`workflow_execution.py:211`), not `merge`.
- "A lost race on a deleted row raises an error that already means 'row deleted'" — holds (`StaleDataError`, lines 213/224).
- "Nothing stops an executor on purpose today; the stop is cooperative" — holds; the abort check (Purpose C) is the existing cooperative stop and keeps working as is.
- "The flag and the Redis record ... are not in the repository yet" (story) — contradicted for the flag: `is_workflow_recovery_enabled` exists on this branch (`workflow_recovery.py:20`). The Redis record backend is EPMCDME-16759, not on this branch.
- "origin/EPMCDME-16759 may add a migration" — unverified by git (no shell in this research); its `mr-body.md` (in `docs/superpowers/tasks/2026-11-12-16759-.../mr-body.md:18,22`) states "no Postgres marker" and "the 409 does not use the `recovery_generation` marker (it does not exist yet)". `git diff origin/EPMCDME-16767_workflow-recovery-pod-loss...origin/EPMCDME-16759 -- src/external/alembic` would settle it.
- "Do not convert writers in workflow_execution_service.py / do not write generation 1 at start (16779)" — keeps Purpose A writers (`update`, `write_checkpoints`, `save`) in place with their consumers listed above.
- "Do not touch the codemie-enterprise pin" — holds as a constraint; 16759 changes the pin (`mr-body.md:7`).

### Consumers of Changed Contracts
Searched for every reader/writer of `WorkflowExecution` columns and serialisation (`model_dump`, `response_model`, `update(`, `save(`):
- `WorkflowExecution.update` full-row writers (8 call sites, Purpose A) — a new model column is included in their SET list from the in-memory copy.
- `POST /v1/workflows/{id}/executions` — `src/codemie/rest_api/routers/workflow_executions.py:221-343` has **no** `response_model` and returns the `WorkflowExecution` instance (`return execution`, line 343); its JSON body carries every model field.
- `GET .../executions` and `GET .../executions/{execution_id}` build `WorkflowExecutionResponse(**execution.model_dump())` (`workflow_service.py:660`, `workflow_executions.py:218`); `WorkflowExecutionResponse` (`workflow_execution.py:348-367`) lists fields explicitly, so extra keys are dropped. Contract test: `tests/codemie/rest_api/routers/test_checkpoint_response_contract.py:51-85` asserts `set(entries[0]) == set(detail) == set(WorkflowExecutionResponse.model_fields)`.
- OpenAPI baseline `tests/codemie/rest_api/router_guards/baselines/openapi.json` has `WorkflowExecutionResponse` (line 36108) and no `WorkflowExecution` table schema; checked by `tests/codemie/rest_api/router_guards/test_openapi_snapshot.py` (regenerate with `regenerate_baselines.py`).
- `pg_engine` fixture creates the table from `WorkflowExecution.__table__` (`test_checkpoint_postgres_concurrency.py:69`), so a model column appears in that test schema without a migration.
- EPMCDME-16759 (!4834) edits `finish`, `fail`, `abort`, `interrupt`, `finish_state` and `on_workflow_start` (`mr-body.md:9-10`) — same functions as the stop path below.

### Architecture and Layers Affected
- Data model: `core/workflow_models/workflow_execution.py` (`WorkflowExecution`, `WorkflowExecutionState`).
- Migration: `src/external/alembic/versions/`.
- Service: `service/workflow_execution/workflow_execution_service.py`.
- Executor: `workflows/workflow.py` (`_execute_workflow_stream`), `workflows/nodes/base_node.py`, `workflows/checkpoint_saver.py`.
- Enterprise seam: `enterprise/workflow_recovery.py`.

### Integration Points
**Executor error paths that write after an error (stop-path research):**
- Node level, `BaseNode.__call__` (`base_node.py:217-271`): `start_state` insert (247) → `_record_incoming_transition` (254, `record_transition`) → `_run_success_path` (`finish_state` at 323). On `Exception`: `_handle_execution_exception` (384-412) calls `finish_state(FAILED)` (390); on failure falls back to `_direct_state_update` (358-382, `state.save()`); calls `on_node_fail` callbacks; for LiteLLM BadRequest calls `fail()` (406) else re-raises (412) → LangGraph retry per `custom_retry_on` (may re-run the node, new `start_state`). `MCPAuthenticationRequiredException` → `finish_state` + `mark_authentication_required` (414-429). `finally: after_execution` (271).
- Graph level, `_execute_workflow_stream` (`workflow.py:967-1062`): `except Exception` → `_handle_task_exception` (1275-1305): `start_state("AI/Run Thoughts")` insert (1282), `finish_state(FAILED)` (1297), `fail()` (1301). `except InterruptedException` → `interrupt()` (1269). `finally`: close + drain ThoughtConsumer (writes `workflow_execution_state_thoughts`), `finish()` only if succeeded (1049-1050), `_auto_delete_execution` (1051), `VirtualAssistantService.delete_by_execution_id` (1055).
- Service: `fail()` (`workflow_execution_service.py:120-168`) → `update` + `_cleanup_inflight_states` (170-193, per-state `save()`, each exception logged and skipped) + metrics; `abort()` (195-228) same plus `_abort_active_sub_execution`.
- Checkpoint writes run inside `workflow.stream(...)` (`workflow.py:1160`) with `durability="sync"` when the flag is on; an exception from `CheckpointSaver.put` surfaces in `_execute_workflow_stream`'s `except Exception`.
- Sub-workflows re-enter `_execute_workflow_stream` on the parent's thread (`workflow.py:1011-1014`); child rows have `parent_execution_id`.

### Patterns and Conventions
- Guarded SQL via `sqlalchemy.update(...).where(...)` + `rowcount` check (`startup_recovery.py:49-75`, `workflow_execution.py:211-213`).
- Sessions via `get_session(self.get_engine())`; tests patch `get_engine`.
- Migrations: `op.add_column` / `op.drop_column`, typed `revision`/`down_revision` headers.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/data/database-patterns.md` — migrations go in `src/external/alembic/versions/`, check heads first.
- `.ai-run/guides/development/error-handling.md` — typed exceptions (P0 for errors).
- `.ai-run/guides/workflows/langgraph-workflows.md` — workflow node patterns.
- `.ai-run/guides/testing/testing-patterns.md` — pytest policy.

### Architectural Decisions
- EPMCDME-16756 artifacts (`docs/superpowers/tasks/2026-11-10-epmcdme-16756/`) record the checkpoint-only write and the stale-writer test.
- 16759 `mr-body.md` records: no Postgres marker, no write guard in that MR; status writers release the Redis owner after the Postgres write.

### Derived Conventions
- Lost-write detection by `rowcount`, not by ORM version columns (no `version_id_col` anywhere in the model).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/workflows/test_checkpoint_postgres_concurrency.py` — real PostgreSQL, two threads with `threading.Barrier`, `before_cursor_execute` capture of UPDATE statements, deleted-row `StaleDataError`.
- `tests/codemie/rest_api/routers/test_checkpoint_response_contract.py` — list/detail field set equals `WorkflowExecutionResponse` (uses `pg_engine`).
- `tests/codemie/rest_api/router_guards/test_openapi_snapshot.py` — OpenAPI baseline.
- `tests/codemie/service/workflow_execution/test_workflow_execution_service.py` — fail/abort/finish/finish_state/_cleanup_inflight_states.
- `tests/codemie/workflows/test_base_node_lifecycle.py` — node exception path, `_handle_execution_exception`.
- `tests/codemie/workflows/test_checkpoint_execution.py` — executor with checkpoints (also uses `TEST_LOCAL_PG_URL`).
- `tests/codemie/service/workflow_execution/test_startup_recovery.py` — conditional state write.

### Testing Framework and Patterns
- pytest; markers in `pytest.ini:18-20` are only `real_redis` and `enterprise`. Real-PostgreSQL tests are not marked: the `pg_engine` fixture (`test_checkpoint_postgres_concurrency.py:38-78`) skips when `TEST_LOCAL_PG_URL` is unset, fails unless the URL is loopback, database `codemie_checkpoint_disposable` with comment `codemie-checkpoint-tests-disposable`; creates a unique schema and the table from the model; patches `WorkflowExecution.get_engine`. Other users of the fixture import it (`test_checkpoint_response_contract.py:27`).

### Coverage Gaps
- No test of `_handle_task_exception` → `fail` → `_cleanup_inflight_states` with a write that is refused (no such error exists).
- No migration test for workflow_executions columns found.

---

## 5. Configuration and Environment

### Environment Variables
- `TEST_LOCAL_PG_URL` — opt-in real-PostgreSQL tests.
- `POD_NAME` — pod id in `BackendRecoveryPort.pod_id` (`enterprise/workflow_recovery_service/port.py:34`).

### Configuration Files
- `src/external/alembic/alembic.ini`; `Makefile:34` (`check-alembic`); `pytest.ini`.

### Feature Flags and Deployment Concerns
- `features:workflowRecovery` via customer config, enterprise-only (`workflow_recovery.py:20-27`).
- Migrations run at startup through `alembic_upgrade_postgres` (`postgres.py:280`).

---

## 6. Risk Indicators

- `WorkflowExecution.update` writes every column from the in-memory copy (`workflow_execution.py:205-209`); a `recovery_generation` column on the model is written back by all 8 status-writer call sites (see Consumers of Changed Contracts).
- `POST /v1/workflows/{id}/executions` returns the raw `WorkflowExecution` with no `response_model` (`workflow_executions.py:343`); its body carries every model field. Not covered by the OpenAPI baseline or the contract test.
- `make check-alembic` compares with `origin/main`, while this branch is stacked on `EPMCDME-16767_workflow-recovery-pod-loss`; a head conflict with another S1 child is not seen by that target.
- 16759 migration content unverified by git; its MR body says it has no Postgres marker.
- Stop path and 16759 change the same functions (`finish`, `fail`, `abort`, `interrupt`, `finish_state`) — merge-conflict zone.
- Error paths swallow and continue: `_cleanup_inflight_states` logs and skips each failure (`workflow_execution_service.py:189-193`); `_direct_state_update` logs (`base_node.py:378-382`); `_handle_execution_exception` re-raises into LangGraph retry unless the exception class has `RETRYABLE = False` (`workflow_models.py:353`).
- `_handle_task_exception` inserts a new step ("AI/Run Thoughts") before `fail()` (`workflow.py:1282`): an insert, not an update, so a WHERE-on-generation does not apply to it.
- ThoughtConsumer, `_auto_delete_execution` and `VirtualAssistantService.delete_by_execution_id` run in the `finally` of `_execute_workflow_stream` (`workflow.py:1046-1055`) regardless of how the run ended.
- `f0a1b2c3d4e5` has `downgrade: pass` (enum values); a new migration's downgrade is the first on this chain that removes something.
- Story says the flag is not in the repository yet; it is (`workflow_recovery.py:20`).

---

## 7. Summary for Complexity Assessment

The change touches the data model (`WorkflowExecution` in `core/workflow_models/workflow_execution.py`), the Alembic tree (one new version after the single head `f0a1b2c3d4e5`), and — for the stop path — the executor (`workflows/workflow.py`, `workflows/nodes/base_node.py`) and the service status writers (`workflow_execution_service.py`). The write path today is a full-row `UPDATE ... WHERE id` with `rowcount == 0 → StaleDataError("has been deleted")` for status, and a checkpoint-only `UPDATE` for checkpoints; steps are written by `save()`. A conditional-UPDATE precedent with a parent-row `FOR UPDATE` lock exists in `startup_recovery.py`, and the flag reader `is_workflow_recovery_enabled()` already exists on this branch.

Novelty: no ownership/generation concept exists anywhere in `src/`; the error type for a refused write is new; the only cooperative stop today is the ABORTED re-read. The executor error paths are layered (node `_handle_execution_exception` → LangGraph retry → graph `_handle_task_exception` → `fail` → `_cleanup_inflight_states`, plus `finally` cleanup) and several of them log-and-continue, which is the surface a stop path would cross.

Tests: a real-PostgreSQL two-thread harness already exists (`pg_engine`, opt-in by `TEST_LOCAL_PG_URL`, no pytest marker) and builds the table from the model. Response-shape tests cover list/detail and the OpenAPI baseline, not the POST body. Key risks: the full-row writer carrying the new column, the POST route returning the raw model, the parallel 16759 MR editing the same service functions, and `check-alembic` comparing with `origin/main` instead of the S1 base.

---

## 8. External References

- `docs/superpowers/tasks/2026-11-12-16778-recovery-generation-write-guard/story.md` — resolved. Facts used: managed = root execution with non-null `recovery_generation` (D9, D12); nullable integer column, existing rows null, downgrade drops it; column absent from API response models and OpenAPI baseline; stale writer gets an "ownership lost" error distinct from the deleted-row error; deleted row keeps today's error; set-generation N+1 rejects N on next write (D8, D10); set-to-null in the same write as a status change unmanages the execution; race test on real PostgreSQL with two sessions (D1); rejected executor makes no more status/step/checkpoint writes incl. error path, stop is by the executor itself, no thread kill or pool cancel (D5); other executions in the pod continue; flag off or no `features:workflowRecovery` component = same statement as today; no generation increase, no Redis record write, no `workflow_execution_recovery` table, no takeover change.
- `docs/superpowers/tasks/2026-11-12-16759-workflow-recovery-execution-record-backend/mr-body.md` — resolved (local copy). Facts: pin moved to a git ref of `EPMCDME-16758`; hooks in `enterprise/workflow_recovery_service/hooks.py`; release in `finish`/`fail`/`abort`/`interrupt`, progress in `finish_state`; "no Postgres marker, no write guard"; executor flag `manage_recovery` default False.
- FR page https://kb.epam.com/spaces/JBBMAFR/pages/2972487338 (spec sections 7.1, 7.3, 18.4) — not resolved (external URL, not fetched).
