# Review fix plan: medium review of 2026-10-20

Source: `/code-review medium` against `main`, plan.md and code-review-final.json (10 findings).
Each finding below was checked against the code at `c915d98af`.

## Verification

| # | Finding | Verdict | Evidence |
|---|---|---|---|
| 1 | `top_k=None` KNN returns the whole index | CONFIRMED | `search_and_rerank/tool.py:141-145`: `k = MAX_KNN_CANDIDATES` (10000), no `similarity` filter. KNN returns the k nearest neighbours whatever their score, and `RRF.execute` (`rrf.py:58`) slices `[:None]`. `get_core_tools` then builds every indexed tool. |
| 2 | Unbounded tool binding (provider tool-count limit) | CONFIRMED | `smart_tool_selector.py:123` sends `limit=None`, and `_extract_tool_names` does not truncate. The selection is every registry tool the lookup returns, which is the whole registry because of #1. OpenAI and Azure reject more than 128 tools. |
| 3 | Uncapped lookup repeated on every re-selection | PARTLY: overstated | `_determine_next_step` (`smart_react_agent.py:377`) re-selects only while `selected_tool_ids` is empty, so selection runs once per run, not once per loop. Each request still makes two uncapped lookups: `get_tools` plus the selector. |
| 4 | Smart ON loses the author's integration settings | CONFIRMED | `toolkit_service.py:581` replaces `assistant.toolkits` with index-built `ToolKit`s. `_tool_reporting_the_missing_integration` (`:952`) and `_integration_deliberately_absent` (`:978`) read `settings` and `auto_credentials_lookup` from those objects, which carry defaults. |
| 5 | Lookup failure leaves no core toolkits | CONFIRMED | `toolkit_lookup_service.py:397-399`: the broad `except` returns `[]`. Only the empty-query branch falls back to `_merge_skill_toolkits`. This breaks the plan's acceptance criterion "lookup failure falls back deterministically". |
| 6 | Smart ON with a query drops skill toolkits | CONFIRMED | `_merge_skill_toolkits` is not called on the query branch. The spec lists this under "Known consequences", but the reviewer treats it as a defect. |
| 7 | Feature-flag additions blocked by a same-name toolkit | CONFIRMED | `_augment_toolkits_with_feature_flags` (`:322-350`) skips when `has_toolkit(RESEARCH or FILE_SYSTEM)`. A lookup FileSystem toolkit without `code_executor` therefore blocks the code interpreter. |
| 8 | Limit rule and normalisation duplicated | CONFIRMED | `assistant_service._resolve_tool_selection_limit` and the `NOT_GIVEN` fallback in `assistant_engine_builder.configure_agent_kwargs` contain the same rule. Non-positive limits are normalised in `LangGraphAgent.__init__`, `SmartToolSelector.select_tools` and `_bounded_limit`. |
| 9 | Stale type hint and docstring | CONFIRMED | `_build_smart_react_workflow(tool_selection_limit: int)` at `smart_react_agent.py:159`. The `get_tools` docstring (`toolkit_service.py:548-549`) still says "when no toolkits configured". |
| 10 | Plan deliverable missing; code-review-final.json stale | CONFIRMED | `docs/superpowers/plans/2026-10-13-smart-tool-upgrade-backend.md` does not exist. code-review-final.json still says `request-changes`, with CR-001 to CR-006 open. |

## Decisions (agreed with the author on 2026-10-20)

Guiding rules: the story requires that Smart ON replaces the manual tool selection (Scenario 3). Where the
story says nothing, behaviour from before this branch is kept, so there are no regressions.

- **D1: toolkit universe under Smart ON.** The universe is the **lookup result plus skill toolkits**. Manual
  tool picks are ignored, and `test_get_tools_smart_on_ignores_manual_toolkit_subset` stays valid.
  - **Skills are kept.** The story only covers tool selection, and before this branch Smart ON kept skills.
  - **Author integration settings still apply.** For a lookup toolkit whose name matches an assistant
    toolkit, the toolkit-level `settings` and `auto_credentials_lookup` are copied onto the lookup toolkit.
    Tool-level settings are copied onto lookup tools with the same name. The manual tools themselves are
    never added back.
  - **Fallback.** An empty query or a failed lookup (`[]`) falls back to `_merge_skill_toolkits(assistant)`.
    That is how Smart ON behaved before this branch. A new assistant with nothing configured gets no core
    tools, and a warning is logged.
- **D2: bounding the uncapped path.** The story says "all available **relevant** tools". Bound by
  **relevance, not count**: a minimum KNN similarity makes the lookup return relevant tools instead of the
  whole index (#1, #3). On top of that, a **provider-safety ceiling** on bound tools,
  `TOOL_SELECTION_MAX_BOUND_TOOLS` (default 128, the OpenAI and Azure maximum), is applied at bind time with
  a warning log (#2). Without the ceiling, large assistants fail with HTTP 400, which would be a regression
  against the capped behaviour before this branch.
- **UI follow-up (out of scope here):** stop greying out skills under Smart ON, and show or explain the
  toolkit integration settings that still apply.

## Tasks

TDD for each task: write the failing test, show RED, implement, show GREEN, then commit with `EPMCDME-9163: ...`.

### Task A: Smart-ON universe is the lookup plus skills, with author settings (D1; fixes #4, #5, #6)

`src/codemie/service/tools/toolkit_service.py`

- Add `_apply_author_integration_settings(lookup: list[ToolKit], assistant_toolkits: list[ToolKitDetails])
  -> list[ToolKit]`. For each lookup toolkit whose name matches an assistant toolkit, return a `model_copy`
  that carries the assistant entry's `settings` and `auto_credentials_lookup`. Lookup tools whose name
  matches an assistant tool get that tool's `settings` and `auto_credentials_lookup`. Manual tools that
  are missing from the lookup are not added.
- Add `_add_skill_toolkits(lookup: list[ToolKit], assistant) -> list[ToolKit]`. It adds the toolkits
  contributed by skills (resolved through `SkillContributionsResolver`, as `_merge_skill_toolkits` does)
  whose name is not already in the lookup result.
- `get_tools` smart branch:
  - With a query, build `lookup = _filter_smart_lookup_by_feature_flags(get_tools_by_query(query,
    limit=None), request)`.
  - If `lookup` is empty (no query, or the lookup failed), use `_merge_skill_toolkits(assistant)` and log
    a warning when that set is empty too.
  - Otherwise use `_add_skill_toolkits(_apply_author_integration_settings(lookup, assistant.toolkits),
    assistant)`.
- Tests (`tests/codemie/service/tools/test_toolkit_service.py`):
  - Keep `test_get_tools_smart_on_ignores_manual_toolkit_subset`.
  - `test_smart_on_lookup_toolkit_inherits_author_toolkit_settings`: a pinned `settings` and
    `auto_credentials_lookup=False` on the assistant's toolkit reach the lookup toolkit, and manual-only
    tools are not added.
  - `test_smart_on_lookup_tool_inherits_author_tool_settings`.
  - `test_smart_on_lookup_failure_falls_back_to_assistant_toolkits`.
  - `test_smart_on_with_query_keeps_skill_toolkits`.
  - Update `test_smart_on_empty_query_falls_back_deterministically` so it expects the
    `_merge_skill_toolkits` result.

### Task B: Relevance-bounded lookup (D2; fixes #1, #3)

- `configs/config.py`: add `TOOL_SELECTION_MIN_SIMILARITY: float | None`. Verify the index metric before
  choosing a default: `ElasticsearchStore` uses cosine unless it is overridden in
  `_setup_elasticsearch_index`. **Calibrate the default against the real index** with a few known queries
  ("create jira ticket", "search code", "send email") and record the chosen value in the spec.
- `search_and_rerank/tool.py`: when `top_k is None` and the threshold is set, add `"similarity": threshold`
  to the `knn` body. Leave the `top_k` path unchanged.
- Tests (`test_search_and_rerank_tool.py`):
  - `test_none_top_k_sends_similarity_cutoff`
  - `test_int_top_k_sends_no_similarity_cutoff`
- #3 residual: two lookups per request remain, but each is now relevance-bounded. No cache is added. Note
  this in the spec.

### Task C: Provider-safety ceiling on bound tools (D2; fixes #2)

- `configs/config.py`: add `TOOL_SELECTION_MAX_BOUND_TOOLS: int = 128`.
- `smart_tool_selector.py` `_extract_tool_names`: when `limit is None`, truncate the ranked names to the
  ceiling and log a warning with the dropped count. The lookup still receives `limit=None`, so the plan's
  "lookup receives None" tests still hold.
- Tests (`test_smart_tool_selection.py`):
  - `test_uncapped_selection_respects_provider_ceiling`: 130 ranked tools give 128, plus a warning.
  - The existing `test_select_tools_without_limit_returns_all_ranked_available_tools` must still pass (N is
    below the ceiling).

### Task D: Feature-flag additions under Smart ON (fixes #7)

- `_augment_toolkits_with_feature_flags(..., smart_tool_selection_enabled: bool = False)`. When ON, decide by
  tool presence only (`has_any_tool`). If the same-name toolkit exists, append the missing flag tools to a
  copy of that toolkit. When OFF, behaviour is unchanged (`has_toolkit` still blocks).
- Pass the flag from `get_tools`.
- Tests:
  - `test_smart_on_code_interpreter_added_when_lookup_returns_file_system_without_executor`
  - Same for Research without the web-search tools
  - `test_smart_off_existing_file_system_still_blocks_code_interpreter` (no drift)

### Task E: Single source for the limit rule (fixes #8)

- Keep the derivation in one place: `LangGraphAssistantBuilder.configure_agent_kwargs` (the `NOT_GIVEN`
  path). Delete `AssistantService._resolve_tool_selection_limit` and the `tool_selection_limit` parameter of
  `_configure_langgraph_agent`, and stop passing it from `build_agent`.
- Add `resolve_tool_selection_limit(limit: ToolSelectionLimit, default: int) -> int | None` to
  `core/not_given.py`: `NOT_GIVEN` or non-positive gives `default`, `None` stays `None`, a positive int stays
  as it is. Use it in `LangGraphAgent.__init__` and `SmartToolSelector.select_tools`. `_bounded_limit`
  becomes `resolve_tool_selection_limit(limit, cfg) or cfg`, or is inlined.
- Tests: move `TestResolveToolSelectionLimit` (`test_assistant_service_smart_mode.py`,
  `test_smart_tool_selection.py:593-606`) to builder-level tests, and add a unit test for the helper.

### Task F: Types and docstrings (fixes #9)

- `_build_smart_react_workflow(tool_selection_limit: int | None)`.
- `get_tools` docstring: describe the Smart ON universe (relevance-bounded lookup plus skill toolkits,
  with author integration settings) and the fallback.
- Update the `_filter_smart_lookup_by_feature_flags` SECURITY NOTE: lookup tools on an author-configured
  toolkit now inherit the author's settings.

### Task G: Documentation and review artifacts (fixes #10)

- `docs/superpowers/specs/smart-tools-runtime-behavior.md`:
  - Universe section and fallback table now say: lookup plus skill toolkits, author integration settings
    applied, and an empty or failed lookup falls back to the assistant's own toolkits.
  - Limit table: similarity cutoff and provider ceiling. Remove the "Known consequences" bullets that no
    longer apply.
  - Acceptance matrix: rename the changed tests.
- plan.md Task 5: replace the nonexistent `docs/superpowers/plans/...` path with a **Status** section in
  plan.md itself. Tick the completed steps and link this fix plan.
- code-review-final.json: leave the gate artifact as it is, because decisions.jsonl already records the
  approval at the fix-up. Add a `resolution` note in the MR body instead, mapping CR-001 to CR-006 to their
  fixes, with CR-005 "partial, per spec" and CR-006 "git stays manual, by decision".

## Verification after the tasks

```
poetry run pytest tests/codemie/agents/test_smart_tool_selection.py \
  tests/codemie/service/tools/test_toolkit_service.py \
  tests/codemie/service/tools/test_toolkit_lookup_service.py \
  tests/codemie/service/search_and_rerank/test_search_and_rerank_tool.py \
  tests/codemie/service/test_assistant_service_smart_mode.py \
  tests/codemie/service/assistant/test_configure_agent_kwargs_confirmation.py -v
make ruff
```

Then re-run `/code-review medium` against `main`.

## Order

E, then F (refactor, no behaviour change). Then A, D, B, C, and finally G. A and D both touch `get_tools`,
so they run one after the other.
