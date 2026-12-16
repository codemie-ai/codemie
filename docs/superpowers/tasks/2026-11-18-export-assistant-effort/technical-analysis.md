# Technical Research

**Task**: iac_export assistant effort
**Generated**: 2026-11-18
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-17431 (Bug): Assistant export (GET /v1/export/assistant/<id>) omits `effort` from the exported spec. Assistant saved with effort (e.g. low) exports without it; re-import loses it.
Expected: exported spec contains effort alongside temperature and top_p.
Reported code locations (verify against current source; line numbers may be stale): src/codemie/service/iac_export/exporters/assistant.py (AssistantSpec ~L127, `_scalar_fields` ~L244-274, no effort key); src/codemie/service/iac_export/workflow_converter.py (assistant entry of ENVELOPE_FIELDS ~L33-46 has temperature but not top_p or effort). Test tests/export/test_export_api.py::test_export_assistant_spec_covers_every_update_field asserts every update-request field is in export spec; reportedly xfail(strict=True) pending this fix (may not exist in this repo).
Acceptance criteria:
1. effort added to AssistantSpec and _scalar_fields; export returns effort when set.
2. effort added to assistant entry of ENVELOPE_FIELDS in workflow converter so workflow exports carry it.
3. Backend test round-trips effort through assistant export and workflow export.
4. test_export_assistant_spec_covers_every_update_field passes; xfail(strict=True) marker removed.
5. Assistants without effort still export without errors; existing fields incl. temperature and top_p unchanged.
Related: EPMCDME-16402, EPMCDME-13335, EPMCDME-15313.

---

## 2. Codebase Findings

### Existing Implementations
Purpose: carry assistant `effort` through export.
- `src/codemie/service/iac_export/exporters/assistant.py:127-128` `AssistantSpec` has `temperature`, `top_p`; no `effort`. `_scalar_fields` (L244-274) lists `"temperature": a.temperature` (L259), `"top_p"` (L260); no effort.
- `src/codemie/service/iac_export/workflow_converter.py:32-46` `ENVELOPE_FIELDS["assistant"]` lists `temperature` (L38), no `top_p`, no `effort`. `exported_fields()` (L143) and `_pick()` (L~150) filter stored workflow-assistant entries to this list, dropping anything else.
- Source of truth for effort exists: `src/codemie/rest_api/models/assistant.py` L351, L659, L753, L1506, L1721 (`effort: EffortLevel | None`, type from `codemie.configs.llm_effort`); `src/codemie/core/workflow_models/workflow_models.py:61` `WorkflowAssistant.effort: EffortLevel | None` (sits right after `temperature`).
- Envelope schema copy: `tests/codemie/service/iac_export/envelope/envelope_schema.json`. Its `specs.assistant` properties include `temperature`, `top_p` but NOT `effort`; its `WorkflowAssistant` properties (id, assistant_id, name, model, temperature, system_prompt, ...) NOT `effort`, and neither def allows additional properties.

Other touched code: `tests/codemie/service/iac_export/envelope/regenerate_envelope_schema.py` (regenerates the schema from the installed codemie_iac package).

### Decisions Already in the Code
- `ENVELOPE_FIELDS` is deliberately kept equal to the envelope (codemie_iac) schema; comment at workflow_converter.py:30-31 says drift must fail loudly.
- Nulls are dropped by `_pick` unless in `_KEEP_NULL`; effort None would be omitted (consistent with AC5).
- Workflow stored model already has `effort`, `disabled_context_tools` and `top_p`-less; `disabled_context_tools` is also absent from ENVELOPE_FIELDS, so the stored-but-not-exported precedent exists.

### Task Statements Checked Against the Code
- "AssistantSpec ~L127, `_scalar_fields` ~L244-274, no effort key": holds.
- "ENVELOPE_FIELDS assistant has temperature but not top_p or effort": holds.
- "tests/export/test_export_api.py::test_export_assistant_spec_covers_every_update_field, xfail(strict=True)": contradicted. No `tests/export` directory exists; no test of that name or any xfail in iac_export tests. Nearest: per-datasource `test_*_spec_covers_every_update_field` in `tests/codemie/service/iac_export/exporters/datasource/test_datasource.py:136-252`; none for assistant.
- AC2 adding effort to ENVELOPE_FIELDS: keeps in place the schema-equality test `test_workflow_field_tables_match_the_envelope_schema` (envelope/test_envelope_conformance.py:~113-115), which compares ENVELOPE_FIELDS["assistant"] with the committed schema's WorkflowAssistant properties (currently without effort).

### Consumers of Changed Contracts
- `AssistantSpec`: golden `tests/codemie/service/iac_export/exporters/assistant_golden.json` (test_assistant.py:119 `test_export_matches_golden`) and `assert_conforms` (envelope/conformance.py) validate against envelope_schema.json (additionalProperties false) — an `effort` key in a spec would fail conformance until the schema has it.
- `ENVELOPE_FIELDS`: `exported_fields`/`_pick` in workflow_converter.py; tests `test_workflow_converter.py:20,151`; `exporters/test_workflow.py` and `workflow_golden.json`; envelope conformance test above.
- Import side: not searched in this repo (envelope/codemie_iac is installed package; its handling of `effort` unverified; local poetry env lacked urllib3 so the package could not be introspected).

### Architecture and Layers Affected
Service layer: iac_export exporters (assistant, workflow) and workflow_converter; test-side envelope schema fixture.

### Integration Points
codemie_iac envelope package (external schema, mirrored in envelope_schema.json); Assistant ORM/REST models.

### Patterns and Conventions
Pydantic spec model + `_scalar_fields` dict; field tables mirrored from envelope; goldens in `tests/.../exporters/*_golden.json`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists (AGENTS.md index); no iac_export-specific guide was read. Not checked further.

### Architectural Decisions
Only the inline comment on ENVELOPE_FIELDS (schema parity).

### Derived Conventions
Exporter fields added in lockstep with envelope schema (see test_fields_the_envelope_now_carries_are_exported, test_assistant.py:202).

---

## 4. Testing Landscape

### Existing Coverage
`tests/codemie/service/iac_export/exporters/test_assistant.py` (golden, field presence), `test_workflow.py`, `test_workflow_converter.py`, `envelope/test_envelope_conformance.py`.

### Testing Framework and Patterns
pytest; golden JSON files; `_assistant()` / `_export()` helpers in test_assistant.py.

### Coverage Gaps
No test mentions `effort` in iac_export. No assistant "covers every update field" test exists.

---

## 5. Configuration and Environment

No env vars or flags relate to this area. Schema regeneration script depends on installed codemie_iac version (pyproject pins `codemie-sdk-python ^0.1.159`).

---

## 6. Risk Indicators

- Speculative: adding `effort` to ENVELOPE_FIELDS and AssistantSpec will fail the envelope conformance tests and golden conformance unless envelope_schema.json carries `effort`; the committed schema is generated from the installed codemie_iac, which may not yet support effort (unverified).
- Speculative: if the envelope rejects unknown fields on import, exporting effort may break import for older envelope versions.
- AC4's test and xfail marker do not exist in this repo (see Section 2 statements).
- AC2 keeps the schema-parity test in place (see Task Statements).
- `top_p` absent from workflow assistant entries is outside the AC but noted in the ticket.

---

## 7. Summary for Complexity Assessment

Change surface in source is small: two files (exporters/assistant.py, workflow_converter.py), one field each. The stored models already carry `effort`, so no model or migration work was observed.

The notable constraint is the test-side envelope schema fixture, which mirrors the external codemie_iac package and is compared against both ENVELOPE_FIELDS and generated documents; it currently lacks `effort`. Whether the installed package supports effort could not be verified. Tests: good coverage with goldens, none for effort; the named test and xfail do not exist.

---

## 8. External References

None named by the task (tickets listed under Related were not resolvable from the filesystem).
