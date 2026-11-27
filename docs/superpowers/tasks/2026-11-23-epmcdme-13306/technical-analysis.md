# Technical Research

**Task**: bitbucket git datasource agentic
**Generated**: 2026-11-23
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-13306 (Bug). Summary: Bitbucket Git data source works for cloning but Agentic code execution fails due to Bitbucket API URL/credential mismatch.
Description: Bitbucket integration can be configured and a Git data source created/exported/indexed successfully. But when the Agentic/AI Developer workflow runs a code-modification task, it fails when working with the Bitbucket API (screenshot: step "List Branches In Repo Git-Bitbucket" failed). Suspected root cause: the credentials and URL used for Git clone are not the same as the Bitbucket API base URL/credentials required for API operations (file update, commit, branch, PR).
Steps: 1 configure Bitbucket integration; 2 create Git datasource; 3 export/indexing (succeeds); 4 start Agentic/AI Developer task needing code changes; 5 ask assistant to modify files; 6 workflow fails when Bitbucket API access is needed.
Expected: system distinguishes/derives clone URL+creds vs API base URL+creds; Agentic workflows use configured Bitbucket integration; if extra API creds/URL needed the integration UI requests and validates them; clear actionable error if API access missing/invalid.
Acceptance: separate or correctly derived config for clone vs API; agentic workflows can modify code in Bitbucket repos configured via Git datasources; API base URL+creds used for API ops; API access validated at integration time or before agentic execution; clear error if clone works but API missing/invalid; logs show which endpoint/credential context for clone vs API without secrets; indexing unaffected; regression tests cover indexing and agentic code modification.
Note: live-environment repro may be impossible locally.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: derive the Bitbucket API endpoint and credentials for agent tools.
- `src/codemie_tools/git/utils.py:199` `init_bitbucket_api_wrapper(git_creds)`: returns None if no token; `split_git_url(repo_link)` (`utils.py:311`) splits the clone link into scheme+host and path. Then `project_key = path[0]`, `repo_name = path[1]` stripped of `.git`. Passes `base_url`, `token`, `base_branch` to the wrapper. Any exception is logged with stacktrace and swallowed as `None`.
- `src/codemie_tools/git/bitbucket/custom_bitbucket_wrapper.py:177` `CustomBitbucketApiWrapper`: built on `atlassian.bitbucket.cloud.Cloud(url=..., token=...)`, the Bitbucket **Cloud** REST 2.0 client. The only URL rewrite is `https://bitbucket.org` -> `https://api.bitbucket.org` (line 181). Any other host is passed unchanged as the Cloud API base URL. There is no Server/Data Center client and no API-URL or API-credential setting. `cloud.repositories.get(project_key, slug)` runs in `__init__`, which is a network call.
- Credential inputs: `GitCredentials` (`utils.py:52`) has only `token`, `token_name`, `repo_link`, `base_branch`, `repo_type` (and GitHub App fields, rejected for non-GitHub). No username, API URL or workspace field. Non-GitHub providers require `token` (`utils.py:129`).
- Settings -> creds mapping: `SettingsService.GIT_FIELDS` (`service/settings/settings.py:199`) maps only `url, token, token_name, auth_type, app_id, private_key, installation_id`. The Git integration therefore has one URL and one token, used for both clone and API.
- Agent-time assembly: `service/tools/toolkit_settings_service.py:179-193` builds `configs` from `indexed_repo.get_type()`, `.branch` and `.link` (the datasource clone link) plus the integration creds. It calls `GitToolkit.get_toolkit` (`codemie_tools/git/toolkit.py:91`) -> `CustomBitbucketToolkit.get_toolkit` (`bitbucket_toolkit.py:78`) -> `init_bitbucket_api_wrapper`. Also `service/tools/tool_execution_service.py:235,312` (direct tool execution).
- The failing tool: `ListBranchesTool` (`bitbucket_openai_tools.py:98`, tool name `list_branches_in_repo`, `tools_vars.py:34`). It calls `validate_bitbucket(self.repo_wrapper, creds)` (line 112), then `repo_wrapper.branches.each()` (line 113). All 10 Bitbucket tools share the same wrapper and validate step (`bitbucket_openai_tools.py:67,87,112,144,176,214,249`).
- Error path: if `api_wrapper` is None, `validate_bitbucket` (`utils.py:261`) retries `init_bitbucket_api_wrapper`. On None it raises `InvalidCredentialsError(CLIENT_ERROR_MESSAGE)`, or the generic "Bitbucket API client initialisation failed: Please check your Git credentials are provided in 'User Settings'". The root exception (HTTP status, URL) is only in server logs, not in the message shown to the user.
- Toolkit init: `CustomBitbucketToolkit.get_toolkit` stores `api_wrapper=None` when init failed, so the toolkit builds fine and the failure surfaces on first tool call, consistent with the ticket (indexing works, "List Branches" fails).

Purpose B: validate API access at integration time.
- `service/settings/settings_tester.py:173` `_test_git` calls `GitToolkit.git_integration_healthcheck` (`toolkit.py:107`) -> `validate_bitbucket(None, creds)`. This is the same constructor used by the tools, so the healthcheck does exercise API access (network call to `repositories.get`). The healthcheck passes only `url` + `token`, `base_branch="main"`. If the integration URL is not a full repo URL, it returns "Testing the connection requires the full repository URL" (`toolkit.py:124`).
- Because `init_bitbucket_api_wrapper` swallows exceptions, the healthcheck message is generic.

Purpose C: identify repo type (bitbucket) from the link.
- `core/models.py:225-268` `CodeRepoType.from_link` (matches `config.BITBUCKET_IDENTIFIERS = ["bitbucket"]`, `configs/config.py:539`) and `from_link_probing`. Repo type decides the toolkit (`toolkit.py:97`).

Purpose D: clone/indexing. The clone code was not found under `src/` (grep for `clone_from`, `x-token-auth` and `oauth2` found no clone code). Clone and indexing may live in an external package. Unverified.

### Decisions Already in the Code
- One Git integration = one URL + one token for clone and API (`GIT_FIELDS`, `GitCredentials`). No recorded reason.
- Bitbucket API client = Cloud-only `atlassian.bitbucket.cloud`, token passed as `Cloud(token=...)`. No Server/DC path, no recorded reason. GitLab/GitHub derive their API base from the same link (`utils.py:136,175`), so deriving the API URL from the clone link is the convention.
- Init failures are swallowed to None and re-raised later as a generic `InvalidCredentialsError` (`utils.py:215-221, 273-282`). The same pattern is used for GitLab and GitHub.
- Project key and slug are taken as path segments 0 and 1 of the link. A link of the form `host/scm/PROJECT/repo.git` (Server/DC clone format) would give `project_key="scm"` and `slug="PROJECT"`. Speculative: this is derived by reading, not reproduced.

### Task Statements Checked Against the Code
- "Clone URL/credentials differ from API URL/credentials": partly holds. The code derives the API URL from the clone URL (host only, or `api.bitbucket.org` for bitbucket.org), with no separate setting. Whether the reporter's instance is Cloud or Server/DC is unverified (not in the ticket).
- "Integration UI requests and validates extra API creds": contradicted for the existing UI/backend. There are no extra fields (`GIT_FIELDS`), but validation of the API already exists via the healthcheck (`settings_tester.py:173`).
- "API access validated at integration time": holds in part, via `validate_bitbucket`, only for the repo URL given.
- "Logs show endpoint/credential context without secrets": no such logging exists. `Sources.request` logs method + path at debug (`custom_bitbucket_wrapper.py:81`). The init error logs a stacktrace.
- "Existing indexing unaffected": clone path not in this repo's `src` (unverified).
- Live failure from the screenshot: unverified, since no log or screenshot is available in reach.

### Consumers of Changed Contracts
Candidates the task may change: `GitCredentials`, `GIT_FIELDS`, `init_bitbucket_api_wrapper`, `validate_bitbucket`, `CustomBitbucketApiWrapper.__init__`.
- `init_bitbucket_api_wrapper`: `bitbucket_toolkit.py:82`, `utils.py:269`; tests `tests/codemie_tools/git/test_git_utils.py:95`.
- `validate_bitbucket`: `toolkit.py:117`, 7 tool classes in `bitbucket_openai_tools.py`.
- `GitCredentials`: all four git providers (`toolkit.py:111`, each toolkit `get_toolkit`).
- `GIT_FIELDS`: `toolkit_settings_service.py:188`; other consumers were not enumerated.
- `CustomBitbucketApiWrapper`: only `utils.py`.
- Sibling UI (`..\codemie-ui`) integration form: not inspected.

### Architecture and Layers Affected
`codemie_tools/git/bitbucket` (wrapper, tools), `codemie_tools/git/utils.py` (creds, init, validate), `codemie_tools/git/toolkit.py` (healthcheck), `codemie/service/tools/toolkit_settings_service.py` and `tool_execution_service.py` (config assembly), `codemie/service/settings/{settings,settings_tester}.py` (integration and test), the UI form if new fields are added.

### Integration Points
Bitbucket REST (Cloud 2.0) via `atlassian-python-api` (`atlassian.bitbucket.cloud`) and `requests`. Settings integration -> datasource -> assistant tool config.

### Patterns and Conventions
`BaseToolkit` subclass with `get_toolkit(configs, llm_model)`. `CodeMieTool` subclasses with `repo_wrapper` and `credentials`. `validate_<provider>` helper per provider. Typed `InvalidCredentialsError` (`codemie_tools/base/errors`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/integration/external-services.md`, `agents/agent-tools.md`, `development/logging-patterns.md` and `development/error-handling.md` exist per AGENTS.md. A Bitbucket-specific guide was not found (none listed).

### Architectural Decisions
None found for Bitbucket. A prior analysis exists at `docs/superpowers/tasks/2026-07-24-epmcdme-13690-git-datasource-optional-integration/technical-analysis.md` (mentions bitbucket, not read).

### Derived Conventions
Derive the API URL from the repo link. Fail with a typed error. Mask secrets in logs.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie_tools/git/bitbucket/test_custom_bitbucket_wrapper.py`: `Sources` and `CustomBranches` only. It uses `api.bitbucket.org` URLs. There are no tests for `CustomBitbucketApiWrapper.__init__` or URL derivation.
- `tests/codemie_tools/git/test_git_utils.py:95` `TestInitBitbucketAPIWrapper`: init with the wrapper patched.
- `tests/codemie_tools/git/test_git_toolkit.py` (mentions of bitbucket not checked in detail).

### Testing Framework and Patterns
pytest with `unittest.mock.patch`. HTTP is mocked at the session or `post/get` level.

### Coverage Gaps
No test for tools such as `ListBranchesTool` against a mocked Bitbucket. No test for non-`bitbucket.org` hosts, the Server `scm/` link format, or the error messages when init fails.

---

## 5. Configuration and Environment

### Environment Variables
None found for Bitbucket. Only `BITBUCKET_IDENTIFIERS` (`configs/config.py:539`).

### Configuration Files
Integration settings are stored by `SettingsService`; keys are in `GIT_FIELDS`.

### Feature Flags and Deployment Concerns
None found.

---

## 6. Risk Indicators

- Speculative: if the target is Bitbucket Server/DC, the Cloud-only client in `custom_bitbucket_wrapper.py` has no matching API (`/rest/api/1.0`). That is a new client, not a URL tweak.
- Speculative: the project/slug parse in `utils.py:204-206` may mis-parse `scm/PROJECT/repo.git` links.
- Swallowed exception in `init_bitbucket_api_wrapper` hides the real cause (HTTP code, URL). This is the root of the "unclear error" criterion, and GitLab/GitHub share the same pattern.
- The wrapper does a network call in `__init__`, so any failure appears at tool-call time, not at toolkit build time.
- Shared contracts (`GitCredentials`, `GIT_FIELDS`, `validate_*`) serve all four git providers, so changes can regress GitHub, GitLab and Azure.
- Clone/indexing code is not located in this repo (`src/`). The "indexing unaffected" criterion cannot be checked from here.
- Live repro needs the real Bitbucket instance type (Cloud vs Server/DC), the exact integration URL (repo URL or host), and the token type. These are missing from the ticket. Locally you can only reproduce at unit level by calling `init_bitbucket_api_wrapper` with a Server-style `repo_link` and a mocked `requests` session, then `ListBranchesTool._run`. Real 401/404 behaviour cannot be reproduced locally.
- The UI repo was not inspected, so the integration form is unconfirmed.

---

## 7. Summary for Complexity Assessment

The Bitbucket agent tools get their API endpoint and credentials from the same single integration URL and token used for the datasource. `init_bitbucket_api_wrapper` (`codemie_tools/git/utils.py`) derives the host and path from the clone link and hands them to a Bitbucket Cloud-only client in `custom_bitbucket_wrapper.py`. "List Branches In Repo" (`ListBranchesTool`) fails when that wrapper is None, or when the first API call is rejected. The user-facing error is generic. Layers: tools wrapper, git utils, toolkit healthcheck, settings and toolkit-assembly services. UI changes are possible only if new fields are added.

Novelty depends on the unverified Cloud vs Server/DC question. Handling Server/DC would be a new client; a Cloud-only fix is small (error surfacing, logging, URL parsing). Test posture: wrapper `Sources`/`CustomBranches` are covered. URL derivation, the tools and the failure messages are not. There are no Bitbucket guides.

Key risks: the unknown target instance type, a live-only repro, shared `GitCredentials` and `GIT_FIELDS` contracts across providers, and clone code not found in this repo.

---

## 8. External References

None named by the task. The screenshot mentioned in the ticket was not available.
