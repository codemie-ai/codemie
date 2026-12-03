# EPMCDME-18260: unreachable catalogue MCP server on a tool node is a structured resource_validation issue — Spec

Source of requirements: `story.md` (approved). Size M (15/36).

## Problem

With `error_format=json`, a TOOL node linked to an active, public catalogue MCP server that cannot be reached ends in a 400 with one plain string. `_is_tool_available` (`src/codemie/workflows/validation/resources.py:424-450`) probes the server live and catches only `ValueError`. The `MCPToolLoadException` raised at `src/codemie/service/mcp/toolkit_service.py:949-952` is a plain `Exception`, so it reaches `_wrap_validation_errors` (`src/codemie/rest_api/routers/workflow.py:139-160`), which returns `str(e)`. An inactive entry already gets a structured issue, because `_validate_tools_avaiability` (`resources.py:771-791`) skips tools the catalogue already refuses.

## Approach

Handle the failure where the probe happens, in the tool-node validation loop, and feed it into the existing structured MCP issue builder.

1. `_validate_tools_avaiability` catches `MCPToolLoadException` around its `_is_tool_available` call, for tool nodes that have `mcp_server` only. It does not add the tool to the "does not exist" list. It records the tool's address (kind `tool`, position, id) and server as an unreachable link. It takes a new optional out-list parameter for this, so the return type and existing callers stay as they are.
2. The catch applies only when the caller opted in with a json request. `save_validation._gate_mcp_servers` passes `unavailable_mcp` as a list (possibly empty) for json, and `None` for text (`save_validation.py:211-243`). Every other caller passes `None`. So `unavailable_mcp is not None` is the opt-in, and with `None` the exception propagates exactly as today; the docstring says the parameter carries both meanings. `unreachable_mcp` stays empty for text callers. This adds no parameter to `WorkflowExecutor.validate_workflow*` or its 12 callers.
3. The server name comes from the catalogue entry (`MCPConfig.name`), read with `build_catalog_map` (`access_control.py:248`) for that one `mcp_config_id`. The read happens only on failure. The server copy carries that name. If the read fails or the entry has no usable name, fall back to the request name, then to the existing `_clean_name` placeholder, so `meta.mcp_name` is never empty and a failed read never replaces the issue.
4. `WorkflowConfigResourcesValidationError` gets an optional `unreachable_mcp` keyword (same element type as `UnavailableLink`). `_build_unavailable_mcp_errors` is refactored so both lists share one builder (state id via `_first_state_using`, `config_line` via `find_line_for_mcp_server`, `path` `mcp_server.name`, `meta=MCPMeta(mcp_name=...)`). The unreachable list uses a new message constant next to `UNAVAILABLE_WORKFLOW_MCP_MESSAGE`. The text says the server "could not be reached" and "try again or check its address", and never says to remove or disable it. `validate_workflow_config_resources_availability` raises the error when `unreachable_mcp` is non-empty, together with all other categories.
5. Only `MCPToolLoadException` is caught, and only when its `category` (`MCPErrorCategory`, `service/mcp/models.py`) is not `AUTH_REQUIRED`. `CONNECTION_CLOSED`, `TIMEOUT`, `STARTUP_FAILURE` and `UNKNOWN` become the issue. An `AUTH_REQUIRED` exception is re-raised and behaves exactly as today. `MCPAuthenticationRequiredException`, `BrokerAuthRequiredException` and `MCPMissingCredentialsError` (`toolkit_service.py:861-952`) are different types and pass through unchanged.

Files: `workflows/validation/resources.py`, `service/mcp/access_control.py` (message constant only). `_wrap_validation_errors`, `_is_tool_available`, `toolkit_service.py`, `models.py`, the generator, the tester and the runtime are not edited.

## Acceptance criteria

- AC1: One tool node on an active, public catalogue server with an unreachable address, validated with json, gives 400 whose details are a resource-validation error holding an issue for that node, not a string. (story AC1)
- AC2: The issue has the `state_id` of the state using the tool, the `config_line` of the MCP server entry in the YAML the client sent, `path` `mcp_server.name`, and `meta.mcp_name` equal to the catalogue server name, non-empty even when the request gives no name. (story AC2)
- AC1a: Any non-auth load failure (unreachable, timeout, protocol error; every category except `AUTH_REQUIRED`) gives the same issue. (story AC1a)
- AC2a: The message says the server could not be reached and does not advise removing or disabling it. (story AC2a)
- AC3: Create, update and validate (restore from history) with json each return the same issue. (story AC3)
- AC4: An inactive catalogue entry still returns today's "not available" issue, unchanged. (story AC4)
- AC5: Unreachable-server issues and other resource issues come back together in one response. This does not cover an assistant-node load failure, which still propagates as today (AC9) and discards the collected issues. (story AC5)
- AC6: A reachable server with the requested tool still passes validation. (story AC6)
- AC7: The text format gives the same response as today. (story AC7)
- AC8: Authentication-required outcomes are the same as today, including an `MCPToolLoadException` with category `AUTH_REQUIRED`, which is re-raised unchanged. (story AC8)
- AC9: Assistant nodes with an unreachable server behave exactly as today. (story AC9)

## Non-goals

- Unreachable servers on assistant nodes. (story NG1)
- The text error format. (story NG2)
- Authentication-required and discovery outcomes. (story NG3)
- Runtime execution, the MCP tester and the workflow generator. (story NG4)
- The older duplicate `workflows/config_resources_validation.py`. (story NG5)
- UI changes. (story NG6)
- Changing `_wrap_validation_errors`, `MCPToolLoadException` or `get_mcp_server_tools`.
- A probe timeout or caching of probe results.

## Decisions

- D1: tool node only over every place validation connects to a catalogue server — user
- D2: text format stays unchanged over giving it the new message. (story D2)
- D3: the message says the server could not be reached, with no advice to remove it, over reusing the "not available" text. (story D3)
- D4: `meta.mcp_name` is the catalogue server name over the request name, never empty. (story D4)
- D5: any non-authentication load failure becomes the issue over unreachable-only. (story D5)
- An `AUTH_REQUIRED`-category `MCPToolLoadException` keeps today's behaviour over becoming the "could not be reached" issue; the other four categories become the issue. Supersedes the earlier "whatever the category" wording of step 5. — user, answers AR-1
- Catch in `_validate_tools_avaiability` over catching in `_is_tool_available`: the latter returns a bool and cannot carry a name or address, and it is shared with assistant tool names.
- Json opt-in is `unavailable_mcp is not None` over a new parameter through the executor: it adds no signature change across 12 callers.
- A separate `unreachable_mcp` list with its own message over reusing `unavailable_mcp`: the reused list carries the "remove it" text and is also the skip list for probing.
- Unreachable servers are reported once per tool node, per occurrence, as for catalogue-unavailable ones.

## Local reproduction plan

Run in WSL or docker. Protect the dev Postgres first: use the `pgmcdme` pgvector container, set `TEST_LOCAL_PG_URL` and `MM_TEST_PG_URL`, leave `CLI_ANALYTICS_PG_URL` empty, and stop the dev container on :5432.

1. Catalogue entry: create an `MCPConfig` that is active and public, with `url` `http://127.0.0.1:9/mcp` and transport `streamable-http`. Port 9 refuses the connection fast, which gives a `ConnectError`.
2. Workflow: one TOOL node with `mcp_server: {name: "", mcp_config_id: <id>, enabled: true}` and a tool name. Send it to `POST /v1/workflows/validate?error_format=json`, and to create and update, with an assistant state that uses it.
3. Before the fix: 400 with a string detail "Failed to load MCP tools from '' ... ConnectError ... (MCPBridgeError)". After: a `resource_validation` error with `state_id`, `config_line`, `mcp_server.name` and the catalogue name in `meta.mcp_name`.
4. Control cases: set the entry inactive (AC4); send `error_format=string` (AC7); put the server on an assistant node (AC9).
5. Automated: add unit tests to `tests/codemie/workflows/test_config_resources_validation.py`, patching `MCPToolkitService.get_mcp_server_tools` to raise `MCPToolLoadException`. Cover: structured issue and fields (AC1, AC2, AC1a, AC2a), combined with another issue (AC5), `unavailable_mcp=None` still raises (AC7), `MCPAuthenticationRequiredException` still propagates (AC8), an `MCPToolLoadException` with category `AUTH_REQUIRED` still propagates unchanged (AC8), each of `CONNECTION_CLOSED`, `TIMEOUT`, `STARTUP_FAILURE` and `UNKNOWN` becomes the issue (AC1a), assistant tool names unchanged (AC9), reachable passes (AC6), an empty request name (AC2), a failed or empty catalogue-name read falling back to the request name and then the placeholder (AC2), and `unreachable_mcp` empty on the `str()` path (AC7). Add a router-level test for create, update and validate (AC3).

## Assumptions and risks

- The assumption `unavailable_mcp` is `None` for text and a list for json comes from `save_validation.py:220-243`. A test pins it.
- Each validate call still makes a live connect, once per unreachable tool node. A host that drops packets, not refuses them, is bounded by the existing client timeout (`MCP_CLIENT_TIMEOUT`, `client.py:84`, per the architecture review; the analysis did not find it). Latency grows with the number of such nodes; skipping repeat probes of one server is caching and stays out of scope.
- An assistant node with a dead server in the same workflow still gives the plain-string 400 and drops the tool-node issues (AC5, AC9). Inferred from step order in `resources.py:865-941`, not traced to its exit.
