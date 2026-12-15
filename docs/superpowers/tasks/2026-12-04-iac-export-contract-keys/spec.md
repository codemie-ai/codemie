# EPMCDME-18179: IaC export carries workflow contract keys

## Problem

The workflow IaC export copies fixed key lists only. The three workflow-level contract keys (`save_validation`, `runtime_validation`, `require_input_contracts`) and the three state-level ones (`input_schema`, `save_validation`, `runtime_validation`) are on neither list, so the export drops them silently. Applying the exported document back removes the contracts from the live workflow. The drift-guard test covers the 12 nested models but not the workflow-level definition (`WorkflowDefinition`), so nothing fails when the format gains a workflow-level key the exporter does not carry. See `technical-analysis.md` section 2 (Purposes A, B, D, E).

## Approach

Keep the fixed lists (no pass-through) and add the keys:

- Workflow level: add the three keys to the workflow-level list `ENGINE_SWITCHES` (`src/codemie/service/iac_export/workflow_converter.py:131`). `to_definition` (line 321) copies them from the stored `yaml_config` and `render` (line 345) restores them, so the round trip stays symmetric.
- State level: add the three keys to `ENVELOPE_FIELDS["state"]` (lines 85-100). `_pick` then exports them, and `render` needs no change (analysis section "Consumers of Changed Contracts").
- Values are exported as the author wrote them in the stored `yaml_config`, with no coercion or validation.
- Regenerate `tests/codemie/service/iac_export/envelope/envelope_schema.json` with `regenerate_envelope_schema.py` from a `codemie-cdk` checkout whose pyproject pins `codemie-sdk-python` 0.1.728 or later, the release that carries the contract keys (EPMCDME-16510, codemie-sdk PR #107). That release also adds `effort`, `override_task` and seven engine switches, which are listed in `NOT_EXPORTED_FIELDS` (next bullet). The list change and the snapshot change land in the same commit, because the exact-set state test couples them.
- `workflow_converter.py` gets one named mapping, `NOT_EXPORTED_FIELDS`, of fields the document format declares that the exporter deliberately does not carry yet: assistant: `effort`; next: `override_task`; workflow: `max_concurrency`, `recursion_limit`, `verbose`, `type`, `max_nesting_level`, `pool_config`, `retry_policy`. Each entry has a comment naming the SDK release that added it. Both drift tests compare the declared properties with the carried keys plus this mapping.
- Close the drift-guard gap with a workflow-level check: the keys the exporter carries at workflow level (the header keys built at `exporters/workflow.py:231-241`, the `ENGINE_SWITCHES` entries and the four section keys) plus `NOT_EXPORTED_FIELDS["workflow"]` must equal the `WorkflowDefinition` properties in the snapshot. To make that set importable by the test, the header keys get one named source in `workflow_converter.py`. The failure message names each missing or extra key.

## Acceptance criteria

- AC-1. A workflow declaring `save_validation`, `runtime_validation` and `require_input_contracts` at workflow level, and `input_schema`, `save_validation` and `runtime_validation` on a state, exports a document in which all six keys are present with unchanged values. A test with such a fixture covers it.
- AC-2. A document exported from such a workflow and applied back through the IaC CLI leaves the live contract keys as before. This cannot be checked inside this repository (the CLI is external). Here it is covered by `render(export) == stored yaml_config` for a contract-bearing fixture, and by the same fixture's exported document passing `assert_conforms` against the regenerated snapshot; the CLI-side check (export, apply with a CDK pinning codemie-sdk-python 0.1.728 or later, compare the six keys) is a named step in the MR description.
- AC-3. A workflow declaring none of the six keys exports byte-identical output to today. `workflow_golden.json` is unchanged and its golden test passes. Keys in `NOT_EXPORTED_FIELDS` are still not exported.
- AC-4. If `WorkflowDefinition` in the snapshot declares a workflow-level key the exporter does not carry (or the reverse), a test fails and the message names the key. A test proves that dropping a key from the list is detected. A key listed in `NOT_EXPORTED_FIELDS` does not fail the check; a key in neither the carried set nor `NOT_EXPORTED_FIELDS` does, and the message names it.
- AC-5. The committed snapshot is regenerated from a codemie-cdk checkout whose pyproject pins codemie-sdk-python 0.1.728 or later. `_generated_from` holds that checkout's commit and does not start with `unknown`. The MR names the codemie-cdk commit or tag and the codemie-sdk-python version.

## Non-goals

- No changes to `codemie-cdk`, `codemie-sdk` or the IaC CLI.
- No pass-through of unknown keys. The fixed lists stay.
- No UI changes and no documentation changes.
- Redaction scope: state `input_schema` is checked by a JSON-Schema-aware key-name scanner (`_refuse_schema_secret` in `exporters/workflow.py`) that judges declarations separately from the literal values they hold. State `output_schema` keeps its legacy export and gets only the final credential scan in `document.py:123`. No other redaction logic is added.
- No type validation or coercion of contract values on export.
- The existing per-model drift check changes only to add `NOT_EXPORTED_FIELDS` to its expected set.

## Decisions

- Add the keys to the existing fixed lists over a pass-through of unknown keys: the models forbid unknown fields and a fixed list cannot leak a new secret-bearing field. — user (ticket D1)
- Land with or after the pinned `codemie-cdk` release over regenerating the snapshot by hand: the snapshot must come from the CDK that carries the keys. — user (ticket D2)
- Add workflow-level contract keys to `ENGINE_SWITCHES` over a new list: the tuple already has the copy and restore logic, and the analysis found no other users.
- Export values exactly as stored over coercing them: the ticket requires "value unchanged", and the stored `yaml_config` is the source `load()` already reads.
- Keep null-dropping for the new keys over a keep-null exception: it follows the existing convention (`_pick`, the `ENGINE_SWITCHES` copy). An explicit `null` contract key is not carried, which is the same as absent at runtime. The format agrees: all six keys default to null in codemie-sdk-python 0.1.728 and `to_yaml_config` does not render nulls.
- Add a workflow-level check with its own key-naming message over extending `WORKFLOW_MODELS`: `WorkflowDefinition` has no `ENVELOPE_FIELDS` entry, and AC-4 requires the failure to name the key.
- Give the header keys one named source in `workflow_converter.py` over duplicating them in the test, so the test and the exporter cannot drift apart.
- List the format's other new fields as not exported over carrying them: carrying them is outside the ticket and would change the export of workflows that store them, against AC-3.

## Open risks

- The snapshot regeneration needs codemie-cdk with codemie-sdk-python 0.1.728 or later installed. CDK main and its latest tag cdk-python-v0.1.1 pin 0.1.721; the 0.1.728 pin is on the unmerged EPMCDME-16510 branch. The task is blocked until that branch is released.
- Regeneration also adds `effort`, `override_task` and seven engine switches (listed in `NOT_EXPORTED_FIELDS`); any further difference in the diff is either added to the lists with a fixture or to `NOT_EXPORTED_FIELDS` with a reason, in the same commit, and every exporter's conformance test runs against the new snapshot.
- CLI apply replaces the stored configuration with `WorkflowDefinition.to_yaml_config` (codemie-cdk `plan_apply/kinds.py:_workflow_body`), which renders all six keys when set; a CLI on codemie-sdk-python 0.1.721 rejects the document.
- The committed snapshot has no recorded origin today, so AC-5 provenance relies on the new `_generated_from` value.
- `input_schema` is free-form JSON text. State `input_schema` goes through the JSON-Schema-aware key-name scanner, and the final credential scan still runs; `output_schema` keeps its legacy export and is covered by the final scan alone. A value that is not JSON text is left to the final scan alone; JSON text with a repeated object key is refused, because the scan would judge only the last value of the key.
