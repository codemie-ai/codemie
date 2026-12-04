# EPMCDME-16405 embedding_model on seven KB update requests Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Jira, Xray, ADO Wiki, ADO Work Item, XWiki, Git FAQ and Google PUT requests accept `embedding_model` and behave like Confluence (422 unless a full reindex that actually runs).

**Architecture:** Move the Confluence guard to a shared model-agnostic helper in `routers/index/_common.py`; each handler calls it after the 404 / `_validate_project_change` and before any credential lookup or write, then forwards the field to `update_index`. Callers compute the effective full-reindex boolean.

**Tech Stack:** FastAPI, SQLModel, pytest + TestClient, `unittest.mock`.

**Spec:** `docs/superpowers/tasks/2026-11-19-epmcdme-16405-embedding-model-all-datasources/spec.md` (research: `technical-analysis.md` in the same dir)

Commit per task using the repository's existing convention. Do not run whole-suite gates here; run only the tests named in each task.

## Global Constraints

- 422 message "Changing the embedding model requires a full reindex", same details/help shape as today's helper (`kb_atlassian.py:199-218`); nothing is written on rejection.
- `stored = kb_index.embeddings_model or llm_service.default_embedding_model`; `None` and `""` mean absent.
- Jira, Xray, ADO Wiki, ADO Work Item pass `full_reindex and not incremental_reindex`; XWiki, Git FAQ, Google, Confluence pass `full_reindex`. Helper stays flag-agnostic.
- Unconditional handlers (Jira, Xray, ADO x2, XWiki) stay unconditional; Git FAQ / Google add the field to `update_params` only when truthy and Git FAQ keeps it out of `_GIT_FAQ_SOURCE_FIELDS`.
- No change to Confluence rules, File, SharePoint, `IndexInfo.update_index`, exporters, `PUT /git_faq/reindex` logic, or flag dispatch order.

## Review Focus

- `incremental_reindex` alone, and both flags, with a changed model: 422, no write (Tasks 4, 5).
- Jira rejected request: no `get_jira_creds` / `check_jira_query` call (Task 4).
- Git FAQ / Google request with only `embedding_model=""`: no `update_index` call (Tasks 7, 8).
- Git FAQ processor built after the PUT gets the stored model (Task 7).
- Rejected request never reaches the scheduler / processor (all handler tasks, via the matrix).

## Task 1: Shared guard helper in `_common.py`

**Files:** Modify `src/codemie/rest_api/routers/index/_common.py`, `kb_atlassian.py:40,199-218,249`; Test `tests/codemie/rest_api/routers/test_index.py:995`

**Interfaces:** Produces `_require_full_reindex_for_embedding_model(name: str, embedding_model: Optional[str], kb_index: KnowledgeBaseIndexInfo, full_reindex: bool) -> None`, importing `llm_service` in `_common.py`.

Test-first: yes — retargeting the existing patch in `test_update_confluence_null_stored_model_is_compared_as_default` to `codemie.rest_api.routers.index._common.llm_service` fails (module has no such attribute) until the helper moves.

- [ ] Retarget the patch, see it fail.
- [ ] Move the helper body unchanged (rules and 422 text) with `request.name` / `request.embedding_model` replaced by the parameters; delete the `kb_atlassian.py` copy and its `llm_service` import if unused; Confluence calls `_require_full_reindex_for_embedding_model(request.name, request.embedding_model, kb_index[0], full_reindex)`.
- [ ] Run the Confluence embedding tests in `test_index.py` (`-k confluence and embedding`): pass.

## Task 2: Request model field

**Files:** Modify `src/codemie/rest_api/models/index.py:1584,1623,1722,1736,1749,1763,1777`; Test `tests/codemie/rest_api/models/test_index_models.py`

Test-first: yes — a parametrized test over the seven `UpdateKnowledgeBase*Request` classes asserts `embedding_model` defaults to `None` and accepts `"m"`; fails (field dropped).

- [ ] Add `embedding_model: Optional[str] = None` to the seven classes (after `setting_id` where present, as Confluence at line 1716).

## Task 3: IaC guards not-exported entries

**Files:** Create `tests/codemie/service/iac_export/exporters/datasource/not_exported.py`; Modify `tests/codemie/rest_api/routers/test_export_roundtrip.py:1177-1181,1304,1326`, `tests/codemie/service/iac_export/exporters/datasource/test_datasource.py:57-70,175-230`

Test-first: yes — after Task 2, `test_kb_datasource_spec_covers_every_update_field` and the per-type tests in `test_datasource.py` fail for the five types whose exporters lack the field.

- [ ] Define one shared set `EMBEDDING_MODEL_NOT_EXPORTED = {"embedding_model"}` and a mapping/helper naming the five types (jira, azure_devops_wiki, azure_devops_work_item, xwiki, google) with the comment from `test_export_roundtrip.py:1179-1180` (SDK/CDK lack it). Both test files import it: roundtrip builds per-case `not_exported` from it (Confluence uses it too); `test_datasource.py` passes `not_exported=` for those five. Xray and Git FAQ keep exporting; no exporter change.
- [ ] Run both files: pass.

## Task 4: Jira and Xray (`kb_atlassian.py`)

**Files:** Modify `kb_atlassian.py:329-363` (Jira), `kb_atlassian.py:427-439` (Xray); Create `tests/codemie/rest_api/routers/test_index_embedding_model.py`

**Interfaces:** The new test module imports `app` from `tests.codemie.rest_api.routers.test_index` and defines its own `auth_headers` fixture (as `test_index_git_faq.py:35-67`). It holds a per-type table (url, patch prefix of `filter_by_project_and_repo`, base body, extra patches for creds/processor, flag support, gated-or-unconditional) and one parametrized test each: `persists_with_full_reindex` (asserts `update_index.call_args.kwargs["embeddings_model"]`), `changed_without_full_reindex_is_422` (update_index not called), `unchanged_is_accepted`, `legacy_null_stored_is_compared_as_default` (patch `_common.llm_service`), `omitted_leaves_model`, `empty_is_ignored`; plus `test_incremental_flag_cases_are_rejected` over (type, `incremental` | `both`) and a separate `test_jira_rejection_has_no_side_effects`. Later tasks only append table rows.

Test-first: yes — Jira/Xray rows fail (422 never raised / `embeddings_model` not forwarded; field currently dropped), and the Jira test fails because `get_jira_creds` runs first.

- [ ] Write the module and Jira/Xray rows; for "omitted" and "empty" assert `embeddings_model` is falsy in any `update_index` call (unconditional style) rather than not-called.
- [ ] After `_validate_project_change` call the helper with `full_reindex and not incremental_reindex`, before `get_jira_creds`; add `embeddings_model=request.embedding_model` to both `update_index` calls.
- [ ] Run the new module: pass.

## Task 5: Azure DevOps Wiki and Work Item (`kb_azure_devops.py`)

**Files:** Modify `kb_azure_devops.py:113-125` (Wiki), `224-235` (Work Item); Test `test_index_embedding_model.py`

Test-first: yes — new matrix rows and incremental-case rows for both types fail until wired.

- [ ] Same wiring as Task 4 (`full_reindex and not incremental_reindex`, forward `embeddings_model`). Append table rows for both types, including the incremental cases.
- [ ] Run the module: pass.

## Task 6: XWiki (`kb_xwiki.py`)

**Files:** Modify `kb_xwiki.py:131-143`; Test `test_index_embedding_model.py` (route is also tested by direct handler calls in `tests/codemie/rest_api/test_xwiki_index_endpoints.py`; use TestClient rows, with `kb_index.xwiki` truthy)

Test-first: yes — XWiki matrix rows fail until wired.

- [ ] Call the helper after `_validate_project_change` with `full_reindex`; add `embeddings_model=request.embedding_model` to `update_index`. No incremental rows (no such flag).
- [ ] Run the module and `test_xwiki_index_endpoints.py`: pass.

## Task 7: Git FAQ (`kb_git_faq.py`)

**Files:** Modify `kb_git_faq.py:116-137` (`_git_faq_update_params`), `162-165`; Test `tests/codemie/rest_api/routers/test_index_embedding_model.py`, `test_index_git_faq.py`

Test-first: yes — matrix rows fail, plus three separate tests: `test_git_faq_empty_embedding_model_only_makes_no_update_index_call`; `test_git_faq_reindex_route_ignores_embedding_model` (`PUT /git_faq/reindex` with a model: 200, processor built from stored `embeddings_model`, no `update_index`); `test_git_faq_processor_receives_model_stored_by_update_index` (full reindex PUT; make the mocked `update_index` set `embeddings_model` on the index and assert the patched `GitFaqDatasourceProcessor` got `embedding_model=` that value).

- [ ] Call the helper after `_validate_project_change` (before the source-fields guard) with `full_reindex`; add `params["embeddings_model"] = request.embedding_model` in `_git_faq_update_params` only when truthy. Leave `_GIT_FAQ_SOURCE_FIELDS` alone.
- [ ] Append the Git FAQ table row (gated style: omitted/empty assert `update_index` not called). Run both test modules: pass.

## Task 8: Google (`kb_google.py`)

**Files:** Modify `kb_google.py:190-202`; Test `tests/codemie/rest_api/routers/test_index_embedding_model.py`

Test-first: yes — new Google PUT behaviour tests fail: `test_google_put_metadata_only_calls_update_index_without_reindex`, `test_google_put_full_reindex_builds_processor_from_stored_index` (no Google PUT behaviour test exists today), plus matrix rows.

- [ ] Call the helper after `_validate_project_change` with `full_reindex`; add `update_params["embeddings_model"] = request.embedding_model` only when truthy. Append the gated-style row.
- [ ] Run the module: pass.

## Task 9: Regenerate the OpenAPI baseline

**Files:** Modify `tests/codemie/rest_api/router_guards/baselines/openapi.json`

Test-first: yes — the router_guards baseline comparison test fails after Task 2 (seven schemas gained a property).

- [ ] Run `python -m tests.codemie.rest_api.router_guards.regenerate_baselines`; `git diff` must show only the seven new `embedding_model` properties (Git FAQ schema is shared by `PUT /git_faq` and `PUT /git_faq/reindex`). Investigate any other drift rather than committing it.
- [ ] Run `tests/codemie/rest_api/router_guards` and `tests/codemie/rest_api/routers/test_contract_baseline.py`: pass.

## Self-check notes

- Negative constraints (Non-goals, "no warning", "not conditional", "no flag-dispatch change"): honored by Tasks 4-8 (field added to existing calls only, helper flag-agnostic, no exporter or `update_index` edits); no task touches File/SharePoint.
- Spec ACs 1-9 map to Tasks 1-9; AC6 to Task 4, AC7 separate tests to Tasks 4, 7, 8.
