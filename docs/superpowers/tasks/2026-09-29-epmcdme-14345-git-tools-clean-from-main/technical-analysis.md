# Technical Research

**Task**: git toolkit vcs tools assistant context
**Generated**: 2026-09-29
**Research path**: filesystem

---

## 1. Original Context

"Regarding the most recent implementation, I got this feedback: I checked and the branch seem to contain a lot of old code the we don't need anymore. I would suggest to start a new branch so we have a fresh context and do not introduce unnecessary changes. Should I ask for more details on what should we skip, or you can able to work to make the changes on a clean branch from main based on the latest requirements?"

Latest requirements (from the team, EPMCDME-14345, confirmed with the user in the previous run):
- Git integration remains as is. Assistant with Git toolkit AND one or more CODE data-source contexts: behaviour identical to main (same tool names, schemas, descriptions).
- Git toolkit with NO context: build the curated Git tools with the repo URL as a tool argument (`repo_link`) plus a required per-call `branch` (and `base_branch` for create_pull_request), supplied by the agent from the assistant instructions, e.g. git_diff_tool(repo_link=..., branch=..., ...). Similar to the VCS toolkit.
- No default-branch fallback, no branch carry-over between calls.
- Rely on the Git tool/provider for validation; plus pre-flight validation by domain match: repo_link host/scheme must match the Git integration's host before any network call; credentials never sent to another host.
- Agent-facing error messages must survive the output sanitizer (src/codemie_tools/base/utils.py sanitize_string masks the word after "pass", "user", etc.).
- GitHub's existing default-branch write protection kept; no new protection for GitLab/Bitbucket.

---

## 2. Codebase Findings

### Existing Implementations (current main, daa82d68a)
- `src/codemie/service/tools/toolkit_service.py` `add_context_tools` (~L1150-1215): for each CODE context calls `_add_git_related_tools` (L1566+) → `ToolkitSettingService.get_git_tools_with_creds`, filtered by `filter_tools(assistant.toolkits, ToolSet.GIT, ...)`. With **no CODE context** and an enabled Git toolkit it only logs a warning ("Git tools cannot function without a Git datasource") — **no Git tools are registered, no error**.
- `get_toolkit_methods` (L161) has **no `ToolSet.GIT` entry**; Git is internal (`tool_metadata_service.INTERNAL_TOOLKITS`), so the toolkit loop never builds Git tools.
- `src/codemie/service/tools/toolkit_settings_service.py` `get_git_tools_with_creds` (L129-185): builds configs from the indexed repo (`repo_link`, `base_branch`, `repo_type`) + `SettingsService.get_git_creds(... repo_link, assistant_id, tool_config)`; renames tools via `CodeToolkit._tool_name/_tool_description` (suffixing by data source).
- `src/codemie/service/tools/tool_execution_service.py` `_get_context_tools` (L300-321): VCS → `_get_vcs_tools`; Git only when `assistant.context[0]` is CODE. **Latent bug on main**: L315 calls `AssistantService._get_code_fields`, which does not exist (`src/codemie/service/assistant_service.py` defines no such method; it lives on `ToolkitService`, L1627). Old branch fixed it (1-line).
- `src/codemie/service/tools/tool_service.py` `find_tool_from_config` / `find_tool_by_invoke_request` (L83-135): `get_core_tools` then `toolkits[toolkit.toolkit]` fallback — with no GIT key, a no-context Git tool is not found in workflow tool nodes (and `toolkits[GIT]` would KeyError in the invoke path).
- Selected Git integration resolution: `SettingsService.get_git_creds(user_id, project_name, repo_link, assistant_id, setting_id, tool_config)` (settings.py L1428) → handler chain `settings_handler.py` L235 (assistant-user mapping → by setting_id → global assistant → `AssistantSettingsHandler` reading the assistant's toolkit settings → default → user → global user → project).
- `src/codemie_tools/git/`: `toolkit.py` (`GitToolkit.get_toolkit` dispatch per provider), `tools.py` (`UpdateFileGitTool` base), `utils.py` (`GitCredentials`, `base_branch: str` **required**, `validate_*_wrapper`), provider `*_openai_tools.py` / `*_toolkit.py`, `github/custom_github_api_wrapper.py` (L344/L388: create/delete refuse when `active_branch == github_base_branch` — the "protected" default-branch guard; `github_base_branch` defaults to `repo.default_branch` at L146).
- VCS pattern: `src/codemie_tools/core/vcs/github/tools.py` `GithubTool` — single generic tool, agent supplies full API URL in `query`, client built lazily from the integration `config`; no host pre-check found in `GithubTool.execute`.

### Old branch `EPMCDME-14345_git-toolkit-repo-direct-settings` (head 18e659182)
Merge-base with current main is **49bcba54e** (not 555aa6aef); main is only **4 commits** past it and **none touch** git/tools/assistant/vcs/sanitizer paths — old code applies cleanly in these areas.
Diff `main...branch`: **73 files, +7079/-122**: docs/superpowers artifacts 43 files +3485 (EPMCDME-14260 Chrome-extension spend runs etc., unrelated), `.gitignore` +2, src 17 files +1207/-115, tests 12 files +2385.
Commits: 8b8c347d4/221e7d92a/bbf31dea1/34eba8190/4088a768e/64d895e35 (config-field design, EPMCDME-14461/14463/14835), 7beb5794a (squash of EPMCDME-15248: revert config fields + per-call pool + host-routed mode), 4cc1559ce (remove data-source override), 9d20f8c76/ab6144e59/a9275af2c/ca6a6b280/fe62bf115 (per-call branch args, no default fallback, review fixes, sanitizer-safe wording), 18e659182 (planning artifacts).

Needed for the requirements (final-state symbols):
- `src/codemie_tools/git/repo_scope.py`: `BranchArg`, `validate_repo_link`, `_parse_repo_link`, `_host`/`url_host`, `_repository_path`, `_required`, `_provider_toolkit`, `RepoWrapperPool` (bind/get, per-repo lock, set-and-restore branch attrs `_ACTIVE_BRANCH_ATTR`/`_BASE_BRANCH_ATTR`, `_build` refusing creds for another host), message constants (`REPO_LINK_REQUIRED_MESSAGE`, `BRANCH_REQUIRED_MESSAGE`, `BASE_BRANCH_REQUIRED_MESSAGE`, `AZURE_DEVOPS_NOT_SUPPORTED_MESSAGE`) — ~300 of 368 lines.
- `src/codemie_tools/git/tools.py`: `with_repo_args`, `_repo_scoped`, `RepoScopedTool` (+ description constants) — ~115 of 201 lines.
- `toolkit.py`: `repo_pool` field, `scope_to` in `get_tools`, `get_per_call_toolkit` (~26 lines).
- Provider toolkits: `for_integration` classmethods (GitHub, GitLab, Bitbucket); GitLab `_model_name` extraction.
- Provider tools: base class → `RepoScopedTool`, `branch_arg` ClassVars; GitHub `_create_branch_from` (per-call create from named base, `_vN` retry); Bitbucket `NO_BRANCH_MESSAGE`/`_branch_or_raise` guard.
- `utils.py`: `GitCredentials.base_branch` → `Optional[str] = None` (pool passes `base_branch: None`; main's required `str` would fail validation); `NO_INTEGRATION_FOUND_MESSAGE` (used by pool).
- Service: `ToolkitService.get_per_call_git_tools` / `_add_per_call_git_tools` (selected-integration branch only), `selected_git_integration_ids`; `ToolkitSettingService.get_git_tools_for_integration`, `_resolve_git_integration`, `_build_git_tools_for_integration`, `GitIntegrationUnusable`; `tool_service.py` two `get_per_call_git_tools` fallbacks (+8); `tool_execution_service.py` `_get_code_fields` fix (+1/-1).

Leftovers (not needed for the stated requirements):
- All 43 docs/superpowers files and `.gitignore` edit.
- `rest_api/routers/assistant.py` (+130: partial-update validation, `MISSING_INTEGRATIONS_MESSAGE`, category merge, reindex helper) — config-field era refactor.
- `assistant_integration_validator.py` (`_git_configuration_problem`, notes plumbing) and `ToolkitSettingService.git_integration_problem` — save-time validation; the requirements say rely on tool/provider validation.
- `credential_validator.py` `is_github_app` tweak — unrelated fix.
- EPMCDME-15248 host-routed mode: `HostRoutedPools`, `API_HOST_FOR_WEB_HOST` use, `HostRoutedGitTool`, `_merged_schema`, `_arguments_for`, `_share_request_context`, `GitToolkit.get_host_routed_tools`, `get_git_tools_by_host`, `_git_integration_for_host`, `_stored_integration_for_host` (~250 src lines) — see Risk Indicators for the scope question.
- `utils.get_repo_name_from_link` (no src caller), `API_CLIENT_INIT_FAILED_*` message rewording (cosmetic), `resolve_default_branch`/`access_error` already deleted in ab6144e59 (absent from final diff).
Approximate relevance: ~780 of 1207 src insertions (~65%), ~1400 of 2385 test insertions; ~2200 of 7079 total (~30%).

### Architecture and Layers Affected
- Tool layer (`codemie_tools.git`): per-call pool, schemas, provider tools/toolkits.
- Service layer (`codemie.service.tools`): `ToolkitService.add_context_tools`, `ToolkitSettingService`, `ToolsService` (workflow/invoke lookup), `ToolExecutionService`.
- Settings/credentials (`codemie.service.settings`) — consumed, unchanged.

### Integration Points
- `SettingsService.get_git_creds(setting_id=...)` for the selected integration; `CodeRepoType.from_link` / `from_link_probing` for provider detection (probe only the stored integration URL).
- `get_llm_by_credentials` for tool LLM; `CodeMieTool` error path → `sanitize_string` (`codemie_tool.py` L87-91).
- Workflow `tool_node.py` L214 → `find_tool_from_config`; standalone invoke `tool_execution_service.py` L237.

### Patterns and Conventions
- Toolkits are `BaseToolkit` subclasses with `get_toolkit(configs, llm_model)` / `get_tools()`; tools are pydantic `CodeMieTool` with `execute(...)` and `args_schema`.
- Context-bound Git tools get data-source-suffixed names; per-call tools keep plain names.
- Workflow tool nodes call `execute(**args)` directly, so enforcement must live in execute (hence `_repo_scoped` wraps `execute`, not `_run`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists: `agents/agent-tools.md`, `agents/custom-tool-creation.md`, `agents/tool-overview.md`, `architecture/service-layer-patterns.md`, `development/error-handling.md`, `testing/`, `standards/` (git-workflow, code-quality cited by prior run). Not re-read in full here.

### Architectural Decisions
- Commit ee84220e5/9aa432842 (EPMCDME-15248): host-routed mode and "saving no longer requires a Git integration" were deliberate 15248 decisions.
- 4cc1559ce: CODE-context Git tools restored to exactly main's (no repo_link/branch, no override).
- ab6144e59: no default-branch resolution in provider toolkits; branches set per call and restored.
- fe62bf115: messages say "provide", not "pass" (sanitizer rule `\b(password|pwd|pass)(\s*[:=]\s*|\s+)(\S+)`).

### Derived Conventions
Commit subject `EPMCDME-14345: <imperative>`; ruff check/format; `PYTHONPATH=src poetry run pytest`.

---

## 4. Testing Landscape

### Existing Coverage (main)
- `tests/codemie/service/tools/test_toolkit_service_git_datasource_warning.py` — asserts the no-context warning (5 tests); will conflict with per-call registration.
- `tests/codemie_tools/git/test_git_toolkit.py` (39 lines), `test_git_utils.py`, `test_custom_git_api_wrapper.py`, `test_github_app_auth.py`, `tests/codemie/service/tools/test_toolkit_settings_service.py`, `test_tool_execution_invoke.py`.

### Reusable old-branch tests
- `tests/codemie_tools/git/test_repo_scope.py` (645) — reusable minus `TestHostRoutedPools` and `test_host_routed_requires_branch`; includes `TestMessagesSurviveSanitizer`, `TestRequiredBranch` (no carry-over), `TestGithubPerCallBranchAndPullRequest`.
- `test_git_tools_per_call_repo.py` (266) — reusable minus `test_host_routed_schema_requires_branch_where_every_provider_does`; includes `TestDataSourcePathUnchanged`.
- `tests/codemie/service/tools/test_toolkit_service_git_per_call.py` (435) — keep `TestRegistration` (drop host-routed case), `TestGetGitToolsForIntegration`, `TestBuildFailures`, `test_code_context_git_tools_identical_to_main`; drop `TestGetGitToolsByHost`, `TestHostLookupHardening`, `test_standalone_invoke_without_integration_uses_host_lookup`.
- `test_tool_service_git_per_call.py` (141) — reusable minus `test_workflow_tool_node_without_integration_uses_host_lookup`.
- `test_git_toolkit_branch_resolution.py` (163) — keep `TestBitbucketToolkitWithoutBranch`; "no default branch call" and client-init message tests depend on leftover changes.
- `test_toolkit_service_git_datasource_warning.py` modified version (warns on differing integrations).
- Leftover: `test_git_tools_host_routed.py`, `test_assistant_partial_update_validation.py`, `test_assistant_update_partial_semantics.py`, `test_assistant_integration_validator_git.py`, `test_credential_validator.py` edit, `test_git_utils_repo_name.py`.

### Testing Framework and Patterns
pytest (`pytest.ini`), `unittest.mock` patching of `SettingsService.get_git_creds`, provider `init_*_api_wrapper`, fake wrappers for pool tests.

### Coverage Gaps
Main has no tests for no-context Git tool registration, workflow lookup of Git tools without context, or the `_get_code_fields` invoke path (the latent AttributeError is untested).

---

## 5. Configuration and Environment

### Environment Variables
`GITHUB_BASE_BRANCH`/`ACTIVE_BRANCH` read via `get_from_dict_or_env` in `custom_github_api_wrapper.py` (L146-157) as wrapper defaults. No feature flag governs Git tools.

### Configuration Files
None specific; credentials come from Integrations (settings DB).

### Feature Flags and Deployment Concerns
None. No schema/model change needed by the old branch's final state (config fields were reverted).

---

## 6. Risk Indicators

- Scope ambiguity on EPMCDME-15248 host-routed mode (no integration selected). For "old code": the team text says "Git integration remains as is" and "must match the Git integration's host" (singular, selected); it was a separate sub-task; it adds ~250 src + ~400 test lines and a second credential-resolution path (`_git_integration_for_host`). For "keep": 15248's own requirement was "just use credentials for host (github, gitlab etc) and the agent will decide which repo"; commits ee84220e5/9aa432842 made it default when nothing is selected. Needs explicit user confirmation.
- Speculative: without host routing, a no-context Git toolkit with no selected integration would register no tools (or fall back to `get_git_creds` default lookup) — the behaviour must be decided in spec.
- `GitCredentials.base_branch` becoming Optional touches every provider path, including CODE-context builds.
- `test_toolkit_service_git_datasource_warning.py` on main asserts the current warning; it must change with the behaviour.
- `tool_execution_service.py` L315 latent `AttributeError` on main — small fix but outside strict scope; decide whether to include.
- Thread-safety: `RepoWrapperPool` per-repo RLock held across network calls; `_repo_scoped` mutates tool instance attributes — concurrency tests exist in old branch.
- GitHub default-branch protection relies on `github_base_branch` staying the repo default for WORK calls (pool sets only `active_branch`); BASE/PR calls temporarily set it.
- Sanitizer: any new agent-facing text containing "pass"/"user"/"key"+word will be masked.

---

## 7. Summary for Complexity Assessment

The change sits in the tool layer (`src/codemie_tools/git/`: new `repo_scope.py`, `tools.py`, `toolkit.py`, three provider toolkits and three provider tool modules, `utils.py`) and the tool service layer (`toolkit_service.py`, `toolkit_settings_service.py`, `tool_service.py`, optionally a one-line fix in `tool_execution_service.py`). Roughly 12-14 source files, all already implemented once on the old branch; main has not moved in these areas since the old merge-base (49bcba54e, 4 unrelated commits), so porting is low-conflict. Of the old branch's +7079 lines, about 30% (~780 src, ~1400 test) is relevant. The rest is docs/superpowers artifacts (+3485, unrelated tickets), router/validator refactors from the reverted config-field design, and the EPMCDME-15248 host-routed mode.

The technique is novel for this codebase: dynamic pydantic schema extension (`create_model`), wrapping `execute` via `__init_subclass__`, and a per-repository locked wrapper pool that sets and restores branch attributes. Only the selected-integration path is needed if host routing is excluded. Main has almost no tests for no-context Git behaviour, and its existing warning test will need to change. The old branch has about 1400 lines of targeted tests that can be reused after the host-routed cases are removed.

Key risks: (1) whether host-routed mode is in scope (the evidence points both ways), (2) making `GitCredentials.base_branch` Optional affects every path, (3) keeping CODE-context tools byte-identical to main, (4) concurrency in the pool, and (5) sanitizer-safe wording.

---

## 8. External References

None named by the task. The old branch `EPMCDME-14345_git-toolkit-repo-direct-settings` (head 18e659182) was inspected with git only, not checked out. Prior run artifacts: `docs/superpowers/tasks/2026-09-25-epmcdme-15248-git-tools-host-credentials/technical-analysis.md` (15248 original context quoted in Section 6) and `docs/superpowers/tasks/2026-09-28-epmcdme-14345-git-tools-repo-url-param/implementation-notes.local.md`.
