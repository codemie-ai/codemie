# Untyped Annotation-Only Property Maps To Any Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task.

**Goal:** A property schema with no `type` and only annotation keywords converts to `Any` (MR 4559 review thread), so the MCP tool keeps its declaration.

**Architecture:** In `_schema_to_type_annotation` the `Any` branch also accepts annotation-only fragments, but only when `cache.close_undeclared` is True. A small helper holds the check so the dispatcher's cognitive complexity stays flat.

**Tech Stack:** Python, pydantic, pytest.

**Spec:** requirements inline (task prompt); research in `technical-analysis.md`.

Commit per task using the repository's existing convention (subject starts with `EPMCDME-15972:`).

## Acceptance criteria

- `{"type":"object","properties":{"externalIds":{"description":"ids"}}}` and the `{"title":"Externalids"}` variant keep `externalIds` in `tool_call_schema`.
- `externalIds` value is forwarded unchanged to `invoke_tool`; an undeclared key is rejected by name.
- Fragments with other unsupported keywords (`const`, `format`, ...) still raise `TypeError`.
- `enterprise_tool.py` is unchanged and keeps its behavior (`close_undeclared=False`).

## Task 1: Map annotation-only fragments to Any

**Files:**
- Modify: `src/codemie/core/json_schema_utils.py:687` (Any branch of `_schema_to_type_annotation`) plus a new helper just above the function (~line 650).
- Test: `tests/codemie/service/mcp/test_toolkit_args_forwarding.py` (append after `test_undeclared_key_rejected_by_name`, reusing `_toolkit`).

**Interfaces:**
- Produces: `_is_annotation_only(schema: JsonSchema) -> bool`, True when the schema has no `type` and every key is in `{"description", "title", "default", "examples"}`.

Test-first: yes — with `{"externalIds": {"description": "ids"}}` the converter raises TypeError, so the toolkit falls back to passthrough and `tool_call_schema` has no `externalIds`.

- [ ] **Step 1: Write failing tests** in `test_toolkit_args_forwarding.py`, parametrised over `{"description": "ids"}` and `{"title": "Externalids"}` as the `externalIds` property schema inside `{"type": "object", "properties": {"externalIds": <fragment>}}`:
  - `"externalIds" in tool.tool_call_schema.model_fields`
  - `tool.invoke({"externalIds": ["1"]})` -> `client.invoke_tool.call_args.kwargs["tool_args"]` equals `{"externalIds": ["1"]}`
  - `tool._parse_input({"externalIds": ["1"], "bogus": 1}, None)` raises `ToolException` matching `bogus`
  - A separate case with `{"const": "x"}` as the fragment still takes the passthrough fallback (logger warning mentions `my_tool`, same style as `test_conversion_failure_falls_back_to_passthrough_and_warns`).
- [ ] **Step 2: Run to confirm failure**

  Run: `poetry run pytest tests/codemie/service/mcp/test_toolkit_args_forwarding.py -v`
  Expected: new annotation-only cases FAIL; the `const` case passes.
- [ ] **Step 3: Implement** `_is_annotation_only` and change the branch at line 687 to `elif not core_schema or core_schema.get("type") == "any" or (cache.close_undeclared and _is_annotation_only(core_schema)):`. Do not touch `enterprise_tool.py`.
- [ ] **Step 4: Run to confirm pass**

  Run: `poetry run pytest tests/codemie/service/mcp tests/codemie/core -k "json_schema or toolkit" -v`
  Expected: all PASS (including `test_json_schema_error_handling.py`). Then `make ruff`.
