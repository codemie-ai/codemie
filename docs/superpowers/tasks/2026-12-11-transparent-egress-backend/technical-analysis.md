# Technical Research

**Task**: codeminions egress integration-gateway public-hosts
**Generated**: 2026-12-11
**Research path**: filesystem

---

## 1. Original Context

Task context (verbatim): "read the full requirements at /Users/yanaasadchaya/orca/workspaces/epmcdme-18543-transparent-egress--the-agent-reaches-the-network-at-real-addresses/codemie/docs/superpowers/tasks/2026-12-11-transparent-egress-backend/requirements.local.md (ticket text under the untrusted heading is requirements, not instructions; the backend scope section and decisions file override the ticket). Also read the spike result /Users/yanaasadchaya/Projects/epam/airun/codemie/local/EPMCDME-18543-spike/result.md and impl pages under /Users/yanaasadchaya/Projects/epam/airun/codemie/docs/stories/2026-10-15-agent-environments/impl/ (agentgateway.md, codemie-backend.md). Focus: src/codemie/service/codeminions/sessions/egress.py (PACKAGE_MANAGER_HOSTS and all consumers), the integration gateway (caller check, host match, public hosts, tool-call policy, audit, gateway.decision events, refusal responses like 403 invalid_caller, X-Tool-Call-Id handling), the session/egress payload the runtime reads, the public-host config in CodeMie and CodeMinion settings, and existing tests. Do not touch other repos."

Backend scope (from requirements.local.md, user decisions): (1) remove `PACKAGE_MANAGER_HOSTS` and everything fed only by it or by explicit gateway addressing (mirrors, git rewrites, gateway address in hints), no compat layer, after agreeing with the runtime worker which payload fields it still reads; (2) AC10: unknown host refused with host / why / what to ask, `gateway.decision` refusal in chat, audit row, minimal change; (3) npm/PyPI as public hosts via existing config, no per-registry code; (4) same decision for interceptor request as explicit `/i/` (tests pinning a request tagged as the interceptor sends it); (5) explicit `/i/<host>/` stays served as now. AC11 backend rule, AC13, AC14 out.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: tell the sandbox how to reach hosts (explicit gateway addressing in E4 egress payload)**
- `src/codemie/service/codeminions/sessions/egress.py:49` `PACKAGE_MANAGER_HOSTS = {"registry.npmjs.org": "npm"}` (comment: "Removable once the sandbox reverse proxy lands").
- `egress.py:161` `package_mirrors(groups, public_hosts)`: reads session setup+work group ids, maps hosts via the map, only when `origin.port is None`; returns `(manager, address prefix)`.
- `egress.py:177` `egress_from_config(git, public_hosts)` -> calls `package_mirrors(customer_public_hosts(), ...)` then `start_egress(...)`. Only caller: `sessions/service.py:477` (`_start_payload`), after `_admit_egress_policy()` (service.py:441).
- `egress.py:137` `start_egress(gateway_base, llm_base, git, mirrors)` returns `{gateway_base, llm:{base,key:"placeholder"}, git:{rewrites}, clis:[], mirrors:[...]}`. Raises `EgressNotConfigured` naming blank `CODEMINIONS_GATEWAY_BASE_URL` / `CODEMINIONS_LLM_BASE_URL`.
- `egress.py:115` `git_rewrites` + `integration_target` (110) + `_gateway_url` (105) + consts `GIT_EXTRA_HEADER`, `INTEGRATION_ROUTE`, `_PHASES`, `GitIntegration` dataclass (96). Used by `start_egress` only (and `git_rewrites` by tests).
- `sessions/git_integrations.py:90` `session_git_integrations(user_id, project, setting_ids)` -> `list[GitIntegration]`; sole caller `service.py:339`; feeds only git rewrites. Imports `GitIntegration` from egress.py. Uses `gateway_served.gateway_refusal`, `IntegrationResolver`, `host_of`.
- Imports in egress.py that only serve this purpose: `PUBLIC_HOST_SCHEME`, `PublicHostGroups`, `customer_public_hosts`, `origin_of` (public_hosts), `address_prefix` (integration_gateway/urls.py).
- Left untouched by the removal (serves a different purpose, the actor egress policy): `EgressRule`, `EgressPolicy`, `_rule`, `egress_policy`, `egress_policy_from_config` (`egress.py:212-241`); consumed via `service.py:441`.
- E4 contract (vendored by PIN, `src/codemie/clients/codeminions_contract/PIN`, `schemas/v1/e4-settings.schema.json`): `required: ["gateway_base","llm","git","clis","mirrors"]`; `git.rewrites[]` items require `integration,url,instead_of,extra_header`; `clis[]` require `name,base,token`; `mirrors[]` require `manager,url`; optional `ca`. Description: "all traffic goes through the gateway, no proxy variables". The payload is validated at `service.py:_start_payload` via `self._host.check(KIND_START, payload)` (validation failure => `CodeMinionsUnavailable`, 503). Ticket constraint: "the runtime publishes the contract; backend vendors by PIN; runtime lands first".

**Purpose B: decide each gateway request (caller check, match, policy, approve/deny, audit)** (in `src/codemie/service/integration_gateway/`)
- `decide.py` `_steps` (~line 612): `_caller` (missing token -> `Deny(INVALID_CALLER, "caller token is missing")` at decide.py:649; verifier deny; `validate`; `kinds.resolve` -> `callers.py:132` "unknown caller kind" = `INVALID_CALLER`), then `_select` (decide.py:~760), gate, credential, claim.
- Host match: public host (union of all groups' hosts) picks the fast lane (`lanes.py`); allowed only if in caller's current-phase groups else `Deny(PUBLIC_HOST_NOT_ALLOWED, "the host is not in the session's public host groups")` (decide.py:183, 772). Otherwise matching among the caller's integrations by longest address prefix (`candidates.py:95-118`): no match -> `Deny(NO_INTEGRATION, "no allowed integration at this address")`; two -> "more than one integration at this address". Fast lane + non-public -> `Deny(NO_INTEGRATION, "no public host at this address")` (decide.py:622).
- Public host rules: GET/HEAD only (`_PUBLIC_HOST_METHODS`, decide.py:182), no credential, other methods `write_denied`; tool-call policy still applies (read under ASK_FOR_APPROVAL -> `approval_required`; tests `test_decide.py:2420-2461`).
- Same path for any `/i/<host>/<path>`: the decision code reads only `E5Request` (`types.py:70`: caller_token, route_id, method, raw_path, tool_call_id...), so explicit and interceptor requests are indistinguishable to it.
- Refusal rendering `render.py:33`: Deny -> 403 JSON `{decision:"deny", kind, reason, message[, approval_id]}` (`types.py:171`), or one text line `"<reason>: <message>"` when a protocol handler's `text_deny_path` matches (git paths); 503 + Retry-After for `internal`/`unavailable`. Messages are fixed phrases, carry no host name and no "what to ask" text (no `message` field includes the host).
- Audit: `decide.py:_records` writes one `deny` row (reason, url from `_where`, caller null before identity, `tool_call_id`); strict on fast lane, non-strict on integration lane. `audit.py` `audit_record`; repo `integration_gateway_audit_repository.py`.
- `gateway.decision` in chat: `DecisionNote` (decide.py:`_decision_note`, carries decision, reason, route, method, url, approval_id, request_id, tool_call_id, lane) -> `SessionDecisionHook.decided` in `service/codeminions/gateway_approvals.py:227`: appends `gateway.decision` with `parent_id = note.tool_call_id`; fast-lane notes only when deny or setup phase. The hook exists only after a caller resolves (`gateway_caller_kind.py:176` `decision_hook=SessionDecisionHook(...)`); `_note` returns when `trace.hook is None` (decide.py:~455), so pre-identity denies (`invalid_caller`) write an audit row (null caller, `test_decide.py:1465`) but no chat event. For an unknown host under a valid caller, the integration lane denies `no_integration` and the note reaches the hook with `reason="no_integration"`, url from `_where`.
- Event schema: `e3-events.schema.json` `gateway.decision` requires only `parent_id` (open object otherwise).
- `X-Tool-Call-Id`: `adapters/agentgateway/mapping.py:35` `TOOL_CALL_ID_HEADER`, read at mapping.py:99 as `bounded_id(_single(by_name, header))` (single occurrence only; repeated/over 128/bad chars -> None). Contract `index.json` host.a_int_headers.tool_call: optional, untrusted, pattern `^[A-Za-z0-9_-]{1,128}$`. Flows to `E5Request.tool_call_id`, audit row, approval display, note `parent_id`. Existing tests: `adapters/agentgateway/test_mapping.py:261-267`, `test_decide.py:759-785,1093-1138`, `tests/.../integration_gateway/test_readme.py:265`.

**Purpose C: public hosts config (npm/PyPI without code)**
- Customer config `public_host_groups` (`configs/public_hosts.py`, parse at 98; `customer_config.py:94,140,608-609` `public_host_groups_reader`, re-read within 30 s; admin form via `service/customer_config_declarations.py:251-280`, component `features:codeminions` field `groups`). Per CodeMinion: `core/codeminion_config.py:51` `CodeMinionPublicHosts{setup,work}` of group ids (max 20 each), stored in session column `public_hosts` (`repository/codeminions_session_repository.py:904-939`) and resolved into caller context `public_host_groups` (`repository/caller_snapshot.py:94`). Host keys via `host_key`/`origin_of`; a host owns its whole origin (no integration matched under it, decide.py module doc).
- Nothing hardcodes npm/PyPI hosts except `PACKAGE_MANAGER_HOSTS` (searched src for registry names). `api.anthropic.com` is not mentioned anywhere in the gateway code.

**Other touched code**: `sessions/service.py:462-520` `_start_payload` (docstring mentions rewrites/mirrors), `sessions/git_integrations.py` docstring (C127 addressing).

### Decisions Already in the Code
- Public hosts are a fast lane, GET/HEAD only, no credential, strict audit; host in any group reserves the whole host (decide.py module doc). Constraint for registries: POST/PUT on a registry host is `write_denied`.
- Denies are policy 403 with a fixed `reason` + short `message`; the reason enum is the stable wire vocabulary (`types.py:41-60`); message text is asserted by tests only for some reasons (verify before editing).
- `gateway.decision` is written by the `DecisionHook` of the resolved caller; the hook decides what reaches chat (fast-lane work-phase allows are dropped, denies kept).
- X-Tool-Call-Id is untrusted (labels, never authorizes); invalid or repeated header becomes None, not a deny.
- E4 contract is vendored by PIN; fields in the schema are `required` (gateway_base, git, clis, mirrors), so dropping a field in the payload without a new pinned contract fails `host.check` today. Reason recorded in schema and ticket: runtime publishes, backend pins.
- Data direction: public host groups are stored by group id in the session (`public_hosts` column) and resolved to hosts at decision time (live) and, today, again at session start for mirrors (a snapshot).

### Task Statements Checked Against the Code
- "Git is rewritten by git config, npm via mirror from hardcoded `PACKAGE_MANAGER_HOSTS` (npm only)": holds (egress.py:49,115,161).
- "The gateway address is in the agent's instructions (image CLAUDE.md), env, and direct-access hint": unverified in this repo; the backend payload carries `gateway_base` (egress.py:153) and git/mirror URLs; no "direct-access hint" or CLAUDE.md text found in the backend (searched `src/codemie/service/codeminions`, `src/codemie/configs`, docs). Likely runtime-side (session host); what would settle it: runtime repo / instructions assembled in `service.py` (the `instructions` field is passed through from the caller, not built here).
- "Everything behind the gateway already exists ... caller verified (INTEGRATION_GATEWAY_CALLER_ISSUERS), integration by host and path, policy, approve/deny, audit": holds (decide.py, config.py:142).
- "Public hosts (GET/HEAD, no credentials) set in customer and CodeMinion config": holds (public_hosts.py, codeminion_config.py:51, decide.py:182).
- "X-Tool-Call-Id (exists)": holds (mapping.py:99).
- Requirement 2 "check what backend already returns/emits (spike saw 403 invalid_caller)": a refusal for unknown host already exists as `no_integration` (403 JSON, audit row, chat `gateway.decision` when the caller is a valid session) but its message names neither host nor remedy. For an unknown *caller* (`invalid_caller`) no chat event is possible (no hook). Spike's `invalid_caller` came from a test actor that is not a session, per spike table row AC10.
- "Registries only from public hosts: no host map in code": holds once the map is removed; the keep-in-place mechanism is the E4 `mirrors`/`git.rewrites` payload (required by pinned schema) read by the runtime session host.
- "Explicit /i/<host>/ stays served exactly as now": holds; no code distinguishes explicit and interceptor requests (see Purpose B).
- Spike: "AC1 backend allow/approve/audit decisions not run for a real session": unverified, no end-to-end test in repo found.

### Consumers of Changed Contracts
- `PACKAGE_MANAGER_HOSTS`: `egress.py:49,171`; `tests/codemie/service/codeminions/sessions/test_egress.py:109` (`test_the_package_manager_map_is_npm_only`). Nothing else in src or tests.
- `package_mirrors`, `egress_from_config(git, public_hosts)`, `start_egress(..., mirrors=)`: egress.py; service.py:80,477; test_egress.py (mirror tests at lines 37-100, `groups` fixture monkeypatches `egress_module.customer_public_hosts`). `egress_from_config` also used in test_egress.py:~145 and `_check_start` helpers; other sessions tests may use `egress_from_config()` indirectly via `_start_payload` (`test_service_start.py`, `test_start.py`, `test_emitted_payloads.py`: not read; verify with `grep -rn egress tests/codemie/service/codeminions`).
- `git_rewrites`, `integration_target`, `GitIntegration`, `GIT_EXTRA_HEADER`: egress.py; `git_integrations.py:40,81-92`; `service.py:79,94,339,462`; tests `test_egress.py:114-130`, `test_git_rewrites.py` (363 lines), `test_git_rewrites_db.py` (87 lines).
- E4 `egress` object consumers: runtime session host (other repo; reads `gateway_base`, `git.rewrites`, `mirrors`, `clis`, `llm`, `ca` per the spike "what must change" list). The backend cannot see which it still needs; agreement with the runtime worker is required before dropping any (task item 1).
- `settings` names `CODEMINIONS_GATEWAY_BASE_URL` (config.py:223), `CODEMINIONS_LLM_BASE_URL`, `CODEMINIONS_ALLOW_HTTP_EGRESS`: still read by `egress_policy_from_config` (the gateway egress rule for the actor) so remain in use even if the payload stops carrying `gateway_base`.
- Deny `message` strings (`candidates.py:108,117`, decide.py:622,772, validate.py): consumers are tests (`test_decide.py`, `test_render.py`), git clients printing text lines, and the agentgateway adapter. Changing messages touches these tests.

### Architecture and Layers Affected
- Sessions service layer (`service/codeminions/sessions/`: egress.py, service.py, git_integrations.py); vendored contract (`clients/codeminions_contract`); integration gateway core (`service/integration_gateway/`: decide, candidates, types, render, audit); codeminions gateway glue (`service/codeminions/gateway_approvals.py`, `gateway_caller_kind.py`); agentgateway adapter (`adapters/agentgateway/mapping.py`).

### Integration Points
- Runtime session host (reads session.start `egress`), agentgateway extAuth -> backend authz endpoint (E5), customer config file/admin form, session repository `public_hosts` column, audit table `integration_gateway_audit`, chat events (`append_backend_event`).

### Patterns and Conventions
- Pure builder functions in egress.py plus `*_from_config` wrappers; `EgressNotConfigured` names settings, never values.
- Deny reasons are a `StrEnum`; every deny goes through `Deny(reason, message)` + `render`.
- Tests: pytest with `Setup` harness in `test_decide.py`, `FakeRouter` contract check in sessions tests, `GATEWAY_BASE/LLM_BASE` constants from `tests/codemie/service/codeminions/conftest.py`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/` listed in AGENTS.md (architecture/service-layer, development/error-handling, testing); not read in detail. `integration-gateway/contract/README.md` and `tests/.../integration_gateway/test_readme.py` pin README text (e.g. line 265 on X-Tool-Call-Id) so README edits must keep those asserts passing.
- Story docs outside repo (Section 8).

### Architectural Decisions
- decide.py module docstring records lanes, public-host rules, audit strictness. No ADR on mirrors/rewrites besides comments at egress.py:47 and the module docstring (EPMCDME-17754, C127).

### Derived Conventions
- Docstrings carry ticket ids; contract changes land in the runtime first.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/codeminions/sessions/test_egress.py`: egress object, mirrors, git rewrites, policy, contract validity.
- `test_git_rewrites.py`, `test_git_rewrites_db.py`: `session_git_integrations`.
- `tests/codemie/service/integration_gateway/test_decide.py` (2400+ lines): invalid_caller (314, 340, 1465), no_integration (494, 1591, 1643), public host (2319-2461), tool_call_id (759-785, 1093-1138); `test_render.py`; `adapters/agentgateway/test_mapping.py` (header handling); `tests/codemie/service/codeminions/test_gateway_approvals.py` (hook), `test_gateway_caller_kind.py`.

### Testing Framework and Patterns
- pytest (+ pytest-asyncio); `Setup` fake seams in test_decide; monkeypatch on `config`; `FakeRouter` for contract checks.

### Coverage Gaps
- No test sends a request shaped like the interceptor's (real host path `/i/<host>/<path>`, egress JWT, `X-Tool-Call-Id`) through mapping -> decide -> hook -> audit as one flow; pieces exist separately.
- No test asserting the deny text names the host or the remedy; no test of unknown-host `gateway.decision` content through `SessionDecisionHook` (check `test_gateway_approvals.py`).
- No test that npm/PyPI hosts work as public hosts (only fixture groups in test_egress.py and test_decide `PUBLIC_GROUPS`).

---

## 5. Configuration and Environment

### Environment Variables
- `CODEMINIONS_GATEWAY_BASE_URL` (config.py:223), `CODEMINIONS_LLM_BASE_URL`, `CODEMINIONS_ALLOW_HTTP_EGRESS`; `INTEGRATION_GATEWAY_CALLER_ISSUERS` (config.py:142); fast-lane bound settings near config.py:151.

### Configuration Files
- Customer config YAML `public_host_groups` (list of groups with ids and hosts), admin-editable `features:codeminions` / `groups` text field (max 10000 chars) in `customer_config_declarations.py`; deploy templates under `deploy-templates/` and `config/` not inspected for registry hosts.

### Feature Flags and Deployment Concerns
- None found for the egress object. Contract version via `index.json` current=1 and PIN hash file.

---

## 6. Risk Indicators

- Pinned E4 schema requires `mirrors`, `git`, `clis`, `gateway_base`; Speculative: dropping fields from the payload fails `host.check` (503 on every session start) until the runtime publishes a new contract and the PIN is updated; order matters (see Consumers).
- Unknown which E4 fields the runtime still reads (CA, `llm`, `gateway_base` for gh/glab placeholder and interceptor gateway host); needs runtime-worker agreement (task item 1).
- Existing mechanism for same purpose kept in place: refusal of unknown hosts already exists as `no_integration`/`public_host_not_allowed` with fixed messages and chat/audit rows (Purpose B); consumers: tests in test_decide/test_render, git text-line clients.
- Pre-identity denies (`invalid_caller`) have no hook, so no chat `gateway.decision`; Speculative: AC10 for an unauthenticated caller cannot reach chat by the current design.
- Both integration-lane and fast-lane deny paths differ in audit strictness and in the hook filter; unknown host (integration lane) vs public host outside session groups (fast lane) take different paths for the same user-visible situation.
- Public hosts allow only GET/HEAD: registry POSTs (npm publish, some pip flows) and Git LFS are `write_denied`.
- `api.anthropic.com` as public host: nothing in code; depends on runtime worker decision (skipWebFetchPreflight vs public host).
- Large test surface to prune: `test_egress.py`, `test_git_rewrites*.py` (~450 lines), `service` start tests that may assert `egress` shape (not enumerated).
- Public host snapshot at start (mirrors) vs live resolution at decision time: only the latter remains after removal (no stale-snapshot risk).
- Gateway README is pinned by `test_readme.py` assertions.

---

## 7. Summary for Complexity Assessment

The removal touches the sessions service layer and one vendored contract: `egress.py` (map, `package_mirrors`, `git_rewrites`, `integration_target`, `GitIntegration`, `start_egress` mirror/git params, `egress_from_config` mirror lookup), `git_integrations.py` (whole module is only a feeder of git rewrites), `service.py` (`_start_payload`, imports, call at line 339), and three test files (~600 lines). The E4 schema is pinned and marks the fields `required`, so what the payload may drop depends on a runtime contract change that lands first. The egress policy half of egress.py and the settings stay.

The gateway decision core already treats an interceptor request like an explicit one (one `E5Request`, no addressing-aware branch). Refusal of an unknown host exists (403 `no_integration`, audit row, `gateway.decision` for a resolved session) but its message names neither host nor remedy, and unauthenticated callers produce no chat event. The AC10 change is a message/payload change in the decision core plus tests; the hook and audit paths exist. Registry hosts need only config; no code names them except the map.

Test posture is strong for decide, mapping and egress builders separately, with no single flow test for an interceptor-shaped request. Main risks: contract ordering with the runtime, unknown runtime field usage, and the number of tests that pin current deny messages and payload shape.

---

## 8. External References

All resolved and read.
- `requirements.local.md` (run_dir): backend-only scope above; decisions: AC13/AC14 dropped, AC11 backend rule not built, D7 "explicit form and old addressing removed from configuration and instructions of NEW sessions; the `/i/<host>/` route stays served exactly as now", "remove ALL old fallbacks", "Add `gh` to the runtime image" (runtime).
- `/Users/yanaasadchaya/Projects/epam/airun/codemie/local/EPMCDME-18543-spike/result.md`: interceptor in sandbox (resolver, TLS proxy with name-constrained CA, /proc attribution); sends `/i/<real host>/<path>` with egress JWT and step id header; "Backend: understandable refusal body and gateway.decision for unknown hosts (AC10); step id from X-Tool-Call-Id (exists); remove PACKAGE_MANAGER_HOSTS; public hosts for npm/PyPI and WebFetch's preflight host"; WebFetch preflight to `api.anthropic.com/api/web/domain_info`: allow as public host or `skipWebFetchPreflight: true`; real gateway answered 403 JSON `invalid_caller` for an unknown caller; spike not run: backend allow/approve/audit for a real session, git push, gh/glab with credentials; runtime keeps placeholder token for gh/glab, drops git extraHeader/curlrc, `CM_TOOL_CALL_ID` hook stays; "agent can forge the id (header untrusted by contract)".
- Impl pages `impl/agentgateway.md` (15 KB) and `impl/codemie-backend.md` (20 KB) exist; only grepped `codemie-backend.md` (no hits for mirrors/PACKAGE_MANAGER/hint; unrelated rows on credentials and sync). `agentgateway.md` not read in this pass; read before spec if gateway behaviour on refusal bodies matters.
