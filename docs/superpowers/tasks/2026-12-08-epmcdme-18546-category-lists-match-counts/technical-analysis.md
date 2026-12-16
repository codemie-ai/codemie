# Technical Research

**Task**: category usage-count workflows hosted-applications (EPMCDME-18546 backend part, story EPMCDME-17254)
**Generated**: 2026-12-08
**Research path**: filesystem

---

## 1. Original Context

Parent story: EPMCDME-17254 'One category usage count across assistants, workflows and hosted apps on the categories admin page'.
Backend subtask already in review: EPMCDME-18039, MR codemie !5009.
New QA sub-bugs on the story: EPMCDME-18546 and EPMCDME-18547. Both are UI bugs; this run covers only the backend part of EPMCDME-18546.

Branch rules (hard):
- Work on the current branch EPMCDME-17254 (source branch of MR !5009). Do NOT create a new branch or a new MR.
- The branch is behind main and the MR asks for a rebase: rebase EPMCDME-17254 onto origin/main first, resolve conflicts, re-run the tests, then continue. Push with --force-with-lease to the same branch only.
- Commit subjects start with the ticket key: 'EPMCDME-18546: ...' (or 'EPMCDME-18039: ...' for fixes to the existing usage-count code).
- .codemie/codemie-cli.config.json has a local, uncommitted change of the user: never commit, stash or revert it.
- The previous run's artifacts are in docs/superpowers/tasks/2026-11-27-epmcdme-17254-category-usage-count/ (story.md, spec.md, decisions.jsonl). Read them; decision D5 ('workflow and hosted-app counts are plain numbers') is now reversed by EPMCDME-18546: the counts become clickable and open a list filtered by category.

EPMCDME-18546, backend part — the lists behind the counts must agree with the counts
The categories admin page now opens, for one category:
- project workflows and marketplace workflows -> GET /v1/workflows with the categories filter (see workflow_config_repository.py);
- project hosted apps and marketplace hosted apps -> GET /v1/hosted-applications?category=<id> (routers/hosted_applications.py, catalog()).
The counts come from src/codemie/repository/category_usage.py (count_category_usage): marketplace = is_global true, project = everything else including NULL, hosted apps with deleted_at set never counted.
Check, with tests, for a platform admin:
1. Both list endpoints filter by a category id and split marketplace vs project the same way the counts do (NULL is_global = project).
2. Deleted hosted apps are excluded from the list as from the count.
3. For the same data, the number of items an admin gets from each list equals the matching count. If visibility rules make an admin see fewer items than the count (project or sharing filters), report the gap and propose the smallest fix; do not change who may see what without asking (needs_input).
If everything already agrees, add the missing tests only and say so; do not change production code for its own sake.

EPMCDME-18547 needs no backend change; confirm that DELETE of a category leaves no reference the category list or filters could still return.

Quality: ruff format/check, the category tests (tests/codemie/repository/test_category_usage.py, test_category_repository.py, tests/codemie/service/assistant/test_category_service.py, tests/codemie/rest_api/routers/test_assistant_categories.py), the workflow and hosted-applications router tests you touch, and the OpenAPI snapshot if any schema changes.
Update the MR !5009 description: rebase done, what was checked for EPMCDME-18546, the result.

(Research focus given by caller: trace GET /v1/workflows and GET /v1/hosted-applications?category= line by line against count_category_usage; every place the list can return fewer/more than the count for an admin; existing tests; what DELETE category does to references; previous artifacts; where origin/main differs. Read-only git only.)

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: how many entities use a category, split marketplace/project**
- `src/codemie/repository/category_usage.py:90` `count_category_usage(session, ids)`: three grouped queries (Assistant, WorkflowConfig, HostedApplications) over `jsonb_array_elements_text(model.categories)` (`:66-87`). Marketplace = `is_global IS TRUE` (`:77`); project = every other row (`CASE ... ELSE`, `:81-82`). `live_only` (`deleted_at IS NULL`) is applied to hosted apps only (`:104`). No `mode`, `lifecycle_state`, `shared`, project or user filter anywhere. One row counts once per array element (a duplicate id inside one `categories` array would count twice).
- Consumers: `CategoryRepository.query` (list), `category_service.get_category_stats` (`category_service.py:303-317`) and `delete_category` guard (`:271`). Prior run's spec (`spec.md`, "Behavior") fixes these semantics.

**Purpose B: list workflows by category, marketplace vs project, as an admin**
- Route `GET /v1/workflows` — `src/codemie/rest_api/routers/workflow.py:270-314` `get_workflows`: params `filter_by_user` (default False), `page` (0-based), `per_page` (10), `filters` (JSON-encoded object in the query string, e.g. `{"categories":["id"]}`), `minimal_response` (True), `scope` (`WorkflowScope | None`; enum has only `marketplace`, `workflow_config_index_service.py:36-37`). Delegates to `WorkflowConfigIndexService.run` (`workflow_config_index_service.py:107`). Response `WorkflowListResponse` with `pagination.total` (`:174-177`, total counted over the filtered subquery `:273`).
- **Project list** (no `scope`): modifiers `VisibleToUserModifierPostgres` + `ExcludeAutonomousWorkflowsModifier` (`:124-127`). For `user.is_admin` (and `filter_by_user=False`) the visibility term is only `WorkflowConfig.is_not_global_filter()` = `is_global = false` (`:59-60`, `workflow_config.py:450-451`). Non-admin members get `shared`/admin-project/own terms (`:62-71`). `is_maintainer` is NOT in this branch (maintainer is treated as a member here; the hosted side treats maintainer as platform admin, `access.py:239-241`).
- **Marketplace list** (`scope=marketplace`): `ExcludeAutonomousWorkflowsModifier` + `MarketplaceScopeModifier` (`is_global = true`) — no visibility term at all (`:118-122`, `:83-88`).
- **Both lists** drop `mode != SEQUENTIAL` (`:75-80`). Counts do not look at `mode`. `WorkflowMode.AUTONOMOUS` is "Deprecated" (`workflow_models.py:39-41`); create/update of autonomous is refused (`workflow.py:179-186`, `:507`); migration `1935354d6b50` selects autonomous workflows to copy them into assistants (select at `:84-95`) and the only DELETE in it is the downgrade of assistants (`:519`), so legacy autonomous rows are not shown to be removed.
- Category filter: `WorkflowFilter.FILTER_CONFIG["categories"]` -> `compose_json_array_filter` (`filter_services.py:78-81`, `compose_filter_functions.py:89-111`): any-of, one `categories @> '["id"]'` per id. No existence check of the id (unknown id -> empty list). `is_global` is also a `WorkflowFilter` key (`:82-86`) but is not used by the two lists above.
- Schema: `workflows.is_global` is `NOT NULL DEFAULT false` (`k6l7m8n9o0p1_add_workflow_marketplace_columns.py:27`); model `workflow_config.py:121`. NULL never occurs, so `is_global = false` and "everything else" are the same set. No `deleted_at` on workflows.
- The brief says "see workflow_config_repository.py": that file has no list or filter code; its only `categories` use is `set_publish_state` (`workflow_config_repository.py:39-46`). Publish/marketplace service `workflow_marketplace_service.py:39-50` writes `is_global` + categories there.

**Purpose C: list hosted apps by category, marketplace vs project, as an admin**
- Route `GET /v1/hosted-applications` — `src/codemie/rest_api/routers/hosted_applications.py:241-276` `catalog()`: `scope` (default **`"mine"`**, `:245`), `category` (repeatable list, `:250`), `project`, `q`, `sort`, `cursor`, `limit` (24, 1..100). Delegates to `HostedApplicationCatalog.list_apps` (`service/hosted_applications/catalog.py:534-617`). Response `{items, next_cursor}`: **no total**; counting requires following `next_cursor`.
- Scopes (`catalog.py:69` `SCOPES`, `list_scope` `:95-113`), for a platform admin (`access.is_platform_admin`, admin or maintainer, `access.py:239-241`):
  - `marketplace`: `active AND is_global IS TRUE AND readable` (`:113`).
  - `project`: `active AND readable` (`:103-105`) — **no `is_global` term**; a published (`is_global`) app is in the Project scope too. For non-admins: `project IN user.project_names AND readable` (`:106`), also no `is_global` term.
  - `mine`/`shared`: creator / named-grant based; not relevant to the counts.
- `active` = `lifecycle_state == 'active'` (`:99`). DB constraint `(lifecycle_state='active') = (deleted_at IS NULL)` (`e3b7c1a95d42_add_hosted_applications.py:61`, model `hosted_application.py:78` via CheckConstraint list at `:71-78`; allowed states `active|purging|purged`). `catalog.py:818-819` sets `purging` + `deleted_at` together. So `active` and `deleted_at IS NULL` are the same set: deleted apps are excluded from lists exactly as from the count.
- `readable` (`core/hosted_applications/access.py:258-263`) = eligible internal user EXISTS AND (manager OR viewer). Manager terms include `_platform_admin` (users.is_admin or is_maintainer, `:182-194`), so an eligible platform admin reads every app including `security_state = suspended`. If the admin's `users` row is not an eligible internal user, `readable` is false and every list is empty.
- Category filter: `list_filters` (`catalog.py:134-152`), any-of `categories @> bindparam(JSONB)`; applied in every scope (`:214`). `list_apps` rejects the whole request with `INVALID_FILTER` (400) when any selected id is not in the `categories` table (`:586-588`), more than 50 ids, or >`CATEGORY_ID_MAX_LENGTH` chars (`:78`, `:552`).
- Schema: `hosted_applications.is_global` `NOT NULL DEFAULT false` (`hosted_application.py:123`, migration `:45`); `categories` JSONB NOT NULL default `[]` with GIN (`:116`, `:141-143`). NULL never occurs here either.

**Purpose D: what DELETE of a category does (EPMCDME-18547)**
- `category_service.delete_category` (`category_service.py:239-301`): 404 if missing; `count_category_usage(...).total > 0` -> 409 listing up to 10 names per type; otherwise `session.delete(category)` + commit. `categories` is a plain JSONB id array on assistants, workflows, hosted apps: no FK, no cascade, nothing rewrites the arrays. The comment at `:298` ("all relevant rows locked") is stale: no row lock is taken (spec non-goal, `spec.md` Non-goals).
- Hosted apps with `deleted_at` set are not counted, so a category can be deleted while `purging`/`purged` apps still carry its id. Purge code does not touch `categories` (no `categories` hit in `service/hosted_applications/maintenance.py`).

Other touched code: `src/codemie/service/filter/compose_filter_functions.py`, `service/filter/filter_services.py` (shared filter plumbing used by assistants too).

### Decisions Already in the Code
- Marketplace = `is_global` true; project = the rest — one definition in count (`category_usage.py:77`); hosted `marketplace` scope and workflow `MarketplaceScopeModifier` use the same `is_global IS TRUE` / `= true`; workflow default list uses `= false`. Reason: `spec.md` Behavior; both columns are NOT NULL so no divergence.
- Hosted **Project scope shows every project app for a platform admin and does not exclude published apps** — recorded as CORE-18 ("platform admin's Project tab shows every project's apps, private ones included, as for skills", `docs/superpowers/specs/2026-11-06-EPMCDME-15659-hosted-apps-design.md:553-555, :1097`) and test `test_catalog.py:1123-1144`. Nothing found that says published apps are excluded from Project, and no hosted list parameter splits project vs marketplace inside `scope=project` (`shared`/`status` are `mine`-only, `catalog.py:222`).
- Workflow default list = "not global" (is the Project tab), marketplace list = separate `scope=marketplace`; there is no `scope=project`.
- Workflows list is sequential-only by decision (autonomous deprecated), counts are mode-agnostic: no recorded reason for the difference found.
- Hosted list refuses unknown category ids (400) whereas workflow/assistant filters silently return nothing.
- Hosted category list on the projection drops ids that no longer exist (`projections.py:78`), and stale ids are tolerated on patch (`test_catalog.py:1057-1065`): stale hosted category ids are an anticipated state.
- Convention: JSONB `categories @>` any-of filter on all three entity types; counts use the GIN-indexed `jsonb_array_elements_text`.

### Task Statements Checked Against the Code
- "project workflows ... -> GET /v1/workflows with the categories filter (see workflow_config_repository.py)": **contradicted for the file** — filter lives in `workflow_config_index_service.py` / `filter_services.py:78` / `compose_filter_functions.py:89`; the category goes in the JSON `filters` query param (`filters={"categories":["<id>"]}`), not a `categories=` param. Marketplace needs `scope=marketplace`; project is the call with no `scope`.
- "hosted apps -> GET /v1/hosted-applications?category=<id>": **holds** (`routers/hosted_applications.py:250`) but the default `scope=mine` returns only the caller's own apps; the UI must send `scope=project` or `scope=marketplace`. Paging is by cursor, no total.
- "marketplace = is_global true, project = everything else including NULL, hosted deleted never counted": **holds** (`category_usage.py:75,77,104`); NULL cannot occur for workflows/hosted (NOT NULL), only for `assistants.is_global` (`07418664fdcf_create_assistants.py:46`, out of scope).
- Check 1 (both lists split like counts): marketplace lists **hold** (workflows `is_global = true`; hosted `is_global IS TRUE`). Workflow project list **holds** apart from the autonomous-mode filter. Hosted `scope=project` **contradicted**: also contains `is_global` apps.
- Check 2 (deleted hosted apps excluded): **holds** (`list_scope` `active` + DB CHECK).
- Check 3 (list size equals count for admin): workflows marketplace/project **equal except legacy autonomous rows** (counted, not listed; whether any exist with categories is unverified, needs a data query). Hosted marketplace **equal** for an eligible admin. Hosted project via `scope=project` **list >= count** (list = project + marketplace apps with that category). No case found where the admin sees fewer than the count, other than the autonomous workflows and a non-eligible admin user row.
- "Decision D5 'workflow and hosted-app counts are plain numbers'": **unverified** — no `D5`, "plain number" or "clickable" in any file of the previous run directory (`decisions.jsonl` holds only four gate verdicts; spec/story do not mention it; `plan.md`, `code-review.md`, `technical-analysis.md` of that dir were grepped, not read).
- "EPMCDME-18547 needs no backend change": see Section 6 (holds for lists and filters; one hosted-app residue noted).
- "The branch is behind main": **holds** — 16 commits on origin/main not in HEAD, 6 on HEAD not in origin/main (see Architecture below).

### Consumers of Changed Contracts
Nothing shared is changed by the checks themselves. If a production change were made, the readers are:
- `count_category_usage`: `category_repository.py` (list), `category_service.py:271,317`; tests `tests/codemie/repository/test_category_usage.py`, `tests/codemie/service/assistant/test_category_service.py`.
- `list_scope`/`list_filters`: `HostedApplicationCatalog.list_apps` (`catalog.py:589-597`), `creators_query` (`:180-191`, uses all scopes), `test_catalog.py:1100-1144` (SQL-equality tests of `list_scope`); router `routers/hosted_applications.py:241`, `list_creators` `:279`.
- `WorkflowConfigIndexService.run`/modifiers: routers `workflow.py:260` (sub-workflow picker, `filter_by_user=False`, no scope) and `:306`; `get_users` mirrors the same visibility terms (`workflow_config_index_service.py:193-233`); tests `test_workflow_config_index_service.py`.
- OpenAPI baseline `tests/codemie/rest_api/router_guards/baselines/openapi.json` changes only if a route/schema changes (it grows by 1360 lines on origin/main, see below).

### Architecture and Layers Affected
Router (`routers/workflow.py`, `routers/hosted_applications.py`) -> service (`workflow_config_index_service.py`, `hosted_applications/catalog.py`) -> SQLModel/SQLAlchemy models (`WorkflowConfig`, `HostedApplications`); repository `category_usage.py`; `category_service`. Hosted apps run on an async engine with their own access module (`core/hosted_applications/access.py`); workflows on sync `Session`.

**Branch vs origin/main** (`git diff HEAD...origin/main`, read-only; merge-base `3404508`, origin/main tip `9e8e9ab32`; 543 files / ~51k lines overall):
- Untouched on main: `category_usage.py`, `category_repository.py`, `category_service.py`, `assistant_categories.py` router, `category.py` model, `workflow_config_index_service.py`, `filter/`, `catalog.py`, `core/hosted_applications/access.py`, `routers/workflow.py`, `routers/hosted_applications.py`, the four category test files.
- Changed on main and relevant: `tests/codemie/rest_api/routers/test_hosted_applications_router.py` (2 lines: `APP.routes` filtered by `/v1/hosted-applications` prefix; same file the branch's hosted router tests live in), `tests/codemie/rest_api/router_guards/baselines/openapi.json` (+1347/-13: **the branch's category-field edit to this baseline is the likeliest conflict**), `src/codemie/core/workflow_models/workflow_models.py` (`on_empty` on `WorkflowNextState`, unrelated), `hosted_applications/receiving.py` and `worker.py` (unrelated), `.ai-run/guides/quality-gates.md` (+30) and `architecture/project-structure.md`, new alembic revisions `5c2f8a1d7e94`, `9d3b6e0a4f17` (conversation tables, unrelated), `tests/scripts/test_check_ruff_changed.py`, `test_pre_commit_fast_hook.py`.
- Working tree: `.codemie/codemie-cli.config.json` (the user's) and `.ai-run/sdlc-factory/doctor.json` are modified and uncommitted.

### Integration Points
`category_usage` <-> models via local imports (circular-import avoidance, `:92-95`). Hosted catalog reads `categories` table (`service/hosted_applications/categories.py:34`) and `users`/`user_projects`/`permissions` for access. Workflows list uses `Ability(user).list(entry)` per item (`workflow_config_index_service.py:142-143`), not a filter.

### Patterns and Conventions
Router -> service -> repository layering; JSONB `@>` any-of for category filters; hosted code uses SQL twins of access rules (`access.py`), with SQL-compile-equality unit tests (`test_catalog.py:1100-1144`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists. Relevant: `api/rest-api-patterns.md`, `data/database-patterns.md`, `testing/testing-patterns.md`, `testing/local-verification.md`, `quality-gates.md`, `standards/git-workflow.md`. `docs/hosted-applications/architecture.md:593` (Project tab). Not re-read in depth; guides were not needed to trace the code.

### Architectural Decisions
CORE-18 (platform admin's Project tab = every project's apps) in `docs/superpowers/specs/2026-11-06-EPMCDME-15659-hosted-apps-design.md`. Previous run: `spec.md` (counts semantics), `decisions.jsonl` (gate verdicts only).

### Derived Conventions
Hosted tests assert behaviour on real PostgreSQL (JSONB containment is not available on SQLite).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/repository/test_category_usage.py` (88 lines): mocked `Session`, compiled-SQL string checks (`deleted_at is null` only for hosted, `is true`, two `case when`); no real rows.
- `tests/codemie/service/assistant/test_category_service.py:323-470`: delete/stats with mocked `count_category_usage`, agreement test `:419`. `tests/codemie/rest_api/routers/test_assistant_categories.py` (delete `:561-678`), `tests/codemie/repository/test_category_repository.py`.
- Workflows list: `tests/codemie/service/workflow_config/test_workflow_config_index_service.py` — mocked session, query-text asserts (`:49` admin = `is_global = false AND mode`, `:99` marketplace, `:299` categories adds `@>`). No test with real rows, none comparing to counts.
- Hosted list (real PostgreSQL, `HOSTED_TEST_DATABASE_URL`): `tests/codemie/service/hosted_applications/test_catalog.py` — category filter in every scope (`:756-778`), with project filter (`:782`), cursor/paging (`:811-840`), unknown id (`:796`), platform admin lists every project's apps (`:519-523`), admin marketplace (`:535-543`), `list_scope` SQL equality for admin/member (`:1123-1144`). No test combines a category with a published app in `scope=project`, none asserts a deleted app is absent from a category list, none compares to `count_category_usage`.
- Router: `tests/codemie/rest_api/routers/test_hosted_applications_router.py:844-860` (category passed through, count/length rules).

### Testing Framework and Patterns
pytest + pytest-asyncio; hosted fixtures `database`/`live`/`identity`/`live_app`/`listed`/`set_app` (`tests/codemie/service/hosted_applications/conftest.py:82-264`, `test_catalog.py:719-745`). The `database` fixture builds a per-test schema from the hosted migrations plus `UserDB`, `UserProject`, `Category`, `ShareLink`, `Permission` tables only — **no `workflows` or `assistants` table** (`conftest.py:104-113, :216-222`). Workflow real-DB pattern: `TEST_LOCAL_PG_URL`-gated, per-test schema (`tests/codemie/rest_api/models/test_workflow_mcp_hook_postgres.py:36-57`). Mock-session patterns elsewhere.

### Coverage Gaps
- No real-data test of `count_category_usage` (neither marketplace/project split, nor NULL, nor deleted apps).
- No test that a list and its count agree on the same rows (workflows or hosted).
- No test for workflow categories filter against rows, nor admin project/marketplace split of workflows.
- Whether a PostgreSQL is available in the run environment was not checked (the check was refused by the permission layer and not retried); both real-DB suites skip without their env var.

---

## 5. Configuration and Environment

### Environment Variables
`HOSTED_TEST_DATABASE_URL` (hosted tests, skip when unset, `conftest.py:171-173`); `TEST_LOCAL_PG_URL` (workflow PG tests; `pytest.ini` pins `PG_URL` to a dead port per `test_workflow_mcp_hook_postgres.py` docstring). `ENV=local` forces `is_admin` on at `User` construction (`conftest.py:97`).

### Configuration Files
`tests/codemie/rest_api/router_guards/baselines/openapi.json` (OpenAPI snapshot, changed heavily on main). `Makefile` targets per `.ai-run/guides/quality-gates.md`.

### Feature Flags and Deployment Concerns
None found for these lists. Hosted routes depend on `runtime` being configured (`Depends(runtime)`). No migration relevant.

---

## 6. Risk Indicators

- **Hosted `scope=project` list is wider than the project count** (`catalog.py:103-106` has no `is_global` term; CORE-18 records it as intended). For the same category an admin gets project + marketplace apps; marketplace scope itself agrees. No existing parameter separates them inside `scope=project` (`status`/`shared` are `mine`-only, `catalog.py:222`). Permission model is not what differs, so this is a split gap, not a visibility gap.
- **Workflow lists omit `mode != SEQUENTIAL`; counts do not** (`workflow_config_index_service.py:75-80` vs `category_usage.py:103`). Legacy autonomous rows with a category would make list < count, in both marketplace and project. Existence in data unverified.
- Workflow admin visibility uses `user.is_admin` only (`:59`): a maintainer (platform admin on the hosted side) is a member on the workflow list. Brief says "platform admin"; maintainer case not covered by the checks unless added.
- Hosted admin must be an eligible internal user row for `readable` to hold (`access.py:258-263`); otherwise lists are empty.
- Default `scope=mine` on hosted and no `scope=project` on workflows: the UI/tests must use the right params; the brief's file pointer (`workflow_config_repository.py`) is wrong.
- Hosted list has no total and a max page of 100: "items equals count" tests need cursor following.
- Real-PG test infrastructure is split (hosted fixtures lack `workflows`/`assistants` tables; workflow PG tests are gated on another env var). Speculative: a single test comparing both lists with `count_category_usage` needs the workflows table added to the hosted fixture or two separate tests, one per entity.
- Rebase: the OpenAPI baseline is rewritten on main (+1360) and edited by the branch (Speculative: textual conflict, regenerate rather than merge); tracked working-tree changes (`doctor.json`, `codemie-cli.config.json`) make a plain `git rebase` refuse unless autostash is used, and the task forbids stashing the codemie config (Speculative: needs a decision before the rebase).
- DELETE category (18547): lists and filters cannot return stale references — hosted lists show only `active` apps (`catalog.py:99`), `?category=<deleted-id>` is 400 `INVALID_FILTER` (`:586`), hosted projection drops unknown ids (`projections.py:78`), assistants/workflows with the id block the delete (`category_service.py:271`) so none can remain. Residue: `purging`/`purged` hosted apps keep the removed id in `categories` (not counted, not listed, not recoverable via an API found: trash/restore routes are gone, `test_hosted_applications_router.py:638-642`); concurrent assign-vs-delete is unlocked (spec non-goal). Marketplace-management/ES facet code and iac export were not traced.
- Speculative: the smallest fix for the hosted project split is a narrow additive filter on the hosted list (e.g. an `is_global`-style term for `scope=project`) or sending the split to the UI via the `shared`-style param; changing `list_scope` itself changes who sees what in the Project tab and needs the user's decision (needs_input) per the brief. Speculative: autonomous-mode gap needs either a count change or a list change; both alter shared behaviour (list also feeds the sub-workflow picker, `workflow.py:260`).
- An existing mechanism the brief keeps in place: hosted `list_scope`/`CORE-18` Project tab semantics (consumers: catalog list, creators filter, `test_catalog.py:1123`) — see Existing Implementations, Purpose C.

---

## 7. Summary for Complexity Assessment

Layers touched by the research: router, service (workflow index service, hosted catalog), SQLModel models and one repository helper. The checks themselves are test-only unless a gap is fixed; the file surface is small (tests under `tests/codemie/repository`, `tests/codemie/service/hosted_applications`, `tests/codemie/service/workflow_config`, possibly a new workflow PG test), plus a rebase over 16 main commits that mostly do not overlap (conflict risk: the OpenAPI baseline and `test_hosted_applications_router.py`).

Result of the line-by-line comparison for a platform admin: NULL `is_global` cannot occur for workflows or hosted apps (NOT NULL columns); deleted hosted apps are excluded identically (DB CHECK ties `active` to `deleted_at IS NULL`); workflow marketplace/project lists and the hosted marketplace list agree with the counts apart from legacy autonomous workflows (list drops them, counts do not). One real disagreement: hosted `scope=project` returns published apps as well, so it exceeds the project count (documented CORE-18 behaviour, not a permission restriction). No case where an admin sees fewer items than the count other than autonomous workflows.

Test posture: hosted category filter is well covered on real PostgreSQL; workflow category filter and `count_category_usage` are covered only by mocked SQL-text tests; nothing compares a list with its count. Real-DB tests skip without an env var, and whether a database is available here is unverified. Novelty low; risks are the semantic gap above, which needs a user decision before any production change, and the rebase mechanics with a dirty working tree.

---

## 8. External References

None named by the task (the previous run's directory is in-repo and was read: `spec.md`, `story.md`, `decisions.jsonl`; `plan.md`, `code-review.md`, `technical-analysis.md` there were only grepped for D5 and "plain number"/"clickable", no hit). MR !5009 / Jira tickets are not reachable from the filesystem and were not read.
