# Technical Research

**Task**: datasource index-response sharepoint-oauth provider-callback-otp
**Generated**: 2026-11-25
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-17687: Strip internal credential fields from data-source API responses, plus fix the anonymous provider callback OTP check. Scope agreed with the user: (1) No data-source response (GET /v1/index/{id}, GET /v1/index default and full_response=true, GET /v1/knowledge_bases) contains sharepoint.access_token, sharepoint.expires_at or provider_fields.otp, for owner and project members. Strip at the response boundary only — NOT Field(exclude=True), because PydanticType.process_bind_param (src/codemie/rest_api/models/base.py:289) persists JSONB via model_dump(); excluding would break SharePoint resume (triggers/actors/datasource.py:918) and provider callbacks. Do not touch keys named 'otp' inside provider_fields.base_params/create_params (a provider toolkit parameter, used by codemie-ui buildCloneValues.ts). (2) Callback fix in src/codemie/rest_api/routers/callbacks.py:47: reject with 403 when the stored OTP is empty/None or the X-Callback-OTP header is missing (today None == None passes, letting an unauthenticated caller change any provider data source's state), and compare with secrets.compare_digest. Do not hash the stored OTP (in-flight OTPs would break at deploy). Regression tests required (mock-based, match neighbouring router tests: tests/codemie/rest_api/routers/test_index.py, test_callbacks.py). Jira ticket AC: 1) owner read has no token state 2) project member read has no token state 3) owner or member read of provider data source has no OTP field 4) regression test covers these and passes in CI.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: a reader of a data source never receives its internal credential state.**
- `SharePointIndexInfo` — `src/codemie/rest_api/models/index.py:186`; `access_token: str = ""` (:197), `expires_at: int = 0` (:198). Written encrypted by `_encrypt_oauth_token` at `src/codemie/datasource/sharepoint/sharepoint_datasource_processor.py:46,228,248,262`; cleared to `""`/`0` by `_on_process_end` (:321-330) only for `oauth_codemie`/`oauth_custom`, and only when processing ends (a crashed run leaves it). Read back by `_get_sharepoint_oauth_creds` `src/codemie/triggers/actors/datasource.py:918-932` (decrypts, checks `expires_at`).
- `IndexInfoProviderFields` — `index.py:241`; `otp: Optional[str] = None` (:250). Written by `IndexInfo.generate_otp` `index.py:689` (`secrets.token_urlsafe(32)`, plaintext, called from `provider_datasource_adapter.py:96` on CREATE/MODIFY) and cleared by `reset_otp` `index.py:699`. Imported provider datasources are created without an OTP (`provider_datasource_import_service.py:215-220`), so their `otp` is `None` from birth.
- No response-side strip exists for either field today. Searched: `mask|redact|strip|sanitize` helpers, `provider_fields`, `access_token`, `expires_at`, `.otp` across `src`.
- Nearest siblings serving "don't show secrets":
  - `mask_sensitive_prompt_variables` `src/codemie/service/assistant/sensitive_prompt_variables.py:124` — mutates the loaded object in place before return; one consumer, `routers/assistant/catalog.py:260`.
  - IaC exporters use allow-list spec models: `service/iac_export/exporters/datasource/sharepoint.py:17` documents "access_token ... is never exported"; `provider.py:111-129` builds `ProviderSpec` from merged params, not `otp`.
  - `CodeMieUserDetail` `rest_api/models/user_management.py:309` — separate response model that "excludes sensitive fields".

**Response paths for the four endpoints (all in `src/codemie/rest_api/routers/index/queries.py`, router-level `Depends(authenticate)` at `routers/index/__init__.py:31`):**
- `GET /v1/index/{index_id}` `get_index_info` :149-174 → `IndexStatusService.enrich_index_with_schedule` `service/index/index_service.py:323-351` → `index.model_dump()` dict plus `cron_expression`/`timezone`. No `response_model`. Carries both `sharepoint.*` and `provider_fields.otp`. Mutates `processed_files`/`processing_info` on the loaded object without saving.
- `GET /v1/index` `index_indexes_progress` :88-115 → `IndexStatusService.get_index_info_list` `index_service.py:170-237`. `response_wrapper = IndexInfo if full_response else IndexListItem` (:186); each row becomes `response_wrapper(**item.model_dump())` (:226). `provider_fields` is always loaded (:190-191). `IndexListItem` (`index.py:208-238`) has `sharepoint: Optional[SharePointIndexInfo]` but no `provider_fields` field, so the default list carries `sharepoint.access_token/expires_at` but not `otp`; `full_response=true` carries both.
- `GET /v1/knowledge_bases` `index_knowledge_bases` :237-251, `response_model=list[IndexInfo]`, returns ORM rows from `KnowledgeBaseIndexInfo.get_all` / `filter_by_names_or_user` (`index.py:1373-1424`). Filter `index.py:1438-1446` covers `knowledge_base_*` (incl. `knowledge_base_sharepoint`) but not `provider*`, so this endpoint carries `sharepoint.*`, and `provider_fields` only when a non-provider row has one. `filter_by_names_or_user` also matches any `project_space_visible` row regardless of project (:1418).

**Purpose B: only the provider that was given the OTP can change a provider data source's state.**
- `datasource_callback` `src/codemie/rest_api/routers/callbacks.py:32-68`; router `dependencies=[]` (:21-25), mounted unauthenticated at `rest_api/main.py:1583`. `otp_header = APIKeyHeader(..., auto_error=False)` (:27-29) yields `None` when missing. Check `if otp_value != index.provider_fields.otp` (:47) → missing header vs `None` stored OTP passes. Then `set_error` / `complete_progress` and `reset_otp()` (:66).
- Fail-closed constant-time token check already in the code: `GitlabWebhookSecurity.verify_token` `src/codemie/triggers/bindings/gitlab_webhook_security.py:53-60` (empty expected → False, empty received → False, then `hmac.compare_digest`). Other `compare_digest` uses: `rest_api/security/authentication.py:99`, `github_webhook_security.py:150,188`.

### Decisions Already in the Code
- JSONB columns persist the full Pydantic dump: `PydanticType.process_bind_param` `rest_api/models/base.py:289-296` (`value.model_dump()`), load via `model_validate` (:284-287). `Field(exclude=True)` on either field would drop it from storage too. Alternative (response-only model or boundary strip) — reason recorded only in task_context.
- SharePoint OAuth token stored encrypted at rest, plaintext OTP stored at rest. No reason found for the asymmetry.
- Response shaping convention in this area: response models (`IndexListItem`, `GetIndexInfoIDResponse` `index.py:1952`) or dict assembly (`enrich_index_with_schedule`); the one in-place masking precedent is `mask_sensitive_prompt_variables`.
- Constant-time comparison convention: `hmac.compare_digest` (all 15 call sites use `hmac`; none use `secrets.compare_digest`, which is the same function).

### Task Statements Checked Against the Code
- "process_bind_param persists JSONB via model_dump()" (base.py:289) — holds.
- "excluding would break SharePoint resume (datasource.py:918)" — holds; resume reads `access_token`/`expires_at` from the stored row.
- "excluding would break provider callbacks" — holds; `callbacks.py:47` reads stored `provider_fields.otp`.
- "today None == None passes" — holds (`auto_error=False` + `reset_otp` / import rows with `otp=None`).
- "Do not hash the stored OTP (in-flight OTPs would break)" — keeps plaintext `generate_otp` storage (`index.py:689`) in place; consumers: `callbacks.py:47`, `provider_datasource_adapter.py:96`.
- "keys named 'otp' inside base_params/create_params ... used by codemie-ui buildCloneValues.ts" — unverified (outside repo); no `'otp'` dict key exists in `src` or `tests`. A codemie-ui checkout would settle it.
- "GET /v1/index default ... contains provider_fields.otp" — partly contradicted: default list (`IndexListItem`) has no `provider_fields`; it does contain `sharepoint.access_token/expires_at`.

### Consumers of Changed Contracts
- `SharePointIndexInfo.access_token/expires_at` readers: `triggers/actors/datasource.py:920,930-931`; `datasource/loader/sharepoint_loader.py:181,183` (via `SharePointAuthConfig`, filled at `sharepoint_datasource_processor.py:176-178,364-366,431-433` from credentials, not the stored row); `_on_process_end` :328-329; IaC `sharepoint.py` (does not read token). Response consumers: the three paths above, and `IndexListItem.sharepoint` used only by `get_index_info_list` (`get_all_for_user` `index.py:974-1013` never sets it).
- `IndexInfoProviderFields.otp` readers: `callbacks.py:47`, `test_callbacks.py` fixture (:47). Writers: `index.py:692,701`.
- `datasource_callback` contract consumer: external provider services posting to `{CALLBACK_API_BASE_URL}{API_ROOT_PATH}/v1/callbacks/index/{id}` (`provider_datasource_adapter.py:97-99`) — unverified whether every provider sends `X-Callback-OTP`.
- `get_index_info` callers in repo: route only (deployment script `preconfigured_assistants.get_index_info` is an unrelated same-name function).

### Architecture and Layers Affected
- API layer: `routers/index/queries.py`, `routers/callbacks.py`.
- Service layer: `service/index/index_service.py` (`get_index_info_list`, `enrich_index_with_schedule`).
- Model layer: `rest_api/models/index.py` (`IndexInfo`, `IndexListItem`, `SharePointIndexInfo`, `IndexInfoProviderFields`).

### Integration Points
- Provider services (external) call the callback; SharePoint OAuth tokens come from the UI request (`kb_sharepoint.py:82-92,155-165`).
- `EncryptionFactory` for SharePoint token encryption.

### Patterns and Conventions
- Router tests: FastAPI `TestClient` on router-only app or `codemie.rest_api.main.app`, `dependency_overrides[authenticate]`, `@patch` on `IndexInfo.find_by_id` / service methods.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/development/security-patterns.md` — "never log sensitive values"; fail-closed untrusted input, evidence `gitlab_webhook_security.py:68`. Nothing on response redaction.
- `.ai-run/guides/testing/testing-api-patterns.md`, `testing-patterns.md` — pytest policy (not re-read; neighbour tests used as source).

### Architectural Decisions
- None recorded for response redaction of datasource fields. Comment at `sharepoint_datasource_processor.py:322` records intent "avoid persisting sensitive data" after indexing.

### Derived Conventions
- Constant-time compare with explicit empty checks first (`gitlab_webhook_security.py:55-60`).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/rest_api/routers/test_callbacks.py` — 20 mock tests; `test_callback_missing_otp_header` (:197) uses stored OTP `"test-otp-token"`; `test_multiple_callbacks_same_index` (:449) covers stored `None` + header present → 403. No test for stored `None` + header missing (the bug).
- `tests/codemie/service/index/test_index_service.py` — `get_index_info_list` (admin/regular/filters/`full_reponse` :193), `enrich_index_with_schedule` (:241, :260); fixtures build real `IndexInfo` (:38, :62 with `provider_fields`).
- `tests/codemie/datasource/sharepoint/test_sharepoint_datasource_processor.py` — token clear (:674, :689), encrypt/decrypt (:855-887).
- `tests/codemie/triggers/actors/test_actor_datasource.py` — `_get_sharepoint_oauth_creds` (:741-770).

### Testing Framework and Patterns
- pytest + `unittest.mock` (`MagicMock`, `@patch`), FastAPI `TestClient`, `authenticated_user` fixture overriding `authenticate` (`test_index.py:60-79`).

### Coverage Gaps
- No router tests for `GET /v1/index/{id}`, `GET /v1/index`, `GET /v1/knowledge_bases` in `test_index.py`.
- No test asserts absence of `sharepoint.access_token/expires_at` or `provider_fields.otp` in any response.

---

## 5. Configuration and Environment

### Environment Variables
- `CALLBACK_API_BASE_URL` (`configs/config.py:55`), `API_ROOT_PATH` — form the callback URL sent to providers.

### Configuration Files
- None specific.

### Feature Flags and Deployment Concerns
- None found. In-flight OTPs remain plaintext in `provider_fields` at deploy.

---

## 6. Risk Indicators

- `GET /v1/knowledge_bases` has `response_model=list[IndexInfo]` (`queries.py:240`) and `GET /v1/index` wraps rows in `IndexInfo`/`IndexListItem` (`index_service.py:226`): FastAPI/Pydantic re-adds defaulted fields (`access_token=""`, `expires_at=0`, `otp=None`), so a key-deletion strip on a dict does not survive those paths. Only `GET /v1/index/{id}` returns a plain dict.
- Speculative: stripping by mutating the loaded ORM rows (as `mask_sensitive_prompt_variables` does) risks a later `update()` persisting the blanked values; the rows here are detached after the `Session` closes, but `get_index_info` already mutates the object it returns.
- Speculative: AC wording "contains no ... field" — whether a key present with an empty default satisfies it is not settled by the code.
- `compare_digest` on `str` raises `TypeError` for non-ASCII input; header values arrive as latin-1 `str` (`callbacks.py:33`), so a non-ASCII header would 500 rather than 403. Same shape exists in `gitlab_webhook_security.py:60`.
- Provider datasources created by import (`provider_datasource_import_service.py:215`) have `otp=None` permanently; today they accept any header-less callback.
- Task statement keeps plaintext OTP storage in place (see Task Statements: `generate_otp`).
- `filter_by_names_or_user` (`index.py:1418`) returns every `project_space_visible` KB across projects, widening who sees `sharepoint.*` via `/v1/knowledge_bases`.
- `codemie-ui` dependence on `sharepoint.access_token`/`expires_at` or `provider_fields.otp` in responses — unverified (outside repo).

---

## 7. Summary for Complexity Assessment

The change touches the API layer (`routers/index/queries.py` — three handlers; `routers/callbacks.py` — one comparison), the service layer (`IndexStatusService.get_index_info_list` and `enrich_index_with_schedule` in `service/index/index_service.py`), and the response models in `rest_api/models/index.py` (`IndexInfo`, `IndexListItem`, `SharePointIndexInfo`, `IndexInfoProviderFields`). The three read endpoints use three different serialization shapes: a plain dict (`GET /v1/index/{id}`), Pydantic wrappers per row (`GET /v1/index`, with `IndexListItem` carrying `sharepoint` but no `provider_fields`), and `response_model=list[IndexInfo]` over ORM rows (`GET /v1/knowledge_bases`). The storage contract (`PydanticType.process_bind_param` dumping the full model) means the fields must stay on the stored models. SharePoint resume and the provider callback both read them back.

Nothing about it is technically new. A fail-closed constant-time comparison already exists (`gitlab_webhook_security.verify_token`), and so does an in-place response masking (`mask_sensitive_prompt_variables`). No existing mechanism strips these fields today.

Test posture is mixed. The callbacks router has thorough mock tests but none for a stored `None` OTP with the header missing. The three GET routes have no router-level tests in `test_index.py`, and the service methods are tested in `test_index_service.py` with real `IndexInfo` fixtures. Key risks: `response_model` re-filling defaulted fields, the possibility that mutating loaded rows gets persisted, the open question of whether an empty value meets "contains no field", and the UI and provider contracts outside this repo.

---

## 8. External References

- `codemie-ui buildCloneValues.ts` — named as a consumer, no path given; not in this repository, not resolved. In-repo search found no `'otp'` dict key in `src` or `tests`.
