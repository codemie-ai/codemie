# EPMCDME-14345 Per-call Git Tools (clean port) Implementation Plan

> **For agentic workers:** Use superpowers:subagent-driven-development or superpowers:executing-plans task-by-task. Steps use `- [ ]` syntax.

**Goal:** Assistants with the Git toolkit and no CODE context get curated Git tools that take `repo_link` + per-call `branch` (and `base_branch` on create_pull_request), pre-flight host-checked against the selected integration; the CODE-context path stays byte-identical to main.

**Architecture:** New `codemie_tools/git/repo_scope.py` (validation + per-repo wrapper pool) and `RepoScopedTool` base in `codemie_tools/git/tools.py` wrapping `execute`; provider toolkits gain `for_integration`; tool services register per-call tools only when no CODE context and a non-Azure integration is selected; one structural save-time rule in the validator.

**Tech Stack:** Python, pydantic (`create_model`), LangChain tools, pytest (`PYTHONPATH=src poetry run pytest`), ruff.

**Spec:** `docs/superpowers/tasks/2026-09-29-epmcdme-14345-git-tools-clean-from-main/spec.md` (read with `technical-analysis.md` §2 and §4 in the same dir).

## Global Constraints

- Port from the reference branch with `git show EPMCDME-14345_git-toolkit-repo-direct-settings:<path>` per file, then delete excluded symbols. Never merge or cherry-pick it.
- Excluded everywhere: `HostRoutedPools`, `API_HOST_FOR_WEB_HOST`, `HostRoutedGitTool`, `_merged_schema`, `_arguments_for`, `_share_request_context`, `get_host_routed_tools`, `get_git_tools_by_host`, `_git_integration_for_host`, `_stored_integration_for_host`, and every test case named `*host_routed*` / `*host_lookup*` / `TestGetGitToolsByHost` / `TestHostLookupHardening`.
- Agent-facing text says "provide", never "pass"; no user/username/api key/access token + word pattern (`sanitize_string`, `src/codemie_tools/base/utils.py`).
- No new dependencies; no DB/API/UI/schema change; no changes to VCS toolkit, settings/credential resolution, or CODE-context tool construction.
- Commit per task using the repository's existing convention; stage only files the task touches (leave `.codemie-repos/`, `.serena/` untracked).

## Review Focus

- CODE-context + selected integration: no per-call tools added alongside suffixed tools (Task 6 test).
- Concurrent calls on the same `repo_link` with different branches: each sees its own branch (Task 3 pool concurrency test, ported).
- `repo_link` with trailing `.git`, trailing slash or `http://` scheme: scheme mismatch rejected, path normalised (Task 3).
- Selected integration missing/deleted at runtime: `GitIntegrationUnusable` → no tools + warning, no exception to the chat (Task 6 `TestBuildFailures`).
- Workflow node naming a Git tool without `repo_link`: missing-argument `ToolException` message survives sanitizer (Task 4 AC6 `tool.run()` test).

---

### Task 1: AC1 snapshot of main's CODE-context Git tools

**Files:** Create `tests/codemie/service/tools/test_git_code_context_snapshot.py`, `tests/codemie/service/tools/fixtures/git_code_context_tools_snapshot.json`

Test-first: no — characterization test; it must pass on unmodified main and is the AC1 guard for every later task.

- [ ] Build CODE-context tools via `ToolkitSettingService.get_git_tools_with_creds` (`toolkit_settings_service.py:129-185`) for a GitHub, GitLab and Bitbucket CODE datasource, patching `SettingsService.get_git_creds` and provider `init_*_api_wrapper`. Serialize `[{name, description, args_schema.model_json_schema()}]` per provider into the JSON fixture (generate it once on main, commit it), and assert equality. Run `PYTHONPATH=src poetry run pytest tests/codemie/service/tools/test_git_code_context_snapshot.py -v` → PASS.

### Task 2: Fix `_get_code_fields` invoke path (AC9)

**Files:** Modify `src/codemie/service/tools/tool_execution_service.py:315`; Test `tests/codemie/service/tools/test_tool_execution_invoke.py`

Test-first: yes — `test_get_context_tools_code_context_git_does_not_raise_attribute_error`: `_get_context_tools` with `assistant.context[0]` of type CODE currently raises `AttributeError: AssistantService has no _get_code_fields`.

- [ ] Write the test, see it fail, change `AssistantService._get_code_fields` to `ToolkitService._get_code_fields` (`toolkit_service.py:1627`), see it pass.

### Task 3: `GitCredentials` + `repo_scope.py` (validation, pool, messages)

**Files:** Modify `src/codemie_tools/git/utils.py`; Create `src/codemie_tools/git/repo_scope.py`; Test `tests/codemie_tools/git/test_repo_scope.py` (port, host-routed classes removed)

**Interfaces — Produces:** `BranchArg` (enum: NONE/WORK/BASE-style values as on reference), `validate_repo_link(repo_link, integration_url) -> str`, `url_host`, `RepoWrapperPool.bind(...)` / `.get(repo_link, branch, base_branch, branch_arg)` context manager, constants `REPO_LINK_REQUIRED_MESSAGE`, `BRANCH_REQUIRED_MESSAGE`, `BASE_BRANCH_REQUIRED_MESSAGE`, `AZURE_DEVOPS_NOT_SUPPORTED_MESSAGE`; in utils `NO_INTEGRATION_FOUND_MESSAGE`, `GitCredentials.base_branch: Optional[str] = None`. Use the reference branch's exact signatures.

Test-first: yes — ported `test_repo_scope.py` fails on import (`repo_scope` missing); covers AC4 (non-https, unsupported host, host mismatch raise `ToolException` with `init_*_api_wrapper` asserted not called), AC5 (`TestRequiredBranch`: branch restored after call, next call without branch raises, no default-branch lookup), AC6 (`TestMessagesSurviveSanitizer` over every constant), pool concurrency.

- [ ] Port tests (drop `TestHostRoutedPools`, `test_host_routed_requires_branch`); run → FAIL.
- [ ] Port `repo_scope.py` minus excluded symbols; make `base_branch` Optional and add `NO_INTEGRATION_FOUND_MESSAGE` in `utils.py`. Run Task 3 tests, `tests/codemie_tools/git/test_git_utils.py` and Task 1 snapshot → PASS.

### Task 4: `RepoScopedTool` and provider tool changes

**Files:** Modify `src/codemie_tools/git/tools.py`, provider `*_openai_tools.py` / tool modules under `src/codemie_tools/git/{github,gitlab,bitbucket}/`; Test `tests/codemie_tools/git/test_git_tools_per_call_repo.py` (port), `tests/codemie_tools/git/test_git_toolkit_branch_resolution.py` (port `TestBitbucketToolkitWithoutBranch` only)

**Interfaces — Consumes:** Task 3. **Produces:** `with_repo_args(schema, branch_arg) -> type[BaseModel]`, `RepoScopedTool` (ClassVar `branch_arg`, `scope_to(pool)`), `_repo_scoped` wrapping `execute` via `__init_subclass__`; GitHub `_create_branch_from`; Bitbucket `NO_BRANCH_MESSAGE`, `_branch_or_raise`.

Test-first: yes — ported tests fail on missing `RepoScopedTool`; include `TestDataSourcePathUnchanged`, schema-per-tool assertions (AC2 shapes), `TestGithubPerCallBranchAndPullRequest`, Bitbucket write without branch raises `ToolException` / unchanged with branch (AC7), GitHub guard still refuses writes to default branch (AC7), and a `tool.run({})` missing-`repo_link` case whose output equals `sanitize_string(output)` (AC6).

- [ ] Port tests (drop `test_host_routed_schema_requires_branch_where_every_provider_does`, and the "no default branch call"/client-init message tests); run → FAIL.
- [ ] Port `tools.py` symbols and provider tool base-class/`branch_arg` changes; unscoped tools (no pool) must behave exactly as main. Run Task 4 tests + Task 1 snapshot + existing `tests/codemie_tools/git/` → PASS.

### Task 5: Toolkit per-call entry points

**Files:** Modify `src/codemie_tools/git/toolkit.py`, provider `*_toolkit.py` (GitHub, GitLab, Bitbucket); Test `tests/codemie_tools/git/test_git_toolkit.py`

**Interfaces — Produces:** `GitToolkit.get_per_call_toolkit(credentials: GitCredentials, llm_model) -> BaseToolkit` (raises with `AZURE_DEVOPS_NOT_SUPPORTED_MESSAGE` for Azure DevOps), `repo_pool` field, `scope_to` applied in `get_tools`, `<Provider>Toolkit.for_integration(...)` classmethods, GitLab `_model_name` helper.

Test-first: yes — `test_get_per_call_toolkit_{github,gitlab,bitbucket}_tools_are_repo_scoped` (plain names, every tool's schema requires `repo_link`) and `test_get_per_call_toolkit_azure_devops_rejected` fail on missing method.

- [ ] Write tests → FAIL; port from reference minus `get_host_routed_tools` → PASS; Task 1 snapshot still PASS.

### Task 6: Service registration (no-context path)

**Files:** Modify `src/codemie/service/tools/toolkit_settings_service.py`, `src/codemie/service/tools/toolkit_service.py` (`add_context_tools` ~L1150-1215); Test `tests/codemie/service/tools/test_toolkit_service_git_per_call.py` (port), `tests/codemie/service/tools/test_toolkit_service_git_datasource_warning.py` (minimal update)

**Interfaces — Consumes:** Task 5. **Produces:** `ToolkitSettingService.get_git_tools_for_integration(...)`, `_resolve_git_integration`, `_build_git_tools_for_integration`, `GitIntegrationUnusable`; `ToolkitService.get_per_call_git_tools(assistant, user, ...) -> list`, `_add_per_call_git_tools`, `selected_git_integration_ids`.

Test-first: yes — ported `TestRegistration` (AC2 plain names; AC3 no integration → no tools + existing warning; AC10 Azure DevOps → no tools + warning; CODE context → no per-call tools), `TestGetGitToolsForIntegration`, `TestBuildFailures`, `test_code_context_git_tools_identical_to_main` fail on missing methods.

- [ ] Port tests (drop host-routed/host-lookup cases); run → FAIL.
- [ ] Port service methods, selected-integration branch only; in `add_context_tools` call `_add_per_call_git_tools` where main only warns, keeping main's warning when nothing is selected. Adjust the warning test only where AC3 forces it. Run Task 6 tests + Task 1 snapshot → PASS.

### Task 7: Workflow and invoke lookup (AC8)

**Files:** Modify `src/codemie/service/tools/tool_service.py:83-135`; Test `tests/codemie/service/tools/test_tool_service_git_per_call.py` (port)

Test-first: yes — `find_tool_from_config` and `find_tool_by_invoke_request` for a Git tool name with no context and a selected integration return the per-call tool (today: not found / `KeyError` on `toolkits[GIT]`).

- [ ] Port tests (drop `test_workflow_tool_node_without_integration_uses_host_lookup`) → FAIL; add the two `get_per_call_git_tools` fallbacks before the `toolkits[...]` lookup → PASS.

### Task 8: Save-time validator rule (AC12-AC15)

**Files:** Modify `src/codemie/service/assistant/assistant_integration_validator.py:43-83`; Test `tests/codemie/service/assistant/test_assistant_integration_validator_git_no_context.py` (new)

Test-first: yes — with a real `AssistantRequest` (non-external `ToolSet.GIT` toolkit, `context=[]` or non-CODE only, no `toolkit.settings`/`tool.settings`, both fields in `model_fields_set`) `validate_integrations` returns `has_missing_integrations=True` with Git entries under `credential_type="Git"`; currently False.

- [ ] Write tests: flag case (AC12); no flag with CODE context, toolkit settings, or any tool settings (AC13); no flag when `context` or `toolkits` omitted from a partial payload (AC14); de-dup when existing check also flags Git and existing validator tests unchanged (AC15). Router `skip_integration_validation=True` saves (AC12). Run → FAIL.
- [ ] Add a private `_git_without_context_missing(request) -> list[MissingIntegration]` appended to `main_missing` after L67 and before grouping at L80: one `MissingIntegration(toolkit="Git", tool=<tool name>, credential_type="Git", settings_config_level=TOOLKIT)` per tool; settings check mirrors L275-277. No new message text, no stored-assistant load, no router change. Run → PASS.

---

## Negative-constraint pass

- No host-lookup fallback (15248) → Global Constraints exclusion list; Tasks 3-7 port "minus excluded symbols".
- No router refactor / old `git_integration_problem` / notes plumbing / stored-assistant load → Task 8 edits the validator only.
- No default-branch fallback, no carry-over → Task 3 AC5 tests.
- No new message text or response field; no ADO save-time flag → Task 8 (structural check only).
- No change to CODE-context construction, VCS, settings/credentials → Task 1 snapshot guards; Task 6 adds a separate path.
- No `collect_missing_integrations`/sub-assistant change, no `is_github_app` tweak, `get_repo_name_from_link`, client-init rewording, data-source override, docs/superpowers or `.gitignore` port → not in any task's Files.
- No new GitLab/Bitbucket default-branch protection → Task 4 changes Bitbucket only for the no-branch case (AC7).
- No "pass" wording → Global Constraints; Task 3/4 sanitizer tests.
