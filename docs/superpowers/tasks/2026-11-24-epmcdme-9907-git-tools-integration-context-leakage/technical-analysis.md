# Technical Research

**Task**: git gitlab github toolkit integration credentials context (EPMCDME-9907)
**Generated**: 2026-11-24
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-9907
Gitlab and Github tools: Integration context leakage between tools causes authentication and incorrect URL usage errors

There are two observed cases related to the simultaneous integration of both Gitlab and Github within a single agent, which indicate that the execution context and integration values (especially 'URL') are being improperly shared or overwritten between tools. The issue typically appears in an agent with all tools from the 'GIT' section included.

Preconditions:

Valid and distinct integrations are configured for:
Gitlab: https://git.epam.com/
Github: https://github.com/
Agent includes access to all tools from the extra 'GIT' section.
New agent chat session is initiated after tools are added.
Case 1:

Agent is created with Gitlab tool (1st integration), then Github tool (2nd integration) is added.
In the resulting agent chat session:
Github tool always returns 'Bad credentials'
Gitlab tool works successfully with https://git.epam.com
Case 2:

Agent is created with Github tool (2nd integration), then Gitlab tool (1st integration) is added.
In the resulting agent chat session:
Github tool works as expected
Gitlab tool fails to access https://git.epam.com because it uses the 'URL' value associated with the Github integration (https://github.com/), resulting in connection errors
Root Problem:
The execution context for integrations appears to leak between Gitlab and Github tools. This results in authentication failures or misrouted requests, depending on the inclusion order and combination of the tools within the same agent.

Expected Result:

Each tool (Gitlab, Github) should maintain a completely distinct integration context, especially for critical values like 'URL' and credentials.
No cross-sharing or overwriting of integration data should occur, regardless of tool addition order or the combination used.
Both tools should always connect to their respective endpoints and use their correct credentials.

Affected Areas:
Integration context management for Gitlab/Github tools
Agent execution/session context isolation for GIT tools

Acceptance Criteria:
- When both Gitlab and Github tools are present in an agent, each consistently uses its own integration context without leakage.
- Agent authenticates and connects correctly to both https://git.epam.com (via Gitlab tool) and https://github.com/ (via Github tool), regardless of the inclusion order.
- Automated and manual tests confirm the complete separation of integration contexts between tools.
- No 'Bad credentials' errors or cross-URL usage occur in any agent/tool combination.

Repo notes: this is the CodeMie backend (Python, FastAPI, LangChain agents). Project guides live under .ai-run/guides/ (see AGENTS.md); start with .ai-run/guides/agents/agent-tools.md, tool-overview.md and langchain-agent-patterns.md. Focus on how the GIT toolkit (src/codemie/agents/tools/... git/github/gitlab) builds tools from integration credentials, how credentials/URL are resolved per tool (likely a shared Git config/ToolContext / settings dict being mutated or shared), and how the agent toolkit factory assembles multiple git tools into one agent. Identify the exact shared mutable state or cache/key collision that causes leakage, and which existing tests cover it.

---

## 2. Codebase Findings

Python 3.12, FastAPI, LangChain, SQLModel/Postgres (`pyproject.toml`). Tool code lives in `src/codemie_tools/`, platform wiring in `src/codemie/`. Branch `EPMCDME-9907_git-tools-context-leakage` has no commits ahead of `main`; no prior fix for this ticket exists in git log.

### Existing Implementations

Two separate "Git" tool families exist; the ticket's "GIT section" is ambiguous between them. Both resolve credentials through the same `SettingsService` lookup.

**Purpose A: a Github tool and a Gitlab tool in one agent each use their own integration (VCS toolkit, `ToolSet.VCS`).**
- `src/codemie_tools/core/vcs/toolkit.py:~20` `VcsToolkitUI` lists `azure_devops_git`, `github`, `gitlab` tools (names in `core/vcs/{github,gitlab}/tools_vars.py:19`).
- `core/vcs/github/models.py:22` `GithubConfig` and `core/vcs/gitlab/models.py:19` `GitlabConfig` both declare `credential_type = CredentialTypes.GIT`; each carries its own `url`/`token`. `GithubTool` (`github/tools.py:70`) and `GitlabTool` (`gitlab/tools.py:84`) hold `config` as an instance field and read `self.config.url`/`token` per call. No module-level or class-level state found in either tool or client (`github_client.py:44` builds a per-tool client lazily).
- Per-tool build: `ToolkitService._initialize_tool` (`src/codemie/service/tools/toolkit_service.py:775-892`). It finds the request's `ToolConfig` by tool name (`:838`, `_find_tool_config_by_name` `:985`), then calls `SettingsService.get_config(config_class=..., tool_config=..., assistant_id=..., user_id=..., project_name=...)` (`:852`). A fresh config object is built per tool (`:888/892`).
- `SettingsService.__CREDENTIAL_CONFIG_TO_TYPE` (`service/settings/settings.py:233-237`) maps `GithubConfig`, `GitlabConfig` and the datasource `Credentials` class all to `CredentialTypes.GIT`. GitHub and GitLab settings are the same credential type, told apart only by stored values.
- `SettingsService.get_config` (`settings.py:962-1015`): explicit `tool_config.tool_creds` short-circuit (`:982`); `tool_config.integration_id` becomes `integration_id` (`:984-985`); then `_lookup_setting` (`:924-948`) -> `_find_setting` (`:870-886`) -> `retrieve_setting` (`:1954`) -> `build_settings_handlers()` chain (`settings_handler.py:235-248`). `_find_setting` adds a URL filter only when `repo_link` is given; the VCS path passes none (`toolkit_service.py:852-859`).
- The only provider disambiguation that exists is an OAuth guard: `_EXPECTED_OAUTH_PROVIDER_BY_CONFIG` (`settings.py:917`) and `_lookup_setting` (`:946-947`) reject a GitLab-OAuth-marked row for `GithubConfig` (EPMCDME-14587). Nothing guards PAT rows.

**The settings handler chain** (`service/settings/settings_handler.py:235-248`), first non-empty answer wins:
1. `AssistantUserMappingSettingsHandler` (`:67-119`): when `assistant_id` is set and the user has a mapping (or workflow-scoped mapping), loops `tools_config` and returns the **first** entry whose integration has the requested `credential_type` (`:111-117`). It ignores `ToolConfig.name` (`rest_api/models/usage/assistant_user_mapping.py:37-41` stores `name` + `integration_id`) and ignores the `setting_id` that `get_config` passed.
2. `BySettingIDSettingsHandler` (`:122-131`): honours `setting_id`, checks `credential_type` only.
3. `GlobalAssistantSettingsHandler` (`:134-145`) and 4. `AssistantSettingsHandler` (`:148-168`): both call `search_assistant_settings(assistant, search_fields, None)` (`settings_util.py:102-107`) -> `get_assistant_settings_id(assistant, credential_type)` (`settings_util.py:87-99`). That function walks `assistant.toolkits` in stored order and returns the **first** setting id where a toolkit's setting matches the type, **or** a tool's name contains `credential_type.value.lower()` (`"git"` is a substring of both `github` and `gitlab`, `:93`), **or** a tool's setting has that type (`:96`). Order of inclusion in the agent decides which integration every GIT-type tool receives.
5-8. `DefaultSettingsHandler`, `UserSettingsHandler`, `GlobalUserSettingsHandler`, `ProjectSettingsHandler` (`:171-232`): match on `search_fields` only (type, project, user), so with several Git integrations the same row comes back for any Git-typed tool.
- Matches the symptoms: handlers 1, 3 and 4 select by credential type and inclusion order, not by tool or URL. Case 1 (Gitlab first) gives the Github tool the Gitlab integration (git.epam.com credentials, "Bad credentials" on GitHub). Case 2 (Github first) gives the Gitlab tool the Github integration (`https://github.com`). I read this from code; I did not run it live.
- Where the pinned integration reaches the lookup: `ToolKitDetails.get_tool_configs()` (`rest_api/models/assistant.py:172-173`) emits `ToolConfig(name=tool.name, integration_id=tool.settings.id)`. It feeds requests via `AssistantService.prepare_tools_config_from_toolkits` (`assistant_service.py:820-828`, used `:1015`; `routers/assistant/execution.py:132` uses it only when `request.tools_config` is empty). When a per-tool entry reaches handler 2 the right row returns, unless handler 1 answers first.

**Purpose B: git-datasource GIT toolkit (`ToolSet.GIT`, repo-bound tools)**
- `ToolkitService._add_git_related_tools` (`toolkit_service.py:1704-1746`) is called once per CODE context (`:1311-1323`). It calls `ToolkitSettingService.get_git_tools_with_creds` (`service/tools/toolkit_settings_service.py:142-200`) -> `SettingsService.get_git_creds(repo_link=...)` (`settings.py:1446-1479`) -> `get_config(Credentials, repo_link=...)`. This path matches the stored `url` against the repo link (`settings.py:882-886`), then the root domain (`:951-959`). It passes `tool_config` only from `tools_config` (not passed at `toolkit_service.py:1736`).
- Handlers 1, 3, 4 above run before the URL filter and ignore `repo_link`, so an assistant-pinned or user-mapped Git integration overrides URL matching here too.
- `toolkit_settings_service.py:188-191` copies `url/token/...` from creds into a local `configs` dict (new dict per call, no mutation of shared state). `GitToolkit.get_toolkit` (`codemie_tools/git/toolkit.py:90-104`) dispatches on `repo_type` to `CustomGitHubToolkit`/`CustomGitLabToolkit` (`git/github/github_toolkit.py:64`, `git/gitlab/gitlab_toolkit.py:40`). Each builds its own `GitCredentials` + API wrapper (`git/utils.py:133-196`) and tools hold `credentials=` and `api_wrapper=` as instance fields.
- Both providers' tools share names (`create_file`, `update_file`, `list_branches_in_repo`, `set_active_branch`... `git/github/tools_vars.py:17-120`; GitLab's `gitlab/tools_vars.py:18,34` reuses `update_file`, `update_file_diff`). They are renamed per datasource: `CodeToolkit._tool_name` (`agents/tools/code/code_toolkit.py:201-204`) appends the sanitized repo name via `adapt_tool_name` (`agents/utils.py:289-294`). Tools of two different repos do not collide. `filter_tools` (`toolkit_service.py:1483-1526`) matches by prefix `name + '_'`. Dedup by name happens only in the tool-search path (`:1019`).

**Other touched code**
- `ToolkitService._initialize_tool` helpers `_tool_reporting_the_missing_integration` (`:941`), `_integration_deliberately_absent` (`:968`).
- `service/tools/tool_metadata_service.py:285-370` `resolve_config` / `_convert_settings_to_config` (second route to `get_config`, used for validation).
- `service/tools/tool_execution_service.py:229-238` direct-creds path (`tool_creds` inline) is not affected by the handler chain.

### Decisions Already in the Code

- Provider-agnostic credential type: GitHub, GitLab, datasource Git share `CredentialTypes.GIT` (`settings.py:233-237`; `core/vcs/*/models.py`). Alternative: separate types. Reason: none found. An OAuth guard was added (EPMCDME-14586/14587, `settings.py:834-921`) with the comment that GIT is shared and a GitHub lookup "must never resolve an OAuth-marked (GitLab) Git setting" (`:930-932`). The same hazard for PAT rows is not guarded.
- Handler chain order is assistant mapping -> id -> assistant-pinned -> default -> user -> global -> project (`settings_handler.py:235-248`). Reason: recorded only as comments on the build function. Earlier analyses in `docs/superpowers/tasks/2026-07-28-epmcdme-13738-per-workflow-integration-scope/technical-analysis.md:125-132` describe it the same way.
- Stored -> read direction: assistant settings are stored per tool (`ToolDetails.settings`, `assistant.py:152`) but read back by credential type (`get_assistant_settings_id`). Mapping rows are stored per tool name (`ToolConfig.name`) but read by credential type (`settings_handler.py:111-117`). The caller knows the tool/config class; neither reader receives it.
- Convention for per-tool credentials: `tools_config` entries matched by tool name (`_find_tool_config_by_name`), then `integration_id` as `setting_id`.
- No `lru_cache`/module-level cache or ContextVar in `service/settings/` that holds integration data (grep: only the scheduler filter cache and LiteLLM credential cache). No mutable class attributes in the Git/VCS toolkits or tools found.

### Task Statements Checked Against the Code

- "execution context and integration values (URL) are being shared or overwritten between tools": partly. No shared mutable context object found; the sharing is in the lookup, which returns the same stored Setting row to both tools (`settings_util.py:87-99`, `settings_handler.py:111-117`). Tool/config instances are per-tool.
- "tools from the extra 'GIT' section": unverified which family is meant. The UI toolkit named GIT is `GitToolkitUI` (`git/toolkit.py:59`, `ToolSet.GIT`, datasource-bound, tool list without github/gitlab selection); the tools named `github`/`gitlab` are in `ToolSet.VCS`. Both go through the same lookup. What would settle it: the reporter's agent definition (toolkit names in `assistant.toolkits`).
- "Github tool returns Bad credentials / Gitlab uses github.com URL, depending on inclusion order": consistent with the order-dependent first-match in `get_assistant_settings_id` (toolkit/tool order) and `AssistantUserMappingSettingsHandler` (`tools_config` order). Not reproduced live.
- "Valid and distinct integrations configured": holds as a storage precondition; two Git-type settings exist per user with different `url` values, nothing in the lookup keys on `url` for the VCS path.
- Acceptance "Automated tests confirm separation": no existing test asserts it (see Section 4).

### Consumers of Changed Contracts

Anything that changes `get_assistant_settings_id`, `AssistantUserMappingSettingsHandler.handle`, or `SettingsService.get_config/_lookup_setting` affects every credential type, not only Git:
- `search_assistant_settings` callers: `settings_handler.py:81,140,154` only.
- `build_settings_handlers()` / `retrieve_setting` callers: `settings.py:1965`; `retrieve_setting` also used directly at `settings.py:1510` (`_try_gitlab_oauth_creds`) and `:886/903`.
- `get_config` consumers: `toolkit_service.py:852`, `tool_metadata_service.py:329`, `SettingsService.get_jira_creds/get_confluence_creds/get_xwiki_creds/get_git_creds/get_svn_creds` (`settings.py:1392-1537`), `get_credentials` for other types. Git creds callers: datasource indexing (`datasource/code/code_datasource_processor.py:115`, `docs_generation_service.py:174`, `git_faq_datasource_processor.py:109`), `credential_validator.py:167`, `routers/index/_common.py:140`, `datasource_health_check_service.py:317`, `tool_execution_service.py:480`.
- `ToolConfig.name` is written by `get_tool_configs` (`assistant.py:173`) and the mapping API; it is currently not read by the mapping handler.
- Existing handler tests mock `Settings.get_by_fields` and use one `tools_config` entry (`tests/.../test_settings_handler.py:63-168`); a name-aware or provider-aware change must still satisfy them or be reflected in them.

### Architecture and Layers Affected

Settings/credential resolution (`service/settings/settings.py`, `settings_handler.py`, `settings_util.py`); tool assembly service (`service/tools/toolkit_service.py`, `toolkit_settings_service.py`); tool/config models (`codemie_tools/core/vcs/*`, `codemie_tools/git/*`); assistant/mapping models (`rest_api/models/assistant.py`, `usage/assistant_user_mapping.py`).

### Integration Points

Postgres `Settings` rows (credential values `url`, `token`, `auth_type`...), `assistant_user_mapping` table (`tools_config` list of `{name, integration_id}`), GitLab OAuth token manager (`service/gitlab_oauth/token_manager.py`), GitHub/GitLab HTTP endpoints.

### Patterns and Conventions

Chain-of-responsibility handlers via `|`; Pydantic tool config classes with `credential_type`; classmethod services; per-tool instance fields for config. Guide `agents/agent-tools.md` / `tool-overview.md` describe toolkit layering; they do not mention shared Git credential type.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/agents/{agent-tools,tool-overview,langchain-agent-patterns,custom-tool-creation}.md` exist; none documents how Github/Gitlab integration is chosen when both share the Git type. `docs/superpowers/plans|specs/2026-07-24-git-datasource-optional-integration*` cover the datasource GIT toolkit integration being optional.

### Architectural Decisions
No ADR for the settings handler chain; prior task analyses describe it (`docs/superpowers/tasks/2026-07-28-epmcdme-13738-per-workflow-integration-scope/technical-analysis.md:125-132`; `2026-07-23-epmcdme-13666-.../technical-analysis.md:208-214`). Inline: EPMCDME-14586/14587 comments at `settings.py:834-836, 905-921`.

### Derived Conventions
Per-tool integration = `tools_config` entry named after the tool; credential type is the coarse key, with OAuth provider as the only finer key.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/settings/test_settings_handler.py`: handler chain with mocks (mapping handler `:63-168`, scope `:321+`, access `:398+`, chain order `:304-311`); uses a single `tools_config` entry, never two of one credential type.
- `tests/codemie/service/settings/test_settings_util.py:138-163`: `get_assistant_settings_id` for `aws` only.
- `tests/codemie/service/settings/test_folded_oauth_type.py:80-135`: `_lookup_setting` GitHub never resolves GitLab-OAuth row (the one existing GitHub-vs-GitLab isolation test).
- `tests/codemie_tools/core/vcs/{github,gitlab}/` (`test_tools.py`, `test_models.py`, `test_github_app_auth.py`, `conftest.py`): tool behaviour with a given config.
- `tests/codemie_tools/git/` (`test_git_toolkit.py`, `test_git_utils.py`, `test_github_app_auth.py`, `test_gitlab_budget_attribution.py`): datasource GIT toolkit wrappers.
- `tests/codemie/service/tools/test_toolkit_service.py` (`_add_git_related_tools` `:1079-1120`, mocked), `test_toolkit_settings_service.py`, `test_missing_integration_tool.py`.

### Testing Framework and Patterns
pytest (`pytest.ini`), `unittest.mock` patch/MagicMock, `monkeypatch` on `SettingsService.retrieve_setting` with classmethod stubs (`test_folded_oauth_type.py:83-91`).

### Coverage Gaps
- No test with two Git-typed tools/mapping entries (github + gitlab) resolving distinct settings.
- No test of `get_assistant_settings_id` with `git` type or with tool names `github`/`gitlab`.
- No `_initialize_tool` test for two VCS tools in one assistant.
- Mapping handler never tested with `ToolConfig.name` or `setting_id`.

---

## 5. Configuration and Environment

### Environment Variables
None specific to Git credential resolution found in this path (credentials are DB-stored settings).

### Configuration Files
None governing it. `GithubConfig.url` default `https://api.github.com` (`github/models.py`).

### Feature Flags and Deployment Concerns
None found for this area. Stored `Settings` rows are encrypted and decrypted in `retrieve_setting` (`settings.py:1969-1982`).

---

## 6. Risk Indicators

- Selection by credential type only in handlers 1, 3, 4 (`settings_handler.py:111-117, 137-168`; `settings_util.py:87-99`): affects every credential type that has two or more tools in one assistant, not only Git. Any change is shared by Jira, Confluence, AWS, Azure DevOps, etc.
- `get_assistant_settings_id` matches by substring (`"git" in "github"`/`"gitlab"`, `settings_util.py:93`); other types with similar names may also cross-match.
- Handlers 5-8 return the first Git row for the user for both tools when nothing is pinned and the user has several Git integrations; the leak is not limited to pinned/mapped assistants.
- Datasource GIT path: assistant/mapping-selected integrations override URL matching (`settings.py:882-886` runs after handlers 1-4); an existing mechanism that already serves "match by repo URL" (`_find_setting` with `repo_link`, `_find_setting_by_repo_root` `:951-959`) is bypassed rather than extended.
- Ticket scope ambiguity: "GIT section" can mean `ToolSet.GIT` (datasource) or `ToolSet.VCS` tools; both share the root cause but have different call paths.
- Existing handler tests are heavily mocked and could mask or break on signature changes (`test_settings_handler.py`).
- Speculative: a fix that keys selection by tool name or URL changes lookup results for existing assistants that rely on first-match behaviour (including `get_global_assistant` pinned settings and user mappings stored with names that do not match tool names).
- Speculative: `ToolConfig.name` in mappings may not always equal the tool name used at lookup (datasource Git uses `ToolSet.GIT.name`, `toolkit_settings_service.py:161`).
- No live reproduction done; root cause is from code reading.

---

## 7. Summary for Complexity Assessment

The leak is in credential resolution, not in the tool objects. `GithubTool`, `GitlabTool` and the datasource Git toolkits each hold their own config/credentials as instance fields; no module-level state, cache or ContextVar shares integration data. Both providers use one `CredentialTypes.GIT`, and `SettingsService.get_config` -> `build_settings_handlers()` selects the stored Setting by credential type. Three handlers (`AssistantUserMappingSettingsHandler`, `GlobalAssistantSettingsHandler`/`AssistantSettingsHandler` via `get_assistant_settings_id`) take the first match in `tools_config`/`assistant.toolkits` order and ignore tool name, URL and the explicit `setting_id`. That reproduces the order-dependent symptoms in both cases.

Layer surface is narrow in files (`settings_handler.py`, `settings_util.py`, possibly `settings.py` and `toolkit_service.py`) but the functions are shared by all credential types and by datasource indexing, so blast radius is wide. No novel patterns; the chain-of-responsibility and `tools_config` conventions already exist, and there is a precedent for provider disambiguation (the OAuth guard).

Test posture: handler and OAuth-guard tests exist but all use mocks and a single entry; nothing covers two Git-typed tools. Documentation of the resolution order is thin (prior task analyses only). Main risks: shared-by-all-types blast radius, ambiguity of which "GIT" toolkit the ticket means, unreproduced root cause.

---

## 8. External References

None named by the task.

## Facts Added by Review

Researched for the names the spec relies on, after the analysis above was written. Read like the facts layer; where a line here contradicts one above, this one was read later.

- Where defined: `tool_definition` is a `codemie_tools.base.models.Tool` (`src/codemie_tools/base/models.py:153-188`, field `name: str` at :154). It is built by `Tool.from_metadata(...)` from a `ToolMetadata`, `name=metadata.name` (:181). Not a Pydantic field of `ToolDetails`; it is the registry's definition object.
- Values for the Git-family tools: `GITHUB_TOOL.name="github"` (`src/codemie_tools/core/vcs/github/tools_vars.py:19`), `GITLAB_TOOL.name="gitlab"` (`.../gitlab/tools_vars.py:19`). Both registered in `VcsToolkitUI.tools` (`src/codemie_tools/core/vcs/toolkit.py:27-33`) with AzureDevOps Git. The LangChain tool class carries the same string (`name: str = GITHUB_TOOL.name`, `core/vcs/github/tools.py:72`; `GITLAB_TOOL.name`, `core/vcs/gitlab/tools.py:81`).
- How it is obtained: `ToolMetadataService._get_tool_and_toolkit_definitions(tool_name, toolkit_name)` (`src/codemie/service/tools/tool_metadata_service.py:112-137`) calls `toolkit_provider.get_tool(tool_name)` (`src/codemie_tools/base/toolkit_provider.py:295-318`): `lru_cache`d, returns the first tool in `get_tools()` whose `tool.name == name` (exact match). The input is `assistant_tool.name`, so on this path `tool_definition.name == assistant_tool.name` by construction.
- What it does today on the path the task changes (`ToolkitService._initialize_tool`, `src/codemie/service/tools/toolkit_service.py:775-892`):
- Consumers of `tool_definition.name` (`src` search for `tool_definition.name`): only `toolkit_service.py:838` and `:961`. Other callers of `_get_tool_and_toolkit_definitions` are `tool_metadata_service.py:151` (`requires_credentials`) and `:175` (`get_config_class`); they use `tool_name` as the input, not `.name`.
- Where defined: `ToolDetails(Tool)` (`src/codemie/rest_api/models/assistant.py:148-158`), redeclares `name: str`; adds `label`, `settings_config`, `settings: Optional[SettingsBase]`, `user_description`, `auto_credentials_lookup: bool = True`. Parent `Tool` is the same class as above (`assistant.py:21` imports it). `ToolKitDetails.tools: list[ToolDetails]` (:163). Value is stored with the assistant as the author or UI saved it; the model does not tie it to a registry name.
- Other creator: `ToolsService.get_toolkit` builds `ToolDetails(name=tool_name, settings=...)` for workflow tool configs (`src/codemie/service/tools/tool_service.py:108-119`); migration `1935354d6b50_...py:316` also builds one.
- `get_assistant_settings_id(assistant, credential_type)` (`src/codemie/service/settings/settings_util.py:87-99`): per toolkit in stored order, a toolkit-level `settings` of that credential type wins; otherwise per tool, `credential_type.value.lower() in tool.name.lower() and tool.settings` (:93, substring) or `tool.settings.credential_type == credential_type` (:96). It reads `tool.name` as a substring text, not an exact key. Called only from `search_assistant_settings` (`settings_util.py:103`), used by `GlobalAssistantSettingsHandler` and `AssistantSettingsHandler` (`settings_handler.py:137-168`).
- `ToolKitDetails.get_tool_configs()` (`assistant.py:172-173`): `ToolConfig(name=tool.name, integration_id=tool.settings.id)` for each tool with `settings`. So `ToolDetails.name` becomes `ToolConfig.name` of assistant-pinned entries. Consumers of that list: `assistant_service.py:820-828` (`prepare_tools_config_from_toolkits`), `tool_service.py:135, 143, 180, 209`.
- `assistant_integration_validator.py:283, 287`: `tool.name` passed as `tool_name` to `CredentialValidator.validate_tool_credentials`; `:345-346` as `tool=` and `label` of the missing-tool report. Validator resolution (`ToolMetadataService.resolve_config`, `tool_metadata_service.py:329-335`) calls `SettingsService.get_config` without a tool name; `_convert_settings_to_config` (`:344-385`) sets `ToolConfig.name = tool_settings.name` (the integration's name, not the tool name). Git toolkit validation goes through `SettingsService.get_git_creds(... repo_link=None ...)` (`credential_validator.py:165-176`).
- `tool_service.py:191-192` (`names = {tool.name ...}` filter), `:221-223` (`tool_name in tool.name` substring on LangChain tools, then exact).
- `rest_api/a2a/utils.py:174, 177, 188` (skill id/name from `tool.name`); `iac_export/exporters/assistant.py:164` (`name=tool.name`).
- `ToolConfig.name` (`src/codemie/core/models.py:594-597`) and the mapping `ToolConfig` (`rest_api/models/usage/assistant_user_mapping.py:37-41`): the mapping service stores slots keyed by the name the client sends (`assistant_user_mapping_service.py:85-102`); empty `integration_id` means "no integration" for regular tools (:99-102). The mapping handler ignores the name (`settings_handler.py:111-117`).
- Datasource Git lookups use another name: `_find_tool_config_by_name(tools_config, ToolSet.GIT.name)` (`toolkit_settings_service.py:161`; `ToolSet.GIT = "Git"` at `codemie_tools/base/models.py:76`/`:118`; `.name` of the enum member is `GIT`, `.value` is `Git`). Plugin uses `ToolSet.PLUGIN.value` (`plugin_tools_delegate.py:131`, `plugin_tools_info_service.py:60`).
- Tool identity is the exact registry string (`tool.name == name`, `toolkit_provider.py:313`); the first registry match wins and is cached (`lru_cache`, :295). Names are not namespaced by toolkit.
- Two keyings coexist for assistant-pinned integrations: exact name via `get_tool_configs()` -> `_find_tool_config_by_name`, and substring-on-credential-type via `get_assistant_settings_id` (`settings_util.py:93`). Reason: none found.
- Mapping slots are keyed by client-supplied `name`, and `_initialize_tool` looks them up by the registry name (`toolkit_service.py:838`). Other toolkits use the same convention with their own names (`mcp/toolkit_service.py:1097, 1136`; `plugin_tools_delegate.py:131`).
- "`ToolkitService._initialize_tool` passes `tool_definition.name`" (spec Required behaviour 1): `tool_definition.name` is in scope at `toolkit_service.py:838` and equals `assistant_tool.name` by lookup; today it is not passed to `SettingsService.get_config` (:852-859). Holds as an available value.
- "an assistant tool (`ToolDetails.name`) is saved under that name" (spec 2): holds for assistants: `get_assistant_settings_id` iterates `toolkit.tools` with `tool.name` and `tool.settings` (`settings_util.py:92-98`). A stored `ToolDetails.name` is free text from the author or UI; the code does not check it against `tool_definition.name`.
- "a mapping entry (`ToolConfig.name`) ... saved under that name" (spec 2): mapping handler reads `tools_config` entries but not `.name` (`settings_handler.py:111`); names stored are what the client sent (`assistant_user_mapping_service.py:88-102`). Unverified here: which names the UI/CLI sends for github/gitlab (client is outside this repository).
- "Mapping or tool names that differ from the tool name at lookup (the datasource uses `ToolSet.GIT.name`) get no name benefit" (spec Risks): holds. Datasource passes `"GIT"` at `toolkit_settings_service.py:161`.
- `SettingsService.get_config` caller on the tool path: `toolkit_service.py:852` (the one the spec changes). Another caller: `tool_metadata_service.py:329` (validation path, no tool name available there beyond its `tool_name` argument; its `tool_config.name` is the integration name, `:368-371`).
- `get_assistant_settings_id` and `search_assistant_settings`: one caller each (`settings_util.py:103`; `settings_handler.py:140, 154`).
- `ToolKitDetails.get_tool_configs()`: `assistant_service.py:826`, `tool_service.py:135, 143, 180, 209`.
- `ToolDetails.name` readers beyond settings: validator (`assistant_integration_validator.py:283-287, 345-346`), `tool_service.py:191-192, 221-223`, `a2a/utils.py:174-188`, `iac_export/exporters/assistant.py:164`.
