# MCP sign-in discovery without a challenge header — Spec

**Ticket**: EPMCDME-18066 · **Story**: `story.md` (approved) · **Size**: M (17/36) · **Repo**: codemie only

## Why

InfoNgen (`https://epam.infongen.com/mcp`) answers 401 with no `WWW-Authenticate` (its gateway renames it), so CodeMie sends users to a broker login that cannot authenticate it. The MCP spec requires a well-known metadata fallback. The enterprise discoverer already does that fallback when the header is `None` (ent `resource_metadata.py:425-431`, `:170-188`). CodeMie never calls it for a bare 401, for two reasons. First, `client.py:207-212` raises `BrokerAuthRequiredException`. Second, the candidate builder requires the header (`toolkit_service.py:639-641`).

## Approach

The MCP client stays as it is. Two toolkit-service call sites catch the broker exception: tool loading `_process_single_server_for_tools` (`toolkit_service.py:417-436`) and sign-in repair `ensure_discovered_snapshot_for_server` (`:694`). Each turns an **eligible** bare 401 into a discovery candidate. Every other broker exception propagates unchanged.

A broker exception is eligible when all of these hold:

1. MCP sign-in is enabled (`codemie/enterprise/mcp_auth/_guards.py:116`).
2. The catalog-resolved server config (`_with_resolved_catalog_config`, `:439-450`) has a `url` and `auth_config is None`. This is the same rule as `:631`.
3. The configured headers carry no user-token placeholder (`_has_token_placeholder`, `:1873`). The check runs on the configured config. The prepared copy has the placeholder already resolved (`:154`, deep copy at `:1676`).
4. The cause chain (`_find_http_status_error`, `:734`) holds a 401 with no `WWW-Authenticate` whose JSON body has a non-empty top-level `url` string. That is MCP-Connect's shape for a passed-through downstream error (mcpc `utils/errors.py:243-246`, flattened by `main.py:234-235`). MCP-Connect's own 401s are `{"error": …}` only (mcpc `server/middleware.py:48-66`). An unparsable or unknown body counts as not eligible, which means broker as today.

The candidate uses the existing dict shape (`:643-651`) with `www_authenticate_header: None`. After that the existing machinery runs unchanged:
- batching after the server loop (`:312-330`)
- probe and discovered payloads (`_discovery.py:58`, `:224`)
- `discovery_failed` warnings (`:707-731`)
- success-only cache (ent `orchestrator.py:77-80`, `:115`)
- scopes from PRM `scopes_supported` when there is no challenge scope (ent `scope_resource.py:34-45`)

One log line marks a bare 401 routed to the well-known lookup. The URL is sanitized via `_sanitize_url_for_log` (`:538`).

### Approaches considered

- **Chosen: catch the broker exception in the toolkit service.** No client contract changes. The 8 `BrokerAuthRequiredException` consumers and `invoke_tool` (NG4) are untouched.
- **Rejected: reclassify in `client.py`.** The client sees resolved headers, so it cannot tell broker servers apart. It does not know the MCP-auth flag. `_is_auth_challenge_response` is shared with `invoke_tool` (`client.py:294`), so the change would leak into tool calls.
- **Rejected: an ent change, such as a new candidate type or reading the renamed header.** Ent already handles `None`. A new type would need a release and a pin bump. NG2 rules out reading the renamed header.

## Acceptance Criteria

- AC1: A server with a URL and no sign-in setup returns a bare 401, and its metadata is at the path-specific well-known address. Test Integration shows the discovered sign-in prompt, not the broker dialog. (story AC1)
- AC2: After the user completes that sign-in, Test Integration succeeds and lists the tools. (story AC2)
- AC3: An assistant that uses such a server from the MCP catalog gets the same discovered prompt when its tools load. (story AC3)
- AC4: The path-specific address has no metadata and the root address has valid metadata. The root metadata is used and the discovered prompt is shown. (story AC4)
- AC5: Neither address yields valid metadata (not found, not metadata, or a different resource), or the lookup times out or runs out of budget. CodeMie reports the discovery warning naming the reason, not the broker dialog. (story AC5)
- AC6: A server whose headers carry the user-token placeholder returns a bare 401. It goes straight to the broker with no lookup. (story AC6)
- AC7: MCP-Connect rejects the request itself. No lookup runs and the behaviour is as today. (story AC7)
- AC8: A 401 that carries a challenge header behaves as today. (story AC8)
- AC9: The metadata is valid but sign-in setup fails afterwards, for example because the authorization server is not trusted. The same discovery warning appears as for a header-bearing server, not the broker. (story AC9)
- AC10: MCP sign-in is disabled and a bare 401 arrives. The broker appears as today. (story AC10)
- AC11: The prompt has expired or no flow is bound, and the user starts sign-in. The lookup repeats and sign-in starts. (story AC11)

## Non-goals

- Operational steps: catalog entry exactly `https://epam.infongen.com/mcp`, the prod trust-list entry, CIMD acceptance checks, user verification, legacy retirement. (story NG1)
- Reading the gateway-renamed challenge header. (story NG2)
- Changes to MCP-Connect or the UI. (story NG3)
- Unauthorized replies during a tool call. (story NG4)
- Well-known lookups for 403 replies. (story NG5)
- Remembering failed lookups between attempts. (story NG6)
- Any codemie-enterprise change or pin bump.

## Decisions

- D1: The CodeMie code fix only, over also covering the ticket's ops criteria. — user
- D2: Placeholder-header servers and MCP-Connect's own rejections go to the broker and all other servers get the lookup, over looking up every bare 401. — user
- D3: A setup failure after valid metadata gives the discovery warning, over the broker.
- D4: With MCP sign-in off, no lookup runs and the broker appears, over looking up anyway.
- D5: Path-specific address first, then root; the first valid metadata wins and must name the exact configured URL, over any other order or match rule.
- D6: The renamed gateway header is ignored, over parsing it.
- D7: Only the issuer counts as a verified InfoNgen prerequisite, over treating the other prerequisites as checked.
- D8: The fallback covers sign-in repair and catalog servers, over tool loading only.
- D9: A failed or unfinished lookup gives the discovery warning, over the broker. — user, answers AR-1
- Catching `BrokerAuthRequiredException` in the toolkit service, over reclassifying the bare 401 in `client.py`.
- Detecting MCP-Connect provenance by the top-level `url` field in the 401 body, over matching MCP-Connect's own error strings.
- Detecting broker servers with `_has_token_placeholder` on the configured headers, over checking the prepared (resolved) headers.
- Reusing the existing candidate dict with `www_authenticate_header=None`, over a new candidate type.
- Checking the MCP-auth flag in codemie before building the candidate, over relying on the probe's `[]`, which yields `missing_probe_result` warnings (`:718`) and would break AC10.
- Leaving the 4 tests that encode current behaviour unchanged (`test_client.py:267`, `:1072`; `test_toolkit_service_auth_resolver.py:567`, `:2502`), over rewriting them. They exercise the client and `MCPToolLoadException` paths, which do not change.

## Testing

New cases go in `tests/codemie/service/mcp/test_toolkit_service_auth_resolver.py`. Each raises `BrokerAuthRequiredException` with an `HTTPStatusError` cause and patches the probe at `codemie.service.mcp.toolkit_service.run_mcp_auth_parallel_discovery_probe`. They cover:
- an eligible server becomes a candidate with header `None` (AC1, AC3 via a catalog-resolved server)
- each ineligible branch propagates the broker exception and makes no probe call: placeholder (AC6), body without `url` (AC7), MCP auth off (AC10), `auth_config` set, no `url`
- a failed probe yields a warning, not the broker (AC5, AC9)
- the heal path returns the `discovered_flow_id` (AC11)

AC4 is covered by the ent tests (`test_resource_metadata.py:607`). AC2 is covered by the existing resolver path (ent `resolver.py:271-287`).

## Risks

- Latency: every eligible bare-401 server that has no metadata pays up to two probes (30 s overall budget) on every load, because there is no negative cache (NG6).
- Servers with a static `Authorization` header and no placeholder that get a bare 401 now see the discovery warning instead of the broker (D2, D9).
- A broker server in the same request still aborts the server loop (`:417-436`), as today.
- Detecting provenance depends on MCP-Connect's current error-body shape. If the shape changes, the behaviour falls back to the broker.
- The InfoNgen prerequisites in NG1 are unverified.
