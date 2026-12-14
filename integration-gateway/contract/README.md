# Integration gateway contract

The contract lives in the backend package, not here. This file only points to it.

Location: `src/codemie/service/integration_gateway/contract/`

- `index.json` - versions and the files of each (`current`, N/N-1 window)
- `schemas/v1/*.schema.json` - JSON Schemas for the authz request and answer, the platform alerts body
  (`alerts.schema.json`), and the other wire shapes
- `catalogue.json` - the routes the gateway is configured from (`/i/` for integrations, `/llm/` for the LLM), no
  rules (no rule names an integration type, a credential format or a host) and the type-neutral `method_overrides`.
  Public hosts are not in the contract: they are the customer config's `public_host_groups` (below)
- `vectors/*.json` - test vectors (`c73`, `hardening`, `url`, `caller_credentials`)

## Pin recipe

External readers pin the contract by path, commit and sha256 of each file they use.

```sh
git rev-parse HEAD
git ls-files src/codemie/service/integration_gateway/contract/
git show <commit>:src/codemie/service/integration_gateway/contract/index.json | sha256sum
git show <commit>:src/codemie/service/integration_gateway/contract/catalogue.json | sha256sum
git show <commit>:src/codemie/service/integration_gateway/contract/schemas/v1/e5.schema.json | sha256sum
git show <commit>:src/codemie/service/integration_gateway/contract/schemas/v1/e8.schema.json | sha256sum
git show <commit>:src/codemie/service/integration_gateway/contract/schemas/v1/vectors.schema.json | sha256sum
git show <commit>:src/codemie/service/integration_gateway/contract/vectors/c73.json | sha256sum
git show <commit>:src/codemie/service/integration_gateway/contract/vectors/hardening.json | sha256sum
git show <commit>:src/codemie/service/integration_gateway/contract/vectors/url.json | sha256sum
git show <commit>:src/codemie/service/integration_gateway/contract/vectors/caller_credentials.json | sha256sum
```

Record the path, the commit and the digest together; re-check the digest when the commit changes. The per-host
routes `gitlab-git` and `gitlab-api` are gone: `catalogue.json`, `e8.schema.json` (no route `upstream_host`, `kind`,
`format` or `classification_overrides`; `upstream_base` only on `mirror` and `llm` routes), `vectors.schema.json` and
the `c73`, `url` and `caller_credentials` vectors (keyed by integration type, setting or path class, not by route)
changed with them, so re-pin all of them.

The caller-credential and method-override names moved into the contract: each rule's `caller_credentials` and the
catalogue's `method_overrides` (`headers` and `params`) in `catalogue.json`, added to `e8.schema.json`. The
`caller_credentials` vectors are keyed by integration type, and `c73` cases may carry `header_names` and `raw_query`
(`vectors.schema.json`), so re-pin `catalogue.json`, `e8.schema.json`, `vectors.schema.json`, `vectors/c73.json` and
`vectors/caller_credentials.json`.

Caller credentials now follow one rule (§5.8): the caller's `Authorization` is never forwarded, for every integration
type, and no per-type caller-credential list remains. The rules' `caller_credentials` field is gone from
`catalogue.json` and `e8.schema.json`; the vectors in `vectors/caller_credentials.json` test the type-neutral method
overrides only, and a GitLab credential name such as `private_token` passes like any other name. Re-pin
`catalogue.json`, `e8.schema.json` and `vectors/caller_credentials.json`.

2026-11-26 (S1-21, GitHub provider): `catalogue.json` gained the `github` rule (git globs first, then `api/**`),
`vectors.schema.json` gained the optional `prefixed` object on URL settings, `vectors/url.json` gained GitHub cases and
the GitHub-URL git setting in `vectors/c73.json` is now expected to read, so re-pin `catalogue.json`,
`schemas/v1/vectors.schema.json`, `vectors/c73.json` and `vectors/url.json`.

2026-11-26 (S1-23a, host addresses): `vectors/url.json` addresses the `/i/` route by `<host[:port]>/<path>` (the
real address without scheme) instead of `<setting id>/<rest>`; a `/i/<setting id>/` path is `no_integration`, and a
GitHub API path is served only at the API address (`api.github.com/…` or `<ghe>/api/v3/…`). Re-pin
`vectors/url.json`.

2026-11-26 (S1-23a, rule kinds): every E8 rule carries a required `kind` (`credential`, `approval` or `allow`); the
four shipped rules are `credential`. An `allow` row has an https `upstream` with no userinfo, and its path entries
carry no `format` (not even `none`); the other kinds have no `upstream` and a `format` on every entry. The route class
`mirror` is gone (`upstream_base` only on `llm` routes), and two `allow` rows at the same address prefix are refused.
The rule objects in `vectors/c73.json` carry `kind` too. Re-pin `catalogue.json`, `schemas/v1/e8.schema.json` and
`vectors/c73.json`.

2026-11-26 (S1-23a, decision model): every E5 answer carries an explicit answer `kind` (`allow`, `allow+credential`,
`approval_required`, `deny`), and the `/i/` route is addressed by the real host. Re-pin `catalogue.json`,
`e5.schema.json`, `e8.schema.json`, the vectors (`url.json` host addressing) and `index.json`. The vendored E4 schema is
re-pinned after the runtime's add-only description commit; it is not edited here.

2026-11-26 (S1-23b, registry row): `catalogue.json` gained the `npm-registry` rule, an `allow` row with upstream
`https://registry.npmjs.org`, and `e8.schema.json` gained the optional rule field `mirror` (a package manager name,
only on `allow` rows). Re-pin `catalogue.json`, `schemas/v1/e8.schema.json`, the vectors and `index.json` (the content
of the vectors and of `index.json` is unchanged).

2026-12-01 (EPMCDME-17754, integration core): the gateway routes and classifies a request through the integration's
core Api (`codemie_integrations`); the catalogue's type rules keep only the credential format of each path class. A
Jira search POST on the exact canonical path (`rest/api/(<digits>|latest)/search` and `…/search/jql`) is now a read,
so four `vectors/c73.json` cases flip to `read` (`jira search post`, `jira search jql post`, `jira-cloud search post`,
`jira-cloud search jql post`). The gateway's raw-HTTP hardening cases moved out of `c73` into the new
`vectors/hardening.json` (same case shape, `vectors.schema.json#/$defs/c73`): dot-segment escapes, method overrides in
a header or the query, partial-body reads (a type-rule or search read on a partly read body is a write;
git-upload-pack stays a read) and escaped final segments (a git read or push, or a search POST, whose raw path held
a percent-escape is a write). `c73` keeps the type and route cases. Re-pin `vectors/c73.json` and
`vectors/hardening.json`.

2026-12-01 (EPMCDME-17754, release side): the integration's core Api plans the credential, and the allow carries the
plan's one `Authorization` header. The catalogue's type rules (`gitlab`, `github`, `jira`, `jira-cloud`) and every
per-path `format` are gone: `catalogue.json` keeps the routes, the `allow` rows and `method_overrides`;
`e8.schema.json` drops `credential_format` and the path `format`; the inline rules of `vectors/c73.json` and
`vectors/hardening.json` drop `format` (expected results unchanged). E5 gains the deny reason `consent_required` (the
integration's OAuth consent is missing; a policy deny, 403) in `e5.schema.json`. Re-pin `catalogue.json`,
`schemas/v1/e5.schema.json`, `schemas/v1/e8.schema.json`, `vectors/c73.json` and `vectors/hardening.json`.

2026-12-02 (public hosts): the catalogue `allow` rows are gone, the `npm-registry` row with them. `catalogue.json` has
no rules; `e8.schema.json` drops the rule kind `allow` and the rule fields `upstream` and `mirror` (kinds `credential`
and `approval` remain). Public hosts are the customer config's `public_host_groups`, read by the backend on every
request. E5 gains the deny reason `public_host_not_allowed` (a public host outside the session's current-phase groups;
a policy deny, 403) in `e5.schema.json`. Re-pin `catalogue.json`, `schemas/v1/e5.schema.json` and
`schemas/v1/e8.schema.json`.

2026-12-14 (EPMCDME-18543, git logic removed): the vendored E4 schema is re-pinned to runtime `d47393b` (contract
identical to `ccc10d6`). `interceptor.git_hosts` is removed; ssh is unsupported and refused at session start. Re-pin
the vendored E4 schema.

## Deployment preconditions

1. No `x-codemie-*` header is in the gateway's `allowedRequestHeaders`.
2. `content-type` is in `allowedRequestHeaders`, so the caller's Content-Type reaches the authz call.
3. The method-override headers are in `allowedRequestHeaders`, so they reach the authz call (C133, AR-1):
   `X-HTTP-Method-Override`, `X-HTTP-Method` and `X-Method-Override` (`method_overrides.headers` in
   `catalogue.json`). The backend denies a request carrying one, or a `_method` parameter, for every integration
   type: the method it classifies is the method the upstream runs. Do not strip them before the authz call; the
   gateway strips them from the upstream request after it (upstream strip list below).
4. The gateway strips `Cookie`, `Proxy-Authorization`, `PRIVATE-TOKEN`, `JOB-TOKEN` and the upstream headers
   `x-codemie-upstream`, `x-codemie-tls` and `x-codemie-path` (the list below). The caller's `Authorization` on `/i/`
   is removed as in precondition 7 of the integration route.
5. Credential headers are never added to `allowedRequestHeaders`.
6. One gateway worker per backend pod: run the backend with `WORKERS=1` and scale with pods. The internal listener
   binds without `SO_REUSEPORT`, so with more workers only the first one to bind serves the gateway, and it carries
   every authorization decision and LLM stream of the pod. Decisions run in two lanes, each with its own bound. The
   integration lane (`INTEGRATION_GATEWAY_MAX_IN_FLIGHT`, default 8) refuses at once: past the bound a decision is
   refused as `unavailable` (503, below). The fast lane serves the addresses on a public host (any group of the
   customer config's `public_host_groups`)
   (`INTEGRATION_GATEWAY_FAST_MAX_IN_FLIGHT`, default 64) and waits briefly for a free slot
   (`INTEGRATION_GATEWAY_FAST_WAIT_MS`, default 200 ms; 0 refuses at once), counted in the decision budget, then
   answers the same 503. An LLM call (`INTEGRATION_GATEWAY_LLM_MAX_IN_FLIGHT`, default 100, the LLM proxy client's
   connection limit) is bounded without waiting; past the bound it answers 503 (overload protection only).
7. The gateway's extAuth timeout for the authorization call is 5 seconds (`EXTAUTH_TIMEOUT_SECONDS` in `decide.py`).
   The backend's decision budget (3 s) plus its commit allowance (1 s) end at least 1 s before it, so an approval is
   never consumed for an answer the gateway already dropped. Do not lower the gateway timeout below 5 s. A decision
   still running at budget plus allowance is cancelled and frees its slot in its lane's bound.
8. The gateway's HTTP extAuth calls `/v1/integration-gateway/authz` with the original request method (the route
   answers `GET`, `HEAD`, `POST`, `PUT`, `PATCH`, `DELETE` and `OPTIONS`): that method is the one classified as read
   or write. An `x-codemie-orig-method` header, if the deployment sets one, must name the same method, or the
   request is denied (`bad_path`). For a write the body goes on the authorization call; an approval is bound to
   its hash only when the gateway marks the body complete (`x-envoy-auth-partial-body: false`), otherwise to the
   method and URL alone.
9. The backend internal listener loads its mTLS files (`INTEGRATION_GATEWAY_TLS_BUNDLE_PATH`,
   `INTEGRATION_GATEWAY_CLIENT_CA_PATH`) once, at start: rotating them needs a backend pod restart, for example a
   reloader annotation on the deployment that watches the mounted secret.
10. Before the payload cleanup (slice B) is enabled, the config must be in place: `registry.npmjs.org`,
   `pypi.org` and `files.pythonhosted.org` are in the customer config's `public_host_groups`, and the agent
   setup and work groups (`public_hosts.setup`, `public_hosts.work`) reference those groups. Otherwise npm and PyPI
   in new sessions get `403` (`public_host_not_allowed`).

## Unavailable answers (503)

Only a policy deny is a `403`. Every failure that is not a policy decision answers `503` (AR-2): `unavailable` when
the integration lane's bound (`INTEGRATION_GATEWAY_MAX_IN_FLIGHT`) is full, when the decision outlives its budget, or
when the strict audit write of an allow fails; `internal` when a step raised, a credential cannot be delivered in its
format, or the approval claim of an allow fails to commit.

The fast lane adds two causes of `unavailable`: no slot of the fast lane frees within its wait, or the audit row of the
answer, a deny's included, is not committed. Every fast-lane answer follows the commit of its batched audit row (queue
of 1000 rows, flushed every 50 ms or 100 rows), so the answer is `503` when the queue is full or the flush fails or
hangs.

The answer is `503` with `Retry-After: 1` (seconds), `Cache-Control: no-store` and the usual deny body
(`"reason":"unavailable"` or `"reason":"internal"`, or one text line on a git-protocol path); it never carries
`Authorization` or the upstream headers, and an approval is not consumed for it. The gateway passes it to the caller as
is; a client may retry after the given delay. A policy deny, including a push waiting for approval
(`approval_required`), stays `403`; the exception is that a fast-lane deny whose audit row is not committed answers
`503`. `e5.schema.json` gained the `unavailable` reason, so re-pin it.

`X-Tool-Call-Id` is forwarded to authz only and stripped upstream. It names the agent tool call a request belongs to
(at most 128 chars of `[A-Za-z0-9._:-]`): the adapter reads it once and puts a valid, single value in the optional E5
`tool_call_id`; an absent, repeated or malformed value leaves it out. `e5.schema.json` gained the optional
`tool_call_id`, so re-pin it.

## LLM listener (`a-llm`)

The catalogue's `llm` route sends the gateway's LLM listener to the backend's internal listener at
`/v1/integration-gateway/llm/`, never to an LLM directly. The backend checks the caller (a revoked session gets 401),
applies the user's budget and attribution, and calls its own LLM upstream. Preconditions:

1. The gateway reaches the backend internal listener over mutual TLS and presents the gateway client certificate
   (the one signed by `INTEGRATION_GATEWAY_CLIENT_CA_PATH`), as for the authorization call.
2. The caller's `Authorization: Bearer <token>` header (audience `codemie-llm`) is forwarded unchanged; the route's
   format is `none`, so the gateway adds no credential of its own.
3. The `upstream_base` host and port in `catalogue.json` (`codemie.codemie.svc.cluster.local:8443`)
   are a DevOps-supplied deployment value: a placeholder for the stand, to be confirmed by DevOps. Set them to the
   deployment's backend service name and the backend's `INTEGRATION_GATEWAY_LISTENER_PORT`.

`INTEGRATION_GATEWAY_CALLER_CA_PATH` is a PEM CA bundle the backend trusts when it fetches the caller issuers'
discovery documents and JWKS (`INTEGRATION_GATEWAY_CALLER_ISSUERS`), for an issuer whose certificate a private CA
signs. The file replaces the default roots: with it set, only its certificates are trusted, so an operator mixing
public and private issuers must put both sets of roots in it. Empty keeps the default trust store. The file is read
once when the listener starts; a rotated CA needs a restart. A missing, unreadable or non-PEM file keeps the listener
stopped, and the log names `setting=INTEGRATION_GATEWAY_CALLER_CA_PATH`, never the path or the content. The CA is one
for all caller issuers: a per-issuer `ca_path` key is not supported and is rejected as an unknown key.

## Answer kinds

The authz answer (E5) carries an explicit `kind`:

- `allow` - the request goes upstream with no credential from the backend (a public host).
- `allow+credential` - the request goes upstream with the integration's credential in `Authorization`.
- `approval_required` - a request waits for the user's approval (`403`): a write, or a read the session's policy asks of.
- `deny` - a policy deny (`403`).

Catalogue rules have a kind too: `credential` or `approval`. The session's tool-call policy decides whether a
request asks: a read under `ASK_FOR_APPROVAL` is `approval_required` (approval kind `http_read`), and reads under
`APPROVE_FOR_ME` and `AUTO_APPROVE` pass ungated; in the setup phase a write is `write_denied` and a read passes (the
policy is not applied). An `approval` rule treats every request as a write; a public host serves GET and HEAD, which
ask only under `ASK_FOR_APPROVAL`.

## Integration route (`/i/`, C114)

`<gateway>/i/<host>[:port]/<path as in the real address>` on listener `a-int` reaches the upstream the authorization
answer selected. The address is the real one without scheme and without an integration id; the backend matches it by
the longest prefix on a segment boundary. The GitHub API is served at `api.github.com/` or `<ghe>/api/v3/`. The path
`/i/<setting id>/` is no longer accepted. The backend alone decides where a request may go: the session's
integration set plus the URL suitability check, as for platform assistants. Duplicate address prefixes are refused when
a setting is saved and when a session starts. The points below are DevOps preconditions; no backend code enforces them:

1. agentgateway runs extAuth on listener `a-int` in phase `PreRouting`, so the authorization answer is applied before
   the route picks its backend.
2. `/i/` takes the upstream, TLS and path only from the authorization answer: `x-codemie-upstream` (host:port),
   `x-codemie-tls` (`true` or `false`) and `x-codemie-path` (base path, rest and raw query). The allow applies the
   three as overwrite (set), not append, and the gateway strips any caller-sent `x-codemie-upstream`,
   `x-codemie-tls` or `x-codemie-path` (strip list below), so no caller copy survives to routing.
3. A NetworkPolicy on the gateway pods is the backstop: it blocks the internal, link-local and cloud metadata ranges
   (`169.254.0.0/16`, `fe80::/10`, `169.254.169.254`) and allows the backend. Host limits are left to the allowlist
   (precondition 4) or an FQDN egress policy where the CNI supports one.
4. The allowlist on `x-codemie-upstream` is mandatory. It holds the integration hosts in use (for GitHub `github.com`,
   `api.github.com` and each GitHub Enterprise Server host) plus the hosts of the customer config's
   `public_host_groups` (for an npm group, `registry.npmjs.org:443`). It excludes the backend's internal listener and the gateway itself. Limiting egress to
   named hosts is this allowlist's job, or an FQDN egress policy where the CNI supports one. DevOps of the runtime repo
   adds a host before an integration on it is used. The backend does not link its settings to the allowlist, so a
   missing host produces an `allow`/`release` audit row and a used-up approval for a request the gateway then refused.
5. The dynamic `/i/` backend never presents the listener client certificate (the one the gateway uses towards the
   backend internal listener).
6. Upstream TLS (`x-codemie-tls: true`) is verified against the `x-codemie-upstream` host.
7. The gateway removes the caller's `Authorization` on `/i/` by `jwtAuthentication` with `preserveToken: false`,
   before extAuth; the authz answer then sets its own. For `Authorization` the order is: after
   `x-codemie-caller-token` is set, before the authz answer's headers are applied. That is, the caller token comes from
   the verified JWT, and the caller's header is gone before the answer sets one. The route policy removes
   `PRIVATE-TOKEN`, `JOB-TOKEN`, `Cookie` and `Proxy-Authorization`. Never `remove` for `Authorization`: it would delete
   the integration's token. The integration's credential is injected as before, and only an `allow+credential` answer's
   `Authorization` reaches the upstream; a deny forwards nothing.
8. Deploy: stop the sandbox sessions before deploying. There is no dual-format acceptance of `/i/<setting id>/`; a
   session started before the deploy addresses the old form and is refused.

### GitHub rule

The catalogue's `github` rule serves the git globs `**/info/refs`, `**/git-upload-pack` and `**/git-receive-pack`
(class git, format basic: the username is the token name, else `oauth2`) at the git address, for github.com
`github.com/<owner>/<repo>.git/…` and for GitHub Enterprise Server `<ghe>/<owner>/<repo>.git/…`. The API (class api,
format bearer) is a separate address: `api.github.com/…` for github.com and `<ghe>/api/v3/…` for GitHub Enterprise
Server, with the path as in the real API address. The API has no path prefix on the git address, so a repo or org named
`api` stays on the git host. The upstream is resolved once, so the approval binding, the preview, the audit row and
`x-codemie-upstream`/`x-codemie-path` agree. `*.ghe.com` hosts (GitHub Enterprise Cloud) are `no_integration`, as are
GitHub OAuth settings. A GitHub App setting is routed and classified like a PAT one, but its credential is refused at
release (`no_integration`). The core Api checks the git globs first at the API address too, so a git-looking API path
(`api.github.com/<…>/info/refs`) is class git (format basic).

The optional `prefixed` object of a `url_setting` in `vectors/url.json` (`segment`, `scheme`, `host`, `port`,
`base_path`) pins the resolved upstream of a prefixed address.

### Public hosts

An admin defines named groups of public hosts in the customer config (`public_host_groups`: `id`, `label`, `hosts`;
each host a lower-case name with an optional `:port`). An assistant picks group ids per phase (`public_hosts.setup`,
`public_hosts.work`); the session snapshots the ids at start, and the backend resolves them to hosts on every request,
so an admin edit applies to running sessions and a removed group closes at once. A host in any group runs on the fast
lane and is reserved whole: no integration is matched on it. A request to it is served only when the host is in the
session's current-phase groups (else `public_host_not_allowed`), adds no credential, serves `GET` and `HEAD` only
(another method is refused as `write_denied`) and writes an audit row; it adds no event to the session's chat.

A session whose groups hold `registry.npmjs.org` gets an npm mirror at `<gateway>/i/registry.npmjs.org/` in its egress
(the only package manager mapped, until the sandbox reverse proxy lands).

- The `/i/` route applies no response transformation: registry metadata, `dist.tarball` included, reaches npm byte for
  byte.
- The gateway has no catch-all route besides `/i/`, so a request outside `/i/<public host>/` on the gateway host is
  refused, never routed elsewhere.
- `npm audit` is unavailable through the mirror (GET and HEAD only; a POST would also send the dependency tree
  outside); the runtime sets `audit=false` in npmrc.
- Every public host is on the mandatory allowlist (precondition 4), and the NetworkPolicy (precondition 3) stays.

### DevOps example for `/i/`

An outline of the settings above, not a complete or applied manifest. Names in `<…>` are the deployment's. Check each
field's place against the gateway's resource reference for the deployed version, and verify the routing on a stand
before use.

```yaml
# Caller identity and the authorization call, before route selection.
apiVersion: agentgateway.dev/v1alpha1
kind: AgentgatewayPolicy
metadata: {name: integration-authz}
spec:
  targetRefs: [{group: gateway.networking.k8s.io, kind: Gateway, name: <a-int gateway>}]
  traffic:
    phase: PreRouting
    jwtAuthentication:
      mode: Strict
      preserveToken: false  # removes the caller's Authorization before extAuth
      # providers: the platform's issuer and JWKS, audience codemie-integrations
    extAuth:
      backendRef: {group: agentgateway.dev, kind: AgentgatewayBackend, name: <backend internal listener>}
      failureMode: FailClosed
      forwardBody: {maxSize: 8192}
      # HTTP call to /v1/integration-gateway/authz with the original method, no cache.
      # Added request headers: x-codemie-caller-token (from the verified JWT, jwt.rawToken.unredacted()),
      #   x-codemie-route (the route id, i), x-codemie-orig-path (path and query).
      # allowedRequestHeaders: x-request-id, traceparent, content-type, x-tool-call-id,
      #   x-http-method-override, x-http-method, x-method-override
      # allowedResponseHeaders, set not append: authorization, x-codemie-upstream, x-codemie-tls, x-codemie-path
      # Request timeout 5 s and the gateway client certificate: on the backendRef above.
---
# The /i/ route and the upstream allowlist: one exact match per allowed host. An unlisted host matches no rule.
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata: {name: integration}
spec:
  parentRefs: [{name: <a-int gateway>}]
  rules:
  - matches:
    - path: {type: PathPrefix, value: /i/}
      headers:
      - {name: x-codemie-tls, value: "true"}
      - {name: x-codemie-upstream, value: "registry.npmjs.org:443"}
    - path: {type: PathPrefix, value: /i/}
      headers:
      - {name: x-codemie-tls, value: "true"}
      - {name: x-codemie-upstream, value: "api.github.com:443"}
    filters:
    - type: RequestHeaderModifier
      requestHeaderModifier:
        remove:
        - PRIVATE-TOKEN
        - JOB-TOKEN
        - Cookie
        - Proxy-Authorization
        - x-codemie-caller-token
        - X-HTTP-Method-Override
        - X-HTTP-Method
        - X-Method-Override
        - X-Tool-Call-Id
    backendRefs: [{group: agentgateway.dev, kind: AgentgatewayBackend, name: integration-tls}]
  # A route-level transformation (not shown) sets :authority, :scheme and :path from x-codemie-upstream,
  # x-codemie-tls and x-codemie-path and removes the three. It never writes Authorization. No response transformation.
---
# Dynamic upstream over TLS, verified against the target host. No client certificate.
apiVersion: agentgateway.dev/v1alpha1
kind: AgentgatewayBackend
metadata: {name: integration-tls}
spec:
  dynamicForwardProxy: {}
  policies:
    tls: {}  # system roots
---
# Egress backstop on the gateway pods.
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: integration-gateway-egress}
spec:
  podSelector: {matchLabels: {app: <gateway>}}
  policyTypes: [Egress]
  egress:
  - to:
    - ipBlock:
        cidr: 0.0.0.0/0
        # Add the cluster's other internal ranges, and a ports entry for each other upstream port in use.
        except: [10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16]
    ports: [{protocol: TCP, port: 443}]
  - to:
    - podSelector: {matchLabels: {app: <backend>}}
    ports: [{protocol: TCP, port: 8443}]  # INTEGRATION_GATEWAY_LISTENER_PORT
  # Also allow what the gateway itself needs (DNS, its controller). With no IPv6 rule, IPv6 egress stays denied.
```

TLS profile: one TLS profile per backend. The backend above verifies with system roots, and public hosts need public CA
roots. A host behind an internal CA needs a backend of its own, and a plain upstream (`x-codemie-tls: false`) a backend
without `tls`; each gets its own route rule.

### Provider and URL rule

A git setting's stored `provider` (`gitlab` or `github`; any other value is rejected with 422) decides its
integration type. A setting without `provider` falls back to the URL rule: its URL must contain a
`GITLAB_IDENTIFIERS` substring (GitLab) or be a GitHub URL. Otherwise it is `no_integration`; set `provider` on the
setting, or `GITLAB_IDENTIFIERS` for a self-hosted GitLab.

## Alerts field names

The alerts body carries the sandbox fields as `sandbox_provider`, `sandbox_scope` and `sandbox_name`. Deploy the
backend first, then the forwarder: the backend ignores the previous field names, so an alert sent with them loses
those attributes.

## Strip list

The method-override names have one owner, `catalogue.json` (`method_overrides`). They are not in this list: they
reach the authz call through `allowedRequestHeaders` (precondition 3), and the backend denies a request carrying one
as `bad_path`. The caller's `Authorization` on `/i/` is removed too, but it is not an entry below:
`jwtAuthentication` with `preserveToken: false` removes it before extAuth, and the authz answer then sets its own
(integration route, precondition 7).
Strip:

- `Cookie`
- `Proxy-Authorization`
- `PRIVATE-TOKEN`
- `JOB-TOKEN`
- `x-codemie-upstream`
- `x-codemie-tls`
- `x-codemie-path`

## Upstream strip list

Defence in depth for the method-override headers (`method_overrides.headers` in `catalogue.json`): the gateway strips
them from the upstream request after the authz call, never before it, so a deployment whose `allowedRequestHeaders`
misses one still sends no override upstream. The backend deny stays the rule; the `_method` parameter has no
gateway strip and is denied by the backend alone. `x-codemie-caller-token` is stripped on the same leg, so the caller
token does not reach an upstream. Strip on the upstream leg:

- `X-HTTP-Method-Override`
- `X-HTTP-Method`
- `X-Method-Override`
- `x-codemie-caller-token`
