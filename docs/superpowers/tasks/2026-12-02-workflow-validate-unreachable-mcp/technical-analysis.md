# Technical Research

**Task**: workflow validation MCP tool node unreachable resource_validation MCPToolLoadException _is_tool_available _wrap_validation_errors
**Generated**: 2026-12-02
**Research path**: codegraph

---

## 1. Original Context

Bug EPMCDME-18260 (Sub-Bug of EPMCDME-15629, follow-up to EPMCDME-17255 / MR !4892). POST /v1/workflows/validate?error_format=json (and save/create/update with error_format=json) with a workflow whose TOOL node has mcp_server linked to an active, public catalog MCP config with an unreachable URL (http://127.0.0.1:9/mcp, streamable-http) returns 400 with string details "Failed to load MCP tools from '' - ... ConnectError ... (MCPBridgeError)" instead of a structured resource_validation issue (state_id mcp_tool_0, config_line, path mcp_server.name, meta.mcp_name). Inactive config already returns the structured issue. Suspected cause: _is_tool_available in src/codemie/workflows/validation/resources.py:424-450 catches only ValueError, so MCPToolLoadException (raised by MCPToolkitService in src/codemie/service/mcp/toolkit_service.py ~949-952) propagates to _wrap_validation_errors in src/codemie/rest_api/routers/workflow.py:139-160 which returns str(e). Carve-out for inactive only at resources.py:765-791 (_validate_tools_avaiability). Expected: unreachable MCP on a tool node yields a structured resource_validation issue. Need: understand, reproduce locally, plan fix.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: report a tool node's MCP server problem as a structured resource_validation issue.
- `src/codemie/workflows/validation/resources.py:424-450` `_is_tool_available` — for a WorkflowTool with `mcp_server`: returns True without probing if `resolve_dynamic_values_in_arguments`; else calls `MCPToolkitService.get_mcp_server_tools(...)` (live connect), finds the tool by name, feeds `record_tool_schema(schema_sink, ...)`, returns found/not found. `except ValueError: return False` only. Non-tool-node branch: `ToolsService.find_toolkit_for_tool`. Callers: `resources.py:741` (assistant tool names, string tools), `resources.py:786` (workflow tools).
- `resources.py:771-791` `_validate_tools_avaiability` — skips tools whose id / position is in `_tools_with_unavailable_mcp(unavailable_mcp)` (`resources.py:765-768`), so catalogue-unavailable (missing/inactive/not public) tools are never probed. Other tools go to `_is_tool_available`; a False result becomes "Tool does not exist" tuples per referencing state.
- `resources.py:324-346` `_build_unavailable_mcp_errors` — builds the structured issue for each `UnavailableLink`: message `UNAVAILABLE_WORKFLOW_MCP_MESSAGE` with server name (`_mcp_message`, :144), `state_id` via `_first_state_using`, `path` `mcp_server.name` (tool) or `name` (assistant), `config_line` via `line_finder.find_line_for_mcp_server`, `meta=MCPMeta(mcp_name=...)`. Part of `WorkflowConfigResourcesValidationError.to_dict()` (:175-191, error_type resource_validation). Text format: `_mcp_messages_entry` (:147).
- `src/codemie/service/mcp/access_control.py:104` `UnavailableLink(address, server)` and `:295` `find_unavailable_links` — decides from the catalogue entry only (missing/inactive/not public via `unavailable_reason`); no connectivity check; never raises.
- `src/codemie/service/workflow/save_validation.py:211-243` `_gate_mcp_servers` — with json format, collects `UnavailableLink`s (`_find_unavailable_links`) and passes them as `unavailable_mcp` through `WorkflowExecutor.validate_workflow(_with_report)` (`src/codemie/workflows/workflow.py:241-265`) into `validate_workflow_config_resources_availability(..., unavailable_mcp=)` (`resources.py:834-941`). Text format keeps the early plain-text refusal (returns None).
- `src/codemie/service/mcp/toolkit_service.py:861-952` `_process_single_mcp_server` — any non-auth Exception becomes `MCPToolLoadException(mcp_server.name, e)` (:949-952). Passes through unchanged: `MCPAuthenticationRequiredException`, `BrokerAuthRequiredException`, `MCPMissingCredentialsError`. `:391-455` `_process_single_server_for_tools` converts auth challenges to payloads and re-raises (`raise`, :445) when no auth payload/discovery candidate exists. `get_mcp_server_tools` at :204.
- `src/codemie/service/mcp/models.py:623-670` `MCPToolLoadException` — plain `Exception` (not ValueError); has `server_name`, `original_error`, `category` (`classify_mcp_error`), message "Failed to load MCP tools from '<server_name>' - <err> (<ErrType>)". `MCPBridgeError` (:80) is deliberately not a ValueError.
- `src/codemie/rest_api/routers/workflow.py:138-160` `_wrap_validation_errors` — re-raises SQLAlchemyError, ValidationException, NotFoundException, ExtendedHTTPException, `save_validation.McpCatalogReadError`; any other Exception becomes 400 `WORKFLOW_CONFIGURATION_ERROR` with `details = e.args[0]` if json and dict, else `str(e).strip()`. This is where the string details in the bug come from. Endpoint `validate_workflow` at :761 (to_thread `save_validation.prepare` and `_run_pre_persist_update_validation`, :189).

Observed in the bug text: the message shows `from ''` (empty server name) — server_name is `mcp_server.name`, which is empty for a catalogue-linked server whose name is not set in the request; not checked further.

Other touched code:
- `src/codemie/workflows/config_resources_validation.py:175-234` — older duplicate `_is_tool_available` / `_validate_tools_avaiability` (no schema_sink, no unavailable_mcp), also `except ValueError` only; `:275` calls it. Which entry point still uses this module was not traced.
- `src/codemie/workflows/nodes/tool_node.py` and `src/codemie/service/mcp/mcp_tester.py` also call `get_mcp_server_tools` (runtime and tester).

### Decisions Already in the Code

- Convention: json error_format reports MCP problems as part of one resource_validation error alongside other resource problems (`save_validation.py:216-219` docstring; `workflow.py` executor takes `unavailable_mcp`). Catalogue state is decided before any connect, and unavailable tools are skipped to avoid a connect (`resources.py:782-783` comment: probing "would try to connect to a server the catalogue refuses ... and fail the whole validation with a load error").
- `MCPBridgeError` kept off ValueError so log sanitiser preserves text (`models.py:83-86`); consequence: `_is_tool_available`'s `except ValueError` does not catch it. Reason for the ValueError-only catch in `_is_tool_available`: none found.
- `_is_tool_available` returning False yields a "Tool '<id>' does not exist" issue (`_build_tool_error_detail`, :153-173; `path` tool_id), not an MCP issue; it has no way to carry the MCP server name/mcp_name meta.
- Dynamic MCP servers (`resolve_dynamic_values_in_arguments`) are never probed (:432-434).
- Auth-required results: `get_mcp_server_tools` returns/aggregates auth payloads rather than raising in some cases (`toolkit_service.py:427-446`); how validation treats them was not traced.

### Task Statements Checked Against the Code

- "`_is_tool_available` catches only ValueError" — holds (`resources.py:449`).
- "MCPToolLoadException raised by MCPToolkitService ~949-952" — holds (`toolkit_service.py:949-952`).
- "propagates to `_wrap_validation_errors` which returns str(e)" — holds (`workflow.py:152-160`; no MCPToolLoadException handling in the except list).
- "Carve-out for inactive only at resources.py:765-791" — holds; carve-out is by catalogue state (`UnavailableLink`), keyed by tool id or position.
- "Inactive config already returns the structured issue" — holds by code path (`find_unavailable_links` -> `_build_unavailable_mcp_errors`); tests exist (see section 4). Not run.
- "save/create/update with error_format=json have the same behaviour" — plausible: all go through `save_validation` -> `validate_workflow_config_resources_availability`; `_wrap_validation_errors` used by routers (create at :595-611 uses `_persist_and_finalize_new_workflow`). Not traced per endpoint.
- Reproduction values (state_id mcp_tool_0 etc.) — unverified; no local run done.

### Consumers of Changed Contracts

Shared things a fix could touch, with dependents:
- `_is_tool_available` (`resources.py:424`): `resources.py:741` and `:786`. Test file: `tests/codemie/workflows/test_config_resources_validation.py` (49 matches for `_is_tool_available`/`_validate_tools_avaiability`/`MCPToolLoadException`).
- `validate_workflow_config_resources_availability` signature/behaviour: called from the pipeline (`pipeline -> validate_workflow_config_resources_availability` per index), `WorkflowExecutor.validate_workflow_with_report` (`workflow.py:267`), and 12 callers of `WorkflowExecutor.validate_workflow` incl. `workflow_generator/nodes/validation.py`, `service/workflow_generator_service.py`; tests `tests/codemie/service/test_workflow_service_mcp_links.py`, `tests/codemie/workflows/validation/test_contract_linker.py`.
- `WorkflowConfigResourcesValidationError` ctor/`to_dict`/`unavailable_mcp`: tests `test_mcp_config_line_points_to_entry_and_none_when_unresolved`, `test_mcp_combined_with_other_resource_issue_in_one_error`, `test_mcp_issue_per_occurrence_two_nodes_two_issues`, `test_validate_reports_tool_node_mcp_issue_without_probing_the_server`, `test_tool_with_unavailable_mcp_is_not_probed_by_id`, etc.
- `_wrap_validation_errors` (`workflow.py:139`): wraps all workflow routes; any broadening changes status/details for every route.
- `MCPToolLoadException`: 33 callers (assistant_engine_builder, mcp_tester, toolkit_service, assistant_factory); the exception itself is unchanged by the task as described.
- `MCPToolkitService.get_mcp_server_tools`: 45 callers; same.

### Architecture and Layers Affected

- REST router (`rest_api/routers/workflow.py`): error wrapping.
- Service (`service/workflow/save_validation.py`, `service/mcp/access_control.py`, `service/mcp/toolkit_service.py`, `service/mcp/models.py`).
- Workflow validation (`workflows/validation/resources.py`, `workflows/workflow.py`).

### Integration Points

- Live MCP connection during validation via `MCPToolkitService.get_mcp_server_tools` -> MCP client/bridge (`MCPBridgeError`, httpx ConnectError).
- Catalogue (`MCPConfig`) read once in `_build_catalog_map`; `McpCatalogReadError` has its own pass-through.
- Line numbers via `YamlLineFinder.find_line_for_mcp_server`.

### Patterns and Conventions

- Structured issues are `WorkflowValidationErrorDetail` dicts with `state_id`, `path`, `config_line`, `meta`; one `resource_validation` error aggregates all categories.
- Typed validation exceptions raise ValueError-family with dict `args[0]` for json format (`workflow.py:153-157`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/**` Glob for validation-named files found none; project guides listed in AGENTS.md are relevant (`integration/mcp-integration.md`, `development/error-handling.md`, `api/endpoint-conventions.md`) but were not read here.

### Architectural Decisions
Inline comments only: `resources.py:782-783`, `save_validation.py:216-219`, `models.py:83-86`.

### Derived Conventions
See section 2 Patterns.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/workflows/test_config_resources_validation.py` — resource validation incl. MCP unavailable links (`_link` helper, per-occurrence issues, config_line, not probed by id/position, combined with other issues).
- `tests/unit/service/mcp/test_access_control.py` — `find_unavailable_links` (missing/inactive/not public).
- `tests/codemie/service/test_workflow_service_mcp_links.py`, `tests/codemie/workflows/validation/test_contract_linker.py`, `tests/codemie/rest_api/routers/test_workflow_model_selectability.py` (router validate).
- `tests/codemie/service/mcp/test_toolkit_service_*.py`, `test_mcp_tester.py` — MCPToolLoadException construction and categories.

### Testing Framework and Patterns
pytest; MagicMock/patch of `MCPToolkitService`; tests per memory run in docker/WSL (Postgres hazards, see project memory notes).

### Coverage Gaps
No test found where `get_mcp_server_tools` raises `MCPToolLoadException` inside `_is_tool_available`/validation (search for the exception across test files with "valid" in the name hit only `test_config_resources_validation.py`, not traced to this scenario).

---

## 5. Configuration and Environment

### Environment Variables
None found specific to this path (not exhaustively searched; MCP auth flag `is_mcp_auth_enabled()` is used in `toolkit_service.py:448`).

### Configuration Files
None relevant found.

### Feature Flags and Deployment Concerns
MCP restricted mode / catalogue gating is consulted in `MCPAccessControlService.validate_workflow_mcp`; `error_format` query param selects string vs json.

---

## 6. Risk Indicators

- The same unreachable server under an inactive/missing catalogue entry gives the structured issue, while an active one gives string 400; two code paths for one purpose (`access_control.find_unavailable_links` vs `_is_tool_available`) — see section 2.
- Speculative: any structured issue for a probe failure needs the server name for `meta.mcp_name` and a `UnavailableLink`-like address; `MCPToolLoadException.server_name` is the possibly empty request name (observed `''`), while the catalogue name is on the resolved config.
- Speculative: text format (`error_format=string`) for the same failure currently returns the same string 400; any change touches the shared `_wrap_validation_errors` or `_is_tool_available`, both used by other flows (generator, pipeline, runtime-adjacent).
- Speculative: auth-required and discovery-candidate outcomes of `get_mcp_server_tools` share the call and are not traced; changing the catch must not swallow them.
- Duplicate legacy module `workflows/config_resources_validation.py` has identical ValueError-only catch; unclear if live.
- Each validate call performs a live MCP connect with a timeout of unknown length (not found); unreachable `127.0.0.1:9` fails fast but a blackholed host may not.
- Reproduction not run: no local run done in this research.

---

## 7. Summary for Complexity Assessment

The defect sits at the boundary between MCP loading and workflow resource validation. Validation already has a structured MCP issue (`_build_unavailable_mcp_errors`, `UnavailableLink`) fed from the catalogue state before any connection; when the catalogue entry is usable, `_is_tool_available` connects live and only catches `ValueError`, so `MCPToolLoadException` (a plain Exception, raised at `toolkit_service.py:952`) escapes to `_wrap_validation_errors`, which stringifies it into a 400. Layers touched: validation module (`resources.py`), possibly the router wrapper, and tests; the surface is a handful of files in one flow.

Technical novelty is low: an existing issue shape and test helpers (`_link`) cover the structured output. The design-sensitive parts are how a probe-time failure maps onto that shape (name, address, line) and not affecting the text format, auth-required outcomes, or other users of the two shared functions. Test posture is good for the catalogue-unavailable path and thin for the probe-failure path.

Key risks are listed in section 6: duplicate legacy module, empty server name, shared wrapper, untraced auth-required handling, and no local reproduction yet.

---

## 8. External References

None named by the task (file/line references in the task are in this repository and were checked in section 2).
