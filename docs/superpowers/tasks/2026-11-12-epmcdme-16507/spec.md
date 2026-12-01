# EPMCDME-16507 Runtime Contract Checks, Retry and Findings

Requirements: `ticket.md` (ACs, D12, D13 settled by the user). Size L. Builds on the save-time linker (16504).

## Goal

While a workflow runs, check each node's actual input and output against its declared contracts, record findings in queryable storage, never retry a contract failure, and let a missing-input finding point to its save-time cause. All gated by a new runtime-checks flag.

## Behavior

1. **Flag.** `WORKFLOW_CONTRACT_RUNTIME_CHECKS_ENABLED` (bool, default false) in `config.py`, `.env.example` (true), `deploy-templates/values.yaml` (`"false"`), same three-place rule as `WORKFLOW_CONTRACT_LINKING_ENABLED` (`config.py:1015`). Read in one helper, not in routers or the executor directly. Independent of the linker flag. Flag off: no check, no finding, no hash, no API field, behavior as today.
2. **Check position.** Inside `BaseNode._run_success_path` (`base_node.py:294`), after `start_state` and before `execute` (input check) and between `execute`/`post_process_output` and `finish_state(SUCCEEDED)` (output check). Never in `before_execution`. The output check runs only on an attempt that completed without an execution error, and is skipped when the execution is aborted (`_is_execution_aborted`, `base_node.py:313-319`), so a strict failure never records FAILED over ABORTED.
3. **Input check.** Only for a node with a declared `input_schema` readable by `read_input_contract_fields`. Checks the readable context: missing required field, or top-level type mismatch. Entry node: context formed from initial input. First node of an iteration: item fields laid over the context for tool nodes and for agent nodes with placeholder resolution enabled, not for transform nodes; a tool's `input_key` does not change what the contract describes. The rule for what a node type reads is owned by one `BaseNode` template method returning the readable input context, overridden by agent, tool and transform nodes (mirroring `agent_node.py:141`, `tool_node.py:469-484`, `transform_node.py:232`); the pure presence and type function lives in `workflows/contracts`. No node-type ladder in the base.
4. **Output check.** Only for `ContractForm.SCHEMA` output contracts (`reader.py:90`); example, list (incl. array-root), invalid, absent: no check. Node kinds whose output the class fixes (supervisor, summarize-conversation; `checks_declared_output_contract = False`) are not checked either: save-time already reports their declared output contract as `output_contract_ignored` (ticket AC-25). The checked subject is the same parsed object the node would write to the context (`_collect_new_values`, `base_node.py`), after `post_process_output`. Output that does not parse to an object is one distinct "output not an object" finding (not all fields missing); a parse failure never fails a node. Missing required field or wrong top-level type is a finding. Extra keys are never a finding. For transform nodes, the node's own `output_schema` validation (`transform_node.py:195`, `TransformationError`) stays an execution error, retried as today in every mode; the contract check runs only on what the transform returns. Input and output eligibility are decided separately.
5. **Mode.** Per-state mode from `resolve_state_modes` (`policy.py:276`), default WARN. WARN: record finding, continue, output written unchanged. STRICT: record finding, fail the node before execute (input) or before output write and before SUCCEEDED (output).
6. **No retry on contract failure.** A dedicated contract-failure exception (module chosen at planning, importable by nodes and tests) carries the existing `RETRYABLE is False` marker honored by `custom_retry_on` (`workflow_models.py:353`), so executor and sub-workflow pool paths need no change. A child workflow that fails a contract check is not re-run by its parent: the child executor records the contract failure and `SubWorkflowNode` raises `SubWorkflowContractViolationError` (`RETRYABLE = False`), which also carries through deeper nesting. Execution errors keep today's retry policy. A strict failure records FAILED once via the existing `_handle_execution_exception` path and fires failure callbacks once; execution does not continue from the node. Exactly-once for external-write tools and sub-workflows follows because the output check runs after `execute` once and the exception is not retried.
7. **Finding storage.** New table `workflow_execution_state_findings` (SQLModel, JSONB for provenance), linked by indexed `execution_id` and `execution_state_id`, fields `state_id, check, field, expected, actual, mode, message, provenance`. Separate from `output`. Deleted by `WorkflowExecution._delete_executions_cascade`. Returned on the execution GET response as a `findings` list, present only when the flag is on. Bounds: unique per (execution_state_id, check, field), so a retried attempt overwrites rather than duplicates; iteration items are recoverable via the state row of each item; at most a fixed number of findings per execution, with a count of the dropped rest; `actual` is stored as a type name or truncated string, never the raw value; the insert sits inside the degrade guard (item 10).
8. **Config hash.** New nullable column on `workflow_executions` holding a hash of the effective YAML at execution start, written only with flag on, set once, not updated on resume, not in any API response, list or export. All four execution-creation paths go through `WorkflowService.create_workflow_execution`; resume never calls it, so writing the hash there sets it once. No second history.
9. **Provenance (D12).** On a missing-input finding, run `link_workflow_contracts(config, resolver=None)` on the `WorkflowConfig` the run is executing, take the producer/removed-by result for that field and consumer state, and store it on the finding; if not computable, store an explicit "none available". The report is computed once per executor (lazy, lock-guarded) and looked up per finding. A resumed run executes the current saved workflow (`workflow_executions.py:409`; `_resume_child` for sub-workflows), so provenance on resume uses the current saved config while the stored hash still names the config the execution started with. No service call. Works regardless of the linker flag. Analysis failure degrades, is logged and never fails the node.
10. **Check crash policy.** An internal error in a check (including provenance and finding insert) is logged and skipped in every mode, including STRICT, so a platform bug never fails production runs. Only the deliberate STRICT contract failure raises. This differs deliberately from save-time `linker.py:60`, which blocks in strict on a failed analysis.
11. **Migration.** One Alembic revision (new table plus column), runs in every environment regardless of flag. The branch contains the remote main head and 16503/16504 add no migrations, so there is a single head today.

## Acceptance criteria

The ticket ACs apply verbatim. Verification summary:
- AC1 input finding with all record fields for missing/mistyped field, entry node included.
- AC2 iteration first node: item overlay for tool and agent with placeholders; `input_key` neutral.
- AC3 transform first node in iteration: item field reported missing.
- AC4 input WARN executes with finding; STRICT FAILED before execute, no retry, no continuation.
- AC5 output checked on the parsed object before context write and SUCCEEDED; non-object output gives one distinct finding.
- AC6 output WARN continues unchanged; STRICT FAILED, output not written, never shown SUCCEEDED first.
- AC7 execution errors (incl. transform `output_schema` errors) retry as today; output check skipped on them.
- AC8 STRICT: FAILED once, callbacks once, no retry, for agent, external-write tool, sub-workflow (tested through the compiled graph retry path).
- AC9 no check for absent/ineligible contracts; extra keys not findings.
- AC10 flag off: nothing runs, stored, or returned.
- AC11 runtime flag on, linker flag off: checks and provenance work.
- AC12 findings stored as linked records, separate from output, read via execution API; retries do not duplicate, cap and truncation hold.
- AC13 hash stored with flag on, stable after workflow edit, absent from GET, list and export, absent with flag off.
- AC14 provenance computed from running config, stale-edit safe, no service call.
- AC15 resume after edit: provenance from current saved config, hash unchanged.
- AC16 existing workflows unchanged except warn-level output findings.
- AC17 aborted execution with a failing STRICT output: stays ABORTED, no finding failure.

## Non-goals

- Changes to save-time availability analysis or its rules (16503/16504).
- Execution-view display (16508), SDK typed results (16510), documentation (16509), CLI printing.
- Output repair loop feeding failures back to the model; cycle-aware availability; nested or constraint validation.
- Retry policy changes for execution errors.
- Fixing the full-reset-plus-output-key engine defect (16514).
- A second configuration history; exposing the hash in the API.
- Checking extra context keys or output fields; checking example, list or invalid output contracts.

## Decisions

- Runtime-checks flag is a settings boolean beside the linker flag, off by default over another mechanism — user, D13
- Provenance is recomputed on the running configuration over stored at save time — user, D12
- Config identity is a hash column on the execution record over a second history — user, D12
- Checks run inside the node attempt after `start_state`, not in `before_execution`, so FAILED and callbacks work — user (ticket)
- Output check runs on the parsed object the node would write to context over the raw string — user
- Transform `output_schema` errors stay execution errors (retried) over becoming contract findings — user
- Check crashes are logged and skipped in every mode including STRICT over failing the node in STRICT — user
- A child's contract failure is passed to the parent as a non-retryable `SubWorkflowContractViolationError`, decided from the child executor's caught exception over a findings lookup (which misses capped findings and nested children) — user (MR review, reverses the earlier non-goal)
- Output check is skipped on aborted executions over running it — user
- Resume uses the current saved workflow for provenance over the config the run started with — user
- Hash is written in `WorkflowService.create_workflow_execution` over a writer on resume — user
- Contract failures use the existing `RETRYABLE is False` marker over a new retry-policy rule or in-node retry decision
- Findings go in a new child table keyed by execution and state row over a column on the state row, so they stay queryable and separate from output
- Findings appear as a `findings` list on the existing execution GET response over a new endpoint
- Findings are unique per (state, check, field) with a per-execution cap and truncated `actual` over unbounded per-attempt rows
- Per-node-type input reading is a `BaseNode` template method over an isinstance ladder
- Runtime checks reuse `workflows/contracts` readers and settings; contract code stays a leaf with no import from `validation`

## Assumptions (not verified in code)

- The exact reusable type/presence function from the simulate modules is unpinned; if none fits, a small runtime function applies the same top-level rules over `ContractField`.
- Cost of `link_workflow_contracts` on the largest real workflow is unmeasured; the once-per-executor memo is the mitigation.

## Implementation note (CR-003)

Finding identity is (execution_id, state_id, iteration_key, check, field) with ON CONFLICT DO NOTHING, because retries create new execution_state_ids. `findings_total` is stored on the execution (atomic increment); `dropped_count` is derived (findings_total minus saved rows).
