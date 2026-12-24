# Skills use platform categories (EPMCDME-19224) and assistant duplicate-category fix (EPMCDME-19178) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Skills store and filter by platform category ids, count in category usage, block category delete, and migrate once; an assistant sent `[c, c]` stores `[c]`.

**Architecture:** Task 1 is the bug fix (own commit). Tasks 2-12 are the skills work: one new 422 service method, a per-source marketplace expression in `category_usage`, `list[str]` skill models, one shared resolution rule in the alembic migration and the startup script, and the enum removed last so every intermediate commit imports cleanly.

**Tech Stack:** Python, FastAPI, SQLModel/SQLAlchemy, PostgreSQL JSONB, alembic, pytest.

**Spec:** `docs/superpowers/tasks/2026-12-17-skills-platform-categories/spec.md` (research: `technical-analysis.md`, same folder). Work only in this worktree; do not read `.env`.

**Commits:** Per task using the repository's existing convention, one commit per task. Task 1 commits as `EPMCDME-19178: Store an assistant category once when it is sent twice`. Tasks 2-12 commit with prefix `EPMCDME-19224:`. Task 13 produces an uncommitted file in the task dir. Do not run the whole-suite gates (ruff, full pytest, `check_alembic_heads`): the flow runs them later. Run only the named test files per task.

## Global Constraints

- **Test environment:** Python dependencies are not installed on this Windows host. Every pytest, ruff and script check runs from Git Bash through the wrapper, never bare `pytest`, `poetry run` or `make`:
  - `bash /c/Codemie-repo/EPMCDME-17254-brief/run-tests.sh pytest <files> -v`
  - `bash /c/Codemie-repo/EPMCDME-17254-brief/run-tests.sh ruff check src tests`
  - `bash /c/Codemie-repo/EPMCDME-17254-brief/run-tests.sh python scripts/check_alembic_heads.py`

  The wrapper uses this worktree and a throwaway PostgreSQL and already sets `TEST_LOCAL_PG_URL`. The PostgreSQL tests in Tasks 4 and 11 must PASS, not be skipped. The same wrapper is used for the later quality gates. In the tasks below, `RT` stands for `bash /c/Codemie-repo/EPMCDME-17254-brief/run-tests.sh`.
- Skill category limit stays 3 (`MAX_CATEGORIES_PER_SKILL`, `models/skill.py:142`); no new literal 3.
- Invalid or old-enum skill category ids: 422 `Invalid category IDs: [...]` naming the ids. No compatibility mapping.
- Marketplace skill = `Skill.visibility == SkillVisibility.PUBLIC`; everything else (private included) is project. No `is_global`, no soft delete on skills.
- Resolution rule (migration and startup): id, else same name (`ix_categories_name` is unique), else insert default id and name with `ON CONFLICT DO NOTHING` then select by name, else "Other". "Talent Acquisition" (`talent-acquisition`) and "Other" (`other`) are always ensured; other targets only when a skill uses them.
- Mapping: development->`engineering`; testing, code_review->`quality-assurance`; data_analysis->`data-analytics`; documentation->`knowledge-management`; interview, talent_acquisition->Talent Acquisition; other->Other; the other 18 old values -> same id with `-` for `_`; an id already on the platform list stays; unknown -> Other.
- New files carry the EPAM Apache header; migration id is 12 hex, `down_revision = "5b8e3a7c9d14"`.
- Sync `Session(Category.get_engine())` and `ExtendedHTTPException` in services; follow `.ai-run/guides/` (layered architecture, testing patterns incl. PG migration test pattern).

## Review Focus

- A skill stored with `["a","a"]` or NULL/JSON-null categories must count once / not break the usage query (Task 4 tests).
- A category used only by private skills: delete returns 409 naming them (Task 5).
- Platform list empty or unreadable at startup: preconfigured skills keep their categories, never `[]` (Task 9).
- Admin-made category named "Other" or "Talent Acquisition" under a UUID: reused by name in migration and startup (Tasks 9, 11).
- Old enum value in a saved Skills-list link or API client: filter returns empty list; create/update returns 422 (Tasks 6, 7).

## Negative constraints (pass done)

No old-value acceptance (T6 test); no `is_global`/soft delete on skills (T4); no assistant data migration (T1); publish-preview untouched (T1); no recreation of unused targets and no downgrade restore or backup table (T11); filter ids not validated (T7); startup never writes `[]` (T9); no response-shape change beyond two count fields (T4); no category-management permissions, SDK, UI (none planned).

---

### Task 1: Assistant stores a category once (EPMCDME-19178)

**Test-first:** yes - assistant create, update, sub-assistant settings and publish with `categories=["c","c"]` end with stored `["c"]`; `["b","a","b"]` keeps `["b","a"]`; unknown id still rejected.

**Files:**
- Modify: `src/codemie/rest_api/models/assistant.py:1167-1177` (`_check_categories` assigns `self.categories = validate_category_ids(...)`)
- Modify: `src/codemie/rest_api/routers/assistant/management.py:472-476` (apply the validated list, not `request.categories`)
- Modify: `src/codemie/rest_api/routers/assistant/_sub_assistants.py:144-145` and `:366` (`_validate_publish_marketplace` assigns the validated list to the request/assistant)
- Modify: `src/codemie/rest_api/routers/assistant/marketplace.py:581-592` (publish assigns the validated list)
- Test: `tests/codemie/rest_api/routers/test_assistant_categories.py`, `tests/codemie/service/assistant/test_category_service.py` (`TestValidateCategoryIds`), `tests/codemie/rest_api/routers/test_contract_baseline.py:416`

**Interfaces:** Produces: every assistant write site stores the list returned by `DatabaseCategoryService.validate_category_ids(ids, required=...) -> list[str]` (deduplicated, sent order). Task 3 builds on the same return contract. Publish-preview (`marketplace.py:369`) is not changed.

- [ ] Write the failing tests in `test_assistant_categories.py` per the Test-first line (one per site: create via model save, update, sub-assistant settings, marketplace publish). Run `RT pytest tests/codemie/rest_api/routers/test_assistant_categories.py -v`; expect FAIL with `["c","c"]` stored.
- [ ] Assign the validated result at each listed site; keep the `ValueError` / `required=True` behavior as is. Update the mocks that patch `validate_category_ids` (`tests/codemie/rest_api/routers/test_contract_baseline.py:416`, assistant category tests) to return a list (`side_effect=lambda ids, **kw: list(dict.fromkeys(ids))`).
- [ ] Run `RT pytest tests/codemie/rest_api/routers/test_assistant_categories.py tests/codemie/service/assistant/test_category_service.py tests/codemie/rest_api/routers/test_contract_baseline.py -v`; expect PASS. Commit.

### Task 2: Category count source carries its own marketplace expression

**Test-first:** yes - `_sources()` rows for Assistant, WorkflowConfig, HostedApplications keep today's SQL shape; the grouped query no longer reads `model.is_global`; the inner select contains `jsonb_typeof(categories) = 'array'`; existing counts tests still pass.

**Files:**
- Modify: `src/codemie/repository/category_usage.py:68-151`
- Test: `tests/codemie/repository/test_category_usage.py`

**Interfaces:** Produces `_Source` NamedTuple `(model, live_only: bool, kind: str, marketplace: ColumnElement[bool], marketplace_attr: str, project_attr: str)`; `_sources() -> tuple[_Source, ...]` (assistants/workflows use `Model.is_global.is_(True)`, hosted apps likewise). `_grouped_counts(session, source, category_ids)` labels `source.marketplace`. `_in_use` gains the `jsonb_typeof == 'array'` guard (shared by counts and names).

- [ ] Update `test_category_usage.py` expectations to the `_Source` shape and add the typeof assertion; run it with `RT pytest tests/codemie/repository/test_category_usage.py -v`, expect FAIL.
- [ ] Refactor `_sources`, `_grouped_counts`, `count_category_usage`, `category_usage_names` to the `_Source` shape; keep behavior otherwise.
- [ ] Run `RT pytest tests/codemie/repository/test_category_usage.py tests/codemie/service/assistant/test_category_service.py -v`; expect PASS. Commit `EPMCDME-19224:`.

### Task 3: One service method returns the normalised list or raises 422

**Test-first:** yes - `["a","b","a"]` with both on the table returns `["a","b"]`; `["a","x","y"]` raises `ExtendedHTTPException` 422 whose message is `Invalid category IDs: ['x', 'y']` (sent order); `[]` returns `[]`.

**Files:**
- Modify: `src/codemie/service/assistant/category_service.py` (new method after `validate_category_ids`, :106)
- Test: `tests/codemie/service/assistant/test_category_service.py`

**Interfaces:** Produces `DatabaseCategoryService.require_valid_category_ids(self, category_ids: list[str]) -> list[str]`, built on `_get_categories_by_ids`; used by Tasks 6 (skill create, update, publish). Leave `validate_category_ids` and the hosted-app `require_existing` untouched.

- [ ] Write the failing tests; run `RT pytest tests/codemie/service/assistant/test_category_service.py -k require_valid -v`; expect FAIL (no attribute).
- [ ] Implement as described (details in the 422 body via `ExtendedHTTPException(code=422, message="Invalid category IDs: [...]")`, same fields as :278-282). Run the same command; expect PASS. Commit `EPMCDME-19224:`.

### Task 4: Skills in usage counts and category responses

**Test-first:** yes - `count_category_usage` returns `marketplace_skills` for a `public` skill and `project_skills` for `private` and `project` ones; a skill listing a category twice counts once; `total` includes skills; `as_counts()` has `marketplace_skill_count`, `project_skill_count`; `CategoryResponse` serialises `marketplaceSkillCount`, `projectSkillCount` (default 0). PG parity (the wrapper sets `TEST_LOCAL_PG_URL`; must PASS, not skip): rows with SQL NULL, JSON null, scalar `categories` do not raise and count nothing.

**Files:**
- Modify: `src/codemie/repository/category_usage.py` (`CategoryUsage` fields + `total` + `as_counts`; `_sources()` gains `_Source(Skill, False, "skills", Skill.visibility == SkillVisibility.PUBLIC, "marketplace_skills", "project_skills")`, local import like the others)
- Modify: `src/codemie/rest_api/models/category.py:92-94` (two fields after the hosted-app ones, same `Field(default=0, serialization_alias=...)` style)
- Test: `tests/codemie/repository/test_category_usage.py`, `tests/codemie/repository/test_category_repository.py`, `tests/codemie/rest_api/routers/test_contract_baseline.py` (`STATS` fixture :668-737), `tests/codemie/rest_api/models/test_workflow_category_lists_postgres.py`

**Interfaces:** Consumes `_Source` from Task 2. Produces `CategoryUsage.marketplace_skills`, `.project_skills`; router `CategoryResponse(**as_counts())` in `routers/category.py:124,161,202` needs no change (list, get, create, update).

- [ ] Write the failing tests above; run the four files with `RT pytest <files> -v`; expect FAIL.
- [ ] Implement the fields, the source and the response fields.
- [ ] Run the same files; expect PASS with the PostgreSQL tests passed, not skipped. Commit `EPMCDME-19224:`.

### Task 5: Delete guard counts and names skills

**Test-first:** yes - deleting a category used only by one private skill returns 409 `Cannot delete category` containing `1 assigned skills (<skill name>)`; with 11 skills only 10 names listed; assistants/workflows/hosted-app cases unchanged.

**Files:**
- Modify: `src/codemie/service/assistant/category_service.py:37,238-288` (add `"skills": "skills"` to `_USAGE_LABELS`; build the counts by looping `_sources()` instead of the kind map at :267-271)
- Test: `tests/codemie/service/assistant/test_category_service.py` (delete tests :352-419, stats :437)

**Interfaces:** Consumes `_Source`, `CategoryUsage` attrs (Tasks 2, 4) and `category_usage_names(session, id, kinds, limit)`.

- [ ] Add the failing skill tests next to the existing per-kind ones; run `RT pytest tests/codemie/service/assistant/test_category_service.py -v`; expect FAIL.
- [ ] Implement; run again; expect PASS. Commit `EPMCDME-19224:`.

### Task 6: Skill models and service use validated platform ids

**Test-first:** yes - create/update/publish with a platform id store it and a duplicate once (`["a","a"]` -> `["a"]`); `["development"]` returns 422 naming `development`; more than 3 still rejected; `to_list_response`/`to_detail_response` return stored values including ones not on any list.

**Files:**
- Modify: `src/codemie/rest_api/models/skill.py:243,313,412,520,541,716,744` (`categories: list[str]`; converters stop filtering; keep limit-3 validators :293,:365,:419; `SkillCategory` stays defined until Task 12)
- Modify: `src/codemie/service/skill_service.py:572,683-684,1333-1374` (assign `category_service.require_valid_category_ids(...)`; import keeps `categories=[]`)
- Modify: `src/codemie/rest_api/routers/skill.py:744-746` (pass `request.categories` as is)
- Test: `tests/codemie/service/test_skill_service.py`, `tests/codemie/rest_api/routers/test_skill_router.py`, `tests/codemie/rest_api/models/test_skill_response_format.py`

**Interfaces:** Consumes `category_service.require_valid_category_ids` (Task 3).

- [ ] Rewrite the enum-based skill tests to platform ids (patch `category_service`) and add the cases above; run the three files with `RT pytest <files> -v`; expect FAIL.
- [ ] Implement; run; expect PASS. Commit `EPMCDME-19224:`.

### Task 7: Skills list filter and category list use platform ids

**Test-first:** yes - `categories=a,b` filters with OR-ed `@>` in project and marketplace scope; an unknown id returns an empty list, not 400; `GET /v1/skills/categories` returns `[{"value": id, "label": name}]` ordered by name from `category_service.get_categories()`, with `response_model=list[SkillCategoryResponse]`.

**Files:**
- Modify: `src/codemie/rest_api/routers/skill.py:166-198` (delete `_parse_categories` enum conversion; parse to `list[str]`), `:274`, `:333-343` (docstring line: a view of the platform category list kept for the UI contract)
- Modify: `src/codemie/service/skill_service.py:338` and `src/codemie/repository/skill_repository.py:268,298-302,471,543` (type `list[str]`, `json.dumps([c])`)
- Test: `tests/codemie/rest_api/routers/test_skill_router.py`, `tests/codemie/repository/test_skill_repository.py`, `tests/codemie/service/test_skill_service.py`

- [ ] Write the failing tests; run the three files with `RT pytest <files> -v`; expect FAIL.
- [ ] Implement; run; expect PASS. Commit `EPMCDME-19224:`.

### Task 8: Skill generator reads the platform list once per call

**Test-first:** yes - `generate_skill_details` and `refine_skill_details` call `category_service.get_categories()` once each; the prompt context carries `{id, name, description}` per category; `_validate_categories(ids, snapshot)` keeps only snapshot ids, in order, capped at `MAX_CATEGORIES_PER_SKILL`; prompt example values are platform ids.

**Files:**
- Modify: `src/codemie/service/skill_generator_service.py:79,129,178-203,264` (remove `_SKILL_CATEGORIES`; snapshot passed to prompt and `_validate_categories`, also from `_apply_field_category_recommendations`; use `filter_valid_category_ids` semantics against the snapshot)
- Modify: `src/codemie/templates/agents/skill_generator_prompt.py:157,605` (`["development","code_review"]` -> `["engineering","quality-assurance"]`); leave the other prompt wording alone
- Create: `tests/codemie/service/test_skill_generator_service.py` (does not exist yet; this task creates it, with the EPAM Apache header)
- Test: `tests/codemie/service/test_skill_generator_token_metrics.py` (existing; run it, update only if the removed `_SKILL_CATEGORIES` or the new snapshot argument breaks it)

**Interfaces:** `_validate_categories(ids, snapshot)` is covered by the new test file.

- [ ] Create `test_skill_generator_service.py` with the failing tests; run `RT pytest tests/codemie/service/test_skill_generator_service.py -v`; expect FAIL.
- [ ] Implement; run `RT pytest tests/codemie/service/test_skill_generator_service.py tests/codemie/service/test_skill_generator_token_metrics.py -v`; expect PASS. Commit `EPMCDME-19224:`.

### Task 9: Preconfigured skills and templates on platform ids

**Test-first:** yes - template categories resolve by id, else name (admin UUID "Talent Acquisition" is used), else get inserted with default id and name, else "Other"; platform list empty or read error -> the `categories` key is absent from the update and create payload (never `[]`); every `config/templates/skill/*.yaml` category is a seed id from `config/categories/assistant-categories.yaml` or `talent-acquisition`/`other`.

**Files:**
- Modify: `src/external/deployment_scripts/preconfigured_skills.py:36,224-260` (new `_resolve_template_categories(ids: list[str]) -> list[str] | None`; default names read from `assistant-categories.yaml` plus the two new rows; remove the `SkillCategory` filter)
- Modify: the 8 files in `config/templates/skill/*.yaml`: development->`engineering`; documentation->`knowledge-management`; interview->`talent-acquisition`; business_analysis->`business-analysis`; project_management->`project-management`; `system_design`->`architecture` (deduplicated, `solution-architect` ends `[architecture, knowledge-management]`); presales/architecture unchanged
- Test: `tests/external/deployment_scripts/test_preconfigured_skills.py:45,62,151-173`

**Interfaces:** `_resolve_template_categories` returns `None` when the platform list is unreadable or empty.

- [ ] Rewrite the old-value tests and add the cases above; run `RT pytest tests/external/deployment_scripts/test_preconfigured_skills.py -v`; expect FAIL.
- [ ] Implement; run; expect PASS. Commit `EPMCDME-19224:`.

### Task 10: IaC skill export carries category names

**Test-first:** yes - exporting a skill with stored ids `["b-id","a-id"]` yields the sorted resolved names via `resolver.resolve_many("category", ids, ExportScope(project=...))`; `SkillExporter` takes a `NameResolver` like `AssistantExporter`.

**Files:**
- Modify: `src/codemie/service/iac_export/exporters/skill.py:39,50` (and the exporter registration where `AssistantExporter` receives its resolver, `exporters/assistant.py:344-354,407,415`)
- Test: `tests/codemie/service/iac_export/exporters/test_skill.py`, `tests/codemie/rest_api/routers/test_export_invariants.py:223-232`, `tests/codemie/rest_api/routers/test_export_roundtrip.py:185-195`

- [ ] Write the failing tests (stored values are strings, not enum members); run the three files with `RT pytest <files> -v`; expect FAIL.
- [ ] Implement; run; expect PASS. Commit `EPMCDME-19224:`.

### Task 11: Alembic data migration of skill categories

**Test-first:** yes - PG test (the wrapper sets `TEST_LOCAL_PG_URL`; load the revision by path as in `tests/external/alembic/test_mcp_rows_migration_postgres.py:41-87`, fresh schema per test) with one test per case: target missing (inserted), target under another id (admin-made "Quality Assurance" UUID reused by name), deleted 18-value target used by a skill (recreated), deleted unused target not recreated, Talent Acquisition under a UUID, `testing`+`code_review` -> one `quality-assurance`, SQL NULL, `[]`, JSON null, scalar, object (all untouched), non-string element skipped, unknown value -> Other, id already on the list unchanged, re-run changes nothing, Talent Acquisition and Other ensured on an empty skills table, never more entries than before, downgrade is a no-op.

**Files:**
- Create: `src/external/alembic/versions/<12hex>_skills_use_platform_categories.py` (`down_revision = "5b8e3a7c9d14"`; one module-level `_MAPPING: dict[str, str]` old value -> target id, one `_SEED: dict[str, str]` id -> default name for the 18 YAML rows plus the two new; raw SQL via `op.get_bind()`; only rows with `jsonb_typeof(categories) = 'array'` read; only changed rows updated; `downgrade()` is `pass`)
- Test: `tests/external/alembic/test_skill_categories_migration_postgres.py`

- [ ] Write the failing PG tests; run `RT pytest tests/external/alembic/test_skill_categories_migration_postgres.py -v`; expect FAIL (revision missing).
- [ ] Implement the migration per the Global Constraints rule.
- [ ] Run the same command; expect PASS with no skips (a skipped run is not evidence). Commit `EPMCDME-19224:`.

### Task 12: Remove the SkillCategory enum

**Test-first:** no - removal is verified by import and the existing suites.

**Files:**
- Modify: `src/codemie/rest_api/models/skill.py:87` (delete `SkillCategory`) and any remaining import in `routers/skill.py:33`, `skill_repository.py:33`, `skill_service.py:50`, `skill_generator_service.py:27`, `src/external/deployment_scripts/preconfigured_skills.py:36`
- Modify: remaining test imports of `SkillCategory` (`tests/codemie/rest_api/routers/test_skill_router.py`, `tests/codemie/service/test_skill_service.py`, `tests/codemie/repository/test_skill_repository.py`, `tests/codemie/rest_api/models/test_skill_response_format.py`, `tests/codemie/rest_api/routers/test_export_invariants.py`, `tests/codemie/rest_api/routers/test_export_roundtrip.py`, `tests/codemie/service/iac_export/exporters/test_skill.py`, `tests/external/deployment_scripts/test_preconfigured_skills.py`)

- [ ] Delete the enum; `Grep` `SkillCategory` under `src` and `tests` must return nothing; fix leftovers.
- [ ] Run the test files listed above plus `tests/codemie/repository/test_category_usage.py`, `tests/codemie/service/assistant/test_category_service.py` and `tests/codemie/service/test_skill_generator_service.py` with `RT pytest <files> -v`; expect PASS. Commit `EPMCDME-19224:`.

### Task 13: Stand-alone SQL for the MR description

**Test-first:** no - a document; verify against the PG test database from Task 11 through the wrapper.

**Files:**
- Create: `docs/superpowers/tasks/2026-12-17-skills-platform-categories/mr-rerun.sql` (not in `src`, not committed)

- [ ] Write the file: (1) the migration's mapping statements as idempotent stand-alone SQL (same mapping and resolution rule as `_MAPPING`/`_SEED` in Task 11) to re-run after rollout; (2) check `SELECT count(*) FROM skills s WHERE jsonb_typeof(s.categories) = 'array' AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(s.categories) v WHERE v NOT IN (SELECT id FROM categories));` (expected 0); (3) `SELECT jsonb_typeof(categories), count(*) FROM skills GROUP BY 1;` (before release). Header comment: take a DB backup first; migration is one-way; old and new versions must not serve together.
- [ ] If the wrapper's PostgreSQL is reachable, run the re-run SQL on a migrated test schema and confirm it changes 0 rows.
