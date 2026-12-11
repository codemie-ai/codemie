# Model Retirement (Backend) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** Admin retires a Deprecated chat model: assets move to an Enabled chat target and status becomes terminal Retired, atomically.

**Architecture:** Add `ModelStatus.RETIRED`; a new `LLMRetirementService.retire_model_with_status` runs migration plus status write in one `transactional_session()` with row locks; the router stays thin. Visibility checks use one `is_unavailable` helper.

**Tech Stack:** Python 3.12, FastAPI, SQLModel, pytest + unittest.mock.

**Spec:** `docs/superpowers/tasks/2026-11-27-model-retirement-backend/spec.md` (trust it over `technical-analysis.md`: the enum, `llm_model_status` table and admin status endpoints already exist). Commit per task (`EPMCDME-17634: Capital imperative sentence`) when commits are requested; otherwise report the changed files. All `path:line` references below were checked against the source on this branch.

## Global Constraints

- Spec IDs (D, AC, NG) are the parent story's; plan IDs are the backend subtask's. Mapping (parent -> plan): D1->D1 Deprecated-only source, D2->D2 Enabled same-type target, D3->D3 all-or-nothing, D5->D4 Retired irreversible, D7->D5 old retire endpoints unchanged, D8->D6 skipped workflows reported, D9->D7 chat models only, D10->D8 image model migrated.
- No DB migration (`status` is `VARCHAR(20)`). Old `/admin/llm/retire` and `/retire/bulk` unchanged, no `workflows_skipped` added to them.
- Error codes on the new endpoint (`ExtendedHTTPException(code=...)`): 400 same model, or non-chat (embedding, STT, Switchyard router, LiteLLM auto-router); 404 not in the chat catalog; 409 source not Deprecated (or Retired) or target not Enabled or `enabled` false.
- Matching by `base_name` or `deployment_name`, whitespace-trimmed; a `base_name` ref becomes the target `base_name`, a `deployment_name` ref becomes the target `deployment_name`. `update_date` untouched.
- Lock order: every transaction calls `ensure_row` for all its names, sorted, before the first `lock_rows`; then locks in sorted order. This avoids waiting on another transaction's uncommitted insert while holding a lock.
- No `llm_service` call inside a `transactional_session()` block: `get_session()` joins the open session (`postgres.py:374-377`), so a catalog read would see uncommitted rows. Resolve models before the block; call `force_refresh` after it exits.
- Do not edit spec.md. No whole-suite gate or browser task here (later stages own them).

## Review Focus

- Retired model reachable via `include_all=true` on `GET /v1/llm_models` by a regular user: must stay hidden (Task 1).
- Router whose tier is Retired reported as Enabled: must not be (Task 1).
- Stale cache says Deprecated while DB says Retired: PUT/bulk must still reject (Task 5).
- Assistant whose main model is another model but `image_generation_model` is the source (Task 3).
- Bulk status update keeps per-item transactions: a DB error on one item must not roll back items already reported as successful (Task 5).
- Embedding, STT and Switchyard names get 400, not 404, on the retire endpoint (Task 4).

## Decisions

- Requested Retired on bulk (spec item 6, decided by the user on 2026-11-30): if any item in a bulk request asks for `retired`, the whole request returns 400 and nothing is applied. A current status of Retired is still a per-item failure.

## Rollout note (for MR description, not code)

Pods without `ModelStatus.RETIRED` read a persisted `"retired"` as Enabled (`llm_service.py:1136-1143`) and fail `GET /admin/llm/status` (`admin.py:464`). No model may be retired until every backend pod runs this release.

---

### Task 1: RETIRED status, visibility guards, OpenAPI baseline

**Files:**
- Modify: `src/codemie/configs/llm_config.py:86-91` (add `RETIRED = "retired"`; add module-level `is_unavailable(status: ModelStatus | None) -> bool`, true for DISABLED and RETIRED).
- Modify: `src/codemie/service/llm_service/llm_service.py`: replace `== / != ModelStatus.DISABLED` with `is_unavailable` at `:317-318`, `:364`, `:664`, `:669`, `:1264`, `:1448`, `:1527`. Router status at `:329-334`: any tier DISABLED or RETIRED gives computed status DISABLED (routers are never Retired, NG5), then DEPRECATED, then ENABLED. Keep the `not include_all` gate at `:316`.
- Modify: `_filter_models_by_visibility` `:1255-1257`: the `include_all` early return must still drop RETIRED models.
- Modify: `src/codemie/service/tools/toolkit_settings_service.py:61` (`is_unavailable`).
- Modify: `tests/codemie/rest_api/router_guards/baselines/openapi.json:21145-21153` (regenerate; the diff must add only `"retired"` to `ModelStatus`).
- Test: `tests/codemie/service/test_llm_service.py` (fixtures near `:251-310`, `:520-580`), `tests/codemie/service/tools/test_disabled_image_model_fallback.py`.

**Interfaces:** Produces `ModelStatus.RETIRED`, `is_unavailable(status) -> bool`.

Test-first: yes — a RETIRED chat model is absent from `get_allowed_chat_models` with `include_all=True` and `False`; `assert_model_selectable` raises; `is_disabled_for_execution` is true; a RETIRED image model lands in toolkit `disabled_names`. Router tests, three cases with a RETIRED tier: `include_all=False` router skipped; `include_all=True` with a user, router absent (via `visible_names`, `:408-418`); admin catalog (`user=None`), router listed with status DISABLED. Also a regression test that a persisted `retired` row appears in `GET /admin/llm/status` as `retired` with `updated_by_name` (AC-I, passes once the enum exists; put it in `test_admin_router.py`).

- [ ] **Step 1:** Write the tests above (parametrize DISABLED/RETIRED where behaviour matches). Run `pytest tests/codemie/service/test_llm_service.py tests/codemie/service/tools/test_disabled_image_model_fallback.py tests/codemie/rest_api/routers/test_admin_router.py -k "retired or router" -v`; expect FAIL (no member).
- [ ] **Step 2:** Implement per Files; `get_admin_model_catalog` (`llm_service.py:165`) must still list RETIRED models (no filter added). Regenerate the OpenAPI baseline as the router_guards test dictates.
- [ ] **Step 3:** Run `pytest tests/codemie/service/test_llm_service.py tests/codemie/service/tools/test_disabled_image_model_fallback.py tests/codemie/rest_api/routers/test_admin_router.py tests/codemie/rest_api/router_guards -v`; expect PASS. Commit.

### Task 2: Non-committing status repository methods

**Files:**
- Modify: `src/codemie/repository/llm_model_status_repository.py`
- Modify: `src/codemie/repository/agent_workspace_repository.py:58-61` (move `_insert(session, table)` to a shared module, e.g. `src/codemie/repository/sql_insert.py`, and import it back; call sites at `:157`, `:198`).
- Test: `tests/codemie/repository/test_llm_model_status_repository.py` (SQLite fixture `:27-40`; `FOR UPDATE` is ignored there, so assert behaviour, not locking).

**Interfaces:** Static methods, none of which commit:
- `ensure_row(session, base_name: str) -> None`: `_insert(session, LLMModelStatus.__table__).values(id=uuid4(), base_name=base_name, status="enabled").on_conflict_do_nothing(index_elements=["base_name"])`. The other columns have defaults (`created_at` server default, `updated_*` nullable), so nothing else is needed.
- `lock_rows(session, base_names: Iterable[str]) -> dict[str, LLMModelStatus | None]`: sorted-order `select(...).with_for_update().execution_options(populate_existing=True)` (patterns: `user_repository.py:356-381`, `hosted_applications/repository.py:85-95`). Docstring states the ensure-then-lock order from Global Constraints.
- `set_status_locked(session, row: LLMModelStatus, status: ModelStatus, user) -> None`: sets status and `updated_by_*`, `session.add`, no commit.

Test-first: yes — `ensure_row` twice yields one row; `lock_rows` returns rows keyed by name with `None` for missing; `set_status_locked` leaves the transaction uncommitted (rollback restores prior status); `upsert` still commits; `agent_workspace_repository` tests still pass after the `_insert` move.

- [ ] **Step 1:** Write failing tests, run (FAIL).
- [ ] **Step 2:** Implement; run both repository test files (PASS). Commit.

### Task 3: Extended asset migration (new path only)

**Files:**
- Modify: `src/codemie/service/llm_retirement_service.py`. Old `_retire_assistants` (`:120`), `_retire_workflows` (`:175`), `_update_assistants_field` (`:206`), `_update_yaml_config_field` (`:221`) and `_replace_model_in_yaml` (`:67`) keep exact-match, `llm_model_type`-only behaviour (D5); add new sibling functions rather than changing them.
- Test: `tests/codemie/service/test_llm_retirement_service.py`

**Interfaces:**
- `@dataclass(frozen=True) ModelRef(base_name, deployment_name, supports_image_generation=False)` with a `names` property returning the trimmed `{base_name, deployment_name}`. Used for source and target in Tasks 3 and 4.
- `_migrate_assistants(session, source: ModelRef, target: ModelRef) -> tuple[int, int]` and `_migrate_workflows(session, source, target) -> tuple[int, int]` (updated, skipped).

Behaviour (spec item 4):
- Assistants: one `UPDATE` per table (`assistants`, and the latest `assistant_configurations` version via the same `MAX(version_number)` subquery as `:139-148`). Each uses `CASE` expressions for `llm_model_type` and `image_generation_model` and a `WHERE` that matches either column against the trimmed source names, so one rowcount counts a row once. `llm_model_type`: `CASE WHEN trim(col) = :src_base THEN :tgt_base WHEN trim(col) = :src_dep THEN :tgt_dep ELSE col END`. `image_generation_model`: same, but the replacement is the target forms when `supports_image_generation`, else `NULL`. `update_date` must not appear in SET. Execute with `session.execute` for `rowcount`.
- Workflows: LIKE pre-filter on both names (`yaml_config`, cast `assistants`); Python-side rewrite of `workflow.assistants[].model`, the `custom_nodes` column, and YAML `model` keys, each mapped to the matching target form. `_update_yaml_config_field`'s short-circuit (`:223`) must test both trimmed names, or deployment_name-only workflows are skipped. YAML parse error: expunge, count skipped.

Test-first: yes — assistants tests capture the SQL text and bind params from the mocked `session.execute` and assert: both source forms and matching target forms are bound, the `CASE` covers both columns, the image branch binds `NULL` when the target lacks image support, the latest-version subquery is present for the configurations table, `update_date` is absent from SET, and rowcounts are returned as counts. Workflow tests (MagicMock session style at `:210-245`): base vs deployment reference maps to the matching target form, `custom_nodes` rewritten, deployment_name-only YAML rewritten, YAML error counted skipped.

- [ ] **Step 1:** Write failing tests, run (FAIL).
- [ ] **Step 2:** Implement; run the whole file (PASS, existing tests unchanged). Commit.

### Task 4: Atomic retire operation in the service

**Files:**
- Modify: `src/codemie/service/llm_retirement_service.py` (after `retire_model` at `:85`)
- Test: `tests/codemie/service/test_llm_retirement_service.py`

**Interfaces:**
- Consumes: Tasks 1-3.
- Produces `LLMRetirementService.retire_model_with_status(source_base_name: str, target_base_name: str, user) -> LLMRetirementResult` (includes `workflows_skipped`).

Validation, before any write and outside the transaction, in this order for source and target:
1. Name in the embedding or STT catalog (`get_all_embedding_model_info` `:133`, `get_all_audio_transcription_model_info` `:151`) or a Switchyard router (`get_llm_routers()` `:191`): 400.
2. Name not in the chat catalog (`get_all_llm_model_info` `:98`): 404.
3. `is_declared_litellm_router()` (`llm_config.py:298`): 400.
4. Source equals target: 400.

Then resolve both `LLMModel`s into `ModelRef`s, and inside `transactional_session()`: `ensure_row` for both names (sorted), `lock_rows` both, re-read DB status: source RETIRED or not DEPRECATED -> 409; target not ENABLED or `model.enabled` false -> 409; `_migrate_assistants`, `_migrate_workflows`, `set_status_locked(source, RETIRED)`. Any exception rolls back everything. After the block exits, `llm_service.get_model_status_overrides(force_refresh=True)`.

Test-first: yes — happy path returns four counts and sets RETIRED; 400 for an embedding source, an STT target and a Switchyard router as source and as target, a LiteLLM auto-router, and same model; one truly unknown name returns 404; 409 for non-Deprecated source, Retired source and non-Enabled target; each rejection performs no migration call; a forced exception from `_migrate_assistants`, from `_migrate_workflows` and from the status write (AC-C) propagates, the source row is still DEPRECATED in the DB afterwards, and there is no refresh call; both migrate helpers receive the session the status write uses; no `llm_service` call happens while `transactional_session` is open (assert call order); `ensure_row` precedes `lock_rows`.

- [ ] **Step 1:** Write failing tests. Keep the real `transactional_session` and the real repository methods: point `PostgresClient.get_engine` at an in-memory SQLite engine with the `llm_model_status` table (pattern: `sqlite_engine` fixture, `tests/codemie/clients/test_postgres_transactional_session.py:44-51`). Patch only the migrate helpers and `llm_service`. Run (FAIL).
- [ ] **Step 2:** Implement; run (PASS). Commit.

### Task 5: Router endpoint and Retired-terminal status changes

**Files:**
- Modify: `src/codemie/core/models.py` (add `LLMModelRetireRequest(target_model: str)` after `:372` with the same not-blank validator as `LLMRetirementPair` at `:361-366`). Leave `LLMModelStatusUpdateRequest` (`:384`) and `LLMModelStatusBulkUpdateItem` (`:388`) unchanged: a pydantic rejection would be 422 (`main.py:1916-1941`) and would fail the whole bulk request.
- Modify: `src/codemie/rest_api/routers/admin.py`: new route `POST /admin/llm/{base_name}/retire` after `:435`, `admin_access_only`, delegates to `llm_retirement_service.retire_model_with_status`, response data has the four counts. Rewrite the PUT handler (`:484-517`) and bulk handler (`:520-585`):
  - PUT: requested RETIRED -> `ExtendedHTTPException(code=400)` first, before the 404 catalog check (`:498`) and any DB work. Then in one `transactional_session()`: `ensure_row`, `lock_rows([name])`, current status (from DB, not cache) RETIRED -> `ExtendedHTTPException(code=409)`, else `set_status_locked`. `force_refresh` after.
  - Bulk: first, if any item requests RETIRED, raise `ExtendedHTTPException(code=400)` for the whole request, before the catalog checks and any DB work; nothing is applied. Otherwise process items in sorted `base_name` order, each in its own `transactional_session()` (`ensure_row`, `lock_rows([name])`, re-read, reject current RETIRED as a per-item failure, `set_status_locked`, commit). Keep the per-item `try/except` so a DB error on one item leaves already-committed items intact; update the docstring (`:530-535`) to say so. Results keep the request's order. Refresh when anything succeeded.
  - Make no `llm_service` call inside a transaction block.
- Modify: `tests/codemie/rest_api/router_guards/baselines/openapi.json` (regenerate; the diff adds only the new route and `LLMModelRetireRequest`).
- Test: `tests/codemie/rest_api/routers/test_admin_router.py` (handler-direct style, `ADMIN_MODULE` patches at `:62`).

Existing tests to rewrite (they patch `LLMModelStatusRepository.upsert`, which this task replaces): `test_update_llm_model_status_persists_via_repository_upsert` (`:277`), `test_bulk_update_llm_model_status_reports_partial_success` (`:353`), `test_bulk_model_status_rejects_router_and_unknown_names_without_writes` (`:398`), `test_bulk_model_status_accepts_chat_and_embedding_models_in_mixed_request` (`:427`). Patch `transactional_session`, `ensure_row`, `lock_rows` and `set_status_locked` instead and keep the asserted behaviour. Change the two `@pytest.mark.parametrize("model_status", list(ModelStatus))` (`:398`, `:427`) to exclude RETIRED; the requested-Retired 400 has its own tests.

Test-first: yes — new endpoint admin-only dependency (AC-H) and success payload; service errors propagate; PUT on a RETIRED row returns 409 while the cache says DEPRECATED; PUT requesting `retired` returns 400 (not 422) and does no DB work, also for an unknown name; a bulk request with one item requesting `retired` among valid items returns 400 with no transaction opened and no writes; bulk reports a per-item failure for a row that is RETIRED in the DB while the cache says DEPRECATED (AC-D), and the other items succeed; bulk items are processed in sorted order, each in its own transaction, and a DB error on one item leaves the others committed; old retire routes unchanged.

- [ ] **Step 1:** Write failing tests and rewrite the four existing ones, run (FAIL).
- [ ] **Step 2:** Implement; regenerate the OpenAPI baseline; run `pytest tests/codemie/rest_api/routers/test_admin_router.py tests/codemie/rest_api/router_guards -v` (PASS). Commit.

---

## Self-review notes

negative-constraints: honored — old endpoints untouched (Tasks 3, 5: old helpers keep behaviour, AC-G); no DB migration (no migration task); no embedding/STT/router retirement (Task 4 returns 400 before the 404 check); no revert path (RETIRED unsettable via PUT/bulk, Task 5); no `workflows_skipped` on old responses (Task 5); no UI/SDK work; persisted-only rows for models absent from the catalog are not added (spec Non-goals); spec.md not edited; no whole-suite gate task; requested Retired rejected in handlers, not pydantic, with 400 for the whole bulk request (Task 5).
