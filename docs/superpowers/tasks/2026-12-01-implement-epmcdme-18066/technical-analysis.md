# Technical Research

**Task**: mcp oauth discovery www-authenticate protected-resource-metadata well-known rfc9728 broker-auth legacy-fallback mcp-client toolkit-service enterprise-mcp-auth
**Generated**: 2026-12-01
**Research path**: codegraph

Repos: **codemie** = `/home/taras_spashchenko/EPAM/cm/codemie`; **ent** = `/home/taras_spashchenko/EPAM/cm/codemie-enterprise`; **ui** = `/home/taras_spashchenko/EPAM/cm/codemie-ui` (read-only); **mcpc** = `/home/taras_spashchenko/EPAM/cm/codemie-mcp-connect-service`.

---

## 1. Original Context

Ticket EPMCDME-18066 "Support replacing the legacy InfoNgen MCP with a new server in CodeMie" (new MCP: https://epam.infongen.com/mcp). Approved fix: "In CodeMie" option below.

Root cause found in prod (codemie.lab.epam.com, 2026-12-01): `POST https://epam.infongen.com/mcp` returns HTTP 401 WITHOUT a `WWW-Authenticate` header. AWS API Gateway in front of InfoNgen renames it to `x-amzn-remapped-www-authenticate: Bearer resource_metadata=https://mcp.infongen.com/v2/searches/.well-known/oauth-protected-resource/` (that URL itself returns 403 "Missing Authentication Token"). MCP-Connect forwards all non-hop-by-hop downstream headers (already verified: codemie-mcp-connect-service src/mcp_connect/utils/errors.py build_downstream_error_response — no change needed there). CodeMie `_is_auth_challenge_response` (src/codemie/service/mcp/client.py:388) only treats 401/403 + `WWW-Authenticate` as an auth challenge; otherwise `list_tools_with_instructions` (client.py ~207) and `invoke_tool` (~297) raise `BrokerAuthRequiredException` with `auth_location=config.BROKER_AUTH_LOCATION_URL` — the legacy broker login. Prod logs: "HTTP error: 401 - Unauthorized" then "Broker authentication required: HTTP 401". The UI shows "Authentication required. Please log in to access the MCP server. HTTP 401" with "Login to MCP Server"; broker login never yields an InfoNgen token, so the server stays unauthenticated. Other servers (EPAM OneHub Core, EPAM Support) whose 401 carries WWW-Authenticate go through the new discovered OAuth flow ("HTTP auth challenge status preserved: 401" → "MCP authentication required: {... auth_config_id: discovered:..., discovered_flow_id ...}").

MCP spec (2026-07-28 authorization-server-discovery, SEP-985): clients MUST use resource_metadata from WWW-Authenticate when present, otherwise MUST fall back to probing well-known URIs: `/.well-known/oauth-protected-resource/<path>` then `/.well-known/oauth-protected-resource`.

Verified for InfoNgen: `https://epam.infongen.com/.well-known/oauth-protected-resource/mcp` → 200 {resource: "https://epam.infongen.com/mcp", authorization_servers: ["https://mcp.infongen.com/iCL8id78k"], scopes_supported: ["search/mcp"], bearer_methods_supported: [header, query]}. Root `/.well-known/oauth-protected-resource` returns an HTML SPA page with 200 (not JSON). AS metadata via RFC 8414 path insertion `https://mcp.infongen.com/.well-known/oauth-authorization-server/iCL8id78k` → 200 (Cognito; PKCE S256; client_id_metadata_document_supported: true; token_endpoint_auth_methods include none; scopes search/mcp). `https://mcp.infongen.com/iCL8id78k/.well-known/oauth-authorization-server` and the OIDC variants → 403.

Approved fix: when an MCP server answers 401 without a usable WWW-Authenticate resource_metadata, CodeMie must fall back to RFC 9728 well-known probing (path-specific, then root) before choosing the legacy broker path; if probing finds valid protected resource metadata, enter the existing discovered OAuth flow; only when probing finds nothing keep the legacy broker behavior. Research where the discovery entry point lives (codemie client.py, toolkit_service, src/codemie/enterprise/mcp_auth integration layer), how the discovered flow consumes the challenge (WWW-Authenticate parsing, resource_metadata URL), trust policy / validation of resource vs server URL, caching, SSRF guards on probe URLs, both the Test Integration path (tools/list) and runtime tool calls, and existing tests to extend.

Scope and repositories: the primary repository is the current one, /home/taras_spashchenko/EPAM/cm/codemie (CodeGraph-indexed). The OAuth discovery logic itself lives in the enterprise package at /home/taras_spashchenko/EPAM/cm/codemie-enterprise (also CodeGraph-indexed): src/codemie_enterprise/mcp_auth/discovery/{orchestrator,resource_metadata,as_metadata}.py, discovered_flow.py, validation.py. Query it with codegraph_explore using projectPath=/home/taras_spashchenko/EPAM/cm/codemie-enterprise, and state clearly in the analysis which repository each change belongs to (codemie vs codemie-enterprise). codemie-ui (/home/taras_spashchenko/EPAM/cm/codemie-ui, indexed) is a read-only reference: check only whether the UI already handles the discovered-flow auth-required response for Test Integration, so no UI change is needed.

---

## 2. Codebase Findings

### Existing Implementations

**P1 — Classify an MCP 401 as "server OAuth challenge" vs "legacy broker login" (codemie)**
- `_is_auth_challenge_response` `src/codemie/service/mcp/client.py:388` — true iff status ∈ `AUTH_DISCOVERY_STATUS_CODES={401,403}` (:55) and header `WWW-Authenticate` (:54) present. Reads no other header; `x-amzn-remapped-www-authenticate` is read nowhere in any repo (grep `*.py`).
- `list_tools_with_instructions` client.py:158 — challenge → re-raise `httpx.HTTPStatusError` (:202-204); else 401 → `BrokerAuthRequiredException(auth_location=BROKER_AUTH_LOCATION_URL)` (:207-212); else `MCPBridgeError`. No post-auth 401 handling on tools/list.
- `invoke_tool` client.py:231 — authenticated call (`_is_authenticated_http_tool_call` :367) + 401 → `_maybe_retry_after_post_auth_401` :314 → ent `build_post_auth_401_decision` (`http_error_handler.py:454`): missing header → `session_expired` re-auth prompt (:459-460). Unauthenticated bare 401 → broker (:297-302).

**P2 — Turn a 401 challenge into a discovered OAuth flow (codemie orchestration, ent logic)**
- `MCPToolkitService._process_single_mcp_server` `src/codemie/service/mcp/toolkit_service.py:817` — re-raises Broker/MCPAuth (:899-902); wraps everything else as `MCPToolLoadException(...) from e` (:905-908).
- `_process_single_server_for_tools` :383 — `MCPToolLoadException` → `_build_auth_configured_tool_challenge_payload` :601 (auth_config servers) or `_build_discovery_candidate_from_challenge` :625; `BrokerAuthRequiredException` is not caught and aborts the whole server loop.
- `_build_discovery_candidate_from_challenge` :625 — rules: `config.url` set, `auth_config is None`, `exc.__cause__` is HTTPStatusError, status ==401 **and** `WWW-Authenticate` non-empty (:639-641). Emits `{server_name, mcp_config_id, mcp_resource_url=config.url, www_authenticate_header, allow_issuer_prefix_match}`. Callers: :433, :691.
- `get_mcp_server_tools_with_instructions` :230 — batches candidates after all servers (:312-321), raises `MCPAuthenticationRequiredException({"error":"authentication_required","servers":..., "warnings"?})` (:323-330).
- `_run_discovery_probe_and_collect_failures` :453 → codemie bridge `src/codemie/enterprise/mcp_auth/_discovery.py:58` `run_mcp_auth_parallel_discovery_probe` (returns `[]` when `is_mcp_auth_enabled()` false, :65) → ent `probe_discovery_eligible_servers`; then `build_mcp_auth_discovered_auth_gate_payloads` `_discovery.py:325` → `_resolve_discovered_candidate_payload` :224 (`parse_bearer_challenge_scope(candidate.get("www_authenticate_header"))` :259 — None-safe, ent `discovered_flow.py:211`).
- `ensure_discovered_snapshot_for_server` toolkit_service.py:665 — heal used by `_initiate.py:156`; same header gate via :691; Broker → `None` (:694).

**P3 — RFC 9728 well-known fallback (ent) — already implemented**
- `discover_protected_resource_metadata` `ent src/codemie_enterprise/mcp_auth/discovery/resource_metadata.py:191`; `_resolve_probe_urls` :425 — header without `resource_metadata` (incl. `None`, `_normalize_header_values` :251-253) → `build_well_known_resource_metadata_urls` :170 = `(/.well-known/oauth-protected-resource<path>, root)` path first, root deduped (:188).
- Per URL `_fetch_and_validate_metadata` :506: non-200 → fail, next URL; non-JSON content-type → `invalid_metadata` (:564); `resource` must equal canonical URI exactly (:581). First valid URL wins (:465-492).
- Canonical URI `derive_canonical_mcp_resource_uri` :155 — lowercase host, drops :443 (:803), path kept verbatim, no query.
- `DiscoveryProbeCandidate` `orchestrator.py:54` — `www_authenticate_header: HeaderValue` (None allowed). `discover_mcp_server_metadata` :63: Redis cache lookup by canonical URI (:77-80), PRM → AS, cache set only on success (:115).
- AS: `build_authorization_server_metadata_urls` `as_metadata.py:152` — for issuer `https://mcp.infongen.com/iCL8id78k` first URL is `/.well-known/oauth-authorization-server/iCL8id78k` (:160); issuer validated against normalized issuer unless `allow_issuer_prefix_match`.
- Same discoverer is also called for 403 insufficient_scope: codemie `_post_auth.py:193-215`.

**P4 — Use the discovered token after login**: ent `resolver.py:271` `_can_handle_discovered_server` (url + mcp_config_id, no auth_config) → `_resolve_discovered_server` :287 via flow-store binding or discovery cache (`:437`); no WWW-Authenticate needed.

**P5 — UI auth-required handling (ui, read-only)**: `useMCPServerTest.tsx:90-105` tries `handleAuthRequiredError` first, broker popup only on `x-user-mcp-auth-location`; `useMCPAuthPrompt.ts:102-118` parses `{error:'authentication_required', servers}` (`types/entity/mcpAuth.ts:61`). Same hook used by `MCPToolkitTest.tsx`, `MCPToolsSelectionStep.tsx`.

Other touched code: `src/codemie/service/mcp_config_service.py:504` (`test` → `MCPServerTester.run_test` `mcp/mcp_tester.py:98`, re-raises Broker/MCPAuth :129-132); `src/codemie/rest_api/main.py:1790` (Broker → 401 + `x-user-mcp-auth-location`), :1812 (MCPAuth → 401 payload); `src/codemie/service/mcp/toolkit.py:147` (`MCPTool._aexecute_with_context`: re-raises MCPAuth :185, wraps Broker and others into `MCPToolExecutionError` :187-196).

### Decisions Already in the Code
- Bare 401 = broker, not server challenge — client.py:207-212, :297-302. Reason: test docstring `tests/codemie/service/mcp/test_client.py:268` ("A 401 from MCP-Connect without WWW-Authenticate signals broker auth"); spec `docs/superpowers/tasks/2026-06-24-approach-c-inline-discovery-on-initiate/spec.md:219` ("401 but no WWW-Authenticate → candidate None → 400"). Alternative: RFC 9728 probe.
- Discovery only for 401 (not 403), url-bearing, auth_config-less servers — toolkit_service.py:631, :640; test `test_toolkit_service_auth_resolver.py:540`.
- Discovery failure for header-bearing 401 → `discovery_failed` warning inside `MCPAuthenticationRequiredException`, never broker — toolkit_service.py:323-330, :708-731.
- MCP auth off (`MCP_AUTH_ENABLED=False`, config.py:613) → probe `[]` → warning `missing_probe_result` (:718).
- Success-only caching, TTL from Cache-Control (default 3600, 300–86400) — ent `redis_cache.py:47-70`; no negative cache.
- Trust = exact AS hostname in dynamic config `MCP_AUTH_TRUSTED_AS_DOMAINS` — ent `trust_policy.py:201-207`; read sync before worker loop (codemie `_trust_policy.py:45`, `:128`).
- SSRF: all probes via ent `ssrf_validator.fetch_validated_discovery_url` with `allowed_private_networks` (dynamic config, `_trust_policy.py:61`) and `enforce_https`; well-known URLs derive from the admin-configured `config.url` host.
- Convention: enterprise imported lazily through codemie bridge modules (`toolkit_service.py:104-128`, `_discovery.py:46`); sync↔async via `_run_coroutine_sync`.

### Task Statements Checked Against the Code
- `_is_auth_challenge_response` only 401/403 + WWW-Authenticate — **holds** (client.py:388-392).
- list_tools ~207 / invoke_tool ~297 raise Broker with `BROKER_AUTH_LOCATION_URL` — **holds** (:207-212, :297-302).
- MCP-Connect forwards non-hop-by-hop headers — **holds** (mcpc `errors.py:208-262`; also strips content-type/length/encoding).
- OneHub/Support with header use discovered flow — **holds** (path P2).
- "Fall back to path-specific then root" — **holds in ent already** (resource_metadata.py:170-188, :430-431; test `test_resource_metadata.py:607`); codemie never reaches it for bare 401 (toolkit_service.py:640, client.py:207).
- "Only when probing finds nothing keep legacy broker" — **keeps** `BrokerAuthRequiredException` in place; consumers listed below. Differs from today's header-bearing failure outcome (warning, not broker).
- Runtime tool calls — **partly contradicted**: authenticated bare 401 already → `session_expired` (http_error_handler.py:459-460; test_client.py:936); unauthenticated bare 401 raises Broker in client but `MCPTool` wraps it into `MCPToolExecutionError` (toolkit.py:187-196), so it does not reach the broker handler.
- UI handles discovered auth-required for Test Integration — **holds** (P5).
- Root PRM HTML 200 — **holds** as non-fatal: rejected as non-JSON (:564), only reached if path probe fails.
- InfoNgen PRM/AS payloads, Cognito issuer value, `mcp.infongen.com` in trust allowlist, CIMD acceptance — **unverified** (prod config/external); settle with prod `MCP_AUTH_TRUSTED_AS_DOMAINS` and the AS document `issuer` field.

### Consumers of Changed Contracts
- `BrokerAuthRequiredException` from MCP client: toolkit_service.py:694, :901; mcp_tester.py:129; `service/tools/mcp_tools_info_service.py:102`; routers `assistant/toolkits.py:188`, `generation.py:213`, `_ask.py:240`, `:347`; main.py:1790; ui `useMCPServerTest.tsx:97-101`. Same type also raised by legacy broker token exchange (`broker_token_exchange_provider.py:195`, `token_exchange_service.py:186,212`, `toolkit_service.py:1949`).
- `_is_auth_challenge_response`: client.py:202, :294.
- `_build_discovery_candidate_from_challenge` output → `_discovery.py:78` (`DiscoveryProbeCandidate(**candidate)`), `:259`; callers toolkit_service.py:433, :691 → `_initiate.py:156`.
- Tests encoding current behaviour: `test_client.py:267`, `:1072`; `test_toolkit_service_auth_resolver.py:567`, `:2502`.

### Architecture and Layers Affected
Service (codemie `service/mcp/client.py`, `toolkit_service.py`); enterprise bridge (codemie `enterprise/mcp_auth/_discovery.py`); enterprise library (ent `mcp_auth/discovery/*`, `discovered_flow.py`, `resolver.py`); REST exception handlers (main.py). UI none.

### Integration Points
MCP-Connect `/bridge` (mcpc): own 401s from `verify_token` `server/middleware.py:48-66` carry no WWW-Authenticate and body `{"error": "..."}`; downstream errors carry detail `{"error","url","response"}` + forwarded headers (`errors.py:243-260`). Redis (discovery cache, flow store, DCR cache). Dynamic config (trust list, private-network allowlist). External AS/PRM endpoints.

### Patterns and Conventions
Discovered-flow payload shape `_discovery.py:184-197`; candidate dict keys as above; codemie never imports `codemie_enterprise` at module top-level in core services.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/integration/mcp-integration.md` has no discovery/WWW-Authenticate content. Prior design docs: `docs/superpowers/tasks/2026-06-24-approach-c-inline-discovery-on-initiate/{spec,technical-analysis}.md`, `docs/superpowers/plans/2026-06-23-mcp-oauth2-discovered-reauth-fix.md`.

### Architectural Decisions
See "Decisions Already in the Code"; the bare-401→broker rule is recorded only in a test docstring and the 2026-06-24 spec table.

### Derived Conventions
Enterprise-light core with lazy bridge imports; DB config read on caller loop before `asyncio.run` in worker thread.

---

## 4. Testing Landscape

### Existing Coverage
- codemie: `tests/codemie/service/mcp/test_client.py` (:241 challenge preserved, :267/:1072 bare→broker, :936 authenticated bare→prompt); `test_toolkit_service_auth_resolver.py` (:508 batching, :540, :567, :641, :2243-2266 candidate fields, :2455-2589 ensure_discovered incl. SSRF); `test_mcp_tester.py:83,162`; `tests/enterprise/mcp_auth/test_oauth2_initiate_bridge.py`; `tests/codemie/service/tools/test_mcp_tools_info_service.py`; `tests/codemie/rest_api/routers/test_assistant_mcp_tools.py`.
- ent: `tests/mcp_auth/test_discovery/test_resource_metadata.py` (:243 URL order, :509/:530 private networks on fallback, :607 path before root, :632 all-404, :751 timeout), `test_orchestrator.py`, `test_as_metadata.py`, `tests/mcp_auth/test_discovered_flow.py`, `test_http_error_handler.py`, `test_trust_policy.py`, `test_redis_cache.py`.
- ui: `useMCPServerTest.test.tsx`, `useMCPAuthPrompt.test.tsx`.

### Testing Framework and Patterns
pytest + pytest-asyncio, `unittest.mock.patch`/`AsyncMock` on `codemie.service.mcp.client.httpx.AsyncClient`; helper `_wrapped_tool_load_error(name, status, www_authenticate=...)` (test_toolkit_service_auth_resolver.py:121) builds `MCPToolLoadException` with `HTTPStatusError` cause; probe patched at `codemie.service.mcp.toolkit_service.run_mcp_auth_parallel_discovery_probe`.

### Coverage Gaps
No test for a bare-401 server whose PRM exists only at well-known; no test distinguishing MCP-Connect-own 401 from downstream 401; no ent test feeding `DiscoveryProbeCandidate(www_authenticate_header=None)` through the orchestrator end-to-end (resource_metadata-level fallback is covered).

---

## 5. Configuration and Environment

### Environment Variables
codemie `config.py`: `BROKER_AUTH_LOCATION_URL` :434; `MCP_AUTH_ENABLED` :613 (default False); `MCP_AUTH_ENFORCE_HTTPS` :658; `MCP_AUTH_CIMD_DISABLED` :661; `MCP_AUTH_DISCOVERY_CONCURRENCY_LIMIT` :662 (5); `MCP_AUTH_AS_METADATA_DISCOVERY_TIMEOUT_SECONDS` :663, `MCP_AUTH_DISCOVERY_PROBE_OVERALL_TIMEOUT_SECONDS` :665, `MCP_AUTH_RESOURCE_METADATA_DISCOVERY_TIMEOUT_SECONDS` :666 (all 30.0). mcpc `ACCESS_TOKEN` (enables its own 401s).

### Configuration Files
Dynamic config keys `MCP_AUTH_TRUSTED_AS_DOMAINS`, `MCP_AUTH_DISCOVERY_PRIVATE_NETWORK_ALLOWLIST`. `pyproject.toml:57` pins `codemie-enterprise = 2.3.50` (ent `pyproject.toml:3` is 2.3.50).

### Feature Flags and Deployment Concerns
`MCP_AUTH_ENABLED`, `MCP_AUTH_CIMD_DISABLED`. A change in ent ships only via a new enterprise release + codemie pin bump.

---

## 6. Risk Indicators

- Bare-401 source ambiguity: mcpc's own 401 (`middleware.py:48-66`) and broker `{{user.token}}` servers (`LegacyTokenResolver` toolkit_service.py:131-139; auth_config None + url) both look like "401 without WWW-Authenticate"; downstream 401s differ only by body `detail.url` / forwarded headers.
- Latency: no negative cache — every bare 401 from a server without PRM costs up to two probes within the 30 s overall budget before reaching broker.
- `BrokerAuthRequiredException` currently aborts the multi-server loop (toolkit_service.py:417-436 does not catch it), while discovery is batched afterwards (:312-330).
- Header-bearing discovery failure today yields `discovery_failed` warnings, not broker; MCP auth disabled yields warnings too (see Decisions).
- tools/list has no post-auth 401 path (client.py:201-214) unlike tools/call — a revoked discovered token on tools/list goes to broker.
- InfoNgen prerequisites unverified: `mcp.infongen.com` in trust list, Cognito `issuer` equal to `https://mcp.infongen.com/iCL8id78k`, CIMD/DCR acceptance; configured URL must be exactly `https://epam.infongen.com/mcp` (trailing slash → canonical `/mcp/` ≠ PRM `resource`).
- Four existing tests assert the current bare-401 behaviour (Consumers section).
- Speculative: ent PRM fallback already exists, so the change surface may sit mainly in codemie (client.py, toolkit_service.py) with ent untouched; spec decides.

---

## 7. Summary for Complexity Assessment

Layers: codemie service layer (`service/mcp/client.py`, `service/mcp/toolkit_service.py`) and possibly the codemie enterprise bridge (`enterprise/mcp_auth/_discovery.py`); codemie-enterprise discovery modules are involved as callees. The ent PRM discoverer already implements RFC 9728 well-known fallback (path-specific, then root, JSON + exact-resource validation, trust allowlist, SSRF-guarded fetch, Redis caching) when the challenge header has no `resource_metadata` or is `None`. What blocks InfoNgen is two codemie gates: `client.py` classifies a bare 401 as broker before any discovery, and `_build_discovery_candidate_from_challenge` needs a non-empty `WWW-Authenticate`. UI (codemie-ui) already renders the discovered auth-required payload in Test Integration and assistant MCP test, before its broker popup.

Novelty is low: the pattern (candidate → batched probe → discovered payload) exists. Open decisions: how to tell a downstream 401 from MCP-Connect's own 401 and from legacy `{{user.token}}` broker servers; where probing happens relative to the broker exception, which today aborts the multi-server loop; and what happens on probe failure (today warnings, approved fix says broker). The runtime tools/call path already handles authenticated bare 401s as `session_expired`. Unauthenticated tools/call 401s are wrapped as tool errors and never reach broker.

Tests: strong pytest coverage on both sides. Four codemie tests encode the current bare-401→broker / no-discovery rule. ent already tests fallback ordering. Key risks: probe latency without negative caching on every bare-401 server, broker-server reclassification, and unverified InfoNgen prerequisites (trust allowlist, Cognito issuer, exact configured URL).

---

## 8. External References

- `codemie-mcp-connect-service/src/mcp_connect/utils/errors.py` — resolved. `build_downstream_error_response` (:227) returns detail `{"error": str(http_error), "url": <downstream url>, "response": <body>}` and forwards every response header except `connection, keep-alive, proxy-authenticate, proxy-authorization, te, trailers, transfer-encoding, upgrade, content-encoding, content-length, content-type` (:208-224, :258-260). So `x-amzn-remapped-www-authenticate` reaches CodeMie. The same service's `verify_token` (`server/middleware.py:29-66`) returns its own 401s with detail `{"error": "Missing Authorization header" | "Invalid Authorization header format" | "Invalid access token"}` and no WWW-Authenticate.
- MCP spec 2026-07-28 / SEP-985 and InfoNgen endpoint responses — URLs, not in reach. The facts used are as stated in Section 1. The ent fallback order matches them (resource_metadata.py:170-188).

## Facts Added by Review

Researched for the names the spec relies on, after the analysis above was written. Read like the facts layer; where a line here contradicts one above, this one was read later.

- Rules: enterprise package missing (`HAS_MCP_AUTH` false) → `False`. But if `MCP_AUTH_ENABLED` and `MCP_AUTH_TMS_ENABLED` are both true, it raises `RuntimeError` (:121-122). Otherwise it returns `config.MCP_AUTH_ENABLED`, which defaults to `False` (`tests/enterprise/mcp_auth/test_feature_gating.py:43`).
- `_deps()` (`_guards.py:36-40`) reads `sys.modules["codemie.enterprise.mcp_auth.dependencies"]`. It is a plain dict lookup, so it raises `KeyError` if `dependencies` was never imported.
- Re-exported from `dependencies.py:47-58`, `enterprise/mcp_auth/__init__.py:23` and `enterprise/__init__.py:113`.
- Consumers: `_discovery.py:40` (direct import from `_guards`; gates at :65 make the probe return `[]` and at :334 make the gate payloads return `[]`), `dependencies.py:376,399,407,629`, `router.py:41,523,529`, `_post_auth.py:93,458` (via `_deps().is_mcp_auth_enabled()`), `service/mcp_config_service.py:39,712,1051`, `service/security/logout_token_cleanup.py:77-79`.
- Rules of `resolve_catalog_config` (`access_control.py:532-560`):
- `use_custom_config` defaults to `False` (`rest_api/models/assistant.py:203`).
- Bare 401 on tools/list: `client.py:207-212` raises `BrokerAuthRequiredException` for any 401 without `WWW-Authenticate`, whether or not a placeholder is present.
- `BrokerAuthRequiredException` is raised `from e` (`client.py:212`, `:302`), so its `__cause__` is the `HTTPStatusError`. The body has already been read: `client.py:206` logs `e.response.text[:1000]`.
- Sibling body reader: `_error_message_from_http_status_error` (`client.py:411-416`) reads the top-level `error` key and falls back to the text on `JSONDecodeError`, `UnicodeDecodeError` or `AttributeError`.
- Tests: none call it by name. `_sanitize_exception_for_log` is tested for `MCPBridgeError` only (`test_toolkit_service_init.py:132-147`).
- Core toolkit imports enterprise helpers lazily from `codemie.enterprise.mcp_auth.dependencies` inside function bodies (:92, :99, :111, :124, :504), "so core toolkit import stays enterprise-light" (:110). `mcp_config_service.py:35-39` and `logout_token_cleanup.py:77` also take `is_mcp_auth_enabled` from `dependencies`, not from `_guards`.
- Tests patch `is_mcp_auth_enabled` in the consumer's namespace: `dependencies.is_mcp_auth_enabled` (`test_insufficient_scope_recovery_bridge.py:131`) and `mcp_auth_router.is_mcp_auth_enabled` (`test_client_metadata_bridge.py:73`).
- With MCP auth off, a challenged 401 still becomes a candidate (:625-651 has no enablement check). The probe returns `[]` (`_discovery.py:65-66`), so the outcome is a `discovery_failed` warning with `missing_probe_result` (:718), not the broker.
- The spec cites `_guards.py:116` for the enablement check: **holds**. Not imported by `toolkit_service.py` today (P1).
- The spec says the tests at `:567` and `:2502` exercise `MCPToolLoadException` paths: **holds**. Both build `MCPToolLoadException` with a bare-401 cause, but for a bare 401 on tools/list the client raises `BrokerAuthRequiredException` instead (`client.py:207-212`, re-raised at :901-902).
- D4/AC10, "auth off → broker as today": **holds** for a bare 401 (`client.py:207`). For a challenged 401 with auth off, today's outcome is the `missing_probe_result` warning (Decisions above).
- `mcp_tester.py:129`
- `tools/mcp_tools_info_service.py:102`
- `routers/assistant/toolkits.py:188`
- `_ask.py:240,347`
- `generation.py:213`
- `main.py:1790`
- `token_exchange_service.py:186,212`
