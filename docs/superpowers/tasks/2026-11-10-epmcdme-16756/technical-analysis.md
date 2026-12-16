# Technical Research

**Task**: workflow checkpoint saver langgraph interrupt_before resume state persistence definition change flag
**Generated**: 2026-11-03
**Research path**: filesystem

---

## 1. Original Context

A story of FR-20261015-001 Recoverable Workflow Execution (Jira JBBMAFR-9, client BJB): "Checkpoint for every workflow". Persona: workflow author. Problem: a checkpoint exists only for workflows with interrupt_before; all other workflows cannot be continued. Done: with the flag features:workflowRecovery on, the state is saved after every completed step of any workflow; with the flag off everything is as today. Requirement R10 (it is NOT in the acceptance criteria of the spec, section 16, but it is a client requirement and must be included). Spec sections 1 and 6.1; the Investigation page. Scope: (1) Today CheckpointSaver is attached only when interrupt_before is set: codemie/src/codemie/workflows/workflow.py lines ~406-409. A saved interrupt_before keeps working as before. (2) put_writes stays a no-op; partial results of parallel branches are not saved (checkpoint_saver.py ~107). (3) Measure cost: write per step and checkpoint size in large workflows (find existing data or say what can be measured; do not invent numbers). Open questions: (a) comment by Oleksandr Cherevach on the Overview page (19.10, unanswered): a per-workflow flag, off by default, to reduce cost; contradicts R10 "for every workflow". (b) How to detect that the workflow definition changed after a checkpoint. Out of scope: protection of the checkpoint write. Repository: codemie only. Depends on story "Feature flag, enterprise bridge and service configuration for workflow recovery". Research list: CheckpointSaver, storage, wiring, LangGraph compile, thread_id/checkpoint_id, resume paths, resume without checkpoint, parallel/put_writes, definition versioning, cleanup/retention, write cost, state size growth, existing tests, how features:* flags are read. File:line evidence; mark unverified claims.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: persist the execution state after each step.**
- `src/codemie/workflows/checkpoint_saver.py:29` `CheckpointSaver(BaseCheckpointSaver)`: Postgres-backed, "stores only last state" (docstring :31). No `__init__`, so it is stateless; created fresh per use.
  - `put` (:70-84): finds the `WorkflowExecution` row by `thread_id`, **replaces** the whole `checkpoints` list with one entry (`timestamp`, serialized `data`, serialized `metadata`), then `execution_config.update(refresh=True)`. Returns `{"thread_id", "thread_ts"}`. Extra args (`*args`: new_versions) ignored. `put` does not check that the row exists: `_find_workflow_execution` returns None and `.checkpoints =` would raise AttributeError (unverified at runtime; read from code).
  - `get_tuple` (:44-61): loads the row, returns the last item of `checkpoints`; `thread_ts` filters by `timestamp <=` (:164-168). Returned config is the input config (no `checkpoint_id`; this saver uses `thread_ts`, not `checkpoint_id`). No `parent_config`, no pending writes.
  - `list` (:63-68) yields the same single stored item.
  - `put_writes(self, *args)` (:86-88 area; the task cites ~107, the file has it at the "Placeholder" method): `pass`. Test `tests/codemie/workflows/test_checkpoint_saver.py:110` asserts it does not raise.
  - `update_last_checkpoint` (:90-130): edits `messages[-1].content` and `context_store[output_key]` in the stored checkpoint, then `workflow_execution.checkpoints.append(checkpoint)` after `pop()` (the list ends with one item). Sole caller: `src/codemie/service/workflow_execution/workflow_update_output_service.py:41`, behind the router endpoint "Edit output of last workflow state on interrupt_before" (`rest_api/routers/workflow_executions.py:482`). It assumes `messages` and a `content[0]` shape (raises ValueError otherwise, :115).
  - Serialization: `self.serde.dumps_typed(obj)` -> JSON `{"type", "data": base64}` string (:36-39). Base64 inflates the serde bytes by about 33% (arithmetic, not measured).
- Storage: `WorkflowExecution.checkpoints` is `List[WorkflowExecutionCheckpoint]` in a JSONB column of table `workflow_executions` (`core/workflow_models/workflow_execution.py:163-165`; model `WorkflowExecutionCheckpoint{timestamp, data, metadata}` at :41; alembic `src/external/alembic/versions/61378ecc7214_create_workflow_executions.py:53`). So a checkpoint is a column of the execution row, not a table. Every `put` rewrites the full row through `BaseModelWithSQLSupport.update` (`rest_api/models/base.py:532-548`): sets `update_date = now()` (touch_timestamp default True), runs `validate_fields`, opens a new session via `get_session(self.get_engine())`, does `session.get` (SELECT) then `session.merge` + `commit`. Plus one `get_by_execution_id` SELECT before it. So per put: 2 SELECTs + 1 UPDATE + 2 sessions/checkouts, all synchronous in the worker thread (the executor uses sync `workflow.stream`, `workflow.py:1145`; no async path found).
- **Attachment point**: `workflow.py:_compile_graph` (:397-413). `interrupt_states = [s.id for s in states if s.interrupt_before]`; only if non-empty, `compile_args["interrupt_before"]` and `compile_args["checkpointer"] = CheckpointSaver()` are set (:408-411). Otherwise `workflow.compile(debug=...)` has no checkpointer. Import at :87. The only other `CheckpointSaver` user is `workflow_update_output_service.py:15`.
- **thread_id**: `_build_graph_config` (`workflow.py:1072-1078`) sets `configurable={"thread_id": self.execution_id}`; no `checkpoint_id`/`thread_ts` is passed anywhere in `src` (grep). `recursion_limit`, `max_concurrency` also set there.
- **Resume paths**:
  - Manual: `POST` resume, `rest_api/routers/workflow_executions.py:395-470`: checks READ permission, rejects AUTONOMOUS, `append_user_message_on_resume` if body has input, creates executor with `resume_execution=True`, runs `workflow.stream` in BackgroundTasks or streams. It does **not** check that a checkpoint exists.
  - Executor: `on_workflow_start` (`workflow.py:1218-1226`): when `resume_execution and execution_id`, `inputs = None` ("langchain will use the last checkpoint"), loads the execution, `start_progress()`, `resume_states()`. `_inject_resume_input` (:1112-1128) calls `workflow.update_state(config, {messages, context_store})` if user input is present. `_run_workflow_execution` (:1130-1139) then streams with `inputs` and calls `_check_for_interruption`.
  - Interrupt path: `_check_for_interruption` (:1160-1183), returns early if no interrupt states; else `workflow.get_state`; if `state.next`, builds `InterruptedException` with `check_state_size(serialize_state(...))` of state values -> `_handle_interrupt` (:1246) -> `workflow_execution_service.interrupt(...)` (`service/workflow_execution/workflow_execution_service.py:258`).
- **Resume of a workflow without a checkpoint today**: no checkpointer is compiled, so `workflow.stream(None, config)` runs with no saved state. What LangGraph 1.2.4 does with `None` input and no checkpointer (error, empty run, or restart) is **unverified**; no test in `tests/` covers it (grep of `resume_execution` in tests not done beyond the checkpoint files listed in section 4). For a workflow that had an interrupt_before, the checkpointer exists and `get_tuple` returns the stored one.
- **Parallel / fan-out**: `put_writes` no-op means pending writes of tasks that finished in a super-step with a failed sibling are lost; LangGraph re-runs the whole super-step on resume (LangGraph behavior; unverified here against 1.2.4 source). `max_concurrency` from `workflow_config.get_max_concurrency()` (`workflow.py:1070`). Convergence nodes use `defer=True` (:386-388). Map/iteration nodes: `find_map_nodes`, tests in `tests/codemie/workflows/test_iteration_map_reduce.py`. Whether `put` fires once per super-step (so after all parallel branches join) is LangGraph behavior, unverified.
- Versions: `langgraph = "1.2.4"`, `langgraph-checkpoint ^4.1.0` (`pyproject.toml:41,43`). Checkpointer interface in 4.x has `put(config, checkpoint, metadata, new_versions)` plus `put_writes(config, writes, task_id, task_path)` (library API; **not verified against the installed package**). The subclass here implements only sync methods, no `aget_tuple/aput`; async graph runs would hit the base-class NotImplemented (unverified).

**Purpose B: size/cost data already in the code.**
- `workflows/utils/utils.py:563` `MAX_JSONB_SIZE_BYTES = 1_000_000`; `check_state_size` (:644) replaces an oversized state with a `_truncated` marker. It is applied to `record_transition` workflow_context (`workflows/nodes/base_node.py:276-290`, per-step, state minus `PREVIOUS_EXECUTION_STATE_*`) and to the interrupt checkpoint snapshot (`workflow.py:1177`). **It is not applied in `CheckpointSaver.put`**: the checkpoint is stored whole, unbounded (JSONB column; PostgreSQL TOAST limit about 1 GB per field, general knowledge).
- Per-step state recording already exists: every node writes its whole serialized state (messages + context_store) to `workflow_context` via `record_transition`, capped at 1 MB. This is an existing per-step full-state write; the checkpoint adds a second one of similar content (reasoning from code; whether record_transition is a DB write per step: not opened, unverified).
- State content: `messages` (growing conversation), `context_store` (output_key variables), `user_input`, plus `PREVIOUS_EXECUTION_STATE_*` (`workflow.py:1173-1176`). Summarization: `messages_limit_before_summarization`, `tokens_limit_before_summarization`, `SUMMARIZE_MEMORY_NODE` (`workflow.py:392-399`) bound the messages growth. Checkpoint contains all channels, so it includes the `PREVIOUS_EXECUTION_STATE_*` that the interrupt snapshot strips.
- **No measured numbers found** in repo or docs (grep for checkpoint size/latency in `docs/`, tests, metrics: nothing). Can be measured: bytes of `len(checkpoint.data)+len(checkpoint.metadata)` at `put`; `put` wall time (2 SELECT + UPDATE); `pg_column_size(checkpoints)` on `workflow_executions` for existing interrupt_before runs; count of steps per execution from `workflow_execution_states`.

**Purpose C: detect that the workflow definition changed since a checkpoint.**
- `WorkflowConfig` (`core/workflow_models/workflow_config.py:77-130, 321-341`): fields `yaml_config` (current YAML), `yaml_config_history: List[YamlConfigHistory{yaml_config, date, created_by, change_notes}]` (:64-68, :104), `update_date` (inherited, `ix_workflows_update_date` :130). **No version number, no hash, no definition fingerprint.** `update` (:331-341) preserves history and calls `super().update` which bumps `update_date` (base.py:532). `update_date` changes on any save, not only definition changes; `WorkflowService` calls `execution.update(touch_timestamp=False)` for executions in one place (`service/workflow_service.py:491-493`).
- `WorkflowExecution` stores `workflow_id` but **no copy or hash of the config** (`workflow_execution.py:149-175`); executor takes the current config at resume (`resume_workflow_execution` -> `WorkflowService().get_workflow(workflow_id)`, router :406). So a resumed run uses the **latest** definition against an old checkpoint. `grep definition_hash|config_version` in `src`: none.
- The checkpoint `metadata` is serialized from `CheckpointMetadata` (a LangGraph dict); a field could be carried there (extra keys), but this saver passes it through unchanged (`put`). Spec text: Investigation lists "how to detect reliably that the workflow definition changed since the checkpoint" as an open question, no answer.

**Other touched code**: `workflow.py:1160-1183`, `1246`; `WorkflowExecutionService.interrupt`/`resume_states`/`record_transition`; `core/workflow_models/workflow_models.py:389` (`WorkflowState.interrupt_before: bool = False`; :403 renames key).

### Decisions Already in the Code
- Checkpoint = latest only, replaced on each put (`checkpoint_saver.py:31, 75-82`). Alternative (history of checkpoints) not chosen; `list()` therefore returns at most one item; reason: "none found" beyond the docstring.
- Storage on the execution row (JSONB), not a separate table; Spec 6.1 confirms "checkpoint store" stays, "no new recovery table".
- Checkpointer is attached at compile time per graph, and only on interrupt states (`workflow.py:408-411`). `_compile_graph` takes a `WorkflowConfig`; sub-workflows are separate executions with their own `thread_id` (`active_sub_execution_id`, `parent_execution_id` on `WorkflowExecution`, :173-175 area; nested semantics not opened, unverified).
- State size policy is truncate-to-marker at 1 MB for step/interrupt snapshots (`check_state_size`), but not for the checkpoint itself. A truncated state is not usable for resume.
- Flags: `customer_config.is_feature_enabled("x")` reads component `features:x`; missing means off (`configs/customer_config.py:401-411`, `is_component_enabled` :393). Runtime use precedent: `customer_config.is_feature_enabled("subWorkflow")` inside `workflow.py:626-630`. The `CONFIG_IDS` map (:30-50) lists known component ids; `workflowRecovery` is not there yet (dependency story). The customer configuration YAML is loaded once at init (`configs/customer_config.py:85-106`), so the flag is static while the backend runs and changes only after a restart.

### Task Statements Checked Against the Code
- "CheckpointSaver attached only when interrupt_before is set, workflow.py ~406-409": **holds** (actual lines 408-411).
- "put_writes stays a no-op, checkpoint_saver.py ~107": **holds** as a no-op; line differs from the task (~88 by my count of the method; the file is 190 lines; unverified exact number: check before citing).
- "A saved interrupt_before keeps working as before": the interrupt path depends on the checkpointer being attached and on `state.next`; `_check_for_interruption` returns early with no interrupt states (:1164) so adding a checkpointer to every graph does not change it for non-interrupt workflows. Holds for that path; `update_last_checkpoint` assumes the last checkpoint has `messages[-1].content[0]`, which for a checkpoint saved after any step (not only at interruption) may be a different shape (e.g. last message empty or not AI): keeps an existing mechanism with a new input shape. Consumer: `workflow_update_output_service.py:41`, endpoint :482.
- "R10 not in AC of spec section 16": not re-verified here (spec section 16 not opened); R10 wording confirmed at `confluence/1. Overview & Client Context.md` (R10) and `FR-20261015-001-all.md:59`.
- "Comment (a) contradicts R10": **holds as a conflict in text**. Comment 2974621949 (Oleksandr Cherevach, 2026-10-19) proposes a per-workflow `persistency` flag off by default, with only flagged workflows getting a recovery policy; R10 says "every workflow, whatever the workflow's configuration". No answer in the page. Existing per-workflow knobs: `WorkflowConfigBase` fields and the planned `recovery:` block (spec line 698); the Investigation says the per-workflow `recovery:` block carries retry policy only.
- "Flag read from customer-config (features:*)": holds, see Decisions.

### Consumers of Changed Contracts
Changing "which graphs get a checkpointer" / "what is in `checkpoints`" touches:
- `_check_for_interruption`, `get_state` / `update_state` use (`workflow.py:1112-1183`): unchanged when there is no interrupt state. For workflows with interrupt, the checkpoint now has the same content, but more frequent.
- `update_last_checkpoint` (service above): reads `checkpoints[-1]`, see shape caveat.
- Resume router (`workflow_executions.py:395-470`): resume of an old IN_PROGRESS/failed execution with no checkpoint is possible today and would continue to be.
- `WorkflowExecution.update` callers: `CheckpointSaver.put` does a full-row `merge` of the execution object it loaded, and the executor/status code updates the same row from other places (`workflow_execution_service.py`). A `put` writing a stale in-memory copy of other columns (status, output, tokens_usage) over a newer value is a lost-update hazard. Not verified (needs reading the status update code); the protected-write story is out of scope.
- API/UI: any API that returns `WorkflowExecution` would now return a large `checkpoints` field for all workflows (response model fields not checked; unverified). `rest_api/routers/workflow_executions.py` and `tests/.../router_guards/baselines/openapi.json` contain `checkpoints`: grep hit in openapi baseline, not opened.
- Retention: **none found** for checkpoints. Row column is cleared only by replace. No cleanup job refers to `checkpoints` (grep over `service/workflow_execution`, `workflow_service.py`: no hit). Terminal executions keep their last checkpoint forever; spec has `WORKFLOW_RECOVERY_RETENTION_SECONDS` for Redis only.

### Architecture and Layers Affected
Workflow engine (`workflows/workflow.py` compile), persistence adapter (`workflows/checkpoint_saver.py`), model (`core/workflow_models/workflow_execution.py`, `workflow_config.py`), config (`configs/customer_config.py`), REST resume (`rest_api/routers/workflow_executions.py`), execution service (`service/workflow_execution/`).

### Integration Points
LangGraph `StateGraph.compile(checkpointer=...)`; Postgres JSONB via SQLModel sessions; customer-config components; enterprise recovery service (other stories) reads the last checkpoint through the backend port.

### Patterns and Conventions
Flag check via `customer_config.is_feature_enabled`; `BaseCheckpointSaver` subclass with serde helpers; pytest with `MagicMock` and `patch('codemie.core.workflow_models.WorkflowExecution.get_by_execution_id')`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/workflows/langgraph-workflows.md` exists but has no mention of checkpoint, interrupt or resume (grep, no hits); no guide covers this domain. Spec section 6.1 and the Investigation "Fit Assessment" row "Checkpoint persistence: PARTIAL" state: attach to every workflow, `put_writes` stays a no-op, partial results of parallel branches are not persisted; "Checkpoint write points: two, `put` and `update_last_checkpoint`".

### Architectural Decisions
Flag `features:workflowRecovery` off by default, "enabling it protects only executions started afterwards" (Investigation). No ADR on checkpoint format. Page 5 Decision Record is 297 bytes (not read in detail).

### Derived Conventions
See section 2 Patterns.

---

## 4. Testing Landscape

### Existing Coverage
`tests/codemie/workflows/test_checkpoint_saver.py`: `get_tuple` (success/none), `list`, `put`, `put_writes`, `find_checkpoints`, `update_last_checkpoint` (4 variants). Other files mentioning checkpoint: `test_workflow_state_transitions.py`, `test_iteration_map_reduce.py`, `service/workflow_execution/test_workflow_execution_service.py`, `test_workflow_update_output_service.py`. Conversation checkpoint tests are a different saver (`agents/test_conversation_checkpoint_saver.py`).

### Testing Framework and Patterns
pytest, `unittest.mock`; DB is mocked, no real Postgres or real LangGraph run with this saver in the checkpoint test file.

### Coverage Gaps
No test for `_compile_graph` choosing the checkpointer (grep `_compile_graph|checkpointer` in `tests/codemie/workflows`: no hits). No test for resume without checkpoint, parallel branches with this saver, `put` when the execution row is missing, or `check_state_size` on a checkpoint.

---

## 5. Configuration and Environment

### Environment Variables
None for checkpoints today. Planned recovery settings belong to the dependency story. `PG_POOL_SIZE` (`clients/postgres.py:154`) bounds sessions; each `put` checks out 2 sessions in sequence per step (not concurrently).

### Configuration Files
`configs/customer_config.py` `CONFIG_IDS`; shipped customer config file not opened.

### Feature Flags and Deployment Concerns
`features:workflowRecovery` (to be added by the dependency story, sibling story dir `docs/stories/2026-11-02-workflow-recovery-flag-bridge-config/story.md`: flag off by default, missing component reads off, value changes apply only after restart).

---

## 6. Risk Indicators

- Speculative: write cost scales with steps x checkpoint size: full-row rewrite with base64-in-JSON in JSONB per step, 2 SELECT + 1 UPDATE, no cap on checkpoint size (`check_state_size` not applied). No measurements exist (Section 2 Purpose B).
- Speculative: a checkpoint written at every step may be unusable if it holds a truncated or very large state; `update_last_checkpoint` assumes a message shape (`checkpoint_saver.py:115`).
- Speculative: lost-update risk: `put` merges the whole loaded execution row (stale columns) while other code updates status/output on the same row.
- No definition version/hash exists (`workflow_config.py`); resume uses the latest config. Detection needs data that is not stored today. `yaml_config_history` and `update_date` are the only existing signals.
- Task statement keeps in place: per-workflow flag (comment a) vs R10 is unresolved; decision needed from product (requester).
- Keeps in place: `put_writes` no-op; parallel super-step partial results lost on recovery (re-run of the step: at-least-once, spec contract).
- Resume of a workflow without a checkpoint has no explicit guard (router :395-470); behavior of `stream(None)` with no checkpointer unverified.
- No retention/cleanup of `checkpoints`; every workflow now keeps a state copy in `workflow_executions` forever (Speculative: table growth).
- Only sync saver methods; async graph invocation unverified.
- Flag read time (compile vs start) can change mid-execution if read dynamically (`customer_config` dynamic override).

---

## 7. Summary for Complexity Assessment

Layers: workflow engine compile (`workflow.py:_compile_graph`), the Postgres checkpoint saver, and the flag read. The existing code change surface is small: one condition in `_compile_graph` and one flag lookup, with a saver that already works for the interrupt case. The saver stores the latest checkpoint only, in a JSONB column of the execution row, thread_id = execution_id, and no `checkpoint_id` is used anywhere.

Novelty is low in code but high in unknowns: no measured cost or size data exists; checkpoint size is not capped; no definition version or hash exists to detect a changed definition; no retention exists; resume without a checkpoint is unguarded. `update_last_checkpoint` was designed for interrupt checkpoints. Tests for the saver exist but are mock-only, with no test of the compile wiring.

Open product question: the per-workflow flag (Cherevach comment) conflicts with R10; the story text says R10 must be included, so the question is for the requester, not a research finding.

---

## 8. External References

Named by task: spec `/Users/oleg_sotnichenko/codemie-dev/docs/fr-20261015-001/confluence/attachments/Recoverable Workflow Execution _UNDER-REVIEW_/FR-20261015-001-recoverable-workflow-execution-spec.md` (resolved; read sections 1 and 6.1 only; section 16 not read), `1. Overview & Client Context.md` (resolved; R10 and the 2026-10-19 comment by Oleksandr Cherevach present, unanswered), `2. Investigation.md` (resolved), `FR-20261015-001-all.md:59` (R10), dependency `docs/stories/2026-11-02-workflow-recovery-flag-bridge-config/story.md` (resolved, first 80 lines).
Quotes: R10 "the state of every execution is persisted after every completed step, whatever the workflow's configuration"; comment: "I wonder, if each workflow should have configurable flag, like persistency, which is off by default ... it might be resource costly."; Investigation: "put_writes is a no-op and stays so; partial results of parallel branches are not persisted"; open question "Cost of writing a checkpoint after every step for every workflow, and checkpoint size in large workflows."
