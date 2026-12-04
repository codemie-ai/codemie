# EPMCDME-11804: Configured tool output limit must govern Confluence page reads

Repo: `codemie` (backend only). Size M (17). Inputs: `technical-analysis.md`, Jira EPMCDME-11804.

## Problem

`GenericConfluenceTool.process_search_response` (`src/codemie_tools/core/project_management/confluence/tools.py:191-197`) assigns `self.tokens_size_limit = 20000` on every model-path page GET (`/rest/api/content/<id>`). That runs after the user's limit has been applied: `AssistantService.propagate_token_limit` for workflow assistant nodes (`assistant_service.py:674`, called at ~898), `assistant_agent.py:396` for assistants. The user's `limit_tool_output_tokens` (for example 100000) is silently replaced, `CodeMieTool._limit_output_content` (`codemie_tool.py:276-315`) cuts at 20000, and the message does not say why. Separately, `tool_node.py:165,247-249` calls `apply_tokens_limit`, which is defined nowhere in `src/`, so a workflow tool step's `tokens_size_limit` does nothing. Truncated Confluence reads are also unsafe for read-modify-write, because the model cannot tell the page is partial.

## Design (decided with the requester)

1. **Confluence cap becomes a default, not an override.** `GenericConfluenceTool` declares `tokens_size_limit: int = 20000` as a class-level field default. The per-call assignment is removed, and so is the `narrow_output_limit` flag, because the model and script paths no longer differ. Precedence: workflow `limit_tool_output_tokens` or assistant `tools_tokens_size_limit` (applied by attribute assignment) over the 20000 default. A page read never mutates tool state, so a later non-page call on the same instance is unaffected.
2. **Limit source tracking.** `CodeMieTool` gains `tokens_size_limit_source: str`, defaulting to `"tool default"`. The sites that assign a limit also set it: `propagate_token_limit` (new optional `source` argument; the workflow caller passes `workflow limit_tool_output_tokens`), `assistant_agent.py:396-397` (`assistant tools_tokens_size_limit`), and the tool node (`workflow tool step tokens_size_limit`).
3. **Disclosure and completeness warning in the shared truncation message.** `_limit_output_content` keeps its existing text, including the `"{truncate_message} Ratio limit/used_tokens: {ratio}. Tool output: {data}"` prefix. It appends a trailer after the truncated data. The trailer states: the applied limit (tokens), its source, that the output is INCOMPLETE and must not be used to rewrite or write back a whole page or document, and how to raise the limit (the source setting). The `output is too long` log line also gets the source. The `throw_truncated_error` path carries the same message. Placement after the data is my call: it keeps the `Ratio ... Tool output:` substring contiguous for existing matchers. The builder must check it against search_kb's `TRUNCATION_COVERAGE_SUFFIX` override (`search_kb.py:223`).
4. **Implement `apply_tokens_limit` on `CodeMieTool`.** `apply_tokens_limit(output)` runs `_limit_output_content` and returns only the (possibly truncated) output. It reuses the same message and logging as a normal tool run. `MCPTool` subclasses `CodeMieTool` and overrides `_limit_output_content`, so it picks the method up on the MCP path. The tool node's behaviour:
   - Regular tools: unchanged guard. Truncate only when the tool step sets `tokens_size_limit`; set the limit and its source on the tool, then call the method. With no step limit, nothing is truncated (no new behaviour).
   - MCP tools (`tool_node.py:165`): the call now takes effect, so output is cut at the MCP default (`MCP_TOOL_TOKENS_SIZE_LIMIT`, 30000) or at the step's `tokens_size_limit` when set. Today it is a silent no-op, so this matches the intent in the code comment.
5. **Docs.** `docs/workflows/02_configuration_reference.md` documents the actual precedence, the Confluence 20000 default, the tool-step limit, and the truncation notice. `docs/workflows/11_troubleshooting.md` gets a "tool output truncated" entry covering how to read the notice, which setting to raise, and the model-context caveat.

## Acceptance criteria

1. A workflow assistant with `limit_tool_output_tokens: 100000` reads a Confluence page of at most 100000 tokens in full: no truncation text, and `tokens_size_limit` stays 100000 after the call.
2. A Confluence tool with no configured limit still truncates at 20000.
3. A page GET followed by a non-page GET on the same instance leaves `tokens_size_limit` unchanged.
4. A truncation message contains the existing prefix, the `Ratio limit/used_tokens:` text, the limit value, the limit source, and the incomplete-output warning. With `throw_truncated_error`, the exception carries the same text.
5. Source labels are correct for workflow assistant, assistant-level and tool-step limits, and `"tool default"` when none is set.
6. A workflow tool step with `tokens_size_limit` truncates its result through `apply_tokens_limit`. A step without it returns results untouched. The MCP step path truncates through the MCP tool's `_limit_output_content`.
7. The docs in the two files above are updated as described.
8. Tests: update `test_process_search_response_page` (it pins 20000); add tests for propagate-then-page-read, the non-page GET after a page GET, message content and source labels, and `propagate_token_limit`. Replace the mocked `apply_tokens_limit` usage in `test_tool_node_context.py` with real-behaviour tests for both node paths. Include a case with several large pages, as the ticket asks.
9. `make ruff` and the targeted pytest run from `.ai-run/guides/quality-gates.md` are green.

## Non-goals

- Caps on other tools: search_kb_*, `get_repository_file_tree`/`get_repository_file`, xwiki, open_api. Follow-up ticket.
- The truncation logic duplicated in `service/mcp/toolkit.py:257-300` (no source disclosure there), and source tagging at `toolkit.py:808-811`.
- Pagination, chunking or continuation retrieval, and any change to the Confluence tool schema or parameters.
- Changing the workflow default (10000), the schema range, or the `TOOL_TOKENS_SIZE_LIMIT` / `MCP_TOOL_TOKENS_SIZE_LIMIT` values.
- Any `codemie-ui` or `codemie-sdk` change.
- Truncating tool-node results when no step limit is set on a regular tool.

## Risks

- A workflow assistant on the default 10000 limit now gets Confluence pages cut at 10000, not 20000. This is the documented behaviour but visible to users. Large limits can exceed the model context.
- MCP tool-node steps start being truncated (30000 by default) where they were not before.
- The user-facing docs.codemie.ai troubleshooting page is outside this workspace and needs a separate update.
