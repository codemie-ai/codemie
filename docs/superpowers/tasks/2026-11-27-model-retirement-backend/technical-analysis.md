# Technical Research

**Task**: codemie backend: model status lifecycle (Retired), admin retire-model operation, visibility guards
**Generated**: 2026-11-27
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-17634, the backend subtask of story EPMCDME-17633 "Model Retirement with Asset Migration". A platform admin retires a Deprecated chat model: all assistants and workflows using it move to an Enabled chat target in one DB transaction, and the model's status becomes a new terminal status Retired. Retired models can't have their status changed and are hidden from regular users. Only chat models are in scope (D9, NG6). Embedding and speech-to-text models are out of scope.

---

## 2. Codebase Findings

All line numbers verified on branch `EPMCDME-17633_model-retirement-with-asset-migration`. Status management from EPMCDME-15077 is real: an enum, a persisted table and three admin endpoints. Model status is not a bare `enabled: bool`.

### Existing Implementations

- `src/codemie/configs/llm_config.py:86-91` — `ModelStatus(str, Enum)`: `ENABLED`, `DISABLED`, `DEPRECATED`. `LLMModel.status` defaults to `ENABLED` (`:279`). `LLMModel.deployment_name: str` is required (`:252`). `enabled: bool` (`:256`) is the provider-sourced signal. `is_declared_litellm_router()` is at `:298`. `LlmRouterOption.status: ModelStatus | None` is at `:212`.
- `src/codemie/rest_api/models/llm_model_status.py:24-40` — `LLMModelStatus` table `llm_model_status`: `base_name` unique+indexed, `status: str max_length=20`, `updated_by_id/name`, `created_at`/`updated_at` (server default, `onupdate`). The migration `src/external/alembic/versions/854f0f549445_create_llm_model_status_table.py:29` creates `sa.String(length=20)`, so `"retired"` fits with no migration.
- `src/codemie/repository/llm_model_status_repository.py` — static methods `get_all` (`:27`), `get_by_base_name` (`:31`), `upsert` (`:35-79`). `upsert` **commits internally** (`:51`, `:66`, `:77`) and on `IntegrityError` rolls back and retries as an update (`:52-67`). There is no locking read.
- `src/codemie/service/llm_service/llm_service.py`
  - `PERSISTED_SETTINGS_CACHE_TTL_SECONDS = 5` (`:68`). `get_model_status_overrides(force_refresh=False)` (`:1095-1124`) is a per-pod cache behind `_status_cache_lock`. It keeps the last snapshot on DB failure.
  - `_merge_persisted_status` (`:1126-1143`) overlays the cache onto catalog models. An unknown string falls back to ENABLED with a warning (`:1138-1143`). So until `RETIRED` exists in the enum, a `"retired"` row reads as Enabled. It is called from `get_all_llm_model_info` (`:107`, `:114`), the embedding and STT getters (`:142-154`) and the LiteLLM init paths (`:1148`, `:1234`).
  - `get_admin_model_catalog` (`:165-189`) builds CHAT/EMBEDDING/AUDIO_TRANSCRIPTION tuples filtered by `if model.enabled` (the provider has the model), plus Switchyard routers from `get_allowed_router_options(include_all=True)`. A provider-dropped model is absent even when its `llm_model_status` row exists.
  - Status checks that use `== / != ModelStatus.DISABLED`: `_build_switchyard_router_option` skip (`:316-320`) and router status derivation (`:329-334`: DISABLED, then DEPRECATED, then ENABLED); `_build_litellm_auto_router_option` (`:364`); `is_disabled_for_execution` model branch (`:664`) and router tier branch (`:669`); `_filter_models_by_visibility` (`:1264`, bypassed entirely when `include_all` (`:1255-1257`)); image models (`:1448`); `assert_model_selectable` (`:1527`, the DEPRECATED check is `:1525`).
  - Already ENABLED-only, so they exclude Retired automatically: `_is_selectable` (`:988`), `set_admin_global_default` (`:1010-1015`), execution fallback router choices (`:693`).
  - `is_disabled_for_execution` is consumed by `get_model_details` paths (`:648`, `:731`) and `service/llm/model_availability_service.py:101`.
- `src/codemie/service/tools/toolkit_settings_service.py:58-64` — image-model `disabled_names` set built from `model.status == ModelStatus.DISABLED`, matching base_name and deployment_name.
- `src/codemie/rest_api/routers/llm_models.py:41-50, :59, :84` — `include_all` comes from the query (`:129`). It feeds `get_allowed_chat_models` and `get_allowed_router_options`. The defaults use `status in (None, ENABLED)`.
- `src/codemie/service/workflow/save_validation.py:270` — `normalize_workflow_model_ids` uses `get_allowed_chat_models(user, include_all=True, ...)` to map base_name to deployment_name.
- `src/codemie/service/llm_retirement_service.py`
  - `LLMRetirementResult` (`:47-52`) already has `workflows_skipped`.
  - `retire_model` (`:85-118`) opens its own `Session(Assistant.get_engine())` and commits (`:96-101`). It never reads or writes status.
  - `_validate_models_exist` (`:155-169`) checks **only the replacement** against `get_all_llm_model_info()` base names. It raises `ExtendedHTTPException(400)`.
  - `_retire_assistants(session, …)` (`:121-153`) is raw-SQL UPDATE with bind params on `assistants.llm_model_type` and on the latest `assistant_configurations` version. It is exact equality and returns rowcounts.
  - `_retire_workflows(session, …)` (`:172-199`) is a LIKE pre-filter on `yaml_config` and the cast `assistants` JSONB, then Python-side `_update_assistants_field` (`:202`, exact `asst.model ==`) and `_update_yaml_config_field` (`:217`, via `_replace_model_in_yaml` `:65`, exact `node.get("model") ==`). A YAML error leads to `session.expunge` and is counted as skipped.
  - Both helpers already take a `session` and don't commit, so they can run inside an outer transaction.
  - `retire_models_bulk` (`:235-271`) runs one transaction per pair and records per-item errors.
- `src/codemie/rest_api/routers/admin.py`
  - `POST /admin/llm/retire` (`:342-382`) and `/retire/bulk` (`:385-435`) are `admin_access_only`. Their response data omits `workflows_skipped`.
  - `GET /admin/llm/status` (`:438-469`) iterates `get_admin_model_catalog()` and calls `AdminLLMModelResponse.from_catalog`. It then overrides `status` from a fresh `LLMModelStatusRepository.get_all` read (not the cache) for non-Switchyard items, and fills `updated_by_name/updated_at`. A persisted row with no catalog entry is ignored.
  - `_llm_model_status_base_names()` (`:472-480`) is the chat + embedding + STT base names.
  - `PUT /admin/llm/{base_name}/status` (`:483-517`) returns 404 via `HTTPException` when the base name is unknown, then `upsert`, then `force_refresh=True`. There are no transition rules.
  - `POST /admin/llm/status/bulk` (`:520-585`) does a per-item `get_session()` + `upsert` and reports per-item failures. It refreshes when anything succeeded.
- `src/codemie/rest_api/models/admin_llm_model_api.py:28-75` — `AdminLLMModelResponse` with `from_catalog(model, model_type)`. It reads `status=model.status or ENABLED` and derives `router_type` (`litellm_auto` via `is_declared_litellm_router()`).
- `src/codemie/core/models.py:355-399` — `LLMRetirementPair` (not-blank validator), `LLMRetirementRequest`, `LLMBulkRetirementRequest`, `LLMModelStatusUpdateRequest(status: ModelStatus)`, `LLMModelStatusBulkUpdateItem/Request` (1-100 items, no duplicate base names). Adding `RETIRED` to the enum makes it a valid request value automatically.

### Architecture and Layers Affected

- Config/domain: `ModelStatus` enum.
- Persistence: `LLMModelStatus`, `LLMModelStatusRepository`.
- Service: `LLMRetirementService`, `LLMService` filters and the admin catalog, `ToolkitSettingsService`.
- API: `routers/admin.py`, `routers/llm_models.py` (indirectly), `AdminLLMModelResponse`, request models in `core/models.py`.
- Workflow save path: `save_validation.py` (via `include_all=True`).

### Integration Points

- The status cache is per pod. Other pods see a write within 5 s at most. The admin endpoints force-refresh only the local pod.
- `admin.py` uses `get_session()` from `codemie.clients.postgres`. The retirement service uses `Session(Assistant.get_engine())` (`rest_api/models/base.py:406`, the same `PostgresClient` engine).
- The catalog source is LiteLLM (live) or YAML (`catalog_source()`, `llm_service.py:117`).

### Patterns and Conventions

- **Transactions** — `src/codemie/clients/postgres.py:384-409` provides `transactional_session()`. It is one commit on success and a rollback on any exception. It publishes a ContextVar ambient session (`:332`), so nested `get_session()` calls yield a `_JoinedSession` (`:335-357`) whose `commit/rollback/close` are no-ops. So `LLMModelStatusRepository.upsert` called inside `transactional_session()` would *not* commit early. Its `IntegrityError` branch calls `rollback()`, which would also be a no-op, so it is unsafe as a race backstop inside the ambient transaction. Used today in `routers/user_settings.py:250` and `repository/conversation_pause_repository.py`.
- **Row locking (sync SQLModel)** — `repository/user_repository.py:356-381`: `select(...).with_for_update()` executed with `session.exec`. Other examples: `conversation_pause_repository.py:196` (`session.execute(...with_for_update()).mappings()`), `hosted_applications/repository.py:85-95` (insert-if-missing, then `with_for_update().execution_options(populate_existing=True)`, which is the pattern for "create row, then lock and re-read"), `budget_repository.py:50-53` (`get_by_id_for_update`, async). No code locks `llm_model_status` today.
- `.ai-run/guides/data/database-patterns.md` only says to use the existing session helpers and keep transaction boundaries visible. It has nothing specific on locking.

---

## 3. Documentation Findings

### Guides and Architecture Docs

- `.ai-run/guides/data/database-patterns.md` — generic session guidance (above), plus Alembic under `src/external/alembic/versions/`.
- `.ai-run/guides/development/error-handling.md` — prefer `ValidationException`, `ExtendedHTTPException` or domain exceptions, and let the central handlers format responses.
- No guide covers model status or retirement.

### Architectural Decisions

- Exception-to-HTTP mapping (`src/codemie/rest_api/main.py:1749-1792`): `ValidationException` maps to 400, `NotFoundException` to 404, and `ExtendedHTTPException(code=…)` to any code with the `{"error": {message, details, help}}` body. `ModelNotSelectableError` (`core/exceptions.py:292`) has **no global handler**. `admin.py:93` catches it locally for the global-default endpoint. There is no dedicated conflict (409) exception class, so 409 today means `ExtendedHTTPException(code=409, …)`. The existing status PUT raises FastAPI `HTTPException(404)`, which is a different body shape (`detail`).
- Ticket D7: the old retire endpoints stay unchanged.

### Derived Conventions

- Routers stay thin and delegate to module-level service singletons (`llm_retirement_service`, `llm_service`).
- Every admin write is followed by `llm_service.get_model_status_overrides(force_refresh=True)`.
- Model references match either `base_name` or `deployment_name` with whitespace trimmed (`llm_service.py:661-663`, `:1510-1519`, `toolkit_settings_service.py:59-63`).

---

## 4. Testing Landscape

### Existing Coverage

- `tests/codemie/rest_api/routers/test_admin_router.py` — admin-only dependency checks for the retire and status routes (`:155-195`), the GET status merge (`:198`), PUT upsert and refresh (`:277`), PUT unknown → 404 (`:305`), request validation (`:327-350`), bulk partial success (`:353`), bulk router/unknown rejection (`:399`), bulk mixed chat+embedding (`:428`). It calls the handler functions directly and patches `ADMIN_MODULE = "codemie.rest_api.routers.admin"` (`:62`) `.llm_service` with a `SimpleNamespace` of `MagicMock`s, `get_session` with a MagicMock context manager, and `LLMModelStatusRepository.upsert`.
- `tests/codemie/service/test_llm_retirement_service.py` — `_replace_model_in_yaml`, the YAML dumper, `_update_yaml_config_field`, `_retire_workflows` counts and expunge order (`:210-245`, `MagicMock` session with `session.exec.return_value.all.return_value`). There are **no tests** for `retire_model`, `_retire_assistants`, `_validate_models_exist` or `retire_models_bulk`.
- `tests/codemie/repository/test_llm_model_status_repository.py` — an in-memory SQLite `session` fixture (`:27-40`, creates only the `LLMModelStatus` table). It covers upsert insert, update, the race retry and `get_all`. SQLite ignores `FOR UPDATE`, so lock semantics can't be tested there.
- `tests/codemie/service/test_llm_service.py` — `llm_service` fixtures build `LLMConfig(llm_models=[LLMModel(...)])` (`:35`, `:167`). It covers visibility with DISABLED/DEPRECATED/`include_all` (`:251-310`), image models (`:468`), Switchyard router skip and inclusion through `_service_with_router(capable_status, efficient_status)` (`:520-580`), and the LiteLLM router with DISABLED (`:1036`).
- Also related: `tests/codemie/service/llm/test_disabled_model_fallback.py`, `tests/codemie/service/tools/test_disabled_image_model_fallback.py`, `tests/codemie/rest_api/routers/test_workflow_model_selectability.py`, `tests/codemie/rest_api/routers/test_llm_models.py`, and `tests/codemie/rest_api/router_guards/baselines/openapi.json` (an OpenAPI baseline that a new route will change).

### Testing Framework and Patterns

pytest with `unittest.mock` (`patch`, `MagicMock`, `SimpleNamespace`) and `pytest.mark.parametrize` with ids. Handlers are called directly, not through a TestClient, in the admin tests. Tests run only on request (AGENTS.md).

### Coverage Gaps

- `retire_model`'s transaction boundary and rollback, and `_retire_assistants`.
- No test for the GET status catalog with a persisted row that has no catalog entry.
- No test for transition rules, because none exist.
- No Postgres-backed test for locking.

---

## 5. Configuration and Environment

### Environment Variables

None specific. `LLM_PROXY_ENABLED` selects LiteLLM or YAML as the catalog source (`llm_service.py:101-113`).

### Configuration Files

YAML model catalog via `LLMConfig`. The status override lives in the DB, not YAML.

### Feature Flags and Deployment Concerns

No flags. Multi-pod deployments rely on the 5 s TTL for status propagation. No migration exists or is pending for status values (`VARCHAR(20)`).

---

## 6. Risk Indicators

- Rolling deploys: an old pod reading a `"retired"` row hits the `ValueError` fallback in `_merge_persisted_status` (`llm_service.py:1138-1143`) and treats the model as **Enabled** until it is upgraded.
- `include_all=True` bypasses `_filter_models_by_visibility` entirely (`:1255-1257`), and it is reachable by any authenticated user on `GET /v1/llm_models` and used by `save_validation.py:270`.
- Switchyard router status derivation (`:329-334`) has no Retired branch. A router with a Retired tier would report DEPRECATED or ENABLED.
- `upsert`'s `IntegrityError` recovery calls `rollback()`, which becomes a no-op under `transactional_session()`. Reusing it inside the retire transaction would mask a failed insert.
- The status PUT and bulk endpoints use separate per-request sessions with no lock. The stale-cache and concurrent-edit windows exist today.
- The GET status endpoint and `get_admin_model_catalog` drop provider-removed models. Making persisted-only rows visible needs a synthesized `AdminLLMModelResponse` (no `LLMModel` to pass to `from_catalog`).
- `ModelNotSelectableError` has no global handler. Raising it from a new path gives a 500 unless it's caught.
- The OpenAPI baseline `tests/codemie/rest_api/router_guards/baselines/openapi.json` must be updated for a new route.
- Speculative: lock tests need a real Postgres. The SQLite repository fixture can't verify `FOR UPDATE`.

---

## 7. Summary for Complexity Assessment

The change touches four layers in one repo: the `ModelStatus` enum, the `llm_model_status` repository, two services (`LLMRetirementService`, `LLMService`, plus one check in `ToolkitSettingsService`) and the admin router with its response model. Status persistence, the 5 s per-pod cache, three admin status endpoints and data-only retire endpoints all exist from EPMCDME-15077 and earlier, and no DB migration is needed because `status` is `VARCHAR(20)`. The retirement helpers `_retire_assistants` and `_retire_workflows` already accept a caller's session and don't commit, so they can join one transaction. Today they match by exact name only.

Novelty is moderate. `transactional_session()` and `with_for_update()` exist with sync examples (`user_repository.py:356-381`, `hosted_applications/repository.py:85-95`), but nothing locks `llm_model_status`, and `upsert` commits and self-rolls-back in a way that conflicts with an ambient transaction. There are about 10 `DISABLED` comparison sites to widen across `llm_service.py` and `toolkit_settings_service.py`, plus the `include_all` bypass and the router status derivation. The admin catalog needs a path for persisted-only rows.

Tests: the admin status endpoints, the visibility filters and the Switchyard router statuses have good mock-based coverage with reusable fixtures. `retire_model`, `_retire_assistants` and the transaction behavior have none, and lock semantics can't be exercised with the existing SQLite fixture. The key risks are the rolling-deploy fallback (Retired read as Enabled by old pods), the `include_all` leak, the cross-pod cache staleness on terminal-status enforcement, and the missing 409 exception type and `ModelNotSelectableError` handler.

---

## 8. External References

- `/Users/tengizi_chilingarashvili/projects/codemie-dev/docmie-dev/tickets/EPMCDME-17633/ticket.md` — resolved. It holds AC1-AC11, NG1-NG6 and D1-D9. The backend-relevant points: Deprecated-only source (D1); Enabled-only target (D2); all-or-nothing, the model stays Deprecated on failure (D3, AC9); same model type (D4); Retired irreversible (D5, AC8); platform admins only (D6); old retire endpoints keep data-move-only behavior (D7); skipped workflows reported and not failing (D8, AC6); chat only (D9, NG6: "Embedding models would need a full reindex ... nothing stores speech-to-text models"); Retired hidden from regular users (AC11); AC10 lists the rejection cases.
- `run_dir/spec.md` — resolved. It is the approved behavior: `POST /admin/llm/{base_name}/retire` with body `{target_model}`, error codes 404/400/409, base_name-or-deployment_name matching, FOR UPDATE on the source and target status rows, a non-committing repository lock-and-write method, Retired rejection in PUT/bulk (409 / per-item) plus 400 for a requested Retired, and persisted-only Deprecated/Retired chat rows in the admin catalog. Every code citation in its "Current state" section was confirmed above.
- Out of scope: embedding models (`get_all_embedding_model_info`, `llm_service.py:142-148`) and STT models (`get_all_audio_transcription_model_info`, `:154`) share the status table and the PUT/bulk endpoints. The retire operation must reject them (D9). Status-change rejection for Retired applies to whatever row it is, but only chat models can reach Retired.
