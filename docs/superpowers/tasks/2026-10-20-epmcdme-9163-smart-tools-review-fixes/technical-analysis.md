# Technical Research

**Task**: smart tool selection toolkit lookup search rerank
**Generated**: 2026-10-20
**Research path**: codegraph

---

## 1. Original Context

Implement the review fix plan for EPMCDME-9163 (Smart Tool upgrade backend), the file docs/superpowers/tasks/2026-10-13-epmcdme-9163-smart-tool-upgrade-backend/review-fix-plan-2026-10-20.md (read it fully — it is the requirements source, including the verification table and the agreed decisions D1/D2). Summary of requirements:
- Story rules: with Smart ON, manual tool selection is ignored (Scenario 3). Where the story is silent, keep the behaviour from before this branch (no regressions). Smart OFF is unchanged.
- D1 (Task A): the Smart ON toolkit universe is the lookup result plus skill toolkits. Manual tool picks are not added back. Author integration settings still apply to lookup toolkits and tools whose name matches the assistant's own (toolkit-level settings/auto_credentials_lookup; tool-level settings/auto_credentials_lookup). An empty query or an empty/failed lookup falls back to _merge_skill_toolkits(assistant), with a warning log when that is empty too.
- D2 (Tasks B, C): bound the uncapped lookup by relevance. Add TOOL_SELECTION_MIN_SIMILARITY, sent as the ES knn "similarity" only when top_k is None. Check the tools index similarity metric and suggest a default. Add a provider-safety ceiling TOOL_SELECTION_MAX_BOUND_TOOLS=128, applied in SmartToolSelector._extract_tool_names when limit is None, with a warning log.
- Task D: under Smart ON, _augment_toolkits_with_feature_flags decides by tool presence (has_any_tool), appending missing flag tools to the existing same-name toolkit. Smart OFF is unchanged.
- Task E: one source for the limit rule. Keep the derivation in LangGraphAssistantBuilder.configure_agent_kwargs, remove AssistantService._resolve_tool_selection_limit and its param plumbing, and add resolve_tool_selection_limit(limit, default) to core/not_given.py for LangGraphAgent.__init__, SmartToolSelector.select_tools and _bounded_limit.
- Task F: fix the _build_smart_react_workflow type to int | None; update the get_tools docstring and the SECURITY NOTE.
- Task G: update docs/superpowers/specs/smart-tools-runtime-behavior.md and plan.md Task 5 (status section in place of the missing docs/superpowers/plans path). The MR resolution note is handled later.
Constraints: TDD, existing tests must keep passing except the ones the plan names for update. The branch is EPMCDME-9163_smart-tool-upgrade-backend, base main.

---

## 2. Codebase Findings

### Existing Implementations
- `src/codemie/service/tools/toolkit_service.py`
  - `get_tools` (:526). Smart branch at :573-586: no query gives `_merge_skill_toolkits(assistant)`. With a query it calls `get_tools_by_query(query, limit=None)` and then `_filter_smart_lookup_by_feature_flags`. The augment step runs at :593 with no smart flag. Docstring at :548-549 still says "when no toolkits configured".
  - `_filter_smart_lookup_by_feature_flags` (:224-270). SECURITY NOTE at :229-234. Uses `model_copy(update={"tools": kept})` for partial toolkits.
  - `_augment_toolkits_with_feature_flags` (:273-365). Local `has_toolkit` and `has_any_tool` helpers. Research is added at :322-336 only if `not has_toolkit(ToolSet.RESEARCH) and not has_any_tool(DYNAMIC_WEB_SEARCH_TOOLS)`. FileSystem/`code_executor` follows the same pattern at :347-363. Also called by `_augment` (2 callers in total).
  - `_merge_skill_toolkits` (:459-489). Returns `assistant.toolkits` plus skill toolkits, de-duplicated by name, resolved through `SkillContributionsResolver.resolve_skills_for_assistant`. Returns `list[ToolKitDetails]`.
  - `get_core_tools` (:703) → `_initialize_toolkit_tools` (:735) passes `toolkit_details=assistant_toolkit` (the toolkit object itself) to `_initialize_tool`.
  - `_tool_reporting_the_missing_integration` (:941) and `_integration_deliberately_absent` (:967) read `settings` and `auto_credentials_lookup` through `getattr(..., default)`.
- `src/codemie/service/tools/toolkit_lookup_service.py`: `get_tools_by_query` (:283-400) builds `SearchAndRerankTool(top_k=limit)` and groups docs into `ToolKit`. The broad `except` returns `[]` (:398-400). It also returns `[]` when `TOOL_SELECTION_ENABLED` is false (:309). `_setup_elasticsearch_index` (:207) calls `get_elasticsearch(index_name, deployment)`.
- `src/codemie/service/search_and_rerank/tool.py`: `MAX_KNN_CANDIDATES=10_000`, `TEXT_SEARCH_SIZE=100` (:67-68). In `_knn_vector_search` (:124-177), `top_k=None` gives `k=10000`. The knn body is built at :155-161 and has no `similarity` key. `_text_search` (:180) always uses `size=100`. `_rrf_fusion` (:112) passes `top_k` to `RRF`.
- `src/codemie/service/search_and_rerank/rrf.py:64`: `exact + reranked[: self.top_k]`. `None` keeps everything.
- `src/codemie/agents/smart_tool_selector.py`: `select_tools` (:71). Normalisation at :103-105 (`NOT_GIVEN` or `<=0` gives `default_limit`). `search_limit = None if limit is None else limit*2` (:123). `_extract_tool_names` (:216-253) returns untruncated names when `limit is None`. Helpers `_limit_reached` (:256) and `_append_tool_names` (:261).
- `src/codemie/agents/smart_react_agent.py`: `create_smart_react_agent` (:41, `tool_selection_limit: int | None = 3`). `_build_smart_react_workflow` (:154) declares `tool_selection_limit: int` at :159. `_bounded_limit` (:219-223). `_execute_tool_selection` (:226).
- `src/codemie/agents/langgraph_agent.py`: `__init__` normalisation at :221-226 (`NOT_GIVEN` or int `<=0` gives `config.TOOL_SELECTION_LIMIT`). `_build_single_agent` (:351) forwards the limit.
- `src/codemie/service/assistant_service.py`: `_resolve_tool_selection_limit` (:486-489). It is called in `build_agent` at :583, and the result is passed to `_configure_langgraph_agent` (:492-518, param `tool_selection_limit: ToolSelectionLimit = NOT_GIVEN`) around :648.
- `src/codemie/service/assistant/assistant_engine_builder.py`: `configure_agent_kwargs` (:282-303) holds the same `NOT_GIVEN` derivation (:300-303).
- `src/codemie/core/not_given.py`: `_NotGiven` enum, `NOT_GIVEN`, `ToolSelectionLimit = int | None | _NotGiven`. It has no helper functions today.

### Architecture and Layers Affected
- Config: `src/codemie/configs/config.py:801-812` (`TOOL_SELECTION_ENABLED`, `TOOL_SELECTION_THRESHOLD=3`, `TOOL_SELECTION_LIMIT=3`, `TOOLS_INDEX_NAME`).
- Core: `core/not_given.py`.
- Service: `ToolkitService`, `ToolkitLookupService`, `SearchAndRerankTool`/`RRF`, `AssistantService`, `LangGraphAssistantBuilder`.
- Agent runtime: `LangGraphAgent`, `smart_react_agent`, `SmartToolSelector`.
- Docs: the spec and plan.md.

### Integration Points
- Elasticsearch through `get_elasticsearch` (`core/dependecies.py:108-119`). It builds an `ElasticsearchStore(client, index_name, embedding, custom_index_settings)` with no `distance_strategy` and no strategy override, so the library default applies. In langchain-elasticsearch that default is believed to be cosine, but the installed version was not checked.
- Two lookups per Smart ON request: `get_tools` (no name filter) and `SmartToolSelector.select_tools` (`tool_names_filter` = registry names).
- `get_tools_by_query` is also called by `workflows/assistant_generator/nodes/validation/validate_tools_node.py`, which is unaffected unless `top_k is None`.

### Patterns and Conventions
- Models: `ToolKit` (`codemie_tools/base/models.py:191`) has no `settings` or `auto_credentials_lookup` fields. `ToolKitDetails(ToolKit)` (`rest_api/models/assistant.py:158`) adds `settings: SettingsBase | None` and `auto_credentials_lookup: bool = True`. `Tool` (:153) and `ToolDetails(Tool)` (:145) follow the same split.
- `model_copy(update=...)` is the existing way the code derives toolkits (`_filter_smart_lookup_by_feature_flags`).
- The `NOT_GIVEN` sentinel separates "omitted" from an explicit `None` (uncapped).
- Log format `Component: Message. Key=Value`, through `codemie.configs.logger`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/development/configuration-patterns.md`: add values to central `config.py` and do not read env vars in feature code.
- `.ai-run/guides/data/elasticsearch-integration.md`: build ES query bodies inside services or repositories (as `tool.py` already does).
- `docs/superpowers/specs/smart-tools-runtime-behavior.md` (110 lines):
  - Limit table at :13-29.
  - Universe at :31-65, including ":59 augment step is unchanged".
  - Fallbacks at :67-74. Line :71 says an empty query gives `[]`, which is stale: the code already uses `_merge_skill_toolkits`.
  - Acceptance matrix at :76-92.
  - "Known consequences" at :94-100.
- `docs/superpowers/tasks/2026-10-13-.../plan.md`: Task 5 (:128-144) lists the nonexistent `docs/superpowers/plans/2026-10-13-smart-tool-upgrade-backend.md`. Every step checkbox in plan.md is unticked.

### Architectural Decisions
- D1 and D2 are in the fix plan.
- Git tools stay gated by `assistant.toolkits` under Smart ON. This is a recorded decision in spec :40-45.
- SECURITY NOTE: the lookup is deliberately not scoped to manual toolkits.

### Derived Conventions
- Tests patch `ToolkitLookupService.get_tools_by_query` and `_merge_skill_toolkits` at class level.
- Feature-flag gating mirrors the augment conditions.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/tools/test_toolkit_service.py`: `test_get_tools_smart_on_ignores_manual_toolkit_subset`, `test_get_tools_smart_off_preserves_manual_toolkits`, `test_smart_on_includes_feature_flag_toolkits`, `test_smart_on_empty_query_falls_back_deterministically`, `test_smart_on_code_tools_not_gated_by_manual_config`, `test_smart_on_code_context_without_manual_toolkits_adds_no_git_tools`.
- `test_get_tools_smart_selection_ignores_skill_toolkits` sits next to the `_merge_skill_toolkits` tests (`test_get_tools_calls_merge_skill_toolkits`, `test_cross_skill_deduplication`, ...). The exact file was not resolved by the index.
- `tests/codemie/service/tools/test_toolkit_web_search_flag.py`: covers `_augment_toolkits_with_feature_flags` directly.
- `tests/codemie/service/tools/test_missing_integration_tool.py` and `tests/codemie/service/assistant/test_auto_lookup_and_explicit_none.py`: integration-settings semantics.
- `tests/codemie/service/search_and_rerank/test_search_and_rerank_tool.py`: `TestUncappedTopK` (`test_search_tool_none_top_k_uses_candidate_ceiling`, `test_none_top_k_is_accepted`, `test_none_top_k_text_search_size_unchanged`) and `test_knn_vector_search_with_large_top_k`.
- `tests/codemie/service/tools/test_toolkit_lookup_service.py`: `TestToolkitLookupLimit`.
- `tests/codemie/agents/test_smart_tool_selection.py`:
  - Selector tests: `test_select_tools_without_limit_returns_all_ranked_available_tools`, `..._passes_unbounded_search_limit`, `test_select_tools_zero_limit_means_default_limit`, `test_select_tools_omitted_limit_uses_default_limit`, `test_none_limit_reaches_select_tools_uncapped_on_selection_node`, `test_extract_tool_names`.
  - Acceptance tests `test_smart_on_uses_dynamic_runtime_unbounded_selection` and `test_smart_off_uses_legacy_manual_behavior`. Both call `_resolve_tool_selection_limit`.
  - Limit tests at :593-606.
- `tests/codemie/service/test_assistant_service_smart_mode.py`: `TestResolveToolSelectionLimit` (`test_smart_on_resolves_to_uncapped_limit`, `test_smart_off_resolves_to_config_limit`), `TestConfigureLanggraphAgentToolSelectionLimit` (`test_smart_on_forwards_smart_flag_and_uncapped_limit`, `test_smart_off_forwards_config_limit`, `test_omitted_limit_is_derived_from_smart_flag`), `TestLangGraphAgentToolSelectionLimit`.
- `tests/codemie/service/assistant/test_configure_agent_kwargs_confirmation.py`: covers `configure_agent_kwargs`.

### Testing Framework and Patterns
- pytest with `unittest.mock.patch` on classmethods.
- Mocked ES client (`self.es.search`) in the search tests.
- `ToolRegistry`/`ToolKit` fixtures built inline.

### Coverage Gaps
- None of these behaviours has a test today:
  - A knn `similarity` key in the request body.
  - The ceiling in `_extract_tool_names`.
  - Smart-ON augment when a same-name toolkit lacks the flag tools.
  - Lookup failure under Smart ON reaching `_merge_skill_toolkits`.
  - Author settings carried onto lookup toolkits.
- `core/not_given.py` has no unit tests.

---

## 5. Configuration and Environment

### Environment Variables
- `TOOL_SELECTION_ENABLED` (False), `TOOL_SELECTION_THRESHOLD` (3), `TOOL_SELECTION_LIMIT` (3), `TOOLS_INDEX_NAME` (`codemie_tools`), all at `config.py:805-812`.
- `config.DYNAMIC_WEB_SEARCH_TOOLS` and `config.DYNAMIC_CODE_INTERPRETER_TOOLS` are referenced by the gating and augment code. Their line numbers were not resolved.
- `TOOL_SELECTION_MIN_SIMILARITY` and `TOOL_SELECTION_MAX_BOUND_TOOLS` do not exist yet.

### Configuration Files
- `src/codemie/configs/config.py` (pydantic settings class).

### Feature Flags and Deployment Concerns
- Customer features `webSearch` and `dynamicCodeInterpreter`, request `enable_web_search` / `enable_code_interpreter`, and `FileSystemToolkit.is_code_executor_enabled()`.
- The tools index is rebuilt on startup (`index_all_tools`, which deletes and recreates it), so a mapping change takes effect on restart.

---

## 6. Risk Indicators

- **Similarity scale.** The ES knn `similarity` parameter is compared against the raw vector similarity, not `_score`. With cosine that means a cosine value (-1..1), not `(1+cos)/2`. Neither the mapping nor the langchain-elasticsearch default was checked live. Speculative: confirm `GET codemie_tools/_mapping` → `vector.similarity` before picking a default, and calibrate against real queries, as the plan requires.
- **Text search stays unbounded.** The cutoff bounds only KNN. `_text_search` still returns up to 100 hits (`TEXT_SEARCH_SIZE`), and RRF with `top_k=None` keeps every fused doc. Even after Task B, a Smart-ON lookup can still return up to roughly 100 tools from text matches. Task C's ceiling of 128 covers binding only in the selector; `get_tools` itself has no ceiling.
- **Model type mismatch (Task A).** Lookup results are `ToolKit`/`Tool`, which do not declare `settings` or `auto_credentials_lookup`. `model_copy(update=...)` does not validate, and how pydantic v2 handles keys that are not fields was not verified. Speculative: building a `ToolKitDetails`/`ToolDetails` might be safer. Downstream readers use `getattr` with defaults, so either approach is read correctly.
- **A test that conflicts with D1.** `test_get_tools_smart_selection_ignores_skill_toolkits` asserts the opposite of D1 (skills kept), and the plan does not list it for update. Spec :38 and the "Known consequences" bullet :96-97 say the same thing.
- **Spec drift.** Fallback row :71 ("empty query gives []") already disagrees with the code at `toolkit_service.py:578-579`.
- **Task E blast radius.** `_resolve_tool_selection_limit` has 7 callers: `build_agent`, plus test helpers in `test_smart_tool_selection.py` (both acceptance tests) and `test_assistant_service_smart_mode.py`. `configure_agent_kwargs` has 6 callers.
- **`_augment_toolkits_with_feature_flags` has two callers** (`get_tools` and `_augment`). The new flag needs a default of `False` so the second caller keeps its current behaviour.
- **Lookup returns `[]` in two cases.** It returns `[]` both on an exception and when `TOOL_SELECTION_ENABLED` is false (:309). With D1, both cases fall back to `_merge_skill_toolkits`.

---

## 7. Summary for Complexity Assessment

The change touches four source layers and the docs:
- Config: two new settings in `config.py`.
- Core: a helper in `core/not_given.py`.
- Service: `toolkit_service.py` (`get_tools` smart branch, `_augment_toolkits_with_feature_flags`, docstring and SECURITY NOTE), `search_and_rerank/tool.py` (knn body), `assistant_service.py` (removal), `assistant_engine_builder.py` (keeps the derivation).
- Agent runtime: `smart_tool_selector.py` (ceiling and normalisation), `smart_react_agent.py` (type hint, `_bounded_limit`), `langgraph_agent.py` (normalisation).
- Docs: the spec and plan.md.

Roughly 9 source files and 6 test files are in scope. All edits extend existing functions. The task introduces no new modules, endpoints or schema changes.

Novelty is low to moderate. The ES knn `similarity` parameter is not used anywhere in the repo yet, and its default needs calibration against a live index whose metric was not verified here. The author-settings carry-over has to bridge `ToolKit` and `ToolKitDetails`, two model types with different fields. Everything else is refactoring along existing patterns: the `NOT_GIVEN` sentinel, `model_copy`, and the `has_any_tool` helpers.

Test coverage is strong around the current behaviour. Every function in scope has direct tests, and the acceptance tests drive builder → agent → selector → lookup. That same coverage pins the old behaviour, so several existing tests must change: the `_resolve_tool_selection_limit` tests, `test_smart_on_empty_query_falls_back_deterministically`, and `test_get_tools_smart_selection_ignores_skill_toolkits`, which the plan does not name. The main risks are the similarity scale and calibration, text-search hits that stay unbounded by the cutoff, and the stale spec rows.

---

## 8. External References

- `docs/superpowers/tasks/2026-10-13-epmcdme-9163-smart-tool-upgrade-backend/review-fix-plan-2026-10-20.md`: resolved and read in full.
  - Verification table: findings #1, #2 and #4-#10 are CONFIRMED. #3 is "PARTLY: overstated", because selection runs once per run while two uncapped lookups run per request.
  - D1: universe = lookup + skill toolkits. Toolkit-level `settings` and `auto_credentials_lookup` are copied onto a lookup toolkit with the same name, and tool-level ones onto lookup tools with the same name. Manual tools are never added back. An empty query or a failed lookup (`[]`) falls back to `_merge_skill_toolkits(assistant)`, with a warning when that is empty.
  - D2: bound by relevance (minimum KNN similarity), plus `TOOL_SELECTION_MAX_BOUND_TOOLS` (128) applied at bind time with a warning.
  - Task A: add `_apply_author_integration_settings(lookup, assistant_toolkits) -> list[ToolKit]` and `_add_skill_toolkits(lookup, assistant)`. New tests: `test_smart_on_lookup_toolkit_inherits_author_toolkit_settings`, `test_smart_on_lookup_tool_inherits_author_tool_settings`, `test_smart_on_lookup_failure_falls_back_to_assistant_toolkits`, `test_smart_on_with_query_keeps_skill_toolkits`. Update `test_smart_on_empty_query_falls_back_deterministically`.
  - Task B: `TOOL_SELECTION_MIN_SIMILARITY: float | None`, sent as knn `"similarity"` only when `top_k is None`. Calibrate with "create jira ticket", "search code" and "send email", and record the value in the spec. Tests: `test_none_top_k_sends_similarity_cutoff`, `test_int_top_k_sends_no_similarity_cutoff`. No cache.
  - Task C: `TOOL_SELECTION_MAX_BOUND_TOOLS: int = 128`. Truncate in `_extract_tool_names` when `limit is None` and log the dropped count. Test: `test_uncapped_selection_respects_provider_ceiling` (130 → 128).
  - Task D: add `smart_tool_selection_enabled: bool = False`. When ON, decide by `has_any_tool` and append the missing tools to a copy of the same-name toolkit. Tests: `test_smart_on_code_interpreter_added_when_lookup_returns_file_system_without_executor`, the Research equivalent, and `test_smart_off_existing_file_system_still_blocks_code_interpreter`.
  - Task E: add `resolve_tool_selection_limit(limit: ToolSelectionLimit, default: int) -> int | None`. `NOT_GIVEN` or a non-positive value gives `default`, `None` stays `None`, and a positive value stays as it is. `_bounded_limit` becomes `resolve_tool_selection_limit(limit, cfg) or cfg`. Move `TestResolveToolSelectionLimit` to builder-level tests.
  - Task G: also, code-review-final.json is left as it is, and the resolution note maps CR-001 to CR-006 in the MR body.
  - Order: E, F, A, D, B, C, G.
  - Verification command: pytest over the six test files listed in the plan, then `make ruff`.
