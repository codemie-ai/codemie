# EPMCDME-9907: GitHub and GitLab tools resolve their own integration

## Problem

An agent with both a `github` and a `gitlab` tool, each with its own integration, gives both tools the same
integration. Which one depends on the order the tools were added: GitHub gets GitLab's credentials ("Bad
credentials"), or GitLab gets `https://github.com/`. The repo-bound datasource Git toolkit (`ToolSet.GIT`) showed
a related, order-dependent failure (see Datasource observation); it came from the same pinned-integration leak
and is fixed by the repo-host gate.

## Root cause of the VCS-tool leak (assumption: read from code, not reproduced live)

Tool and config objects are per-tool; no shared mutable state was found (technical-analysis.md section 2). The
leak is in credential resolution. GitHub, GitLab and datasource Git all use `CredentialTypes.GIT`
(`service/settings/settings.py:233-237`). Three handlers in the chain pick by credential type and position only:

- `AssistantUserMappingSettingsHandler` (`settings_handler.py:111-117`) takes the first `tools_config` entry of
  that type and ignores `ToolConfig.name`.
- `GlobalAssistantSettingsHandler` and `AssistantSettingsHandler` (`settings_handler.py:137-168`) call
  `get_assistant_settings_id` (`settings_util.py:87-99`), which takes the first toolkit or tool of that type in
  stored order. Its name check is a substring test, and "git" is in both "github" and "gitlab".

For repo lookups these handlers also run before the URL filter in `_find_setting` (`settings.py:882-886`), so a
pinned integration beats URL matching. This is the defect behind the datasource observation below.

## Datasource observation (resolved)

**Outcome.** After the changes on this branch (name-aware resolution and the repo-host gate), scenarios (a), (b)
and (c) no longer reproduce (confirmed by the reporter). The cause was the pinned-integration leak above: a
pinned or mapped integration answered for every repo and ignored the repo link. The datasource order was not
itself a factor. The static trace below predates this confirmation and is kept as the investigation record.

User observation as first reported. An assistant with two code datasources, a
github.com repo and a git.epam.com GitLab repo:

- (a) GitHub datasource first, GitHub integration pinned: the GitLab datasource can read a file, the GitHub one
  cannot.
- (b) GitHub datasource first, nothing pinned: the GitHub datasource reads, the GitLab one does not.
- (c) GitLab datasource first: both work, pinned or not.

Static trace by an investigator (read-only, not run, low confidence on order dependence; superseded by the
outcome above):

- `add_context_tools` loops datasources in `assistant.context` order (`toolkit_service.py:1294-1323`). Each
  call builds its own `GitToolkit` from its repo link and calls `get_git_tools_with_creds` with
  `tool_config=None` (`toolkit_service.py:1736`, `toolkit_settings_service.py:161`). No shared state across
  datasources and none that depends on order was found, so the order dependence is NOT explained.
- Handlers 1, 3 and 4 return a pinned or mapped setting by id and ignore the repo-link filter. A GitHub pin
  would therefore reach the GitLab datasource too, the opposite of (a).
- The unpinned lookup is an exact string match on the repo link (`base.py:437-477`). The fallback
  `_find_setting_by_repo_root` matches the bare domain only (`settings.py:955-958`, `core/utils.py:363`), so a
  stored URL with a trailing slash or a path matches neither.
- With no match, `get_git_creds` returns empty `Credentials` (`settings.py:1544-1545`) and
  `GitCredentials.model_post_init` raises for non-GitHub providers (`git/utils.py:129-130`), so that
  datasource's toolkit build fails uncaught. A GitHub repo with an empty token passes that check (`token is not
  None`) and fails later with an auth error.
- The Git toolkit takes its base URL from `repo_link`, not from the integration; only the token comes from the
  integration (`git/utils.py:136,170`).
- The datasource Git toolkit appears to have no read-file tool; file reads may go through the code index, which
  uses no Git credentials. Which tool the user called is unconfirmed.

## Required behaviour

1. A tool resolving credentials passes its own name. `ToolkitService._initialize_tool` passes
   `tool_definition.name`. The name is a plain optional keyword `tool_name`, never derived from
   `tool_config.name` (on the validation path that holds the integration's name). It travels the full path:
   `get_config`, `_lookup_setting`, `_find_oauth_setting`, `_find_setting`, `_find_setting_by_repo_root`,
   `retrieve_setting`, the handler `kwargs`, `search_assistant_settings` (including the call at
   `settings_handler.py:81`) and `get_assistant_settings_id`. Callers that do not pass it behave exactly as
   today.
2. Name-aware selection, for every credential type. When `tool_name` is given and a mapping entry
   (`ToolConfig.name`) or an assistant tool (`ToolDetails.name`) is saved under that name with the right
   credential type, that integration is used. An entry that fails the existing access or type check is skipped
   as today. One shared helper ("integration saved for this tool") serves the mapping loop,
   `get_assistant_settings_id` and the global-assistant skip at `settings_handler.py:81`.
   - Other credential types: if no entry is saved under the name, the current first-match by type applies
     unchanged.
   - `github` and `gitlab` tools (the known Git tool names, `core/vcs/{github,gitlab}/tools_vars.py:19`): an
     entry saved under the other known Git tool's name is never a candidate, in the name pass and in the
     fallback scan alike (including the "git" substring test). A named entry that is skipped (access check,
     deleted or unshared row) ends that handler's answer; the handler does not scan other entries. Entries
     whose names match no known tool, legacy free-text names and toolkit-level settings still fall back as
     today.
3. Repo-host gate (built; confirmed as the cause of the datasource observation, item 6): repo lookups match by
   host first. When a `repo_link` is given (the `credential_values` url pair in `search_fields`), the
   assistant-scoped handlers take a mapped or assistant-pinned integration only if its stored `url` is on the
   repo's host (`settings_util.setting_matches_repo_host`, host compared case-insensitively). As built, this is
   a host comparison in Python, not the query's containment; the gate keys on the url pair, not on `auth_type`.
   A mapped or assistant-pinned integration on another host is skipped and the chain continues; if nothing
   matches there are no credentials. A pin or mapping for another host no longer overrides the repo URL. An explicit `setting_id` or
   `tool_config.integration_id` is outside the gate. Only chat-time `get_git_tools_with_creds` (which passes
   `assistant_id`) changes; the indexing callers pass `setting_id` and no `assistant_id`, so handlers 1, 3 and 4
   never run for them. Handler order is unchanged.
4. The OAuth provider guard (`settings.py:939-947`) is unchanged.
5. Logging: at warning, when a name is given, candidates of the type exist and none carries it; at info, when
   the substring branch of `get_assistant_settings_id` answers. Both let legacy names be counted.
6. Datasource diagnosis (done). Scenarios (a), (b) and (c) no longer reproduce after the name-aware resolution
   and the repo-host gate (item 3), confirmed by the reporter. The mechanism was the pinned-integration leak.
7. Candidate datasource fixes the diagnosis did not implicate, so they were not built:
   - tolerant matching between the repo link and the stored URL (trailing slash, path) (G2);
   - handling of the empty-credentials case without an uncaught exception in the toolkit build (G3), a
     pre-existing behavior and out of scope.

## Decisions

- Scope covers both the `github`/`gitlab` VCS tools and the datasource Git toolkit, over VCS tools only — user
- Integration is matched by tool name via the existing `tools_config` name convention, over provider or URL
  inference — user
- The lookup is name-aware for all credential types, with fallback to first-match by type, over Git-only or
  strict no-fallback — user
- An unpicked integration with several Git integrations keeps today's first-Git-row behaviour, with no provider
  guard for PAT rows — user
- For the `github` and `gitlab` tools, a tool with a name never takes another tool's saved integration; entries
  matching no known tool, legacy free-text names and toolkit-level settings still fall back, and other types
  keep first-match fallback, over keeping the fallback for these tools (narrows the earlier fallback decision
  for these tools) — user, answers AR-1
- The datasource part of the fix was diagnosis-first, over building the repo-URL gate on the assumption that
  pinned integrations cause it — user. Outcome: the pinned-integration leak was the cause, the gate was built
  and the observation no longer reproduces.
- The name is threaded as an optional kwarg through the existing chain, over reordering handlers or splitting
  `CredentialTypes.GIT` into per-provider types (a data migration)
- For repo lookups, URL match gates the assistant-scoped handlers (mapping, pinned), and explicit `setting_id`
  keeps its place, over putting URL matching above every handler
- The substring name test in `get_assistant_settings_id` stays as the fallback path, over removing it (it would
  change results for existing assistants)
- A pin or mapping whose URL does not match a repo link is skipped and, with no match, no credentials are used,
  over using the pin as a last resort (which keeps sending its token to another host)
- The URL gate compares hosts in Python (`setting_matches_repo_host`), over reusing the `credential_values`
  containment in the query (changed during implementation; the pin is fetched by id, so the query cannot gate it)
- Stored names must equal `tool_definition.name`, checked before building, over an alias list or provider
  inference

## Acceptance criteria

1. With a `github` and a `gitlab` tool, each with its own pinned integration, each tool resolves its own
   integration (URL and token) in both inclusion orders, via assistant-tool settings and via mapping entries,
   and the stored names equal `tool_definition.name`.
2. The same holds when the integrations sit at toolkit level plus per-tool entries: a per-tool entry saved under
   the tool's name wins.
3. Tools whose names match no saved entry resolve exactly as before, except the `github` and `gitlab` tools
   (criterion 7). The existing single-entry handler tests in
   `tests/codemie/service/settings/test_settings_handler.py` pass unchanged.
4. For a datasource repo link, an integration whose URL matches the link is used
   even when the assistant pins or maps a Git integration for another host. If the pinned or mapped
   integration matches the link, it is used.
5. Non-Git credential types resolve as before when no name is passed or no entry carries the name.
6. Automated tests cover all of the above (see test plan). A manual check with a real GitHub and a real GitLab
   integration in one agent is recorded in the MR.
7. Through the assistant-scoped readers (handlers 1, 3, 4), the `github` tool never receives the `gitlab`
   tool's integration and the reverse, when only one tool has an entry, when one is mapped and the other pinned,
   or when a named entry was unshared or deleted. A mapping for one tool does not override an explicit
   `integration_id` for the other.
8. For the GitLab config, with GitHub pinned first and no OAuth row, the GitLab tool gets the GitLab row.
9. For a repo link with a pin or mapping for another host and no integration matching the link, no credentials
   are returned.
10. After the fix, scenarios (a), (b) and (c) each pass: both the GitHub and the GitLab datasource work, pinned
    or not, in either datasource order. Met: they no longer reproduce (confirmed by the reporter), and
    `TestUserScenarios` covers them.
11. No candidate fix in item 7 was implicated by the diagnosis, so none was built.

## Non-goals

- No change to tool, client or config classes, and no split of `CredentialTypes.GIT`.
- No provider guard for PAT rows and no change to handlers 5-8. A user with several Git integrations who picked
  none for a tool still gets the first Git row.
- No change to the handler order, the OAuth guard, or the "git" substring fallback.
- No change to direct-credential paths (`tool_creds`, `tool_execution_service`).
- No data migration of stored settings or mappings.
- Handlers 5-8 still answer when handlers 1, 3 and 4 give none: a tool whose named entry was skipped may then
  receive the user's first Git row.
- The validation path (`ToolMetadataService.resolve_config`, `credential_validator.py:165-176`) resolves
  without a tool name; it only checks that credentials exist and is left as is.
- No tolerant URL matching (G2) and no change to how a failing Git toolkit build affects other datasources (G3).

## Test plan

- Resolution table over two Git integrations (GitHub URL, GitLab URL), both inclusion orders, at the
  `get_assistant_settings_id`, mapping handler and `SettingsService.get_config` levels: each tool name returns
  its own setting.
- Fallback: names that match nothing, and calls with no `tool_name`, return today's result (other types, and
  legacy names for Git).
- Extra rows: one tool mapped and the other not; mapped for A and pinned for B; named entry unshared or deleted
  (handlers 1, 3, 4 must not return the sibling's row); explicit `integration_id` for B with a mapping for A
  only; `GitlabConfig` with GitHub pinned first and no OAuth row.
- Datasource: `repo_link` for host A with an integration pinned or mapped for
  host B returns A's integration; with the pin matching the link it returns the pin; with no match anywhere it
  returns no credentials.
- Two-datasource scenarios (a), (b), (c): kept as regression tests in `test_git_datasource_scenarios.py`
  (credential lookup and tool assembly).
- `_initialize_tool` with two VCS tools in one assistant builds `GithubConfig` and `GitlabConfig` with distinct
  URL and token.
- Regression: one other credential type (e.g. Jira) with two tools resolves by name, and with no name as before.
- Existing `test_settings_handler.py`, `test_settings_util.py`, `test_folded_oauth_type.py` and
  `test_toolkit_service.py` pass.

## Before building

- Done: scenarios (a), (b) and (c) diagnosed (item 6).
- Read one stored mapping row and one stored assistant tool entry for a github/gitlab agent (or the UI and CLI
  code that writes them) and record the names.
- Count stored Git settings whose url ends in `/` or has a path and that assistants pin.
- Count queries per `get_git_tools_with_creds` before and after the gate for 1, 10 and 30 code datasources,
  with a pin that matches only in the root-domain pass (the chain then runs twice per repository).

## Risks

- Root cause of the VCS-tool leak was read from code; the datasource scenarios no longer reproduce after the
  fix (confirmed by the reporter).
- A Git toolkit build that raises (empty credentials on a non-GitHub repo, unknown repository type) aborts tool
  assembly for every datasource. This predates the fix and is out of scope (G3). One case now ends there
  earlier: a non-GitHub datasource with a pin for another host and no integration for its own host used to get
  the wrong token and fail on auth; it now gets no credentials.
- The lookup is shared by every credential type. The repo-host gate changes only chat-time
  datasource tools (`toolkit_settings_service.py:156-162`): assistants that pin a Git integration for another
  host now get the URL-matching one, or none. Pins whose stored URL ends in a slash or has a path may stop
  matching and yield no credentials; the count above measures this. Indexing callers are unaffected (no
  `assistant_id`).
- Stored names written by the UI and CLI are unverified: a mismatch with `tool_definition.name` silently
  restores the old fallback for that tool. Confirmation from the UI and CLI owner is still open.
- `github` and `gitlab` are two tools of one toolkit, so a toolkit-level setting applies to both and still
  falls back (a user decision); mapping or tool names that differ from the tool name at lookup (the datasource
  uses `ToolSet.GIT.name`) get no name benefit.
- An unpicked integration with several Git integrations still leaks first-row (non-goal), also after a skipped
  named entry (handlers 5-8).
