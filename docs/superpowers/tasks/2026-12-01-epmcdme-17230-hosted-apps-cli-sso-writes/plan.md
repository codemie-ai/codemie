# EPMCDME-17230 CodeMie Code SSO Hosted Writes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `guard_mutation` admits a cookie write that has no `Origin`, no `Sec-Fetch-Site` and one `X-CodeMie-Client: codemie-cli`, keeps every browser outcome, and logs each refusal with a rule and a reason.

**Architecture:** One new branch in `guard_mutation` (`src/codemie/rest_api/security/hosted_applications.py:90-116`), between the Bearer rule and the browser rule. Identity recording, `hosted_actor` and `HostedRepository.transaction` do not change. The tests only exercise them.

**Tech Stack:** Python 3.12, FastAPI/Starlette, pytest. **Spec:** `spec.md` beside this file.

Tests run with `PY=~/Library/Caches/pypoetry/virtualenvs/codemie-MwrrFDvB-py3.12/bin/python; $PY -m pytest <paths> -q`. There are no commit steps: commits follow the calling flow and the repository's convention.

## Global Constraints

- The marker value is exactly `codemie-cli`. It goes in the new `CODEMIE_CLI_CLIENT_VALUE`, beside `HEADER_CODEMIE_CLIENT` (`core/constants.py:46`). Not `CODEMIE_CLI` (`:38`).
- Refusals stay 403 `CSRF_REJECTED` and 415 `UNSUPPORTED_MEDIA_TYPE`. No new error code and no config switch. `UNVERIFIED_REQUEST` (`:32`) becomes `"The request could not be verified"`.
- On the CLI path, `Origin` and `Sec-Fetch-Site` count when their name is in `request.scope["headers"]`, whatever the value. `Cookie` counts only when it is non-empty. The Bearer rule keeps its reading of the values (`:105-110`).
- Do not touch `authenticate`, the user providers, identity recording, CORS, cookies or `routers/auth.py` (NG1, Non-goals).
- Log lines carry the rule and reason, never a header value. Use the `codemie.configs.logger` logger. caplog cannot see it, so tests patch `codemie.rest_api.security.hosted_applications.logger` (`test_identity.py:353-354`).

## Review Focus

1. Node fetch sends `Sec-Fetch-Mode` without `Sec-Fetch-Site`. The CLI shape must still pass (Task 1).
2. A non-local IdP cookie (`_oauth2_proxy=…`) passes as `codemie_access_token` does (Task 1).
3. An ingress may inject `Authorization: Bearer` next to the cookie and the marker. That request passes. Without the marker it stays refused (`test_csrf.py:80-91`) (Task 1).
4. Near-miss markers get 403: `codemie_cli`, `Codemie-CLI`, `codemie-cli ` with a trailing space, and an empty value (Task 1).
5. On raw-body routes, the CLI shape passes with `application/octet-stream` and `image/png`. A wrong content type still gets 415 (Task 1).

## Negative Constraints

- NG1, and no change to auth, CORS, cookies or the handoff: the change is limited to `guard_mutation` and one constant (Tasks 1-2).
- NG2: the Bearer branch is unchanged. Its only new refusal is a duplicated marker (Task 1).
- No attestation, secret, error code or switch (Task 1).
- No refusal of identities without a `sid`: D2 is documented, not enforced (Task 3).
- The marker must match exactly, not any value (Review Focus 4). Only `Sec-Fetch-Site` must be absent (Review Focus 1).
- The marker is not a default header on every request: Task 3 states the client contract, and no client code changes.

---

### Task 1: CLI SSO pass in `guard_mutation`

Test-first: yes. A CLI-shaped cookie write (no Origin, no Sec-Fetch-Site, marker present) gets 403 `CSRF_REJECTED` today.

**Files:** Modify `src/codemie/core/constants.py:46` and `src/codemie/rest_api/security/hosted_applications.py:94, 105-116`. Test `tests/codemie/core/hosted_applications/test_csrf.py` and `tests/codemie/rest_api/routers/test_hosted_applications_router.py`.

**Interfaces:** Produces `CODEMIE_CLI_CLIENT_VALUE = "codemie-cli"`. The signature of `guard_mutation` is unchanged.

- [ ] **Step 1: Write failing tests in `test_csrf.py`.** Add a `cli(**changes)` helper modelled on `browser()` (`:38-51`), with base headers `Cookie: codemie_access_token=t`, `X-CodeMie-Client: codemie-cli` and `Content-Type: application/json`.
  - `test_cli_sso_shape_passes`, parametrized: the base shape; `Cookie: _oauth2_proxy=abc`; the base plus `Authorization: Bearer t`; the base plus `Sec-Fetch-Mode: cors`; `mime="application/octet-stream"` with that content type; the cover tuple `("image/png", "image/jpeg", "image/webp")` with `image/png`.
  - `test_cli_shape_refused`: each case gets 403 `CSRF_REJECTED`. Marker cases: absent, `other`, `""`, `codemie_cli`, `Codemie-CLI`, `codemie-cli `. Header cases: `Sec-Fetch-Site: none`; `Origin` set to `""`, `null`, `https://attacker.net` or the `v-` origin from `:61`.
  - `test_marker_keeps_origin_outcomes` (AC2): for each Origin in UI, `v-`, attacker, `http://localhost:3000`, `null` and `""`, `browser(Origin=o)` gives the same outcome with and without the marker.
  - `test_empty_cookie_with_marker_is_bearer_rule`: `Cookie: ""` plus the marker gets 403. Adding `Authorization: Bearer t` makes it pass.
  - `test_empty_origin_bearer_path_unchanged`: no cookie, `Origin: ""` and a Bearer token pass.
  - `test_duplicate_marker_refused`: the CLI, browser and Bearer-only shapes, each with the marker sent twice, get 403.
- [ ] **Step 2: Write failing router tests (AC1 shape through `TestClient`).** Override `authenticate` with `def user(request: Request)`. It sets `request.state.hosted_identity` and returns the `User`; the principal, identity and `user_type` are parametrized.
  - `test_cli_sso_write_runs_under_recorded_identity`: on `POST /v1/hosted-applications` (`catalog.create_app`) and on the share route, which the ticket does not name (`POST /v1/hosted-applications/{id}/share`, body `{"user_ids": ["user-2"]}`, `catalog.share`), the response is 2xx and the service's first argument has `.identity` equal to the recorded identity.
  - `test_browser_shaped_writes_refused_on_share`: cookie, marker and `Sec-Fetch-*` with an attacker Origin or a `v-` Origin get 403 `CSRF_REJECTED`, and the service is never awaited.
  - `test_cli_shape_keeps_identity_refusals` (AC4): an external user gets 403 `ACCOUNT_NOT_SUPPORTED`, with the service never awaited. Each of these gets 401 `AUTHENTICATION_REQUIRED`: no identity, an identity of `user-2`, an extra `x-bind-key`, an extra `user-id`. For them the fake `create_app` enters the real `HostedRepository(None, secret=b"s" * 48, quota_bytes=1).transaction(actor.user, actor.identity, write=True)`, which refuses before it opens a session (`repository.py:303-307`).
- [ ] **Step 3: Run** `$PY -m pytest tests/codemie/core/hosted_applications/test_csrf.py tests/codemie/rest_api/routers/test_hosted_applications_router.py -q`. Expected: the pass cases and the duplicate-marker cases fail, and the existing tests pass.
- [ ] **Step 4: Implement.**
  - Add the constant, and add `HEADER_CODEMIE_CLIENT.lower()` to `critical` (`:94`).
  - After the Bearer branch (`:107-110`), when the cookie is non-empty and `"origin"` is not in `names`, refuse if `"sec-fetch-site"` is in `names` or if `request.headers.get(HEADER_CODEMIE_CLIENT) != CODEMIE_CLI_CLIENT_VALUE`. Otherwise `return`.
  - Any request that carries `Origin` falls through to `:111-116` unchanged.
- [ ] **Step 5: Run** the Step 3 command. Expected: all tests pass, including `test_csrf.py:80-91` and router row `:137`.

### Task 2: Refusal reasons, log line and a message that names no browser

Test-first: yes. Today a refusal writes no log line, and its message says "browser".

**Files:** Modify `src/codemie/rest_api/security/hosted_applications.py:32, 90-116`. Test `tests/codemie/core/hosted_applications/test_csrf.py`.

**Interfaces:**
- Consumes Task 1's branches.
- Produces `_refused(rule: GuardRule, reason: GuardReason, *, status: int = 403) -> HostedApplicationError`. It calls `logger.info(f"Hosted mutation refused: rule={rule} reason={reason}")` once and returns the error to raise. For status 415 it returns `UNSUPPORTED_MEDIA_TYPE` with the current message.

```python
GuardRule = Literal["bearer", "cli", "browser"]
GuardReason = Literal["duplicate", "content_type", "origin_present", "sec_fetch_site_present",
                      "marker_missing", "marker_mismatch", "origin_mismatch", "fetch_metadata"]
```

- [ ] **Step 1: Write failing tests.**
  - `test_unverified_request_names_no_browser`: the constant equals `"The request could not be verified"`, and a refusal's `.message` equals it.
  - `test_refusal_logs_rule_and_reason`: one parametrized test.
    - Every case sends the cookie `codemie_access_token=s3cret-value`. It asserts that the patched `logger.info` is called once, that the message contains `rule=<r>` and `reason=<x>`, and that it contains none of `s3cret-value`, `other` and `attacker.net`.
    - Cases for the cli rule: a duplicated marker gives cli/duplicate; `text/plain` gives cli/content_type with 415; a `Sec-Fetch-Site` header gives cli/sec_fetch_site_present; no marker gives cli/marker_missing; the marker `other` gives cli/marker_mismatch; a cookie with the marker and an attacker Origin gives cli/origin_present.
    - Other cases: no cookie, no Origin and no Bearer gives bearer/origin_mismatch; `browser(Origin=attacker)` gives browser/origin_mismatch; `Sec-Fetch-Mode: navigate` gives browser/fetch_metadata.
- [ ] **Step 2: Run** `$PY -m pytest tests/codemie/core/hosted_applications/test_csrf.py -q`. Expected: the new tests fail.
- [ ] **Step 3: Implement.**
  - Work out the shape rule first. It is `bearer` when there is no cookie and the Origin value is falsy, `cli` when the cookie is non-empty and `Origin` is absent, and `browser` otherwise.
  - Duplicate and content-type refusals log under that rule.
  - In the browser branch, a request that carries `X-CodeMie-Client` with an Origin outside `ui_origins` logs cli/origin_present.
  - Send every `raise` through `_refused`, and change the message text.
- [ ] **Step 4: Run** the Task 1 Step 3 command. Expected: all tests pass.

### Task 3: Docs for the CodeMie Code write path (AC6)

Test-first: no. This task changes documentation only.

**Files:** Modify `docs/hosted-applications/architecture.md:84, 114, 742, 758, 898` and `docs/superpowers/specs/2026-11-06-EPMCDME-15659-hosted-apps-design.md:484, 618-622, 633-634, 901, 904`.

- [ ] **Step 1: Update both docs.**
  - The guard admits two non-browser shapes, and neither one is "the" CLI path.
    - Bearer without a cookie: CodeMie Code token login, and SDK token clients such as the Python SDK's hosted service.
    - A cookie with the frozen marker and no `Origin` or `Sec-Fetch-Site`: CodeMie Code SSO.
  - Why no browser can send the second shape (spec § Why a browser cannot produce this request). The client contract: send the marker only on `/v1/hosted-applications` management writes.
  - Deployment preconditions:
    - Every hop forwards `Origin` and `Sec-Fetch-Site` unchanged and lets preflights through.
    - It is `Origin`, not SameSite, that refuses hosted-app pages, because the `_oauth2_proxy*` cookies use oauth2-proxy's own SameSite.
  - D2's sign-out precondition for Keycloak, OIDC and Entra ID without JWKS (spec § Assumptions and risks). Correct `:618-622` and the cutoff clause of `:901` to match it.
  - In local mode, a UI sign-out tombstones the sid of the CLI's token (`launch.py:400-430`). The next CLI write gets 401 `AUTHENTICATION_REQUIRED` until CodeMie Code signs in again.
  - `:898` no longer says FRONTEND_URL is the only origin that may send mutations.
