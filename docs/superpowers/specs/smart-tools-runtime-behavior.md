# Smart Tools runtime behavior (backend)

Ticket: EPMCDME-9163. Describes what the backend does with Smart Tools ON and OFF, and what the
`tool_selection_limit` means at each stage.

## Effective smart mode

- Derivation, unchanged: `smart_tool_selection_enabled = config.TOOL_SELECTION_ENABLED and assistant.smart_tool_selection_enabled`
  (`src/codemie/service/assistant_service.py`, `build_agent`).
- `assistant.smart_tool_selection_enabled` stays a stable boolean. The API schema does not change.
- `config.TOOL_SELECTION_LIMIT` is 3 and is the OFF limit.

## Limit semantics per stage

| Stage | Smart ON | Smart OFF |
|---|---|---|
| Agent assembly (`LangGraphAssistantBuilder.configure_agent_kwargs`, the only place the rule is derived) | `tool_selection_limit=None`, forwarded as-is | `tool_selection_limit=config.TOOL_SELECTION_LIMIT` (3) |
| `LangGraphAgent.__init__` (`resolve_tool_selection_limit`) | Explicit `None` is kept (uncapped). Omitted or non-positive resolves to `config.TOOL_SELECTION_LIMIT` | Explicit value is kept; omitted or non-positive resolves to `config.TOOL_SELECTION_LIMIT` |
| `create_smart_react_agent` | Selector `default_limit` becomes `config.TOOL_SELECTION_LIMIT` for `None` or non-positive values, used only as a bounded fallback count | Selector `default_limit` = limit |
| `SmartToolSelector.select_tools(limit)` | `None` is uncapped: ranked, available tools are returned up to `TOOL_SELECTION_MAX_BOUND_TOOLS` (128), with a warning reporting the dropped count. The agent then adds the unindexed registry tools (`bind_unindexed_tools`). Omitted or `0` uses `default_limit` (`0` never reaches the lookup as a zero search) | Truncates to `limit`; omitted or `0` uses `default_limit` |
| Selector search over-fetch | Lookup receives `limit=None` | Lookup receives `limit * 2` (6 for the default) |
| Empty selection fallback | `get_default_tools(count=default_limit)`, never `None` (`None` would return the whole registry) | `get_default_tools(count=limit)` |
| `ToolkitLookupService.get_tools_by_query(limit)` | `None` builds `SearchAndRerankTool(top_k=None)`. Omitted default is still 5 | Same as before |
| `SearchAndRerankTool` KNN | `k` = `MAX_KNN_CANDIDATES` (10000); `num_candidates = min(3 * k, 10000)` = 10000; `similarity = TOOL_SELECTION_MIN_SIMILARITY` (0.3) when set; text hits are fused only when KNN also returned them, so the cutoff bounds the result | `k = top_k * 3`, no `similarity`, text hits fused unfiltered |
| `SearchAndRerankTool` text search | `size = TEXT_SEARCH_SIZE` (100), unchanged. With the cutoff set, its hits are fused only when KNN also returned them, so they can reorder KNN hits but cannot add tools the cutoff rejected | `size = 100`, hits fused unfiltered |
| RRF rerank | Returns all fused results (`top_k` is `None`) | Returns `top_k` |

`None` is not unbounded in practice: technical limits (the provider's maximum bound tools) require a hard cap
instead of an open-ended selection, so the ON path is bounded by relevance and by a hard cap
(`TOOL_SELECTION_MAX_BOUND_TOOLS`) applied in the lookup and the selector. This is an agreed adjustment to the
original EPMCDME-9163 requirement of no fixed numeric limit under Smart ON:

| Setting (`src/codemie/configs/config.py`) | Default | Meaning |
|---|---|---|
| `TOOL_SELECTION_MIN_SIMILARITY` | `0.3` | Minimum KNN similarity for `top_k=None` requests. `None` disables the cutoff. Env-overridable; validated as `None` or a cosine in [-1, 1] |
| `TOOL_SELECTION_MAX_BOUND_TOOLS` | `128` | Most tools bound under Smart ON (the OpenAI and Azure maximum), applied in the selector, in `get_tools`, and on the supervisor toolset when the assistant has subagents (`_cap_supervisor_tools` reserves the handoff tools' slots and keeps the rest in assembly order, with a warning when it cuts). Validated as at least 1 |

- Metric: the tools index uses **cosine**. `get_elasticsearch` (`core/dependecies.py`) passes no
  `distance_strategy`, and langchain-elasticsearch defaults to `DistanceStrategy.COSINE`, so `similarity` is a
  raw cosine value. `0.3` was not calibrated against a live index: calibrate it per deployment with a few
  known queries ("create jira ticket", "search code", "send email").
- Each Smart ON request still makes two relevance-bounded lookups (one in `get_tools`, one in the selector).
  No cache is added. The selector re-selects only while no tools are selected, so it runs once per run.

## Toolkit universe (`ToolkitService.get_tools`)

Smart ON:

- Manual tool picks are ignored. The toolkit universe is the **relevance-bounded lookup plus skill toolkits**.
  The lookup query is `ToolkitLookupService.build_search_query_with_history(request)`.
- The lookup (`get_tools_by_query(limit=None, max_tools=TOOL_SELECTION_MAX_BOUND_TOOLS,
  exclude_tool_names=<gated tools>)`) drops the gated tools below from the flat reranked tool list, then keeps
  the first `TOOL_SELECTION_MAX_BOUND_TOOLS` tools in rank order (with a warning when it cuts), and only then
  groups them by toolkit. A toolkit's low-ranked tools therefore never crowd out higher-ranked tools in later
  toolkits, and gated tools take no slot. The result is filtered by the gates again, so the gate holds
  whatever the lookup returns; toolkits left empty are dropped.
- Author integration settings apply only to the lookup tools the author selected, matched by
  (toolkit name, tool name). Those tools go into a `ToolKitDetails` entry carrying the author toolkit's
  `settings` and `auto_credentials_lookup`, and each keeps its own tool-level ones. Lookup tools the author did
  not select get no author settings, toolkit-level or tool-level, and resolve credentials without the assistant
  (see "Credential scope" below). A lookup toolkit that mixes both is split into two entries with the same name:
  the author `ToolKitDetails` with only the selected tools, and a plain `ToolKit` with the rest. Downstream
  code handles the duplicate name: `get_core_tools` resolves each entry with its own details, `has_toolkit`
  and the FileAnalysis check use `any`, and `add_tools_with_creds` builds each toolkit name once (its
  `filter_tools` already unions the tools of all same-name entries). Manual tools missing from the lookup are
  never added back.
- Skill toolkits (resolved through `SkillContributionsResolver`) are appended whole when their name is new.
  When the name is already in the universe, the skill contributes only the tools missing from it, as a copy of
  the skill toolkit holding just those tools (a second entry with the same name, see above). The copy keeps the
  skill toolkit's own details, so skill tools never inherit a lookup or author entry's settings, and they resolve
  credentials without the assistant (see "Credential scope" below). Smart OFF keeps the skip-by-name merge.
- Code tools are not gated by `assistant.toolkits`. They are added whenever a CODE context exists.
- Git tools are not gated by `assistant.toolkits` under smart ON, like code tools: they are added whenever a CODE
  context exists, which meets the story's "all relevant integrations" criterion. This replaces the earlier exception
  (confirmed 2026-10-15) that kept them manual-gated because they include write-capable actions; the author chose
  option A1 on 2026-10-26 after review !4518 raised it, once credentials were scoped. The write-capable risk is
  closed by credential scope, not by gating: the Git tools the author selected are built with the assistant
  (`assistant_id`, so a pinned integration applies), every other Git tool is built with `assistant_id=None` and
  resolves from the invoking user's and project settings only. `_add_git_related_tools` receives the smart flag.
  Pinned by `test_smart_on_code_context_without_manual_toolkits_adds_git_tools` in
  `tests/codemie/service/tools/test_toolkit_service.py` and `TestGitToolsCredentialScope` in
  `tests/codemie/service/tools/test_smart_toolkit_credential_scope.py`.
- **Credential scope.** Only the tools the author selected may resolve credentials through the assistant (its
  pinned integration and the per-user mapping). `get_tools` passes the author's picks
  (`smart_toolkit_universe.author_selected_tool_keys`) to `get_core_tools`; `_initialize_toolkit_tools` marks every
  other tool `is_skill_contributed=True`, and `_initialize_tool` then calls `SettingsService.get_config` with
  `assistant_id=None`, so only the user and project handlers apply. This covers unselected lookup tools,
  feature-flag tools and skill tools, and closes the leak where a global (marketplace) assistant lent its author's
  pinned setting, matched by credential type only, to tools the author never picked. Smart OFF passes no picks and
  keeps the assistant for every tool. Author-selected tools keep today's resolution (assistant id, pinned setting
  matched by credential type), not an explicit `integration_id`, so the Smart OFF path is unchanged. The
  `is_skill_contributed` parameter and its `get_config` call line are the same as in MR !4565 (skill tool
  composition), which reaches the same result for skill tools through its `tool_origins` map; the two MRs differ
  only in how the flag is decided in `_initialize_toolkit_tools`, and whichever merges second combines the
  conditions (origin is a skill, or not an author pick). Open policy question, not changed here: with
  `assistant_id=None` the project handler still resolves project-level settings of `assistant.project` with no
  membership check, the same tier an unpinned auto-lookup slot uses with Smart OFF. Pinned by
  `tests/codemie/service/tools/test_smart_toolkit_credential_scope.py`.
- Lookup results are filtered before the augment step by the gates below. Each gated tool is blocked
  under the same condition that adds it on the manual path. The manual toolkit list is not an upper bound.

| Gated tools (name) | Allowed only when | Source of the condition |
|---|---|---|
| `config.DYNAMIC_WEB_SEARCH_TOOLS` (`google_search_tool_json`, `tavily_search_results_json`, `web_scrapper`) | customer feature `webSearch` AND request `enable_web_search` | `_augment_toolkits_with_feature_flags` |
| `config.DYNAMIC_CODE_INTERPRETER_TOOLS` (`code_executor`) | customer feature `dynamicCodeInterpreter` AND request `enable_code_interpreter` AND `FileSystemToolkit._is_code_executor_enabled()` | `_augment_toolkits_with_feature_flags` |
| `GENERATE_WORKSPACE_IMAGE_TOOL_V2` (`generate_workspace_image_v2`) | assistant `enable_image_generation is True` AND a request that does not set `enable_image_generation=False` | `_append_workspace_image_tool_if_enabled` |

Tools not in this table are ungated by feature flags. This includes the other FileSystem tools and every
other lookup toolkit, because no flag or entitlement mapping exists for them in the code. There is no
per-user entitlement check: the per-user inputs are the request opt-ins above.
- Feature-flag additions (web search adds the Research tools, code interpreter adds the FileSystem
  `code_executor`) apply on top of the universe. Under Smart ON they are decided by **tool presence** only:
  each flag tool missing from the universe is added on its own, so a lookup that ranked only `web_scrapper`
  still gets Google and Tavily search. Missing tools go into a copy of the same-name plain lookup `ToolKit`
  when one exists, otherwise into a new entry; an entry that carries settings (`ToolKitDetails`) is never
  extended. Smart OFF keeps the old rule, where an existing same-name toolkit or any present flag tool blocks
  the addition.

Smart OFF:

- The universe is `_merge_skill_toolkits(assistant)` (manual toolkits plus skill toolkits). Unchanged.
- No semantic lookup runs.
- Code-tool inclusion still follows `assistant.toolkits`.

## Fallbacks

| Condition | Behavior |
|---|---|
| Empty or absent query | No lookup. Universe is `_merge_skill_toolkits(assistant)`. Deterministic, no exception |
| Lookup raises (for example ES error) | `ToolkitLookupService.get_tools_by_query` returns `[]` (existing broad except); universe is `_merge_skill_toolkits(assistant)` |
| Lookup returns `[]` (disabled lookup, nothing above the similarity cutoff, a failed embedding call, or everything gated) | Universe is `_merge_skill_toolkits(assistant)`. Text-only matches no longer rescue an empty KNN result under `top_k=None` |
| The fallback is empty too | No core toolkits; a `SmartToolLookup` warning is logged |
| Selector raises | `select_tools` returns `([], [])` and the agent falls back to bounded defaults |
| Selection returns no tools | `get_default_tools(count=<bounded count>)` |

## Acceptance matrix

| Requirement | Test |
|---|---|
| ON forwards `tool_selection_limit=None`; OFF forwards the config limit (builder is the single source) | `tests/codemie/service/assistant/test_configure_agent_kwargs_confirmation.py::test_omitted_tool_selection_limit_is_derived_from_smart_flag`, `tests/codemie/service/test_assistant_service_smart_mode.py::TestConfigureLanggraphAgentToolSelectionLimit` |
| Limit normalisation (`NOT_GIVEN`/non-positive gives the default, `None` stays uncapped) | `tests/codemie/core/test_not_given.py::test_resolve_tool_selection_limit` |
| Explicit `None` survives `LangGraphAgent`; omitted resolves to config | `tests/codemie/service/test_assistant_service_smart_mode.py::TestLangGraphAgentToolSelectionLimit` |
| ON returns all ranked relevant tools; the lookup gets `limit=None` | `tests/codemie/agents/test_smart_tool_selection.py::TestUncappedToolSelection` |
| ON selection is capped at 128 tools with a warning | `tests/codemie/agents/test_smart_tool_selection.py::TestUncappedToolSelection::test_uncapped_selection_respects_provider_ceiling` |
| ON selection always binds the registry tools the lookup index cannot return (knowledge base, MCP, skill, `request_user_input`, repo-renamed code tools), ahead of ranked tools and inside the 128 ceiling, in the order assistant's own tools, then `request_user_input`, then ranked tools; OFF and capped selection never add them | `tests/codemie/agents/test_smart_tool_selection.py::TestUncappedToolSelection::test_uncapped_selection_keeps_unindexed_tools_bound` and the neighbouring `unindexed` tests |
| ON supervisor (subagents) toolset is capped at 128 tools, handoff tools kept; OFF is never capped | `tests/codemie/agents/test_langgraph_supervisor_tool_ceiling.py` |
| ON lookup blocks the workspace image tool unless the assistant enables image generation and the request does not disable it | `tests/codemie/service/tools/test_smart_toolkit_universe.py::TestImageGenerationGate` |
| ON fallback is bounded, never `None` | `tests/codemie/agents/test_smart_tool_selection.py::TestUncappedToolSelection::test_none_limit_fallback_is_bounded_default`, `::test_smart_react_agent_zero_limit_gets_bounded_default_count` (0 and `None`) |
| Lookup `limit=None` reaches the real `SearchAndRerankTool` and returns toolkits; omitted default is 5 | `tests/codemie/service/tools/test_toolkit_lookup_service.py::TestToolkitLookupLimit` |
| `top_k=None` uses the candidate ceiling; text search size unchanged | `tests/codemie/service/search_and_rerank/test_search_and_rerank_tool.py::TestUncappedTopK` |
| `top_k=None` KNN carries the similarity cutoff; `top_k=int` does not | `tests/codemie/service/search_and_rerank/test_search_and_rerank_tool.py::TestRelevanceBoundedKnn` |
| `top_k=None` fusion keeps only text hits that KNN also returned (the cutoff holds); `top_k=int` and a disabled cutoff fuse text hits unfiltered | `tests/codemie/service/search_and_rerank/test_search_and_rerank_tool.py::TestRelevanceBoundedFusion` |
| ON ignores manual tool picks; the lookup runs with `limit=None` | `tests/codemie/service/tools/test_toolkit_service.py::TestToolkitService::test_get_tools_smart_on_ignores_manual_toolkit_subset` |
| ON keeps skill toolkits next to the lookup, including skill tools missing from a same-name lookup toolkit | `tests/codemie/service/tools/test_toolkit_service.py::TestToolkitService::test_smart_on_with_query_keeps_skill_toolkits`, `::test_smart_on_skill_tool_already_in_lookup_is_not_duplicated`, `::TestMergeSkillToolkits::test_get_tools_smart_selection_keeps_skill_toolkits` |
| ON lookup tools the author selected inherit the author's integration settings; unselected tools get none, a mixed toolkit is split, and a duplicated toolkit name is built once | `tests/codemie/service/tools/test_toolkit_service.py::TestToolkitService::test_smart_on_lookup_toolkit_inherits_author_toolkit_settings`, `::test_smart_on_lookup_tool_inherits_author_tool_settings`, `::test_smart_on_author_tool_in_another_toolkit_is_not_inherited`, `::test_smart_on_partial_selection_splits_author_and_plain_entries`, `::test_smart_on_unselected_tools_of_author_toolkit_get_no_settings`, `::test_add_tools_with_creds_builds_a_duplicated_toolkit_name_once`, `tests/codemie/service/tools/test_toolkit_web_search_flag.py::test_smart_on_flag_tools_are_not_merged_into_an_author_settings_entry` |
| ON tools the author did not select resolve credentials without the assistant; the author's picks keep it; OFF keeps it for every tool | `tests/codemie/service/tools/test_smart_toolkit_credential_scope.py::TestAuthorSelectedToolKeys`, `::TestGetCoreToolsCredentialScope` |
| On a global assistant, the settings chain returns the author's pinned setting with the assistant id and the invoking user's own setting without it | `tests/codemie/service/tools/test_smart_toolkit_credential_scope.py::TestSettingsChainOnGlobalAssistant` |
| ON adds Git tools for a CODE context without the manual GIT toolkit; the author's picked Git tools use the assistant, every other Git tool `assistant_id=None`; OFF still needs the GIT toolkit | `tests/codemie/service/tools/test_toolkit_service.py::TestToolkitService::test_smart_on_code_context_without_manual_toolkits_adds_git_tools`, `tests/codemie/service/tools/test_smart_toolkit_credential_scope.py::TestGitToolsCredentialScope` |
| ON empty, failed or fully gated lookup falls back to `_merge_skill_toolkits`, with a warning when that is empty | `tests/codemie/service/tools/test_toolkit_service.py::TestToolkitService::test_smart_on_lookup_failure_falls_back_to_assistant_toolkits`, `::test_smart_on_lookup_filtered_to_empty_falls_back`, `::test_smart_on_empty_fallback_logs_warning` |
| ON `get_tools` lookup is capped at 128 tools over the ranked tool order, gated tools take no slot, exactly the ceiling is not truncated | `tests/codemie/service/tools/test_toolkit_service.py::TestToolkitService::test_smart_on_lookup_capped_at_max_bound_tools_with_gated_tools_excluded`, `tests/codemie/service/tools/test_toolkit_lookup_service.py::TestToolkitLookupRankedCap` |
| ON adds flag tools by tool presence; OFF still blocks on a same-name toolkit | `tests/codemie/service/tools/test_toolkit_web_search_flag.py::test_smart_on_code_interpreter_added_when_lookup_returns_file_system_without_executor`, `::test_smart_on_research_added_when_lookup_returns_research_without_web_search`, `::test_smart_off_existing_file_system_still_blocks_code_interpreter`, `::test_smart_on_lookup_with_only_web_scrapper_still_gets_the_search_tools`, `::test_smart_on_web_search_tool_in_another_toolkit_does_not_block_the_others` |
| OFF preserves manual toolkits and the skill merge | `tests/codemie/service/tools/test_toolkit_service.py::TestToolkitService::test_get_tools_smart_off_preserves_manual_toolkits` |
| ON includes feature-flag toolkits | `tests/codemie/service/tools/test_toolkit_service.py::TestToolkitService::test_smart_on_includes_feature_flag_toolkits` |
| ON empty query is deterministic, does not raise, and falls back to `_merge_skill_toolkits` | `tests/codemie/service/tools/test_toolkit_service.py::TestToolkitService::test_smart_on_empty_query_falls_back_deterministically`, `::test_smart_on_empty_query_falls_back_to_merged_skill_toolkits` |
| ON code tools are not gated by manual config | `tests/codemie/service/tools/test_toolkit_service.py::TestToolkitService::test_smart_on_code_tools_not_gated_by_manual_config` |
| End-to-end ON is uncapped through selector and mocked-ES lookup | `tests/codemie/agents/test_smart_tool_selection.py::TestSmartModeAcceptance::test_smart_on_uses_dynamic_runtime_unbounded_selection` |
| End-to-end OFF keeps the legacy cap and over-fetch | `tests/codemie/agents/test_smart_tool_selection.py::TestSmartModeAcceptance::test_smart_off_uses_legacy_manual_behavior` |

## Product decisions (ACs as amended)

Confirmed on 2026-11-12 and relayed by the developer after the !4518 review. The Jira story has no PO comment that
records them yet, so copy them there too.

| AC (EPMCDME-9163) | Decision |
|---|---|
| "Manual tool selection is ignored when Smart Tools flag is ON, actual toolset includes all relevant integrations" | Met for core and Git tools. **Exception:** the author's saved MCP tool picks stay an access boundary under ON. One MCP server connection carries the author's credentials and cannot be split per tool, so widening would let any user of a shared assistant run tools the author never picked on the author's credentials. |
| "dynamic search/usage of all available tools (no tools limit)" | The `TOOL_SELECTION_MAX_BOUND_TOOLS` ceiling (default 128) counts as "no tools limit". |

- **Bind priority at the ceiling:** the assistant's own tools, then tools the user adds in the chat (EPMCDME-15574,
  !4516, not merged yet), then `request_user_input`, then ranked lookup tools.
- **User notice:** when the ceiling drops tools (ranked selection, unindexed binding or the supervisor cap) the user
  gets one fixed streamed notice per run (`TOOLS_LEFT_OUT_NOTICE`, sent like `SURFACE_REJECTED_NOTICE`), with no
  counts, tool names or provider details.
- **Follow-up, not built:** if the PO wants MCP widened, the safe version is to widen only servers without a pinned
  integration. Servers with a pinned integration keep the author's saved tool list.
- codemie-ui !2110 copy ("Picks made here do not control which tools are used") contradicts the MCP exception and
  needs rewording there.

## Known consequences of ON

- Code tools and Git tools appear with a CODE context under ON even when the manual toolkit list is empty.
- A tool the author did not select runs on the invoking user's own integration, or the author's project-level
  integration when the user has none (see the open policy question under "Credential scope"). A user without a
  matching integration gets no config for that tool and it is skipped.
- With the similarity cutoff set, an uncapped lookup whose KNN branch returns nothing (nothing relevant, or a
  failed embedding call) returns nothing and falls back, instead of returning unfiltered text matches.

## Verification commands

```
poetry run pytest tests/codemie/agents/test_smart_tool_selection.py \
  tests/codemie/service/tools/test_toolkit_service.py \
  tests/codemie/service/tools/test_toolkit_lookup_service.py \
  tests/codemie/service/tools/test_toolkit_web_search_flag.py \
  tests/codemie/service/tools/test_smart_toolkit_credential_scope.py \
  tests/codemie/service/tools/test_smart_toolkit_universe.py \
  tests/codemie/configs/test_config_tool_selection.py \
  tests/codemie/service/search_and_rerank/test_search_and_rerank_tool.py \
  tests/codemie/service/test_assistant_service_smart_mode.py \
  tests/codemie/service/assistant/test_configure_agent_kwargs_confirmation.py \
  tests/codemie/core/test_not_given.py -v
```
