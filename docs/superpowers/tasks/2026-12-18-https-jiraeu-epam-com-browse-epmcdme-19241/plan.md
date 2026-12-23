# Cohort Model Enforcement (EPMCDME-19241) Implementation Plan

> **For agentic workers:** Use superpowers:subagent-driven-development or superpowers:executing-plans. Steps use `- [ ]`.

**Goal:** Cohort allowed-models lists bind on every model call, picker, proxy route and background job, ordered platform → cohort → project.

**Architecture:** One `ModelAccess` object per (user, project) composes platform-disabled, cohort and override-or-project sets, and every site that today composes override-else-project calls it; `get_llm_by_credentials` is the backstop. A `model_access_scope` context var (set at request auth and each job entry) holds identity plus per-scope cohort and override entries. A synchronous, `user_id`-keyed cohort reader shares one pure membership function with the async `cohorts_for_user`.

**Tech Stack:** Python 3.12, FastAPI, SQLModel (sync engine), pytest.

**Spec:** `docs/superpowers/tasks/2026-12-18-https-jiraeu-epam-com-browse-epmcdme-19241/spec.md`

Commit per task using the repository's existing convention.

## Global Constraints
- Flag `features:cohortModelAccess`, `enabled: false`, independent of `projectModelOverride` / `userModelOverride`. Off → nothing read, no cohort limit.
- `None`, `''`, `'-'` = no identity → skip cohort step, log with call site, count.
- Failed cohort read → skip, log, count; never cached as "no cohort".
- No cohort cache across requests; one read per request or job.
- Cohort with no assignment, or custom cohort not Ready (`effective_status`), limits no one.
- Override still replaces the project list; the cohort set intersects whichever applies.
- Embedding models and CodeMinions sandboxes are not touched.
- Nothing-allowed message says the cohort list and the project or override list have no model in common, naming both lists.

## Review Focus
- User with override whose default is outside the cohort list: chain must skip to project default, then platform default, then first allowed (T4 test).
- Hedged chat: one cohort read across worker threads (T7 test).
- Switchyard router whose one model is outside the cohort list: hidden from picker and swapped on execution (T4, T8 tests).
- Workflow node resolver fail-open with empty intersection: backstop still raises (T5 test).
- Login name differs from email / no Enrichment row: custom membership still found via users record (T2 test).

---

### Task 1: Catalog helpers module and feature flag

**Files:**
- Create: `src/codemie/service/catalog_helpers.py`
- Modify: `src/codemie/service/llm/model_availability_service.py:48-125`
- Modify: `src/codemie/service/cohort/cohort_service.py:42`
- Modify: `config/customer/customer-config.yaml:278-288`
- Test: `tests/codemie/service/test_catalog_helpers.py`

Test-first: yes — `cohort_service` importable without importing `codemie.service.llm.model_availability_service` (check `sys.modules` in a subprocess), and `model_aliases` / `model_in_override` / `catalog_entry` keep their current results.

- [ ] Write the failing test; run, expect FAIL.
- [ ] Move `model_aliases`, `model_in_override`, `catalog_base_name`, `_catalog_entry` (public name `catalog_entry`) into `catalog_helpers.py` with no `service/llm` imports; re-import them in `model_availability_service` so existing callers are unchanged; point `cohort_service.py:42` at the new module.
- [ ] Add `features:cohortModelAccess` (enabled false, name "Cohort Model Access") after `userModelOverride`.
- [ ] Run the test and `tests/codemie/service/llm/`, expect PASS.

### Task 2: Pure membership function and synchronous cohort reader

**Files:**
- Create: `src/codemie/service/cohort/cohort_membership.py`
- Create: `src/codemie/service/cohort/cohort_access_reader.py`
- Modify: `src/codemie/service/cohort/cohort_service.py:572-617`
- Test: `tests/codemie/service/cohort/test_cohort_membership.py`, `tests/codemie/service/cohort/test_cohort_access_reader.py`

**Interfaces — Produces:**
- `user_cohorts(custom: Iterable[Cohort], enrichment: UserEnrichment | None, assignments: dict[tuple, list[str]], timeout_minutes: int, now: datetime | None = None) -> list[UserCohortItem]` (pure: Ready rule + `COHORT_ATTRIBUTES` derivation).
- `cohort_list_for_user(user_id: str) -> frozenset[str] | None` — intersection of non-None `models` over the user's cohorts; `None` when no limited cohort. Raises on DB error.

Test-first: yes — pure function: Creating past timeout and Failed excluded, blank attributes skipped, unassigned cohorts give `models=None`; reader: two limited cohorts give the intersection (AC3), unassigned cohort ignored (AC4), no assignment rows → returns `None` after one existence query and no member/enrichment query (AC9a), custom membership found by `users.email` when no Enrichment row and username ≠ email (AC15), predefined found by `UserEnrichment.user_id` (AC10).

- [ ] Write failing tests; run, expect FAIL.
- [ ] Implement `user_cohorts`; make `cohorts_for_user` call it (async loaders unchanged, sort kept).
- [ ] Implement the reader on the sync engine (`PostgresClient.get_engine()` session): `exists()` on `CohortModelAssignment` first; then email from `users` by id, `CohortMember` by lower email, `UserEnrichment` by `user_id`, assignments; intersect with `user_cohorts`. No `service/llm` imports. Existing indexes (`users.id` PK, `cohort_members.email`, `user_enrichment.user_id`) suffice; no migration.
- [ ] Run tests (`make test-pg` for reader if PG-backed), expect PASS.

### Task 3: Model-access context scope

**Files:**
- Create: `src/codemie/service/llm/model_access_context.py`
- Modify: `src/codemie/service/llm/user_override_cache.py:39-68`
- Modify: `src/codemie/configs/logger.py:193-225`
- Test: `tests/codemie/service/llm/test_model_access_context.py`, `tests/codemie/service/llm/test_user_override_cache.py`

**Interfaces — Produces:**
- `model_access_scope(user_id: str | None) -> ContextManager[None]`; `current_user_id() -> str | None` (normalises `None`/`''`/`'-'`); `cohort_list(call_site: str) -> frozenset[str] | None`.
- `copy_logging_context()` snapshot gains `"model_access"`; `restore_logging_context` re-enters it.

Test-first: yes — inside a scope `cohort_list` calls the reader once for repeated calls; flag off → reader never called (AC13); `'-'` identity → `None`, a warning with call site and a skip metric; reader raising → `None`, error log, metric, and next call reads again; two scopes in sequence read twice (no cross-request cache, AC7); restored snapshot in a thread shares the entry.

- [ ] Write failing tests; run, expect FAIL.
- [ ] Implement: scope holds `user_id`, a cohort entry (sentinel "unread") and the override dict; `user_override_cache` stores its entries in the same scope (keep `request_override_cache` as an alias entering an identity-less scope so `main.py:1856` works until T7). Metrics via `BaseMonitoringService.send_count_metric` next to `MODEL_AVAILABILITY_FALLBACKS_TOTAL_METRIC`.
- [ ] Run tests, expect PASS.

### Task 4: `ModelAccess` object

**Files:**
- Create: `src/codemie/service/llm/model_access.py`
- Modify: `src/codemie/core/exceptions.py` (or where `ModelNotWhitelistedException` lives) — add `NoCommonModelException`
- Test: `tests/codemie/service/llm/test_model_access.py`

**Interfaces — Produces:**
```python
class ModelAccess:
    @classmethod
    def for_user(cls, user_id: str | None, project: Application | None) -> "ModelAccess": ...
    def allows(self, model: str | None) -> bool: ...
    def choose(self, candidates: list[str | None], *, context: str,
               require: Callable[[str], bool] | None = None) -> str: ...
    def check(self, model: str) -> None: ...          # ModelNotWhitelistedException
    def filter(self, models: list[LLMModel]) -> list[LLMModel]: ...
    def router_allowed(self, router_models: Iterable[str]) -> bool: ...
```
`choose` returns the first allowed candidate, else override default (when override exists) → project default → platform default → first allowed in catalog order; reports fallback like `ProjectModelPolicy._report_fallback`; raises `NoCommonModelException` when the allowed set is empty, and `ModelNotWhitelistedException` naming allowed models when `require` rejects all.

Test-first: yes — order platform→cohort→project (AC5); cohort ∩ override when override exists; cohort list matched via aliases; disallowed pick swapped (AC1, AC11); empty intersection raises with both lists in the message; override default outside cohort skipped; router allowed only when both models pass (AC2); `cohort_list` None → identical results to today's policy/override (AC6); `require` with no capable model raises.

- [ ] Write failing tests; run, expect FAIL.
- [ ] Implement using `ProjectModelPolicy` as the project step, `load_user_override` for the override, `llm_service.is_disabled_for_execution` for platform, `model_access_context.cohort_list`.
- [ ] Run tests, expect PASS.

### Task 5: Backstop in `get_llm_by_credentials`

**Files:**
- Modify: `src/codemie/core/dependecies.py:342-396`
- Modify: `src/codemie/workflows/nodes/base_node.py:151-208`
- Test: `tests/codemie/core/test_dependecies.py`, `tests/codemie/workflows/test_nodes_user_model_override.py`

Test-first: yes — `get_llm_by_credentials` with `project=None` and a limited user swaps a disallowed model and raises `NoCommonModelException` when nothing is allowed; a node whose resolver fails open still raises at the backstop (AC12); no identity → unchanged.

- [ ] Write failing tests; run, expect FAIL.
- [ ] `enforce_allowed_model` → `ModelAccess.for_user(current_user_id(), project).choose([requested], context="enforce_allowed_model")`; identity from `model_access_context`, not `logging_user_id`. `base_node` resolvers call `ModelAccess`; fail-open no longer swallows `NoCommonModelException`.
- [ ] Run tests, expect PASS.

### Task 6: Composition sites call `ModelAccess`

**Files:**
- Modify: `src/codemie/agents/assistant_agent.py:341-348`
- Modify: `src/codemie/rest_api/routers/assistant/catalog.py:225-232`
- Modify: `src/codemie/service/assistant_service.py:159-166,683-690,995`
- Modify: `src/codemie/service/tools/toolkit_service.py:1103-1124`
- Modify: `src/codemie/service/llm/model_availability_service.py:381-536`
- Test: `tests/codemie/service/assistant/test_model_resolution_chain.py`, `tests/codemie/service/test_user_override_wiring.py`, `tests/codemie/service/llm/test_model_availability_service.py`

Test-first: yes — assistant chat with a cohort-disallowed pick resolves to an allowed model; `validate_model_for_asset_creation` refuses a cohort-disallowed model; OCR model outside cohort refuses with allowed list (`require` = image capability); `resolve_model_for_execution` / `resolve_assistant_model` apply the cohort step.

- [ ] Write failing tests; run, expect FAIL.
- [ ] Replace each override-else-project composition with `ModelAccess.for_user(...)` `choose` / `check` / `allows`; keep public signatures of `ModelAvailabilityService` methods.
- [ ] Run tests, expect PASS.

### Task 7: Scope at request auth and every job entry

**Files:**
- Modify: `src/codemie/rest_api/main.py:1853-1857`
- Modify: `src/codemie/rest_api/security/authentication.py:159`
- Modify: `src/codemie/datasource/base_datasource_processor.py:123,353`
- Modify: `src/codemie/workflows/workflow.py:1328`
- Modify: `src/codemie/triggers/actors/assistant.py`, `src/codemie/triggers/actors/workflow.py`
- Modify: `src/codemie/rest_api/routers/assistant/generation.py:78,120,163`, `src/codemie/rest_api/routers/workflow.py:1017`
- Modify: `src/codemie/rest_api/handlers/hedged_handler.py:486-529`
- Test: `tests/codemie/service/llm/test_model_access_wiring.py`

Test-first: yes — per background path (datasource summaries, workflow nodes and parallel branches, assistant/workflow generators, scheduled assistant and workflow trigger runs, docs generation, KB tools) a patched `get_llm_by_credentials` observes the owner's `user_id` via `current_user_id()`; a hedged chat triggers one cohort read.

- [ ] Write failing tests; run, expect FAIL.
- [ ] Middleware enters `model_access_scope(None)`; authentication sets the user on it with identity; each job entry opens `model_access_scope(user.id)` beside its `set_logging_info`; hedged workers restore via the extended snapshot.
- [ ] Run tests, expect PASS.

### Task 8: Pickers filtered

**Files:**
- Modify: `src/codemie/service/llm_service/llm_service.py:419-458,1183,1280-1420`
- Modify: `src/codemie/rest_api/routers/llm_models.py:43-48`
- Test: `tests/codemie/service/test_llm_service.py`, `tests/codemie/rest_api/routers/test_llm_models.py`

Test-first: yes — limited user's `get_allowed_chat_models` lists only cohort ∩ project/override ∩ platform models (AC2); router option shown only when both models allowed; LiteLLM external-user list narrowed too; flag off → today's list.

- [ ] Write failing tests; run, expect FAIL.
- [ ] Replace `_filter_models_by_user_override` / `_filter_models_by_project` branches with `ModelAccess.filter`; routers with `router_allowed`; apply after `get_allowed_models(user)`.
- [ ] Run tests, expect PASS.

### Task 9: LLM proxy and integration gateway

**Files:**
- Modify: `src/codemie/enterprise/litellm/proxy_router.py:306,2466-2474`
- Modify: `src/codemie/rest_api/routers/integration_gateway_llm.py:159-206`
- Test: `tests/codemie/enterprise/litellm/test_proxy_router.py`, `tests/codemie/rest_api/routers/test_integration_gateway_llm.py`

Test-first: yes — proxied body with a disallowed model is forwarded with `choose`'s model; nothing allowed → 403 with the no-common-model message; `/v1/models` lists only allowed models and routers (AC14).

- [ ] Write failing tests; run, expect FAIL.
- [ ] After the router decision (:2472) and before forwarding, rewrite `body["model"]` via `ModelAccess.for_user(user.id, None).choose(...)`; same on gateway LLM routes; filter `/v1/models` entries with `allows` / `router_allowed`.
- [ ] Run tests, expect PASS.

### Task 10: Enforcement-disabled indication on cohort admin API

**Files:**
- Modify: `src/codemie/rest_api/routers/cohorts.py:139-316`
- Test: `tests/codemie/rest_api/routers/test_cohorts.py`

Test-first: yes — with the flag off, `GET /cohorts`, `GET /cohorts/{id}`, `GET /cohorts/by-user` and `PUT /cohorts/{id}/models` responses carry `model_enforcement_enabled: false` and a notice "Cohort model enforcement is disabled on this deployment"; flag on → `true`, no notice (AC13).

- [ ] Write failing tests; run, expect FAIL.
- [ ] Add the two fields to `CohortStatusResponse`, `UserCohortsResponse`, `CohortModelsResponse`, `CohortListResponse`; regenerate the OpenAPI baseline if the repo keeps one.
- [ ] Run tests, expect PASS.

---

negative-constraints:
- No new platform-wide list → T4 uses only `is_disabled_for_execution` (+ LiteLLM list in T8).
- Override behaviour among project/override unchanged → T4 keeps override-replaces-project.
- No embedding limits → only chat paths (T5, T6, T8, T9) touched.
- No cross-request cache → T3 scope-only, tested.
- No storage/admin API change beyond indication → T10 adds response fields only.
- No CodeMinions sandboxes, no budgets → no task touches them.
- No blocking bridge on the event loop → T2 reader is sync, no async bridge.
