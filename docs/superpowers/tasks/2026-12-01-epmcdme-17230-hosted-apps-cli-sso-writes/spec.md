# EPMCDME-17230 — Accept CodeMie Code SSO writes to hosted apps

## Intent

When CodeMie Code signs in with SSO, it sends session cookies without an `Origin` header. `guard_mutation` (`src/codemie/rest_api/security/hosted_applications.py:90-116`) lets a cookie-borne write through only when it comes from the UI origin and carries Sec-Fetch-* headers (`:111-116`). Every hosted write from the CLI therefore fails with 403 `CSRF_REJECTED`. This change lets CodeMie Code's SSO writes through and keeps everything the guard does for browsers.

## What the guard is for

The guard stops a browser from being tricked into writing with the user's cookies, which is CSRF. It does not decide who may do what. Identity is recorded at authentication (`core/hosted_applications/identity.py:220-251`). A write without a verified identity is refused in `HostedRepository.transaction` (`repository/hosted_applications/repository.py:303-330`), and manager and admin rights are checked in the services. A non-browser client that holds the cookie can already send the UI `Origin` and Sec-Fetch-* headers itself. Bearer-only clients already pass on every guarded route (`:107-110`). For these reasons the new rule applies to all 24 routes behind the `mutation` dependency (`rest_api/routers/hosted_applications.py:84-93`).

## Design

`guard_mutation` gets one new pass. It runs after the duplicate-header and content-type checks and before the browser rule. A request passes when all of these hold:

1. it carries a non-empty `Cookie` header, with any cookie name (an empty one counts as absent, as the Bearer rule reads it at `:105-107`);
2. it has no `Origin` header (a header that is present counts, even when it is empty or `null`);
3. it has no `Sec-Fetch-Site` header (a present header counts here too);
4. it has exactly one `X-CodeMie-Client` header (`core/constants.py:46`), whose value is exactly `codemie-cli`, held in a new constant beside the header name. `CODEMIE_CLI` (`:38`) holds `codemie_cli` and is not this value.

`Origin` and `Sec-Fetch-Site` are read by the presence of the header name in `request.scope["headers"]`, not through the `origin` variable at `:106`, which is falsy for an empty value. The Bearer rule keeps its own reading.

An `Authorization` header may come with the cookie, because an ingress may inject one. The identity layer resolves any ambiguity (`rest_api/security/user_providers/persistent.py:50-73`).

Every other request falls through to the existing rules unchanged. A request with no cookie and no `Origin` still needs `Authorization: Bearer`. Any other request must have its `Origin` in `ui_origins` and valid Sec-Fetch-Site/Mode headers. `x-codemie-client` joins the duplicate-critical-header set. Refusals keep 403 `CSRF_REJECTED` and the `UNVERIFIED_REQUEST` constant, whose text changes from "The browser request could not be verified" (`:32`) to "The request could not be verified"; codemie-ui does not read it. Each guard refusal logs one line with the rule it was judged by (bearer, cli, browser) and one fixed reason (duplicate, content_type, origin_present, sec_fetch_site_present, marker_missing, marker_mismatch, origin_mismatch, fetch_metadata), never a header value. Today a `HostedApplicationError` below 500 is not logged (`hosted_apps_gateway/management.py:139-140`).

### Why a browser cannot produce this request

- **Origin.** Under the Fetch standard, browsers attach `Origin` to every request whose method is not GET or HEAD. That covers same-origin requests, cross-origin requests and form posts; sandboxed and opaque contexts send `null`. `Origin` is a forbidden header, so page script can neither set it nor remove it. Every browser write therefore reaches the browser rule.
- **Sec-Fetch-Site.** This is also a forbidden header (it has the `Sec-` prefix). Browsers that support Fetch Metadata set it on every request to HTTPS or localhost. It is the second signal, not the first: on plain HTTP, browsers send no Sec-Fetch-* headers at all.
- **Marker and content type.** Neither `X-CodeMie-Client` nor the exact content types the guard demands (JSON, octet-stream, PNG/JPEG/WebP) are CORS-safelisted. A cross-origin request that carries them needs a preflight, and only `WEBAPP_CORS` origins pass it (`rest_api/main.py:1481-1484, 1944-1951`). HTML forms and no-cors fetches cannot send them. The origins CORS does allow (FRONTEND_URL, and localhost:3000 outside local) still send `Origin`, so the browser rule decides for them, and localhost:3000 is refused as today.
- **Hosted-app pages.** They live on a separate registrable domain (`core/hosted_applications/settings.py:277-279`). Their `Origin` is the `v-` origin, which is refused (`tests/codemie/core/hosted_applications/test_csrf.py:61`). The auth cookie defaults to SameSite=lax (`configs/config.py:389-393`).

The proof that AC3 asks for is therefore the shape of the request. A request that claims to be CodeMie Code is refused if it also carries `Origin` or `Sec-Fetch-Site`, or if the marker does not match exactly.

## Acceptance criteria

- AC1: A hosted write passes the guard on any `mutation` route when it carries a cookie, has no `Origin`, has no `Sec-Fetch-Site`, and has one `X-CodeMie-Client: codemie-cli` header. It then runs under the recorded verified identity, as a UI write does (ticket AC1).
- AC2: A request with any `Origin` (the UI, a `v-` hosted origin, localhost:3000, an attacker's origin, `null`, or an empty value) gets exactly the current outcome, whether or not it carries the marker, apart from the duplicated-marker 403 of AC5 (ticket AC2).
- AC3: A cookie request without `Origin` gets 403 `CSRF_REJECTED` when the marker is missing, has another value or is empty, or when `Sec-Fetch-Site` is present (ticket AC3).
- AC4: A request that passes the CLI rule of AC1 is refused as today when it comes from an external user, has no verified identity or someone else's, or carries an `x-bind-key` or `user-id` header (ticket AC4).
- AC5: A duplicated critical header, now including `x-codemie-client`, gets 403. A content type that is not exact gets 415. The Bearer-only rule is unchanged, apart from the duplicated-marker 403 of AC5.
- AC6: `docs/hosted-applications/architecture.md` (`:84, 114, 742, 758, 898`) and `docs/superpowers/specs/2026-11-06-EPMCDME-15659-hosted-apps-design.md` (`:484, 633-634, 904`) describe the CodeMie Code write path, why a browser cannot take it, and how it differs from a browser request (ticket AC5). Both also state:
  - the two non-browser shapes the guard admits: Bearer without a cookie (CodeMie Code token login, SDK token clients such as the Python SDK's hosted-apps service, `codemie-sdk/sdk/codemie-python/src/codemie_sdk/services/hosted_application.py`) and a cookie with the marker and no browser headers (CodeMie Code SSO login); neither is "the" CLI path;
  - the deployment preconditions: every hop between a browser and the API forwards `Origin` and `Sec-Fetch-Site` unchanged for every origin and lets CORS preflights reach the API; `Origin`, not SameSite, refuses hosted-app pages and other sites, since `_oauth2_proxy*` cookies take oauth2-proxy's own SameSite setting;
  - the sign-out precondition of D2 (§ Assumptions and risks); the design spec's statement that sign-out ends `platform_jwt` sessions through the per-principal cutoff (`:618-622`) is corrected to it;
  - in local mode, a UI sign-out tombstones the sid binding of the token the CLI holds (`service/hosted_applications/launch.py:400-430`), so CodeMie Code's next hosted write gets 401 `AUTHENTICATION_REQUIRED` until it signs in again.
- AC7: The unit tests cover every AC above, negative cases included. They follow the raw-`Request` pattern in `test_csrf.py` and the `TestClient` router tests. The CLI-pass and browser-refused cases also run on at least one route the ticket does not name, such as admin security or share. The AC4 cases run through `TestClient` with a request in the AC1 shape. One test sends an empty `Origin` on the CLI path and on the Bearer path, and one sends an empty `Cookie` with the marker.
- AC8: Every guard refusal logs one line with its rule and reason and no header value, and the `CSRF_REJECTED` message names no browser; a unit test checks both.

## Non-goals

- No change to CSRF protection or authentication outside hosted apps (ticket NG1).
- No change to CodeMie Code's token (JWT) login. The Bearer-only rule is untouched, apart from the duplicated-marker 403 of AC5 (ticket NG2).
- No cryptographic client attestation and no secret held by the CLI.
- No change to identity recording, the user providers, CORS, cookie settings or the CLI login handoff (`rest_api/routers/auth.py:34-67`).
- No client change in this task. Making codemie-sdk and CodeMie Code send the marker belongs to the sibling sub-task. Clients send the marker only on hosted-app management requests (the `/v1/hosted-applications` write routes), not as a default header on every SDK request, so analytics labels of other requests do not change. Per parent NG1, CodeMie Code adds no share, share-link, publish or cover commands: this change widens what the backend accepts, not what the CLI offers.
- No new error code and no separate on/off setting.
- No refusal of CLI writes from sign-ins without a verified `sid`; D2's sign-out precondition is documented instead.

## Decisions

- The design relies on a request shape browsers cannot produce rather than on a cryptographic client proof. A CLI is a public client, so any secret it ships can be extracted, and someone who holds the cookies outside a browser already holds the session.
- It reuses `X-CodeMie-Client` instead of adding a new dedicated header: it is the one existing first-party client label, CodeMie Code already sends it, and clients learn no new header. — user, answers AR-2
- It accepts only the exact value `codemie-cli`, held in one constant in `core/constants.py`, not any `X-CodeMie-Client` value. — user, answers AR-2
- The value `codemie-cli` is frozen for this purpose rather than following later renames of CodeMie Code's client label, because a rename would refuse hosted writes from released clients. — user, answers AR-2
- Clients send the marker only on hosted-app management requests, not as a default header on every SDK request. — user, answers AR-2
- `Origin` and `Sec-Fetch-Site` are checked by presence, not by whether they hold a value, so an empty value or `null` counts as present.
- An empty `Cookie` header counts as absent on the CLI path, as in the Bearer rule, rather than as present.
- Only `Sec-Fetch-Site` must be absent, not every Sec-Fetch-* header. Browsers always send it alongside the other fetch-metadata headers.
- `x-codemie-client` joins the duplicate-critical-header set.
- `Authorization` may come with the cookie on the CLI path; the path does not require cookie-only requests.
- Refusals on the CLI path reuse `CSRF_REJECTED` / `UNVERIFIED_REQUEST` instead of a new error code.
- The `UNVERIFIED_REQUEST` text names no browser, over keeping "The browser request could not be verified".
- Each guard refusal logs one fixed-cardinality line with rule and reason, over leaving these 4xx refusals unlogged.
- There is no separate configuration switch. The hosted feature flag or a revert turns the path off.
- All 24 `mutation` routes get the CLI path, not only the 9 deploy routes the ticket names. — user
- CLI SSO writes are accepted for hosted apps without weakening browser CSRF protection. — user (ticket D1)
- Keycloak without JWKS relies on the identity binding that exists today. — user (ticket D2)
- D2 is kept with its sign-out consequence (§ Assumptions and risks), over refusing CLI writes from sign-ins without a verified `sid`. — user, answers AR-1

## Assumptions and risks

- The CLI's HTTP stack (codemie-sdk axios, `sdk/codemie-nodejs/src/utils/http.ts:37-46`) is assumed to send no `Origin` and no `Sec-Fetch-Site`. This is unverified; the end-to-end run against a local backend and CLI settles it.
- Today `codemie sdk` writes send no marker, so they stay refused until the sibling sub-task adds it.
- For non-local IdPs, whether a write gets a verified identity depends on what the ingress or oauth2-proxy forwards, which varies per deployment. Keycloak without JWKS binds an unsigned token by its digest only (D2).
- Sign-out without JWKS is a deployment precondition (D2, accepted by the user). On deployments that sign in through Keycloak, OIDC or Entra ID without JWKS, a UI sign-out ends CodeMie Code's hosted writes only when oauth2-proxy ends the session on the server (a server-side session store, or a refresh that fails after IdP end-session). Otherwise the CLI's copied cookie keeps working, as it already does for other CodeMie API calls. The API does not refuse it: the login handoff copies the browser's `_oauth2_proxy*` cookies (`rest_api/routers/auth.py:58-64`), a sign-out without `sid` sets the cutoff to now + 5 s (`service/hosted_applications/launch.py:392-393`), and a `platform_jwt` identity takes `issued_at` from each request (`core/hosted_applications/identity.py:166-172`). `jwks` tokens without `sid` behave the same once the ingress refreshes them; tokens with a `sid` stay refused. Whether each supported oauth2-proxy setup ends the session is unverified (sign out in the UI, wait 10 s, run one CLI hosted write).
- A Bearer client or intermediary that sends `X-CodeMie-Client` twice is now refused before the Bearer rule (AC5). None is known; the refusal log line shows any.

## Left to the builder

How the new pass is structured inside `guard_mutation`, the name of the value constant, the log level and how each refusal maps to a reason, test names and fixtures, and the wording of the doc changes.
