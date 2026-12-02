# Technical Research

**Task**: smart tools toolkit selection agent assembly tool limit
**Generated**: 2026-10-13
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-9163 — implement based on the plan at codemie/docs/superpowers/plans/2026-10-13-smart-tool-upgrade-backend.md (plan written in a separate session).

Requirements source: `/Users/Andrada_Anca/work/codemie-dev/codemie/docs/superpowers/plans/2026-10-13-smart-tool-upgrade-backend.md` (read in full; facts in Section 8).

---

## 2. Codebase Findings

### Existing Implementations

Runtime entry and flag derivation:
- `src/codemie/service/assistant_service.py:503` `build_agent` — derives `smart_tool_selection_enabled = config.TOOL_SELECTION_ENABLED and assistant.smart_tool_selection_enabled` (:564); calls `ToolkitService.get_tools(..., smart_tool_selection_enabled=...)` (:577-588); picks `LangGraphAgent` when `ENABLE_LANGGRAPH_AITOOLS_AGENT and not is_react` (:601). `agent_kwargs` (:604-621) carry no `tool_selection_limit`.
- `src/codemie/service/assistant_service.py:476` `_configure_langgraph_agent` → `src/codemie/service/assistant/assistant_engine_builder.py:280` `LangGraphAssistantBuilder.configure_agent_kwargs`, which sets only `agent_kwargs["smart_tool_selection_enabled"]` (:294), tool-confirmation flags and subagents (:296-326).

Tool universe assembly:
- `src/codemie/service/tools/toolkit_service.py:473` `ToolkitService.get_tools` — manual set `selected_toolkits = cls._merge_skill_toolkits(assistant)` (:520); smart lookup branch (:524-533); `_augment_toolkits_with_feature_flags` (:536); `get_core_tools` (:540); `add_context_tools` (:556).
- `src/codemie/service/tools/toolkit_service.py:167` `get_toolkit_methods` — per-ToolSet factory lambdas (:178-217).
- `src/codemie/service/tools/toolkit_service.py:1545` `_add_code_tools` — `tool_exists()` inspects `assistant.toolkits` (:1565-1566), not `selected_toolkits`.

Semantic lookup:
- `src/codemie/service/tools/toolkit_lookup_service.py:283` `get_tools_by_query(query, limit=5, tool_names_filter=None)`; returns `[]` when `config.TOOL_SELECTION_ENABLED` is off (:308); builds `SearchAndRerankTool(top_k=limit, tool_names_filter=...)` (:319-324); broad `except` returns `[]` (:397-399).
- `toolkit_lookup_service.py:402` `build_search_query_with_history` — returns None when text is empty (:418-420); last 5 history messages (:466).
- `src/codemie/service/search_and_rerank/tool.py:41` `SearchAndRerankTool` — `__post_init__` rejects `top_k <= 0` (:74); `MAX_KNN_CANDIDATES = 10_000` and `TEXT_SEARCH_SIZE = 100` (:67-68; usage not read); RRF uses `top_k=self.top_k` (:117).

Agent-side selection:
- `src/codemie/agents/smart_react_agent.py:41` `create_smart_react_agent` — `tool_selection_limit: int = 3` (:49); selection gate `tool_selection_enabled and len(tools) >= config.TOOL_SELECTION_THRESHOLD` (:79); `ToolRegistry` + `SmartToolSelector(default_limit=...)` (:93-97); `_build_smart_react_workflow` (:153) = `tool_selection` → `agent` graph (:196-213).
- `smart_react_agent.py:218` `_execute_tool_selection` → `get_default_tools(count=limit)` when no messages (:230) else `_select_tools_for_message` (:249-271; `select_tools(limit=...)` at :260-264; fallback :266-269).
- `smart_react_agent.py:318` `_resolve_available_tools` — falls back to all tools when no IDs or no registry hits (:324-333).
- `smart_react_agent.py:338` `_create_sub_agent` — builds `create_react_agent` on each agent node run (:357).
- `src/codemie/agents/smart_tool_selector.py:33` `SmartToolSelector`; `__init__` default_limit 3 (:52); `select_tools` (:69): `limit = limit or self.default_limit` (:100); `search_limit = limit * 2` (:118); `get_tools_by_query(..., tool_names_filter=available_tool_names)` (:120-124); `_extract_tool_names(toolkits, limit)` (:127); fallback `return [], []` (:157-158); `_extract_tool_names` truncation (:242, :255); `get_default_tools(count=2)` (:257).
- `src/codemie/agents/smart_tool_state.py:48` `SmartToolState` (IDs only in state); `:69` `ToolRegistry`; `:119` `get_tools_by_ids`.
- `src/codemie/agents/langgraph_agent.py:118` `LangGraphAgent.__init__` — `smart_tool_selection_enabled` (:160), `tool_selection_limit: Optional[int] = None` (:161); `_should_prebind_tools` excludes smart mode (:279); `_build_single_agent` passes `tool_selection_limit=self.tool_selection_limit` (:349); `init_agent` (:360).
- `src/codemie/agents/assistant_agent.py:143` `AIToolsAgent.init_agent` (:236-280) does not call `create_smart_react_agent`. codegraph lists 7 callers of `create_smart_react_agent`, all in `langgraph_agent.py`.

### Architecture and Layers Affected

- Service orchestration: `assistant_service.py` (`build_agent`), `assistant/assistant_engine_builder.py` (`configure_agent_kwargs`).
- Tool assembly: `service/tools/toolkit_service.py` (`ToolkitService.get_tools`), `service/tools/toolkit_lookup_service.py`.
- Search backend: `service/search_and_rerank/tool.py` (Elasticsearch-backed hybrid search).
- Agent runtime (LangGraph): `agents/langgraph_agent.py`, `agents/smart_react_agent.py`, `agents/smart_tool_selector.py`, `agents/smart_tool_state.py`.
- Shared models: `codemie_tools/base/models.py` (`ToolSet` :117, `Tool` :153, `ToolKit` :191).

### Integration Points

- Elasticsearch tool index: name from `config.TOOLS_INDEX_NAME` with default `codemie_tools` (`toolkit_lookup_service.py:311`); indexing reads `ToolsInfoService.get_tools_info` (:67-69).
- Dynamic tool sources feeding `get_tools`: provider toolkits, MCP, plugin, research (`research/toolkit.py:73-81`: Tavily only with `tavily_search_key`; Google search/places only with `google_search_api_key`), file system (`file_system/toolkit.py:74-85`: `FILE_SYSTEM_TOOLS_ENABLED` env, default false; code executor gate `_is_code_executor_enabled`).
- Config reads: `config.TOOL_SELECTION_ENABLED` (`toolkit_lookup_service.py:308`, `assistant_service.py:564`); `config.TOOL_SELECTION_THRESHOLD` (`smart_react_agent.py:79`, `:133`). `src/codemie/configs/config.py` exists (Glob); not read.

### Patterns and Conventions

- Smart mode is a LangGraph wrapper graph: `tool_selection` → `agent`; state holds only tool IDs, instances live in the closure (`smart_tool_state.py:55-57`).
- Selection is scoped to registry names via `tool_names_filter`, so it cannot exceed the `tools` list handed to `create_smart_react_agent`.
- Failures collapse to empty results (`toolkit_lookup_service.py:397-399`, `smart_tool_selector.py:157-158`); deterministic fallbacks are `get_default_tools` (first N registry entries) and `_resolve_available_tools` (all tools).
- Skill contributions are resolved once per build (`assistant_service.py:570-573`).

### Current Limits and Manual-Toolkit Scoping

Hard caps on the smart path, as the code stands:
1. `toolkit_lookup_service.py:286` default `limit=5` becomes `top_k`; the `ToolkitService` smart branch calls it without a limit (`toolkit_service.py:529`).
2. `smart_tool_selector.py:118` widens the search to `2 × limit`, then `:242` and `:255` truncate names to `limit`.
3. Defaults of 3 at `smart_react_agent.py:49` and `smart_tool_selector.py:52` are overridden by an explicit `None` from `LangGraphAgent` (`langgraph_agent.py:349`, default `:161`).
4. Candidate constants `MAX_KNN_CANDIDATES` and `TEXT_SEARCH_SIZE` (`search_and_rerank/tool.py:67-68`).
5. History windows: 5 messages (`toolkit_lookup_service.py:466`, `smart_tool_selector.py:189`), 200 characters per message (`smart_tool_selector.py:194`).
6. Below `TOOL_SELECTION_THRESHOLD`, no selection happens and all tools are bound (`smart_react_agent.py:79`).

Manual-toolkit scoping:
- The manual set is `_merge_skill_toolkits(assistant)` (`toolkit_service.py:520`).
- The smart branch runs only `if not selected_toolkits and smart_tool_selection_enabled` (`toolkit_service.py:524`). Any manual toolkit therefore suppresses semantic lookup, even with smart mode on.
- Code-tool inclusion checks `assistant.toolkits` (`toolkit_service.py:1565-1566`), so manual config also gates those tools.
- Runtime selection universe = output of `ToolkitService.get_tools`, so manual scope reaches the agent.

Plan contract versus code: `build_agent` never passes `tool_selection_limit` (`assistant_service.py:604-636`). The OFF-branch value `config.TOOL_SELECTION_LIMIT` named in plan Task 1 is not present in any indexed symbol (see Section 6).

---

## 3. Documentation Findings

### Guides and Architecture Docs

- `.ai-run/guides/agents/langchain-agent-patterns.md` (first 24 lines read): extend existing agent classes rather than a parallel runtime; preserve intermediate steps.
- Other relevant guides exist and were not read: `agents/agent-tools.md`, `workflows/langgraph-workflows.md`, `testing/testing-service-patterns.md`, `testing/testing-patterns.md`.

### Architectural Decisions

- No ADR for smart tools was found on disk. The only decision record is the plan at `docs/superpowers/plans/2026-10-13-smart-tool-upgrade-backend.md`, which is untracked in git.
- `toolkit_service.py:164-166` comment: `codemie_tools/base/tool_registry.py` is the future source of static tool facts.
- `assistant_service.py:563` comment: smart mode requires BOTH the global flag and the assistant setting.

### Derived Conventions

- Smart flag = global AND assistant (`assistant_service.py:564`), carried in `agent_kwargs` to `LangGraphAgent`.
- Smart mode disables tool pre-binding (`langgraph_agent.py:279`).

---

## 4. Testing Landscape

### Existing Coverage

- `tests/codemie/agents/test_smart_tool_selection.py` (read via codegraph):
  - `TestSmartToolSelector` (:187): init (:190), `select_tools` with mocked `get_tools_by_query` asserting `tool_names_filter` (:202, :230), default tools (:233), name extraction (:260), filtering (:282).
  - `TestSmartReactAgent` (:318): standard-agent fallback below threshold (:323), structured output (:339), init logging (:362).
  - `TestEndToEndSmartToolSelection` (:406-429): asserts only `agent is not None`.
- `tests/codemie/service/tools/test_toolkit_service.py` and `tests/codemie/service/tools/test_toolkit_lookup_service.py` exist; not read.
- Codegraph references a `test_get_tools_with_smart_lookup` and `test_initialize_toolkit_tools` against `ToolkitService`; file not confirmed.
- `tests/codemie/service/test_assistant_service.py` (plan Task 1 target) does NOT exist. Nearby: `tests/codemie/service/test_assistant_service_build_agent_deleted_datasource.py`, `tests/codemie/service/test_assistant_service_headers.py`.

### Testing Framework and Patterns

- pytest, with `@patch('codemie.agents.smart_react_agent.config')` to set threshold, `Mock(spec=ChatOpenAI)` as model, `@patch('codemie.agents.smart_tool_selector.ToolkitLookupService.get_tools_by_query')`, and `@pytest.mark.asyncio` on test classes.
- Framework version not checked.

### Coverage Gaps

- No read test covers: smart ON with manual toolkits present; `limit=None` anywhere; `top_k=None`; empty query in the `ToolkitService` smart branch; the OFF-mode legacy limit in `build_agent`.
- The existing `limit`-related assertions (`test_select_tools_with_query`, `:202-230`) will need review under plan Task 2.

---

## 5. Configuration and Environment

### Environment Variables

- `TOOL_SELECTION_ENABLED`: global smart switch (`config.py`; read at `toolkit_lookup_service.py:308` and `assistant_service.py:564`).
- `TOOL_SELECTION_THRESHOLD`: minimum tool count for selection (`smart_react_agent.py:79`).
- `TOOLS_INDEX_NAME`: ES index, default `codemie_tools` (`toolkit_lookup_service.py:311`).
- `FILE_SYSTEM_TOOLS_ENABLED`: admin file-system tools, default false (`file_system/toolkit.py:82`).
- `TOOL_SELECTION_LIMIT`: not located in any indexed symbol or snippet.

### Configuration Files

- `src/codemie/configs/config.py`: exists; not read. It should define the three TOOL_SELECTION/TOOLS_INDEX settings above; `TOOL_SELECTION_LIMIT` is unverified.

### Feature Flags and Deployment Concerns

- Per-assistant `assistant.smart_tool_selection_enabled` is read at `assistant_service.py:564`; its model field was not located.
- Research tools (Tavily, Google) are gated by API-key presence, not by flags (`research/toolkit.py:73-81`).
- Deployment manifests and secrets handling were not searched.

---

## 6. Risk Indicators

- **Hard cap spans three layers**: `toolkit_lookup_service.py:286` (top_k 5), `smart_tool_selector.py:118` (2× widening) and `:242`/`:255` (truncation). Uncapping requires all three, plus `toolkit_service.py:529`.
- **`None` limit path (inferred, verify by test)**: `LangGraphAgent` passes `None` (`langgraph_agent.py:349`) and `build_agent` never sets it (`assistant_service.py:604-636`). `smart_tool_selector.py:118` (`None * 2`) would raise, and the `try` around it appears to fall back to `[], []` (`:157-158`). The live path may then return `get_default_tools(count=None)`, which is the whole registry (`:230`, `:269`). Current smart behavior may be degenerate.
- **`top_k=None` fails silently**: `search_and_rerank/tool.py:74` compares `top_k <= 0`; `get_tools_by_query` swallows the error and returns `[]` (`toolkit_lookup_service.py:397-399`). `RRF(top_k=...)` (`tool.py:117`) and any KNN sizing derived from `top_k` were not read.
- **Manual toolkits suppress smart lookup**: `toolkit_service.py:524` gate; `_add_code_tools` also reads `assistant.toolkits` (`:1565-1566`).
- **Empty-query fallback**: `build_search_query_with_history` returns None (`toolkit_lookup_service.py:418-420`), and `toolkit_service.py:527-528` then adds no toolkits. Deterministic fallback exists only inside the agent selector (`smart_react_agent.py:230`).
- **Feature-flag additions**: `_augment_toolkits_with_feature_flags` (`toolkit_service.py:219`, body not read) runs after lookup (`:536`). Its additions enter the selection universe only through `tools`.
- **Missing config symbol**: `TOOL_SELECTION_LIMIT` is not located; `build_agent` passes no legacy limit, so the plan's OFF-branch contract (Task 1) is unmet today.
- **Plan drift**: the plan's test file `tests/codemie/service/test_assistant_service.py` and spec path `docs/superpowers/specs/smart-tools-runtime-behavior.md` do not exist. The plan is untracked.
- **Silent empties**: lookup returns `[]` when `TOOL_SELECTION_ENABLED` is off or on any exception (`toolkit_lookup_service.py:308`, `:397-399`).
- Speculative: uncapped selection may place the full registry's tool schemas in each prompt, raising token cost.
- Speculative: `limit=None` could call for a non-`None` sentinel or explicit branch in the lookup, since `top_k` is required to be positive.

---

## 7. Summary for Complexity Assessment

The change touches four layers: service orchestration (`assistant_service.py:503`, `assistant_engine_builder.py:280`), tool assembly (`toolkit_service.py:473`, `toolkit_lookup_service.py:283`), search (`search_and_rerank/tool.py:41`) and the LangGraph agent (`smart_react_agent.py:41`, `smart_tool_selector.py:33`, `langgraph_agent.py:118`). Five plan tasks name roughly ten source and test files, and the plan itself is the only design record. Technical novelty is low: the smart graph, selector and lookup already exist, and the work is changing limits and gates.

Test coverage is thin on the target behavior. `test_smart_tool_selection.py` covers selector and graph construction but asserts little about outputs, and no read test covers smart ON with manual toolkits, `limit=None`, or `top_k=None`. Key risks are the `None`-limit path that may already degrade silently, `top_k=None` failing silently inside the lookup, and manual toolkits suppressing smart lookup at `toolkit_service.py:524`.

Implementation digest (anchors):
- Hard caps: `toolkit_lookup_service.py:286`, `smart_tool_selector.py:118`, `:242`, `:255`, `smart_react_agent.py:49`.
- Manual scoping: `toolkit_service.py:520`, `:524`, `:1565-1566`.
- Flag derivation: `assistant_service.py:564`, passed at `:577-588`.
- Plan Task 1 limit contract is absent: `assistant_service.py:604-636`.

---

## 8. External References

Plan file `/Users/Andrada_Anca/work/codemie-dev/codemie/docs/superpowers/plans/2026-10-13-smart-tool-upgrade-backend.md` — resolved, read in full.

- Goal: when Smart Tools is ON, requests use all relevant integrations with no `TOOL_SELECTION_LIMIT` truncation, and manual toolkit selection does not constrain runtime tools. When OFF, existing limits and manual selection are unchanged.
- Global constraints: `smart_tool_selection_enabled` stays a stable boolean for API clients; ON means uncapped dynamic search; OFF is unchanged; backend docs and acceptance tests are required.
- Review focus: ON with many tools is not capped; ON with manual toolkits is not manual-only; OFF has no drift; empty query falls back deterministically; web search and code interpreter additions take part in smart selection.
- Task 1 (`assistant_service.py`, `assistant_engine_builder.py`, `langgraph_agent.py`): ON passes `tool_selection_limit=None`; OFF passes `config.TOOL_SELECTION_LIMIT`.
- Task 2 (`smart_tool_selector.py`, `smart_react_agent.py`): `select_tools(query, limit: int | None, history)`; `limit=None` forwarded, no local truncation.
- Task 3 (`toolkit_lookup_service.py`): `get_tools_by_query(limit: int | None = 5)`; `None` becomes nullable `top_k`.
- Task 4 (`toolkit_service.py`, maybe `tools_info_service.py`): ON builds the toolkit universe from available integration metadata, not manual selections; OFF keeps `_merge_skill_toolkits`.
- Task 5: writes `docs/superpowers/specs/smart-tools-runtime-behavior.md` and acceptance tests in the three named test files.
