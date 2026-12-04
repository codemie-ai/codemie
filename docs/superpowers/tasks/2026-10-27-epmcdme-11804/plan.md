# EPMCDME-11804 Implementation Plan

**Goal:** The configured tool output limit governs Confluence page reads; truncation names the limit and its source; the workflow tool step limit takes effect.
**Spec:** `spec.md` (same dir). Backend `codemie` only. Commit per task using the repository's existing convention (`EPMCDME-11804: <Description>`).
**Tests:** pytest with `unittest.mock`; run targeted files only per `.ai-run/guides/quality-gates.md`. No whole-suite gate task here.

Order matters: Task 1 adds the fields and method that Tasks 2-4 use.

---

### Task 1: Source tracking, truncation notice and `apply_tokens_limit` on `CodeMieTool`

**Files:** modify `src/codemie_tools/base/codemie_tool.py:83-90,276-315`; tests in `tests/codemie_tools/base/test_codemie_tool.py`.

- [ ] Add field `tokens_size_limit_source: str = "tool default"` next to `tokens_size_limit` (l.86).
- [ ] In `_limit_output_content`, keep the existing `"{truncate_message} Ratio limit/used_tokens: {ratio}. Tool output: {data}"` string untouched and append a trailer after `{data}`. The trailer states the limit in tokens, `tokens_size_limit_source`, that the output is INCOMPLETE and must not be used to rewrite or write back a whole page or document, and that raising the named setting lifts the limit. Build it in a small private helper. Add the source to the `output is too long` log line. The `TruncatedOutputError` path raises the same text.
- [ ] Add `apply_tokens_limit(self, output)`: calls `self._limit_output_content(output)` and returns only the first element.
- [ ] Check `src/codemie/agents/tools/kb/search_kb.py:223-240` still works: the trailer must not contain `COVERAGE_KEY`.

**Test-first: yes — a tool with `tokens_size_limit=5` and long output returns text containing the old prefix, `Ratio limit/used_tokens:`, `5`, the source label and the INCOMPLETE warning (fails now: no trailer, no `tokens_size_limit_source`).**
Also cover: `throw_truncated_error=True` exception carries the same text; default source is `"tool default"`; `apply_tokens_limit` truncates over-limit output and passes through under-limit output unchanged; existing search_kb truncation tests still pass.

### Task 2: Confluence cap becomes a class default, not a per-call override

**Files:** modify `src/codemie_tools/core/project_management/confluence/tools.py:85-96,133-198`; tests in `tests/codemie_tools/core/project_management/confluence/test_tools.py:118-133`.

- [ ] Declare `tokens_size_limit: int = 20000` on `GenericConfluenceTool` (class field default).
- [ ] Remove the `narrow_output_limit` parameter and the assignment from `process_search_response`, `_perform` and `execute`. `process_search_response(relative_url, response)` only converts page bodies with `markdownify`. The model and script paths no longer differ, so delete the `_execute_for_script` override; the base class delegates to `execute`.
- [ ] Strengthen `test_process_search_response_page` (it still passes at 20000, but must also prove no mutation).

**Test-first: yes — with `tokens_size_limit` set to 100000 on the tool, a page GET via `execute()` leaves `tokens_size_limit == 100000` and `_run` of a ~25000-token page returns no truncation text (fails now: the call resets it to 20000).**
Also cover: no configured limit still truncates a large page at 20000; a page GET then a non-page GET on one instance leaves the limit unchanged; several large pages (parametrized) are returned in full under a 100000 limit; script path still returns raw output.

### Task 3: Set the limit source where limits are assigned

**Files:** modify `src/codemie/service/assistant_service.py:673-683` and the call at ~899; `src/codemie/agents/assistant_agent.py:395-397`; `src/codemie/agents/langgraph_agent.py:1190-1191`; tests in a new `tests/codemie/service/test_assistant_service_propagate_token_limit.py` and the existing agent tests for the two agents.

- [ ] `propagate_token_limit` gets an optional `source: str = "tool default"` argument (existing callers keep working). Set `tool.tokens_size_limit_source = source` beside the limit, guarded by the same `hasattr` check. The workflow call at ~899 passes `"workflow limit_tool_output_tokens"`.
- [ ] `assistant_agent.py` and `langgraph_agent.py` (identical assignment) also set `tool.tokens_size_limit_source = "assistant tools_tokens_size_limit"`. The langgraph site is included so assistants on that path are not mislabelled `"tool default"`.

**Test-first: yes — `propagate_token_limit(assistant, [tool], 100000, source="workflow limit_tool_output_tokens")` sets both limit and source on a `CodeMieTool`, skips objects without the attribute, and a propagate-then-Confluence-page-read keeps 100000 with that source in the truncation text (fails now: no `source` argument, no override-safe Confluence tool).**
Also cover: assistant-level label after agent tool setup; `"tool default"` when nothing is set.

### Task 4: Make the workflow tool-step limit effective in `ToolNode`

**Files:** modify `src/codemie/workflows/nodes/tool_node.py:161-171,244-252`; replace mocks in `tests/codemie/workflows/test_tool_node_context.py:298,355,411,587,658,724,823-1018`.

- [ ] Regular tools: keep the guard (`self._tool_config.tokens_size_limit is not None`). Set `tool.tokens_size_limit` and `tool.tokens_size_limit_source = "workflow tool step tokens_size_limit"`, then `tool.apply_tokens_limit(result)`. Without a step limit, return the result untouched.
- [ ] MCP tools: when the step limit is set, assign it and the same source label before `apply_tokens_limit`; otherwise the MCP default (30000) applies through `MCPTool._limit_output_content` (`service/mcp/toolkit.py:257`, inherits the new method). Do not edit `toolkit.py`.
- [ ] Replace `Mock(apply_tokens_limit=...)` with a real `CodeMieTool` subclass fixture (and a real `MCPTool` for the MCP case) so the real method runs. Mocks that merely satisfy `hasattr` for unrelated tests may stay.

**Test-first: yes — a regular step with `tokens_size_limit=5` and a long real-tool result returns the truncation notice naming "workflow tool step tokens_size_limit"; without a step limit the same result is returned byte-identical; an MCP step result over 30000 tokens is truncated through `MCPTool` (fails now: `apply_tokens_limit` does not exist on real tools, so nothing is truncated).**

### Task 5: Documentation

**Files:** modify `docs/workflows/02_configuration_reference.md:38,48-68`; `docs/workflows/11_troubleshooting.md`.

- [ ] Configuration reference: actual precedence (workflow `limit_tool_output_tokens` or assistant `tools_tokens_size_limit` over the tool default; Confluence default 20000; workflow default 10000), the tool-step `tokens_size_limit`, and the truncation notice with its source label.
- [ ] Troubleshooting: new "tool output truncated" entry: how to read the notice, which setting to raise per source label, and the caveat that large limits can exceed the model context window. Note that the docs.codemie.ai page is outside this repo.

**Test-first: no — documentation only; no executable behaviour to assert.**

---

**negative-constraints (non-goals from spec):** no cap changes on search_kb/repo/xwiki/open_api (no task touches them; Task 1 only checks search_kb still passes); `service/mcp/toolkit.py` duplicated truncation untouched (Task 4 says so); no pagination or Confluence schema change (Task 2 removes code only); workflow default, schema range and config values unchanged; no `codemie-ui`/`codemie-sdk` edits; regular tool steps without a step limit are not truncated (Task 4 guard kept).
