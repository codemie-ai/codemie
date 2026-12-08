# Technical Research

**Task**: cli version 426 upgrade
**Generated**: 2026-11-27
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-17976
Update unsupported CLI version guidance to use codemie self-update
Summary: Update the unsupported CodeMie CLI version message to recommend codemie self-update instead of the npm global installation command.
Description: When the CodeMie CLI is rejected for using an unsupported version, the API Error 426 response currently tells the user to run npm install -g @codemieai/code. Update the displayed upgrade instruction to codemie self-update, the intended self-update command.
Observed live text: API Error: 426 {"detail":"Unsupported CodeMie CLI version '0.16.8'. Please upgrade to CodeMie CLI 0.17.2 or higher. Run: npm install -g @codemieai/code"}
Preconditions: The CodeMie CLI is older than the minimum supported version. The API returns an unsupported-version error (426).
Scenarios: A user runs the CodeMie CLI with an unsupported version. The API returns the unsupported-version error and indicates the minimum required version. The CLI displays the error details and the codemie self-update recovery command.
Affected Areas: CodeMie CLI handling and display of API unsupported-version errors. User-facing CLI upgrade guidance.
Acceptance Criteria:
- The unsupported-version message recommends Run: codemie self-update.
- The message continues to communicate the installed and minimum required CLI versions.
- No user-facing unsupported-version message recommends npm install -g @codemieai/code.
Note from user: this task/bug is super small so less testing.

---

## 2. Codebase Findings

### Existing Implementations

Purpose: tell a user whose CLI is below the supported minimum how to recover.

- `_check_cli_version` — `src/codemie/enterprise/litellm/proxy_router.py:483-527`. The only producer of the 426 in the backend (`status_code=426` appears nowhere else in `src/` except unrelated syscall numbers in `src/codemie/hosted_apps_validator/isolation.py:165,171`). Rules:
  - Skips when `config.CODEMIE_MIN_CLI_VERSION` is empty (`:489-491`) or the `X-CodeMie-CLI` header (`HEADER_CODEMIE_CLI`) is absent (`:493-495`).
  - Accepts `codemie-cli/X.Y.Z` or `X.Y.Z` (`:501`, `rsplit("/")`).
  - Two `HTTPException(status_code=426, detail=...)` raises, each with an identical 3-part f-string, ending `f"Run: npm install -g @codemieai/code"`:
    - unparseable header branch, `:509-516` — interpolates the raw `cli_header`;
    - below-minimum branch, `:520-527` — interpolates the parsed `cli_version`.
  - Shared middle sentence: `f"Please upgrade to CodeMie CLI {min_version_str} or higher. "` (`:513`, `:524`).
  - Logs a warning before each raise (`:506-508`, `:519`); log text contains no upgrade command.
- Single caller: `_proxy_to_llm_proxy` at `proxy_router.py:2173` (runs before project-header validation).
- No shared constant or helper holds the upgrade text; it is duplicated inline in both branches.

Other touched code: none.

### Decisions Already in the Code

- Recovery command is hard-coded in the detail string, not configurable — `proxy_router.py:514,525`. Alternative (config/constant) not taken; reason none found.
- Minimum version comes from `config.CODEMIE_MIN_CLI_VERSION`, default `"0.15.6"` — `src/codemie/configs/config.py:962`. The live text shows `0.17.2`, so deployments override it via env; the detail interpolates whatever is configured.
- Misconfigured minimum propagates `InvalidVersion` as 500, deliberately not a 426 (`proxy_router.py:497`; test at `tests/enterprise/litellm/test_proxy_router.py:2948-2956`).

### Task Statements Checked Against the Code

- "426 response currently tells the user to run npm install -g @codemieai/code" — holds (`proxy_router.py:514,525`).
- "The message continues to communicate the installed and minimum required CLI versions" — holds today for both branches (`cli_header`/`cli_version` and `min_version_str` interpolated); untouched by a suffix-only edit.
- "codemie self-update, the intended self-update command" — holds in the CLI sibling checkout: `D:/Projects/codemie-code/src/cli/commands/self-update.ts:12` (`new Command('self-update')`), added in commit `051c4b6c` (2026-01-29), first tag containing it `v0.0.35`. So every CLI version that can be rejected (min is 0.15.6+) already has the command.
- "The CLI displays the error details" — unverified from this repo; the backend only sets `detail`. The live text (`API Error: 426 {"detail": ...}`) shows the client prints the raw JSON body, so a backend string change alone reaches the user.
- "No user-facing unsupported-version message recommends npm install -g" — in this repo only the two strings above match. Other `npm install -g @codemieai/code` hit: `config/katas/mastering-codemie-code-cli/steps.md:28` (first-time installation kata step, not an unsupported-version message; `kata.yaml:49` links the npm package page).

### Consumers of Changed Contracts

- `detail` string of the 426 — consumers:
  - `tests/enterprise/litellm/test_proxy_router.py:2893-2981` (`TestCheckCliVersion`): asserts `status_code == 426` and that `"0.9.0"` / `"1.0.0"` are substrings of `detail` (`:2914-2916`). No test asserts the `npm install` text; all keep passing after a suffix change.
  - External CLI clients display it verbatim (per live text). No code in this repo parses it.
- Searched: `npm install -g`, `@codemieai/code`, `self-update`, `Unsupported CodeMie CLI`, `Please upgrade to CodeMie CLI`, `\b426\b`, `_check_cli_version`, `CODEMIE_MIN_CLI_VERSION` across the repo and `.ai-run/guides/`.

### Architecture and Layers Affected

- API/router layer only: `src/codemie/enterprise/litellm/proxy_router.py` (LiteLLM proxy router, enterprise package).

### Integration Points

- Header constant `HEADER_CODEMIE_CLI` (imported in the router and tests). No external service calls involved in the check.

### Patterns and Conventions

- `HTTPException(status_code=..., detail=...)` raised directly in router helper, f-string message, `logger.warning` before raise.

---

## 3. Documentation Findings

### Guides and Architecture Docs

- `.ai-run/guides/` has no mention of CLI version enforcement or the upgrade command.
- `docs/2026-09-07-cli-extension-budget-classification.md:19,44,91,100` references `_check_cli_version` and `CODEMIE_MIN_CLI_VERSION` behaviour, not the message text.

### Architectural Decisions

- None recorded for the message wording.

### Derived Conventions

- User-facing error text lives inline in the raise site.

---

## 4. Testing Landscape

### Existing Coverage

- `tests/enterprise/litellm/test_proxy_router.py` `TestCheckCliVersion` (`:2893-2981`): 10 tests covering disabled check, below/equal/above minimum, missing header, invalid header, misconfigured minimum, `codemie-cli/` slash formats.

### Testing Framework and Patterns

- pytest; `MagicMock` request with `starlette` `Headers`; `patch("codemie.enterprise.litellm.proxy_router.config")`; `pytest.raises(HTTPException)`.

### Coverage Gaps

- No assertion on the recovery command text in either 426 branch.

---

## 5. Configuration and Environment

### Environment Variables

- `CODEMIE_MIN_CLI_VERSION` — `src/codemie/configs/config.py:962`, default `"0.15.6"`; empty disables the check.

### Configuration Files

- `src/codemie/configs/config.py` only.

### Feature Flags and Deployment Concerns

- None beyond the env var above.

---

## 6. Risk Indicators

- The text is duplicated in two raise branches (`proxy_router.py:514`, `:525`); changing only one leaves the npm command in the invalid-header path.
- `config/katas/mastering-codemie-code-cli/steps.md:28` still shows `npm install -g @codemieai/code` as the first-install step; it is not an unsupported-version message (first install cannot use `codemie self-update`), but it matches the literal search string in the acceptance criteria.
- The CLI sibling checkout `D:/Projects/codemie-code` is at 0.15.1 (last commit 2026-09-14), older than the deployed minimum; whether newer CLI versions also print their own npm hint on 426 was not checked.

---

## 7. Summary for Complexity Assessment

One file in the API/router layer: `src/codemie/enterprise/litellm/proxy_router.py`, `_check_cli_version`, two identical inline f-string suffixes (`:514`, `:525`) that read `Run: npm install -g @codemieai/code`. No shared constant, no config, no schema, no other producer of the 426 in the backend. The installed and minimum versions are interpolated in the preceding sentences and are untouched by a suffix edit.

Nothing new technically. `codemie self-update` exists in the CLI since v0.0.35 (`codemie-code/src/cli/commands/self-update.ts:12`), well below any configured minimum, so every rejected client can run it. The client prints the backend `detail` verbatim, per the live text.

Tests: `TestCheckCliVersion` (10 tests) asserts status and version substrings but never the recovery text, so existing tests are unaffected and nothing guards the wording today. The only other `npm install -g @codemieai/code` in the repo is a first-install kata step, not an unsupported-version message.

---

## 8. External References

None named by the task. Consulted for verification only: `D:/Projects/codemie-code/src/cli/commands/self-update.ts:12-15` — `new Command('self-update')`, description "Update CodeMie CLI to the latest version", option `-c, --check`; added in commit `051c4b6c` (2026-01-29), first tag `v0.0.35`.
