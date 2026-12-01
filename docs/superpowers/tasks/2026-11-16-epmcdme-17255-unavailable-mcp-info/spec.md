# EPMCDME-17255 - Tell the user where an unavailable MCP server is

Requirements: `ticket.md`. Research: `technical-analysis.md`. Size L.

## Problem

An unavailable catalogue MCP link (missing, inactive, not public) is refused with one plain-text `ValidationException` from `MCPAccessControlService.validate_workflow_mcp` (`service/mcp/access_control.py:413`). It runs before `WorkflowExecutor.validate_workflow` builds `resource_validation` issues, so the Issues panel gets no node and no line. Assistant save gives the same text with no hint. The product decision is to keep this a refusal the user fixes by hand; nothing is removed or disabled automatically.

## Behavior

### Workflows, `error_format=json` (create, update, `POST /validate`)
- Each unavailable link becomes one `resource_validation` issue inside the same error that carries the other resource issues of the request, not an early error. A link is an enabled entry with `mcp_config_id` and without `use_custom_config` (the `is_link` rule, `access_control.py:100`); disabled entries and custom copies are never reported.
- Message: "MCP server 'X' is not available. Remove it, choose another server, or set `enabled: false`." The reason (missing / inactive / not_public) stays in the log only; the message is identical for all three.
- One issue per occurrence, as the ticket says (ticket AC 1.1): an MCP entry gives one issue, so the same server in two nodes gives two issues. A node used by several states still gives one issue per entry, with `state_id` of the first state in the YAML that uses it; a node no state uses gives an issue without `state_id`.
- `path`: `name` for an assistant-node entry, `mcp_server.name` for a tool node. `config_line`: the line of that MCP entry in the YAML the client sent (`_source_yaml_config`), for block and flow style; when the entry line is unresolvable, fall back to the node's line, then none.
- Assistant-node issues carry `MCPMeta(mcp_name=<server name>)`. Assistant-node and tool-node issues both carry `MCPMeta(mcp_name=<server name>)` (tool nodes added after the UI follow-up EPMCDME-16492: the UI marks the MCP card by `meta.mcp_name`). Only a link with no known node address carries no meta.
- The restricted-mode and per-node duplicate checks keep their early plain-text behavior (they still raise before resource validation, also for json); only the catalogue part moves.

### How the refusal reaches resource validation (json)
- The catalogue read and the unavailable-link computation happen once per request, in the caller (create router, `validate_for_update`), outside the generic `try` that wraps config errors, so a catalogue outage keeps its current error and is never reported as a config error.
- The caller passes the resulting problem list to `WorkflowExecutor.validate_workflow` as an optional input, which forwards it to `validate_workflow_config_resources_availability`. That function includes the list in its raise condition, so a request with only MCP problems is refused, never saved.
- Create has two candidates (raw request fields and the parsed-from-YAML copy). Problems are computed from both over one catalogue map and merged, deduped by (node kind, node id, entry index); an entry found only on the raw candidate has no line.
- With `error_format=text` the early `validate_workflow_mcp` call stays as is.

### Workflows, `error_format=text` and the generator
- Unchanged: the early plain-text catalogue error with the current wording. The generator persist path (`workflow_generator_service.py:118`) validates in text format and keeps refusing unavailable links with that text. This is how the ticket's AC 1.4 reads: the check covers the generator, and text format stays as today.

### Assistant save
- The catalogue refusal on assistant create/update and the sub-assistant `validate_on_save` path adds a hint: open the assistant's MCP servers section and remove or switch off the server. The hint is opt-in per call (a parameter, default off) and passed only by those assistant routes. Skill and preconfigured-assistant callers, and the workflow text path, keep today's wording.

### Rollback message (optional item)
- `message_with_disabled` (`rest_api/models/mcp_restore.py:37`) also names the location (the `address` field of each disabled server) next to its name; a server with no `address` is named without a location. No API field change. The helper is shared with the assistant-version restore route, which gets the same wording.

## Verified: parsed order versus YAML order
Checked in code, not assumed:
- `NodeAddress` indexes come from `collect_workflow_mcp_nodes` (`access_control.py:396`), which enumerates `workflow.assistants`, each `assistant.mcp_servers`, and `workflow.tools` by list position.
- Those lists are built by `WorkflowConfig.parse_execution_config` (`workflow_config.py:240`) with plain list comprehensions over `yaml.safe_load` output. They are 1:1 and in order: nothing is sorted, deduplicated, defaulted into a new entry, or dropped (an invalid entry raises instead). A missing or empty `mcp_servers` stays an empty list, and every tool keeps its index whether or not it has `mcp_server`. `workflow_yaml_editor._parse_nodes` already relies on the same mapping, and `_locate` maps `assistants[i].mcp_servers[j]` / `tools[k].mcp_server` back to `yaml.compose` nodes by position.
- Create, update and `POST /validate` parse the config from the submitted `yaml_config` (`routers/workflow.py:608, 689, 738, 844`). `_rewrite_yaml_config_from_objects` only patches `model` ids in the same structure and sets `_source_yaml_config` to the text first, so index order is the same in the source text and in the parsed config; only line numbers differ.
- Flow versus block style does not change order; anchors and `<<` merges keep list positions, and an aliased entry resolves to the line of the anchor definition.
- Where the correspondence does not hold: the raw candidate on create (assistants/tools given directly in the request, no YAML), and a source text that is not the one the config was parsed from. Assistant `id` is optional and not guaranteed unique, so it cannot be the primary key.

## Design constraints
- One non-raising function next to `check_catalog` returns unavailable links with their `NodeAddress`, reusing `unavailable_reason`, `_build_catalog_map` and `is_link`. It is the only loop over catalogue entries and the only place that logs the reason; `_validate_catalog_entries` formats its result for text. Message strings are constants beside `_REASON_TEXT`.
- Add an unavailable-MCP problem list to `WorkflowConfigResourcesValidationError` (`workflows/validation/resources.py`) following the `ToolAccessProblem` / `_build_invalid_tool_access_errors` pattern: a builder called from `to_dict()`, a text `messages` entry, and inclusion in the raise condition (:790-796). New constructor input is optional and keyword-only; existing raise sites and the older duplicate class in `workflows/config_resources_validation.py` stay untouched.
- Add an MCP lookup to `YamlLineFinder` and `NullYamlLineFinder` (`line_lookup.py`). Lookup is positional: it reads the existing `extract_line_numbers` keys `assistants[i].mcp_servers[j]` and `tools[k].mcp_server` of the submitted YAML, which is correct per the verified order above. `NodeAddress` gets an optional node id; when the node has an id and the YAML item at that position has a different id (or the key is absent), the lookup does not trust the position and falls back to the node's line via the existing id lookup, then none. A wrong line is never reported. Block and flow style both work through the existing `yaml.compose` keys.
- Routers: create (`routers/workflow.py:596-620`) and `validate_for_update` (`workflow_service.py:262`) skip the early catalogue check for json and pass the problems as above.

## Acceptance criteria
1. json: one issue per unavailable-link occurrence with `error_type=resource_validation`, the specified message, `state_id`, `config_line`, `path`. (ticket AC 1.1, 1.2)
2. Same server in two nodes gives two issues; assistant and tool nodes both covered; block and flow YAML both covered.
3. A node shared by several states gives one issue for the entry, with the first using state; a node used by no state gives an issue without `state_id`.
4. Disabled entries and custom copies produce no issue.
5. `meta.mcp_name` is set on assistant-node issues.
6. Create, update and `POST /validate` each refuse a workflow whose only problem is an unavailable link (nothing is saved on create/update), and report it together with other resource issues of the same request. Restricted-mode and duplicate violations still raise early as text.
7. On create, an entry present on both candidates is reported once.
8. A catalogue read failure on create/update keeps its current error and is not reported as a config error.
9. `config_line` refers to the submitted YAML.
10. text format and the generator behave and read as today.
11. missing, inactive and not_public yield one identical message.
12. Assistant create/update and sub-assistant refusal contain the where-to-look hint; skill and preconfigured callers do not; existing tests asserting the old assistant message are updated.
13. `message_with_disabled` names each disabled server's location, and is unchanged in shape when `address` is absent.
14. A test proves the parsed-to-YAML correspondence: for a workflow with several assistants and tools, empty and missing `mcp_servers`, tools without `mcp_server`, flow style and anchors/merges, each `NodeAddress` from `collect_workflow_mcp_nodes` resolves to the line of the matching entry in the submitted YAML; a deliberately mismatched id at a position yields the node-line fallback, not that position's line; a `model` id rewrite of `yaml_config` still resolves lines against `_source_yaml_config`.
15. OpenAPI baseline regenerated if a model changes; lint and tests pass.

## Non-goals
- Removing or disabling anything automatically on save, validate or restore.
- Changing the workflow text-format catalogue message.
- UI changes (EPMCDME-16492).
- Revealing the exact unavailability reason to the user.
- Changing restricted-mode or duplicate-check behavior.
- Tracing or changing the restore-from-version service path beyond `POST /validate`.

## Decisions
- Generator keeps the text-format early refusal over adding json issues, because its validation call passes no `error_format` and the ticket keeps text as today (AC 1.4).
- One issue per MCP entry occurrence over one per (entry, using state), following the ticket's "one per occurrence"; `state_id` is the first using state.
- Problems are computed once per request by the caller and passed into resource validation over the validator reading the catalogue itself, so the read stays outside the generic `try`.
- Create merges problems from both candidates, deduped by (kind, node id, entry index), over validating only the parsed copy.
- Line lookup by position in the submitted YAML, guarded by an id check with fallback to the node line, over id-first lookup (assistant ids are optional and not unique) and over trusting the position with no check.
- Tool-node issues carry the same `MCPMeta(mcp_name)` as assistant-node issues, over no meta (the earlier decision, reversed on the UI follow-up) and over a tool-flavored meta.
- A tool node whose catalogue MCP is already reported unavailable is not probed for its tools during resource validation (matched by tool id, or by position when it has none), over probing it: an inactive entry still resolves its config at runtime, so the probe tried to connect and a load error (`MCPToolLoadException`) escaped as a plain-text 400 instead of the structured issue. Found on the UI follow-up (inactive entry on a tool node). A missing entry no longer also yields a "tool not found" issue for that node.
- Assistant hint is an opt-in parameter used only by assistant routes over giving it to every `validate_on_save` caller.
- The single non-raising function is the only loop and reason log, and the text path formats from it, over keeping two loops.
- The optional `message_with_disabled` location is included over deferring it; a missing `address` omits the location.
- Optional keyword-only constructor input on the error class over a positional signature change.

## Open risks
- Restore-from-version path beyond `POST /validate` and whether skills show an MCP section were not verified.
- A node used by several states reports one issue; if the UI needs one per state, that is a follow-up.
