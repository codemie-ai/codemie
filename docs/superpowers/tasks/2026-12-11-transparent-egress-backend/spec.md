# EPMCDME-18543 backend: transparent egress

Scope: backend repo (`codemie`) only. Two slices in one run: (A) refusal of unknown hosts and interceptor-shaped decision tests; (B) removal of explicit gateway addressing from the session egress payload. Ticket ids AC1, AC2, AC7, AC8, AC10 refer to EPMCDME-18543.

## Goal

The sandbox interceptor (runtime worker) sends every agent request as `/i/<real host>/<path>` with the egress JWT and `X-Tool-Call-Id`. The backend must decide such a request exactly as it decides an explicit `/i/` request, refuse unknown hosts in a way the agent and user understand, and stop telling new sessions how to address the gateway.

## Acceptance criteria

### Slice A: refusal and interceptor-shaped decisions

- A1 (AC10). A request from a valid session caller to a host that is neither one of the session's integrations nor a public host of the session is refused with 403. The refusal text names the host, says why it was refused (no integration and not a public host for this session), and says what to ask the user for (add an integration or a public host for that host to the session or CodeMinion configuration). The new text applies only to the unknown-host and outside-session-groups denies; other denies (e.g. ambiguous match) keep their texts. The host in the text is the normalised host the decision used, bounded in length, with non-hostname characters replaced by a fixed placeholder; tests cover a newline host and a very long host, in JSON and git text-line forms.
- A2 (AC10). The same refusal appears in chat as a `gateway.decision` event with decision `deny`, tied to the step by `X-Tool-Call-Id` when it is present and valid, and the audit gets one `deny` row for it. On the integration lane both the row and the event are best-effort today (non-strict audit write, bounded note); a lost row or event under load is accepted, and the plan decides on strictness.
- A3 (AC10). A public-host request outside the session's public host groups gets the same three-part refusal text (host, why, what to ask), with the chat event and audit row as in A2.
- A4 (AC1). A request shaped as the interceptor sends it (`/i/<host>/<path>`, egress JWT, `X-Tool-Call-Id`) gets the same decision as the equivalent explicit `/i/` request in each of these cases: integration match allow, public host allow (GET/HEAD), public host write denied, tool-call policy approval required, unknown host refused, bad caller refused. Tests pin the decision, the chat event with `parent_id` equal to the tool call id, and the audit row, through the mapping, decision and hook path as one flow.
- A5 (AC1). A missing, repeated, over-long or malformed `X-Tool-Call-Id` does not change allow or deny; it only leaves the step id empty (as today). The step id is a label the agent can choose, so it is never an input to a decision.
- A6. Explicit `/i/<host>/` requests are served exactly as now: same decisions, status codes and reason values. Only refusal message text for A1 and A3 changes.
- A7. Existing refusal reason values (`no_integration`, `public_host_not_allowed`, `invalid_caller`, ...) are unchanged on the wire; git text-line refusals keep their `<reason>: <message>` shape.

### Slice B: egress payload cleanup

- B1 (AC2, AC7, AC8). `PACKAGE_MANAGER_HOSTS` and the code that only it feeds are removed: package mirrors, git rewrites and their git integration feeder (what B6 needs for git hosts stays), and any gateway address or direct-access hint the backend builds. No compatibility layer and no fallback for explicit addressing remain in new sessions' start payload.
- B2. The vendored E4 contract (schema and PIN) is updated to the runtime's new contract, which drops `git.rewrites`, `mirrors` and every field that only served old gateway addressing. The start payload drops exactly those fields for real: no empty fields, no compatibility. Other fields stay as the new contract says.
- B3 (AC7, AC8). npm and PyPI registries (`registry.npmjs.org`, `pypi.org`, `files.pythonhosted.org`) work as public hosts through the existing customer and CodeMinion public-host configuration. No registry host name appears in backend code. A test shows these hosts decided as public hosts (GET/HEAD allowed, other methods write-denied) using configuration only.
- B4. The actor egress policy (`EgressPolicy`, its rules and the settings `CODEMINIONS_GATEWAY_BASE_URL`, `CODEMINIONS_LLM_BASE_URL`, `CODEMINIONS_ALLOW_HTTP_EGRESS`) is unchanged.
- B5. The start payload passes validation against the updated vendored contract, and tests for removed behavior are removed with it, not left skipped.
- B6. The start payload populates the new optional fields the runtime adds: gateway host, LLM host (separate; the LLM route is port 8081 on the gateway host) and the list of git hosts. Field names come from the runtime's contract (D-3). The git hosts are those of the session's git integrations.

## Decisions

- The refusal reuses the existing `no_integration` and `public_host_not_allowed` reasons and their 403, audit and chat paths, and only changes message text over adding a new reason or a new refusal path (minimal change, wire vocabulary stable).
- The new text is scoped to the unknown-host and outside-groups denies over a blanket change of every `no_integration` text, because ambiguous match and "no public host at this address" need other remedies.
- The refusal message names the host over leaving the host to the audit and chat event only, because the agent must see it in the tool output; the host is normalised, bounded and sanitised over echoed raw.
- An unknown or invalid caller (`invalid_caller`) keeps producing the 403 and an audit row with no chat event, over inventing a chat event for a caller that is not a session; AC10 chat behavior covers valid session callers.
- Interceptor and explicit requests share one decision path with no addressing-aware branch, over a separate interceptor path; tests pin the equivalence.
- Public-host membership is resolved live at decision time, with no snapshot at session start (the mirror snapshot goes away with B1).
- The `/i/<host>/` route is not touched and not gated for old sessions (AC13 dropped), over refusing explicit addressing.
- npm and PyPI are configuration, over a code default list; their deployment configuration is an operator action outside this repo's code.
- The old fields are dropped from the payload and the vendored contract over being emptied, because the E4 contract is not versioned (not in production) and the runtime changes it in place.

## Dependencies (explicit, not guessed)

- D-1. The runtime's new contract and PIN must be available before the vendored contract is updated; the runtime will message the PIN. Nothing else waits on the runtime.
- D-2. Which fields beyond `git.rewrites` and `mirrors` only served old addressing is the runtime's call, made in its contract.
- D-3. Names of the new optional fields (gateway host, LLM host, git hosts) come from the runtime later (B6).
- D-4. The gateway address and direct-access hint in the agent's instructions and image `CLAUDE.md` are not built in this repo (not found in the backend); removal there is the runtime worker's. If the contract shows the backend builds any, it is removed under B1.
- D-5. Rollout precondition of slice B: the registry hosts (`registry.npmjs.org`, `pypi.org`, `files.pythonhosted.org`) are in the customer public-host groups and referenced by the CodeMinion setup/work groups. This is an operator action in each deployment, not code, and must be stated in the MR description.

## Non-goals

- AC13 (refusing explicit `/i/` for sessions started before rollout).
- AC14 (refusal of hosts missing from the infrastructure allowlist); the backend does not read that allowlist.
- AC11 backend rule (`POST /i/<host>:<port>/` with `X-Codemie-Non-Http` as an audited refusal).
- Changes to the sandbox, runtime, interceptor, stand configuration or UI.
- Asking for permission in chat for an unknown host (allow once or for a session).
- A hardcoded or default list of registry hosts, or any per-registry code.
- Allowing write methods on public hosts (npm publish, Git LFS upload stay write-denied).
- A chat event for pre-identity refusals (`invalid_caller`).
- Changes to who the caller is, to credential injection, tool-call policy or approval behavior.
- Changing the LLM traffic route.
- `api.anthropic.com` as a public host: the runtime uses `skipWebFetchPreflight`.

## Open risks

- The vendored contract cannot be updated until the runtime sends the PIN (D-1); B6 field names are unknown until then (D-3).
- Without D-5 done in a deployment, npm and PyPI installs in new sessions are refused with 403.
- Existing tests assert refusal texts for some reasons; those change with the new text.
- The refusal's "what to ask" is generic; it cannot name a specific integration type for an unknown host.
- Under load an integration-lane deny may leave no chat event or audit row (A2).
