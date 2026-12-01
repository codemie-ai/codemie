# EPMCDME-16507 Runtime Contract Checks, Retry and Findings - Implementation Plan

**Goal:** Check each node's real input/output against declared contracts at runtime, store findings, never retry a contract failure, explain missing inputs via provenance. Spec: `spec.md`; requirements: `ticket.md`.

**Conventions:** Commit per task using the repository's existing convention. Follow `.ai-run/guides` (database, configuration, testing patterns). Contract code under `workflows/contracts/` stays a leaf (no import from `validation`).

**Resolved planning items:**
- Exception module: `src/codemie/workflows/exceptions.py` (beside `IteratorInputNotFoundError`).
- Cap: `MAX_FINDINGS_PER_EXECUTION = 100`; `actual` truncated to 200 chars; stored as type name for non-strings.
- Type/presence: no reusable function exists (`reader._schema_fields` only reads fields; `effects._json_types` is private and maps Python values to JSON type names). Write a small pure function over `ContractField`; reuse the same JSON-type mapping by copying its logic (integer satisfies number).
- Alembic: run `alembic heads` for the single current head; use it as `down_revision`.
- Retry identity (from code): LangGraph re-runs a failed node with the same input packet, but `start_state` (`base_node.py:247`) creates a new execution-state row per attempt, so `execution_state_id` is not stable. The packet is stable: `PREVIOUS_EXECUTION_STATE_ID` (set at `base_node.py:350-354`, copied into each `Send` at `workflow.py:858`) separates revisits of the same node in a loop; `ITERATION_NODE_NUMBER_KEY` (`index + 1`, `workflow.py:853`) and `OUTER_ITERATION_NODE_NUMBER_KEY` (`:855`) separate iteration items, including nested ones. The item itself (`TASK_KEY`) is not used (can be large). Stable `iteration_key` = `"<previous_execution_state_id or ''>|<outer or 0>|<iteration or 0>"`.
- Runtime response fields are omitted by one mechanism: a `model_serializer(mode="wrap")` on `WorkflowExecutionResponse` that drops `findings`, `findings_total` and `dropped_count` when they are `None`, plus a single builder that leaves them `None` when the flag is off. The serializer is used by both the GET (`response_model`) and the list (plain dict, `jsonable_encoder`) paths.

**Spec deviations (user-confirmed at plan gate):**
- Finding uniqueness is (`execution_id`, `state_id`, `iteration_key`, `check`, `field`), not the spec's per-execution-state key, so a retry does not duplicate a finding.
- `findings_total` is a stored column on the execution record; `dropped_count` is derived (`findings_total` minus saved rows), with no separate counter. The list response carries the counts only; `findings` is on the GET only.

---

### Task 1: Flag in three places and one reader
- Add `WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED: bool = False` after `config.py:1015`; `.env.example` (`true`, beside line 19); `deploy-templates/values.yaml` extraEnv (`"false"`, after line 58). Note it in `.ai-run/guides/development/configuration-patterns.md:27` and `workflows/langgraph-workflows.md:32`.
- New `src/codemie/workflows/runtime_contracts.py` with `runtime_checks_enabled()`, the only reader of the flag.

Test-first: yes - a test that `runtime_checks_enabled()` is False by default and follows the patched config; `tests/codemie/configs/test_env_example.py` passes with the new variable.

### Task 2: Contract-failure exception that is never retried
- In `workflows/exceptions.py` add `ContractViolationError(Exception)` with class attribute `RETRYABLE = False`, carrying `check` ("input"/"output"), `state_id`, and the findings. `custom_retry_on` (`workflow_models.py:353`) needs no change.

Test-first: yes - `WorkflowRetryPolicy.custom_retry_on(ContractViolationError(...))` is False, also when wrapped in `TaskException(original_exc=...)`; a plain execution error is still retried.

### Task 3: Pure check functions
- New `src/codemie/workflows/contracts/runtime_check.py`: frozen `RuntimeFinding(check, field, expected, actual, message)`; `check_input(fields, context) -> list[RuntimeFinding]` (missing required field, top-level type mismatch; unknown `types`/`required` skipped); `check_output(contract, parsed) -> list[RuntimeFinding]` for `ContractForm.SCHEMA` only (any other form returns `[]`); non-dict `parsed` yields one finding with field `""`, expected "object" (the "output not an object" finding). Extra keys never reported. Null satisfies only types containing "null".

Test-first: yes - missing required, mistyped, integer-for-number accepted, extra key ignored, non-object gives exactly one finding, EXAMPLE/LIST/INVALID/NONE give none.

### Task 4: Findings table, execution columns, migration, cascade, counting
- `core/workflow_models/workflow_execution.py`: new `WorkflowExecutionStateFinding` table `workflow_execution_state_findings` (indexed `execution_id`, `execution_state_id`; `state_id, iteration_key, check, field, expected, actual, mode, message`, JSONB `provenance`). Unique constraint on (`execution_id`, `state_id`, `iteration_key`, `check`, `field`) - not on `execution_state_id`. `execution_state_id` records the latest attempt that produced the finding.
- On `WorkflowExecution` (:150): nullable `config_hash`, and `findings_total: int = 0` (NOT NULL, server default 0). Neither is a field of `WorkflowExecutionResponse` (:304) except through Task 8. Delete findings first in `_delete_executions_cascade` (:204).
- One Alembic revision in `src/external/alembic/versions/` (table, unique constraint, both columns), follow `.ai-run/guides/data/database-patterns.md`.
- Repository-style helper `add_finding(...)`, one transaction: (1) `INSERT ... ON CONFLICT DO NOTHING RETURNING id`, inserting only while the saved-row count for the execution is below the cap (conditional in the same statement); (2) row returned: new and saved, so run `UPDATE workflow_executions SET findings_total = findings_total + 1 WHERE execution_id = :id` (SQL expression, never read-modify-write); (3) no row returned: look up the identity key; present means a retry duplicate, change nothing; absent means a new finding over the cap, so increment `findings_total` only. Retries therefore neither add rows nor raise the total. Known limit: a retried over-cap finding is not stored, so it cannot be recognised and counts again; stated in the helper docstring.
- `dropped_count` is computed on read as `findings_total - count(saved rows)`; no dropped column.

Test-first: yes - the same (state, iteration_key, check, field) written under two different `execution_state_id`s leaves one row and `findings_total` 1; the same finding under a different `iteration_key` or `previous_execution_state_id` is a second row; the 101st distinct finding is not stored but `findings_total` is 101; N parallel `add_finding` calls on distinct findings give `findings_total` N (concurrent atomic increment, real DB session); deleting an execution removes its findings; `config_hash` is absent from the response model fields.

### Task 5: Config hash at execution creation
- In `WorkflowService.create_workflow_execution` (`workflow_service.py:296`, row built near :351), when `runtime_checks_enabled()`, set `config_hash` to a SHA-256 of `workflow_config.yaml_config`. Resume never calls this method, so it is set once.

Test-first: yes - flag on stores the hash, editing the workflow afterwards does not change it; flag off leaves it NULL.

### Task 6: Checker (mode, provenance, identity, degrade guard)
- In `runtime_contracts.py` add `finding_identity(state_schema) -> str` building `iteration_key` as defined above (reads `PREVIOUS_EXECUTION_STATE_ID`, `OUTER_ITERATION_NODE_NUMBER_KEY`, `ITERATION_NODE_NUMBER_KEY`; missing values fall back to `''`/0).
- Add `RuntimeContractChecker(workflow_config, execution_id, workflow_execution_service)`: per-state mode via `read_contract_settings` + `resolve_state_modes` (`settings.py:43`, `policy.py:276`), default WARN; `check_input(state, context, execution_state_id, iteration_key)` and `check_output(state, parsed, execution_state_id, iteration_key)` record findings through `add_finding` and raise `ContractViolationError` only in STRICT. Provenance for input findings: `link_workflow_contracts(config, resolver=None)` computed once (lazy, `threading.Lock`), looked up by (field, consumer_state_id); on miss or analysis failure store `{"available": false}`. Every internal error (checker, provenance, insert) is logged and skipped in all modes; only the deliberate STRICT raise escapes. Log the link report duration.

Test-first: yes - WARN records and returns; STRICT raises `ContractViolationError`; a patched insert error in STRICT does not raise; a patched linker failure stores "none available"; provenance works with the linker flag off and makes no service call; `finding_identity` is equal for two calls with the same packet and differs by item number, outer number and previous state id.

### Task 7: BaseNode integration and per-type input context
- `base_node.py:_run_success_path` (:294): after the `on_node_start` loop and before `execute` (:313) call the input check; after `post_process_output` (:314), if not `_is_execution_aborted()`, parse via the same path as `_collect_new_values` (:621, `parse_from_string_representation`) and call the output check before `finish_state` (:323). Both pass `finding_identity(state_schema)`. Skipped entirely when flag is off. Not in `before_execution`.
- New template method `BaseNode._readable_input_context(state_schema)` (default: `get_context_store_from_state_schema`, plus the item `TASK_KEY` dict when `FIRST_STATE_IN_ITERATION`). Overrides: `agent_node.py` (item overlay only when `workflow_state.resolve_dynamic_values_in_prompt`, mirrors :141-145), `tool_node.py` (ignore `input_key`, overlay item, mirrors :481-492), `transform_node.py` (no item overlay, mirrors `_extract_source_data` :221). Input check only when `read_input_contract_fields(workflow_state.input_schema)` is not None; output check only for SCHEMA form. Transform `TransformationError` from `_validate_output` (:195) is untouched.

Test-first: yes - entry node missing field gives a finding; first iteration node: tool and placeholder agent see item fields, `input_key` does not change the result, transform reports the item field missing; STRICT input failure never calls `execute`; STRICT output failure never calls `finish_state(SUCCEEDED)` and records FAILED once with `on_node_fail` once; an aborted execution with failing STRICT output stays ABORTED; flag off makes no checker calls; the checker receives the identity of the incoming packet.

### Task 8: Runtime fields on execution GET and list
- `WorkflowExecutionResponse` (:304): add `findings: list[FindingResponse] | None = None`, `findings_total: int | None = None`, `dropped_count: int | None = None`, and a `@model_serializer(mode="wrap")` that removes any of the three whose value is `None` from the serialized dict. Nullable defaults alone do not omit keys; this serializer is the omission mechanism for every shape.
- One builder `WorkflowService.build_execution_response(execution, tokens_usage=None, with_findings=False)` replaces both construction sites: `workflow_executions.py:236` (GET, `with_findings=True`) and `workflow_service.py:640` (list, counts only, no findings query per row). When `runtime_checks_enabled()` is False it drops `findings_total` from the dumped row (the column always exists, default 0) and leaves all three fields `None`; when True it sets `findings_total`, `dropped_count` (saved-row count query, one grouped query for the list page), and on GET `findings`. `config_hash` is never copied. No new endpoint; the export (`workflow_executions.py:851`) is unchanged.

Test-first: yes - GET with the flag on returns `findings` (all record fields and provenance), `findings_total` and `dropped_count`; GET with the flag off, serialized through the router, has none of the three keys; list with the flag on returns `findings_total` and `dropped_count` per item and no `findings`; list with the flag off has none of the three keys (one test per shape); `config_hash` is absent from GET, list and export.

### Task 9: Graph-level retry and resume tests
- Integration tests through a compiled graph with the real retry policy (`workflow.py:451-453, 682-700`), no stubbed retry: STRICT failure runs `execute` exactly once for an agent node, an external-write tool node and a sub-workflow node; a transient execution error is still retried and its output check is skipped; a WARN node whose first attempt records a finding and then raises a transient error, and whose retry records the same finding, leaves one finding row and `findings_total` 1 even though the two attempts have different `execution_state_id`s; the same WARN failure on two different iteration items (two `Send` packets of an `iter_key` state) leaves two rows and `findings_total` 2; resume after a workflow edit keeps `config_hash` and computes provenance from the current saved config. No production code beyond fixes these expose.

Test-first: yes - each case above fails before Tasks 2, 4 and 7 are in place.

---

**Negative-constraint pass:** negative-constraints honored: no check in `before_execution` (Task 7); no retry-policy change (Task 2 uses the existing marker); no hash in any API response (Tasks 4, 8); runtime fields not serialized when the flag is off, in GET or list (Task 8); no read-modify-write of the total and no separate dropped counter (Task 4); retry duplicates do not raise the total (Tasks 4, 9); extra keys, EXAMPLE/LIST/INVALID/absent contracts never reported (Task 3); no service call in provenance (Task 6); no second config history (Task 5); contract code does not import `validation` (Task 3); crashes never fail a node in any mode (Task 6); output repair loop and 16514 not planned.
