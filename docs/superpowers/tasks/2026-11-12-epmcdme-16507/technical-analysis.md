# Technical Research

**Task**: workflow contract validation runtime
**Generated**: 2026-11-12
**Research path**: codegraph

---

## 1. Original Context

Implement Jira EPMCDME-16507 "Runtime Contract Checks, Retry and Findings (codemie)". The complete verbatim ticket (description, all acceptance criteria, out of scope, decisions D1-D13, constraints) is in docs/superpowers/tasks/2026-11-12-epmcdme-16507/ticket.md — read it first; it is the requirements. Branch epmcdme-16507 is cut from epmcdme-16504, which contains the save-time contract linker flag/model/analysis this feature reuses (flat-model type/presence rules, output-contract form classification, validation-mode resolution, provenance analysis). Note the ticket warns an older technical-analysis.md (2026-10-28) predates 16503/16504 code; research the current code only.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: check a node's actual input/output against declared contracts at runtime.
- None found at runtime. Searched `workflows/nodes`, `workflows/workflow.py`, `base_node.py`: no input or output conformance check exists. Save-time pieces only (below).
- Node lifecycle: `src/codemie/workflows/nodes/base_node.py:217` `BaseNode.__call__`: `generate_execution_context` -> `before_execution` (:766, may return a redirect Command) -> `get_task` -> `workflow_execution_service.start_state` (:247, creates the execution-state row) -> `_record_incoming_transition` -> `_run_success_path` (:294).
- `_run_success_path`: abort check -> `callback.on_node_start` -> `self.execute` (:313) -> `post_process_output` -> `finish_state(SUCCEEDED, output)` (:323) -> `callback.on_node_end` -> `finalize_and_update_state` (:338, writes context). Check points between `start_state` and `finish_state` exist in this method; output is written to context only in `finalize_and_update_state`, after `finish_state`.
- Failure path: `__call__` catches `Exception` -> `_handle_execution_exception` (:384): `handle_execution_failure`, `finish_state(FAILED, output=str(e))` (direct DB fallback `_direct_state_update` :358), `callback.on_node_fail` for each callback, then bare `raise` (except LiteLLM BadRequestError, which calls `workflow_execution_service.fail` and returns `END_NODE`). `ExecutionAbortedException` and `MCPAuthenticationRequiredException` have separate branches.
- `finally` always calls `after_execution`.
- Node subclasses: `agent_node.py` (placeholder resolution via `workflow_state.resolve_dynamic_values_in_prompt`, :141), `tool_node.py` (`input_key` namespace, :469-484), `transform_node.py` (own `output_schema` validation via `_validate_output` :195; `input_key` :232), `state_processor_node.py`, `supervisor_node.py`, summarize, sub-workflow (`workflow.py:998 init_sub_workflow_node`). `BaseNode.execute` is abstract.
- Structured-output enforcement for schema-form output already exists for agents: `agents/assistant_agent.py:272-273` (`llm.with_structured_output`), `agents/langgraph_agent.py:374,395` (`response_format`), `service/assistant_service.py:880` (reads `workflow_state.output_schema`). It enforces at the model call; it does not check the final node output or record findings.

Purpose B: retry policy for node execution attempts.
- `WorkflowRetryPolicy` and `custom_retry_on` at `core/workflow_models/workflow_models.py:341-369`. Retry is LangGraph-level: `workflow.py:451,453,682-700` pass `retry=workflow_config.get_effective_retry_policy(state=state)` to `workflow.add_node`. So a retry re-invokes the whole `BaseNode.__call__` (a new `start_state` row per attempt).
- Non-retry rules today: duck-typed `exc.RETRYABLE is False` marker (:353) and a fixed exception tuple `InvalidCredentialsError, TruncatedOutputError, IteratorInputNotFoundError, LiteLLMBadRequestError` (:355-358); `TaskException` is unwrapped to `original_exc` (:350). Consumers of `custom_retry_on`: `get_effective_retry_policy` callers above; sub-workflow pool compile path `service/workflow_pool.py:97 _compile_for` -> `WorkflowExecutor._compile_graph`.

Purpose C: contract rules reusable at runtime (from 16503/16504, `src/codemie/workflows/contracts/`).
- `reader.py:54 ContractForm` (NONE, SCHEMA, EXAMPLE, LIST, INVALID); `reader.py:90 classify_output_contract(value)` returns `OutputContract(form, fields: tuple[ContractField(name, types|None, required|None)], ...)`; array-root schema is classified LIST (`_array_root_contract` :175).
- `reader.py:104 read_input_contract_fields(text)` returns top-level `ContractField`s of a declared `input_schema`, or `None` when `check_input_contract` rejects it (`input_contract.py`).
- `settings.py:43 read_contract_settings(config)` reads `validation` and `require_input_contracts` from the `yaml_config` text; default mode WARN (:34). `policy.py:276 resolve_state_modes(states, settings)` gives per-state mode; `_state_mode` :294. `ContractValidationMode` lives in `workflows/constants.py` (WARN/STRICT).
- `linker.py:50 link_workflow_contracts(config, resolver=None)` -> `ContractLinkReport` (never raises; failure becomes an ANALYSIS_FAILURE record). `resolver=None` means every tool schema is unknown, so no service call is made. Report records (`models.py:141 ContractRecord`) carry `field`, `consumer_state_id`, `provenance: Provenance(producers, sources_checked, overwritten_by, removed_by, mechanism)`, `reason` constants in `simulate_model.py` (e.g. `REASON_REMOVED`, `REASON_NOT_GUARANTEED`).
- Provenance rendering text: `policy.py:343 render_message`, `_fragments` :654, `_node_clause` :682; `validation/contract_issues.py:178 _detail` and `_provenance_line`.
- "Flat-model type/presence rules": no symbol named so was found by name search in `workflows/`; the type/presence logic is in the simulate/abstract-context modules (`simulate_context.py`, `abstract_context.py`, `simulate_model.py` REASON_TYPE_MISMATCH :57, `effects.py` NOTE_TYPE_CONFLICT :63). Exact reusable function for runtime not pinned down here.
- Iteration item handling at save time: `simulate_model.py:45 ITERATION_ITEM_SOURCE`, `simulate_context.py:279 mark_item_unknown` (item keys unknown at save time). No runtime item-overlay helper was found in `workflows/nodes` by name.
- Node kind classification: `effects.py:72 NodeKind`, `classify_node_kind` :129 (agent, tool, sub-workflow, custom, transform, summarize, supervisor).

Purpose D: store runtime findings and the execution config hash.
- Execution-state row: `core/workflow_models/workflow_execution.py:121 WorkflowExecutionState` (table `workflow_execution_states`; fields from `BaseWorkflowExecutionState` :104: execution_id, name, state_id, task, status, started_at, completed_at, preceding_state_ids, iteration_number, history_index, truncated; plus `output`). No findings storage exists; no similar linked child table exists except `WorkflowExecutionStateThought` (:48, keyed by `execution_state_id`) and `WorkflowExecutionTransition` (:126).
- Execution row: `workflow_execution.py:150 WorkflowExecution` (table `workflow_executions`); no config hash/identity column. Created at `service/workflow_service.py:351`; no `yaml_config` fields stored on it. `WorkflowConfig.yaml_config_history` exists (`workflow_config.py`, used in `update` :340).
- API read models: `WorkflowExecutionResponse` (:304, response model of `GET` at `rest_api/routers/workflow_executions.py:216-219`), `WorkflowExecutionStateWithThougths` (:388), `WorkflowExecutionStateOutput` (:383, route :698-704), `WorkflowExecutionStatesIndexService.run` (`service/workflow_execution/workflow_execution_states_index_service.py:29`) serialises state rows through `retrieve_model(**state.model_dump())`.
- Cascade delete: `WorkflowExecution._delete_executions_cascade` (:204) removes thoughts, transitions, states in order; a new findings table is not covered by it.
- Other readers of `WorkflowExecutionState` (20 callers): `startup_recovery.py`, `workflow_execution_history_formatter.py`, `workflow_thoughts_list_service.py`, `workflow_update_output_service.py`, `thought_consumer.py`, `state_processor_node.py`.

Other touched code: `service/workflow_execution/workflow_execution_service.py` (`start_state` :393, `abort_state` :431, `finish_state` :442, `fail` :82, `resume_states` :289); `workflows/workflow.py` (`WorkflowExecutor`, builds `WorkflowExecutionService` at :422, constructs nodes at :627-700).

### Decisions Already in the Code
- Flag convention (16504): `config.py:1015` `WORKFLOW_CONTRACT_LINKING_ENABLED: bool = False`; read in one place `service/workflow/save_validation.py:63 contract_linking_enabled()`; new flag is set in three places: `config.py`, `.env.example` (`true` locally, line 19), `deploy-templates/values.yaml` extraEnv (`"false"`, line 57-58). Recorded in `.ai-run/guides/development/configuration-patterns.md:27` and `.ai-run/guides/workflows/langgraph-workflows.md:32`. Convention: do not read the config in routers or the executor directly.
- Contracts live in `yaml_config` text, not model fields: `WorkflowState.validation` is `Optional[Any]` and `input_schema` is text-or-None (`workflow_models.py:388-393, 434-442`); workflow-level `validation` is not a field and is read from YAML text by `settings.py`. Stored as such so loading never fails.
- Linker never raises and uses per-call immutable reports (`linker.py:24`, `models.py:167`). Convention for new contract code: degrade, log, do not fail the caller (guide line 33).
- Config parsing: `WorkflowConfig.parse_execution_config` (`workflow_config.py:240`) builds `states`, `tools`, `custom_nodes` from `yaml_config`; running configuration is available as `WorkflowConfig` on the executor (`WorkflowExecutor.workflow_config`).
- Retry is decided by LangGraph via exception inspection (`custom_retry_on`), not inside the node. Alternative (decide in node) not present.
- Execution-state data direction: output is stored as text in `output`; a finding needs to be queryable by execution and by state row, a direction the current tables serve only through `execution_id` / `execution_state_id` indexes on separate rows.
- Alembic: all schema changes via `src/external/alembic/versions/` (211 revisions seen; heads merged by e.g. `8eb9522661cf_merge_heads.py`, `7d4e5f6a8b9c_merge_icon_repo_and_workflow_heads.py`). Current head not determined in this run.

### Task Statements Checked Against the Code
- "Nothing today checks the node's actual input or output against a declared contract" — holds (searched nodes, executor).
- "Schema-form output contract already gets structured-output enforcement at runtime" — holds for agent nodes (`assistant_agent.py:272`, `langgraph_agent.py:374`); transform nodes validate their own output (`transform_node.py:195`). Not verified for tool / sub-workflow nodes.
- "Execution-state records keep only a status and an output" — holds (`WorkflowExecutionState` fields above).
- "Contract failures must never be retried" — keeps `custom_retry_on` (`workflow_models.py:347`) and LangGraph retry (`workflow.py:451-453, 682-700`) in place; the existing `RETRYABLE is False` marker (:353) and exception tuple are the present non-retry mechanisms; consumers: all nodes added via `add_node(retry=...)`, `workflow_pool._compile_for`.
- "Past configurations already live in yaml_config_history" — holds (`WorkflowConfig.update`, :340).
- "Runtime-checks flag settled as a settings boolean beside the save-time flag" — holds as convention (see flag decision).
- "Check runs after the execution-state record exists, not in the pre-execution hook" — holds structurally: `start_state` (:247) follows `before_execution` (:240).
- "Entry node ... context formed from initial input", "first node of an iteration reads item fields where node type reads them" — unverified for runtime code: no runtime item-overlay helper found by name; what would settle it: reading `agent_node.py`, `tool_node.py`, `transform_node.py` execution-context construction and the iteration code in `workflow.py`.
- ticket.md `technical-analysis.md` (2026-10-28) is stale — consistent: `WorkflowState` already has `input_schema`/`validation`.

### Consumers of Changed Contracts
- `BaseNode.__call__` / `_run_success_path` / `_handle_execution_exception` (`base_node.py:217,294,384`): subclassed by all node types; tests for the base node found: `tests/codemie/workflows/nodes/test_base_node_truncation.py` (others not enumerated).
- `custom_retry_on` (`workflow_models.py:347`): LangGraph `add_node` in `workflow.py:451-453, 682-700`; `workflow_pool.py:97`.
- `WorkflowExecution` (table `workflow_executions`): created at `workflow_service.py:351`; read via `WorkflowExecutionResponse` (`routers/workflow_executions.py:216`), `get_by_execution_id`, `_delete_executions_cascade`, export `workflow_executions.py:851 export_workflow_execution`.
- `WorkflowExecutionState`: 20 callers incl. `startup_recovery.py`, history formatter, thoughts services, `state_processor_node._fetch_states` (:173); API models `WorkflowExecutionStateWithThougths` / `Response` extend `BaseWorkflowExecutionState`, so a field added to the base class reaches those models.
- `WorkflowExecutionStatesIndexService.run`: builds response models via `model_dump()` of state rows.
- `ContractLinkReport` / `link_workflow_contracts`: save pipeline `service/workflow/save_validation.py`, `validation/contract_issues.py`, router `test_workflow.py`; parity test `tests/codemie/workflows/validation/test_contract_parity.py`.
- `WORKFLOW_CONTRACT_LINKING_ENABLED` pattern files: `config.py`, `.env.example`, `deploy-templates/values.yaml`, `tests/codemie/configs/test_env_example.py` (env example parity test).

### Architecture and Layers Affected
- Workflow runtime (`workflows/nodes/base_node.py`, node subclasses, `workflows/workflow.py`), contracts domain (`workflows/contracts/`), models/persistence (`core/workflow_models/workflow_execution.py`, Alembic), service (`service/workflow_execution/workflow_execution_service.py`, `workflow_service.py`), REST (`routers/workflow_executions.py`), config (`configs/config.py`, `.env.example`, Helm).

### Integration Points
- LangGraph retry hook (exception-driven); callbacks `on_node_start/on_node_end/on_node_fail`; thought_queue stream events (`WorkflowStateEvent`); sub-workflow nodes (child execution via `parent_execution_id`, `active_sub_execution_id`); `WorkflowExecutionService` DB writes.

### Patterns and Conventions
- SQLModel tables extend `BaseModelWithSQLSupport` (`rest_api/models/base.py:374`), `__tablename__`, JSONB via `SQLField(sa_column=Column(JSONB...))`; indexed id columns via `SQLField(index=True)`.
- Contract-layer modules are leaves (no imports from `validation`); per-call immutable models; reason/label string constants in `simulate_model.py`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/workflows/langgraph-workflows.md` (flag-read convention, degrade-not-fail rule), `.ai-run/guides/development/configuration-patterns.md` (three-place flag rule), `.ai-run/guides/data/database-patterns.md`, `.ai-run/guides/data/repository-patterns.md`, `.ai-run/guides/api/rest-api-patterns.md` (not opened in this run).

### Architectural Decisions
- Ticket decisions D1, D9, D11, D12, D13 (see ticket.md): hash on execution record, provenance recomputed from the running configuration, no second history, flag as settings boolean.

### Derived Conventions
- Contract code is isolated under `workflows/contracts/`; runtime code that wants its rules should import from there.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/workflows/validation/test_contract_issues.py`, `test_contract_locations.py`, `test_contract_output_reader.py`, `test_contract_effects.py`, `test_contract_simulate.py`, `test_contract_parity.py`.
- `tests/codemie/service/workflow/test_save_validation.py`, `tests/codemie/rest_api/routers/test_workflow.py`, `tests/codemie/service/test_workflow_version_service.py`, `tests/codemie/configs/test_env_example.py`.
- `tests/codemie/workflows/nodes/test_base_node_truncation.py`, `tests/codemie/workflows/test_tool_node_running_user.py`, `tests/codemie/rest_api/routers/test_workflow_executions.py`, `tests/codemie/service/workflow_execution/test_workflow_execution_state_index_service.py`, `tests/codemie/core/workflow_models/test_workflow_execution.py`, `tests/codemie/service/test_workflow_pool.py`.

### Testing Framework and Patterns
- pytest (guide `.ai-run/guides/testing/testing-patterns.md`); mocks via `unittest.mock.patch`; version not determined.

### Coverage Gaps
- `WorkflowExecutionStateOutput` and `WorkflowSpec` flagged by codegraph as having no covering tests. No tests found for LangGraph retry interplay with `BaseNode.__call__` failure path (only `test_base_node_truncation.py` located for base node).

---

## 5. Configuration and Environment

### Environment Variables
- `WORKFLOW_CONTRACT_LINKING_ENABLED` (`config.py:1015`, `.env.example:19`, Helm `values.yaml:57`). No runtime-checks flag exists yet.
- `SUBWORKFLOW_POOL_ENABLED`, `SUBWORKFLOW_POOL_MAX_SIZE` (sub-workflow pool, adjacent).

### Configuration Files
- `config.py`, `.env.example`, `deploy-templates/values.yaml`; `src/codemie/workflows/execution_config_schema.yaml` (YAML schema stage; `retry_policy` at :60, :260; `output_schema` :255).

### Feature Flags and Deployment Concerns
- Alembic migrations run on every deploy regardless of flag state (ticket constraint).

---

## 6. Risk Indicators

- Speculative: the check point between `start_state` and `finish_state` in `_run_success_path` is shared by every node type; strict failure must reach `_handle_execution_exception` yet avoid LangGraph retry, which today is exception-driven via `custom_retry_on` (the only mechanisms are the `RETRYABLE` marker and the exception tuple). See Consumers of Changed Contracts.
- `finish_state(SUCCEEDED)` and `finalize_and_update_state` order in `_run_success_path` bounds where an output check can sit relative to status and context writes.
- Existing mechanism kept in place by the task ("today's retry policy applies unchanged"): `custom_retry_on` / `get_effective_retry_policy`; consumers listed under Consumers of Changed Contracts.
- Runtime item overlay / entry-node context formation not located by name; node-specific input readers (`agent_node.py:141`, `tool_node.py:469-484`, `transform_node.py:232`) differ.
- Flat-model type/presence rules and the provenance extraction are not exposed as a single named function; reuse points need confirming in `simulate_*`, `abstract_context.py`, `policy.py` (render helpers coupled to `Finding`).
- Provenance recompute from `yaml_config` per finding (analysis cost on a run in progress); `link_workflow_contracts(config, resolver=None)` is the no-service-call entry, but it needs a parsed `WorkflowConfig`.
- `WorkflowExecution` has no config-identity column; `BaseWorkflowExecutionState` is shared by three API models, so field additions propagate.
- Delete cascade (`_delete_executions_cascade`) does not know a new findings table.
- New table + column require an Alembic migration; head revision not determined; two merge-head migrations exist in history (possible multiple heads).
- Sub-workflow nodes and external-write tools: exactly-once behaviour under strict failure depends on retry suppression and on the sub-workflow executing before the output check.
- Resume path (`WorkflowExecutionService.resume_states` :289): which `WorkflowConfig` a resumed run executes was not traced.
- `.env.example` parity test (`test_env_example.py`) constrains the new flag.

---

## 7. Summary for Complexity Assessment

The change touches the workflow runtime (`BaseNode.__call__`/`_run_success_path`/failure handler and the node subclasses), the contracts domain (reuse of `ContractForm`, `classify_output_contract`, `read_input_contract_fields`, `read_contract_settings`/`resolve_state_modes`, `link_workflow_contracts` for provenance), persistence (a new linked table and a column on `workflow_executions`, plus an Alembic migration), the execution REST models, and configuration (a new settings flag in the three-place convention). Nothing at runtime checks contracts today, so the check, finding record, hash and API exposure are all new surfaces.

Technical novelty is moderate: the contract rules and provenance analysis exist and never raise, but they were built for save time. Retry is decided by LangGraph through `custom_retry_on`, outside the node, and every node type shares the base lifecycle, so the strict path interacts with a shared mechanism consumed across the executor and sub-workflow pool. Input reading differs per node type (agent placeholders, tool `input_key`, transform), and the runtime item overlay was not found.

Test posture: strong coverage of the linker and save pipeline; thin coverage located for the base-node lifecycle and retry interplay. Key risks are retry suppression for contract failures, the output-check position relative to status and context writes, provenance recompute on the running config (including after resume), a shared-model API surface, and the migration.

---

## 8. External References

- `docs/superpowers/tasks/2026-11-12-epmcdme-16507/ticket.md` — resolved and read. Facts needed: ACs (input check before execute, per-node type item overlay, transform does not read item; output check before write/succeeded; strict fails once, never retried, FAILED recorded once, callbacks once; warn records and continues; flag off means no checks, no findings, no hash, no API field; linker flag independent; finding record fields `execution_id, execution_state_id, state_id, check, field, expected, actual, mode, message` plus provenance result or explicit "none available"; hash of effective YAML stored on execution, not in API response, not updated on resume); D12 (provenance recomputed on the running configuration, no service call), D13 (settings boolean beside the linker flag, off by default); Alembic migration required; no second history besides `yaml_config_history`.
- Spec FR-20261006-001 v6.0 and the 2026-10-28 `technical-analysis.md`: named but not provided as paths; not read.
