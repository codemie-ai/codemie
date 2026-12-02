# Spec: LiteLLM integration header access and bypass end user

Intent, background and repro: the approved design
`docs/superpowers/specs/2026-12-01-litellm-integration-header-and-bypass-end-user-design.md`. This spec
restates it as criteria, corrected against the current code (technical analysis, same task dir).

## Problem

- `X-CodeMie-Integration` loads any LiteLLM setting by id and returns it as personal (bypass) credentials,
  with no check of owner, scope, project or global flag (`credentials.py:124-138`).
- Any non-empty header exempts the request from the project requirement (`proxy_router.py:547`,
  `project_validator.py:57-75`).
- Bypass (`proxy_router.py:1081-1094`) names no customer, so LiteLLM takes the client's `metadata.user_id`
  as end user: one budget-less customer per Claude Code session, and the row lands in the personal-budget
  figure (`spend_logs_repository.py:363,389`). `x-litellm-end-user-id` is not in `PROXY_HOP_BY_HOP_HEADERS`
  (`proxy_router.py:141-172`).

## Behaviour

- **Header rule.** The setting whose `id` equals the header value, loaded once by id
  (`search_settings_by_id`), is both the object checked and the source of the credentials; no such row
  means `not_found`. The check never raises (attributes read with `getattr`, as at `:151`). That setting is
  used (as today, `is_personal=True`) only if
  `credential_type == LITE_LLM`, `setting_type == USER`, `user_id ==` requester, and `project_name ==` the
  passed `project_name` (membership-resolved `request_info[PROJECT]`) or `is_global`.
- **Otherwise ignored.** Fall through to the default lookup (`credentials.py:140`, PROJECT skip at `:151`),
  so the result equals sending no header. No error, no admin exception. One WARNING:
  `credential_event=integration_header_ignored reason=<not_found|not_user_scope|not_owned|project_mismatch>`
  (checked in that order) with user id, project and raw header value, no key material.
- **Project requirement.** Exemption removed; no usable project means the standard 400.
- **Bypass body.** Bypass only, on every proxied endpoint: drop `user`, `safety_identifier`,
  `metadata.user_id`, `litellm_metadata.user`, keep the rest. JSON-string `metadata`/`litellm_metadata`:
  parse, remove, re-serialize as a string; unparsable strings untouched. Non-JSON, non-dict or field-free
  bodies pass through byte-identical.
- **Header strip.** Lowercase `x-litellm-end-user-id` joins `PROXY_HOP_BY_HOP_HEADERS` (every request).
- **Dead code.** Delete `_get_integration_api_key` (`proxy_router.py:1344-1378`) and `is_background_consumer`
  (`project_validator.py:57-75`); no other caller in the workspace.

## Acceptance criteria

1. An own USER integration in the request's project is accepted: bypass on its key.
2. An own global USER integration is accepted when the request's project differs.
3. An own non-global USER integration of another project is ignored (`project_mismatch`); the default lookup result is returned.
4. Another user's USER integration is ignored (`not_owned`); default lookup result.
5. A PROJECT integration, including a budget key, is ignored (`not_user_scope`); default lookup result.
6. A nonexistent id is ignored (`not_found`); default lookup result.
7. Each ignored case logs one WARNING with reason, user id, project and raw header value, and no key material.
8. A request with an integration header and no usable project gets the standard 400 "project required".
9. In bypass, the forwarded body has the four end-user fields removed (dict and JSON-string forms), and every other field is intact.
10. In bypass, non-JSON or non-dict bodies, unparsable string metadata, and bodies without the fields are forwarded byte-identical.
11. In normal routing, the forwarded body is byte-identical to the input.
12. A client-supplied `x-litellm-end-user-id` is never forwarded.
13. `_get_integration_api_key` and `is_background_consumer` no longer exist, and neither do their tests.
14. Unit tests cover criteria 1-12 in `tests/enterprise/litellm/test_credentials.py` and `test_proxy_router.py`. These existing tests are updated: the exemption test (`test_proxy_router.py:205-208`), the dead-helper import, patch and class (`:63`, `:974`, `:1175-1246`), the integration-id positive test (`test_credentials.py:590-623`, whose mock lacks `user_id`/`is_global`; the `_setting` helper at `:21-38` gains them), and the `is_background_consumer` tests in `tests/codemie/core/test_project_validator.py`. A unit case covers a by-id lookup that returns a row with another id, or nothing: the result equals the default lookup.
15. Harness (`codemie-test-harness`): the four proxy tests that send `lite_llm_integration.id` (`test_llm_proxy_endpoints.py:128, 171, 214, 334`) use a new USER LiteLLM integration fixture in a harness project created for them only (the existing `create_project` fixture pattern, e.g. `tests/budgets/conftest.py:333`), and send that project as `X-CodeMie-Project`. They skip, not fail, when creating the integration returns 403.
16. Harness: a new negative test in `PROJECT`, where no USER fixture exists, sends a PROJECT integration with an invalid key and expects 200. A 200 shows normal routing: before the fix, bypass on the invalid key returned 401.
17. Harness: `ProxyUtils` can send extra headers from all three senders. `test_lite_llm.py:72` keeps using the unchanged PROJECT `lite_llm_integration` fixture. No ticket keys appear anywhere in the harness.
18. Local check with the local LiteLLM: an own-integration bypass request carrying `metadata.user_id` leaves `end_user` empty in LiteLLM's spend log and `'N/A'` in `codemie.litellm_spend_logs`, adds no LiteLLM end-user row, and is not counted by `_personal_predicate`.

## Non-goals

- Direct calls to LiteLLM outside CodeMie.
- Rewriting historical ledger rows or LiteLLM customers.
- CLI changes (clearing stale saved integration ids in `codemie-code`).
- Spend-log `failure` rows that lack the identity note.
- Changing what the UI or `/v1/settings/user/available` lists.
- Changing normal routing or the customer names CodeMie sends there.
- Naming any CodeMie customer (personal, member or neutral) on bypass requests.
- Any schema, model or migration change.
- A metric for ignored headers.

## Decisions

- Accept only the requester's own USER integration (same project or global) over also allowing PROJECT integrations with membership checks — which integrations may the header select — user
- No admin exception over exempting admins — who the rule applies to — user
- Ignore a disallowed header and log a warning over rejecting with 403 — what happens to a disallowed id — user
- Remove the project-requirement exemption over applying it after the header is validated — how the header relates to the project check — user
- Accept the 400 for stale/foreign id plus no usable project over keeping the exemption — the one exception to "stale profiles keep working" — user
- Strip end-user body fields in bypass over naming a personal, member or neutral customer — what LiteLLM sees as end user in bypass — user
- Handle JSON-string `metadata`/`litellm_metadata` over handling dict form only — which body shapes the strip covers — user
- Strip `x-litellm-end-user-id` on every request over only in bypass — scope of the header strip — user
- Delete `_get_integration_api_key` over keeping it — fate of the dead unchecked lookup — user
- Harness skips on 403 over failing — integration creation refused on production checks — user
- Delete `is_background_consumer` over leaving it unused — fate of the helper whose only caller was the exemption
- One by-id load that is both the checked row and the key source over today's two lookups (`credentials.py:127` for the key, `:134` for the row) — which row the header rule checks
- Strip only the forwarded bytes and leave the `request_body` dict (the Langfuse trace input, `llm_proxy_monitoring_service.py:311`) as the client sent it over rewriting both — what observability records
- Keep the `_resolve_bypass_mode_stream(body_bytes)` signature over adding parameters — keeps the patches at `test_spend_logs_metadata_transport.py:429,460` valid
- No cache flush over invalidating the credentials cache on deploy — the TTLCache (`credentials.py:37`) is per-process, so a deploy starts empty; on a hot reload, old entries expire within the TTL
- Reason order `not_found, not_user_scope, not_owned, project_mismatch` over a single generic reason — log granularity
- A new USER fixture over converting the shared `lite_llm_integration` fixture — keeps `test_lite_llm.py:72` on its PROJECT integration
- USER integration in a harness project created for, and used only by, the four integration-header tests, sent as `X-CodeMie-Project`, over one in `PROJECT` or a global one — any other request from the harness user that resolves to the fixture's project would turn into bypass
- An invalid-key PROJECT integration in the negative test over a valid one — makes normal routing observable from the status code
- Add one line on the integration header and bypass end user to `.ai-run/guides/integration/budget-attribution.md` over leaving guides unchanged — guide updates

## Assumptions and risks

- The strip list mirrors LiteLLM's `get_end_user_id_from_request_body` (checked against the 1.99.2 package in the backend environment; recheck on every LiteLLM upgrade). It holds only while the LiteLLM deployment sets neither `general_settings.user_header_mappings` nor `user_header_name`, and only for JSON bodies: a non-JSON proxied endpoint needs its own strip.
- Something outside this repo may read `request_info["integration_id"]` (design 4.3, unverified). It stays the raw header value.
- Creating the dedicated harness project is assumed to be allowed wherever creating the USER integration is. If a target environment refuses it, criterion 16 still shows that the PROJECT key was not used.
- Creating a PROJECT LiteLLM integration with an invalid key is assumed to be allowed. `test_lite_llm.py` already creates an invalid-key USER integration.
