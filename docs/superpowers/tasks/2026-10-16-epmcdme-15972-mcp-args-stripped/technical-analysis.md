# Technical Research

**Task**: mcp toolkit json_schema_to_model args_schema
**Generated**: 2026-10-16
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-15972 — CodeMie Assistant strips arguments for Expertise Search MCP tools; MCP server receives `{}` instead of supplied args (search_employees_name{names}, load_employees_profile, load_employees_expertise{externalIds: array}). Reported root cause: tool declarations omit parameter `properties`, and a strict validator strips args as undeclared. Related EPMCDME-15768: load_employees_expertise with externalIds array gets `Arguments: {}`.
Acceptance criteria: (1) preserve MCP tool schema `properties` when building tool declarations; (2) forward valid args (names string) unstripped; (3) forward scalar IDs / arrays (externalIds) without converting to {}; (4) undeclared/invalid args produce an actionable validation error naming the parameter and never invoke the MCP server with an empty payload; (5) regression tests for string, scalar-ID, array/object arg shapes; (6) no regression for other MCP tools.
Prior reading (unverified, from an assistant): path is src/codemie/service/mcp/client.py list_tools -> toolkit.py MCPToolkit._create_args_schema -> src/codemie/core/json_schema_utils.py json_schema_to_model -> MCPTool.execute(**kwargs) -> client.invoke_tool(tool_args). Hypotheses: Pydantic default extra=ignore drops undeclared args; missing/empty `properties` yields zero-field model; SkipPropertyException silently skips properties; existing test test_schema_with_missing_properties encodes the behaviour. VERIFY each against actual source, and also check how LangChain StructuredTool parses args into args_schema, and whether anything else could produce `{}`. Determine what schema shapes lead to empty args, and how to prove the fix with a pure unit test.

---

## 2. Codebase Findings

### Existing Implementations (call chain verified)
- `src/codemie/service/mcp/models.py:360-375` `MCPToolDefinition.inputSchema: dict[str, Any]` (required, no normalisation).
- `src/codemie/service/mcp/toolkit.py:555-577` `MCPToolkit._create_args_schema`: `if tool_def.inputSchema:` -> `json_schema_to_model(...)`, else `create_model(f"{name}ArgsSchema")` (zero fields).
- `toolkit.py:593-637` `_create_tools`: any exception from `_create_args_schema` is swallowed; tool is built anyway with `create_model(...)` fallback (zero fields, line 618), logged only as `logger.warning` (628). This is a second route to a zero-field schema.
- `src/codemie/core/json_schema_utils.py:83-115` `json_schema_to_model` -> `_create_model_from_schema` (126-171). Base class `_ExcludeUnsetModel` (40-43); config from `_configure_model_extras` (400-413): only `additionalProperties:false` -> `extra="forbid"`; dict -> `allow`; otherwise Pydantic default `extra="ignore"`.
- `_process_properties` (334-361): iterates only `schema["properties"]`; `SkipPropertyException` (raised at 606 for empty `not`, and 815 for a property literally named `defaultValue`) silently drops that property at debug level (356).
- `src/codemie_tools/base/codemie_tool.py:122-140` `CodeMieTool._parse_input` wraps `BaseTool._parse_input` and converts any exception to `ToolException`. `_run` (142-159) calls `self.execute(*args, **kwargs)`.
- `toolkit.py:253-254` / `359-360` `MCPTool.execute(**kwargs)` -> `execute_with_context` -> `_aexecute_with_context` (141-190) -> `mcp_client.invoke_tool(tool_args=kwargs)` (158-163). No emptiness check anywhere.
- `src/codemie/service/mcp/client.py:231-236` `invoke_tool` posts `params={"name", "arguments": tool_args}` verbatim to MCP-Connect. Pure passthrough; it does not strip anything.

### Verified mechanism (reproduced locally with poetry python)
LangChain `BaseTool._parse_input` (langchain_core, dict branch): `result = args_schema.parse_obj(tool_input)`; then `validated_input = {k: getattr(result,k) for k in result_dict if k in tool_input}` plus fields with defaults. It iterates **model fields**, not input keys. So extra input keys are first ignored by Pydantic (`extra=ignore`), then absent from the loop. A zero-field model therefore returns `{}` with no error. Probe results of `json_schema_to_model(...).model_validate({"names":"a","externalIds":["1"]}).model_dump()`:
- `properties:{names:string}` -> `{'names':'a'}` (extra externalIds silently dropped)
- `properties:{}` -> `{}` (fields `[]`)
- no `properties` key, `type:object` -> `{}` (fields `[]`; also `_is_object_schema` passes on `type` alone)
- `properties:{externalIds: array of string}` -> `{'externalIds':['1']}` (OK)
- `externalIds` via `$ref` to `$defs` array -> OK
- `additionalProperties:false` with a missing field -> ValidationError `extra_forbidden` (this is the only path that errors today)

### Schema shapes that lead to empty args (answer to the question)
1. `inputSchema` is `{}`/falsy (toolkit.py:571 else-branch).
2. `inputSchema` has `type:object` with `properties` absent or `{}` while the server still accepts args (tests/…/test_toolkit_mcp_toolkit_validation.py:105-112 and 241-264 encode this as expected; asserts `len(__annotations__) == 0`).
3. Any one property whose conversion raises (`TypeError` for unresolved `$ref` at json_schema_utils.py:601, unsupported `if/then/else` 805, unknown schema 658, empty enum `ValueError` 769) makes the whole `json_schema_to_model` fail -> `_create_tools` fallback zero-field model for the ENTIRE tool (toolkit.py:615-631). Plausible real cause for externalIds (array with exotic `items`) but unproven; no actual Expertise Search schema exists in repo.
4. Property silently skipped via `SkipPropertyException` (named `defaultValue`, or `not: {}`), and LLM-supplied args for it are dropped.
5. Top-level `anyOf/oneOf` merges only branch `properties` (json_schema_utils.py:138-149); `if/then/else` or `$ref` at top level are not handled (`_is_object_schema` would reject -> TypeError -> fallback).
Note: the reported hypothesis "tool declarations omit properties" is shape 1/2; the LLM is shown the same zero-field schema, so it also sees no parameters (it may still guess args from the description, which are then stripped).

### Architecture and Layers Affected
Service layer (`service/mcp/toolkit.py`), core util (`core/json_schema_utils.py`, also used by `src/codemie/enterprise/enterprise_tool.py:142`, so changes to the util affect enterprise tools), tool base (`codemie_tools/base/codemie_tool.py`). MCP client unaffected.

### Integration Points
MCP-Connect HTTP via `MCPConnectClient`; LangChain `BaseTool` args parsing. `MCPToolkitService`/`ContextAwareMCPTool` copy `args_schema` from the original tool (toolkit.py:353), so one fix point covers both.

### Patterns and Conventions
Dynamic Pydantic models via `create_model`; broad `except Exception` + warning fallback; `ToolException` for tool-visible errors (`MCPToolExecutionError` in toolkit.py:66).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/agents/agent-tools.md`, `integration/mcp-integration.md` exist per AGENTS.md index (not read in depth; code is source of truth). No ADR on schema stripping found.

### Architectural Decisions
Comment at toolkit.py:280 of the test file: "Schema failure is now a warning (not error) — tool is added with fallback schema" — deliberate resilience decision that now permits arg loss.

### Derived Conventions
Failures to build a schema degrade gracefully rather than drop the tool.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/mcp/test_toolkit_mcp_toolkit_validation.py` (unittest.TestCase, MagicMock(spec=MCPConnectClient)): `test_schema_with_missing_properties` (241) asserts zero-field schema; `test_schema_with_unsupported_types` (266) asserts warning on fallback.
- `tests/codemie/core/test_json_schema_*.py` (basic, enum, oneof_anyof, nested_objects, model_config, required_optional, default_values): `test_empty_properties_object` (test_json_schema_to_model_basic.py:96), `test_pure_map_with_empty_properties`.

### Testing Framework and Patterns
pytest + unittest style, `MagicMock`/`patch`. No external servers required.

### Pure unit-test approach (no network)
Build `MCPToolkit(..., mcp_client=MagicMock(spec=MCPConnectClient) with invoke_tool = AsyncMock(return_value=MCPToolInvocationResponse(...)), tools_definitions=[MCPToolDefinition(name=..., inputSchema=...)])`, take `tools[0]`, call `tool._parse_input({"names":"x"}, None)` (asserts args kept) and/or `tool.invoke({...})`, then assert `mcp_client.invoke_tool.call_args.kwargs["tool_args"]` equals the input, or `assert_not_called()` for the rejection case. Cover string (`names`), scalar ID, array (`externalIds`), nested object; plus a no-`properties` schema and a fallback-schema case. Alternative lowest-level test: `json_schema_to_model(...).model_validate(...)`.

### Coverage Gaps
No test asserts args reach `invoke_tool`; no test for empty-payload rejection; fallback path asserts only the warning.

---

## 5. Configuration and Environment

### Environment Variables
`config.MCP_CLIENT_TIMEOUT`, `MCP_TOOL_TOKENS_SIZE_LIMIT` (unrelated to the bug).

### Configuration Files
None relevant.

### Feature Flags and Deployment Concerns
None found.

---

## 6. Risk Indicators

- Speculative: the simplest guard is a single point in `MCPToolkit._create_args_schema`/`_create_tools` (or `json_schema_to_model` config) making undeclared args fail loudly (e.g. `extra="forbid"` or checking input keys against `model_fields`) – but that changes behaviour for every MCP tool with sloppy schemas (AC 6) and for `enterprise_tool.py` if done in the shared util.
- Speculative: an alternative for shapes 1/2/3 is `extra="allow"` / passthrough when `properties` is absent, which keeps args flowing to servers that declare none.
- Existing test `test_schema_with_missing_properties` encodes the current behaviour and will need updating.
- Fallback zero-field schema (toolkit.py:615-631) hides a single bad property behind a warning; per-property degradation (to `Any`) would be a different, larger change in json_schema_utils.
- Cannot confirm the exact Expertise Search schemas; no fixtures in repo.
- `_parse_input` is only called in the LangChain run path; `run_for_script` (codemie_tool.py:199) and direct `execute` bypass schema validation entirely.
- Shared util `json_schema_to_model` is used by enterprise tools; keep changes in toolkit if possible.

---

## 7. Summary for Complexity Assessment

The bug lives in two small places: `MCPToolkit._create_args_schema`/`_create_tools` in `src/codemie/service/mcp/toolkit.py` (zero-field model when `inputSchema` is empty or conversion throws) and the default-`extra=ignore` behaviour of models built by `src/codemie/core/json_schema_utils.py`, combined with LangChain's `_parse_input`, which iterates model fields only, so unknown keys disappear without error and `MCPTool.execute` forwards `{}` to `MCPConnectClient.invoke_tool`, which is a pure passthrough. Reproduced: zero-field schemas return `{}` for any input. Declared string and array properties (including `$ref`-ed arrays) parse correctly, so the real Expertise Search schemas likely either omit `properties`, or contain one property that makes conversion throw and trigger the fallback.

Change surface is small (1-2 source files, 1-2 test files), no config, DB or API changes. Technical novelty is low. Test coverage in the area is reasonable but encodes the buggy behaviour and never asserts the forwarded payload; a pure unit test with a mocked `MCPConnectClient.invoke_tool` is straightforward. Main risk is behavioural: stricter validation can break other MCP tools whose schemas are incomplete (AC 6), and `json_schema_to_model` is shared with enterprise tools.

---

## 8. External References

None named by the task
