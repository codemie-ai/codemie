# Technical Research

**Task**: mcp json-schema toolkit args
**Generated**: 2026-11-24
**Research path**: filesystem

---

## 1. Original Context

Resolve open review thread on GitLab MR 4559 (branch EPMCDME-15972_mcp-args-stripped, repo C:\Projects\EPAM\codemie-dev\codemie, checked out at origin head 0362adbbe). Reviewer comment (src/codemie/service/mcp/toolkit.py:665):
"A property without `type` still empties the whole tool declaration. `json_schema_to_model` raises `TypeError: Cannot determine Pydantic type for schema fragment` for a property that has only annotation keywords, e.g. {"description": "Employee external ids"} or {"title": "Externalids"} (what FastMCP/Pydantic emit for an Any param). `_schema_to_type_annotation` maps only `{}` and `type: any` to `Any`. The toolkit fallback then gives the tool `_passthrough_schema`. For {"type":"object","properties":{"externalIds":{"description":"ids"}}} tool_call_schema has no properties; {"externalIds": [...]} is forwarded unchanged. Impact: AC1 (properties kept in tool declaration) not met; LLM not told load_employees_profile takes externalIds; other properties of the same tool lose declaration/validation; undeclared keys forwarded instead of rejected (AC5). Recommendation: treat a fragment with no type keyword and only annotation keywords (description, title, default, examples) as Any, in the branch of `_schema_to_type_annotation` that already handles {} and type:any. Gate on `cache.close_undeclared` so enterprise_tool.py stays unchanged. Add a test with the ticket's shape."

---

## 2. Codebase Findings

### Existing Implementations
Purpose: convert an MCP tool inputSchema into a Pydantic args model.
- `src/codemie/core/json_schema_utils.py:651` `_schema_to_type_annotation` — dispatcher. Branch at line 687: `elif not core_schema or core_schema.get("type") == "any": Any`. Only an empty dict or `type: any` yields Any. Anything else with no recognised keyword reaches the else at 692-697 and raises `TypeError("Cannot determine Pydantic type for schema fragment ...")`. Before that, `_handlers_after_primitive_types` (625) handles `$ref` and `not`.
- `json_schema_utils.py:84` `json_schema_to_model(schema, *, close_undeclared=False)`; `Cache.__init__` (line 47) stores `close_undeclared`, so `cache.close_undeclared` is reachable inside `_schema_to_type_annotation` (the `cache` arg). Other consumers of the flag: lines 148, 445.
- Property entry: line 391 calls `_schema_to_type_annotation(prop_model_name, prop_name, prop_schema, cache)`. Other callers: 331 (map values), 479 (variants), 751 (anyOf variants), 837 (array items, which already use `Any if not item_schema`). A change in the dispatcher therefore also affects nested properties, map values, variants and items.
- `src/codemie/service/mcp/toolkit.py:612-624` `_create_args_schema`: calls `json_schema_to_model(input_schema, close_undeclared=True)`; field-less non-forbid models become `_passthrough_schema` (67). `toolkit.py:662-679` (the reviewer's line 665): any exception from `_create_args_schema` falls back to `_passthrough_schema(sanitized_name)` with a warning. That is the path that empties the declaration.
- `src/codemie/enterprise/enterprise_tool.py:142` calls `json_schema_to_model(args_schema_dict)` with default `close_undeclared=False`. This is the only other production caller.

Other touched code: none beyond the above.

### Decisions Already in the Code
- Branch history (recent commits) put the extra-key policy in the schema builder and gate it on `close_undeclared`; MCP toolkit passes True, enterprise does not.
- Conversion failure is meant to degrade to passthrough, not to fail tool creation (`test_conversion_failure_falls_back_to_passthrough_and_warns`, uses `$ref` to a missing def).
- `test_json_schema_error_handling.py:60` pins `{"type": "unknown"}` -> `TypeError "Cannot determine Pydantic type"`. A type-less annotation-only fragment is not pinned by any test found.

### Task Statements Checked Against the Code
- "`_schema_to_type_annotation` maps only `{}` and `type: any` to `Any`": holds (line 687).
- "`json_schema_to_model` raises TypeError for annotation-only property": holds by reading the dispatch order (enum/type/object/ref/not all absent -> else branch). Not executed here.
- "toolkit fallback gives `_passthrough_schema`": holds (toolkit.py 662-671).
- "Gate on `cache.close_undeclared` so enterprise_tool.py stays unchanged": holds; enterprise_tool.py:142 uses the default False, so a gated branch leaves its behaviour as is (it would keep raising for such fragments).
- "AC1/AC5": ticket text not in reach; unverified.

### Consumers of Changed Contracts
Searched `json_schema_to_model(` and `_schema_to_type_annotation` across the repo: production callers are toolkit.py:613 (close_undeclared=True) and enterprise_tool.py:142 (False). Tests under `tests/codemie/core/test_json_schema_*.py` (15 files) and `tests/codemie/service/mcp/test_toolkit_mcp_tool.py` use the default flag. A gated change affects only close_undeclared=True callers, i.e. the MCP toolkit and its tests.

### Architecture and Layers Affected
Core utility (`core/json_schema_utils.py`) and service (`service/mcp/toolkit.py`, no change implied by the recommendation).

### Integration Points
MCP tool definitions from FastMCP/Pydantic servers feed `tool_def.inputSchema`; `MCPTool.args_schema` drives `tool_call_schema` shown to the LLM and `_parse_input` validation.

### Patterns and Conventions
Handlers are chained in an if/elif dispatcher; `_check_for_unsupported_keywords` and `_check_for_non_spec_keywords` run only in the failing else. Commit history shows cognitive-complexity reduction was requested earlier (3bccf66b4c), so a new branch should stay small or use a helper.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/testing/testing-patterns.md` and `.ai-run/guides/quality-gates.md` apply (not read in depth; the survey was scoped to the code).

### Architectural Decisions
None found beyond inline comment at toolkit.py:614-616.

### Derived Conventions
Tests are pytest, parametrised; commit subjects start with `EPMCDME-15972:`.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/mcp/test_toolkit_args_forwarding.py`: parametrised forwarding cases (line 63-82), fallback case (85), undeclared key rejected by name (97). Helper `_toolkit(schema)` builds a toolkit with a mock client; `tool.invoke`, `tool._parse_input`, `client.invoke_tool.call_args.kwargs["tool_args"]` are the assertion points.
- `tests/codemie/core/test_json_schema_error_handling.py`, `test_json_schema_to_model_basic.py`: converter behaviour.

### Testing Framework and Patterns
pytest, `unittest.mock.patch` on `codemie.service.mcp.toolkit.logger`.

### Coverage Gaps
No test for a type-less annotation-only property (`description`/`title` only) in either the converter or the toolkit.

---

## 5. Configuration and Environment

No env vars, flags or deployment config relate to this area.

---

## 6. Risk Indicators

- Speculative: the dispatcher change is shared by nested properties, map values, variants and items; type-less annotation-only fragments there would also become Any when `close_undeclared` is True.
- Speculative: the "annotation keywords only" check must not swallow fragments carrying other unsupported keywords (e.g. `not`, `$ref` are handled earlier; others like `const` or `format` alone would still need to reach the error path). The allowed key set is a design decision (reviewer lists description, title, default, examples).
- Speculative: `enterprise_tool.py:142` keeps the old raising behaviour if gated; the gate is the reviewer's choice and creates divergent behaviour between two callers of one function.
- Line 687 branch is already near the complexity limit noted in history (3bccf66b4c).

---

## 7. Summary for Complexity Assessment

Layers: one core utility function (`_schema_to_type_annotation`, branch at json_schema_utils.py:687) plus one test file in `tests/codemie/service/mcp/` (and optionally a converter test). toolkit.py is the symptom site and not necessarily a change site. Small surface: roughly 1 source file, 1-2 test files.

No novelty: the pattern (Any for unconstrained fragments) already exists in the same branch and in array items. Coverage is good around the area (forwarding tests with a ready `_toolkit` helper), with a specific gap for type-less annotation-only properties.

Key risks: shared dispatcher reaches nested positions; the exact annotation-keyword set; the `close_undeclared` gate leaves enterprise_tool behaviour unchanged by design.

---

## 8. External References

None named by the task (MR 4559 and ticket AC1/AC5 text were not accessible in the filesystem).
