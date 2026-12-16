# EPMCDME-18546 Category Lists Match Counts Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** For a platform admin, the hosted and workflow lists behind a category's counts hold the same items as `count_category_usage`, proven by tests, with one new optional hosted filter `is_global`.

**Architecture:** One production change: an optional `is_global` filter on `GET /v1/hosted-applications` (router -> `list_apps` -> `list_filters` and cursor scope). Everything else is tests on real data (hosted and workflow PostgreSQL suites) plus a rebase of `EPMCDME-17254` onto `origin/main`.

**Tech Stack:** FastAPI, SQLAlchemy/SQLModel, asyncpg (hosted), pytest + pytest-asyncio, PostgreSQL JSONB.

**Spec:** `docs/superpowers/tasks/2026-12-08-epmcdme-18546-category-lists-match-counts/spec.md` (analysis: `technical-analysis.md` in the same directory). Guides: `.ai-run/guides/testing/testing-patterns.md`, `api/rest-api-patterns.md`, `quality-gates.md`.

## Global Constraints

- Commit per task using the repository's existing convention; subject prefix `EPMCDME-18546:` (`EPMCDME-18039:` for fixes to existing usage-count code). Stage files by name, never `git add -A`.
- `.codemie/codemie-cli.config.json` and `.ai-run/sdlc-factory/doctor.json` are never stashed, reverted, staged or committed. No new branch, no new MR, no push in this plan.
- No change to `list_scope`, `count_category_usage`, the delete guard or the workflow lists' autonomous-mode filter.
- "Set" means `is_global is not None` everywhere (router default `None`, filter term, cursor scope). Never a truthiness test.
- OpenAPI description of `is_global` (verbatim): "with scope=project, false excludes published apps".
- Real-data tests skip without `HOSTED_TEST_DATABASE_URL` / `TEST_LOCAL_PG_URL`. A skip is not a pass: if no real PostgreSQL ran them, report AC1, AC2, AC3 and AC5 as NOT VERIFIED.
- Tests following `next_cursor` across any write use `sort=created_desc` (the default sort key is mutable).

## Review Focus

- `is_global=false` treated as unset (the one value the page sends): Task 2 pins exclusion of a published app and the cursor key.
- Cursor minted with `false` replayed without it or with `true`; cursor minted before the parameter still valid: Task 2.
- Admin whose `users` row is not eligible gets empty lists: Task 3 fails on 0 items against a count above 0.
- Legacy autonomous workflow with the category: counted, not listed: Task 4.
- `purging`/`purged` hosted app keeps the category id: in neither list nor count; a deleted category id on a hosted list stays 400: Task 3.

---

### Task 1: Rebase `EPMCDME-17254` onto `origin/main`

Test-first: no — git history operation; the verification is the targeted test run after the move.

**Files:** `tests/codemie/rest_api/router_guards/baselines/openapi.json` (regenerated, never hand-merged).

- [ ] **Step 1:** `git status` must show only the two local files modified. `git fetch origin`; note `git rev-parse HEAD`.
- [ ] **Step 2:** `git worktree add --detach <temp dir outside the repo> EPMCDME-17254`; in it run `git rebase origin/main`. On a conflict in `openapi.json` take the upstream copy (`git checkout --ours -- <path>` during rebase), `git add` it by name, continue. Resolve any conflict in `tests/codemie/rest_api/routers/test_hosted_applications_router.py` keeping both sides.
- [ ] **Step 3:** In the worktree run `poetry run python -m tests.codemie.rest_api.router_guards.regenerate_baselines`. If the baseline differs, commit it as `EPMCDME-18039: Regenerate OpenAPI baseline after rebase onto main`.
- [ ] **Step 4:** In the main worktree run `git reset --keep <worktree HEAD sha>` (branch stays `EPMCDME-17254`). If it aborts, stop and report; never force, stash or revert. Then `git worktree remove <temp dir>` and confirm `git status` still lists only the two local files.
- [ ] **Step 5:** Run `poetry run pytest tests/codemie/repository/test_category_usage.py tests/codemie/repository/test_category_repository.py tests/codemie/service/assistant/test_category_service.py tests/codemie/rest_api/routers/test_assistant_categories.py tests/codemie/rest_api/routers/test_hosted_applications_router.py tests/codemie/service/workflow_config/test_workflow_config_index_service.py tests/codemie/rest_api/router_guards/test_openapi_snapshot.py`. Expected: all pass.

---

### Task 2: Optional `is_global` filter on the hosted list

Test-first: yes — `list_apps(is_global=False)` with a published app present still returns it, and a cursor minted with `is_global=False` validates without it; both fail until the parameter exists.

**Files:**
- Modify: `src/codemie/rest_api/routers/hosted_applications.py:241-276` (`catalog()`)
- Modify: `src/codemie/service/hosted_applications/catalog.py:134-177` (`list_filters`), `:209-230` (`_valid_list_filters`), `:534-617` (`list_apps`, cursor scope at `:569-583`)
- Modify: `tests/codemie/rest_api/router_guards/baselines/openapi.json` (regenerate)
- Test: `tests/codemie/service/hosted_applications/test_catalog.py` (SQLite `catalog`/`people` fixtures; no JSONB term, so these run without PostgreSQL), `tests/codemie/rest_api/routers/test_hosted_applications_router.py`

**Interfaces:**
- Produces: query param `is_global: bool | None = Query(None, description="with scope=project, false excludes published apps")`; `list_apps(..., is_global: bool | None = None)`; `list_filters(apps, *, ..., is_global=None)` appends `apps.c.is_global.is_(is_global)` when `is_global is not None`.

- [ ] **Step 1: Write failing tests.**
  - Router (style of `test_the_list_passes_the_category_filter_to_the_catalog`): `?is_global=false` reaches the catalog as `False`, `?is_global=true` as `True`, absent as `None`; `?is_global=maybe` gives 422 and the catalog is not awaited.
  - SQL equality (style of `test_catalog.py:1123-1144`): `list_filters(apps, is_global=False)` and `(is_global=True)` compile equal to `[apps.c.is_global.is_(False)]` / `[... .is_(True)]`; `list_filters(apps)` and `is_global=None` add no term.
  - Catalog, with a private app and a published app (`set_app(..., is_global=True)`) in one project: `scope="project"` for the admin returns both (pins CORE-18, AC4); `is_global=False` returns only the private one; `is_global=True` only the published one; `scope="marketplace", is_global=False` is empty. With `limit=1, sort="created_desc"`: a cursor minted with `is_global=False` raises `INVALID_CURSOR` when replayed without it and with `True`; replayed with `False` it works; a first-page cursor minted without the parameter has no `is_global` key in its scope and still validates; `list_apps(is_global="x")` raises `INVALID_FILTER`.
- [ ] **Step 2:** Run `poetry run pytest tests/codemie/service/hosted_applications/test_catalog.py tests/codemie/rest_api/routers/test_hosted_applications_router.py -k "is_global"`. Expected: FAIL (unexpected keyword / no filter).
- [ ] **Step 3: Implement.** Router passes `is_global=is_global`. `_valid_list_filters` rejects `is_global not in (None, True, False)`. `list_filters` adds the term. `list_apps` adds `cursor_scope["is_global"] = is_global` only when `is_global is not None`, next to the `category` key.
- [ ] **Step 4:** Rerun Step 2 command. Expected: PASS. Then `poetry run python -m tests.codemie.rest_api.router_guards.regenerate_baselines`; the diff must contain only the new parameter and its description; `test_openapi_snapshot.py` passes.

---

### Task 3: Hosted list equals hosted count (real PostgreSQL)

Test-first: no — characterization tests of unchanged behaviour on top of Task 2; each assertion is checked non-vacuous by one temporary mutation (drop the `is_global` term, or the `active` term) and then reverted.

**Files:** Test: `tests/codemie/service/hosted_applications/test_catalog.py` (the `live`/`live_app`/`listed`/`set_app` section from `:719`), `conftest.py` only if a helper is shared.

**Interfaces:**
- Produces: test helpers `add_admin(engine)` (inserts an eligible `users` row with `is_admin=True`, in `PROJECT`, and returns `identity("admin")` with `user.is_admin = True`); `hosted_counts(engine, category_id) -> tuple[int, int]` (marketplace, project) via `AsyncConnection.run_sync` and `category_usage._grouped_counts(Session(bind=sync_conn), HostedApplications, [category_id], live_only=True)` — the hosted schema has no `assistants`/`workflows` tables, so `count_category_usage` itself cannot run there; `all_ids(service, actor, **filters) -> list[str]` follows `next_cursor` with `limit=2, sort="created_desc"`.

- [ ] **Step 1: Write tests** (all on the `live` fixture, category `CATEGORY_A`, admin from `add_admin`):
  - `test_marketplace_list_equals_marketplace_count`: 3 apps with `is_global=True`, 2 private, 1 uncategorised; `len(all_ids(scope="marketplace", category=[A]))` equals the count's marketplace value and is 3.
  - `test_project_list_with_is_global_false_equals_project_count`: same data; `scope="project", is_global=False` equals the project value and is 2; a published app is in neither it nor the project count.
  - Both assert the list is non-empty when the count is above 0 (guards an ineligible admin row, which would give 0).
  - `test_deleted_apps_are_in_no_list_and_no_count`: one app set to `lifecycle_state="purging", deleted_at=now` (as `test_catalog.py:502`) keeps `CATEGORY_A`; absent from both lists and both counts.
  - `test_a_deleted_category_id_stays_400`: `list_apps(category=["missing"])` raises `INVALID_FILTER`.
  - `test_is_global_is_not_null_on_hosted_apps` (AC6): setting `is_global=None` via `set_app` raises `IntegrityError`.
- [ ] **Step 2:** `HOSTED_TEST_DATABASE_URL=<isolated PG> poetry run pytest tests/codemie/service/hosted_applications/test_catalog.py -k "count or deleted_apps or deleted_category or not_null" -v`. Expected: PASS, none skipped. Without the variable they skip: record AC1, AC2, AC3 as NOT VERIFIED.

---

### Task 4: Workflow lists equal workflow counts (real PostgreSQL)

Test-first: no — characterization tests of unchanged behaviour; non-vacuous by one temporary mutation of the `categories` filter.

**Files:** Create: `tests/codemie/rest_api/models/test_workflow_category_lists_postgres.py` (gated on `TEST_LOCAL_PG_URL`, per-test schema, `monkeypatch` of `postgres.PostgresClient.get_engine`, as `test_workflow_mcp_hook_postgres.py:36-57`; reuse its engine fixture shape and `add_config`-style row insert).

- [ ] **Step 1: Write tests.** Create `UserDB`, `WorkflowConfig`, `Assistant` and `HostedApplications` tables from model metadata so the public `count_category_usage(session, [cat])` runs (if `HostedApplications` cannot be created from metadata, call `_grouped_counts(session, WorkflowConfig, [cat])` instead and say why in a comment). Admin is `User(id="admin", is_admin=True)`.
  - `test_marketplace_and_project_lists_equal_counts`: 2 sequential workflows with `is_global=True`, 3 with `False`, all with category `cat-1`, plus one uncategorised. `WorkflowConfigIndexService.run(admin, False, 0, 100, filters={"categories": ["cat-1"]}, scope=WorkflowScope.MARKETPLACE)` has `pagination.total` and `len(data)` equal to `marketplace_workflows` (2); the call without `scope` equals `project_workflows` (3).
  - `test_legacy_autonomous_workflow_is_counted_not_listed`: add one `mode=WorkflowMode.AUTONOMOUS` workflow with `cat-1`; count rises by one in both splits while each list stays unchanged. Docstring names the gap (AC5) and that closing it is a reported follow-up, not done here.
  - `test_is_global_is_not_null_on_workflows` (AC6): inserting `is_global=None` raises `IntegrityError`.
- [ ] **Step 2:** `TEST_LOCAL_PG_URL=<PG> poetry run pytest tests/codemie/rest_api/models/test_workflow_category_lists_postgres.py -v`. Expected: PASS, none skipped; otherwise AC5 is NOT VERIFIED.

---

### Task 5: Workflow list compiled-SQL equality with the category filter

Test-first: no — characterization tests that run without a database, so something survives when Task 4 skips.

**Files:** Test: `tests/codemie/service/workflow_config/test_workflow_config_index_service.py` (style of `:49-110`).

- [ ] **Step 1: Write tests** with `filters={"categories": ["cat-1"]}`: admin without `scope` compiles `workflows.is_global = false` together with the JSONB `@>` term and `workflows.mode = :mode_1`; `scope="marketplace"` compiles `workflows.is_global = true` with the same `@>` term and no `is_global = false`. Two ids give an `OR` of two `@>` terms.
- [ ] **Step 2:** `poetry run pytest tests/codemie/service/workflow_config/test_workflow_config_index_service.py -v`. Expected: PASS.

---

### Task 6: Correct the stale lock comment in `delete_category`

Test-first: no — comment-only change.

**Files:** Modify: `src/codemie/service/assistant/category_service.py:298`.

- [ ] **Step 1:** Replace "(within same transaction, with all relevant rows locked)" with a comment stating the guard is count-then-delete and takes no row lock, so a concurrent assign can slip in. No code change. Run `poetry run pytest tests/codemie/service/assistant/test_category_service.py`. Expected: PASS. Commit subject prefix `EPMCDME-18039:`.

---

## Handoff notes for the MR report (not tasks)

- AC8 evidence: name the run (env var, database) for Tasks 3 and 4, or list AC1, AC2, AC3, AC5 as NOT VERIFIED.
- Reported only: `scope=project` stays wide (CORE-18) and needs `is_global=false` from the page; autonomous workflows counted, not listed, with the data query `SELECT count(*) FROM workflows WHERE mode <> 'Sequential' AND categories <> '[]'::jsonb` (check the stored enum form first), the three fix options (list includes them when the categories filter is set; count excludes them while the delete guard keeps the unfiltered count; migrate legacy rows) and a required follow-up ticket if above zero; maintainer difference; ineligible admin's empty hosted list; `purging`/`purged` residue; duplicate id in one `categories` array (count exceeds list by one, write path untraced); count query does not use the GIN index.
- EPMCDME-18547: DELETE leaves no reference unless an assign races it; deleted category gives 400 `INVALID_FILTER` on a hosted list and empty 200 on a workflow list (UI part).

## Self-review

- Spec coverage: Behavior 1 -> Task 2; 2 -> Task 4 plus notes; 3 -> Tasks 2-5; 4 -> Tasks 1-2; 5 -> Task 1 plus notes (push and MR text by the orchestrator). AC1-3 -> Task 3; AC4, AC10 -> Task 2; AC5 -> Tasks 4-5; AC6 -> Tasks 3-4; AC7 -> Task 3 plus existing guard tests; AC8, AC9, AC11 -> notes and Task 1.
- Negative constraints: no task touches `list_scope`, `count_category_usage`, the delete guard, the autonomous filter, the maintainer rule, purging apps' categories, row locks, or the user's two files; no stash/autostash (Task 1 uses a worktree and `reset --keep`); no truthiness test for `is_global`; no `is_global IS NOT TRUE` on `scope=project`; no new branch, MR or push; the only production change is `is_global` (plus a comment in Task 6).
