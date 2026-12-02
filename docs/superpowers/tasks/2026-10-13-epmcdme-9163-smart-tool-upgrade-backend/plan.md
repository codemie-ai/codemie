# Smart Tool Upgrade (Backend) Implementation Plan

> Steps use checkbox (`- [ ]`) syntax. Commit per task using the repository's existing convention.

**Goal:** With Smart Tools ON, requests evaluate all relevant integrations with no hard tool-selection cap, and manual toolkit selection does not constrain runtime composition. With OFF, existing limits and manual selection are unchanged.

**Architecture:** Keep the LangGraph + ToolkitService flow. ON passes `tool_selection_limit=None` end to end and builds the universe from uncapped semantic lookup, ignoring manual scoping. OFF keeps the legacy path.

**Tech Stack:** Python, LangGraph/LangChain agent wrappers, Elasticsearch-backed toolkit lookup, pytest

**Spec:** None (inline requirements, EPMCDME-9163).

## Acceptance criteria

- Smart ON (global `TOOL_SELECTION_ENABLED` and assistant flag): the agent receives `tool_selection_limit=None`; no stage truncates to a fixed count.
- Smart ON with many relevant tools: all ranked relevant tools are eligible.
- Smart ON with manual toolkits present: the runtime universe is not restricted to the manual set.
- Smart ON: web search and code interpreter additions take part in selection.
- Smart ON: empty query or lookup failure falls back deterministically without raising.
- Smart OFF: `tool_selection_limit == config.TOOL_SELECTION_LIMIT`; manual selection and limits behave as before.
- `smart_tool_selection_enabled` stays a stable boolean; backend docs describe ON/OFF and limit semantics.

## Global Constraints

- `smart_tool_selection_enabled` stays a stable boolean; derivation `global && assistant` is unchanged.
- ON means uncapped dynamic search; OFF is unchanged.
- Backend documentation and acceptance tests are required.

## Review Focus

- ON with many tools is not capped at 3 or 5. Tasks 2 and 3.
- ON with manual toolkits is not manual-only. Task 4 `test_get_tools_smart_on_ignores_manual_toolkit_subset`.
- OFF has no drift. Task 1 OFF test; Task 4 `test_get_tools_smart_off_preserves_manual_toolkits`.
- Empty query: deterministic, non-raising. Task 4 `test_smart_on_empty_query_falls_back_deterministically`.
- Feature-flag additions in ON selection. Task 4 `test_smart_on_includes_feature_flag_toolkits`.

## Negative constraints

- No fixed numeric substitute for `None` (for example `limit=100`). Tasks 1 to 3 forward `None`; tests assert it.
- Manual toolkits must not gate semantic lookup or code-tool inclusion when ON. Task 4.
- OFF must not change `_merge_skill_toolkits`, the lookup default of 5, or `config.TOOL_SELECTION_LIMIT`. Tasks 1, 3, 4.
- Five tasks only; no API schema change. Task 1 keeps derivation; Task 5 documents it.
- Non-goals: none stated.

---

### Task 1: Smart-mode runtime contract in agent assembly

**Files:**
- Modify: `src/codemie/service/assistant_service.py:564` (derivation, unchanged), `:604-621` (`agent_kwargs` gains `tool_selection_limit`)
- Modify: `src/codemie/service/assistant/assistant_engine_builder.py:280-294`
- Modify: `src/codemie/agents/langgraph_agent.py:161` (default), `:216` (`or` coercion), `:349`
- Test: `tests/codemie/service/test_assistant_service_smart_mode.py` (new; `test_assistant_service.py` does not exist)

**Interfaces:**
- Consumes: `assistant.smart_tool_selection_enabled: bool`; `config.TOOL_SELECTION_LIMIT: int` (`src/codemie/configs/config.py:806`, value 3)
- Produces: `LangGraphAgent(..., smart_tool_selection_enabled: bool, tool_selection_limit: int | None)`. Explicit `None` is kept; an omitted argument resolves to `config.TOOL_SELECTION_LIMIT`.

Test-first: yes — `LangGraphAgent(tool_selection_limit=None)` keeps `None`; today `langgraph_agent.py:216` coerces it to 3, and `build_agent` never sets the key.

- [ ] **Step 1: Write failing tests:** ON gives `smart_tool_selection_enabled is True` and `tool_selection_limit is None`; OFF gives `False` and `config.TOOL_SELECTION_LIMIT`; explicit `None` survives construction; omitted resolves to the config value.
- [ ] **Step 2: Run** `pytest tests/codemie/service/test_assistant_service_smart_mode.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement.** In `assistant_service.py` set `tool_selection_limit = None if smart_tool_selection_enabled else config.TOOL_SELECTION_LIMIT`; forward it in `assistant_engine_builder.py`. In `langgraph_agent.py`, replace the default with a module sentinel and resolve it at `:216` only when omitted. Leave the `global && assistant` derivation alone.
- [ ] **Step 4: Run** the same command. Expected: PASS.

---

### Task 2: Remove hard cap from SmartToolSelector runtime selection

**Files:**
- Modify: `src/codemie/agents/smart_tool_selector.py:69-74` (signature), `:100` (`limit or self.default_limit`), `:118` (`limit * 2`), `:127`, `:242`, `:255` (truncation)
- Modify: `src/codemie/agents/smart_react_agent.py:41-49` (type to `Optional[int]`), `:230` and `:269` (fallback count)
- Test: `tests/codemie/agents/test_smart_tool_selection.py`

**Interfaces:**
- Consumes: `tool_selection_limit: int | None`; `ToolkitLookupService.get_tools_by_query(query, limit, tool_names_filter)`
- Produces: `SmartToolSelector.select_tools(query: str, limit: int | None = <sentinel>, history: list | None = None) -> tuple[list[str], list[BaseTool]]`. Omitted `limit` uses `self.default_limit`; explicit `None` is uncapped.

Test-first: yes — `select_tools(query, limit=None)` must forward `limit=None` to the lookup; today it forwards `6` (`3 * 2`) and truncates the result.

- [ ] **Step 1: Write failing tests:** `test_select_tools_without_limit_passes_unbounded_search_limit` (forwarded `limit is None`); `test_select_tools_without_limit_returns_all_ranked_available_tools` (all N ranked tools returned); `test_none_limit_fallback_is_bounded_default` (empty result calls `get_default_tools(count=self.default_limit)`, never `None`, which returns the whole registry).
- [ ] **Step 2: Run** `pytest tests/codemie/agents/test_smart_tool_selection.py -k "without_limit or none_limit" -v`. Expected: FAIL.
- [ ] **Step 3: Implement.** Use the sentinel so only an omitted argument falls back to `default_limit`. `search_limit = None if limit is None else limit * 2`. Skip truncation in `_extract_tool_names` when `limit is None`. Fallbacks use `count = tool_selection_limit if not None else tool_selector.default_limit`.
- [ ] **Step 4: Run** `pytest tests/codemie/agents/test_smart_tool_selection.py -k "select_tools or smart_agent or without_limit or none_limit" -v`. Expected: PASS.

---

### Task 3: Make toolkit lookup support uncapped smart requests

**Files:**
- Modify: `src/codemie/service/tools/toolkit_lookup_service.py:283-288` (signature; `:319-324` unchanged)
- Modify: `src/codemie/service/search_and_rerank/tool.py:61`, `:74`, `:140`; `TEXT_SEARCH_SIZE` and `rrf.py` unchanged
- Test: `tests/codemie/service/tools/test_toolkit_lookup_service.py`, `tests/codemie/service/search_and_rerank/test_search_and_rerank_tool.py`

**Interfaces:**
- Consumes: `get_tools_by_query(query: str, limit: int | None = 5, tool_names_filter: list[str] | None = None)`
- Produces: same signature. `limit=None` gives `SearchAndRerankTool(top_k=None)`: no caller cap; reranker and ES ceilings apply.

Test-first: yes — `get_tools_by_query(limit=None)` with the real `SearchAndRerankTool` and a mocked ES hit must return the toolkit; today `tool.py:74` raises `TypeError` inside the broad `except` at `toolkit_lookup_service.py:397-399`, so the result is `[]` with no signal.

- [ ] **Step 1: Write failing tests:** `test_get_tools_by_query_accepts_none_limit` (mock only the ES client, not the constructor, so the error is not hidden; assert non-empty); `test_get_tools_by_query_default_limit_still_five` (omitted gives `top_k == 5`); `test_search_tool_none_top_k_uses_candidate_ceiling` (KNN size is `MAX_KNN_CANDIDATES`, 10000; `TEXT_SEARCH_SIZE`, 100, unchanged).
- [ ] **Step 2: Run** `pytest tests/codemie/service/tools/test_toolkit_lookup_service.py tests/codemie/service/search_and_rerank/test_search_and_rerank_tool.py -k "none or default_limit" -v`. Expected: FAIL.
- [ ] **Step 3: Implement.** Signature `limit: Optional[int] = 5`. `tool.py:61` `top_k: Optional[int]`; `:74` `if self.top_k is not None and self.top_k <= 0`; `:140` `knn_top_k = self.MAX_KNN_CANDIDATES if self.top_k is None else self.top_k * self.KNN_MULTIPLIER`. RRF already tolerates `None` (`rrf.py:64`).
- [ ] **Step 4: Run** the same command without `-k`. Expected: PASS.

---

### Task 4: Ignore manual toolkit scoping when Smart mode is ON

**Files:**
- Modify: `src/codemie/service/tools/toolkit_service.py:520` (manual set, OFF only), `:524` (gate), `:529` (lookup with `limit=None`), `:1565-1566` (code-tool gate reads `assistant.toolkits`); `:536` augment unchanged
- Modify: `src/codemie/service/tools/tools_info_service.py` only if the full universe needs it (not expected)
- Test: `tests/codemie/service/tools/test_toolkit_service.py`

**Interfaces:**
- Consumes: `ToolkitService.get_tools(..., smart_tool_selection_enabled: bool, assistant, request, ...)`; `get_tools_by_query(query, limit=None)` from Task 3
- Produces: ON: toolkit source is the uncapped lookup over the full index, independent of manual selection, feeding `get_core_tools` and MCP/context assembly. OFF: `_merge_skill_toolkits(assistant)`, unchanged.

Test-first: yes — with ON and one manual toolkit, `get_tools` returns more tools than that toolkit alone; with OFF, the result equals the manual expected names. Today `:524` skips lookup whenever manual toolkits exist.

- [ ] **Step 1: Write failing tests:** `test_get_tools_smart_on_ignores_manual_toolkit_subset`; `test_get_tools_smart_off_preserves_manual_toolkits`; `test_smart_on_includes_feature_flag_toolkits` (web search or code interpreter appears in returned tools); `test_smart_on_empty_query_falls_back_deterministically` (`build_search_query_with_history` returns None; no exception; two calls equal); `test_smart_on_code_tools_not_gated_by_manual_config` (code tools present with `assistant.toolkits` empty).
- [ ] **Step 2: Run** `pytest tests/codemie/service/tools/test_toolkit_service.py -k "smart_on or smart_off or manual_toolkit" -v`. Expected: FAIL.
- [ ] **Step 3: Implement.** When ON, set `selected_toolkits = []` and run the lookup with `limit=None` regardless of manual selection; keep the gate for OFF. At `:1565-1566`, under ON, do not require the code toolkit in `assistant.toolkits`. Leave the augment step in place.
- [ ] **Step 4: Run** `pytest tests/codemie/service/tools/test_toolkit_service.py -k "smart_tool_selection_enabled or get_tools or smart_on or smart_off" -v`. Expected: PASS.

---

### Task 5: Document backend smart-mode behavior and acceptance matrix

**Files:**
- Create: `docs/superpowers/specs/smart-tools-runtime-behavior.md`
- Status notes: the **Status** section below (no separate plans file)
- Test: `tests/codemie/agents/test_smart_tool_selection.py`, `tests/codemie/service/tools/test_toolkit_service.py`, `tests/codemie/service/tools/test_toolkit_lookup_service.py`

**Interfaces:**
- Consumes: ON/OFF contracts from Tasks 1 to 4
- Produces: behavior table covering effective smart mode (`global && assistant`), `None` limit semantics end to end with ES ceilings (`MAX_KNN_CANDIDATES` 10000, `TEXT_SEARCH_SIZE` 100), manual-toolkit ignore in ON, and OFF compatibility.

Test-first: yes — `test_smart_on_uses_dynamic_runtime_unbounded_selection` and `test_smart_off_uses_legacy_manual_behavior` must fail before final wiring.

- [x] **Step 1: Write failing acceptance tests** named above, driving the full ON/OFF path through builder, agent, selector and lookup with mocked ES.
- [x] **Step 2: Run** `pytest tests/codemie/agents/test_smart_tool_selection.py -k "smart_on or smart_off" -v`. Expected: FAIL until Tasks 1 to 4 are wired.
- [x] **Step 3: Write the docs** covering the items above and close any remaining glue.
- [x] **Step 4: Run** `pytest tests/codemie/agents/test_smart_tool_selection.py tests/codemie/service/tools/test_toolkit_service.py tests/codemie/service/tools/test_toolkit_lookup_service.py tests/codemie/service/test_assistant_service_smart_mode.py -v`. Expected: PASS.

**Status:** done. The behaviour is documented in `docs/superpowers/specs/smart-tools-runtime-behavior.md`.
The medium review of 2026-10-20 led to follow-up fixes (Smart ON universe = lookup plus skills with author
settings, relevance-bounded lookup, 128-tool ceiling, flag tools by presence, single limit rule), described in
[review-fix-plan-2026-10-20.md](review-fix-plan-2026-10-20.md).
