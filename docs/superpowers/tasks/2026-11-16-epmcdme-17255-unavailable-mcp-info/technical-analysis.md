# Technical Research

**Task**: MCP access control, workflow resource validation, YAML line lookup, assistant save validation (EPMCDME-17255)
**Generated**: 2026-11-13
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-17255 — tell the user where an unavailable MCP server is. Workflow validate/save (error_format=json) should return each unavailable catalogue MCP link as a resource_validation issue (one per occurrence; state_id, config_line from _source_yaml_config for block and flow YAML, path = `name` for assistant-node entry / `mcp_server.name` for tool node, meta.mcp_name via MCPMeta) instead of the early plain-text ValidationException from MCPAccessControlService.validate_workflow_mcp. Disabled entries and custom copies (use_custom_config) not reported (same as is_link). Works on create, update, POST /validate (restore from history) and the generator; error_format=text unchanged. Assistant save (create/update, validate_on_save, sanitize_for_save) adds a hint where to look; workflow text message unchanged. missing/inactive/not_public give the same generic message. Optional: message_with_disabled names the location of each disabled server. Touches service/mcp/access_control.py (check_catalog, unavailable_reason, _build_catalog_map, is_link, NodeAddress), workflows/validation/resources.py (WorkflowConfigResourcesValidationError, validate_workflow_config_resources_availability), workflows/validation/line_lookup.py (YamlLineFinder / NullYamlLineFinder), service/mcp/workflow_yaml_editor.py (_parse_nodes), routers/workflow.py, workflow_generator_service.py:118, _validate_catalog_entries. Out of scope: auto-removal, text-format message change, UI.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: refuse a workflow whose MCP link points at an unavailable catalogue entry.
- `src/codemie/service/mcp/access_control.py:413` `validate_workflow_mcp` — collects nodes (`collect_workflow_mcp_nodes` :396, yields `(NodeAddress, MCPServerDetails)`), `check_restricted`, per-node `check_duplicates`, then `check_catalog` over all links (:429). Raises `ValidationException`.
- `access_control.py:296` `check_catalog(links)` -> `_build_catalog_map` (:208, one `MCPConfig.get_by_ids`) -> `_validate_catalog_entries` (:261). Rule: loops links, `unavailable_reason` (:181: missing / inactive / not_public), logs exact reason, then ONE aggregated message "MCP server not available in the catalogue: <labels>. Choose another MCP server or ask your administrator." Message carries no location and no per-reason text. Takes `list[MCPServerDetails]`, so address is lost at that point.
- `is_link` (:100): enabled and mcp_config_id and not use_custom_config. Python twin of SQL `link_clause` in `service/mcp/link_predicate.py`. Rows projection `rebuild_workflow_rows` (:160) uses `entry_row_decision`.
- `NodeAddress` (:76): `kind` assistant|tool, `index` (position in parsed list), `server_index`; `render()` gives `assistants[i].mcp_servers[j]` / `tools[k].mcp_server`. Index is the parsed-list position, not the node `id`.
- Callers of `validate_workflow_mcp` (non-test): `routers/workflow.py:560` (create, runs on two candidates: raw request fields and a freshly parsed copy, outside the try that wraps exceptions to "Workflow Configuration error"); `service/workflow_service.py:262` via `validate_and_strip_workflow_mcp_servers` inside `validate_for_update` (:251, takes `error_format`, is also what POST `/workflows/{id}/validate` runs through `_run_pre_persist_update_validation`, routers/workflow.py:192/792); `service/workflow_generator_service.py:118` (calls it before `WorkflowExecutor.validate_workflow(...)`, which is called WITHOUT error_format there, so text default).

Purpose B: report a workflow resource problem with state_id, config_line and meta in json format.
- `workflows/validation/resources.py:65` `WorkflowConfigResourcesValidationError`: constructor takes tuples/lists per problem kind (assistants, tools, tools-from-assistants, datasources, invalid/missing integration, sub workflows, `invalid_tool_access: list[ToolAccessProblem]`); builds text `messages` for the string format; `to_dict()` (:156) concatenates `_build_*_errors()` into `{error_type: RESOURCE_VALIDATION, message: "Configuration references unavailable resources", errors}` using `WorkflowValidationErrorDetail(id, message, details, state_id, path, config_line, meta)` (models.py:53; `meta: ToolMeta | MCPMeta`; `MCPMeta(mcp_name)` models.py:47).
- Closest sibling: `_build_invalid_tool_access_errors` (:278) with `ToolAccessProblem(tool_id, message, state_id, path)` (workflows/validation/tool_access.py:36), `validate_tool_access` called at resources.py:781 and `_step_ids_of_tool` (tool_access.py:30) mapping a tool to its states (falls back to tool id when no state names it).
- `validate_workflow_config_resources_availability` (resources.py:749): computes `line_source_yaml = _source_yaml_config or yaml_config` (:770), raises the error only if any problem set is non-empty (:790-796); `extract_line_numbers` (line_lookup.py:61, uses `yaml.compose`, so block and flow style both produce `section[i].field` keys) and `yaml.safe_load` then build `line_number_map` and `workflow_config_dict`; `YamlLineFinder` is used only when both exist, else `NullYamlLineFinder` (resources.py:101-104).
- Consumer: `workflows/workflow.py:227 WorkflowExecutor.validate_workflow(workflow_config, user, error_format)` catches `WorkflowConfigResourcesValidationError` (:283), raises dict for json or text via `_raise_validation_error` (:210). Router create wraps to HTTP 400 (workflow.py:599-611) using `e.args[0]` dict for json.
- `_source_yaml_config`: PrivateAttr `core/workflow_models/workflow_config.py:326`; set in routers/workflow.py:187 (text before model-id rewrite). Only read at resources.py:770.
- `workflows/validation/line_lookup.py`: `YamlLineFinderBase` (:123) abstract methods per section (`state`, `assistant`, `tool`, `custom_node`, `top_level`); lookups find the item by `id` field in `workflow_config_dict[section]`, then `section[i].field_path` in map, fallback to any line of the item (:252). `NullYamlLineFinder` (:282) returns None for all. No lookup exists for `assistants[i].mcp_servers[j].name` or `tools[k].mcp_server.name`.
- Name-to-MCP-meta precedent: `transformers.py:282 _extract_mcp_meta` builds `MCPMeta(mcp_name)` from yaml data for schema errors (a different producer than resources).

Purpose C: tell the user where a disabled/unavailable server is on restore.
- `access_control.py:347 restore_mcp_servers(servers, addresses, strict_lookup)` returns `(new_servers, DisabledMcpServer[])` with optional `address` (string, from `NodeAddress.render()`); model in `rest_api/models/mcp_restore.py:22` (`DisabledMcpServer`, `DisabledMcpResponse` :31). `service/mcp/workflow_yaml_editor.py:180 _parse_nodes` parses text via a scratch `WorkflowConfig(...).parse_execution_config()` and returns `collect_workflow_mcp_nodes` output (raises `WorkflowYamlEditError` on parse failure). The task's "message_with_disabled" is not found by name in `src` (see grep below); `DisabledMcpResponse` is the nearest.

Purpose D: assistant save refuses unavailable catalogue link.
- `access_control.py:301 validate_on_save` (restricted check, duplicates, `check_catalog` over links) and `:389 sanitize_for_save`. Callers: `routers/assistant/management.py:318` (create) and `:453` (update), `routers/assistant/execution.py:97`, `routers/assistant/_sub_assistants.py:320` (validate_on_save), `service/skill_service.py:577,729`, `external/deployment_scripts/preconfigured_assistants.py:178,248`. `check_catalog` is shared by assistant, skill, preconfigured-assistant and workflow paths, so one message change reaches all of them.

Other touched code: `service/mcp/workflow_yaml_editor.py` (only `_parse_nodes` named); `workflows/config_resources_validation.py:42` holds an older duplicate `WorkflowConfigResourcesValidationError` (own `to_dict`, only itself as caller; `workflows/workflow.py:109` imports from `validation.resources`).

### Decisions Already in the Code
- One generic message for missing/inactive/not_public; exact reason only in the log (`access_control.py:273` comment: users cannot probe which entries exist). Reason surfaced separately on restore (`DisabledMcpServer.reason`).
- Duplicates are checked per node; same catalogue entry in several nodes is allowed (`validate_workflow_mcp` docstring).
- Early MCP check runs outside the generic try on create so the governance message is not wrapped (routers/workflow.py:557-558); the check runs on both raw request fields and parsed yaml (:551-560) because parsing overwrites assistants/tools.
- Resource errors are one per occurrence per state (tuples repeated per state id); tool/assistant-level errors have no state_id.
- Lines are reported against `_source_yaml_config` ("the text the client sent", resources.py:769).
- Direction mismatch: line lookup is stored by item `id` (`find_line_for_*_field(ref, path)`), while `NodeAddress` is positional (list index). Mapping address -> assistant/tool id -> states requires the parsed config; the yaml index and parsed index can differ if the parser reorders or drops entries (not verified).

### Task Statements Checked Against the Code
- "early plain-text ValidationException from validate_workflow_mcp" — holds (access_control.py:277; create re-raises it as-is, routers/workflow.py:557).
- "Works on create, update, POST /validate, generator" — holds for call sites: create routers/workflow.py:560, update/validate via workflow_service.py:262 (validate_for_update receives error_format), generator workflow_generator_service.py:118 (no error_format passed to validate_workflow; text only).
- "config_line from _source_yaml_config for block and flow YAML" — holds for the source: resources.py:770, and `yaml.compose` marks cover both styles (line_lookup.py:67); no existing finder method for mcp_servers keys.
- "Disabled entries and custom copies not reported (same as is_link)" — holds: is_link access_control.py:100; `check_catalog` is fed only links.
- "error_format=text unchanged" — keeps `ValidationException` path in place; consumers of the text: `WorkflowExecutor._raise_validation_error` string branch, create's 400 wrapper, tests in tests/unit/service/mcp/test_access_control.py (message asserts).
- "workflow text message unchanged / assistant save adds a hint" — keeps `_validate_catalog_entries` message (access_control.py:277) in place; consumers: assistant create/update, skill, sub-assistants, preconfigured (listed above).
- "Optional: message_with_disabled" — unverified: no symbol of that name in `src`; nearest `DisabledMcpResponse` (rest_api/models/mcp_restore.py:31). Settle by locating the ticket's definition.
- "restore from history through POST /validate" — holds that POST /validate runs `validate_for_update`; the dedicated restore-from-version code path (`restore_mcp_servers` callers, test_workflow_version_service.py) was not traced.

### Consumers of Changed Contracts
- `validate_workflow_mcp` / `check_catalog` / `_validate_catalog_entries` exception type and text: routers/workflow.py:560; workflow_service.py:262; workflow_generator_service.py:118; assistant/skill/preconfigured callers via `validate_on_save`/`sanitize_for_save`; tests tests/unit/service/mcp/test_access_control.py (83 tests, 17 mention these names), tests/codemie/service/test_workflow_generator_service.py, test_workflow_version_service.py, test_contract_baseline.py, test_idempotent_write.py.
- `WorkflowConfigResourcesValidationError.__init__` positional signature: called at resources.py:812 and later, and `config_resources_validation.py` duplicate; tests tests/codemie/workflows/test_config_resources_validation.py; `to_dict` consumed by workflow.py:283-290.
- `YamlLineFinderBase` abstract methods: implemented by `YamlLineFinder` and `NullYamlLineFinder`; 16 callers incl. schema.py, transformers.py, validation/__init__.py; tests tests/codemie/workflows/test_config_yaml_validation.py.
- `NodeAddress` / `collect_workflow_mcp_nodes`: `workflow_yaml_editor._parse_nodes`, `validate_workflow_mcp`, restore addresses.
- `WorkflowValidationErrorDetail.meta` union (ToolMeta | MCPMeta): serialised by `model_dump(exclude_none=True)`; OpenAPI baseline checked by test_contract_baseline.py.

### Architecture and Layers Affected
- Service layer (service/mcp/access_control.py, workflow_service.py, workflow_generator_service.py, workflow_yaml_editor.py), workflow validation layer (workflows/validation/resources.py, line_lookup.py, models.py), REST routers (routers/workflow.py, routers/assistant/*), workflow executor (workflows/workflow.py).

### Integration Points
- MCPConfig catalogue read (`MCPConfig.get_by_ids`), `WorkflowExecutor.validate_workflow`, `WorkflowConfig.parse_execution_config`, customer_config flag `mcpCustomServersDisabled`.

### Patterns and Conventions
- Resource problems as NamedTuple/tuple lists on the error class with a `_build_*_errors` method each (sibling `ToolAccessProblem`).
- Null-object line finder; `model_dump(exclude_none=True)` for details.
- Layering guides: `.ai-run/guides/architecture/layered-architecture.md`, `error-handling.md`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/integration/mcp-integration.md` covers MCP config/timeouts/instructions only; nothing on catalogue validation messages. Prior task analyses: `docs/superpowers/tasks/2026-10-09-epmcdme-15775-mcp-error-messages/`, `docs/superpowers/tasks/2026-11-03-mcp-link-predicate-restore/` (they cover the current message).

### Architectural Decisions
- Generic message vs logged reason (access_control.py:273).

### Derived Conventions
- Errors for json carry `error_type=RESOURCE_VALIDATION`; messages short, `details` explains.

---

## 4. Testing Landscape

### Existing Coverage
- tests/unit/service/mcp/test_access_control.py (83 tests: check_catalog, validate_on_save, restore, workflow nodes).
- tests/codemie/workflows/test_config_resources_validation.py (resource error `to_dict`, incl. line follow of source yaml, tool_access line test).
- tests/codemie/workflows/test_config_yaml_validation.py (YamlLineFinder), test_workflow_missing_integration_user_slots.py.
- tests/codemie/service/test_workflow_generator_service.py, test_workflow_version_service.py, tests/codemie/rest_api/routers/test_contract_baseline.py, test_idempotent_write.py.

### Testing Framework and Patterns
- pytest with `@patch` mocks (e.g. `codemie.workflows.validation.resources.MCPToolkitService...`). Project rule: run tests in docker/WSL with `--skip-enterprise`.

### Coverage Gaps
- No test of an MCP link reported through the resource-validation json path; no finder lookup for `mcp_servers` keys; `workflows/config_resources_validation.py` (duplicate class) has no tests.

---

## 5. Configuration and Environment

### Environment Variables
- None found specific to this area.

### Configuration Files
- customer_config component flag `mcpCustomServersDisabled` (restricted mode).

### Feature Flags and Deployment Concerns
- OpenAPI baseline (test_contract_baseline.py) is regenerated when response models change (see recent commit b70aa295c9).

---

## 6. Risk Indicators

- Existing mechanism kept: text-format and assistant/skill paths keep `_validate_catalog_entries` (`access_control.py:261`) in place; see Task Statements.
- `check_catalog` receives servers without addresses (access_control.py:296); `validate_on_save` and `validate_workflow_mcp` share it with 6+ callers.
- `validate_workflow_mcp` runs before `WorkflowExecutor.validate_workflow` on create, with two candidates and outside the generic try; generator call at workflow_generator_service.py:118 does not pass error_format.
- NodeAddress is positional while YamlLineFinder is id-based; no mcp_servers lookup exists; yaml vs parsed index agreement unverified.
- Two `WorkflowConfigResourcesValidationError` classes exist (validation/resources.py:65 and config_resources_validation.py:42).
- Constructor of the error class is positional with 11 args; a new argument touches every raise site.
- `message_with_disabled` not found in code; its scope is unclear.
- Speculative: the resource error is raised only if some problem set is non-empty (resources.py:790-796), so an MCP-only problem would need to be included in that condition.
- Speculative: state_id for an MCP in an assistant/tool node depends on `_find_states_referencing_*` (one issue per state) vs the task's "one per occurrence".

---

## 7. Summary for Complexity Assessment

The change spans the MCP access-control service, the workflow resource validation error class, the line finder (new lookup for `mcp_servers` entries), the workflow routers/service/generator call sites, and the assistant/skill save message path. Roughly 8-10 production files, no new infrastructure or data model; the json error shape (`WorkflowValidationErrorDetail` with `MCPMeta`) and a sibling pattern (`ToolAccessProblem`) already exist.

Novelty is moderate: positional addresses must be joined with id-based line lookup and states; both block and flow YAML are already handled by `yaml.compose` keys. The shared `check_catalog` message serves assistants, skills and preconfigured assistants, so the text path must stay unchanged for workflows while assistants get a hint.

Test posture is good for access control (83 tests) and resource validation, with no coverage of the MCP-through-resource-json path. Main risks are the early-raise ordering on create (two candidates), the generator not passing error_format, the duplicated error class and an undefined `message_with_disabled`.

---

## 8. External References

None named by the task.
