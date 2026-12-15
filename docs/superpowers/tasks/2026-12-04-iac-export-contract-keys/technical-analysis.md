# Technical Research

**Task**: iac export workflow contract keys
**Generated**: 2026-12-04
**Research path**: codegraph

---

## 1. Original Context

Ticket EPMCDME-18179, "IaC Export Carries Workflow Contract Keys (codemie)", Sub-task, blocked by EPMCDME-16510.

Context:
- The platform's IaC export builds a workflow document from the stored workflow and copies only a fixed list of keys. None of the contract keys is on that list: save_validation, runtime_validation and require_input_contracts at workflow level, and input_schema, save_validation and runtime_validation at state level. The export drops all of them, although the backend accepts and uses them.
- User-visible consequence: `codemie-iac export workflow` (the Python IaC CLI) writes a document without the workflow's contracts. Applying that document back replaces the stored configuration, so the contracts are removed from the live workflow. `codemie-iac plan` shows this only as a configuration difference.
- The fixed lists stay. The document models forbid unknown fields, export restructures the configuration (assistant ids to names, secret redaction), and a fixed list cannot leak a new secret-bearing field. The fix adds the keys; it does not pass everything through.
- The drift guard has a gap. A test compares each state-level list with a committed snapshot of the IaC document format, but the workflow-level list is not compared. A new workflow-level key in the format is dropped with no failing test.
- The document format gains the four contract keys only through the codemie-sdk change (PR #107) and the release that EPMCDME-16510 pins in codemie-cdk. A CLI still on the old SDK rejects a document that carries the keys.

Story: As a platform engineer managing workflows as code, I want the IaC export to carry a workflow's contract keys, so that exporting a workflow and applying it back keeps its contracts instead of silently removing them.

Scope: codemie (backend) only: the IaC export of workflows, its drift-guard test and the committed snapshot.

Acceptance Criteria:
- AC-1. Workflow declaring save_validation, runtime_validation, require_input_contracts at workflow level and input_schema, save_validation, runtime_validation on a state, exported to an IaC document -> every key present with value unchanged.
- AC-2. Document exported from such a workflow, loaded in the IaC CLI and applied back -> live workflow's contract keys same as before export.
- AC-3. Workflow declaring none of these keys, exported -> document exactly as today (negative).
- AC-4. Workflow-level key that the IaC document format declares but the exporter does not carry -> a test fails and names the key; the check covers the workflow-level definition as it does the state level.
- AC-5. Committed snapshot of the IaC document format, when regenerated, comes from a codemie-cdk release that carries the four contract keys.

Out of scope: codemie-cdk changes (EPMCDME-16510), codemie-sdk changes (PR #107), UI, documentation, passing unknown keys through.
Decisions: D1 fixed key lists stay, contract keys are added. D2 this child lands after/with the codemie-cdk release pinned by EPMCDME-16510 (snapshot regeneration needs that CDK installed).
Constraints: keep fixed-list approach; commits as EPMCDME-####: Description.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: the export document carries what the workflow declares (workflow-level keys).
- `src/codemie/service/iac_export/workflow_converter.py:131` `ENGINE_SWITCHES` — fixed 4-tuple (`enable_summarization_node`, `max_iteration_key_output_limit`, `messages_limit_before_summarization`, `tokens_limit_before_summarization`). The only workflow-level list of stored keys. Consumers: `to_definition` (line 321, copies `stored[k]` when not None) and `render` (line 345, the inverse used by round-trip tests). Nulls dropped; no other filtering.
- `workflow_converter.py:307` `to_definition` — builds the definition: `header` (name, description, mode, shared, icon_url from the model columns, built in `exporters/workflow.py:231`) + ENGINE_SWITCHES + `assistants`, `tools`, `custom_nodes`, `states`. Any other stored top-level key is dropped (test `test_keys_the_envelope_does_not_model_are_dropped`, `test_workflow_converter.py:53`).
- Contract keys at workflow level (`save_validation`, `runtime_validation`, `require_input_contracts`) are not declared fields of the workflow config. They are read from the `yaml_config` text in `src/codemie/workflows/contracts/settings.py:36-55` (`require_input_contracts` counts only when `is True`; invalid or missing mode falls back to default). YAML schema: `src/codemie/workflows/execution_config_schema.yaml:91,95,99`.

Purpose B: the export document carries what a state declares.
- `workflow_converter.py:32` `ENVELOPE_FIELDS["state"]` (lines 85-100) — 14 keys, none of `input_schema`, `save_validation`, `runtime_validation`. `_pick` (line 157) restricts each entry to `exported_fields(model)` (ENVELOPE_FIELDS minus `UNRESOLVED_ID_FIELDS`, line 125; state skips `workflow_id`), dropping None values except `_KEEP_NULL` (`limit_tool_output_tokens`). `_state` (line 281) calls `_pick(state, "state")`, then restructures `next` and `retry_policy`; refuses sub-workflow states.
- Stored form of the state keys: `src/codemie/core/workflow_models/workflow_models.py:409-411` — `input_schema: str | None` (JSON text; non-text coerced to None by validator at 453), `save_validation: Any | None`, `runtime_validation: Any | None`. Stored `yaml_config` is the source `load()` reads (`workflow_converter.py:148`), so values are what the author wrote, not the model-coerced ones.

Purpose C: secret safety of exported keys.
- `src/codemie/service/iac_export/exporters/workflow.py:195` `_redact_secrets` / `_redact_free_form_parts` (184) — checks only custom-node `config` and state `tool_args` for credentials (`_refuse_if_secret`); tool/MCP redaction separately. `state.input_schema` (JSON text) and the contract modes are not inspected by any redaction path today.
- Final guard: `document.py:123` `to_canonical_bytes` scans all strings for literal credential shapes (token shape, URL userinfo) and raises `ExportError`. `ExportDocument(... verbatim={"workflow"})` (exporters/workflow.py:267) serialises `spec.workflow` as stored, no null stripping or sorting.

Purpose D: the committed snapshot of the IaC document format.
- `tests/codemie/service/iac_export/envelope/envelope_schema.json` — `WorkflowDefinition` at line 2933 (`additionalProperties: false`): properties are assistants, custom_nodes, description, enable_summarization_node, icon_url, max_iteration_key_output_limit, messages_limit_before_summarization, mode, name, shared, states, tokens_limit_before_summarization, tools. None of the contract keys (grep of the directory for the four key names and for `_generated_from` returned no match, so the snapshot predates the SDK change and records no source commit).
- `tests/codemie/service/iac_export/envelope/regenerate_envelope_schema.py` — manual script (not part of the test run); needs `codemie_iac` installed from a `codemie-cdk` checkout; writes the file with `_generated_from` = git HEAD of the installed package (`_source_commit`, line 52; "unknown (...)" if not a git checkout).
- `tests/codemie/service/iac_export/envelope/conformance.py` — `SCHEMA`, `assert_conforms`, `schema_errors` (validate documents against the snapshot without importing codemie_iac).

Purpose E: drift guard.
- `envelope/test_envelope_conformance.py:112-115` `test_workflow_field_tables_match_the_envelope_schema`, parametrised over `WORKFLOW_MODELS` (lines 34-47): 12 models (assistant ... retry_policy, including `state` -> `WorkflowState`). It asserts `declared == set(ENVELOPE_FIELDS[model])`. There is no entry for `WorkflowDefinition`: the workflow-level list (ENGINE_SWITCHES plus header keys) is compared with nothing. Note the state-level check compares against `ENVELOPE_FIELDS` (full), not `exported_fields` (which drops `workflow_id`), and `UNRESOLVED_ID_FIELDS` is checked as a subset in `test_workflow_converter.py:149-151`.
- Failure message names the model, not the key (`f"{model}: workflow_converter.ENVELOPE_FIELDS drifted"`); AC-4 asks that the key be named.

Other touched code
- `tests/codemie/service/iac_export/exporters/test_workflow.py` — golden test (`workflow_golden.json`, line 92), `test_workflow_fields_the_envelope_models_are_exported_and_the_rest_are_not` (112), `test_render_of_export_equals_stored_yaml_config` (106, round trip via `render`), fixture with `enable_summarization_node: False` (line 37).
- `tests/codemie/service/iac_export/test_workflow_converter.py` — unit tests of `to_definition`, `render`, field tables.
- `tests/codemie/rest_api/routers/test_export_roundtrip.py`, `test_export_router.py`, `test_export_invariants.py` — router-level export tests that depend on `ExportDocument` / `WorkflowSpec`.
- `src/codemie/service/iac_export/workflow_references.py` — uses `workflow_converter` (id extraction); unaffected by new keys (extract_* read assistants only).

### Decisions Already in the Code
- Fixed field lists, not pass-through: `workflow_converter.py:30-31` comment ("A test compares these tables with the committed envelope schema, so a drift in the envelope fails loudly"); reason: models forbid unknown fields. Matches task D1.
- Null-dropping in `_pick` (`:160`) and `ENGINE_SWITCHES` copy (`:321`): `None` is omitted; `_KEEP_NULL` only for `limit_tool_output_tokens`. For state keys typed `Any` (`save_validation`, `runtime_validation`) the stored value is whatever the author wrote; nothing checks its type on export.
- Convention for a new workflow-level key: a name in `ENGINE_SWITCHES` (copied by `to_definition`, restored by `render`). Convention for a new state key: a name in `ENVELOPE_FIELDS["state"]`, which the schema test then requires to equal the snapshot's `WorkflowState` properties exactly. Because that test compares sets exactly, adding the state keys to the list without the regenerated snapshot fails today's test (and the reverse).
- Snapshot is regenerated manually and reviewed by diff (docstring of `regenerate_envelope_schema.py`); source repo must be the current `codemie-cdk`, not the legacy `codemie-sdk-cdk` clone.
- Data direction: workflow-level contract keys are read from `yaml_config` text via `contracts/settings.py`, not from model columns; export also reads `yaml_config` (`load`), same direction. No transformation needed.

### Task Statements Checked Against the Code
- "copies only a fixed list of keys; none of the contract keys is on that list": holds (`ENGINE_SWITCHES` 131-136; `ENVELOPE_FIELDS["state"]` 85-100).
- "the backend accepts and uses them": holds (`workflows/contracts/settings.py`, `policy.py`, `linker.py`, `runtime_contracts.py`, `execution_config_schema.yaml`, `WorkflowState` fields 409-411).
- "A test compares each state-level list with a committed snapshot but the workflow-level list is not compared": holds, with a precision: all 12 nested models are compared; `WorkflowDefinition` has no entry in `WORKFLOW_MODELS` and no list named for it (`ENVELOPE_FIELDS` has no "workflow" key; the workflow-level list is the separate tuple `ENGINE_SWITCHES` plus the header dict built in `exporters/workflow.py:231-241`).
- "A fixed list cannot leak a new secret-bearing field": keeps `_redact_secrets` / `to_canonical_bytes` in place; those scan free-form parts only for `tool_args`, `config`, and any string via the final canonical guard. `input_schema` text is covered only by the final guard.
- "Applying that document back replaces the stored configuration": unverified (codemie-iac CLI is outside this repository; settled by the CLI's apply code or a recorded apply run).
- "The document format gains the four keys only through codemie-sdk PR #107 and the CDK release pinned by EPMCDME-16510": unverified (outside this repo; the committed snapshot has no such keys, consistent with it predating the change). Installed `codemie_iac` version not checked; nothing in the repo (pyproject, Makefile, docs) references codemie-cdk as a dependency.
- AC-5 "snapshot comes from a codemie-cdk release that carries the four keys": snapshot has no recorded source (`_generated_from` absent in the committed file), so provenance cannot be read from the repo today.

### Consumers of Changed Contracts
Shared things the task changes: `ENGINE_SWITCHES`, `ENVELOPE_FIELDS["state"]`, `envelope_schema.json`, `WorkflowSpec.workflow` content.
- `ENGINE_SWITCHES`: `workflow_converter.py:321` (`to_definition`), `:345` (`render`). No other users in src or tests (searched `ENGINE_SWITCHES` across `*.py`).
- `ENVELOPE_FIELDS`: `exported_fields` (`:143`) -> `_pick`; `test_envelope_conformance.py:27,115`; `test_workflow_converter.py:20,150-151`.
- `envelope_schema.json`: `envelope/conformance.py` (`SCHEMA`) -> `assert_conforms` called by every exporter test (workflow, assistant, skill, integration, category, datasource) and `test_golden_documents_parse_in_the_envelope` for all 5 `*_golden.json`. Non-workflow specs in the same snapshot are also regenerated by the script (diff may touch other kinds).
- `workflow_golden.json` (`exporters/test_workflow.py:92`) — has no contract keys; AC-3 means it must stay byte-identical for workflows without them.
- `render` (round trip test at `test_workflow.py:106`) restores `ENGINE_SWITCHES` only; the state sections are emitted as-is from the definition, so state keys survive render without a change.
- Router layer `rest_api/routers/test_export_*` consumes the document via `ExportDocument`; none inspects workflow keys beyond the golden.

### Architecture and Layers Affected
Service layer export package `src/codemie/service/iac_export/` (workflow_converter -> exporters/workflow -> document). Test layer `tests/codemie/service/iac_export/` including the envelope snapshot. No router, repository, DB or model layers involved.

### Integration Points
- External format owner: `codemie_iac` envelope (codemie-cdk repo; SDK `codemie_sdk.builders.workflow.definition`), mirrored via `envelope_schema.json` only (no import).
- Stored workflow YAML (`WorkflowConfig.yaml_config`), read via `WorkflowService.get_workflow`.

### Patterns and Conventions
- Tuples/lists of key names, `_pick` for dict projection; Apache license header on files; commits `EPMCDME-####: Description`.
- Tests: pytest, golden JSON files, `assert_conforms` on every built document.

---

## 3. Documentation Findings

### Guides and Architecture Docs
No guide on IaC export under `.ai-run/guides/` (glob `*iac*` empty). Related past task docs: `docs/superpowers/tasks/2026-10-14-epmcdme-15313-export-api/` (story and spec for the export API, and the "Deliberately non-exportable" list the exporter docstring cites).

### Architectural Decisions
Module docstring `workflow_converter.py:15-21` and `exporters/workflow.py:15-22` (envelope models forbid unknown fields; only declared fields exported). `regenerate_envelope_schema.py` docstring (EPMCDME-15309) on regeneration source.

### Derived Conventions
See "Decisions Already in the Code".

---

## 4. Testing Landscape

### Existing Coverage
- `envelope/test_envelope_conformance.py` — goldens parse, schema strictness, per-model field tables (not workflow-level).
- `exporters/test_workflow.py` — golden, round trip, secrets/redaction, access, 404.
- `test_workflow_converter.py` — `to_definition`, `render`, tables.
- `rest_api/routers/test_export_{roundtrip,router,invariants}.py`.

### Testing Framework and Patterns
pytest 8.4 (pycache `pytest-8.4.2`), golden JSON files, mocked `workflow_service`, `MODULE` patch-path constant in `test_workflow.py:32`. Tests are run only on request (AGENTS.md).

### Coverage Gaps
- No test or fixture with any of the six contract keys in the export path (`grep` of `tests/codemie/service/iac_export` for the key names: 0 hits).
- No drift check for `WorkflowDefinition`.

---

## 5. Configuration and Environment

### Environment Variables
None found for this area.

### Configuration Files
`tests/codemie/service/iac_export/envelope/envelope_schema.json` (the committed snapshot); `src/codemie/workflows/execution_config_schema.yaml` (backend's own YAML schema, lines 91-99 workflow level, 274-277 state level; the state `input_schema` entry was not read).

### Feature Flags and Deployment Concerns
No flags. Regeneration needs a Python env with `codemie_iac` from a codemie-cdk checkout/release (D2); not a dependency of this repo (no reference in pyproject/Makefile).

---

## 6. Risk Indicators

- Existing mechanism kept in place: the fixed lists (`ENGINE_SWITCHES`, `ENVELOPE_FIELDS["state"]`) per D1; consumers listed in Consumers of Changed Contracts.
- Exact-set schema test couples the state list to the snapshot: the state-key addition and the snapshot regeneration must land together or `test_workflow_field_tables_match_the_envelope_schema[state]` fails.
- Snapshot currently has no recorded origin (`_generated_from` not found), so AC-5 provenance is not checkable from the repo as it stands; installed `codemie_iac` version in the dev env not examined.
- `WorkflowDefinition` workflow-level set mixes `header` keys, `ENGINE_SWITCHES` and the four section keys; the model has no "workflow" entry in `ENVELOPE_FIELDS`, so the workflow-level comparison has no existing table to hang on (`exporters/workflow.py:231-241` header dict is built separately).
- Contract keys at workflow level are not model fields; value types are unvalidated on export (`Any` for modes; `require_input_contracts` runtime reads only literal `True`). `None` values are dropped, so an explicit null `save_validation` is not carried.
- Secret surface: `state.input_schema` is free-form JSON text with no export redaction check beyond the final `to_canonical_bytes` credential scan.
- Speculative: regenerating the snapshot may also change non-workflow kinds in `envelope_schema.json`, which touches every exporter's conformance check.
- Speculative: AC-2 cannot be verified inside this repo (CLI apply is outside it).
- No IaC export guide exists in `.ai-run/guides/`.

---

## 7. Summary for Complexity Assessment

The change sits in one package, `src/codemie/service/iac_export/` (the converter lists in `workflow_converter.py`), plus its test directory and the committed `envelope_schema.json`. Two fixed lists hold the keys: the workflow-level `ENGINE_SWITCHES` tuple and `ENVELOPE_FIELDS["state"]`. Their only consumers are `to_definition`, `render`, `_pick` and two schema/table tests, so the production surface is small. The golden and router tests consume the output but have no contract keys today.

The drift guard covers 12 nested models and has no entry for the workflow-level definition (`WorkflowDefinition`), whose properties are spread across a header dict, `ENGINE_SWITCHES` and the four section keys. The state-level check is an exact-set comparison with the snapshot, so a list change and a snapshot regeneration depend on each other. The snapshot is regenerated by a manual script that needs `codemie_iac` from a codemie-cdk release (EPMCDME-16510); the committed file carries no record of its source.

Test coverage of the export path is good (golden, round trip, redaction, router), with no case for the contract keys. Main risks: dependence on an external release for the snapshot, unvalidated value types and null handling for these keys, no redaction check on `input_schema` text beyond the final credential scan, and CLI behaviour (AC-2) that cannot be observed from this repository.

---

## 8. External References

None named by the task as a readable path. Referenced but not in this repository and not opened: codemie-sdk PR #107, EPMCDME-16510 (codemie-cdk release pin), `codemie_iac` envelope / `codemie-iac` CLI. What the task needs from them is the four contract keys' presence in `WorkflowDefinition` and `WorkflowState` of the regenerated snapshot; not confirmable here.
