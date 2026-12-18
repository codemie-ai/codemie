# EPMCDME-9907 GitHub/GitLab tools resolve their own integration - Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** `github` and `gitlab` tools in one agent each resolve their own integration (URL, token) in any order; the datasource Git toolkit is diagnosed first, fixed only as the diagnosis dictates.

**Status:** Done. Tasks 1-5 and G1 are built. The datasource scenarios (a), (b), (c) no longer reproduce; the cause was the pinned-integration leak, fixed by Tasks 2-4 and G1 (repo-host gate). G2 and G3 were not implicated and were not built.

**Architecture:** Thread an optional keyword `tool_name` through the existing settings chain; one shared helper in `settings_util.py` decides "integration saved for this tool" for the mapping loop, `get_assistant_settings_id` and the global-assistant skip. No handler reorder, no new credential types.

**Tech Stack:** Python 3.12, pytest, ruff (follow `.ai-run/guides/standards/code-quality.md`, `testing/testing-patterns.md`). Commit per task using the repository's existing convention.

**Spec:** `spec.md` in this directory (plus `technical-analysis.md`).

## Global Constraints

- `tool_name` is a plain optional keyword, never derived from `tool_config.name`. Callers that omit it behave exactly as today.
- Forward `tool_name` to `retrieve_setting`/`_find_*` only when not None: existing tests stub those with fixed signatures (`test_folded_oauth_type.py:86`) and must pass unchanged.
- Known Git tool names: `GITHUB_TOOL.name`, `GITLAB_TOOL.name` (`codemie_tools/core/vcs/{github,gitlab}/tools_vars.py:19`).
- Out of scope: tool/client/config classes, `CredentialTypes.GIT` split, PAT provider guard, handlers 5-8 and handler order, OAuth guard (`settings.py:939-947`), the `"git"` substring fallback, `tool_creds`/`tool_execution_service`, the validation path (`tool_metadata_service.py:329`), data migration.

## Review Focus

- Named entry unshared/deleted: handlers 1, 3, 4 return no answer, never the sibling's row (Tasks 3, 4).
- Only one tool has an entry, or A is mapped and B pinned: B never gets A's integration (Task 4).
- Explicit `integration_id` for B plus a mapping for A only: B's id wins (Task 4).
- `GitlabConfig`, GitHub pinned first, no OAuth row: GitLab gets the GitLab row (Task 5).
- Legacy free-text names and toolkit-level settings still fall back (Task 3).

---

### Task 1: Datasource diagnosis and pre-build facts

**Files:** Create `tests/codemie/service/settings/test_git_datasource_scenarios.py`; read `toolkit_service.py:1294-1323,1704-1746`, `toolkit_settings_service.py:142-200`, `settings.py:870-886,951-959,1446-1479`, `git/utils.py:105-196`.

**Test-first:** yes - tests reproducing scenarios (a) GitHub datasource first + GitHub pinned, (b) GitHub first + nothing pinned, (c) GitLab first, at credential-lookup level (`get_git_tools_with_creds`, mocked `Settings.get_by_fields` over two stored rows) and toolkit-build level; each asserts today's observed outcome and fails where the user's report says a datasource should work.

- [ ] Write the scenario tests, run with debug logs (`Retrieve git creds for ...`, `settings.py:885`) in both datasource orders.
- [ ] Name the mechanism in the test module docstring (which lookup returned what, which tool the user called: read-file via code index vs Git toolkit).
- [ ] Record pre-build facts in the same docstring: names the UI/CLI write for github/gitlab in mapping rows and `ToolDetails.name`; count of stored Git settings whose url ends in `/` or has a path and are pinned. If names differ from `tool_definition.name`, stop and return the finding to the caller before Task 3.
- [ ] Decide which gated tasks (G1-G3) apply and state each as a criterion (spec criterion 11) before building it.

### Task 2: Thread `tool_name` through the chain

**Files:** Modify `src/codemie/service/settings/settings.py` (`get_config` :962, `_lookup_setting` :924, `_find_oauth_setting` :889, `_find_setting` :870, `_find_setting_by_repo_root` :951, `retrieve_setting` :1954), `settings_handler.py` (all handlers), `src/codemie/service/tools/toolkit_service.py:852`. Test: `tests/codemie/service/settings/test_tool_name_resolution.py` (new).

**Interfaces:** Produces: keyword-only `tool_name: Optional[str] = None` on every function above; handlers read it from `kwargs`/an explicit param and forward it to `super().handle`; `_initialize_tool` passes `tool_name=tool_definition.name`.

**Test-first:** yes - `get_config(GitlabConfig, ..., tool_name="gitlab")` with stubbed `retrieve_setting` receives `tool_name="gitlab"` on both the OAuth pre-lookup and the PAT lookup; without `tool_name` the stub's old signature is called.

- [ ] Write the failing test, run `pytest tests/codemie/service/settings/test_tool_name_resolution.py -v` (FAIL).
- [ ] Add the keyword along the full path, using a small helper that returns `{"tool_name": tool_name}` or `{}`.
- [ ] Re-run it plus `test_folded_oauth_type.py` (PASS).

### Task 3: Name-aware `get_assistant_settings_id` and shared helper

**Files:** Modify `src/codemie/service/settings/settings_util.py:87-107`. Test: `tests/codemie/service/settings/test_settings_util.py`.

**Interfaces:** Produces `classify_entry_name(tool_name: Optional[str], entry_name: Optional[str]) -> Literal["own", "other_git_tool", "unrelated"]` ("own": equal names; "other_git_tool": both are known Git tool names and differ); `get_assistant_settings_id(assistant, credential_type, tool_name=None)` and `search_assistant_settings(assistant, search_fields, settings, tool_name=None)`.

**Test-first:** yes - table over two Git tools (`github` GitHub row, `gitlab` GitLab row) in both toolkit orders: each name returns its own id, also when a toolkit-level setting exists; an entry for the other Git tool is never returned (including via the `"git"` substring test); a named entry whose row is deleted yields None, not the sibling; unknown names, no `tool_name`, and Jira with two tools keep today's first-match.

- [ ] Write the failing tests, run (FAIL).
- [ ] Implement: pass 1 over all toolkits/tools for an "own" entry with `settings` of the type (wins over toolkit-level); if one exists, return its id with no further scan. Pass 2 is today's scan, skipping "other_git_tool" entries.
- [ ] Log warning when `tool_name` is given, candidates of the type exist and none is "own"; log info when the substring branch answers.
- [ ] Run `test_settings_util.py` (PASS).

### Task 4: Name-aware mapping handler and global skip

**Files:** Modify `settings_handler.py:81,111-117,137-168`. Test: `tests/codemie/service/settings/test_settings_handler.py`.

**Interfaces:** Consumes Task 3 `classify_entry_name`, `search_assistant_settings(..., tool_name=)`.

**Test-first:** yes - mapping with entries `github`->G, `gitlab`->L returns each tool's row in both orders; only `gitlab` mapped: `github` call gets no answer from handler 1; A mapped and B pinned at assistant level: each own; "own" entry fails `_current_user_can_use_mapped_setting` or row missing: handler 1 falls to `next_handler()` without scanning others; mapping for A only plus `setting_id` for B: `BySettingIDSettingsHandler` answers B's row; global assistant pinned to GitHub: the GitLab tool still uses its own mapping (call at :81 receives `tool_name`). Existing single-entry tests unchanged.

- [ ] Write the failing tests, run (FAIL).
- [ ] Implement in the mapping loop: pass 1 on `config.name` "own" (stop on first own entry, answer or fall through), pass 2 today's loop skipping "other_git_tool" entries; forward `tool_name` to `search_assistant_settings` at :81, :140, :154.
- [ ] Run `test_settings_handler.py` (PASS).

### Task 5: Resolution through `get_config` and `_initialize_tool`

**Files:** Test: `tests/codemie/service/settings/test_tool_name_resolution.py`, `tests/codemie/service/tools/test_toolkit_service.py`.

**Test-first:** yes - `_initialize_tool` for `github` and `gitlab` tools of one assistant (two inclusion orders) builds `GithubConfig` url `https://github.com`-side and `GitlabConfig` url `https://git.epam.com` with distinct tokens; `get_config(GitlabConfig, tool_name="gitlab")` with GitHub pinned first and no OAuth row returns the GitLab row; Jira with two tools resolves by name, and as before with no name.

- [ ] Write tests, run `pytest tests/codemie/service/settings tests/codemie/service/tools/test_toolkit_service.py -v`; fix any gap in Tasks 2-4 rather than weakening the tests.

## Gated follow-up (outcome: G1 built, G2 and G3 not built)

### G1: Repo-URL gate for assistant-scoped handlers (spec item 3, criteria 4, 9) - built

As built, the gate compares hosts in Python (`settings_util.setting_matches_repo_host`) instead of reusing the query containment: a pinned or mapped setting is fetched by id, so the query cannot filter it.

**Files:** `settings_handler.py:73-168`; test `test_settings_handler.py`, `test_git_datasource_scenarios.py`.
**Test-first:** yes - `repo_link` for host A with a mapped/pinned integration for host B returns A's row; pin matching the link returns the pin; no match returns no credentials; explicit `setting_id`/`integration_id` is not gated; indexing callers (no `assistant_id`) unchanged.

- [ ] Apply the `credential_values` url pair already in `search_fields` through the same `Settings.get_by_fields` containment on the id lookups of handlers 1, 3, 4 (exact link, then root domain in the second pass); no Python URL comparison; key on the url pair, not `auth_type`; skip and continue the chain on mismatch.
- [ ] Measure queries per `get_git_tools_with_creds` for 1, 10, 30 datasources with a root-domain-only pin; note in the MR.

### G2: Tolerant repo-link/stored-URL match - not built (Task 1 did not implicate it)

**Files:** `base.py:437-477`, `settings.py:951-959`.
**Test-first:** yes - stored url with trailing slash or path matches the repo link (scenarios (a)/(b) pass).
- [ ] Add the criterion, implement in the query layer, not in handlers.

### G3: Empty credentials do not break toolkit build - not built (Task 1 did not implicate it; pre-existing, out of scope)

**Files:** `toolkit_settings_service.py:142-200`, `git/utils.py:105-130`, `toolkit_service.py:1704-1746`.
**Test-first:** yes - a datasource with no matching credentials is skipped with a log while the other datasource's tools still build.
- [ ] Add the criterion, implement, then confirm scenarios (a), (b), (c) pass in both datasource orders, pinned or not.
