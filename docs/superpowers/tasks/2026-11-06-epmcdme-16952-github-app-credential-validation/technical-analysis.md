# Technical Research

**Task**: credential_validator git integration github_app workflow_save
**Generated**: 2026-11-06T00:00:00Z
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-16952 — Bug: Workflow save validation rejects GitHub App Git integrations: _check_internal_toolkit_credentials requires token instead of accepting private_key and app_id.

Summary: Workflow resource validation (_check_internal_toolkit_credentials in credential_validator.py) rejects workflows that reference assistants using GitHub App-based Git integrations. The validator requires creds.url and creds.token. GitHub App integrations authenticate with private_key, app_id and installation_id and have no token, so a valid integration is reported as missing.

Description: In src/codemie/service/assistant/credential_validator.py (line 173), credentials are resolved with SettingsService.get_git_creds(...). Validity is evaluated as bool(creds and creds.url and creds.token). For GitHub App authentication creds.token is empty, so the check fails even though the project has a valid Git integration. Defect introduced by EPMCDME-11250 (commit 545b40e). Related: EPMCDME-13395 reports the same GitHub App recognition problem for assistant save validation (not workflow save) — the fix should be consistent with that.

Preconditions: project has a Git integration with auth_type: github_app (app_id, private_key, installation_id) and no PAT-based integration; an assistant in that project uses Git toolkit tools (e.g. get_pr_changes, create_pr_change_comment).

Steps to Reproduce: create github_app Git integration; create workflow referencing assistant with Git toolkit tools; deploy/save the workflow.

Expected: workflow saves successfully.
Actual: save returns 400 "Workflow Configuration error" listing the Git toolkit tools as missing integrations.

Suggested fix: is_valid = bool(creds and creds.url and (creds.token or (creds.private_key and creds.app_id)))

Acceptance criteria:
1. A workflow referencing an assistant with Git toolkit tools saves successfully when the project has only a GitHub App Git integration (app_id, private_key, installation_id).
2. The validator treats a Git integration as valid if it has url and either token, or both private_key and app_id.
3. Workflows with PAT-based Git integrations (url and token) still save successfully.
4. A workflow still returns the 400 error when no valid Git integration exists in the project.
5. Unit tests cover three cases: GitHub App credentials, PAT credentials, and missing/incomplete credentials.
6. Behavior is consistent with the fix for EPMCDME-13395 (assistant save validation).

---

## 2. Codebase Findings

### Existing Implementations

**Purpose: decide whether a Git integration's credentials are usable (the bug's core need)**
- `CredentialValidator._check_internal_toolkit_credentials`, `src/codemie/service/assistant/credential_validator.py:164-175` — for `ToolSet.GIT`, resolves `creds = SettingsService.get_git_creds(...)` and computes `is_valid = bool(creds and creds.url and creds.token)` (line 173). This is the single point this task must change. Consumers (both reach it through this one method, so a single fix is shared, confirming AC6):
  - `CredentialValidator.validate_tool_credentials` (lines 72-77), called directly by:
    - `AssistantIntegrationValidator._validate_toolkit_tools`, `src/codemie/service/assistant/assistant_integration_validator.py:281-288` — used by both `validate_integrations` (assistant create/update save path) and `collect_missing_integrations` (used by workflow save, see below). This is the EPMCDME-13395 "assistant save validation" code path.
    - `_tool_requires_missing_integration`, `src/codemie/workflows/validation/resources.py:441-453` — the workflow-save-specific check for tools addressed by `integration_alias`/automatic lookup.
  - `AssistantIntegrationValidator.collect_missing_integrations`, `assistant_integration_validator.py:85-124` — called by `_safely_collect_missing_integrations`, `src/codemie/workflows/validation/resources.py:596-600`, itself called from the workflow-save validation flow at `resources.py:491` and `:528`. This is the "workflow save" path from the ticket, and it runs through the exact same `_check_internal_toolkit_credentials`.

**Purpose: represent and distinguish PAT vs GitHub App Git credentials**
- `Credentials` model, `src/codemie/rest_api/models/settings.py:57-99` — fields `url`, `auth_type: GitAuthType` (`pat`/`github_app`/`oauth`), PAT fields `token`/`token_name`, GitHub App fields `app_id: Optional[int]`, `private_key: Optional[str]`, `installation_id: Optional[int]`. Property `is_github_app` (line 73-76) returns `self.auth_type == GitAuthType.GITHUB_APP`. `model_validator(mode='after') validate_authentication` (line 94+) enforces `_validate_pat_fields` (requires token, rejects app_id/private_key) and `_validate_github_app_fields` (requires app_id and private_key, rejects token) at storage/input time — so a stored github_app `Credentials` object is guaranteed to have `app_id` and `private_key` set and `token` empty, and a stored PAT object is guaranteed the reverse. This is the object `SettingsService.get_git_creds` returns and that `_check_internal_toolkit_credentials` reads.
- `SettingsService.get_git_creds`, `src/codemie/service/settings/settings.py:1446-1479` — resolves a `Credentials` instance via `get_config(config_class=Credentials, ...)`, with a GitLab-OAuth fallback when no PAT token is present (lines 1467-1474), and returns `Credentials(url="", token="", token_name="", auth_type="pat")` (an empty, falsy-on-token object) when nothing is found (line 1479). A `github_app`-authenticated integration is returned as-is: `url` set, `token` empty, `private_key`/`app_id` set.
- `get_github_app_token`, `src/codemie/datasource/loader/git_auth_utils.py:23-67` — the runtime consumer that actually uses `app_id`/`private_key`/`installation_id` to mint a GitHub access token via PyGithub's `GithubIntegration`, confirming these three fields are sufficient to authenticate (i.e. a `token` is not required to have a working Git integration).
- `git_loader.py:119-121,159-160` — clone-time code that branches on `creds.token` (PAT path) vs. presumably GitHub App path elsewhere in the same file; confirms `token` absence is a normal, expected state for non-PAT auth, not a sign of missing credentials.

Other touched code: none beyond what is named above — the task is confined to the one boolean expression and its direct test coverage.

### Decisions Already in the Code

- The three Git auth modes (`pat`, `github_app`, `oauth`) are modeled as mutually exclusive via `GitAuthType` and enforced by `Credentials.validate_authentication` (`settings.py:94+`): a stored credential is never partially PAT and partially GitHub App. This means the suggested fix's `creds.token or (creds.private_key and creds.app_id)` aligns with how credentials are actually persisted — there is no mixed state to special-case.
- `is_github_app` already exists as a named property on `Credentials` (`settings.py:73-76`) rather than ad hoc field checks; no caller in `credential_validator.py` currently uses it. Using it (or the equivalent `creds.private_key and creds.app_id` check) is consistent with the existing class API.
- The empty-credentials sentinel returned by `get_git_creds` on miss (`Credentials(url="", token="", ...)`, `settings.py:1479`) has empty `url`, so `creds.url` alone still guards the "no credentials at all" case for AC4 regardless of how the token/app_id branch is written.
- No existing helper in `credential_validator.py` or `Credentials` centralizes "is this credential usable" as a single boolean; the check is inlined at the call site (`credential_validator.py:173`), matching the Plugin branch's style (`bool(creds and creds.plugin_key)`, line 184).

### Task Statements Checked Against the Code

- "_check_internal_toolkit_credentials requires token instead of accepting private_key and app_id" — holds: confirmed at `credential_validator.py:173`.
- "Defect introduced by EPMCDME-11250 (commit 545b40e)" — holds: `git log` shows commit `545b40e27c` ("EPMCDME-11250: Report missing assistant integrations on workflow save") touching `assistant_integration_validator.py` and `workflows/validation/resources.py`; the `credential_validator.py` check these two modules both depend on contains the line in question.
- "Related: EPMCDME-13395 reports the same GitHub App recognition problem for assistant save validation (not workflow save) — the fix should be consistent with that" — unverified as a separate code location: no comment, commit, or test in the repository references ticket EPMCDME-13395 by ID, and no second, independent implementation of this check exists for "assistant save" — `AssistantIntegrationValidator` (used by assistant save) and the workflow save path both call the same `CredentialValidator._check_internal_toolkit_credentials`. Fixing the one method therefore fixes both call paths by construction; there is nothing distinct to keep "consistent with" beyond not special-casing either caller.
- "Suggested fix: is_valid = bool(creds and creds.url and (creds.token or (creds.private_key and creds.app_id)))" — holds against the `Credentials` model: `token`, `private_key`, `app_id` are all real `Optional` fields on `Credentials` (`settings.py:62-68`) with the mutual-exclusivity guarantee described above, so the expression is well-typed and matches how a valid stored integration looks in either mode.

### Consumers of Changed Contracts

- `_check_internal_toolkit_credentials` return value (`ValidationResult(is_valid=..., credential_type="Git")`) is consumed by: `validate_tool_credentials` (pass-through), then by `AssistantIntegrationValidator._validate_toolkit_tools` (assistant save, builds `MissingIntegration` entries) and `_tool_requires_missing_integration` (workflow save, `resources.py:453`). Both only read `is_valid`/`credential_type`; neither depends on the specific boolean expression, so widening it to accept GitHub App credentials changes no caller's contract — it only changes which tools are reported missing.
- `tests/codemie/service/assistant/test_credential_validator.py` directly asserts the current (narrower) boolean behavior: the parametrized case `"git_with_incomplete_credentials"` (lines 159-176, `creds.token=None` while `creds.url` is set) expects `expected_valid=False`. That mock sets no `private_key`/`app_id`, so under the suggested fix it is still correctly `False` (missing both token and GitHub App fields) — the existing assertion is not invalidated, but the fix must be verified against it since it is the one existing test closest to the changed line.
- No other module reads `credential_type == "Git"` conditionally on the validity boolean's derivation, and no migration/schema is touched — this is a pure logic change in one method.

### Architecture and Layers Affected

- **Service layer**: `src/codemie/service/assistant/credential_validator.py` — `CredentialValidator._check_internal_toolkit_credentials`, the sole change site.
- **Service layer (consumers, unchanged)**: `src/codemie/service/assistant/assistant_integration_validator.py` (assistant save path) and `src/codemie/workflows/validation/resources.py` (workflow save path, functions `_tool_requires_missing_integration` and `_safely_collect_missing_integrations`).
- **API layer (unchanged, context only)**: `src/codemie/rest_api/routers/workflow.py` raises `ExtendedHTTPException(code=400, message=WORKFLOW_CONFIGURATION_ERROR, ...)` (lines 187-208) when validation reports missing integrations — this is the 400 the ticket describes; no change needed here since it only surfaces what the validator decides.
- **Data/config layer (context only)**: `Credentials` model and `SettingsService.get_git_creds` in `src/codemie/service/settings/settings.py` — read, not modified.

### Integration Points

- Internal: `credential_validator.py` → `SettingsService.get_git_creds` → `get_config(Credentials, ...)` (settings resolution/storage). `credential_validator.py` ← `assistant_integration_validator.py` and ← `workflows/validation/resources.py` (both internal callers, no HTTP boundary between them).
- External: GitHub App auth itself is realized at `src/codemie/datasource/loader/git_auth_utils.py:get_github_app_token` via PyGithub's `GithubIntegration`, confirming `app_id`+`private_key`(+`installation_id`) is a complete, independently-authenticating credential set — not touched by this fix, but evidence that the suggested fix's acceptance condition is operationally correct.

### Patterns and Conventions

- Internal toolkits (`Git`, `Plugin`) are validated with inline boolean expressions per toolkit branch inside one `try/except` in `_check_internal_toolkit_credentials` (lines 164-195), not via a registry or strategy pattern — the Plugin branch (`bool(creds and creds.plugin_key)`, line 184) is the closest sibling convention to follow stylistically.
- The method already wraps all of this in `try/except Exception` and fails *open* (`is_valid=True`) on unexpected errors (lines 192-195) — "defensive programming, assume valid if we can't check" is an explicit, intentional convention stated in the surrounding comments and docstring (line 127-143), not something to alter while fixing the token/app_id logic.
- Tests for this method use `@patch(".SettingsService")` + `@patch(".ToolMetadataService")` with `Mock()` credential objects exposing only the attributes under test (e.g. `mock_creds.url`, `mock_creds.token`) — adding `mock_creds.private_key` / `mock_creds.app_id` to new/parametrized cases follows this exact existing pattern (`test_credential_validator.py:178-219`).

---

## 3. Documentation Findings

### Guides and Architecture Docs

No `.ai-run/guides/` file is specific to `credential_validator.py`; the closest relevant guides per `AGENTS.md`'s task classifier are `.ai-run/guides/development/security-patterns.md` (auth/secret handling) and `.ai-run/guides/testing/testing-patterns.md` (pytest conventions) — neither was read in full since this task is a scoped bug fix with an existing, idiomatic test file to extend.

### Architectural Decisions

No ADR or inline `DECISION:`/`ADR:` marker found near `credential_validator.py` or `Credentials`. The `GitAuthType` enum's inline comment on `OAUTH` (`settings.py:51-54`) is the only recorded design rationale nearby, explaining why GitLab OAuth is labeled distinctly from PAT despite using the same token mechanics — not directly relevant to this fix but shows the file's convention of documenting auth-mode distinctions with comments.

### Derived Conventions

Validity checks for internal toolkits are short, inline boolean expressions evaluated per auth mode, not centralized helper methods; this fix should stay inline rather than introducing a new abstraction, consistent with the file's current size and style.

---

## 4. Testing Landscape

### Existing Coverage

- `tests/codemie/service/assistant/test_credential_validator.py` — parametrized `test_internal_toolkit_validation` (lines 159-219) covers Git with valid credentials (url+token), Git with incomplete credentials (url, no token) expecting `is_valid=False`, Git with no credentials, and the Plugin equivalents. None of the current cases include `private_key`/`app_id`, so GitHub App credentials are entirely untested today — this is the exact gap AC5 asks to close.
- `tests/codemie/workflows/test_config_resources_validation.py` — covers `_tool_requires_missing_integration` and the broader workflow validation flow by mocking `CredentialValidator.validate_tool_credentials` directly (lines 714-752), so it does not exercise the token/app_id branch itself; it would not need changes for this fix but is the regression net for the workflow-save-returns-400 behavior (AC1, AC4).

### Testing Framework and Patterns

pytest with `unittest.mock.patch`/`Mock`, module-level `@patch("codemie.service.assistant.credential_validator.SettingsService")` and `@patch("...ToolMetadataService")`, `@pytest.mark.parametrize` with `ids=[...]` for readable case names — the pattern to extend for AC5's three new cases (GitHub App, PAT, missing/incomplete).

### Coverage Gaps

GitHub App credential validation (`private_key`+`app_id`, no `token`) has zero existing test coverage in `test_credential_validator.py`; this is the gap this task's AC5 directly targets.

---

## 5. Configuration and Environment

### Environment Variables

None specific to this fix; Git credential storage/retrieval goes through `SettingsService`/DB-backed settings, not environment variables.

### Configuration Files

None relevant — the `GitAuthType`/`Credentials` schema lives in application code (`settings.py`), not external config.

### Feature Flags and Deployment Concerns

None found. No feature flag gates GitHub App auth recognition in this code path.

---

## 6. Risk Indicators

- The single line at `credential_validator.py:173` is shared by both the assistant-save and workflow-save paths (see Consumers of Changed Contracts) — low risk of inconsistency between the two, but any fix must not special-case one caller over the other.
- Existing test `test_internal_toolkit_validation["git_with_incomplete_credentials"]` (`test_credential_validator.py:164`) must stay green under the new logic since its mock has no `private_key`/`app_id` set — a fix that changes semantics beyond the suggested expression could silently break it.
- No helper centralizes "is this Git credential usable," so the fix is a localized boolean-expression change with no abstraction to design — low structural risk, but also no natural place to add a doc comment other than inline.
- EPMCDME-13395 is referenced only by the ticket, not by any code artifact in this repository; AC6 ("consistent with EPMCDME-13395") is satisfied automatically because both callers converge on the one method being changed — see Task Statements Checked Against the Code.

---

## 7. Summary for Complexity Assessment

This is a narrowly scoped, single-method logic fix in the service layer: `CredentialValidator._check_internal_toolkit_credentials` in `src/codemie/service/assistant/credential_validator.py` (line 173) currently computes Git credential validity as `bool(creds and creds.url and creds.token)`, which rejects GitHub App integrations that authenticate via `private_key`+`app_id` instead of `token`. The `Credentials` model (`src/codemie/rest_api/models/settings.py`) already models all three auth modes (`pat`, `github_app`, `oauth`) with field-level validation enforcing mutual exclusivity, so the fix only needs to widen one boolean expression to also accept `creds.private_key and creds.app_id`— no schema, migration, or API contract change is implicated.

Both call paths named in the ticket — workflow save (`src/codemie/workflows/validation/resources.py` → `AssistantIntegrationValidator.collect_missing_integrations`) and assistant save (`AssistantIntegrationValidator.validate_integrations`) — converge on this exact same method, so the fix is shared by construction and AC6 (consistency with EPMCDME-13395) requires no extra work beyond the one change. No code artifact in the repository references EPMCDME-13395 directly, so that ticket's fix location could not be independently confirmed; it is noted as a Section 8/Section 6 risk rather than assumed resolved.

Test coverage posture: the existing `test_credential_validator.py` parametrized suite for internal toolkit validation has no GitHub App case at all, and the suite's existing "incomplete credentials" case (url, no token, no app_id/private_key) must remain `is_valid=False` under the new logic. AC5's three required cases map directly onto extending this existing parametrize block following its established `Mock()`-based pattern. Overall complexity is low: one call site change, one existing test file to extend with new parametrized cases, no new integration points, no migrations, and no cross-service ripple beyond the two already-shared consumers.

---

## 8. External References

The task names EPMCDME-13395 as a related ticket but gives no path or URL to it, and no file in this repository (code, comment, commit, or test) references that ticket ID. It cannot be resolved from the filesystem; see Task Statements Checked Against the Code and Risk Indicators for why this does not block the fix (both validation paths already converge on the single method this task changes).
