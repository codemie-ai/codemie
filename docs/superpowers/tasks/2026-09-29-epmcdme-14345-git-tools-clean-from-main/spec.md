# EPMCDME-14345 — Per-call Git tools without a CODE data source (clean port)

Branch `EPMCDME-14345_git-tools-per-call-repo`, cut from `origin/main` `daa82d68a`.
The previous branch `EPMCDME-14345_git-toolkit-repo-direct-settings` (head `18e659182`) is a
**reference only**. Port the symbols listed below from it; do not merge or cherry-pick it wholesale.

## Problem

On main, an assistant with the Git toolkit and no CODE context gets no Git tools. Only a warning
is logged (`toolkit_service.py` `add_context_tools`, ~L1150-1215). The team wants these assistants
to use the curated Git tools against a repository named in each call, the way the VCS toolkit
does. The data-source path must not change.

## Behaviour

| Assistant setup | Result |
|---|---|
| Git toolkit + one or more CODE contexts | Same as main: same tool names, schemas and descriptions. No per-call tools are added. |
| Git toolkit, no context, a GitHub/GitLab/Bitbucket integration selected on the toolkit | Per-call Git tools with plain (unsuffixed) names, built without a repository. |
| Git toolkit, no context, no integration selected | No Git tools. The warning is logged, as on main. Saving is flagged (see Save-time validation). |
| Git toolkit, no context, the selected integration is Azure DevOps | No Git tools. A warning is logged. Azure DevOps Repos still needs a CODE data source. Saving is not flagged. |

Per-call arguments, added to every curated tool's existing schema:
- `repo_link` (required, keep this name) on every tool.
- `branch` (required) on tools that work on a branch.
- `base_branch` (required) on `create_pull_request`, in addition to `branch`.
- Tools that do not work on a branch (list branches, `set_active_branch`, PR changes, PR comments) take `repo_link` only.

Semantics:
- The branch applies only to the call that supplies it. Each call sets the branch on a wrapper
  cached per repository and then restores it. Nothing carries over between calls.
- There is no default-branch fallback and no `resolve_default_branch` lookup.
- A pre-flight check runs before any network call. `repo_link` must be a URL on
  GitHub, GitLab or Bitbucket whose scheme and host must match the selected integration's
  (https in general; http only when the selected integration itself is http on that same host). If the check fails, the tool raises a `ToolException`. The pool never builds a
  client with credentials for a different host.
- Everything else is validated by the provider or the Git tool itself.
- GitHub keeps its existing default-branch write protection (`custom_github_api_wrapper.py`
  L344/L388). Per-call WORK calls set only `active_branch`, so `github_base_branch` stays the
  repository default.
- Bitbucket write tools raise a `ToolException` when no branch is set (`_branch_or_raise`).
  Behaviour does not change when a branch is configured.
- Agent-facing messages say "provide", never "pass". They must avoid any
  user/username/api key/access token + word pattern, so that `sanitize_string`
  (`src/codemie_tools/base/utils.py`) leaves them unchanged.

Workflows and direct invocation: a workflow tool node (`tool_service.find_tool_from_config`) or
a standalone invoke (`find_tool_by_invoke_request`) that names a Git tool, provides `repo_link`
and `branch` in its arguments, and has a Git integration selected, resolves to the per-call tool.
It must no longer fail to find the tool or raise a `KeyError` on `toolkits[GIT]`.

Bug fix: `tool_execution_service.py` L315 calls the non-existent
`AssistantService._get_code_fields`. Change it to `ToolkitService._get_code_fields`.

## Save-time validation (new, minimal)

A single rule is added inside main's existing flow. `AssistantIntegrationValidator.validate_integrations`
(`src/codemie/service/assistant/assistant_integration_validator.py` L43-83) is called from
`routers/assistant.py` `_validate_assistant_integrations` on both create and update. As before,
it is skipped when `skip_integration_validation` is true.

- **Condition.** The rule applies to the request's own toolkits only. It flags when all of these hold:
  1. A non-external Git toolkit (`ToolSet.GIT`) is present.
  2. No context entry of type CODE is present.
  3. No integration is selected on that toolkit: neither `toolkit.settings` nor any
     `tool.settings` is set. This mirrors the `effective_settings` logic at L275-277.
- **Partial-update guard.** The rule runs only when both `context` and `toolkits` are in
  `assistant_request.model_fields_set`. When either field is omitted, the stored value is unknown
  and the rule does not fire. The stored assistant is never loaded, and the router is not
  refactored. This can produce false negatives (the rule stays silent when it should warn), but
  never false positives.
- **Output.** For each tool of that Git toolkit, the rule appends a `MissingIntegration`
  (`toolkit="Git"`, `credential_type="Git"`, `settings_config_level=TOOLKIT`) to `main_missing`,
  before main's grouping step. Main's per-(toolkit, tool) de-duplication stops it from
  double-counting tools that the existing credential check already flagged.
- **Message.** No new text. The user sees main's existing message ("Assistant has N tool(s) which
  require integrations that are not configured.") and the router's response. This keeps the
  wording consistent and the response shape unchanged.
- **Azure DevOps.** The rule is structural only: it checks whether an integration is selected,
  never which provider that integration uses. An Azure DevOps integration selected with no context
  is therefore not flagged. It gets the runtime warning only.
- **Scope limits.** `collect_missing_integrations` (persisted assistants) and sub-assistant
  validation are unchanged.

## Components to port (from the old branch's final state)

- `src/codemie_tools/git/repo_scope.py` (new): `BranchArg`, `validate_repo_link` and the
  parse/host helpers, `RepoWrapperPool` (bind/get, per-repo lock, set-and-restore branch,
  `_build` refusing another host), and the message constants.
  **Exclude** `HostRoutedPools` and anything related to `API_HOST_FOR_WEB_HOST`.
- `src/codemie_tools/git/tools.py`: `with_repo_args`, `_repo_scoped` (wraps `execute`, because
  workflow nodes call `execute` directly), `RepoScopedTool`.
  **Exclude** `HostRoutedGitTool`, `_merged_schema`, `_arguments_for` and `_share_request_context`.
- `toolkit.py`: the `repo_pool` field, `scope_to`, and `GitToolkit.get_per_call_toolkit`.
  **Exclude** `get_host_routed_tools`.
- Provider toolkits: `for_integration` classmethods; the GitLab `_model_name` extraction.
- Provider tools: base class becomes `RepoScopedTool` with `branch_arg` ClassVars; GitHub
  `_create_branch_from`; Bitbucket `NO_BRANCH_MESSAGE` and `_branch_or_raise`.
- `utils.py`: `GitCredentials.base_branch: Optional[str] = None` and `NO_INTEGRATION_FOUND_MESSAGE`.
- Services: `ToolkitService.get_per_call_git_tools` / `_add_per_call_git_tools` and
  `selected_git_integration_ids`; `ToolkitSettingService.get_git_tools_for_integration`,
  `_resolve_git_integration`, `_build_git_tools_for_integration` and `GitIntegrationUnusable`;
  the two `get_per_call_git_tools` fallbacks in `tool_service.py`; the one-line fix in
  `tool_execution_service.py`.
- Validator: write the rule fresh as described above. Do not port the old branch's validator.

## Acceptance criteria

1. **AC1:** With CODE contexts, the Git tool names, args schemas and descriptions equal main's (snapshot test).
2. **AC2:** With no context and a selected GitHub, GitLab or Bitbucket integration, the curated tools are registered with plain names, and their schemas require `repo_link` and `branch` (plus `base_branch` on create_pull_request, and `repo_link` only on the branchless tools).
3. **AC3:** With no context and no selected integration, no Git tools are registered and the existing warning is logged. `test_toolkit_service_git_datasource_warning.py` changes only as far as this requires.
4. **AC4:** A `repo_link`'s scheme and host must match the selected integration's; a link that does not match, or that is on an unsupported host, raises a `ToolException` before any client is built or any network call is made.
5. **AC5:** A branch provided in one call is not used by the next call. No default branch is looked up.
6. **AC6:** For every agent-facing message constant, `sanitize_string(msg) == msg`. The output of `tool.run()` for at least one missing-argument case also survives unmasked.
7. **AC7:** Bitbucket write tools raise a `ToolException` when no branch is set. They are unchanged when a branch is set. The GitHub default-branch guard still refuses writes to the default branch.
8. **AC8:** Workflow and standalone-invoke lookup of a Git tool with no context resolves the per-call tool.
9. **AC9:** The `_get_code_fields` invoke path runs without an `AttributeError` (regression test).
10. **AC10:** An Azure DevOps integration with no context registers no Git tools.
11. **AC11:** No new dependencies, and no schema, API or UI changes. ruff and the existing Git and tool-service tests pass.
12. **AC12:** A create or update request with a Git toolkit, `context` set without any CODE entry, and no integration on the toolkit or its tools returns `has_missing_integrations=True` with Git entries under `credential_type="Git"`. With `skip_integration_validation=True`, it saves.
13. **AC13:** The same request produces no Git entry from the new rule when a CODE context is present, or when an integration is selected on the toolkit or on any of its tools.
14. **AC14:** A request that omits `context` or omits `toolkits` from `model_fields_set` produces no Git entry from the new rule, even when the stored assistant would match. Tests must use real `AssistantRequest` partial payloads.
15. **AC15:** The validator's existing tests pass unchanged. Main's per-tool de-duplication prevents double-counting when the existing credential check also flags Git.

## Non-goals

- The EPMCDME-15248 host-lookup fallback (`HostRoutedPools`, `HostRoutedGitTool`, `_merged_schema`, `get_host_routed_tools`, `get_git_tools_by_host`, `_git_integration_for_host`).
- The old router refactor (`_validate_integrations_on_update`, `_validate_merged_integrations` and the partial-update backfill from EPMCDME-14835, commit `bbf31dea1`). The old `git_integration_problem` rule, the "differing integrations" rule, and the old validator notes plumbing.
- Loading the stored assistant during validation. Applying the new rule in `collect_missing_integrations` or to sub-assistants.
- New validation message text or a new response field.
- Flagging Azure DevOps at save time.
- The `credential_validator` `is_github_app` tweak, `get_repo_name_from_link`, client-init message rewording, data-source override.
- Anything under `docs/superpowers` from the old branch, and its `.gitignore` edit.
- Per-call support for Azure DevOps Repos.
- New default-branch protection for GitLab or Bitbucket.
- Changes to the VCS toolkit, to settings or credential resolution, or to CODE-context tool construction.

## Testing

Port the old-branch tests listed in technical-analysis.md §4 ("Reusable old-branch tests") and
drop every host-routed case. Add the AC9 regression test. Update the warning test for AC3.
Add validator unit tests for AC12-AC15.
Run the tests with `PYTHONPATH=src poetry run pytest`.
