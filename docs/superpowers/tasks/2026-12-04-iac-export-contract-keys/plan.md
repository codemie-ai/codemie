# IaC export contract keys Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task.

**Goal:** The workflow IaC export carries the six contract keys, and a drift test covers the workflow-level definition.

**Architecture:** Keep the fixed key lists. Add three keys to `ENGINE_SWITCHES` and three to `ENVELOPE_FIELDS["state"]`. Name the header and section keys once. Add `NOT_EXPORTED_FIELDS` for format fields deliberately not carried. Regenerate the committed snapshot.

**Tech Stack:** Python, pytest, `src/codemie/service/iac_export/`.

**Spec:** `docs/superpowers/tasks/2026-12-04-iac-export-contract-keys/spec.md`

## Global Constraints

- Fixed lists stay; no pass-through of unknown keys; no coercion or validation of contract values; nulls are dropped.
- Redaction scope: state `input_schema` goes through the JSON-Schema-aware key-name scanner; state `output_schema` keeps its legacy export (final credential scan only); no other redaction logic; no changes to codemie-cdk, codemie-sdk, UI or docs.
- `workflow_golden.json` stays unchanged (AC-3).
- Commit per task using the repository's existing convention (`EPMCDME-18179: ...`). Tasks 2, 3 and 4 land in ONE commit, because the exact-set state test couples the lists to the snapshot.
- MR description (handoff, not a task): name the codemie-cdk commit or tag and the codemie-sdk-python version (AC-5), and add the manual CLI step: export, apply with a CDK pinning codemie-sdk-python 0.1.728 or later, compare the six keys (AC-2).

## Review Focus

- Explicit `null` contract key at workflow or state level: not carried (Task 4 test).
- Token-shaped `input_schema`: export aborts with `ExportError` (Task 5).
- Workflow with none of the six keys: output byte-identical (Task 4, golden).

---

### Task 1: Name the workflow-level key groups

**Files:** Modify `src/codemie/service/iac_export/workflow_converter.py:130-136,319-352`; modify `src/codemie/service/iac_export/exporters/workflow.py:231-241`.

**Interfaces:** Produces `WORKFLOW_HEADER_KEYS = ("name", "description", "mode", "shared", "icon_url")`, `WORKFLOW_SECTIONS = ("assistants", "tools", "custom_nodes", "states")`, and `NOT_EXPORTED_FIELDS: dict[str, frozenset[str]]` with keys `assistant`: `effort`; `next`: `override_task`; `workflow`: `max_concurrency`, `recursion_limit`, `verbose`, `type`, `max_nesting_level`, `pool_config`, `retry_policy`. Each entry gets a comment naming the SDK release that added it (0.1.728).

Test-first: no — pure refactor; the existing golden and converter tests must still pass.

- [ ] Define the three constants beside `ENGINE_SWITCHES`. Use `WORKFLOW_HEADER_KEYS` in `_build_spec` (header dict keys), and `WORKFLOW_SECTIONS` in `to_definition` and `render`.
- [ ] Change the comment above `ENGINE_SWITCHES` (line 130) to say it holds engine switches and contract keys.
- [ ] Run `tests/codemie/service/iac_export` and confirm it passes.

### Task 2: Regenerate the envelope snapshot (GATED)

**Files:** Modify `tests/codemie/service/iac_export/envelope/envelope_schema.json` via `regenerate_envelope_schema.py`.

Test-first: no — generated artifact; Task 3 tests verify it.

**Precondition:** a codemie-cdk git checkout whose pyproject pins `codemie-sdk-python` 0.1.728 or later (the unmerged EPMCDME-16510 branch or its release; CDK main and tag cdk-python-v0.1.1 pin 0.1.721), with `codemie_iac` installed from it. If this does not hold, STOP and report the task as blocked. Do not hand-edit the snapshot.

- [ ] Notes: the regenerated snapshot also adds `PromptVariableSpec.is_sensitive` (assistant kind) and the `$defs` `WorkflowPoolConfig` and `WorkflowEngineRetryPolicy`. The backend deliberately does not emit `is_sensitive` (`exporters/assistant.py:241`) and no exact-set test reads a non-workflow kind, so these need no exporter change and no `NOT_EXPORTED_FIELDS` entry; only the goldens' `assert_conforms` must pass. Locally, `/Users/Oleksandr_Cherevach/work/codemie-dev/codemie-cdk` is on `feat/sdk-typed-contract-results-dry-run-round-trip` @ c11f2c8, which pins codemie-sdk-python 0.1.728, but it has no venv with `codemie_iac` yet.
- [ ] Run the script per its docstring. Confirm `_generated_from` is a commit and does not start with `unknown`.
- [ ] Review the diff. The expected additions are the six contract keys, `effort`, `override_task` and the seven workflow switches. Confirm the three state-level contract keys default to null. Any other new property is added to `NOT_EXPORTED_FIELDS` with a reason, or carried with a fixture, in the same commit.

### Task 3: Drift tests

**Files:** Modify `tests/codemie/service/iac_export/envelope/test_envelope_conformance.py:112-115`.

**Interfaces:** Consumes Task 1 constants. Produces `_drift(declared: set[str], carried: set[str], not_exported: set[str]) -> list[str]`, which returns messages naming each missing or extra key.

Test-first: yes — after Task 2, the workflow-level check fails naming the three workflow-level contract keys and the state check fails naming the three state-level ones.

- [ ] Per-model test: `declared == set(ENVELOPE_FIELDS[model]) | NOT_EXPORTED_FIELDS.get(model, frozenset())`, failing with the key names.
- [ ] `test_workflow_definition_keys_match_the_envelope_schema`: `WORKFLOW_HEADER_KEYS | ENGINE_SWITCHES | WORKFLOW_SECTIONS | NOT_EXPORTED_FIELDS["workflow"]` against `SCHEMA["specs"]["workflow"]["$defs"]["WorkflowDefinition"]["properties"]`, using `_drift`.
- [ ] `_drift` tests: dropping a carried key is reported by name; a key only in `NOT_EXPORTED_FIELDS` is not reported; a key in neither is reported by name.

### Task 4: Carry the contract keys

**Files:** Modify `workflow_converter.py:85-100,131-136`; test `tests/codemie/service/iac_export/exporters/test_workflow.py`.

Test-first: yes — a contract-bearing fixture's export lacks the six keys.

- [ ] Append `save_validation`, `runtime_validation`, `require_input_contracts` to `ENGINE_SWITCHES` (that order, after the four existing).
- [ ] Add `input_schema`, `save_validation`, `runtime_validation` to `ENVELOPE_FIELDS["state"]`.
- [ ] Add `CONTRACT_YAML` to `test_workflow.py`, built with `yaml.safe_dump(..., sort_keys=False)` like `PLAIN_YAML`: the three workflow-level keys FIRST, in `ENGINE_SWITCHES` order (the round-trip test compares text), then `assistants` and `states`, with the three state keys on a state. Value shapes follow `src/codemie/workflows/execution_config_schema.yaml:91-99,274-277`.
- [ ] Tests on `CONTRACT_YAML`: all six keys are present with unchanged values; the document passes `assert_conforms`; `render(definition, ids) == CONTRACT_YAML`.
- [ ] Null test: explicit null for each of the six keys is absent from the export.
- [ ] Not-exported test: a stored yaml_config with `max_concurrency` and `recursion_limit` at workflow level, `effort` on an assistant and `override_task` on a state's next exports none of the four, and the rest of the document is unchanged.
- [ ] Run Tasks 1-4 tests plus `tests/codemie/rest_api/routers/test_export_*`; all pass and `workflow_golden.json` is unchanged.

### Task 5: Credential-shaped `input_schema` aborts the export

**Files:** Test `tests/codemie/service/iac_export/exporters/test_workflow.py`.

Test-first: yes — pins existing behaviour at `document.py:135-137`; no src change.

- [ ] A state `input_schema` containing a token-shaped string makes `to_canonical_bytes(_export(...))` raise `ExportError`.
- [ ] A clean `input_schema` exports unchanged.

## Negative-constraint pass

- No pass-through: Task 4 extends the fixed lists only.
- No other redaction: state `input_schema` goes through the JSON-Schema-aware key-name scanner; state `output_schema` keeps its legacy export and the final credential scan; no other redaction logic is added.
- No coercion: Task 4 asserts values are unchanged.
- Other new format fields are not exported: Tasks 1 and 3 put them in `NOT_EXPORTED_FIELDS`; Task 4 tests they stay out.
- No changes to cdk or sdk: Task 2 only runs the script from a checkout.
