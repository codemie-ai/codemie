# EPMCDME-17687 Strip Data-Source Credential State; Fail-Closed Callback — Implementation Plan

> **For agentic workers:** Use superpowers:subagent-driven-development or superpowers:executing-plans task-by-task. Steps use `- [ ]`.

**Goal:** The four data-source read variants never emit `sharepoint.access_token`, `sharepoint.expires_at` or `provider_fields.otp`, and the anonymous provider callback rejects every empty, missing or mismatched OTP.

**Architecture:** One withheld-field map is declared in `rest_api/models/index.py` and applied only to model instances (`model_dump(exclude=)` / `jsonable_encoder(model_or_list, exclude=)`), never to an already-built dict. Stored models, JSONB persistence and loaded rows stay untouched. The OTP rule is a static helper beside the `otp` field. The router keeps 404/403/status handling.

**Tech Stack:** FastAPI, Pydantic v2 / SQLModel, pytest + `unittest.mock`, `TestClient`.

**Spec:** `docs/superpowers/tasks/2026-11-25-epmcdme-17687-strip-datasource-credentials/spec.md`

Commit per task using the repository's existing convention.

## Global Constraints

- Keys must be **absent** from the JSON. A key with an empty or default value still fails.
- No `Field(exclude=True)`, no serializer on the stored models, no change to `PydanticType` (`base.py:289-296`). Never blank fields on a loaded row.
- `otp` keys inside `provider_fields.base_params`/`create_params` must stay in responses.
- Callback 403 detail stays exactly `"Invalid or expired OTP"`. Use `secrets.compare_digest` on UTF-8 bytes. Never log OTP values.
- Existing service tests (`test_index_service.py:109,135,155,183,201`, which assert `isinstance(..., IndexListItem/IndexInfo)`) must keep passing unchanged, so `get_index_info_list` keeps returning model instances.
- No explanatory code comments. No docs page. Mock-based tests in the style of their neighbours.

## Review Focus

- Non-SharePoint / non-provider rows (`sharepoint=None`, `provider_fields=None`): the nested exclude must not raise. Task 2 and Task 3 fixtures include one such row.
- Only the three withheld keys may disappear. `site_url`, `auth_type`, `oauth_client_id` and the other `provider_fields` keys stay (a whole-block drop is the likely mistake on the dict path). Task 2 and Task 3 assert this.
- The default `GET /v1/index` item gains no `provider_fields` key. Task 3 asserts this.
- Header present but `""`: 403. Task 4 asserts this.
- The loaded/fixture `IndexInfo` still holds its original token/otp after the response (AC4). Tasks 2-3 assert this.

---

### Task 1: Withheld-field map and OTP match helper

**Files:**
- Modify: `src/codemie/rest_api/models/index.py:241-251` (after `IndexInfoProviderFields`)
- Test: `tests/codemie/rest_api/models/test_index_models.py`

**Interfaces — Produces:**
```python
RESPONSE_WITHHELD_FIELDS: dict[str, set[str]] = {
    "sharepoint": {"access_token", "expires_at"},
    "provider_fields": {"otp"},
}

class IndexInfoProviderFields(BaseModel):
    @staticmethod
    def otp_matches(stored: Optional[str], received: Optional[str]) -> bool: ...
```
`otp_matches` returns False when `stored` is falsy, False when `received` is falsy, otherwise `secrets.compare_digest(stored.encode("utf-8"), received.encode("utf-8"))`. It is a static method, not an `IndexInfo` instance method, because `test_callbacks.py` uses `MagicMock` indexes, and on a mock an instance method would return a truthy mock and break the existing 403 tests.

**Test-first: yes — `RESPONSE_WITHHELD_FIELDS` / `otp_matches` import fails.**

- [ ] Step 1: Add tests:
  - `test_withheld_map_strips_only_credential_keys`: `IndexListItem(..., sharepoint=SharePointIndexInfo(site_url="https://t.sharepoint.com/sites/s", auth_type="oauth_codemie", oauth_client_id="c", access_token="tok", expires_at=123)).model_dump(exclude=RESPONSE_WITHHELD_FIELDS)` has none of `RESPONSE_WITHHELD_FIELDS["sharepoint"]` but keeps `site_url`/`auth_type`/`oauth_client_id`. It also checks that no error is raised for the `provider_fields` entry, which `IndexListItem` has no field for.
  - `test_storage_dump_keeps_credential_fields`: plain `model_dump()` of `SharePointIndexInfo` and `IndexInfoProviderFields(otp="x", ...)` still contains `access_token`, `expires_at` and `otp` with their values. That plain dump is what `process_bind_param` stores.
  - `test_otp_matches` parametrized: `(None, None)`, `("", None)`, `("", "")`, `("a", None)`, `("a", "")`, `("a", "b")`, `("a", "é")` → False; `("a", "a")` → True. Plus one test that patches `secrets.compare_digest` (wraps) and asserts it was called with `(b"a", b"a")`.
- [ ] Step 2: `poetry run pytest tests/codemie/rest_api/models/test_index_models.py -v` → FAIL (ImportError).
- [ ] Step 3: Add the constant and the static method.
- [ ] Step 4: Re-run → PASS.

### Task 2: `GET /v1/index/{index_id}` strips the withheld fields

**Files:**
- Modify: `src/codemie/service/index/index_service.py:347` (change `index.model_dump()` to `index.model_dump(exclude=RESPONSE_WITHHELD_FIELDS)`)
- Test: `tests/codemie/service/index/test_index_service.py`, `tests/codemie/rest_api/routers/test_index.py`

**Interfaces — Consumes:** `RESPONSE_WITHHELD_FIELDS` (Task 1). The return type stays `Dict[str, Any]`.

**Test-first: yes — the `enrich_index_with_schedule` result still contains `sharepoint.access_token` and `provider_fields.otp`.**

- [ ] Step 1: Service test `test_enrich_index_with_schedule_strips_credentials`. Use an `IndexInfo` like `mock_provider_index_info` (`test_index_service.py:62`), with `sharepoint={site_url, auth_type: "oauth_codemie", access_token: "tok", expires_at: 123}` and `provider_fields` holding `otp="secret"` and `base_params={"otp": "param", "datasource_id": "d"}`. Assert that the keys from the map are absent, that `site_url`/`auth_type` are present, that `base_params == {"otp": "param", "datasource_id": "d"}`, and that the fixture object still has `sharepoint.access_token == "tok"`, `expires_at == 123` and `provider_fields.otp == "secret"`.
- [ ] Step 2: Router test in `test_index.py`, parametrized over an owner (`created_by.id == user.id`) and a project member (different id, `project_names=[project]`). Use the router-level `client` plus the `authenticated_user`-style override. Patch `queries._get_index_by_id_or_raise`, `queries._validate_remote_entities_and_raise`, `queries.Ability` (`can` → True, `list` → []), `queries.GuardrailService.get_entity_guardrail_assignments` and the scheduler lookup. Then `GET /v1/index/{id}` JSON passes the same absence and presence assertions.
- [ ] Step 3: Run both tests → FAIL. Apply the one-line change. Run them again → PASS, and the existing `test_enrich_index_with_schedule_*` tests still pass.

### Task 3: `GET /v1/index` and `GET /v1/knowledge_bases` strip the withheld fields

**Files:**
- Modify: `src/codemie/rest_api/routers/index/queries.py:107-115`. Replace `result["data"]` with `[jsonable_encoder(item, exclude=RESPONSE_WITHHELD_FIELDS) for item in result["data"]]` and return the envelope.
- Modify: `src/codemie/rest_api/routers/index/queries.py:242-251`. Return `JSONResponse(jsonable_encoder(rows, exclude=RESPONSE_WITHHELD_FIELDS))` for both branches, following `routers/index/code_repositories.py:443`. Keep `response_model=list[IndexInfo]` so OpenAPI is unchanged.
- Test: `tests/codemie/rest_api/routers/test_index.py`

**Interfaces — Consumes:** `RESPONSE_WITHHELD_FIELDS` (Task 1). `IndexStatusService.get_index_info_list` is unchanged.

**Test-first: yes — the JSON of `GET /v1/index` (default and `full_response=true`) and of `GET /v1/knowledge_bases` contains `sharepoint.access_token`/`expires_at`, and the full and KB responses contain `provider_fields.otp`.**

- [ ] Step 1: Add the tests below. Each is parametrized over owner and member, takes the withheld keys from the map, and includes one plain row with `sharepoint=None, provider_fields=None`.
  - `GET /v1/index`: patch `queries.IndexStatusService.get_index_info_list` to return `{"data": [IndexListItem(**row.model_dump())], "pagination": {...}}`. Assert the credential keys are absent, the other sharepoint keys are present, and the item has **no `provider_fields` key**.
  - `GET /v1/index?full_response=true`: the same patch, returning `IndexInfo` items. Assert the `sharepoint` and `otp` keys are absent and `base_params.otp` is present.
  - `GET /v1/knowledge_bases`: patch `queries.KnowledgeBaseIndexInfo.filter_by_names_or_user` and `.get_all` (admin user), returning a `knowledge_base_sharepoint` row plus a row that carries `provider_fields` with `otp`. Assert the same absence and presence.
  - Each test also asserts the source `IndexInfo` objects still hold `tok`/`123`/`secret` (AC4).
- [ ] Step 2: Run → FAIL. Add the `jsonable_encoder`/`JSONResponse` imports and apply both changes. Run → PASS. Run `tests/codemie/service/index/test_index_service.py` → still PASS.

### Task 4: Fail-closed provider callback

**Files:**
- Modify: `src/codemie/rest_api/routers/callbacks.py:47`. Change the check to `if not IndexInfoProviderFields.otp_matches(index.provider_fields.otp, otp_value): raise HTTPException(403, "Invalid or expired OTP")`. Leave the 404 at :44-45 and the rest as is.
- Test: `tests/codemie/rest_api/routers/test_callbacks.py`

**Interfaces — Consumes:** `IndexInfoProviderFields.otp_matches` (Task 1).

**Test-first: yes — `stored otp=None` with no `X-Callback-OTP` header returns 200 and calls `complete_progress`.**

- [ ] Step 1: Add a test class using the existing `client` and `mock_index_with_provider_fields` fixtures. It covers these cases, each returning 403 with detail `"Invalid or expired OTP"` and with `set_error`, `complete_progress` and `reset_otp` not called:
  - stored `None` + header missing
  - stored `""` + header missing
  - stored set + header missing
  - stored set + header `""`
  - wrong header
  - non-ASCII header, sent as `"otp-é".encode("latin-1")`

  Add a replay test: give `reset_otp` a `side_effect` that sets `provider_fields.otp = None`, then send a correct POST (200, status applied, reset called once) and repeat the same POST (403). Add one test that patches `secrets.compare_digest` (wraps) and asserts it was called with `(b"test-otp-token", b"test-otp-token")`.
- [ ] Step 2: Run → the stored-`None`/`""` cases FAIL. Apply the change. Run the whole file → PASS, including the 20 existing tests.

## Negative-constraint pass

- No `Field(exclude=True)` / storage drop: Tasks 1-3 exclude only at dump time. Task 1 `test_storage_dump_keeps_credential_fields` guards it.
- No blanking of loaded rows: Tasks 2-3 assert the source objects keep their values.
- No OTP hashing or encryption: Task 4 compares plaintext.
- `base_params`/`create_params` `otp` untouched: the nested exclude targets the `otp` field only. Tasks 2-3 assert it.
- No change to KB visibility, other endpoints, IaC export, 404-before-403 order or the provider request contract: only `index_service.py:347`, `queries.py:107-115,242-251` and `callbacks.py:47` change.
- No comments, no docs page: Global Constraints.
- Rejected by the user and not planned: data migration, resetting the OTP on provider failure, OTP expiry.
