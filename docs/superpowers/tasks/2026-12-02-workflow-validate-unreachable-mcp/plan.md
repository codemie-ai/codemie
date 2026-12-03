# EPMCDME-18260 Unreachable tool-node MCP as structured issue — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:subagent-driven-development or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** With `error_format=json`, an unreachable active public catalogue MCP server on a TOOL node yields a `resource_validation` issue instead of a string 400.

**Architecture:** Catch `MCPToolLoadException` (category != `AUTH_REQUIRED`) in `_validate_tools_avaiability`, record an `UnavailableLink` in a new out-list, and render it through a builder shared with `unavailable_mcp`, using a new "could not be reached" message.

**Tech Stack:** Python, pytest.

**Spec:** `docs/superpowers/tasks/2026-12-02-workflow-validate-unreachable-mcp/spec.md`

Commit per task using the repository's existing convention. Do not stage `.codemie/codemie-cli.config.json`.

## Global Constraints

- Not edited: `_wrap_validation_errors`, `_is_tool_available`, `toolkit_service.py`, `models.py`, the generator, tester, runtime, `workflows/config_resources_validation.py`.
- JSON opt-in is `unavailable_mcp is not None`; with `None` the exception propagates as today. No signature change on `WorkflowExecutor.validate_workflow*`.
- The message says the server "could not be reached", advises "try again or check its address", and never says remove or disable.
- Tests run in WSL or docker, never native Windows. Use the `pgmcdme` container, set `TEST_LOCAL_PG_URL` and `MM_TEST_PG_URL`, leave `CLI_ANALYTICS_PG_URL` empty, and stop the dev Postgres on :5432. Do not pass `--skip-enterprise`. On WSL deselect the 3 `test_filesystem_policy` thread-guard tests.

## Review Focus

- Empty request server name: `meta.mcp_name` is the catalogue name, never empty (Task 2).
- Catalogue read fails or the name is empty: fall back to the request name, then the `_clean_name` placeholder (Task 2).
- Two tool nodes on one dead server: one issue per node (Task 2).
- An assistant-node load failure still propagates (Task 1).
- An `AUTH_REQUIRED` `MCPToolLoadException` and `MCPAuthenticationRequiredException` still propagate (Task 1).

### Task 1: Record unreachable tool-node servers during the probe

**Files:**
- Modify: `src/codemie/workflows/validation/resources.py:771-791` (`_validate_tools_avaiability`) and its call site in `validate_workflow_config_resources_availability` (:834-941)
- Test: `tests/codemie/workflows/test_config_resources_validation.py`

**Interfaces:**
- Produces: `_validate_tools_avaiability(..., unavailable_mcp=None, unreachable_mcp: list[UnavailableLink] | None = None)`. The return type is unchanged. A helper that resolves the server name is added in Task 2.

Test-first: yes — with `get_mcp_server_tools` patched to raise `MCPToolLoadException` and `unavailable_mcp=[]`, the tool is not in the "does not exist" list and `unreachable_mcp` holds one link of kind `tool` with the position and id. Today the exception propagates.

- [ ] Write tests with `MCPToolLoadException` patched on `MCPToolkitService.get_mcp_server_tools`:
  - Each of the categories `CONNECTION_CLOSED`, `TIMEOUT`, `STARTUP_FAILURE` and `UNKNOWN` gives one link.
  - `unavailable_mcp=None` re-raises.
  - Category `AUTH_REQUIRED` re-raises.
  - `MCPAuthenticationRequiredException` propagates.
  - A reachable server with the tool passes (AC6).
  - Assistant tool names are unchanged (AC9).
  - A pin test: the text path of `save_validation._gate_mcp_servers` passes `None` and the json path passes a list.
- [ ] Run the tests and confirm they fail.
- [ ] In `_validate_tools_avaiability`, wrap the `_is_tool_available` call for tools that have `mcp_server` in `try/except MCPToolLoadException`. Re-raise when `unavailable_mcp is None` or `exc.category == AUTH_REQUIRED`. Otherwise append `UnavailableLink(NodeAddress(kind="tool", index=position, node_id=tool.id), <server copy>)` to `unreachable_mcp` and `continue`. Pass `unreachable_mcp` through at the call site.
- [ ] Run the tests and confirm they pass.

### Task 2: Catalogue name and the structured issue

**Files:**
- Modify: `src/codemie/workflows/validation/resources.py` (`WorkflowConfigResourcesValidationError` ctor :79-103, `_build_unavailable_mcp_errors` :324-346, `_mcp_messages_entry` :147, `validate_workflow_config_resources_availability`)
- Modify: `src/codemie/service/mcp/access_control.py:99` (add the message constant beside `UNAVAILABLE_WORKFLOW_MCP_MESSAGE`)
- Test: `tests/codemie/workflows/test_config_resources_validation.py`

**Interfaces:**
- Consumes: Task 1's `unreachable_mcp` list.
- Produces: `UNREACHABLE_WORKFLOW_MCP_MESSAGE` (contains `{name}`), and a `WorkflowConfigResourcesValidationError(..., unreachable_mcp: list[UnavailableLink] | None = None)` keyword.

Test-first: yes — a validation run with an unreachable tool server raises `WorkflowConfigResourcesValidationError`. Its `to_dict()` has an issue with `state_id`, `config_line`, `path == "mcp_server.name"`, and `meta.mcp_name` equal to the catalogue name.

- [ ] Write the failing tests:
  - The structured issue and its fields (AC1, AC2).
  - The message contains "could not be reached" and not "Remove" or "disabled" (AC2a).
  - The issue comes back together with another resource issue in one error (AC5).
  - Two tool nodes give two issues.
  - An empty request name still gives the catalogue name.
  - A raising `build_catalog_map` falls back to the request name.
  - An empty name falls back to the `_clean_name` placeholder.
  - `unreachable_mcp` is empty on the `None` path (AC7).
  - The inactive-entry issue is unchanged (AC4).
- [ ] Run the tests and confirm they fail.
- [ ] Add the constant. The text names the server, says it could not be reached, and says to try again or check its address.
- [ ] Refactor `_build_unavailable_mcp_errors` into one builder `_build_mcp_link_errors(links, message)` that both lists use. Add `unreachable_mcp` to the ctor and to `_mcp_messages_entry` for the text rendering. Render the existing `unavailable_mcp` output byte-identical.
- [ ] In Task 1's catch, resolve the name through `build_catalog_map([server])[mcp_config_id].name`. Do the read only on failure. Fall back to `server.name`, then leave it to `_clean_name`. A failed read never replaces the issue. Copy the server with the resolved name.
- [ ] In `validate_workflow_config_resources_availability`, raise the error when `unreachable_mcp` is non-empty. Include it in the existing "any issue" condition (:892) and pass it to the constructor at the raise sites (:918, :940).
- [ ] Run the tests and confirm they pass.

### Task 3: Router-level coverage for validate, create and update

**Files:**
- Test: `tests/codemie/rest_api/routers/test_workflow_model_selectability.py`, or a neighbouring router test module that already exercises validate.

Test-first: yes — a router test with json format and a patched probe failure expects a 400 whose `details` is a dict with an `error_type` of `resource_validation`, not a string. Without Tasks 1 and 2 it is a string.

- [ ] Write the failing tests for validate (restore from history), create and update (AC3). Add one test with `error_format=string` that expects the same plain-string 400 as today (AC7).
- [ ] Run them. They should pass once Tasks 1 and 2 are done. If a test fails, fix the cause in `resources.py` or `save_validation.py`. Do not change `_wrap_validation_errors`.
