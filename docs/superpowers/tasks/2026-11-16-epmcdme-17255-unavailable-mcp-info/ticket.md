# EPMCDME-17255 — Subtask F: [MCP] Tell the user where an unavailable MCP server is: resource_validation issues for workflows, hint on assistant save

## Description

Follow-up to the `disabled_mcp_servers` thread in MR !4721 (EPMCDME-16489), requested by Yana Asadchaya (MR note 2536689). Today, when an MCP server is unavailable, the user gets a plain-text error that names the server but not where it is. Tell the user where to look.

**Product decision:** keep it a warning. Nothing is removed or disabled automatically on these paths; the user fixes it.

**Current behaviour:**
- Workflow Save and "Restore from history" (the UI puts the old YAML into the editor and calls the workflow validate endpoint, `POST /v1/workflows/<workflow id>/validate`, with `error_format=json`): the MCP error comes back as plain text, "MCP server not available in the catalogue: 'Jira MCP'. Choose another MCP server or ask your administrator." The Issues panel cannot point to a node or a line.
- Assistant Save: the same text, with no hint where to look.
- Cause: `MCPAccessControlService.validate_workflow_mcp` raises a `ValidationException` before `WorkflowExecutor.validate_workflow` builds the `resource_validation` issues, so MCP never reaches that builder.

**Delivery:** one release with EPMCDME-16490, EPMCDME-16640 and EPMCDME-16492, and one summary MR for the three backend subtasks (this one included). The other backend MRs are closed.

## Steps to Reproduce
1. Create a workflow with a catalogue MCP in an assistant node, then deactivate or delete that MCP (or make it non-public).
2. Open the workflow, change the YAML and Save, or restore an older version from history.
3. Result: one plain-text error with no node and no line.
4. Do the same with an assistant: Save shows the same text with no hint.

## Expected Result
- Workflow validate and save with `error_format=json` return each unavailable MCP server as a `resource_validation` issue (one per occurrence) with `state_id`, `config_line` and `path`; the UI Issues panel shows it and opens the node or the YAML line.
- Assistant save returns a message that says where to look.
- The reason stays generic ("not available").

## Acceptance Criteria

**1. Workflow validate and save (`error_format=json`)**
1. Each unavailable link is one issue with `error_type=resource_validation`. Message: "MCP server 'X' is not available. Remove it, choose another server, or set `enabled: false`." A server used in two nodes gives two issues. Disabled entries and custom copies (`use_custom_config`) are not reported (same link rule as `is_link`).
2. `state_id` is the state that uses the assistant or tool; `config_line` points to the MCP entry in the YAML the client sent (use `_source_yaml_config`, as the other resource checks do), for block and flow style; `path` is `name` for an assistant-node entry and `mcp_server.name` for a tool node.
3. Assistant-node issues carry the existing `MCPMeta` with `mcp_name` set to the server name (JSON key `meta.mcp_name`). The UI uses it to open the node, expand the MCP section and mark the server card.
4. The check works on create, update, `POST /validate` (Restore from history) and the generator. With `error_format=text` the behaviour and text stay as today.
5. The issues are returned together with the other resource issues of the same request, not as a separate early error.

**2. Assistant save**
1. The refusal for an unavailable catalogue MCP adds a hint: open the assistant's MCP servers section and remove or switch off the server. Applies to assistant create and update (and the sub-assistant path that calls `validate_on_save`). The workflow text-format message keeps its current wording (non-goal of !4721 stays).

**3. Generic reason**
1. `missing`, `inactive` and `not_public` give the same message; the exact reason stays in the log only (AC 5 of EPMCDME-16489).

**4. Optional: rollback `message` for SDK callers**
1. `message_with_disabled` also names the location (assistant or tool id, or the address) of each disabled server. No API field change.

**Quality**
1. Tests: one issue per occurrence including the same MCP in two nodes; assistant and tool nodes; block and flow YAML; disabled and custom entries not reported; text format unchanged; the three reasons give one message; line numbers refer to the submitted YAML. Update existing tests that assert the old assistant message. OpenAPI baseline regenerated if a model changes. Lint and tests pass.

## Implementation notes (checked on branch EPMCDME-16640_workflow-mcp-projection-table, 2026-11-13)
- Add a non-raising "find unavailable links with their `NodeAddress`" function next to `check_catalog` in `service/mcp/access_control.py` (reuse `unavailable_reason`, `_build_catalog_map`, `is_link`).
- Add `unavailable_mcp_servers` to `WorkflowConfigResourcesValidationError` (`workflows/validation/resources.py`): a `_build_unavailable_mcp_errors()` called from `to_dict()`, a `messages` entry for the text format, and the raise condition in `validate_workflow_config_resources_availability`.
- Add an MCP method to `YamlLineFinder` / `NullYamlLineFinder` (`workflows/validation/line_lookup.py`). `NodeAddress` has only indexes; map them to lines with the YAML `compose()` marks (see `service/mcp/workflow_yaml_editor.py`, `_parse_nodes`).
- `routers/workflow.py` (create around the `validate_workflow_mcp` call, and the update path) and `workflow_generator_service.py:118` raise the catalogue error early. For `error_format=json` the catalogue part must go through the resource validation instead, keeping the restricted-mode and duplicate checks as they are.
- Assistant hint: a parameter or a separate message in `_validate_catalog_entries`; callers are `validate_on_save` and `sanitize_for_save`.
- UI (checked in codemie-ui): no change is needed for the Issues panel, Save and Restore (JSON format is always used; `resource_validation` and `meta.mcp_name` are already handled). One optional UI fix goes to EPMCDME-16492.

## Out of Scope
- Removing or disabling anything automatically on save, validate or restore.
- Changing the catalogue refusal message for workflow text format.
- UI changes (EPMCDME-16492).
