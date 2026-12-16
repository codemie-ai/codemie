# EPMCDME-17431: Export `effort` for assistants and workflow assistants — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `GET /v1/export/assistant/<id>` and workflow exports carry `effort` (plain string, e.g. `"low"`) whenever the stored assistant sets it; workflow `next` entries carry `override_task`.

**Architecture:** Existing field tables learn new fields: `AssistantSpec` + `_scalar_fields` (assistant exporter) and `ENVELOPE_FIELDS["assistant"]` / `ENVELOPE_FIELDS["next"]` (workflow converter). A new assistant coverage test (modelled on the datasource ones) pins that every `AssistantRequest` field is exported or deliberately excluded. No new mechanism, model or migration.

**Tech Stack:** Python 3.12, Pydantic, pytest, Poetry.

**Spec:** `docs/superpowers/tasks/2026-11-18-export-assistant-effort/spec.md`

## Global Constraints

- **Prerequisite gate (not an implementation task):** `tests/codemie/service/iac_export/envelope/envelope_schema.json` must be regenerated from the released packages (order: SDK release with `effort` -> cdk PR #28 merged -> cdk effort PR merged and released -> regenerate), by the user, in a separate venv, with `tests/codemie/service/iac_export/envelope/regenerate_envelope_schema.py`. **Never hand-edit the schema. Never weaken `assert_conforms`, the golden test or `test_workflow_field_tables_match_the_envelope_schema`.** A schema regenerated locally for verification (from unreleased branches) may be present in the working tree: it is **never committed** (do not `git add` `envelope_schema.json`).
- **Checks.** Run them before the task that names them; each exits 0 when met. If a check fails, stop and return `needs_input` (blocked on the releases/regeneration). Task 1 and Task 2's test need no schema.

  ```
  # A: effort in specs.assistant            (Task 3)
  poetry run python -I -c "import json,sys; s=json.load(open('tests/codemie/service/iac_export/envelope/envelope_schema.json'))['specs']; sys.exit(0 if 'effort' in s['assistant']['properties'] else 1)"
  # B: effort in WorkflowAssistant          (Task 4)
  poetry run python -I -c "import json,sys; s=json.load(open('tests/codemie/service/iac_export/envelope/envelope_schema.json'))['specs']; sys.exit(0 if 'effort' in s['workflow']['\$defs']['WorkflowAssistant']['properties'] else 1)"
  # C: override_task in WorkflowNextState   (Task 2)
  poetry run python -I -c "import json,sys; s=json.load(open('tests/codemie/service/iac_export/envelope/envelope_schema.json'))['specs']; sys.exit(0 if 'override_task' in s['workflow']['\$defs']['WorkflowNextState']['properties'] else 1)"
  # D: disabled_context_tools still present in specs.assistant (Tasks 3 and 4)
  poetry run python -I -c "import json,sys; s=json.load(open('tests/codemie/service/iac_export/envelope/envelope_schema.json'))['specs']; sys.exit(0 if 'disabled_context_tools' in s['assistant']['properties'] else 1)"
  ```

  (The workflow path is the one `test_envelope_conformance.py:114` uses. If `specs.assistant` holds a `$ref` instead of `properties`, follow it.)
- Do not touch `pyproject.toml` or `poetry.lock` (this repo has no dependency on codemie-sdk/cdk).
- `effort` is exported as its plain string value (`.value` of `codemie.configs.llm_effort.EffortLevel`), never the enum object; `None` omits the key (consistent with `_pick` dropping nulls).
- `temperature` and `top_p` output stays unchanged. `top_p` is NOT added to `ENVELOPE_FIELDS["assistant"]` (out of scope; MR note only).
- Commit subjects start with `EPMCDME-17431:` (git-workflow guide). Each task ends with one commit; **`override_task` (Task 2) is its own commit, separate from the `effort` commits.**
- **Expected state of the parity tests while working.** With a regenerated schema, `test_workflow_field_tables_match_the_envelope_schema[next]` is red until Task 2, and `[assistant]` is red until Task 4. Baseline with the verification schema and no backend change: 269 passed, 2 failed (`[assistant]`: missing `effort`; `[next]`: missing `override_task`). Each task's full-conformance run must show only the failures that later tasks fix.

## Review Focus

- Assistant with `effort=None`: key absent, no error, `temperature`/`top_p` unchanged (Task 3 test).
- Exported value is the string `"low"`, not `EffortLevel.LOW` / `"EffortLevel.LOW"` (Task 3 test asserts `== "low"` on the JSON round trip).
- Workflow YAML assistant entry without `effort`: no `effort` key appears, entry otherwise identical (Task 4 test).
- `override_task` default `False` is not dropped by `_pick`, so it may appear in every `next` entry of the golden: verify by running the tests, do not assume (Task 2).
- Every `AssistantRequest` field is either exported or listed with a written reason, so a future request field cannot be dropped silently (Task 1).

---

### Task 1: Assistant coverage test

**Files:**
- Modify: `tests/codemie/service/iac_export/exporters/test_assistant.py`

**Interfaces:**
- Produces: `test_export_assistant_spec_covers_every_update_field` and the module constant `NOT_EXPORTED_REQUEST_FIELDS: dict[str, str]` (field name -> written reason).
- Consumes: `AssistantRequest` (`codemie.rest_api.models.assistant`, the create/update request, `effort` at line 351), `AssistantSpec` (`codemie.service.iac_export.exporters.assistant`), `_export()` / `_assistant()` helpers already in the test module.

Test-first: yes — `test_export_assistant_spec_covers_every_update_field` fails with `['effort']` missing from the exported spec, until Task 3 lands.

- [ ] **Step 1: Write the test, modelled on `exporters/datasource/test_datasource.py:65-72, 136-152`.** Build `NOT_EXPORTED_REQUEST_FIELDS` by listing every `AssistantRequest.model_fields` name that is not in `AssistantSpec.model_fields` (find them by comparing the two sets once with `poetry run python -I`), each with a one-line reason (likely candidates, verify: `image_generation_model`, `agent_mode`, `plan_prompt`, `smart_tool_selection_enabled`, `hide_tool_outputs`, `bedrock`, `bedrock_agentcore_runtime`, `type`, `agent_card`, `custom_metadata`, `source_assistant_id`, `guardrail_assignments`, `skip_integration_validation`; the existing `test_fields_the_envelope_cannot_carry_are_not_exported` already treats `custom_metadata`, `plan_prompt`, `skills` as envelope-unsupported). `effort` must NOT be in the dict. The test asserts: `spec = json.loads(to_canonical_bytes(_export(assistant)))["spec"]`; `required = set(AssistantRequest.model_fields) - set(NOT_EXPORTED_REQUEST_FIELDS)`; `assert required <= set(spec)`, where `assistant` is a fully populated one (set `effort=EffortLevel.LOW`, `temperature`, `top_p` and any other optional field the assertion needs on the `_assistant()` copy first, so fields exported only when set are present). Comment that `effort` is deliberately not excluded.
- [ ] **Step 2: Run it and confirm it fails only on `effort`.** Run: `poetry run pytest tests/codemie/service/iac_export/exporters/test_assistant.py::test_export_assistant_spec_covers_every_update_field -v`. Expected: FAIL with the missing-fields list `['effort']`. If other fields are listed, add them to `NOT_EXPORTED_REQUEST_FIELDS` with a reason (or populate them in the test assistant) until `effort` is the only miss.
- [ ] **Step 3: Do not commit yet** (red by design); it is committed with Task 3: `git add tests/codemie/service/iac_export/exporters/test_assistant.py` happens there.

---

### Task 2: Carry `override_task` in workflow `next` entries (separate commit)

**Files:**
- Modify: `src/codemie/service/iac_export/workflow_converter.py` (`ENVELOPE_FIELDS["next"]`, L101-)
- Modify: `tests/codemie/service/iac_export/exporters/test_workflow.py`
- Modify (if the run shows a change): `tests/codemie/service/iac_export/exporters/workflow_golden.json`

**Interfaces:**
- Consumes: check C (`override_task` in `WorkflowNextState` of the regenerated schema); our stored model carries `override_task` (workflow_models.py:207).
- Produces: `"override_task"` in `ENVELOPE_FIELDS["next"]`.

Why this is here: the SDK's `WorkflowNextState` has had `override_task` since 0.1.713 or earlier and our model stores it, but the committed schema was hand-edited (commit 1988c8e265) instead of regenerated, so the drift was never caught. Regeneration exposes it. It is not a scope expansion, and it is committed on its own.

Test-first: yes — `test_workflow_next_override_task_is_exported`: a workflow whose YAML state has `next: {state_id: end, override_task: true}` exports `override_task` as `True` in that entry; and `test_workflow_field_tables_match_the_envelope_schema[next]` (existing, `tests/codemie/service/iac_export/envelope/test_envelope_conformance.py:113`) goes from red to green.

- [ ] **Step 1: Check C.** Run check C from Global Constraints. If it exits non-zero, stop with `needs_input`.
- [ ] **Step 2: Write the test** in `test_workflow.py`, in the style of `test_workflow_fields_the_envelope_models_are_exported_and_the_rest_are_not`: add `override_task: true` to the `next` of state `s1` in `YAML_CONFIG` (keep it in a form the existing tests still use) and assert it in the exported `spec["workflow"]`.
- [ ] **Step 3: Run** `poetry run pytest tests/codemie/service/iac_export/exporters/test_workflow.py tests/codemie/service/iac_export/envelope/test_envelope_conformance.py -v`. Expected: the new test and `[next]` FAIL (`[assistant]` also fails until Task 4).
- [ ] **Step 4: Implement:** add `"override_task"` to `ENVELOPE_FIELDS["next"]`. Nothing else in `workflow_converter.py` changes.
- [ ] **Step 5: Run the same command and check the golden.** Do not assume whether the default `False` appears in every `next` entry: if `test_export_matches_golden` fails, update `workflow_golden.json` from the test's export and review that the diff only adds `override_task`.
- [ ] **Step 6: Run** `poetry run pytest tests/codemie/service/iac_export/exporters/test_workflow.py tests/codemie/service/iac_export/envelope/test_envelope_conformance.py -v`. Expected: all PASS except `[assistant]` of the parity test (fixed by Task 4).
- [ ] **Step 7: Commit (own commit):** `git add src/codemie/service/iac_export/workflow_converter.py tests/codemie/service/iac_export/exporters/test_workflow.py tests/codemie/service/iac_export/exporters/workflow_golden.json && git commit -m "EPMCDME-17431: Carry override_task in workflow next entries"`.

---

### Task 3: Export `effort` from the assistant exporter

**Files:**
- Modify: `src/codemie/service/iac_export/exporters/assistant.py` (`AssistantSpec` ~L127, `_scalar_fields` ~L259)
- Modify: `tests/codemie/service/iac_export/exporters/test_assistant.py`
- Modify: `tests/codemie/service/iac_export/exporters/assistant_golden.json`

**Interfaces:**
- Consumes: Task 1's coverage test; checks A and D.
- Produces: `AssistantSpec.effort: str | None = None`; `_scalar_fields(a)["effort"] = a.effort.value if a.effort else None`.

Test-first: yes — (a) `test_assistant_effort_is_exported_as_a_plain_string`: assistant with `effort=EffortLevel.LOW` exports `spec["effort"] == "low"` (a `str`) and `assert_conforms(document)` passes; (b) `test_assistant_without_effort_omits_the_key`: `effort=None` -> `"effort" not in spec`, no error, `spec["temperature"]` and `spec["top_p"]` equal the values set on the assistant; (c) the Task 1 coverage test turns green; (d) `test_export_matches_golden` fails until the golden carries `effort`.

- [ ] **Step 1: Check A and D** (Global Constraints). If either exits non-zero, stop with `needs_input` ("schema not regenerated or lost disabled_context_tools; blocked on the releases / cdk PR #28").
- [ ] **Step 2: Write tests (a) and (b)** in `test_assistant.py`, using `_assistant()` + `_export(assistant)` like `test_fields_the_envelope_now_carries_are_exported`, `from codemie.configs.llm_effort import EffortLevel`. Give the base `_assistant()` fixture `effort=EffortLevel.LOW` so the golden carries it, and construct the `None` case by setting `assistant.effort = None` for test (b).
- [ ] **Step 3: Run** `poetry run pytest tests/codemie/service/iac_export/exporters/test_assistant.py -v`. Expected: (a), the coverage test and the golden test FAIL; (b) may already pass.
- [ ] **Step 4: Implement.** In `AssistantSpec` add `effort: str | None = None` right after `top_p`. In `_scalar_fields` add `"effort": a.effort.value if a.effort else None,` right after `"top_p"`. Do not add an enum to the spec; the export document stays JSON-plain.
- [ ] **Step 5: Update `assistant_golden.json`** from the test's export (canonical JSON of `_export()`, reviewed): the diff must add only `"effort": "low"` to `spec`.
- [ ] **Step 6: Run** `poetry run pytest tests/codemie/service/iac_export/exporters/test_assistant.py tests/codemie/service/iac_export/envelope/test_envelope_conformance.py -v` (the conformance file in full). Expected: all PASS except `test_workflow_field_tables_match_the_envelope_schema[assistant]` (fixed by Task 4).
- [ ] **Step 7: Commit (includes Task 1's test):** `git add src/codemie/service/iac_export/exporters/assistant.py tests/codemie/service/iac_export/exporters/test_assistant.py tests/codemie/service/iac_export/exporters/assistant_golden.json && git commit -m "EPMCDME-17431: Export assistant effort"`.

---

### Task 4: Keep `effort` in workflow export

**Files:**
- Modify: `src/codemie/service/iac_export/workflow_converter.py` (`ENVELOPE_FIELDS["assistant"]`, L32-46)
- Modify: `tests/codemie/service/iac_export/exporters/test_workflow.py`
- Modify: `tests/codemie/service/iac_export/exporters/workflow_golden.json`

**Interfaces:**
- Consumes: checks B and D (`effort` in `WorkflowAssistant`; `disabled_context_tools` still in `specs.assistant`).
- Produces: `"effort"` in `ENVELOPE_FIELDS["assistant"]` directly after `"temperature"`.

Test-first: yes — (a) `test_workflow_assistant_effort_survives_export`: a workflow whose YAML assistant has `effort: low` exports `spec["workflow"]["assistants"]["a2"]["effort"] == "low"`; (b) `test_workflow_assistant_without_effort_has_no_effort_key`: assistant `a1` (no effort) has no `effort` key; (c) `test_workflow_field_tables_match_the_envelope_schema[assistant]` (existing, `tests/codemie/service/iac_export/envelope/test_envelope_conformance.py:113`) and `test_export_matches_golden` fail until the table and golden carry `effort`.

- [ ] **Step 1: Check B and D** (Global Constraints). If either exits non-zero, stop with `needs_input` (blocked on the codemie-sdk release and schema regeneration).
- [ ] **Step 2: Write tests (a) and (b)** in `test_workflow.py`: add `"effort": "low"` to the `a2` entry of `YAML_CONFIG` (keep `a1` without it) so the golden and (a)/(b) share the fixture.
- [ ] **Step 3: Run** `poetry run pytest tests/codemie/service/iac_export/exporters/test_workflow.py tests/codemie/service/iac_export/envelope/test_envelope_conformance.py -v`. Expected: (a), the golden test and `[assistant]` of the parity test FAIL.
- [ ] **Step 4: Implement:** add `"effort"` after `"temperature"` in `ENVELOPE_FIELDS["assistant"]`.
- [ ] **Step 5: Update `workflow_golden.json`** from the test's export; the diff must add only `"effort": "low"` to assistant `a2`.
- [ ] **Step 6: Run** the same command (`test_envelope_conformance.py` in full), then `poetry run pytest tests/codemie/service/iac_export -v`. Expected: all PASS.
- [ ] **Step 7: Commit:** `git add src/codemie/service/iac_export/workflow_converter.py tests/codemie/service/iac_export/exporters/test_workflow.py tests/codemie/service/iac_export/exporters/workflow_golden.json && git commit -m "EPMCDME-17431: Keep assistant effort in workflow export"`.

---

## Final step before the MR (user)

Regenerate `envelope_schema.json` from the **released** codemie-cdk-python with `regenerate_envelope_schema.py` in a separate venv, rerun `poetry run pytest tests/codemie/service/iac_export`, and commit the regenerated schema (the locally regenerated verification schema is never committed). The MR description lists: the released SDK and cdk versions and PR links, `override_task` (fixed because regeneration exposed pre-existing drift, commit 1988c8e265 hand-edited the schema), and the follow-up suggestions (`top_p` in the workflow entry; a `WorkflowAssistant` field-coverage test).

## Spec coverage

| Spec criterion | Task |
|---|---|
| 1 assistant `effort="low"` exported as plain string, in golden | Task 3 (a), golden |
| 2 workflow assistant entry keeps `effort` | Task 4 (a), golden |
| 3 `None` exports without key, `temperature`/`top_p` unchanged | Task 3 (b), Task 4 (b) |
| 4 `test_export_assistant_spec_covers_every_update_field`, no xfail | Task 1 |
| 5 tests + both goldens | Tasks 2-4 |
| 6 schema regenerated from release; every field exported or excluded; conformance passes; `disabled_context_tools` kept | Prerequisite (user), checks A-D, Tasks 2-4 Step 6, final step |
| 7 conformance/golden/parity tests pass | Tasks 2-4 Step 6 |
| 8 `override_task` in `ENVELOPE_FIELDS["next"]`, tested, separate commit | Task 2 |

**Out of this plan (user, before Task 2/3/4):** release codemie-sdk (`WorkflowAssistant.effort`); merge cdk PR #28; merge and release the cdk effort PR (SDK pin bump, `AssistantSpec`/`from_entity` `effort`, round-trip tests); regenerate the schema (a local verification schema is enough to develop against, never committed).
