# EPMCDME-16952: GitHub App Git Credential Validation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stop `CredentialValidator._check_internal_toolkit_credentials` from rejecting GitHub App-based Git integrations as "missing" on workflow save and assistant save.

**Architecture:** Widen the single Git-credential validity expression at `credential_validator.py:173` to also accept `private_key` + `app_id` (GitHub App auth), alongside the existing `token` (PAT) check. No new abstraction, no schema change — both the workflow-save and assistant-save paths read this one method's `ValidationResult`, so one change covers both.

**Tech Stack:** Python, pytest, `unittest.mock`.

**Spec:** Requirements supplied inline (ticket EPMCDME-16952); no `spec.md` for this task. Technical research: `docs/superpowers/tasks/2026-11-06-epmcdme-16952-github-app-credential-validation/technical-analysis.md`.

## Global Constraints

- No schema, migration, or API contract changes.
- No frontend/UI changes.
- Change confined to the one boolean expression in `credential_validator.py` plus its test coverage — do not touch `assistant_integration_validator.py`, `resources.py`, or the `Credentials` model.
- Keep the fix as an inline boolean expression (matching the Plugin branch's style at line 184) — do not introduce a helper/strategy abstraction.
- Commit per task using the repository's existing convention.

## Review Focus

- A `Mock()` attribute that is never explicitly set reads as truthy, not `None` — any new or edited test case must explicitly set every one of `url`, `token`, `private_key`, `app_id` it cares about, or it silently passes for the wrong reason.
- The pre-existing `git_with_incomplete_credentials` case must still assert `expected_valid is False` after the fix — it is the regression guard against widening the check too far.
- A GitHub App credential has `token` unset/`None` but `private_key` and `app_id` both set — the new case must assert this combination now yields `is_valid is True`.
- A *partial* GitHub App credential (`private_key` set, `app_id` missing, or vice versa) must still yield `is_valid is False` — the suggested fix's `creds.private_key and creds.app_id` requires both, and nothing currently tests the half-set case.
- A PAT credential (`token` set, `private_key`/`app_id` unset) must still yield `is_valid is True` — this is the existing `git_with_valid_credentials` case; confirm it still passes unchanged, since AC3 depends on it.
- `creds.url` falsy (e.g. the empty sentinel `Credentials(url="", ...)` from `SettingsService.get_git_creds` on a full miss) must still yield `is_valid is False` regardless of the other fields — this is AC4's "no valid integration" guarantee and is already covered by `git_without_credentials`; do not let the widened expression accidentally bypass the `creds.url` guard.

## Acceptance criteria

- [ ] AC1/AC2: A Git integration with only `url` + `private_key` + `app_id` (no `token`) is treated as valid by `_check_internal_toolkit_credentials`.
- [ ] AC3: A Git integration with `url` + `token` (PAT, no `private_key`/`app_id`) is still treated as valid.
- [ ] AC4: A Git integration missing both `token` and (`private_key` + `app_id`), missing `url`, or holding only one of `private_key`/`app_id` (partial GitHub App credentials), is still treated as invalid.
- [ ] AC5: `test_credential_validator.py`'s `test_internal_toolkit_validation` parametrized suite covers all cases above — PAT valid, GitHub App valid, GitHub App partial (invalid), incomplete (invalid), no credentials (invalid) — via new/edited cases, following its existing `Mock()` pattern.
- [ ] AC6: No separate change needed for EPMCDME-13395 — both the assistant-save and workflow-save paths call the single method fixed here (true by construction; no task required).

---

### Task 1: Accept GitHub App credentials in Git credential validation

**Files:**
- Modify: `src/codemie/service/assistant/credential_validator.py:173`
- Test: `tests/codemie/service/assistant/test_credential_validator.py:159-219` (`test_internal_toolkit_validation`)

**Interfaces:**
- Consumes: nothing new — `Credentials` (`src/codemie/rest_api/models/settings.py:57-99`) already exposes `url`, `token`, `private_key`, `app_id`, mutually exclusive between PAT and GitHub App per its `validate_authentication` model validator.
- Produces: no interface change. `_check_internal_toolkit_credentials` still returns `ValidationResult(is_valid=..., credential_type="Git")`; only which inputs produce `is_valid=True` changes. Callers (`AssistantIntegrationValidator.validate_integrations`/`collect_missing_integrations`, `resources.py`'s `_tool_requires_missing_integration`) are unaffected and out of scope.

**Test-first: yes — extend the existing parametrize block in `test_internal_toolkit_validation` so the Git cases cover PAT credentials (valid), GitHub App credentials (valid), partial GitHub App credentials (invalid), and incomplete credentials (invalid), then confirm only the new GitHub App case fails against the current `bool(creds and creds.url and creds.token)` expression before fixing it.**

- [ ] **Step 1: Extend the parametrize table and the Mock setup in `test_internal_toolkit_validation`**

  Replace the `creds_complete` column in the parametrize signature with three explicit columns: `token, private_key, app_id` (each `None` for the Plugin rows, which don't use them). The Git rows become, at minimum:
  - `git_with_valid_credentials`: `token="test-token", private_key=None, app_id=None` → `expected_valid=True` (existing case — keep passing).
  - `git_with_github_app_credentials` (new): `token=None, private_key="test-private-key", app_id=12345` → `expected_valid=True`.
  - `git_with_partial_github_app_credentials` (new): `token=None, private_key="test-private-key", app_id=None` → `expected_valid=False`.
  - `git_with_incomplete_credentials` (existing): `token=None, private_key=None, app_id=None` → `expected_valid=False`.
  - `git_without_credentials` (existing, unchanged): `SettingsService.get_git_creds.return_value = None`.

  Update the `if toolkit == ToolSet.GIT:` branch in the test body to set `mock_creds.token`, `mock_creds.private_key`, and `mock_creds.app_id` directly from the three new parametrize columns, alongside the existing `mock_creds.url` assignment, so every Git case explicitly sets all three attributes (no attribute is left for `Mock()`'s auto-truthy default).

- [ ] **Step 2 (RED): Hand the user the verification command for the pre-fix state**

  Give the user this exact command and ask them to run it, then report back:
  `poetry run pytest tests/codemie/service/assistant/test_credential_validator.py::test_internal_toolkit_validation -v`
  Expected result to confirm with the user: only `git_with_github_app_credentials` FAILS (`is_valid` is `False`, expected `True`); every other case, including the new `git_with_partial_github_app_credentials`, already PASSES against the unmodified code.
  Wait for the user to confirm this result before continuing to Step 3.

- [ ] **Step 3: Widen the Git validity expression in `src/codemie/service/assistant/credential_validator.py:173`**

  Change the line to:
  ```python
  is_valid = bool(creds and creds.url and (creds.token or (creds.private_key and creds.app_id)))
  ```
  No other line in the GIT branch (164-175) changes.

- [ ] **Step 4 (GREEN): Hand the user the verification command for the post-fix state**

  Give the user this exact command and ask them to run it, then report back:
  `poetry run pytest tests/codemie/service/assistant/test_credential_validator.py::test_internal_toolkit_validation -v`
  Expected result to confirm with the user: all cases PASS — `git_with_valid_credentials` (`True`), `git_with_github_app_credentials` (`True`), `git_with_partial_github_app_credentials` (`False`), `git_with_incomplete_credentials` (`False`), `git_without_credentials` (`False`), and both Plugin cases unchanged.
  Wait for the user to confirm this result before continuing to Step 5.

- [ ] **Step 5: Commit**

  Commit per the repository's existing convention (ticket-tagged subject, per `.ai-run/guides/standards/git-workflow.md`).

---

## Negative-constraint pass

- "No schema, migration, or API contract changes" — honored: Task 1 touches only one expression in `credential_validator.py` and its test file; no model, migration, or router file is in scope.
- "No frontend/UI changes" — honored: no task touches any UI/frontend path.
- "Scope confined to the one boolean expression plus test coverage" — honored: Task 1 is the only task, and it changes exactly `credential_validator.py:173` plus `test_credential_validator.py`'s parametrize block; no task touches `assistant_integration_validator.py` or `resources.py`.
- "Do not special-case either caller" (from the technical analysis's risk indicators, carried over as an implicit constraint) — honored: the fix is a single shared expression with no caller-specific branch.
- "Keep it inline rather than introducing a new abstraction" — honored: Step 3 is a one-line expression change, no helper method or class introduced.
- No other "must not"/"without"/Non-goals language appears in the requirements beyond the above.
