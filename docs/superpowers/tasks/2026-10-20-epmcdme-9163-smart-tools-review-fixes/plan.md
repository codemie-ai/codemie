# EPMCDME-9163 Smart Tools Review Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close review findings #1-#10 on the Smart Tool selection branch as the agreed fix plan describes (D1, D2, Tasks A-G).

**Architecture:** The Smart ON universe becomes the lookup result plus skill toolkits, with the author's integration settings carried over. The lookup is bounded by a KNN similarity cutoff plus a 128-tool ceiling. Limit normalisation lives in one helper.

**Tech Stack:** Python 3.13, pydantic v2, pytest, Elasticsearch knn through langchain-elasticsearch.

**Spec:** `docs/superpowers/tasks/2026-10-13-epmcdme-9163-smart-tool-upgrade-backend/review-fix-plan-2026-10-20.md` (source of truth). Research: `technical-analysis.md` in this directory.

Commit per task using the repository's existing convention (`EPMCDME-9163: <summary>`).

## Acceptance criteria

- With Smart ON, manual tool picks are ignored. The universe is the lookup result plus skill toolkits. Manual-only tools are never added back.
- A lookup toolkit or tool whose name matches an assistant toolkit or tool carries that entry's `settings` and `auto_credentials_lookup`.
- An empty query, a failed lookup or a disabled lookup (`[]`) falls back to `_merge_skill_toolkits(assistant)`. A warning is logged when that fallback is also empty.
- `top_k=None` knn requests carry `"similarity": config.TOOL_SELECTION_MIN_SIMILARITY` (default 0.3, cosine, env-overridable). `top_k=int` requests are unchanged.
- Uncapped selection binds at most `TOOL_SELECTION_MAX_BOUND_TOOLS` (128) tools, and the Smart ON `get_tools` lookup result is capped the same way. Ranked order is kept, and a warning reports the dropped count.
- Under Smart ON, the feature-flag tools are added whenever the tools themselves are missing, even when a same-name toolkit exists. Smart OFF behaviour is unchanged.
- The limit rule is derived only in `configure_agent_kwargs`. `AssistantService._resolve_tool_selection_limit` no longer exists.
- The spec and old plan.md Task 5 describe the new behaviour. `code-review-final.json` is untouched.

## Global Constraints

- Story: Smart ON ignores manual selection. Where the story is silent, keep the pre-branch behaviour. Smart OFF is unchanged.
- Settings go in `src/codemie/configs/config.py` only. Logs use the format `Component: Message. Key=Value`.
- Tools index metric: **cosine**. `get_elasticsearch` (`core/dependecies.py:108-119`) passes no `distance_strategy`, and langchain-elasticsearch defaults to `DistanceStrategy.COSINE` (`_sync/vectorstores.py:403`). So knn `similarity` is a raw cosine value.
- Task order: E, F, A, D, B, C, G.

## Review Focus

- Lookup returns toolkits whose tools are all filtered out by feature flags: the result is treated as empty and falls back (Task A test `test_smart_on_lookup_filtered_to_empty_falls_back`).
- A lookup tool matches an author tool, but its toolkit is not author-configured: the tool still inherits settings (Task A, tool test).
- `_augment` (second caller) is called without the new flag: Smart OFF semantics (Task D, OFF test).
- Lookup result exactly at the ceiling (128): nothing is dropped and no warning is logged (Task C).
- `select_tools(limit=0)` / `NOT_GIVEN` still gives the default limit after the refactor (Task E, existing tests).

---

### Task E: Single source for the limit rule

**Files:** Modify `src/codemie/core/not_given.py`, `src/codemie/service/assistant_service.py:486-489,492-518,~583,~648`, `src/codemie/agents/langgraph_agent.py:221-226`, `src/codemie/agents/smart_tool_selector.py:103-105`, `src/codemie/agents/smart_react_agent.py:219-223`. Test `tests/codemie/core/test_not_given.py` (new), `tests/codemie/service/test_assistant_service_smart_mode.py`, `tests/codemie/agents/test_smart_tool_selection.py`, `tests/codemie/service/assistant/test_configure_agent_kwargs_confirmation.py`.

**Interfaces:** Produces `resolve_tool_selection_limit(limit: ToolSelectionLimit, default: int) -> int | None`.

Test-first: yes — `test_not_given.py` imports `resolve_tool_selection_limit`, which does not exist yet.

- [ ] Write parametrized `test_resolve_tool_selection_limit`: `(NOT_GIVEN,3)->3`, `(0,3)->3`, `(-1,3)->3`, `(None,3)->None`, `(5,3)->5`. Run it and confirm FAIL (ImportError).
- [ ] Implement the helper. Use it in `LangGraphAgent.__init__` (default `config.TOOL_SELECTION_LIMIT`) and in `SmartToolSelector.select_tools` (default `default_limit`). `_bounded_limit` becomes `resolve_tool_selection_limit(limit, cfg) or cfg`.
- [ ] Delete `AssistantService._resolve_tool_selection_limit` and the `tool_selection_limit` param of `_configure_langgraph_agent`, and stop passing it from `build_agent`. Keep the derivation in `configure_agent_kwargs:300-303`.
- [ ] Move `TestResolveToolSelectionLimit` (smart ON gives `None`, OFF gives `config.TOOL_SELECTION_LIMIT`) and `test_smart_tool_selection.py:593-606` into `test_configure_agent_kwargs_confirmation.py` as builder-level tests. Remove the `_configure_langgraph_agent` forwarding tests that pass the deleted param. Switch both acceptance tests (`test_smart_on_uses_dynamic_runtime_unbounded_selection`, `test_smart_off_uses_legacy_manual_behavior`) from `_resolve_tool_selection_limit` to the builder derivation. Run the six fix-plan test files and confirm PASS.

### Task F: Types and docstrings

**Files:** `src/codemie/agents/smart_react_agent.py:159`, `src/codemie/service/tools/toolkit_service.py:229-234,548-549`.

Test-first: no — this task changes annotations and comments only.

- [ ] Change `_build_smart_react_workflow(tool_selection_limit: int | None)`. Rewrite the `get_tools` docstring: under Smart ON the universe is the relevance-bounded lookup plus skill toolkits, with author integration settings, and an empty or failed lookup falls back to `_merge_skill_toolkits`. Extend the SECURITY NOTE: lookup tools on an author-configured toolkit inherit the author's settings.

### Task A: Smart ON universe = lookup + skills, with author settings (D1)

**Files:** `src/codemie/service/tools/toolkit_service.py` (smart branch :573-586, new helpers). Test `tests/codemie/service/tools/test_toolkit_service.py`.

**Interfaces:**
- `_apply_author_integration_settings(lookup: list[ToolKit], assistant_toolkits: list[ToolKitDetails]) -> list[ToolKit]`. When a toolkit or tool name matches, return a **`ToolKitDetails` built from the lookup toolkit**, with its tools as `ToolDetails`. Copy `settings` and `auto_credentials_lookup` from the same-name assistant toolkit, and from the same-name assistant tool found in any assistant toolkit. Unmatched toolkits pass through unchanged. Never use `model_copy(update=...)` with keys that are not fields (`ToolKit`/`Tool` declare neither field). Never add tools that are missing from the lookup.
- `_add_skill_toolkits(lookup: list[ToolKit], assistant) -> list[ToolKit]`: appends skill toolkits (through `SkillContributionsResolver.resolve_skills_for_assistant`, as `_merge_skill_toolkits` does) whose name is not in `lookup`.

Test-first: yes — `test_smart_on_lookup_toolkit_inherits_author_toolkit_settings` fails because the lookup toolkit has default settings.

- [ ] Write the tests. Patch `ToolkitLookupService.get_tools_by_query` and `_merge_skill_toolkits` at class level, as the neighbouring tests do.
  - `test_smart_on_lookup_toolkit_inherits_author_toolkit_settings`: the resulting toolkit's `settings is pinned` and `auto_credentials_lookup is False`. A manual-only tool name is absent.
  - `test_smart_on_lookup_tool_inherits_author_tool_settings`: same check, at tool level.
  - `test_smart_on_lookup_failure_falls_back_to_assistant_toolkits`: lookup `[]` gives the `_merge_skill_toolkits` result.
  - `test_smart_on_lookup_filtered_to_empty_falls_back`.
  - `test_smart_on_with_query_keeps_skill_toolkits`.
  - `test_smart_on_empty_fallback_logs_warning`: lookup `[]` and merge `[]` emit a warning.
  - Update `test_smart_on_empty_query_falls_back_deterministically` to expect the `_merge_skill_toolkits` result.
  - Update `test_get_tools_smart_selection_ignores_skill_toolkits` (:2274) to assert that skills are **kept**, and rename it `test_get_tools_smart_selection_keeps_skill_toolkits`.
- [ ] Run the tests and confirm FAIL.
- [ ] Implement the smart branch. `lookup = _filter_smart_lookup_by_feature_flags(get_tools_by_query(query, limit=None), request)` when there is a query, else `[]`. If it is empty, use `_merge_skill_toolkits(assistant)` and log a warning when that is empty too. Otherwise use `_add_skill_toolkits(_apply_author_integration_settings(lookup, assistant.toolkits), assistant)`.
- [ ] Run `test_toolkit_service.py` and `test_missing_integration_tool.py`, and confirm PASS. Keep `test_get_tools_smart_on_ignores_manual_toolkit_subset` and the git-gating tests unchanged.

### Task D: Feature-flag additions under Smart ON

**Files:** `src/codemie/service/tools/toolkit_service.py:273-365` and the `get_tools` call at :593. Test `tests/codemie/service/tools/test_toolkit_web_search_flag.py`.

**Interfaces:** `_augment_toolkits_with_feature_flags(..., smart_tool_selection_enabled: bool = False)`. The default `False` keeps `_augment` (the second caller) unchanged.

Test-first: yes — `test_smart_on_code_interpreter_added_when_lookup_returns_file_system_without_executor` fails because `has_toolkit(FILE_SYSTEM)` blocks the addition.

- [ ] Write the tests:
  - `test_smart_on_code_interpreter_added_when_lookup_returns_file_system_without_executor`: one FileSystem toolkit is left, and it contains `code_executor` plus its original tools.
  - `test_smart_on_research_added_when_lookup_returns_research_without_web_search`.
  - `test_smart_off_existing_file_system_still_blocks_code_interpreter`.
  - Run them and confirm FAIL.
- [ ] Implement it. When ON, decide with `has_any_tool` alone. If a same-name toolkit exists, replace it with a `model_copy(update={"tools": existing + missing})` (`tools` is a real field). Otherwise append as today. Pass `smart_tool_selection_enabled` from `get_tools`. Run the tests and confirm PASS.

### Task B: Relevance-bounded knn (D2)

**Files:** `src/codemie/configs/config.py:801-812`, `src/codemie/service/search_and_rerank/tool.py:155-161`. Test `tests/codemie/service/search_and_rerank/test_search_and_rerank_tool.py`.

**Interfaces:** `TOOL_SELECTION_MIN_SIMILARITY: float | None = 0.3`, with a comment: "raw cosine; calibrate per deployment".

Test-first: yes — `test_none_top_k_sends_similarity_cutoff` fails because the knn body has no `similarity` key.

- [ ] Write the tests with the mocked `self.es.search`:
  - `test_none_top_k_sends_similarity_cutoff`: `body["knn"]["similarity"] == config.TOOL_SELECTION_MIN_SIMILARITY`.
  - `test_int_top_k_sends_no_similarity_cutoff`: the key is absent.
  - `test_none_top_k_without_threshold_sends_no_cutoff`: the setting patched to `None` gives no key.
  - Run them and confirm FAIL.
- [ ] Add the key only when `top_k is None` and the threshold is not `None`. Add no cache. Run the tests and confirm PASS, including `TestUncappedTopK`.

### Task C: Provider-safety ceiling (D2)

**Files:** `config.py`, `src/codemie/agents/smart_tool_selector.py:216-253`, and the `toolkit_service.py` smart branch. Test `tests/codemie/agents/test_smart_tool_selection.py`, `tests/codemie/service/tools/test_toolkit_service.py`.

**Interfaces:**
- `TOOL_SELECTION_MAX_BOUND_TOOLS: int = 128`.
- `_cap_smart_lookup_tools(lookup: list[ToolKit], max_tools: int) -> list[ToolKit]` in `ToolkitService`. It walks toolkits and tools in ranked order, keeps the first `max_tools` tools, drops toolkits left empty, and logs a warning with `Dropped=<n>` when anything is cut.

Test-first: yes — `test_uncapped_selection_respects_provider_ceiling` fails because 130 names come back.

- [ ] Write the tests:
  - `test_uncapped_selection_respects_provider_ceiling`: 130 ranked tools with `limit=None` give the first 128 in order, and a warning is logged. The lookup mock was still called with `limit=None`.
  - `test_smart_on_lookup_capped_at_max_bound_tools` (toolkit service): 130 lookup tools give 128 into the universe.
  - `test_smart_on_lookup_at_ceiling_not_truncated`: 128 tools, no warning.
  - Run them and confirm FAIL.
- [ ] Truncate in `_extract_tool_names` when `limit is None`. In `get_tools`, apply `_cap_smart_lookup_tools(lookup, config.TOOL_SELECTION_MAX_BOUND_TOOLS)` to the filtered lookup before `_apply_author_integration_settings`. The lookup call keeps `limit=None`. Run the tests and confirm PASS, including `test_select_tools_without_limit_returns_all_ranked_available_tools`.

### Task G: Documentation

**Files:** `docs/superpowers/specs/smart-tools-runtime-behavior.md`, `docs/superpowers/tasks/2026-10-13-epmcdme-9163-smart-tool-upgrade-backend/plan.md:128-144`.

Test-first: no — documentation only.

- [ ] Spec:
  - Universe (:31-65, including the skills line :38 and ":59 augment unchanged"): lookup plus skills, author settings, and Smart ON augment by tool presence.
  - Fallback table (:67-74): fix stale row :71. An empty query, a failed lookup or a disabled lookup falls back to `_merge_skill_toolkits`, with a warning.
  - Limit table: `TOOL_SELECTION_MIN_SIMILARITY` = 0.3, cosine metric (with evidence), calibrate per deployment. Ceiling 128 in the selector and `get_tools`. Text search can still contribute up to 100 hits. Two relevance-bounded lookups per request, no cache.
  - Remove the stale "Known consequences" bullets (:96-97).
  - Acceptance matrix (:76-92): rename the changed tests.
- [ ] Old plan.md Task 5: replace the nonexistent `docs/superpowers/plans/...` path with a **Status** section, tick the completed steps, and link the fix plan. Do not edit `code-review-final.json`.
