# EPMCDME-15972 / 15768: MCP tool args stripped to `{}` — Plan

**Goal:** MCP tool args reach `invoke_tool` unchanged; undeclared keys on declared schemas are rejected by name.
**Scope:** `src/codemie/service/mcp/toolkit.py` only. Do NOT touch `src/codemie/core/json_schema_utils.py` (shared with `enterprise_tool.py:142`).
Commit per task using the repository's existing convention. Follow `.ai-run/guides/testing/testing-patterns.md` and `standards/code-quality.md`.

Negative-constraints: do not change shared json_schema_utils (honored: Tasks 1-2 edit toolkit.py only); never call `invoke_tool` with `{}` when LLM supplied args (Tasks 1-2); do not invoke the MCP server on rejection (Task 2). Checked: no task violates these.

## Task 1 — Passthrough args model instead of zero-field schema

Files: `src/codemie/service/mcp/toolkit.py:555-577` (`_create_args_schema`), `:615-632` (`_create_tools` fallback).

- Add a module-level helper `_passthrough_schema(name)` returning `create_model(f"{name}ArgsSchema", __config__=ConfigDict(extra="allow"))`.
- `_create_args_schema`: use the passthrough model when `inputSchema` is falsy, or `inputSchema.get("properties")` is absent/empty (log `logger.warning` naming `tool_def.name`). Otherwise `json_schema_to_model` as today.
- `_create_tools` except-branch (line 618): replace the zero-field `create_model` with the passthrough helper; keep the existing warning, which already names the tool (add the offending property name when the exception message/schema makes it known).
- Verify LangChain `_parse_input` keeps extras for an `extra="allow"` zero-field model (expected: `model_dump` includes extras); if not, override `_parse_input` on `MCPTool` for passthrough schemas only.

Test-first: yes — with `inputSchema={}`, `{"type":"object"}`, and `properties:{}`, `tool._parse_input({"names":"x","externalIds":["1"]}, None)` equals the input (fails today: returns `{}`).

## Task 2 — Reject undeclared keys by name when properties are declared

Files: `src/codemie/service/mcp/toolkit.py:555-577` (`_create_args_schema`).

- When the converted model has fields and its `model_config.get("extra")` is unset or `"ignore"`, wrap it in a subclass with `extra="forbid"` (respect schemas that explicitly allow extras). Pydantic's error names the key; `CodeMieTool._parse_input` (`codemie_tools/base/codemie_tool.py:122-140`) turns it into a `ToolException`, so `invoke_tool` is never reached.
- Declared-properties happy path must stay unchanged (same field names/types/required).

Test-first: yes — schema `{names: string}` called with `{"names":"a","bogus":1}` raises `ToolException` whose message contains `bogus`, and `invoke_tool.assert_not_called()` (fails today: `bogus` silently dropped).

## Task 3 — Regression tests and update of the buggy existing test

Files: new `tests/codemie/service/mcp/test_toolkit_args_forwarding.py`; edit `tests/codemie/service/mcp/test_toolkit_mcp_toolkit_validation.py:241-264` (`test_schema_with_missing_properties`).

- Fixtures: `MagicMock(spec=MCPConnectClient)` with `invoke_tool=AsyncMock(return_value=MCPToolInvocationResponse(...))`, `MCPToolDefinition` per case; invoke via `tool.invoke({...})` and assert `invoke_tool.call_args.kwargs["tool_args"]` equals the input exactly.
- Cases: string `names`; scalar ID; array `externalIds`; nested object; no-`properties` schema; `properties:{}`; conversion-failure fallback (e.g. unresolved `$ref` property) forwards args and logs warning naming the tool; undeclared key rejected naming the parameter; declared-properties happy path.
- Update `test_schema_with_missing_properties`: still 1 tool, but assert the schema is passthrough (`model_config["extra"] == "allow"`) and args survive `_parse_input`, instead of `len(__annotations__) == 0`.
- Run `tests/codemie/service/mcp/` and `tests/codemie/core/test_json_schema_*.py` to confirm no regression.

Test-first: no — this task is the tests themselves; Tasks 1-2 carry the failing-first tests (write them here first if working task-by-task).
