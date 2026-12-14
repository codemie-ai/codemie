# Technical Research

**Task**: workflow export iac-envelope converter
**Generated**: 2026-11-19
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-16402 — Backend: workflow export should keep the engine settings.

Context: Exporting a workflow to an infrastructure-as-code document converts the stored workflow configuration into a fixed set of fields. Only four top-level settings are kept today (summarization switch, the two summarization limits, the iteration output limit); the converter keeps a fixed field list for states and next states. Maximum concurrency, the workflow-wide retry policy, the recursion limit, verbose, type, pool configuration and the nesting limit are dropped silently, as are keep history and override task on next states. Applying such an export back to the platform resets those settings to defaults, without any warning. The export document is validated by the IaC tool, which rejects fields it does not know.

Story: As a platform engineer who exports workflows to documents and applies them again, I want the export to keep every authored workflow setting, so that an export followed by an apply gives back the same workflow.

Background: A workflow with a concurrency limit of 20 exports without it, and the next apply runs it at the default. The loss is silent. Export must be a faithful copy of everything an author can set.

Acceptance Criteria:
1. Given a stored workflow with maximum concurrency, a workflow-wide retry policy, a recursion limit, verbose, type, pool configuration or a nesting limit set, when it is exported, then the document carries each set value.
2. Given a stored workflow whose next states set keep history or override task, when it is exported, then the document carries them.
3. Given an exported document, when it is rendered back to the stored form, then the result equals the original settings (round trip).
4. Given a stored workflow that sets none of these settings, when it is exported, then the document is unchanged from today's.
5. (negative) Given editor layout data in the stored workflow (meta states, orphaned states, meta iterator ids), when it is exported, then it is still left out.

Out of Scope: SDK and IaC changes that read these fields (separate sub-tasks); platform-managed fields (Bedrock data, schema URL, meta configuration); export of any other kind of entity.

**Scope addendum (same ticket, expanded by explicit user decision — see Section 9 below):** remove this repo's dependency on `codemie-cdk`'s vendored envelope schema for IaC document export, across all export kinds, not just workflow. The committed `envelope_schema.json` reflects only one of `codemie-cdk`'s two parallel implementations (`iac/codemie-iac-python` and `iac/codemie-iac-nodejs`), so validating this repo's export against it was never a correct contract; export should "just export the entities, without assumptions" about a particular consumer's schema.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose: export keeps an authored engine-level workflow setting (today: 4 of 11 candidate settings)**

- `ENGINE_SWITCHES` tuple, `src/codemie/service/iac_export/workflow_converter.py:131-136` — the complete, flat list of top-level stored-yaml keys the converter copies as-is: `enable_summarization_node`, `max_iteration_key_output_limit`, `messages_limit_before_summarization`, `tokens_limit_before_summarization`. Read by `to_definition` (`workflow_converter.py:319-326`, `{k: stored[k] for k in ENGINE_SWITCHES if stored.get(k) is not None}`) and symmetrically by `render` (`workflow_converter.py:345`, round-trip direction). Consumer: `_build_spec` in `exporters/workflow.py:228-247` (the only caller of `to_definition` in the export path).
- Storage shape: `WorkflowConfigBase` (`src/codemie/core/workflow_models/workflow_config.py:79-127`) declares, as plain top-level model fields sitting at the exact same nesting depth as the four already-kept settings: `retry_policy:111`, `recursion_limit:114`, `max_concurrency:115`, `verbose:116`, `type:95`, `pool_config:124` (type `WorkflowPoolConfig`, `workflow_models.py:384-390`: `enabled`, `min_size`, `max_size`, `refill_interval_seconds`), `max_nesting_level:127`. `parse_execution_config` (`workflow_config.py:242-278`) reads every one of these off the same `yaml_data` dict as the four kept switches (lines 269-278), confirming there is no structural difference between the kept and the dropped settings — only a missing name in `ENGINE_SWITCHES`.
- None found that already carries these 7 settings through export; the gap is exactly `ENGINE_SWITCHES`'s length (4 vs. 11 engine-level scalars `WorkflowConfigBase` actually defines, once `are_tools_migrated`, `unique_users_count`, `categories`, platform-managed fields, and structural fields are excluded).

**Purpose: export keeps an authored next-state field (history/override behaviour on a transition)**

- `ENVELOPE_FIELDS["next"]`, `workflow_converter.py:101-115` — fixed 13-name allow-list: `state_id, state_ids, iter_key, output_key, condition, switch, store_in_context, include_in_llm_history, clear_prior_messages, clear_context_store, reset_keys_in_context_store, include_in_iterator_context, append_to_context`. Applied by `_pick` (`workflow_converter.py:157-160`) inside `_next` (`workflow_converter.py:271-278`), called from `_state` (`workflow_converter.py:281-293`), called from `to_definition`.
- Storage shape: `WorkflowNextState` (`src/codemie/core/workflow_models/workflow_models.py:202-317`) declares `override_task: bool = False` (line 207) — never listed in `ENVELOPE_FIELDS["next"]`, so it is dropped regardless of key name. It also declares the deprecated `keep_history: bool = True` (line 206) alongside its replacement `include_in_llm_history: bool = True` (line 222); a `model_validator(mode='before')` (`handle_keep_history_backward_compatibility`, lines 319-336) migrates `keep_history` → `include_in_llm_history` only when the pydantic model is built. The export path never builds this model — `load()` (`workflow_converter.py:148-150`) is a bare `yaml.safe_load`, and `to_definition`/`_pick` work on the raw dict — so a workflow authored with the literal `keep_history` key keeps that literal key in `yaml_config` and is dropped by `_pick` because `keep_history` is not in the 13-name list (`include_in_llm_history` is, but that key is absent from the stored dict in this case). `tests/codemie/service/iac_export/test_workflow_converter.py:53-71` (`test_keys_the_envelope_does_not_model_are_dropped`) demonstrates this today: stored `next: {state_id: end, keep_history: True}` exports as `{"state_id": "end"}`.

**Other touched code**

- `_build_spec` / `WorkflowExporter.export`, `exporters/workflow.py:228-269` — orchestrates `load` → `resolve_references` → `to_definition` → `_redact_secrets`, builds `WorkflowSpec` (`workflow.py:58-61`: `start_hint`, `workflow` dict, `credential_values`). Unaffected in shape by this task; only the dict `to_definition` returns grows.
- `render`, `workflow_converter.py:329-352` — the reverse direction used only by this repo's own round-trip tests (not by the platform's apply path, which lives in the external IaC tool); mirrors `ENGINE_SWITCHES` for the reverse direction and must stay symmetric for AC3.
- `exported_fields` / `_pick` / `_KEEP_NULL`, `workflow_converter.py:138-160` — the one place an "unknown" key is dropped; `_KEEP_NULL` (line 139) is the existing escape hatch for a field whose explicit `null` is meaningful (used today only by `limit_tool_output_tokens`).

### Decisions Already in the Code

- Two separate, parallel mechanisms exist for "what gets exported," never a third: `ENGINE_SWITCHES` (flat tuple) for scalar top-level engine settings, and `ENVELOPE_FIELDS` + `exported_fields`/`_pick` (per-model allow-list tables) for the four composite shapes (`assistant`, `tool`, `custom_node`, `state`, and their nested parts). Any new scalar setting belongs in the first; any new field of an existing composite model belongs in the second.
- `tests/codemie/service/iac_export/envelope/test_envelope_conformance.py:112-115` (`test_workflow_field_tables_match_the_envelope_schema`) enforces **exact equality** (not subset) between `ENVELOPE_FIELDS[model]` (for the 12 models listed in `WORKFLOW_MODELS`, `test_envelope_conformance.py:34-47`) and the properties declared in the committed `envelope_schema.json`'s matching `$defs` entry.
- The committed `tests/codemie/service/iac_export/envelope/envelope_schema.json` (vendored from the external `codemie_iac` package; regenerated only by manually running `regenerate_envelope_schema.py` against that package's checkout, per its own docstring) declares both `WorkflowDefinition` (lines 2933-3045) and `WorkflowNextState` (lines 3135-3257) with `"additionalProperties": false`. **`WorkflowDefinition`'s declared properties today are exactly**: `assistants, custom_nodes, description, enable_summarization_node, icon_url, max_iteration_key_output_limit, messages_limit_before_summarization, mode, name, shared, states, tokens_limit_before_summarization, tools` — none of `max_concurrency, retry_policy, recursion_limit, verbose, type, pool_config, max_nesting_level`. **`WorkflowNextState`'s declared properties today are exactly**: `append_to_context, clear_context_store, clear_prior_messages, condition, include_in_iterator_context, include_in_llm_history, iter_key, output_key, reset_keys_in_context_store, state_id, state_ids, store_in_context, switch` — neither `keep_history` nor `override_task`.
- `assert_conforms`/`schema_errors` (`tests/codemie/service/iac_export/envelope/conformance.py:39-111`) validates every exported document's `spec` against that same schema with a Draft 2020-12 `jsonschema` validator, and is called by every exporter test that checks real output (e.g. `test_workflow.py:92-96` `test_export_matches_golden`, and the golden-document tests in `test_envelope_conformance.py:60-62`). `additionalProperties: false` means any property the schema does not declare fails validation — this is the same mechanism the task describes ("The export document is validated by the IaC tool, which rejects fields it does not know"), reproduced locally by this vendored copy.
- `WorkflowConfigBase.__init__` (`workflow_config.py:168-176`) defaults a missing/`None`/`"none"` `retry_policy` to `{}` before SQLModel init — an established null-handling convention for that one field if the implementation needs to construct `WorkflowRetryPolicy` from the raw dict.

### Task Statements Checked Against the Code

- "Only four top-level settings are kept today" — holds (`ENGINE_SWITCHES` has exactly 4 entries).
- "the converter keeps a fixed field list for states and next states" — holds (`ENVELOPE_FIELDS["state"]`, `ENVELOPE_FIELDS["next"]`).
- "Maximum concurrency, the workflow-wide retry policy, the recursion limit, verbose, type, pool configuration and the nesting limit are dropped silently" — holds; all seven are plain `WorkflowConfigBase` top-level fields absent from `ENGINE_SWITCHES`.
- "as are keep history and override task on next states" — holds for `override_task` outright (never in `ENVELOPE_FIELDS["next"]`). Holds differently for "keep history" than a literal reading suggests: the *modern* replacement field `include_in_llm_history` is **already exported today** (it is in `ENVELOPE_FIELDS["next"]`); only the literal deprecated key `keep_history`, when that is what the stored yaml actually still holds (not yet migrated), is dropped — demonstrated by `test_workflow_converter.py:53-71`. Keeps an existing mechanism (export of `include_in_llm_history`) in place; a spec choosing to migrate `keep_history` → `include_in_llm_history` at export time, vs. exporting the literal deprecated key, is a design decision, not something the code dictates.
- "Applying such an export back to the platform resets those settings to defaults, without any warning" — describes the apply side, which lives entirely in the external IaC tool; unverified from this repo (nothing here runs apply).
- Out-of-scope "platform-managed fields (Bedrock data, schema URL, meta configuration)" — holds: `bedrock`, `schema_url`, `meta_config` are `WorkflowConfigBase` fields (`workflow_config.py:101, 119-120`) never referenced by `ENGINE_SWITCHES` or `to_definition`; they stay excluded by the same named-allow-list mechanism, requiring no new code to keep excluding them.
- AC5 "editor layout data (meta states, orphaned states, meta iterator ids)... still left out" — none of these three names (nor a close variant beyond `meta_config`, which is unrelated and platform-managed) appear anywhere in `WorkflowConfigBase`, `WorkflowState`, `WorkflowNextState`, or `workflow_converter.py` as modeled or picked fields. `to_definition` only ever copies the literal keys named in `ENGINE_SWITCHES` plus the four structural sections (`assistants`/`tools`/`custom_nodes`/`states`) — any other key the stored dict happens to hold (e.g. editor-only metadata written as siblings of `states`) is never read, so AC5 is already true of the current mechanism and needs no new exclusion code, only a test. Unverified beyond that: nothing in this repo confirms the exact raw-yaml key names the workflow editor writes for this layout data.

### Consumers of Changed Contracts

- `ENGINE_SWITCHES` is read by `to_definition` (export direction) and by `render` (reverse, round-trip-check direction — used only by this repo's own tests, not by the platform's apply path). Both are in `workflow_converter.py` and both need the same new names for AC3 (round trip) to hold.
- `ENVELOPE_FIELDS` is read by `_pick` (export direction) and by `test_envelope_conformance.py`'s `test_workflow_field_tables_match_the_envelope_schema` (table vs. committed schema, exact-equality). Adding a key to `ENVELOPE_FIELDS["next"]` without a matching property in `envelope_schema.json`'s `WorkflowNextState` `$defs` entry breaks that test immediately — searched: no other reader of `ENVELOPE_FIELDS` found.
- `envelope_schema.json` is read by `assert_conforms`/`schema_errors`, which every exporter test that checks real output calls (`test_workflow.py`'s `test_export_matches_golden`, `test_no_ids_or_secrets_in_output`, several MCP-redaction tests; `test_envelope_conformance.py`'s golden-document tests). Any new field the exporter starts emitting that the schema does not declare breaks conformance for all of these, not only new tests for this task.
- `WorkflowConfigBase`/`WorkflowState`/`WorkflowNextState` (the pydantic models, as opposed to the raw yaml dict) have very large caller counts elsewhere in execution (`get_max_concurrency`, `get_effective_retry_policy`, `SubWorkflowNode._create_child` reading `max_nesting_level`, etc. — 150-230+ callers per codegraph's blast-radius signal) — none of those are touched by this task: export reads only the raw yaml dict via `load()`, never the pydantic model, so this change has no runtime/execution-path effect.

### Architecture and Layers Affected

- **Export / IaC-envelope layer** — `src/codemie/service/iac_export/`: `workflow_converter.py` (pure projection functions `to_definition`/`render`/`_pick`, and the `ENGINE_SWITCHES`/`ENVELOPE_FIELDS` tables), `exporters/workflow.py` (`WorkflowExporter`, `_build_spec` orchestration), `document.py` (envelope serialisation, untouched).
- **Domain/storage layer** — `src/codemie/core/workflow_models/` (`workflow_config.py`, `workflow_models.py`) — read-only for this task; it only confirms where the settings already live and in what shape.
- **Test/contract layer** — `tests/codemie/service/iac_export/test_workflow_converter.py` (converter unit tests), `tests/codemie/service/iac_export/exporters/test_workflow.py` (exporter integration + golden), `tests/codemie/service/iac_export/envelope/` (`conformance.py` harness, `envelope_schema.json` vendored schema, `test_envelope_conformance.py`).

### Integration Points

- External repo `codemie_iac`/`codemie-cdk` owns the real envelope schema; this repo only vendors a generated, committed copy (`envelope_schema.json`) via a manual, non-test-time script (`regenerate_envelope_schema.py`). No live/runtime dependency on that package.
- No other external services are in this path (export reads only the workflow's own `yaml_config` and name-resolution helpers already used today).

### Patterns and Conventions

- Allow-list projection: `_pick(entry, model)` restricted to `exported_fields(model)` (itself `ENVELOPE_FIELDS[model]` minus `UNRESOLVED_ID_FIELDS[model]`) — the single, consistent way a composite shape is trimmed.
- Flat engine-switch tuple (`ENGINE_SWITCHES`) for scalar top-level settings, copied identically in both `to_definition` and `render`.
- `_KEEP_NULL` escape-hatch set for a field whose explicit `null` differs from "absent" — precedent if a newly-exported field needs the same treatment.

---

## 3. Documentation Findings

### Guides and Architecture Docs

No guides found under `.ai-run/guides/` naming export, IaC, or the envelope specifically — conventions derived entirely from code and tests above.

### Architectural Decisions

None recorded as ADRs; the governing decisions are the inline comments already cited in "Decisions Already in the Code" (e.g. `workflow_converter.py:122-124` explaining why `UNRESOLVED_ID_FIELDS` exists, `conformance.py`'s module docstring explaining why the schema is vendored rather than imported).

### Derived Conventions

See "Patterns and Conventions" above; no additional inference was needed beyond what the code states directly.

---

## 4. Testing Landscape

### Existing Coverage

- `tests/codemie/service/iac_export/test_workflow_converter.py` — unit tests on `to_definition`/`render`/`_pick` against hand-built stored-yaml fixtures; includes the explicit current-behaviour proof that `keep_history` is dropped (`test_keys_the_envelope_does_not_model_are_dropped`, lines 53-71) and a round-trip test (`test_render_inverts_to_stored_text_for_the_modelled_subset`, lines 134-142).
- `tests/codemie/service/iac_export/exporters/test_workflow.py` — integration tests on `WorkflowExporter.export` against a committed golden (`workflow_golden.json`), including `test_export_matches_golden`, `test_workflow_fields_the_envelope_models_are_exported_and_the_rest_are_not` (asserts top-level spec keys and that `supervisor_prompt`/`meta_config` are absent), and `test_render_of_export_equals_stored_yaml_config` (full round trip through the real exporter).
- `tests/codemie/service/iac_export/envelope/test_envelope_conformance.py` — schema-conformance harness: golden-document parse checks and the exact-equality check between `ENVELOPE_FIELDS` and the vendored schema.

### Testing Framework and Patterns

pytest; fixtures are hand-built YAML strings (`yaml.safe_dump`) rather than factories; `unittest.mock.patch` used to stub `workflow_service.get_workflow` and `Ability` in `test_workflow.py`; conformance tests validate against a committed JSON Schema with the `jsonschema` library rather than importing the external package.

### Coverage Gaps

- None of the seven new top-level settings (`max_concurrency`, `retry_policy`, `recursion_limit`, `verbose`, `type`, `pool_config`, `max_nesting_level`) or the two next-state fields (`keep_history`/`include_in_llm_history` literal-key case, `override_task`) have a test anywhere today — every existing fixture (`STORED` in `test_workflow_converter.py`, `YAML_CONFIG`/`PLAIN_YAML` in `test_workflow.py`) sets none of them, which is also why AC4 ("unchanged when unset") should hold without touching existing fixtures.
- No existing test exercises `envelope_schema.json` growing new properties; `test_workflow_field_tables_match_the_envelope_schema` would need the schema itself updated in lockstep with any `ENVELOPE_FIELDS["next"]` addition, or it fails immediately (see Risk Indicators).

---

## 5. Configuration and Environment

### Environment Variables

None specific to this path; `WORKFLOW_DEFAULT_CONCURRENCY`/`WORKFLOW_MAX_CONCURRENCY` config values (`src/codemie/configs/config.py`, referenced from `WorkflowConfigBase.get_max_concurrency`) govern execution-time clamping of `max_concurrency`, not export — export reads the raw stored value, not the clamped one.

### Configuration Files

- `tests/codemie/service/iac_export/envelope/envelope_schema.json` — the committed, vendored JSON Schema this task's output must keep conforming to (or that itself must be updated, a scope question — see Risk Indicators).
- `tests/codemie/service/iac_export/exporters/workflow_golden.json` and the other four `*_golden.json` files — committed goldens `assert_conforms`/exact-match tests compare against.

### Feature Flags and Deployment Concerns

None found specific to export; `customer_config.is_feature_enabled("subWorkflow")` gates sub-workflow *execution* (`SubWorkflowNode.execute`), unrelated to export.

---

## 6. Risk Indicators

- **Vendored envelope schema does not yet declare the new fields.** `envelope_schema.json`'s `WorkflowDefinition` and `WorkflowNextState` `$defs` (both `additionalProperties: false`) currently lack all seven new top-level settings and both new next-state fields (confirmed by direct inspection, see "Decisions Already in the Code"). Exporting them, as the acceptance criteria require, will fail `assert_conforms`/`schema_errors` against the *currently committed* schema unless that schema is first regenerated from an updated `codemie_iac` package — an external repo whose change the ticket's "Out of Scope" note appears to place outside this ticket ("SDK and IaC changes that read these fields"). This is a scope/sequencing question for spec, not resolvable from this repo alone. **Superseded by the scope addendum below**: if the envelope-schema removal (Section 7) lands as part of this same ticket, this risk disappears rather than needing a schema update — the two sub-scopes should be sequenced together, not independently.
- `test_workflow_field_tables_match_the_envelope_schema` (`test_envelope_conformance.py:112-115`) enforces exact equality between `ENVELOPE_FIELDS["next"/"state"]` and the schema's declared properties — adding `override_task` (or any new key) to `ENVELOPE_FIELDS` without the corresponding schema property breaks this test directly, independent of the point above. (This specific test is itself slated for removal under the scope addendum — see Section 7.)
- Ambiguity in "keep history" (AC2): the stored model already migrates `keep_history` → `include_in_llm_history` at pydantic-construction time, and `include_in_llm_history` is already exported today — an existing mechanism a task statement may be read as keeping in place (see "Task Statements Checked Against the Code"). Whether the fix should migrate the literal `keep_history` key at export time or export it verbatim as a new allowed key is a design choice with different round-trip shapes, left open here.
- `ENGINE_SWITCHES` and `render`'s switch-copy (`workflow_converter.py:345`) are two separate literal copies of the same tuple reference — straightforward to keep in sync, but both must be touched for AC3 (round trip) to hold; missing one fails only the round-trip test, not the forward export.
- No guides document this domain; all conventions above are derived from code, so a reviewer unfamiliar with `ENGINE_SWITCHES`/`ENVELOPE_FIELDS` has nothing but this analysis and the source itself to check against.
- AC5's three names (`meta states, orphaned states, meta iterator ids`) were not found verbatim anywhere in the backend; their exclusion today is a side effect of the allow-list mechanism rather than an explicit check, so a negative test for AC5 would need to invent plausible raw-yaml key names rather than reference a real one.

---

## 7. Summary for Complexity Assessment

This task touches a single, well-isolated layer: `src/codemie/service/iac_export/workflow_converter.py` (two tables — `ENGINE_SWITCHES` and `ENVELOPE_FIELDS["next"]` — plus their two consuming functions, `to_definition` and `render`) and, if the fix also normalises `keep_history`, possibly a small addition in the same file. No execution-path code (`WorkflowConfigBase`, `WorkflowState`, the workflow engine itself) needs to change: export reads the raw stored yaml dict, never the pydantic models that 150-230+ other call sites depend on, so the blast radius inside this repo is small and the change is additive (existing keys/behaviour for AC4 are untouched by construction of the allow-list mechanism). Test surface is concentrated in three existing files (`test_workflow_converter.py`, `test_workflow.py`, `test_envelope_conformance.py`) with established fixture patterns to extend, not invent.

The one real complexity driver is cross-repo: the vendored, committed `envelope_schema.json` (`additionalProperties: false`) does not currently declare any of the new fields on `WorkflowDefinition` or `WorkflowNextState`, and every exporter test that checks real output validates against it. Whether this ticket must wait on, or itself trigger, an update to the external `codemie_iac` schema (then regenerate the vendored copy) — or whether that is already in flight elsewhere — is an open sequencing question the "Out of Scope" note does not fully resolve, and it gates whether the acceptance criteria can pass conformance at all. Test coverage today sets none of the new fields in any fixture, which keeps AC4 cheap to satisfy but means every other acceptance criterion needs new fixtures from scratch, including a round-trip fixture (AC3) and a negative fixture for editor-only data (AC5) whose exact raw-yaml key names are not confirmed anywhere in this repo.

**Note: the envelope-schema removal below changes this picture directly** — if `conformance.py`/`envelope_schema.json` are deleted as part of this same ticket, the cross-repo complexity driver above (regenerating the vendored schema to add the new fields) disappears, replaced by the removal's own complexity (Section 9).

---

## 8. External References

None named by the task.

---

## 9. Envelope-schema removal — facts layer

Scope: delete this repo's dependency on `codemie-cdk`'s vendored envelope schema for IaC document export (`envelope_schema.json`, `regenerate_envelope_schema.py`, `tests/codemie/service/iac_export/envelope/conformance.py`), across all export kinds. Facts only, per the five numbered research questions in the task.

### Codebase Findings

**The mechanism being removed**

`tests/codemie/service/iac_export/envelope/conformance.py` (111 lines) is the whole mechanism: `SCHEMA` (loaded from the committed `envelope_schema.json`), `CREDENTIAL_REF` (`re.compile(r"^env:[A-Za-z0-9_]+$")`), and three checks composed by `schema_errors()` / wrapped by `assert_conforms()`:
1. `_document_errors` — the envelope `Document` is `extra="forbid"` with required `version`/`meta`/`spec` (hand-coded, not from the JSON Schema).
2. A Draft 2020-12 `jsonschema` validation of `meta` and of `spec` against `SCHEMA["specs"][kind]`, resolving a datasource `type` discriminator branch first (`_discriminated_branch`) — this is where "unknown kind", "unknown datasource type", required fields, enums, nesting and `additionalProperties: false` are enforced, all from the vendored schema.
3. `_credential_ref_errors` — independent of the JSON Schema, a regex structural scan of every `spec.credential_values[*].ref` and (for `assistant`/`workflow` kinds only) every `mcp_servers[*].config.auth_token`, requiring each to match `CREDENTIAL_REF`.

`regenerate_envelope_schema.py` and `envelope_schema.json` exist only to feed step 2; deleting the schema makes step 2 impossible to perform as written. Step 1 and step 3 do not need the schema file at all — they are pure Python already.

**Per-consumer: what each call site verifies, and what already verifies it elsewhere**

- **`regenerate_envelope_schema.py`** — generator script, run manually against a `codemie-cdk` checkout; no runtime import, no test imports it. Deleting it has no code dependency to replace.
- **`envelope_schema.json`** — pure data, read only by `conformance.py`'s `SCHEMA =`. Deleting it removes step 2 above entirely; nothing else reads this file (confirmed by grep — see "Consumers" below).
- **`test_assistant.py` / `test_category.py` / `test_integration.py` / `test_skill.py` / `test_workflow.py` / `exporters/datasource/test_datasource.py`** — each calls `assert_conforms(json.loads(body))` once (several call sites in `test_assistant.py`/`test_workflow.py`, covering MCP-config and tool-permission variants) on a document built by the *real* exporter. In every one of the five top-level kinds (`assistant`, `category`, `integration`, `skill`, `workflow`), the same test also asserts `json.loads(body) == json.loads(GOLDEN.read_text())` against a committed `*_golden.json` — an independent, schema-free pin of the exact shape (every field, nesting, no extra/missing key, since any difference fails the equality) — and separately asserts specific secrets/ids are absent from the raw bytes (e.g. `test_integration.py:69` `assert SECRET.encode() not in body`, `test_skill.py:64` forbidden-substring list). So for these six files, `assert_conforms` adds two things beyond what the golden-equality and secret-substring checks already give: (a) the datasource-type discriminator / unknown-kind check, and (b) the `CREDENTIAL_REF` structural scan. `test_datasource.py` is the partial exception: datasource **sub-types** (jira, xray, xwiki, svn, sharepoint, confluence, azure_devops_wiki, azure_devops_work_item, git_faq, google, provider/code) have **no per-type golden file** — only the five top-level kinds do — so for those sub-types `assert_conforms` is the *only* shape check in that test file; the golden-equality backstop does not exist there.
- **`test_envelope_conformance.py`** (read in full): 7 tests, none touching real exporter output except one.
  - `test_every_kind_has_a_committed_golden` — asserts the five golden filenames exist; does not call `assert_conforms`/`schema_errors` and has no dependency on `envelope_schema.json` at all. Unaffected by the removal.
  - `test_golden_documents_parse_in_the_envelope` — parametrised over the five goldens, calls `assert_conforms`; this is schema-dependent and has no in-repo replacement target once the schema is gone (see "no replacement" below).
  - `test_schema_accepts_a_minimal_document`, `test_schema_rejects_what_the_envelope_rejects`, `test_datasource_without_a_known_type_is_rejected`, `test_literal_secret_in_a_credential_slot_is_rejected` — all four build their document **by hand** (a literal dict), never through a real exporter; they are sanity tests of `conformance.py`'s own logic, not of production code. Deleting them loses no production coverage because they never exercised production code.
  - `test_workflow_field_tables_match_the_envelope_schema` — compares `workflow_converter.ENVELOPE_FIELDS` against `SCHEMA["specs"]["workflow"]["$defs"][...]["properties"]`; this is the drift detector the original (narrower) scope of this same ticket relies on (see Section 6). No in-repo equivalent names `ENVELOPE_FIELDS`'s expected shape independently of the schema today.
- **`tests/codemie/rest_api/routers/test_export_invariants.py`** (line 142, inside `scan_body`, read in full) — calls `assert_conforms(doc)` once per `Case`, for every kind and (per its own comment) "every registered datasource type," on documents built through the real `/v1/export/{kind}/{id}` router with planted ids and secrets. Unlike the six exporter-test files above, **there is no golden-equality check backing this test at all** — cases are built ad hoc, not compared to a committed file. Its own independent checks (lines 144-157) are: planted secrets absent from raw text, no planted/any uuid-shaped value, no mask string, no forbidden key (`FORBIDDEN_KEYS`), every expected reference name present. None of these re-verifies document shape, the datasource discriminator, or credential-ref format — `assert_conforms` is the only check in this file doing that, for every kind and datasource type at once, which also makes it the single broadest exerciser of the schema-check and the single biggest loss if removed with no replacement.

### Question 2 — is the `CREDENTIAL_REF` format check duplicated in production code?

No. `src/codemie/service/iac_export/credential_ref.py`'s `env_ref(identifier, key)` is the only production function that builds a `credential_values[*].ref` or `mcp_servers[*].config.auth_token` value; by construction its output is always `env:{NORMALISED_ID}_{NORMALISED_KEY}` (uppercase ASCII alnum/underscore), so every value that goes *through* `env_ref` already matches `CREDENTIAL_REF`'s pattern. `tests/codemie/service/iac_export/test_credential_ref.py` unit-tests `env_ref`'s own normalisation directly. But nothing outside `conformance.py` scans an **assembled document** to confirm every credential-bearing slot actually went through `env_ref` rather than, say, a raw string assigned directly to a `CredentialRefEntry.ref` or an MCP `auth_token` field by some future code path. `_credential_ref_errors` in `conformance.py` is the only whole-document structural scan for this; grep of `src/` for `CREDENTIAL_REF` / the `env:` regex pattern found no match outside the test tree (confirmed above, "no src/ file imports from the envelope package" — see Question 4). A separate, partial safety net exists in production regardless of this check: `to_canonical_bytes`'s `_find_literal_credential` (`document.py:108-137`, using `has_literal_credential` from `redaction.py`) scans the whole final document for strings that *look like* a credential (token literal shapes, URL userinfo) and raises `ExportError` if found — this would catch an actual leaked secret value, but would **not** catch a syntactically-wrong-but-not-secret-looking reference string (e.g. a ref missing its `env:` prefix, or using the wrong separator) sitting in a credential slot, which is exactly what `CREDENTIAL_REF` catches today and nothing else does.

### Question 3 — could an in-repo pydantic model replace `test_envelope_conformance.py`'s shape checks?

Partially, not fully, today. Every exported document is already built from pydantic models that are the in-repo, self-contained shape definitions: `ExportDocument`/`ExportMeta` (`src/codemie/service/iac_export/document.py:41-63`), `DatasourceSpec` and its per-type subclasses (`exporters/datasource/base.py:32-43` and the per-type files), `IntegrationSpec` (`exporters/integration.py:38-45`), `SkillSpec` (`exporters/skill.py:31-38`), `WorkflowSpec`/`CredentialRefEntry` (`exporters/workflow.py:53-61`), `AssistantSpec` (`exporters/assistant.py`, not shown above but same pattern). These already enforce required fields and field types at construction time — independent of the removed schema. What they do **not** enforce, confirmed by reading `document.py` and `exporters/datasource/base.py`: none of `ExportDocument`, `ExportMeta`, `DatasourceSpec`, `IntegrationSpec`, `SkillSpec`, `WorkflowSpec` sets `model_config = ConfigDict(extra="forbid")` — the pattern exists and is used elsewhere in this same repo (`src/codemie/datasource/datasources_config.py`'s `ConfluenceConfig:73` and `StorageConfig:152` both set `extra="forbid"`), just not on these classes. So today, nothing in the export path would reject an unexpected extra keyword the way the schema's `additionalProperties: false` does — though in practice no caller passes one, since every `Spec` is built with named kwargs matching its declared fields, not from an arbitrary dict. The discriminator check (datasource `type` → correct spec shape) already has a production-code equivalent: `get_datasource_exporter` (`exporters/datasource/base.py:100-104`) raises `ExportError` for any unregistered `index_type` before a document is ever built, so an unknown-type document can never reach the export response through the real router — the schema's discriminator check on this axis is a second, redundant line of defense, not the only one.

### Question 4 — does any production (non-test) file import from the `envelope/` package?

No. Grep of `src/` for `envelope_schema.json`, `envelope/conformance`, and `tests.codemie.service.iac_export.envelope` found zero matches. The only files importing from `tests/codemie/service/iac_export/envelope/conformance.py` are the 8 test files named in the task (confirmed by codegraph's caller list for `assert_conforms`/`schema_errors`: 22 + 6 callers respectively, all under `tests/`). Removal is purely a test-tree change; no production import needs updating.

### Risk Indicators

- **`test_export_invariants.py`'s `scan_body` is the single broadest and least-backed consumer.** It is the only check that runs `assert_conforms` across *every* registered datasource type (not just the 5 kinds with goldens) and has no golden-equality check of its own; deleting `assert_conforms` here with no replacement silently drops all shape/discriminator/credential-ref-format coverage for datasource sub-types that have no dedicated golden file (jira, xray, xwiki, svn, sharepoint, confluence, azure_devops_wiki, azure_devops_work_item, git_faq, google, provider/code) — this is coverage loss that fails to fail, not a loud break.
- **`CREDENTIAL_REF`'s whole-document ref-format scan has no replacement anywhere in the repo** (Question 2) — removing it without adding an equivalent check (even a lightweight one reusing `env_ref`'s own format, placed in production code or a new test helper) removes the only structural guard against a non-secret-looking but malformed credential reference landing in `credential_values[*].ref` or an MCP `auth_token` slot.
- **`extra="forbid"` is not set on any export `Spec`/`ExportDocument`/`ExportMeta` class** (Question 3) — the schema's `additionalProperties: false` is today the only thing that would reject an unexpected extra field in an export document; no in-repo pydantic config currently reproduces it, even though the pattern (`ConfigDict(extra="forbid")`) is already used elsewhere in this repo for exactly this purpose.
- **`test_workflow_field_tables_match_the_envelope_schema` has no replacement target.** This test is also cited in Section 6 as a risk for the original (narrower) workflow-fields scope of this same ticket; removing `envelope_schema.json` removes the test's only comparison target. Whatever replaces it (if anything) needs to be decided before or alongside the removal, since the original scope's new fields and this removal are landing in the same ticket.
- **Four of `test_envelope_conformance.py`'s seven tests exercise no production code at all** (`test_schema_accepts_a_minimal_document`, `test_schema_rejects_what_the_envelope_rejects`, `test_datasource_without_a_known_type_is_rejected`, `test_literal_secret_in_a_credential_slot_is_rejected` — all build hand-made dicts) — their removal is a clean loss of zero production coverage, lower risk than the items above.
- `tests/codemie/service/iac_export/envelope/regenerate_envelope_schema.py` shows as currently modified but uncommitted in this working tree (per git status at session start) — any in-flight edit to it should be reconciled with its deletion rather than silently dropped.
