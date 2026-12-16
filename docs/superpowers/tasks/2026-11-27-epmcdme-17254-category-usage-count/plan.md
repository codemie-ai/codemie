# EPMCDME-17254 (backend 18039) Category usage count - Implementation Plan

**Goal:** One shared usage-count function (assistants, workflows, non-deleted hosted apps; marketplace/project split) used by the admin list, per-category stats and delete guard.

**Architecture:** New module `codemie/repository/category_usage.py` owns the counting. `CategoryRepository.query` and `category_service` (stats, delete guard) call it. `CategoryResponse` gains additive fields.

Commit per task using the repository's existing convention. Spec: `spec.md`. Local imports of models (circular-import risk), as existing code does.

Negative-constraints pass: no renames/removals of fields or endpoints (Task 2 only adds); no `FOR UPDATE` (Task 3 keeps the guard's transaction as is); no migrations/indexes (none planned); UI out of scope (none planned). `workflow_marketplace_service.py` only uses `CategoryRepository.get_by_ids`; `project.py`/`application_repository.py` do not use category counts, so no change there.

---

### Task 1: Shared counting helper
**Files:** Create `src/codemie/repository/category_usage.py`; Create `tests/codemie/repository/test_category_usage.py`

Add `CategoryUsage` (dataclass/TypedDict with six counts: marketplace/project x assistants/workflows/hosted_apps, plus `total` property) and `count_category_usage(session, category_ids: list[str]) -> dict[str, CategoryUsage]`. Per model (Assistant, WorkflowConfig, HostedApplications) run one grouped query: unnest `jsonb_array_elements_text(model.categories)` (same technique as `category_repository.py:31-53`), filter `category_id IN ids`, marketplace = `case((is_global.is_(True), 1), else_=0)`, project = `else 1` for everything else so a NULL `is_global` still counts (as project). HostedApplications adds `deleted_at IS NULL`. Every requested id appears in the result with zeros. Works for one id or a page of ids with 3 queries total.

- Test-first: yes — with seeded assistant, workflow and hosted-app rows (incl. a soft-deleted hosted app and a NULL `is_global` row), `count_category_usage(session, [id])` returns the expected six counts, excludes the deleted app, and counts the NULL row as project; an unused id returns all zeros.

### Task 2: Response model and list repository
**Files:** Modify `src/codemie/rest_api/models/category.py:82-91`; Modify `src/codemie/repository/category_repository.py:30-91,120-127`; Modify `tests/codemie/repository/test_category_repository.py`

In `CategoryResponse` add int fields default 0 with camelCase `serialization_alias`: `marketplace_workflow_count`->`marketplaceWorkflowCount`, `project_workflow_count`->`projectWorkflowCount`, `marketplace_hosted_app_count`->`marketplaceHostedAppCount`, `project_hosted_app_count`->`projectHostedAppCount`, `total_usage_count`->`totalUsageCount`. Keep the two assistant fields and aliases untouched; update class docstring/field descriptions to name assistants, workflows and hosted apps. In `CategoryRepository`, drop the assistant-only unnest/aggregate helpers and the `assistant_model` parameter; `_query_for_name_sort` pages categories first, then calls `count_category_usage` for the page ids and emits all six count keys plus `total_usage_count` (assistant keys keep current names).

- Test-first: yes — repository list test: a category used by an assistant, a workflow and a hosted app returns non-zero values for all six counts and `total_usage_count`, and the existing assistant counts are unchanged.

### Task 3: Service stats and delete guard
**Files:** Modify `src/codemie/service/assistant/category_service.py:238-326`; Modify `tests/codemie/service/assistant/test_category_service.py`

`get_category_stats` (l.295-326): replace both queries with `count_category_usage(session, [category_id])` and return the same dict shape as the list (six counts + `total_usage_count`; the old `workflows_count` key goes away, it was never in the response). `delete_category` (l.269-288): compute the total from the shared helper and refuse when it is > 0; keep the existing per-type name listing (limit `_MAX_NAMES`) and the 409 message format byte-identical, including the `deleted_at IS NULL` filter for hosted apps. Update docstrings.

- Test-first: yes — agreement test: for categories with each combination of usage (none, only deleted hosted app, only workflow, only hosted app), `get_category_stats` total 0 iff `delete_category` succeeds, and a refused delete implies total > 0; 409 message text is unchanged.

### Task 4: Router wording and contract baseline
**Files:** Modify `src/codemie/rest_api/routers/category.py:72-84,98-108,136-155,181-199,217-229`; Modify `tests/codemie/rest_api/router_guards/baselines/openapi.json`; Modify `tests/codemie/rest_api/routers/test_assistant_categories.py`

Update docstrings to say counts cover assistants, workflows and hosted apps (delete: 409 when any are assigned). No logic change: `cat_dict.update(stats)` already feeds the new fields to `CategoryResponse` for GET/POST/PUT. Regenerate the baseline entry for `CategoryResponse` with the five new properties (follow how `test_contract_baseline.py` produces/compares the baseline).

- Test-first: yes — router tests assert GET/POST/PUT/list responses contain `marketplaceWorkflowCount`, `projectWorkflowCount`, `marketplaceHostedAppCount`, `projectHostedAppCount`, `totalUsageCount` (sum of six), and `test_contract_baseline.py` fails until the baseline is updated.
