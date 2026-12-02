# Technical Research

**Task**: litellm proxy credentials budget-attribution
**Generated**: 2026-12-01
**Research path**: filesystem

---

## 1. Original Context

"lets fix it. ticket is here https://jiraeu.epam.com/browse/EPMCDME-18165"

Ticket EPMCDME-18165 (Bug) — "Fix credential resolution and end-user attribution for LiteLLM integrations". Body (verbatim):
A proxied LLM request that names a LiteLLM integration uses that integration's key without checking that it belongs to the requesting user. The request can run on another user's or project's key, skip project and member budgets, and attribute spend to the wrong project. A named integration also exempts the request from the project requirement, even when the integration is invalid.
When the user's own LiteLLM key is used, no LiteLLM customer is named, so LiteLLM takes the end-user value from the client's request body. For Claude Code, this is a per-session ID, which LiteLLM records as {device_id: '...'}. This creates a budget-less customer per session and adds that spend to the user's personal budget figure.
Expected Result:
1. A named LiteLLM integration is honored only if it is the requesting user's own user-level integration for the request's project, or their global one. Otherwise it is ignored with a warning log, and normal routing applies. No error is returned, and there is no exception for admins.
2. Naming an integration does not exempt a request from the project requirement.
3. When the user's own LiteLLM key is used, the client's end-user fields are removed so LiteLLM records no end user.
Acceptance Criteria:
1. Unit tests cover each accepted and ignored integration case, the project requirement, and the removal of end-user fields.
2. The related E2E proxy tests in codemie-test-harness use a user-level integration.
3. A negative E2E test shows that a project-level integration leads to normal routing.

An approved, detailed design spec already exists and is the source of truth: docs/superpowers/specs/2026-12-01-litellm-integration-header-and-bypass-end-user-design.md (in this repo). Read it first; verify its code references (file:line) against the current code and note any drift.

Key code areas: src/codemie/enterprise/litellm/credentials.py (X-CodeMie-Integration branch), src/codemie/enterprise/litellm/proxy_router.py (PROXY_NOT_FORWARDED_HEADERS, _validate_project_header, _resolve_budget_attribution_stream / _resolve_bypass_mode_stream, dead _get_integration_api_key), src/codemie/core/project_validator.py (is_background_consumer), src/codemie/core/router_proxy_session.py (body-rewrite precedent), tests/enterprise/litellm/test_credentials.py, tests/enterprise/litellm/test_proxy_router.py, tests/codemie/core/test_project_validator.py. Also the sibling repo ../codemie-test-harness: codemie_test_harness/tests/llm/proxy/test_llm_proxy_endpoints.py (three *_with_integration_header tests), tests/conftest.py lite_llm_integration fixture, IntegrationUtils.create_integration, ProxyUtils (public repo — no ticket keys there).

---

## 2. Codebase Findings

### Existing Implementations

**Purpose 1: use a named integration's key only if it is the requester's own user integration**
- `credentials.py:124-138`: the `integration_id` branch. `SettingsService.get_credentials(credential_type=LITE_LLM, integration_id=…)` runs with no user and no project. Then `retrieve_setting(..., setting_id=integration_id)` (`:134`) loads the setting object, and `_build_resolved(...)` (`:138`) returns it with the default `is_personal=True`. Owner, scope, project and global flag are not checked. The setting object returned at `:134` is a `Settings` row that carries `user_id` (`models/settings.py:286`), `project_name` (`:288`), `setting_type` (`:296`, enum `SettingType.USER="user"`/`PROJECT="project"`, `:266-268`) and `is_global` (`:297`).
- `settings_handler.py:122-131` `BySettingIDSettingsHandler`: matches by id plus `credential_type` only. It is the second link in the chain at `:235-246`.
- The default owner-and-project rule already exists in the chain. `credentials.py:140` `get_litellm_creds(project_name, user_id)` goes through `UserSettingsHandler` (`settings_handler.py:184-195`: USER, `is_global=False`, user and project match), then `GlobalUserSettingsHandler` (`:198-217`: USER, `is_global=True`, project dropped), then `ProjectSettingsHandler` (`:220-232`). `credentials.py:151` then drops PROJECT-scoped results.
- The web/agent path follows the same rule: `service/llm_service/utils.py:290-304` (user + effective project, drops PROJECT at `:301`, drops shared-asset overrides at `:303`).
- Caching: `credentials.py:37` TTLCache (`LITELLM_USER_CREDENTIALS_CACHE_TTL`), keyed `(user_id, project, model, integration_id)` at `:40-46`. Negative results are cached as `_NO_USER_CREDENTIALS`. Every exception in the uncached path is caught and becomes `None` (`:90-96`).
- Dead duplicate: `proxy_router.py:1344-1378` `_get_integration_api_key` (`@lru_cache`, the same unchecked lookup by id). Nothing in `src` calls it. Its only references are tests (`test_proxy_router.py:63, 974, 1175-1246`).

**Purpose 2: a request without a usable project is rejected even when it names an integration**
- `proxy_router.py:530-568` `_validate_project_header`: it returns early at `:547` when `is_background_consumer(dict(headers))` is true. Otherwise it accepts a project header, `user.default_project` (`:553`) or a username that is a project (`:557`). If none applies it raises `ProjectRequiredException` (400, `project_validator.py:27-36`).
- `core/project_validator.py:57-75` `is_background_consumer`: true for any non-empty `X-CodeMie-Integration` value, case-insensitive. **Its only caller in `src` is `proxy_router.py:547`.**
- Order in `_proxy_to_llm_proxy` (`:2148`): validate at `:2176`, extract at `:2179`, authorize at `:2180`, read body at `:2182`, router rewrite at `:2187`, resolve credentials at `:2198`, body stream at `:2207`, headers at `:2225`. The project check runs before credentials are known.

**Purpose 3: own-key (bypass) requests reach LiteLLM with no end user**
- Bypass branch: `proxy_router.py:1081-1094`. It logs `mode=user_credentials_bypass`, sets the category and `SPEND_ATTRIBUTION_PROJECT`, and returns `_resolve_bypass_mode_stream(body_bytes)` (`:1023-1024`), which streams the bytes unchanged (`_stream_body_bytes`, `:698-702`). No `litellm_customer_id` is set, so `_apply_budget_provider_headers` (`:358-371`) sends no `x-litellm-customer-id`.
- Header strip list: `PROXY_HOP_BY_HOP_HEADERS` (`:141-172`). It contains `x-codemie-integration`, `LITELLM_CUSTOMER_ID_HEADER`, the spend-logs metadata header and `x-litellm-call-id`. It does not contain `x-litellm-end-user-id`. The filter is applied at `:1332` and requires lowercase entries (comment at `:153`).
- Body-rewrite precedent: `core/router_proxy_session.py:58-88` `decide_and_rewrite`. It returns `(body_bytes, request_body)`, leaves non-dict or messageless bodies alone (`:70`, `:78`), and re-serializes with `json.dumps(request_body).encode()` (`:84`).
- `_read_request_body` (`:651-665`) returns `{}` for non-JSON bodies.
- Ledger reader that expects no customer in bypass: `repository/spend_logs_repository.py:128` `_NO_CUSTOMER = ("N/A", "")`, `_charged_a_customer` at `:314`, and `_personal_predicate` at `:363` (filter at `:389`).
- No code in `enterprise/litellm/**`, `core/router*.py` or `service/monitoring/**` reads `metadata`, `user`, `litellm_metadata` or `safety_identifier` from the body (searched).

**Other touched code**
- `proxy_router.py:324-355` `_apply_proxy_auth_header`: project budget key first, then personal credentials when `is_personal` (`:341`), then the app key.
- `proxy_router.py:622-648` `_extract_request_info`: `PROJECT` is the membership-resolved header project, else the default project, else the username (`:631-634`). `INTEGRATION` is the raw header (`:647`).

### Decisions Already in the Code
- PROJECT-scoped LiteLLM keys never count as personal credentials: `credentials.py:149-157` and `llm_service/utils.py:299-302`. Recorded reason: they would wrongly trigger `USER_CREDENTIALS_BYPASS`.
- The integration branch is documented as taking precedence over the project fallback: comment at `credentials.py:122-123` and test `test_credentials.py:590-623`. No reason is recorded beyond the comment.
- Client headers that carry identity are stripped, not validated: `PROXY_HOP_BY_HOP_HEADERS` comments at `:166-170`.
- `_authorize_project_header` docstring (`:581-582`): "There is no exemption for the integration header, because the client chooses its value". `_validate_project_header` still has that exemption.
- The premium project key is non-personal: `credentials.py:195`.
- Log convention: f-string `credential_event=<name> key=value!r` through `codemie.configs.logger` (`credentials.py:73-79, 153-162`).

### Task Statements Checked Against the Code
- "named integration … uses that integration's key without checking" — **holds** (`credentials.py:124-138`, `settings_handler.py:125-129`).
- "exempts the request from the project requirement, even when the integration is invalid" — **holds** (`proxy_router.py:547`, `project_validator.py:75`).
- "no LiteLLM customer is named" in own-key mode — **holds** (`:1081-1094`; no `litellm_customer_id`).
- "adds that spend to the user's personal budget figure" — **holds** by code reading: `_personal_predicate` (`spend_logs_repository.py:389`) excludes only `N/A`/empty end users.
- Key code area "PROXY_NOT_FORWARDED_HEADERS" — **contradicted**: no symbol with that name exists. The set is `PROXY_HOP_BY_HOP_HEADERS` (`proxy_router.py:141`).
- "three *_with_integration_header tests" — **contradicted** in part. There are three by name (`:128`, `:171`, `:334`), but a fourth test, `test_count_tokens_endpoint_with_multiple_messages` (`:214-239`), also sends `lite_llm_integration.id`.
- The `lite_llm_integration` fixture "creates a PROJECT integration" — **holds** (`conftest.py:1688-1696`; `IntegrationUtils.create_integration` defaults to PROJECT at `integration_utils.py:44`). The fixture is also used by `tests/llm/assistants/test_lite_llm.py:72` (assistant test, not proxy).
- `ProxyUtils` sends no `X-CodeMie-Project` — **holds** (`proxy_utils.py:35-40`). Only `send_messages_request` accepts `extra_headers` (`:50`). `send_count_tokens_request` and `send_embeddings_request` do not.
- Spec 4.3: "metric lines … carry `integration_id` (the raw header value)" — **unverified**. In `src`, `request_info[INTEGRATION]` is read only at `proxy_router.py:2203`. The `integration_id` in the auth log at `:348` is `user_credentials.alias`. Something outside this repo (for example `codemie-enterprise`) may read it.
- LiteLLM end-user precedence and JSON-string `metadata` parsing (spec 1.2, 6.4) — **unverified**: this is LiteLLM 1.99.4 source, not in this repo.
- Spec line-reference drift (spec → current): credentials branch `:123-136`→`:124-138`; default lookup `:138`→`:140`; project skip `:150`→`:151`; premium `:190`→`:195`; `_proxy_to_llm_proxy` `:2150`→`:2148`; `_extract_request_info` `:621`→`:622`; non-member note `:617`→`:618`; `_apply_proxy_auth_header` `:326`→`:324`; `decide_and_rewrite` call `:2185`→`:2187`; `_NO_CUSTOMER` `:125`→`:128`; `_personal_predicate` `~:366`→`:363`. These all match the spec: `:530`, `:547`, `:576`, `:601-605`, `:647`, `:341`, `:358`, `:374`, `:1023`, `:1058`, `:1081`, `:1316`, `:1345`, `:2198`, `credentials.py:40/:199`, `project_validator.py:57`, `router_proxy_session.py:58`, `settings_handler.py:125`, `settings.py:1057-1064`, `llm_service/utils.py:290/:301`, harness `:128/:171/:334`, `conftest.py:1688`.

### Consumers of Changed Contracts
- `is_background_consumer`: `proxy_router.py:544,547`; `tests/codemie/core/test_project_validator.py:22,57-91` (seven tests).
- `_validate_project_header` exemption: `test_proxy_router.py:205-208` `test_background_consumer_exempt` (passes `user=None` with only the integration header).
- `resolve_litellm_user_credentials` integration branch: `test_credentials.py:590-623` (its setting mock has no `user_id`/`is_global`, and the `_setting` helper at `:21-38` has no parameters for them). Also exported from `enterprise/litellm/__init__.py:59,122`, patched in `test_cli_attribution_chain.py:102` and `test_proxy_router.py:2294`.
- `_get_integration_api_key`: imported at `test_proxy_router.py:63`, patched at `:974`, tested at `:1175-1246`.
- `_resolve_bypass_mode_stream(body_bytes)` signature: patched with `return_value` in `test_spend_logs_metadata_transport.py:429,460`.
- Bypass body pass-through tests: `test_proxy_router.py:1501-1523, 1526-1560` (bodies are `b"{}"`).
- `PROXY_HOP_BY_HOP_HEADERS`: the strip tests `test_proxy_router.py:1115-1172`.
- `request_body` dict after `_proxy_to_llm_proxy`: passed to `LLMProxyMonitoringService.track_proxy_metrics` (`proxy_router.py:2057,2075`), which uses it as the Langfuse trace `input` (`llm_proxy_monitoring_service.py:311`).
- Harness `lite_llm_integration`: four proxy tests plus `test_lite_llm.py:72`.

### Architecture and Layers Affected
- Enterprise proxy/router layer: `proxy_router.py` (project check, header strip, bypass stream, dead helper).
- Credential resolution (enterprise service): `credentials.py`.
- Core utility: `project_validator.py`.
- Settings service and handler chain: read only (`settings.py:1018-1075, 1954-1970`, `settings_handler.py`).
- Sibling E2E repo: `codemie-test-harness` proxy tests, conftest and utils.

### Integration Points
- Downstream LiteLLM at `config.LITE_LLM_URL` (through `get_llm_proxy_client`). It receives the body bytes and filtered headers.
- Settings DB (`Settings` SQLModel), read through the `SettingsService` chain.
- Ledger: `codemie-enterprise` spend uploader → `litellm_spend_logs` → `spend_logs_repository.py` predicates.

### Patterns and Conventions
- Lazy imports inside credential functions (`credentials.py:117-120`).
- Body rewrite returns a new `(bytes, dict)` pair (`router_proxy_session.py:58-88`).
- Header-strip set entries are lowercase constants (`proxy_router.py:152-171`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/integration/budget-attribution.md:26`: "Own key (personal LiteLLM credentials) pays by itself; attribution does not apply." Nothing on the integration header or end-user stripping.
- `.ai-run/guides/testing/testing-patterns.md`, `testing-service-patterns.md`: pytest policy (not re-read; listed in AGENTS.md).

### Architectural Decisions
- Approved design spec, sections 5-7: rule 6.1 (USER, owner, project or global), 6.2 (ignore and warn), 6.3 (remove the exemption or apply it after validation), 6.4 (strip `metadata.user_id`, `user`, `litellm_metadata.user`, `safety_identifier`, dict and JSON-string forms; add `x-litellm-end-user-id` to the strip set for all requests).
- Inline: `credentials.py:149-150`, `llm_service/utils.py:299-300`, `proxy_router.py:166-170, 581-586`.

### Derived Conventions
- Greppable `credential_event=` / `budget_event=` log keys. Key material is never logged (`_log_proxy_auth_source_selected` receives the key and is passed `api_key` only for masking; not re-verified).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/enterprise/litellm/test_credentials.py`: `TestResolveLiteLLMUserCredentials` (`:249-623`) covers the default lookup, caching, cache clearing on setting create/update/delete, project-scoped skip, and a positive integration-id case.
- `tests/enterprise/litellm/test_proxy_router.py`: project validation (`~:190-260`), header strip (`:1115-1172`), budget stream including bypass (`:1254-1610`), orchestrator (`~:2230-2470`).
- `tests/enterprise/litellm/test_spend_logs_metadata_transport.py`: bypass identity note (`:420-470, 700-740`).
- `tests/codemie/core/test_project_validator.py`: `is_background_consumer`.
- Harness: `test_llm_proxy_endpoints.py` (status-code assertions only); `test_lite_llm.py` assistant tests (already use `create_user_integration` for the invalid-key fixture, `:35-44`).

### Testing Framework and Patterns
- pytest ^8.3.1, pytest-asyncio ^1.4.0 (`pyproject.toml:207-208`). `unittest.mock.patch` on `codemie.service.settings.settings.SettingsService.*`; `MagicMock` settings through the `_setting` helper; `_collect_stream` helper (`test_proxy_router.py:1249`); `setup_method`/`teardown_method` clear the credentials cache.
- Harness: hamcrest, module-scoped fixtures, `IntegrationUtils.create_user_integration` (`:176`) / `create_global_integration` (`:191`).

### Coverage Gaps
- No test of an integration id that belongs to another user, has PROJECT scope, belongs to another project, or is a budget key.
- No test of bypass body contents other than `{}`. No test that `x-litellm-end-user-id` is stripped.
- No test of a missing project together with an integration header and a real user.
- No E2E check of which key or customer paid (status codes only).

---

## 5. Configuration and Environment

### Environment Variables
- `LITELLM_USER_CREDENTIALS_CACHE_TTL` (`credentials.py:37`), `LITE_LLM_PROXY_APP_KEY` / `LITE_LLM_APP_KEY` (`proxy_router.py:352`), `LLM_PROXY_ENABLED`, `LLM_PROXY_TIMEOUT`, `ENABLE_USER_MANAGEMENT` (`:601`).

### Configuration Files
- `litellm_config.yaml` (local LiteLLM, modified in the working tree; not read). `config/customer/customer-config.yaml` (modified; not read).

### Feature Flags and Deployment Concerns
- Personal-LiteLLM customer feature gates USER LiteLLM integration creation for non-admins (spec 3.4, `user_settings.py:95`, not re-read). This matters for the harness `production_check` runs.

---

## 6. Risk Indicators

- The credentials cache stores the result per `integration_id`, negative results included, for the cache TTL. A pre-fix positive entry can survive a hot deploy until its TTL expires (`credentials.py:37,98`).
- `_validate_project_header` runs before credentials are resolved (`:2176` vs `:2198`). Validating the integration before the project check would need the resolution earlier, or a second lookup. See Purpose 2.
- Speculative: removing the exemption breaks `test_proxy_router.py:205-208` (user=None). Changing `is_background_consumer` also affects seven `test_project_validator.py` tests. It has no other `src` caller.
- Deleting `_get_integration_api_key` breaks the import at `test_proxy_router.py:63` and the patch at `:974`, beyond the `TestGetIntegrationApiKey` class.
- Changing the `_resolve_bypass_mode_stream` signature breaks the patches at `test_spend_logs_metadata_transport.py:429,460`.
- `test_credentials.py:590-623` mocks a setting without `user_id`/`is_global`. MagicMock attributes would not equal the requester's values, so the test's expectations change.
- Harness: the `lite_llm_integration` fixture is shared with `test_lite_llm.py:72`. A fourth proxy test (`:214`) uses it too. Only `send_messages_request` accepts extra headers, so sending `X-CodeMie-Project` on count_tokens or embeddings needs a `ProxyUtils` change.
- Rewriting the body changes the `request_body` dict that becomes the Langfuse trace input (`llm_proxy_monitoring_service.py:311`), if that dict is replaced.
- The task names `PROXY_NOT_FORWARDED_HEADERS`, which does not exist; the real set is `PROXY_HOP_BY_HOP_HEADERS`.
- Unverified: whether anything outside this repo reads `request_info["integration_id"]` (spec claims metrics carry it).
- LiteLLM end-user precedence and JSON-string parsing are not verifiable in this repo.

---

## 7. Summary for Complexity Assessment

The change sits in the enterprise LLM proxy: `credentials.py` (the integration branch, about 15 lines), `proxy_router.py` (project-check exemption, header strip set, bypass body stream, removal of a dead helper), and possibly `core/project_validator.py`, whose only `src` caller is the proxy. Every input the validation needs is already loaded: the setting returned at `credentials.py:134` carries `user_id`, `setting_type`, `project_name` and `is_global`, and `project_name` is the membership-resolved `request_info[PROJECT]`. The settings handler chain already applies the same owner/project/global rule for the default lookup. Body rewriting has a precedent in `RouterProxySession.decide_and_rewrite`. No schema, model or migration is involved.

Novelty is low. The patterns are established: a credential-type check, the PROJECT-scope skip, the header strip set and the JSON re-serialization. The one design point with ordering implications is the project-required exemption, because `_validate_project_header` runs before credentials are resolved. The spec leaves that choice to the builder.

Unit coverage around the touched functions is good, but the negative integration cases, non-empty bypass bodies and the end-user header strip are not covered. About six existing tests depend on current behaviour (exemption, explicit-integration positive case, dead helper, bypass-stream patches). The E2E side spans the public harness repo: four proxy tests (not three) share a fixture with an assistant test, and `ProxyUtils` lacks a project-header option on two of its three senders. Spec line references have drifted by 1-5 lines in several places; one name in the task (`PROXY_NOT_FORWARDED_HEADERS`) does not exist.

---

## 8. External References

- `docs/superpowers/specs/2026-12-01-litellm-integration-header-and-bypass-end-user-design.md` (in repo, untracked) — **resolved**. Decided rules:
  - 6.1 accept the header's setting only if `credential_type == LITE_LLM`, `setting_type == USER`, `setting.user_id == requester.id`, and (`setting.project_name == request_info[PROJECT]` or `setting.is_global`).
  - 6.2 otherwise ignore it and continue normal resolution, logging a warning with the user id, project and raw header value and no key material (example: `credential_event=integration_header_ignored reason=<not_found|not_owned|not_user_scope|project_mismatch>`).
  - 6.3 the header no longer exempts the project check on its own: remove the exemption, or apply it only after validation (builder's call). A stale id with no usable project then gets the standard 400.
  - 6.4 in bypass only, strip `metadata.user_id`, `user`, `litellm_metadata.user` and `safety_identifier` (keep the rest of `metadata`/`litellm_metadata`). Handle JSON-string `metadata`/`litellm_metadata` by parsing, removing the key and re-serializing as a string; leave unparsable values alone; non-JSON or non-dict bodies pass through. Add `x-litellm-end-user-id` to the header strip set for all requests.
  - 7: delete `_get_integration_api_key` and its tests. In the harness, switch to a USER integration in the request's project (send `X-CodeMie-Project` or create it as global), skip on 403 when creation is refused, add a negative PROJECT-integration test, and use no ticket keys.
- `https://jiraeu.epam.com/browse/EPMCDME-18165` — not fetched. The ticket body was supplied verbatim in the task.
