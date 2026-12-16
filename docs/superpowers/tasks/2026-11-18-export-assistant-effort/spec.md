# EPMCDME-17431: export `effort` for assistants and workflow assistants

## Problem

An assistant saved with `effort` (e.g. `low`) exports without it (`GET /v1/export/assistant/<id>`), so re-import loses it. Workflow exports drop it too, because `ENVELOPE_FIELDS["assistant"]` filters stored workflow-assistant entries to a fixed list (src/codemie/service/iac_export/workflow_converter.py:32-46, `exported_fields`/`_pick`). The stored models already carry `effort` (`WorkflowAssistant.effort`, workflow_models.py:61; assistant.py:351 and others), so this is an export-side gap only.

## Status: blocked on codemie-sdk and codemie-cdk releases

`ENVELOPE_FIELDS` and `AssistantSpec` must stay equal to the envelope schema of the external codemie-cdk-python package (repo codemie-cdk; renamed from codemie-iac-python in codemie-cdk PR #33). The committed mirror (tests/codemie/service/iac_export/envelope/envelope_schema.json) has no `effort` in `specs.assistant` or `WorkflowAssistant`, and `additionalProperties` is false. Shipping `effort` before the schema carries it breaks `assert_conforms`, `test_export_matches_golden` and `test_workflow_field_tables_match_the_envelope_schema`, and a package without `effort` would reject an exported document that has it.

The dependency chain, verified by the user against library sources:

- **Workflow assistant lives in codemie-sdk.** codemie-cdk embeds the SDK's `WorkflowDefinition` unchanged (codemie-cdk `iac/codemie-iac-python/src/codemie_iac/specs/workflow.py:19`: `from codemie_sdk.builders.workflow.definition import WorkflowDefinition`; our comment at workflow_converter.py:30 says the same). In the SDK, `WorkflowAssistant` has `temperature` but no `effort`, and uses `ConfigDict(frozen=True, extra="forbid")`. Source: https://github.com/codemie-ai/codemie-sdk/blob/main/sdk/codemie-python/src/codemie_sdk/builders/workflow/definition.py (L46, L108-117; same in the 0.1.717 wheel).
- **Assistant `effort` is in the SDK since 0.1.717**, in `AssistantRequestBase` (so `AssistantCreateRequest` and `AssistantUpdateRequest`, models/assistant.py:407) and in `Assistant` (L329). 0.1.713 to 0.1.716 do not have it. Commit 10b31f060c "feat(python): add effort parameter to LLM features and assistant models (#86)": https://github.com/codemie-ai/codemie-sdk/commit/10b31f060c48cc5e246ac6aa6e7e446c8667b7d0 ; release https://pypi.org/project/codemie-sdk-python/0.1.717/
- **codemie-cdk pins codemie-sdk-python = "0.1.713"**: https://github.com/codemie-ai/codemie-cdk/blob/25e0023b5af3958df7628988847b0a4d47d53439/iac/codemie-iac-python/pyproject.toml#L11 . Its `AssistantSpec` has `extra="forbid"` and no `effort`, and `from_entity` copies `temperature` and `top_p` but not `effort` (src/codemie_iac/specs/assistant.py L427-486: `extra="forbid"` L438, `temperature`/`top_p` L454-455, `from_entity` L470). Source: https://github.com/codemie-ai/codemie-cdk/blob/25e0023b5af3958df7628988847b0a4d47d53439/iac/codemie-iac-python/src/codemie_iac/specs/assistant.py#L427-L486 . Apply dumps the spec into the SDK request (`_spec_body`, L187-190; `create_cls=AssistantCreateRequest` / `update_cls=AssistantUpdateRequest`, L772-773), so once the spec carries `effort` it reaches the SDK request.

This repo has no dependency on these packages (see the docstring of regenerate_envelope_schema.py). pyproject.toml and poetry.lock are not touched.

### Sources

Neither package publishes a README documenting its field lists; the evidence above is pinned to source at a commit, plus the PyPI release pages. Release process, for reference:

- https://github.com/codemie-ai/codemie-sdk/blob/main/docs/RELEASING.md (tag `python-vX.Y.Z`)
- https://github.com/codemie-ai/codemie-cdk/blob/main/docs/RELEASING.md (tag `cdk-python-vX.Y.Z`)
- https://github.com/codemie-ai/codemie-cdk/blob/main/CONTRIBUTING.md (fork PR, one approval from a writer, no ticket keys in the tree)

### Prerequisites

In codemie-sdk:

- Add `effort: EffortLevel | None = None` to `WorkflowAssistant` (`EffortLevel` from `codemie_sdk.models.llm`; values low, medium, high, xhigh, max).
- Release.

In codemie-cdk (needs the SDK release above):

- Merge cdk PR #28 (`disabled_context_tools`) first. Without it, regenerating the schema drops `disabled_context_tools`, which the committed schema already carries.
- Bump the codemie-sdk-python pin to that release (at least 0.1.717).
- Add `effort` to `AssistantSpec` and to `from_entity`.
- Add a round-trip test for the assistant and for the workflow assistant: `effort` survives both directions (request to spec, spec to request on apply).
- Release codemie-cdk-python.

The prerequisites count as met only when both releases are **published on PyPI** — a merge to main releases nothing; a maintainer must publish a GitHub Release — and the cdk round-trip test passes. The released SDK and cdk versions and the PR links are recorded in the MR description. Import-side work in this repo stays a non-goal.

### Order of work

1. codemie-sdk: `WorkflowAssistant.effort`, release.
2. codemie-cdk: PR #28 merged; then the effort PR (bump the SDK pin, add `effort` to `AssistantSpec` and `from_entity`, round-trip tests) merged and codemie-cdk-python released.
3. This repo: in a separate venv, install that release and regenerate envelope_schema.json with regenerate_envelope_schema.py (the script currently imports `codemie_iac`; follow the package's module name if it changed). Never hand-edit the schema. Record the `_generated_from` commit. Review the diff: it adds `effort` to `specs.assistant` and `WorkflowAssistant`, plus whatever else the release carries (see criterion 6); `disabled_context_tools` must remain.
4. This repo: the exporter and `ENVELOPE_FIELDS` changes, tests and goldens below, with `override_task` in its own commit.
5. Before the MR: regenerate once more from the released packages, rerun `tests/codemie/service/iac_export`, and list `override_task` in the MR description. A locally regenerated schema used for verification is never committed.

### Import compatibility

The envelope rejects unknown properties. A package version without `effort` that imports a document containing it would fail validation, so `effort` must not ship in the export until the importing package version carries it, which the order of work enforces. Old documents without `effort` stay valid, since the field is optional. Assistants with `effort` None omit the key.

## Changes (after the prerequisites)

- Add `effort` to `AssistantSpec` (exporters/assistant.py ~L127) and to `_scalar_fields` (~L244-274), beside `temperature` and `top_p`. `Assistant.effort` is an `EffortLevel` enum; the exported value is the plain string (e.g. `"low"`), converted with `.value` as `enabled_builtin_subagents` already does. None is omitted.
- Add `effort` to `ENVELOPE_FIELDS["assistant"]`, beside `temperature`.
- Update `assistant_golden.json` and `workflow_golden.json` to include `effort` as a plain string.
- Add `override_task` to `ENVELOPE_FIELDS["next"]`, in its own commit, with a workflow export test and any golden change the run shows. This is not a scope expansion: the SDK's `WorkflowNextState` has had `override_task` since 0.1.713 or earlier and our model stores it (workflow_models.py:207), but the committed schema was hand-edited (commit 1988c8e265) instead of regenerated, so the drift was never caught. Regenerating the schema exposes it (`test_workflow_field_tables_match_the_envelope_schema[next]` fails), and the parity test cannot pass without the fix.
- The schema is regenerated, never hand-edited. The conformance tests are not weakened.

## Acceptance criteria

1. An assistant with `effort="low"` exports with `effort: "low"` (a plain string, not an enum repr) in its spec and in the golden.
2. A workflow assistant entry with `effort` keeps it through workflow export, as a plain string.
3. An assistant or workflow assistant with `effort` None exports without the key and without errors. `temperature` and `top_p` output is unchanged.
4. New test `test_export_assistant_spec_covers_every_update_field` in tests/codemie/service/iac_export/exporters/test_assistant.py, modelled on the datasource tests (exporters/datasource/test_datasource.py:136-252). Every assistant update-request field is either in `AssistantSpec` or explicitly excluded, with the reason written in the test. `effort` is in `AssistantSpec` and not in the exclusion list. No xfail. The named test and tests/export do not exist in this repo, so this replaces them.
5. Tests: (a) assistant export with `effort="low"`; (b) workflow export keeps `effort`; (c) `effort` None case per criterion 3; (d) both golden files updated. Re-import survival is shown by the codemie-cdk tests named in the prerequisites, not here.
6. `envelope_schema.json` is regenerated from the released codemie-cdk-python; every field it carries is either exported or consciously excluded, and the conformance tests pass. Regeneration brings more than `effort` (new `WorkflowDefinition` engine fields, `override_task`, nullable defaults for `interactive_enabled`, `skill_ids` and `svn.branch`), so the diff is reviewed, not asserted to be `effort`-only. `disabled_context_tools` must still be present in `specs.assistant` after regeneration (it exists only there, in no workflow `$defs` entry). The released SDK and cdk versions and PR links are recorded in the MR.
7. Existing conformance, golden and parity tests pass against the regenerated schema.
8. `ENVELOPE_FIELDS["next"]` carries `override_task`, and a workflow export test shows it is carried. It is committed separately from the `effort` commits (see Changes).

## Non-goals

- Hand-editing envelope_schema.json, or weakening or skipping the conformance, golden or parity tests.
- Adding or bumping a codemie-sdk-python or codemie-cdk-python dependency in pyproject.toml or poetry.lock.
- Adding `top_p` to `ENVELOPE_FIELDS["assistant"]`, and a `WorkflowAssistant` field-coverage test that would catch gaps like it. Neither is in the ticket's acceptance criteria; out of scope for this bug. Suggest both as a follow-up in the MR description.
- Exporting other stored-but-unexported workflow fields such as `disabled_context_tools`.
- Changes to stored models, migrations, or import-side work in this repo.
- Shipping the export change before the SDK and cdk releases.

## Decisions

- Regenerate the schema from a released codemie-cdk-python over hand-editing the fixture — user
- Ship `effort` only after the codemie-sdk and codemie-cdk releases over shipping first behind the old schema — user
- Keep `top_p` and a workflow-field coverage test out of scope, as a follow-up suggestion in the MR, over adding them to this ticket — user
- Add a new assistant coverage test over dropping AC4 — user
- Regenerate in a separate venv over adding a package dependency to this repo — user
- Fix the `override_task` drift in this ticket, in a separate commit, because regeneration exposes it and the parity test cannot pass without it, over leaving the parity test red — user
- AC6 is "every schema field exported or consciously excluded", not "diff adds only effort", because regeneration brings other fields — user
- Prerequisites are met only by releases carrying `effort` in both directions and cdk round-trip tests, over trusting the export-side check alone — user, answers AR-1
- Export `effort` as its plain string value over the enum object — user
- Omit `effort` when None over exporting an explicit null: consistent with `_pick` dropping nulls (workflow_converter.py).
