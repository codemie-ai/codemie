# EPMCDME-17255 Unavailable MCP location Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** Report each unavailable catalogue MCP link as a `resource_validation` issue (state, line, path, meta) for json workflow saves, and add where-to-look hints for assistants.

**Architecture:** A non-raising function in `access_control.py` returns unavailable links with `NodeAddress`. Callers compute it once per request (outside the generic try), pass it to `WorkflowExecutor.validate_workflow`, which forwards it to `validate_workflow_config_resources_availability`; the error class renders it. Text format keeps the early raise.

**Tech Stack:** Python, FastAPI, pytest (run in WSL/docker with `--skip-enterprise`).

**Spec:** `docs/superpowers/tasks/2026-11-16-epmcdme-17255-unavailable-mcp-info/spec.md`

Commit per task using the repository's existing convention.

## Global Constraints
- Message: "MCP server 'X' is not available. Remove it, choose another server, or set `enabled: false`." Identical for missing/inactive/not_public; reason only in the log.
- Link = `is_link` rule (`access_control.py:100`); disabled and `use_custom_config` entries never reported.
- Text-format workflow message, generator (`workflow_generator_service.py:118`), restricted-mode and duplicate checks unchanged (early plain-text).
- Existing `WorkflowConfigResourcesValidationError` positional args and `workflows/config_resources_validation.py` untouched; new input is optional keyword-only.

## Review Focus
- Create with the same bad entry on raw and parsed candidates: reported once (Task 5).
- Catalogue read failure on create/update: original error, not a config error (Task 5).
- Aliased/merged YAML entry: line of the anchor; id mismatch at position: node-line fallback (Task 3).
- Node used by no state: issue without `state_id` (Task 4).
- `address` is None in rollback message: name only (Task 6).

### Task 1: Non-raising unavailable-link finder
**Files:** Modify `src/codemie/service/mcp/access_control.py` (`NodeAddress` :76, `unavailable_reason` :181, `_build_catalog_map` :208, `_validate_catalog_entries` :261, `check_catalog` :296, `collect_workflow_mcp_nodes` :396); Test `tests/unit/service/mcp/test_access_control.py`.

**Interfaces:**
- Produces: `NodeAddress.node_id: str | None = None` (set by `collect_workflow_mcp_nodes`); `UnavailableLink(NamedTuple: address: NodeAddress | None, server: MCPServerDetails)`; `MCPAccessControlService.find_unavailable_links(nodes: Iterable[tuple[NodeAddress, MCPServerDetails]], catalog_map: dict | None = None) -> list[UnavailableLink]`; `build_catalog_map(servers)` public wrapper over `_build_catalog_map`; constants `UNAVAILABLE_WORKFLOW_MCP_MESSAGE` (format with `{name}`) beside `_REASON_TEXT`.

- [ ] **Step 1:** Failing tests: finder returns links with addresses for missing, inactive, not_public; skips disabled and custom-copy entries; same server in two nodes gives two results; `check_catalog` text output is byte-identical to before.
- [ ] **Step 2:** Run `pytest tests/unit/service/mcp/test_access_control.py -k "unavailable or catalog" --skip-enterprise`; expect FAIL.
- [ ] **Step 3:** Implement the finder as the only loop and the only place that logs the reason (reuse `unavailable_reason`, `is_link`); rewrite `_validate_catalog_entries` to format from it. Add `node_id` (assistant/tool `id`) in `collect_workflow_mcp_nodes`.
- [ ] **Step 4:** Rerun the whole file; expect PASS.

Test-first: yes — finder returns `UnavailableLink` with address for an inactive link, none for a disabled entry.

### Task 2: Assistant-save hint (opt-in)
**Files:** Modify `access_control.py` (`validate_on_save` :301, `sanitize_for_save` :389, `check_catalog`); `routers/assistant/management.py:318,453`; `routers/assistant/_sub_assistants.py:320`; Test `test_access_control.py` and the existing assistant router tests asserting the old text.

**Interfaces:** Produces `include_location_hint: bool = False` on `check_catalog`, `validate_on_save`, `sanitize_for_save`; hint text: "Open the assistant's MCP servers section and remove the server or switch it off." appended to the refusal.

- [ ] **Step 1:** Failing tests: with `include_location_hint=True` the message contains the hint; default and workflow text path do not; skill (`skill_service.py:577,729`) and preconfigured callers unchanged.
- [ ] **Step 2:** Run the tests; expect FAIL.
- [ ] **Step 3:** Add the parameter and pass `True` only from the three assistant route sites. Update old-message assertions in assistant router tests.
- [ ] **Step 4:** Run `pytest tests/unit/service/mcp tests/codemie/rest_api/routers -k "assistant or mcp" --skip-enterprise`; expect PASS.

Test-first: yes — assistant create with an inactive link returns the message plus the hint.

### Task 3: MCP line lookup
**Files:** Modify `src/codemie/workflows/validation/line_lookup.py` (`YamlLineFinderBase` :123, `YamlLineFinder`, `NullYamlLineFinder` :282; keys from `extract_line_numbers` :61); Test `tests/codemie/workflows/test_config_yaml_validation.py`.

**Interfaces:** Produces `find_line_for_mcp_server(kind: str, index: int, server_index: int | None, node_id: str | None) -> int | None` on base (abstract), `YamlLineFinder`, `NullYamlLineFinder` (returns None). Reads `assistants[i].mcp_servers[j]` / `tools[k].mcp_server`; if `node_id` is set and the YAML item at that position has a different id or the key is absent, fall back to the node's line via the existing id lookup, then None.

- [ ] **Step 1:** Failing tests (spec AC 14): several assistants and tools, empty and missing `mcp_servers`, tools without `mcp_server`, flow style, anchors/merges (anchor-definition line); each `NodeAddress` from `collect_workflow_mcp_nodes` over a config parsed with `parse_execution_config` resolves to the matching entry line in the submitted YAML; a deliberately mismatched id gives the node line, not that position's line; a `model` rewrite of `yaml_config` still resolves against `_source_yaml_config`.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement per the Interfaces text.
- [ ] **Step 4:** Run `pytest tests/codemie/workflows/test_config_yaml_validation.py --skip-enterprise`; expect PASS.

Test-first: yes — address-to-line correspondence across block and flow YAML.

### Task 4: Resource error renders MCP problems
**Files:** Modify `src/codemie/workflows/validation/resources.py` (class :65, `to_dict` :156, siblings `_build_invalid_tool_access_errors` :278, `validate_workflow_config_resources_availability` :749, line source :770, raise condition :790-796); Test `tests/codemie/workflows/test_config_resources_validation.py`.

**Interfaces:**
- Consumes: `UnavailableLink`, `find_line_for_mcp_server`.
- Produces: `*, unavailable_mcp: list[UnavailableLink] | None = None` keyword-only on the error class and on `validate_workflow_config_resources_availability`. Builder `_build_unavailable_mcp_errors` yields one `WorkflowValidationErrorDetail` per link: message from `UNAVAILABLE_WORKFLOW_MCP_MESSAGE`, `path` = `name` (assistant) or `mcp_server.name` (tool), `config_line` from the finder (None if unresolved), `state_id` = first state in YAML using the node (none if unused), `meta=MCPMeta(mcp_name)` for assistant nodes only. A single helper builds the text `messages` entry and both raise sites use it.

- [ ] **Step 1:** Failing tests: only MCP problems still raise; one issue per occurrence; two nodes give two issues; shared node gives the first state; unused node has no `state_id`; assistant has `meta.mcp_name`, tool has none; line from `_source_yaml_config`; combined with another resource issue in one error.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement; add `unavailable_mcp` to the raise condition.
- [ ] **Step 4:** Run the file; expect PASS.

Test-first: yes — MCP-only config raises a `resource_validation` error with `config_line`.

### Task 5: Wire callers (create, update, validate)
**Files:** Modify `src/codemie/workflows/workflow.py:227` (`validate_workflow` gets `unavailable_mcp=None`, forwarded; catch block :283 unchanged); `routers/workflow.py:596-620` (create, two candidates); `service/workflow_service.py:251-262` (`validate_for_update`); Test `tests/codemie/rest_api/routers/` workflow tests, `tests/codemie/service/test_workflow_service*.py`, `test_workflow_generator_service.py` (unchanged behavior).

**Interfaces:** Consumes Task 1 and 4. For `error_format=json`: caller keeps the restricted and duplicate checks early, builds one catalogue map (outside the generic try), computes links per candidate, merges deduped by (kind, node_id or index, server_index), and passes the list to `validate_workflow`. For text: the early `validate_workflow_mcp` call is as today. Generator untouched.

- [ ] **Step 1:** Failing tests: create, update and `POST /validate` with json and a link-only problem return a `resource_validation` error and persist nothing; entry on both candidates reported once; catalogue read failure keeps its current error; text format keeps the old plain message; restricted/duplicate still early text.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement. If `test_contract_baseline.py` fails, regenerate the OpenAPI baseline.
- [ ] **Step 4:** Run `pytest tests/codemie/rest_api tests/codemie/service tests/unit/service/mcp tests/codemie/workflows --skip-enterprise`; expect PASS.

Test-first: yes — create with json and an unavailable link returns the issue with `state_id` and `config_line`.

### Task 6: Rollback message names location
**Files:** Modify `src/codemie/rest_api/models/mcp_restore.py:22-37` (`message_with_disabled`); Test next to its existing tests.

- [ ] **Step 1:** Failing test: a disabled server with `address` reads "name (address)"; without `address` the name only (current shape).
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement; the shared assistant-version restore route gets the same wording, so update its asserts.
- [ ] **Step 4:** Run; expect PASS.

Test-first: yes — message contains `assistants[0].mcp_servers[1]` for a disabled server with that address.
