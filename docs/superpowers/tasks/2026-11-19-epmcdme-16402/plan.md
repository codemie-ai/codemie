# EPMCDME-16402 — Workflow Export Engine Settings + Envelope-Schema Removal Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Carry every authored workflow engine setting through IaC export/round-trip (Part 1), and stop validating export shape against `codemie-cdk`'s vendored, unlocked schema in favour of this repo's own pydantic models (Part 2).

**Architecture:** Part 1 extends the two existing allow-list mechanisms in `workflow_converter.py` (`ENGINE_SWITCHES` for scalars, `ENVELOPE_FIELDS`/`_pick` for composite shapes) — no new mechanism. Part 2 deletes the vendored-schema validation path in `conformance.py`, backfills `extra="forbid"` on the repo's own export `Spec` models, and re-points `conformance.py`'s per-kind shape check at those models while keeping its two schema-independent checks (envelope shape, credential-ref format) and `assert_conforms`'s public signature unchanged, so existing call sites keep working.

**Tech Stack:** Python, pydantic, pytest, PyYAML.

Commit per task using the repository's existing convention.

## Global Constraints

- Sonar cyclomatic-complexity gate: 15, for any new/changed function.
- Out of scope: `codemie-sdk`/`codemie-cdk` changes (EPMCDME-16403/16409/16404 are separate, unblocked tickets — do not wait on or coordinate with them).
- Out of scope: platform-managed fields (`bedrock`, `schema_url`, `meta_config`); export content of any entity kind beyond what Part 2 requires.
- Every committed golden JSON fixture (`*_golden.json`) must stay byte-for-byte unchanged by this change.
- Part 2 must not change any exporter's actual output, and must not touch `datasource`/`integration`/`skill`/`assistant` export *content* — only test-side shape verification and model `extra` strictness.
- Negative constraints — none of these may be satisfied by the forbidden mechanism:
  - "editor layout data (meta states, orphaned states, meta iterator ids)... still left out" (AC5) — satisfied by construction (Task 1 adds no new reader of those keys), confirmed by a negative test, never by an explicit exclusion list that could rot.
  - Vendored schema dependency must be *removed*, not merely bypassed for this one change — Task 5 deletes the file and script, not just stops reading them for the new fields.
  - Datasource sub-type shape checks must not quietly disappear with no replacement (Task 5/6) — the only existing shape check for sub-types without a golden is `assert_conforms`; its replacement must still exercise each sub-type's own `Spec` subclass, not just the shared `DatasourceSpec` base.

## Acceptance criteria

1. A stored workflow with `max_concurrency`, `retry_policy`, `recursion_limit`, `verbose`, `type`, `pool_config` or `max_nesting_level` set exports each set value (Task 1).
2. A stored workflow next-state with `override_task` set exports it; `include_in_llm_history` (keep-history's modern replacement) continues to export as it does today (Task 2).
3. Rendering an exported document back to the stored form reproduces the original settings for every field in (1) and (2) (Task 3).
4. A stored workflow setting none of the above exports unchanged from today — the committed `workflow_golden.json` still matches byte-for-byte (Task 1/3).
5. Editor layout data (meta states, orphaned states, meta iterator ids) stays excluded from export (Task 1).
6. `envelope_schema.json` and `regenerate_envelope_schema.py` are deleted; `conformance.py` no longer loads or validates against a JSON Schema or a datasource-type discriminator (Task 5).
7. `DatasourceSpec` (and its sub-types via inheritance), `IntegrationSpec`, `SkillSpec`, `WorkflowSpec`, `ExportDocument`, `ExportMeta` reject an unexpected extra field (Task 4).
8. The hand-coded envelope check and the credential-reference format check keep their current behaviour unchanged (Task 5).
9. `test_envelope_conformance.py`'s two schema-sourced tests with no replacement are deleted; the tests covering the surviving hand-coded checks are kept/adapted (Task 6).
10. Every existing exporter test (6 kind files + `test_export_invariants.py`) and every golden-equality test still passes, unmodified in behaviour (Task 5/6).

---

## Part 1 — Export the genuine engine settings

### Task 1: Export new top-level engine settings (scalars + retry_policy + pool_config)

**Files:**
- Modify: `src/codemie/service/iac_export/workflow_converter.py:101-139` (`ENVELOPE_FIELDS`, `ENGINE_SWITCHES`), `:307-326` (`to_definition`)
- Test: `tests/codemie/service/iac_export/test_workflow_converter.py`

**Change:**
- Extend `ENGINE_SWITCHES` (line 131-136) with the 5 plain scalars: `max_concurrency`, `recursion_limit`, `verbose`, `type`, `max_nesting_level`. Both `to_definition` (line 321) and `render` (line 345) already read this same tuple, so this one edit covers both directions.
- Add a `"pool_config": ["enabled", "min_size", "max_size", "refill_interval_seconds"]` entry to `ENVELOPE_FIELDS` (matches `WorkflowPoolConfig`, `workflow_models.py:384-390`). The top-level `retry_policy` field reuses the existing `"retry_policy"` model entry (`workflow_converter.py:119`) — it already matches `WorkflowRetryPolicy`'s 4 fields exactly.
- In `to_definition` (line 319-326), after the `ENGINE_SWITCHES` line, pick the two composites when present: `if isinstance(stored.get("retry_policy"), dict): out["retry_policy"] = _pick(stored["retry_policy"], "retry_policy")` and the same for `pool_config` using the new model name. (`to_definition` returns a dict literal today; switch it to build an `out` dict so these can be added conditionally, same style as `_state`'s `retry_policy` handling at line 291-292.)

**Test-first: yes** — add to `test_workflow_converter.py`: a stored-yaml fixture setting all 7 settings (the 5 scalars + `retry_policy` + `pool_config`), asserting `to_definition(...)` carries each with its exact value (AC1); a fixture setting none of them, asserting the result is identical to today's (`STORED` fixture already covers this — extend `test_keys_the_envelope_does_not_model_are_dropped`'s assertions rather than adding a redundant test) (AC4); a fixture with top-level `meta_states`, `orphaned_states` and `meta_iterator_id` keys asserting none appear anywhere in the result (AC5).

Run `pytest tests/codemie/service/iac_export/test_workflow_converter.py tests/codemie/service/iac_export/exporters/test_workflow.py -v` after — `test_export_matches_golden` (uses `YAML_CONFIG`, which sets none of the new fields) must still pass unchanged, confirming AC4 at the exporter level too.

### Task 2: Export next-state `override_task`

**Files:**
- Modify: `src/codemie/service/iac_export/workflow_converter.py:101-115` (`ENVELOPE_FIELDS["next"]`)
- Test: `tests/codemie/service/iac_export/test_workflow_converter.py`

**Change:** Add `"override_task"` to the `ENVELOPE_FIELDS["next"]` list (`WorkflowNextState.override_task`, `workflow_models.py:207`). No other code change — `include_in_llm_history` is already in the list and already exported; `keep_history` round-trips at pydantic-construction time outside the export path and needs no change here (confirmed in `technical-analysis.md` §2, "Task Statements Checked Against the Code").

**Test-first: yes** — a stored next-state fixture with `override_task: true` exports it (AC2); a second assertion (or reuse of the existing `test_keys_the_envelope_does_not_model_are_dropped` fixture) confirms `include_in_llm_history` is still exported and a literal un-migrated `keep_history` key stays dropped, i.e. unchanged from today.

### Task 3: Round-trip the new fields (AC3)

**Files:**
- Modify: `src/codemie/service/iac_export/workflow_converter.py:329-352` (`render`)
- Test: `tests/codemie/service/iac_export/test_workflow_converter.py`

**Change:** `render`'s scalar copy (line 345) already picks up the 5 new `ENGINE_SWITCHES` scalars automatically (same tuple as Task 1). Add the mirror of Task 1's composite picking for `retry_policy`/`pool_config`: when `definition.get("retry_policy")`/`"pool_config"` is a dict, include it in the `switches` (or a sibling) dict that `render` dumps back, same `_pick`-based filtering as the forward direction.

**Test-first: yes** — extend `test_render_inverts_to_stored_text_for_the_modelled_subset` (`test_workflow_converter.py:134-142`) with a stored fixture carrying all 7 top-level settings and an `override_task` next-state field; assert `render(_definition(stored), ...) == stored`.

---

## Part 2 — Remove the vendored envelope-schema dependency

### Task 4: Backfill `extra="forbid"` on the repo's own export spec models

**Files:**
- Modify: `src/codemie/service/iac_export/exporters/datasource/base.py:32` (`DatasourceSpec`), `exporters/integration.py:38` (`IntegrationSpec`), `exporters/skill.py:31` (`SkillSpec`), `exporters/workflow.py:58` (`WorkflowSpec`), `document.py:41` (`ExportMeta`), `document.py:48,57` (`ExportDocument` — combine with its existing `arbitrary_types_allowed=True`)
- Test: one new test per file (or a single parametrized test) confirming each model rejects an unknown kwarg

**Change:** Add `model_config = ConfigDict(extra="forbid")` (import `ConfigDict` where not already imported) as the first line of each class body — same pattern as `ConfluenceConfig`/`StorageConfig` (`src/codemie/datasource/datasources_config.py:72-73,151-152`). `DatasourceSpec`'s subclasses (`JiraSpec`, `XraySpec`, … in `exporters/datasource/*.py`) inherit it automatically; none of them currently override `model_config`, so no per-subtype edit is needed. `AssistantSpec` and `CategoryCreateRequest` are deliberately **not** touched — not named in the requirement, and `CategoryCreateRequest` is a shared `rest_api` model used outside export.

**Test-first: yes** — for each of the 6 models, a unit test constructing it with its normal required fields plus one unexpected kwarg (e.g. `unexpected_field="x"`) asserts a `pydantic.ValidationError` is raised; run once to see them fail (no `model_config` yet), then add the config and re-run green. Also run every existing exporter golden test (`test_*.py` in `exporters/`) to confirm no production call site passes an extra kwarg today (none should — they all use named kwargs matching declared fields).

### Task 5: Replace the vendored-schema validation path in `conformance.py`

**Files:**
- Delete: `tests/codemie/service/iac_export/envelope/envelope_schema.json`, `tests/codemie/service/iac_export/envelope/regenerate_envelope_schema.py`
- Modify: `tests/codemie/service/iac_export/envelope/conformance.py`
- Test: `tests/codemie/service/iac_export/envelope/test_envelope_conformance.py` (see Task 6)

**Change:** Keep `_document_errors` (lines 60-67, envelope shape) and `_credential_ref_errors` (lines 83-97, ref format) byte-identical — they have no `SCHEMA` dependency. Remove `SCHEMA` (line 30), the `jsonschema` import, `_discriminated_branch` (lines 70-80), and the JSON-Schema-validation block inside `schema_errors` (lines 42-55, 46-49's "unknown kind" / discriminator branch). Replace that block with: resolve `document["meta"]["kind"]` (and, for `kind == "datasource"`, `document["spec"]["type"]`) to the matching in-repo `Spec` class — reuse the same classes Task 4 just hardened: `AssistantSpec`, `CategoryCreateRequest`, `IntegrationSpec`, `SkillSpec`, `WorkflowSpec` (top-level only — its `workflow` field is `dict[str, Any]`, so this does not re-validate the deep workflow shape; that's an accepted, documented reduction, see Task 6), and each datasource sub-type's own `*Spec` class keyed by `type` — then call `ModelClass.model_validate(document.get("spec"))`, turning any `pydantic.ValidationError` into `f"spec.{err_loc}: {err_msg}"` strings in the same shape `schema_errors` already returns. An unrecognised `kind` or datasource `type` still returns the same `"unknown kind"`/`"unknown discriminator"`-shaped message as today. **Keep `assert_conforms`'s and `schema_errors`'s names and signatures unchanged** — this is the one deliberate design choice in this plan: it means the 6 exporter test files and `test_export_invariants.py` need no call-site edits, because their contract (`assert_conforms(doc)` raises on any shape/credential-ref problem for that document's kind) is unchanged; only `conformance.py`'s internals swap source of truth. Build the datasource `type -> Spec` lookup as a local dict inside `conformance.py` importing each `exporters/datasource/*.py` module's `*Spec` class directly (test-tree-only, same as today — no new production code).

**Test-first: yes** — before touching `conformance.py`, write (in `test_envelope_conformance.py`, see Task 6) a test asserting `schema_errors` rejects a `skill` document whose spec carries an unmodelled extra field, and a test asserting it rejects a `jira`-typed datasource document with an unmodelled extra field — both must fail today (`SCHEMA` still present) for the wrong reason or pass trivially; after the rewrite they must pass for the right reason (the in-repo model, not the schema, raises). Then run the full existing suite (`pytest tests/codemie/service/iac_export/ tests/codemie/rest_api/routers/test_export_invariants.py -v`) and confirm every golden-equality test and every `assert_conforms` call site still passes unmodified — this is the acceptance signal for requirement item 5 (the 6 exporter test files + invariants test keep validating against the new in-repo-model source without needing their own edits).

### Task 6: Update `test_envelope_conformance.py`

**Files:**
- Modify: `tests/codemie/service/iac_export/envelope/test_envelope_conformance.py`

**Change:**
- Delete `test_golden_documents_parse_in_the_envelope` (lines 60-62) and `test_workflow_field_tables_match_the_envelope_schema` (lines 112-115, plus the now-dead `WORKFLOW_MODELS` dict, lines 34-47) — no in-repo replacement target (the latter's whole purpose, comparing `ENVELOPE_FIELDS` to cdk's schema, is meaningless once cdk isn't the source of truth).
- Keep `test_every_kind_has_a_committed_golden` (lines 50-57) unchanged — no `SCHEMA` dependency.
- Keep/adapt `test_schema_accepts_a_minimal_document` and the "no version"/"unknown top-level key"/"unknown kind"/"missing required field" cases of `test_schema_rejects_what_the_envelope_rejects` — these exercise the surviving hand-coded envelope check and still apply once `schema_errors` is rewired (Task 5). Drop or re-target the "unknown spec field" mutation case specifically if its current fixture kind (`category`) has no `extra="forbid"` model (per Task 4, it deliberately doesn't) — retarget that one case to a kind that does (e.g. `skill` or `integration`) so it still proves per-kind-model rejection.
- Keep `test_datasource_without_a_known_type_is_rejected` and `test_literal_secret_in_a_credential_slot_is_rejected` — both exercise surviving, schema-independent logic (the new per-kind dispatch's "unknown type" path, and `_credential_ref_errors`).
- Update the module docstring (lines 15-21) to describe the new per-kind-model mechanism instead of the vendored JSON Schema.

**Test-first: yes** — this task *is* the test update; verify by running `pytest tests/codemie/service/iac_export/envelope/test_envelope_conformance.py -v` and confirming every remaining test passes against the Task 5 implementation, with zero reference to `envelope_schema.json`/`SCHEMA` left in the file (`grep -n "SCHEMA\|envelope_schema" tests/codemie/service/iac_export/envelope/test_envelope_conformance.py` returns nothing).
