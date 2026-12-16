# Technical Research

**Task**: category usage count admin
**Generated**: 2026-11-27
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-17254: One category usage count across assistants, workflows and hosted apps on the categories admin page.
Context: Assistants, workflows and hosted apps (after EPMCDME-17249) share one platform category list, managed by platform admins on the categories admin page. Category usage is counted in places that disagree: the categories admin list counts assistants only (labelled as assistant counts); the per-category stats count assistants and workflows; the delete guard checks assistants, workflows and (after EPMCDME-17252) hosted apps that are not deleted. An admin can see 0 uses for a category, try to delete it, and be refused.
Story: As a platform admin managing categories, I want one usage count per category covering assistants, workflows and hosted apps, so I can see where a category is used before I edit or delete it.
AC1: category used by assistants, workflows and hosted apps -> admin page usage shows how many marketplace and project assistants, workflows and hosted apps carry it.
AC2: a deleted hosted app is not counted.
AC3: admin list, per-category stats and delete guard agree: a category the page shows as unused can be deleted; one the delete guard refuses shows as used.
AC4: labels on the admin page name what is counted (no longer assistants-only).
Out of scope: who may manage categories / the shared category list itself; category support in SDK and CodeMie Code.
Subtasks: EPMCDME-18039 (one shared count in the backend), EPMCDME-18040 (admin page shows one count).

---

## 2. Codebase Findings

### Existing Implementations
Three independent counting paths exist today:
- `src/codemie/repository/category_repository.py` `CategoryRepository.query` / `_query_for_name_sort`: backs the admin list. Paginates categories by name, then counts **Assistant only** via `jsonb_array_elements_text(categories)` unnest, grouped, split by `is_global`. Emits keys `marketplace_assistants_count`, `project_assistants_count`. The `assistant_model` is a parameter, but only `Assistant` is passed.
- `src/codemie/service/assistant/category_service.py` `DatabaseCategoryService.get_category_stats`: assistants (marketplace/project via conditional `func.count(case(...))`) plus `workflows_count` (WorkflowConfig, no marketplace/project split). Uses `cast(col, JSONB).contains([id])`. No hosted apps. Note: `func.count(case((cond, 0)))` counts non-null rows.
- Same file, `delete_category`: loops over (Assistant, WorkflowConfig, HostedApplications with `deleted_at IS NULL`), counts and lists up to 10 names per type, raises 409 "Cannot delete category". This is the only path that includes hosted apps and the soft-delete filter.
- `src/codemie/rest_api/models/category.py`: `CategoryResponse` has only `marketplace_assistants_count` (alias `marketplaceAssistantCount`) and `project_assistants_count` (alias `projectAssistantCount`). `workflows_count` returned by `get_category_stats` is NOT a field on `CategoryResponse`, so it is dropped from the response today. `CategoryListResponse` wraps a list of these.
- Models carrying `categories` JSONB + `is_global` + GIN index: `Assistant`, `WorkflowConfig` (`core/workflow_models/workflow_config.py` l.120-156), `HostedApplications` (`rest_api/models/hosted_application.py` l.116-141; has `is_global`, `project`, `deleted_at`; check constraint ties `lifecycle_state='active'` to `deleted_at IS NULL`).
- `src/codemie/service/hosted_applications/categories.py`: async category lookups for hosted apps (not counting).

### Architecture and Layers Affected
Router (`rest_api/routers/category.py`) -> service (`category_service`) / repository (`CategoryRepository`) -> SQLModel models. Endpoints (prefix `/v1`, admin only except the legacy list): `GET /assistants/categories/list` (admin list, uses repository), `GET/POST/PUT /assistants/categories[/{id}]` (use `get_category_stats`, put counts into `CategoryResponse`; PUT computes stats before update), `DELETE /assistants/categories/{id}` (delete guard). Router docstrings are still assistant-worded (AC4 relevant for API docs too).

### Integration Points
- `get_category_stats` / `CategoryRepository` also referenced from: `src/codemie/rest_api/models/project.py`, `src/codemie/repository/application_repository.py`, `src/codemie/service/workflow_config/workflow_marketplace_service.py` (grep hits on count-name/repo symbols; not inspected in depth, check whether they reuse category counts or only share field names).
- OpenAPI contract baselines: `tests/codemie/rest_api/router_guards/baselines/openapi.json` and `routers/test_contract_baseline.py` contain `marketplaceAssistantCount`; changing the response schema requires a baseline update.
- IaC export `service/iac_export/exporters/category.py` (not count related).
- Admin UI: no `marketplaceAssistantCount` hits in `C:/panthersoftware/practice-panther/Project`; the UI is not in either available checkout, so EPMCDME-18040 cannot be located from here.

### Patterns and Conventions
- Singleton service `category_service`; sync `Session(Category.get_engine())`; local imports of models to avoid circular deps.
- JSONB containment (`cast(col, JSONB).contains([id])`) for single-category checks; unnest + group-by for the list.
- Pydantic response with `serialization_alias` camelCase for counts.
- Delete guard comment mentions locking rows, but no `FOR UPDATE` is applied (existing behavior).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists (listed in AGENTS.md): `data/repository-patterns.md`, `api/rest-api-patterns.md`, `data/database-patterns.md`, `testing/testing-service-patterns.md`. Not read in full in this pass. Prior task docs: `docs/superpowers/tasks/2026-11-18-EPMCDME-17252/` (hosted-app delete guard), `2026-09-01-epmcdme-12906-workflow-categories/` (workflow categories).

### Architectural Decisions
None recorded specific to usage counting.

### Derived Conventions
Repository holds list queries; service holds stats and delete; counts split marketplace (`is_global` true) vs project.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/repository/test_category_repository.py` (list counts)
- `tests/codemie/service/assistant/test_category_service.py` (stats, delete)
- `tests/codemie/rest_api/routers/test_assistant_categories.py` (router, 10 count refs)
- `tests/codemie/rest_api/routers/test_contract_baseline.py`, `router_guards/baselines/openapi.json`
- Incidental: `test_application_repository_entity_counts.py`, `test_project_service_delete_update.py`, `test_llm_retirement_service.py`, `test_idempotent_write.py`, `test_export_roundtrip.py`, `test_assistant_marketplace.py`.

### Testing Framework and Patterns
pytest; per AGENTS.md tests are run/written only when requested.

### Coverage Gaps
No test found asserting list, stats and delete-guard agreement, nor hosted-app counting in list/stats (not exhaustively verified).

---

## 5. Configuration and Environment

No env vars, feature flags or deployment concerns found for category counting. Existing GIN indexes on `categories` for all three tables. No migration observed as required (none asserted).

---

## 6. Risk Indicators

- Three divergent implementations; the list query is a different technique (unnest) from stats/guard (containment); a shared helper must preserve paging performance (list counts only the page's category ids).
- Response schema change: `CategoryResponse` lacks workflow/hosted fields; adding fields or renaming `marketplaceAssistantCount` affects the OpenAPI baseline, `test_contract_baseline.py`, and any consumer UI. Backwards compatibility of existing aliases is a decision for spec.
- Hosted apps must exclude `deleted_at IS NOT NULL` in every path (AC2); the list and stats paths currently have no hosted-app code at all.
- Workflows and hosted apps need marketplace/project split per AC1 wording ("marketplace and project assistants, workflows and hosted apps"); today workflows have a single count.
- Speculative: the 3-table `is_global` semantics might differ (workflow has `is_global_filter`, hosted apps are `is_global` column); verify consistent meaning.
- Speculative: possible circular imports when repository imports `WorkflowConfig`/`HostedApplications` (existing code uses local imports).
- Admin UI repo not available here; AC4 and subtask 18040 cannot be scoped from this research. Endpoint names remain `/assistants/categories` (assistant-worded) though out-of-scope to rename.
- Existing `get_category_stats` in PUT is called before update and reused in response; semantics of "count at update time" persist.
- Unread: guides in `.ai-run/guides` were not opened in this pass; three grep-hit files (project.py, application_repository.py, workflow_marketplace_service.py) not inspected.

---

## 7. Summary for Complexity Assessment

Backend change touches the router/response models (`rest_api/models/category.py`, `routers/category.py`), the service (`category_service.py`: stats and delete guard) and the repository (`category_repository.py`: list). Roughly 3-4 source files plus OpenAPI baseline and 3-4 existing test files. Domain is well-understood: the delete guard already contains the full three-model, soft-delete-aware logic that the other two paths need to share.

Technical novelty is low (same SQLModel/JSONB patterns; no new dependencies, config, or apparent migration). The main design question is a single shared counting function usable both per-category and for a page of categories, and the response contract (field names, marketplace/project split for workflows and hosted apps).

Test posture: existing tests cover each path separately, none cover cross-path agreement or hosted apps in counts. Key risks are the API contract change (OpenAPI baseline, UI consumer) and the missing admin UI codebase (EPMCDME-18040 is outside the available repos).

---

## 8. External References

None named by the task. (The admin UI path was mentioned as conditional; no category-count references found there.)
