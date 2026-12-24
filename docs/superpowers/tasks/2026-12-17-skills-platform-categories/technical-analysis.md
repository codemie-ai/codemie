# Technical Research

**Task**: skills categories category-usage migration (EPMCDME-19224, bug EPMCDME-19178)
**Generated**: 2026-12-17
**Research path**: filesystem

---

## 1. Original Context

The full requirements are in the brief at `C:\Codemie-repo\EPMCDME-17254-brief\backend.md` (read in full; treated as the task description). Its content, condensed only where noted, is:

- Story EPMCDME-17254, sub-task EPMCDME-19224, prefix `EPMCDME-19224:`; bug EPMCDME-19178 goes in its own commit `EPMCDME-19178: Store an assistant category once when it is sent twice`, same MR. Assistants, workflows, hosted apps are already counted (!5009); this run adds skills.
- AC-19: skill create/edit categories come from the platform categories (admin page); an id not on the list is rejected. AC-20: on release every skill with an old fixed category is moved to a platform category; none left off-list. AC-21: category list, single category, create and update responses carry marketplace (public) and project skill counts; total includes them. AC-23 (negative): deleting a category used only by skills is refused, and the refusal names the skills. AC-24/25 backend: Skills list filters by platform category ids in project and marketplace scope.
- Team decisions 2026-12-17: mapping development->`engineering`; testing, code_review->`quality-assurance`; data_analysis->`data-analytics`; documentation->`knowledge-management`; interview, talent_acquisition->new "Talent Acquisition"; other->new "Other"; the other 18 values -> same id with `-` for `_`. Private skills "identical to assistants, workflows and apps": marketplace = public, project = everything else incl. private; private are in the total, block delete, and are named in the refusal.
- API contract shared with UI run: responses gain `marketplaceSkillCount`, `projectSkillCount` (int, default 0) beside the hosted-app ones; `GET /v1/skills/categories` keeps path and `[{value,label}]` (value = platform id, label = name); skill requests/responses/`categories` filter carry platform ids, limit 3.
- Proposed, unconfirmed (confirm at spec gate): reuse a same-named category else create with default id/name when a target is missing; ids `talent-acquisition`, `other`; unmapped value -> "Other"; template `system_design` -> `architecture`; old enum values from API clients rejected naming the invalid ids.
- Migration cases: target missing or present under another id (names unique `ix_categories_name`, admin-made ids are UUIDs); `testing`+`code_review` -> `quality-assurance` once; NULL, empty, unknown values; re-run on already migrated DB; single alembic head after rebase.
- Bug EPMCDME-19178: assistant saved with `[c, c]` is stored and returned `[c, c]`; expected `[c]` in sent order; `validate_category_ids` returns deduped list but callers discard it; create, update and both publish paths must store once; skills store the returned list; no data migration for assistants; harness tests in `codemie_test_harness` need owner changes (mention in MR).
- Out of scope: who may manage categories; SDK and CodeMie Code support. Checks: tests per criterion incl. migration on PostgreSQL, `python scripts/check_alembic_heads.py`, ruff check/format, affected suites (list in brief). Rules: no `.env` reads, ask before push/MR/comments, Draft MR, work only in this worktree.
- Task also says: verify every file/line pointer in the brief against the working tree and list wrong or stale ones (see Section 2, "Brief pointer verification").

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A - count how many items use a category (marketplace vs project), for the list, single, create and update responses**
- `src/codemie/repository/category_usage.py:33` `CategoryUsage` (six counts + `total`, `as_counts()` at :55); `_sources()` :78 (assistants, workflows, hosted apps; `live_only` flag only for hosted apps); `_grouped_counts()` :92 reads `model.is_global` at :104 and treats `is_global IS TRUE` as marketplace, everything else (incl. NULL) as project (:111-:117); `count_category_usage()` :124 = one grouped query per source; `category_usage_names()` :139.
- Consumers: `repository/category_repository.py:43,52` (list), `service/assistant/category_service.py:265,273,304` (delete guard, stats), `routers/category.py:124,161,202` (get/create/update responses, all `CategoryResponse(**dict)` with `as_counts()` keys). `CategoryResponse` at `rest_api/models/category.py:82` has the six count fields with camelCase `serialization_alias` (hosted app at :92-:93), `total_usage_count` :94; no skill fields.
- `Skill` has no `is_global` and no `deleted_at` (0 matches in `models/skill.py`); public-ness is `visibility` (`SkillVisibility` private/project/public, `models/skill.py:54`). `Skill.categories` is `list[str]` JSONB (`:592`), column nullable in the original migration (`2a6ae7125bd7_add_skills.py:44`), GIN index `ix_skill_categories` (`:626`). Skill name column is `name`, so `category_usage_names` `model.name` works for it.
- Tests: `tests/codemie/repository/test_category_usage.py` (mock-session SQL-shape tests, one-count-per-item), `test_category_repository.py`, `tests/codemie/service/assistant/test_category_service.py` (delete per kind `:352-:419`, stats `:437`), `tests/codemie/rest_api/models/test_workflow_category_lists_postgres.py` (PG parity of counts vs lists).

**Purpose B - refuse deleting a category in use, naming the items**
- `category_service.py:238-288` `delete_category`: `count_category_usage` then `counts` dict per kind (:267-271), `_USAGE_LABELS` :37 (`assistants`, `workflows`, `hosted_apps`->"hosted applications"), `_MAX_NAMES = 10` :36, 409 "Cannot delete category" with `"N assigned <label> (<names>)"` joined by " and " (:274-281). Comment :284 notes count-then-delete takes no row lock.

**Purpose C - validate and store a skill's categories as platform ids**
- Today skills use the closed enum `SkillCategory` (`models/skill.py:87`, 26 values). Typed with it: `SkillCreateRequest.categories` :243, `SkillUpdateRequest` :313, `PublishToMarketplaceRequest` :412, `SkillListResponse` :520, `SkillDetailResponse` :541; `to_list_response` :716 and `to_detail_response` :744 silently drop values outside the enum. Limit-3 validators :293, :365, :419 (`MAX_CATEGORIES_PER_SKILL` :142).
- Platform side: `category_service.validate_category_ids` (`category_service.py:75`: raises `ValidationException` when `required`, else `ValueError`, message `Invalid category IDs: [...]`; returns `list(dict.fromkeys(ids))` :106), `filter_valid_category_ids` :108, `enrich_categories` :132, `get_categories` :64 (sorted by name). Request-type precedent: `CategoryIds`/`RequiredCategoryIds` (`models/category.py:73-74`, max 3, rejects duplicates) used by `hosted_application_requests.py:65,98,177`; hosted-app lookup `service/hosted_applications/categories.py:42` `require_existing` -> 422 `INVALID_CATEGORIES`.
- Skill write paths: `skill_service.py:572` create (`[c.value for c in request.categories]`), `:683-684` `_build_skill_updates`, `:931` import (`categories=[]`), `:1333-1374` `publish_to_marketplace` (writes `categories` list straight into updates, no validation; the router `routers/skill.py:744-746` passes the enum list).
- Platform seed: `config/categories/assistant-categories.yaml` has 18 ids (migration-modernization, support, business-analysis, product-management, data-analytics, engineering, quality-assurance, devops, security, compliance, project-management, customer-experience, monitoring-alerts, ui-ux-design, knowledge-management, training, architecture, presales). All 18 straight-mapped enum values and all 4 named targets (engineering, quality-assurance, data-analytics, knowledge-management) exist in it; only "Talent Acquisition" and "Other" are absent. Read by `alembic/versions/f7a9b2c4d5e6_create_categories_table.py:25-61` with `ON CONFLICT (id) DO NOTHING` only (a name collision under a different id would hit the unique name index). Rest of the `categories` table: `ix_categories_name` unique (`:78`); `create_category` gives UUID ids (`category_service.py:157`).

**Purpose D - filter the Skills list by category**
- `routers/skill.py:274` reads `filters["categories"]`; `_parse_categories` :166-198 converts to `SkillCategory` (400 "Invalid category value", help lists enum values); `skill_service.list_skills` :338 -> `SkillRepository.list_accessible_to_user` (`skill_repository.py:471,543`) -> `_apply_skill_filters` (`:268`, filter at :298-302 using `Skill.categories.op("@>")(json.dumps([c.value]))`, OR-ed). Scope handling (marketplace / project / project_with_marketplace) is separate (`routers/skill.py:230-298`).
- Favorites filter `user_preferences_service.py:159-161` already filters skills by raw strings (`Skill.categories.contains([cat])`).

**Purpose E - list available skill categories**
- `routers/skill.py:333-343` returns `[{"value": c.value, "label": c.value.replace("_"," ").title()} for c in SkillCategory]`; `SkillCategoryResponse` `models/skill.py:486` (`value`, `label`) exists but the route has no `response_model`.

**Purpose F - AI generation and startup seeding of skill categories**
- `service/skill_generator_service.py:79` `_SKILL_CATEGORIES = [c.value for c in SkillCategory]` computed at import; used at :129 and :264 in prompts; `_validate_categories` :178-183 keeps only enum values, cap 3 (also used by `_apply_field_category_recommendations` :197-203). Prompt examples use old values: `templates/agents/skill_generator_prompt.py:157,605` (`["development","code_review"]`).
- `external/deployment_scripts/preconfigured_skills.py:224` filters template categories by `SkillCategory` and writes them (:234 update, :260 create) on every startup; `rest_api/main.py:578-579` runs alembic, then :589-590 `manage_preconfigured_assistants()`, `manage_preconfigured_skills()`. Tests: `tests/external/deployment_scripts/test_preconfigured_skills.py:45,62,151-173` use old values and assert invalid ones are filtered.
- Templates `config/templates/skill/*.yaml` (8 files, all carry old values): azure-devops-work-item-fields (development, project_management), codemie-speech-presentation-content (documentation, presales), diagram-generator (architecture, documentation), interview-assessment (project_management, interview), linkedin-ai-content (interview, presales), meeting-summary (project_management, business_analysis, documentation), solution-architect (architecture, system_design, documentation), technical-documentation-writer (documentation). `system_design` is in no list and is dropped today by :224.

**Other touched code**
- `service/iac_export/exporters/skill.py:50` `sorted(c.value for c in skill.categories)` (needs enum members); `SkillSpec.categories: list[str]` :39. Assistant exporter resolves category ids to names (`exporters/assistant.py:346-354`); skill exporter does not.
- `rest_api/models/user_reactions.py:72` field is already `list[str]` (the SkillCategory mention is a comment); `routers/user.py:397` passes `skill.categories` through. `service/monitoring/skill_monitoring_service.py:61` joins `skill.categories` into a metric attribute.

**Bug EPMCDME-19178 (assistant categories)**
- `models/assistant.py:1167-1177` `_check_categories` calls `validate_category_ids(self.categories)` and discards the result (reached through `validate_fields` :1136, called from `models/base.py:200,216,540,554` on save). Assistant `categories` field `:453` (request, `max_length=3`), `:603`, storage `:892`.
- Discarded or bypassed elsewhere: `routers/assistant/management.py:472` (update; `AssistantRepository().update(assistant, request, user)` at :476 applies the request list); `routers/assistant/_sub_assistants.py:144` (`validate_category_ids(settings.categories, required=True)` then :145 `sub_assistant.categories = settings.categories`); `_sub_assistants.py:366` inside `_validate_publish_marketplace` (:355), called at `routers/assistant/marketplace.py:581`, which then assigns `assistant.categories = request.categories` at :592. Publish-preview sets `assistant.categories = request.categories` at :369 (no validation call).
- Callers that do use the return value: `routers/workflow.py:540` and `:718` (`workflow_config.categories = request.categories = validate_category_ids(...)`), `service/assistant_generator_service.py:730`.
- Tests: `tests/codemie/rest_api/routers/test_assistant_categories.py`, `test_category_service.py` (`TestValidateCategoryIds` :84), `test_contract_baseline.py:416` patches `validate_category_ids`.

### Decisions Already in the Code
- Marketplace/project split is read from a boolean `is_global` on the source model, NULL counts as project (`category_usage.py:104,111`). Skills store the same fact in `visibility`. No recorded reason.
- Hosted apps are the only source filtered by soft delete (`_sources()` `live_only`, `category_usage.py:78-89`). Skills have no soft delete (hard delete `skill_repository.py:455`).
- Convention for repeated categories: workflows dedupe and store the returned list (`workflow.py:540`); hosted apps reject duplicates at the type level (`category.py:62-64`, 422); assistants currently store them as sent.
- Convention for invalid ids: assistants/workflows go through `validate_category_ids` (`ValueError` or `ValidationException`); hosted apps return 422 `INVALID_CATEGORIES` naming ids (`hosted_applications/categories.py:47`).
- Usage counts count an item once per category even if repeated (`category_usage.py:99-100`, distinct unnest), so stored duplicates do not inflate counts (brief's claim holds).
- Startup order: migrations first, preconfigured skills after (`main.py:578-590`); `create_or_update_skill` overwrites categories on each start (`preconfigured_skills.py:226-235`).
- Migration style: data migrations use raw SQL through `op.get_bind()`; PG migration tests load the revision file by path, build a fresh schema per test, and skip without `TEST_LOCAL_PG_URL` (`tests/external/alembic/test_mcp_rows_migration_postgres.py:41-87`; `pytest.ini` pins `PG_URL` to a dead port). Current alembic head: `5b8e3a7c9d14` (down_revision `c7d2e9a4b1f6`); `check_alembic_heads.py` passes on this tree (243 versions).

### Task Statements Checked Against the Code
- "Assistants, workflows, hosted apps already counted": holds (`category_usage.py:78-89`).
- "`Skill` has no such column (`is_global`), it has `visibility`": holds (`skill.py:583`). "`skills.categories` JSONB with GIN index `ix_skill_categories`": holds. "`Skill` has no `deleted_at`": holds.
- "Private skills: marketplace = public, project = everything else, private in the total and block a delete, listed in the refusal": holds as the merged behavior for the other types (NULL/false `is_global` -> project; `category_usage_names` has no visibility filter, `category_usage.py:149`).
- "Old enum values: 18 others map `_` to `-`": holds (verified one-to-one against the YAML, see Purpose C); the 8 explicit rows plus 18 = 26 = size of `SkillCategory`.
- "`preconfigured_skills.py:224` undoes the migration on each startup unless templates/filter change": holds (:224, :234, :260; startup after alembic `main.py:578-590`).
- "`system_design` is in neither list": holds (not in enum, not in YAML).
- "`solution-architect.yaml` already has `architecture`": holds.
- "`config/categories/assistant-categories.yaml` is read by `f7a9b2c4d5e6`, so adding there reaches only new installations": holds (`f7a9b2c4d5e6:25-81`, runs once at create-table).
- "`validate_category_ids` returns the list without duplicates but callers discard it": holds for assistants (`assistant.py:1173`, `management.py:472`, `_sub_assistants.py:144,366`); workflows use it (`workflow.py:540,718`).
- "Skill `categories` limit stays 3": holds today (`skill.py:142`); `validate_category_ids` itself does not enforce a limit.
- "Assistants already stored with duplicates need no migration, counts count once": holds (`category_usage.py:99-100`).
- Harness tests (`codemie_test_harness`, two test names): unverified; the project and the two test names are not in this worktree or under `C:\Codemie-repo` (searched). Would be settled by opening that repository.
- "SDK / CodeMie Code out of scope": unverified, outside this repository.
- Proposal "unmapped value -> Other" and "old enum values rejected after release": nothing in the code contradicts them; no existing code maps unknown skill categories (today they are dropped on read, `skill.py:716,744`, and on preconfigured write).

### Consumers of Changed Contracts
Contract 1: `SkillCategory` enum and enum-typed `categories` (requests, responses, filter):
- `models/skill.py:243,313,412,520,541,716,744`; `routers/skill.py:33,166-198,343`; `skill_repository.py:33,268,301,471`; `skill_service.py:50,338,572,684`; `skill_generator_service.py:27,79,180,198,272`; `preconfigured_skills.py:36,224`; `iac_export/exporters/skill.py:50` (`.value` on each).
- Not typed on the enum but depending on stored values: `user_preferences_service.py:160`, `routers/user.py:397`, `skill_monitoring_service.py:61`, `user_reactions.py:72` (comment).
- Tests using the enum: `test_skill_router.py` (:29,221-233,295,561), `test_skill_service.py` (:44,529,608,1417,1431,2594,2957), `test_skill_repository.py` (:29,317,356,937), `test_skill_response_format.py` (:23,44,88), `test_export_invariants.py:223-232`, `test_export_roundtrip.py:185-195`, `iac_export/exporters/test_skill.py:25,46`, `test_preconfigured_skills.py`. `test_contract_baseline.py` has category router tests (:668-737) with a `STATS` fixture of count keys.

Contract 2: `CategoryUsage.as_counts()` keys / `CategoryResponse` fields: `category_repository.py:52`, `routers/category.py:127,164,209`, `category_service.py:304`, `test_contract_baseline.py:716-737`, `test_category_usage.py`, `test_category_service.py:419-460`. `CategoryResponse(**dict)` ignores unknown keys by default, so extra count keys do not break it today (pydantic default; not tested by me).

Contract 3: `DatabaseCategoryService.validate_category_ids` return value: the five assistant callers above, `workflow.py:540,718`, `assistant_generator_service.py:730`.

Contract 4: `GET /v1/skills/categories` shape `[{value,label}]`: `routers/skill.py:343`; tests in `test_skill_router.py`; UI run (outside this repo).

### Architecture and Layers Affected
- Router (`routers/skill.py`, `routers/category.py`), request/response models (`models/skill.py`, `models/category.py`), service (`skill_service.py`, `skill_generator_service.py`, `category_service.py`), repository (`skill_repository.py`, `category_usage.py`, `category_repository.py`), alembic data migration (`src/external/alembic/versions`), deployment script and YAML config (`preconfigured_skills.py`, `config/templates/skill`), IaC export, LLM prompts.

### Integration Points
- `skill.py` model imports `assistant.py`; `category_usage._sources()` uses local imports for circularity (`category_usage.py:80`), so adding `Skill` follows that style. `skill_service`/`skill_generator_service` have no current dependency on `category_service`; the assistant model imports it lazily (`assistant.py:1168`).
- External: LLM for skill generation (category list injected in prompt, `skill_generator_service.py:127-130,262-265`).

### Patterns and Conventions
- Sync `Session(Category.get_engine())` in `category_service`; repository methods static; `ExtendedHTTPException` for HTTP errors; camelCase output via `serialization_alias` on `CategoryResponse`.
- Skills categories are stored as plain string list; the only enum coupling is at the API boundary.
- New files carry the EPAM Apache header; migrations in `src/external/alembic/versions` with 12-hex ids.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/` exists; no guide is specific to categories. Relevant: `data/database-patterns.md`, `api/endpoint-conventions.md`, `testing/testing-patterns.md`, `testing/local-verification.md`, `quality-gates.md` (AGENTS.md routes). Root `skills_architecture.md` exists (not read; skills overview). The brief's AGENTS.md rule: only run tests when asked (this run's brief asks for them).

### Architectural Decisions
- No ADR on categories found. Inline: `category_service.py:284` race comment; `category_usage.py` docstrings define the counting rules; `hosted_applications/categories.py:15-20` docstring says it mirrors `enrich_categories`.

### Derived Conventions
- Counts are defined in one place (`category_usage.py`) and shared by list, stats and delete guard; tests assert they agree (`test_category_service.py:419`).

---

## 4. Testing Landscape

### Existing Coverage
- Listed per purpose in Section 2 and Consumers. Skill category handling is covered by router, service, repository, response-format, export and preconfigured tests (24 category hits in `test_skill_router.py`). Category counts/delete are covered with mock sessions plus one PG parity test.

### Testing Framework and Patterns
- pytest with xdist (`-n 3`), `pythonpath = src`, `--import-mode=importlib` (`pytest.ini`). Mock-session SQL-text assertions for usage queries; FastAPI `TestClient` router tests with patches. PG tests gated on `TEST_LOCAL_PG_URL`; migration tests import the revision file and run its functions on a per-test schema.

### Coverage Gaps
- No test of skill counting by `visibility`, skill names in delete refusal, or `/skills/categories` reading the platform table (none exist yet). No migration test touching `skills.categories`. No test of `publish_to_marketplace` category validation. No existing assistant test for `[c, c]` storage found by name search in this repo.

---

## 5. Configuration and Environment

### Environment Variables
- `TEST_LOCAL_PG_URL` (PG-gated tests), `PG_URL` pinned in `pytest.ini`. No category-specific env var found.

### Configuration Files
- `config/categories/assistant-categories.yaml` (platform seed, 18 ids); `config/templates/skill/*.yaml` (8 templates with `categories`).

### Feature Flags and Deployment Concerns
- None found for categories. Alembic runs at startup (`main.py:578-579`) so the data migration and `manage_preconfigured_skills` run in one boot, migration first.

---

## 6. Risk Indicators

- Brief pointers wrong or stale (see Section 2 sources): (1) `skill_service.py:1272` is not "assistant to skill (copies assistant categories)"; it is `get_assistants_using_skill` building `AssistantListResponse(categories=assistant.categories)`; no assistant-to-skill conversion exists in `src/` (searched `from_assistant`, `SkillCreateRequest(`, `Skill(`). (2) `skill_repository.py:298` is `if categories:`; the `c.value` call is at :301 (filter block :298-302); the enum is also in signatures :268 and :471. (3) `user_reactions.py:72` field is already `list[str]` (comment only). Verified correct: category_usage symbols, `category_service` `_USAGE_LABELS`/guard/`validate_category_ids`, `category.py:92`, `models/skill.py` items, router `_parse_categories` and `/skills/categories`, `skill_service.py:572,683,931,1333`, `preconfigured_skills.py:224`, 8 templates, `f7a9b2c4d5e6`, `assistant.py:1173`, `management.py:472`, `_sub_assistants.py:144,366`, `skill_generator_service.py` enum use. Brief omissions: response models `SkillListResponse`/`SkillDetailResponse` typed with the enum; `_SKILL_CATEGORIES` computed at import (`skill_generator_service.py:79`); old values in prompt examples (`skill_generator_prompt.py:157,605`); consumers `user_preferences_service.py:160`, `routers/user.py:397`, `skill_monitoring_service.py:61`; assistant assignment sites `marketplace.py:369,592` and `_sub_assistants.py:145`.
- Unnamed consumer that breaks on a type change: `iac_export/exporters/skill.py:50` calls `.value` on each category.
- Shared contract: `GET /skills/categories` and `*SkillCount` fields are shared with the UI run; brief says change only together.
- Existing mechanism kept in place by the brief: preconfigured-skills startup overwrite (`preconfigured_skills.py:224-260`) re-writes categories every boot (consumers: startup `main.py:590`, `test_preconfigured_skills.py`). Listed under Task Statements.
- Migration seed of the platform table does not handle a name collision under a different id (`f7a9b2c4d5e6:52` conflicts only on id), so "Talent Acquisition"/"Other" may already exist under an admin UUID; this is a fact for the spec's reuse-by-name case.
- Speculative: the split in `_grouped_counts` selects `model.is_global`; skills would need `visibility`-derived marketplace flag, so `_sources()` rows may no longer share one shape.
- Speculative: `publish_to_marketplace` writes categories unvalidated, so AC-19 would also need to cover the publish path, and the publish path for assistants has the same discard (EPMCDME-19178 sites).
- Speculative: skill rows with NULL `categories` (column nullable) and values not in either list are not handled by any existing code; the migration cases in the brief cover them.
- Speculative: bug fix location is open (model check, router callers, or a normalising field type); `management.py:476` and `marketplace.py:592` apply the request list, not the validated one, so fixing only `_check_categories` leaves them to be checked.
- No Skill soft delete and no `deleted_at`, so skills use `live_only=False`; no PG test infrastructure for skills counts yet.
- Harness tests in `codemie_test_harness` unverifiable here.

---

## 7. Summary for Complexity Assessment

The change spans nearly every layer that touches skills: request/response models and enum removal (`models/skill.py`, five typed fields plus two converters), router (filter parser, categories endpoint, publish), `skill_service` (create, update, publish), repository filter, the shared category-usage module and delete guard (a new source with a visibility-based split), `CategoryResponse` fields, the AI skill generator and its prompts, preconfigured skills plus 8 YAML templates, IaC export, and one new alembic data migration over `skills.categories` and the `categories` table. Roughly 15 source files and 11+ existing test files are affected, plus new tests (one PG migration test). The bug fix adds five assistant sites in 4 files.

Novelty is moderate: the counting, delete-guard, id validation, and PG migration-test patterns all exist for assistants, workflows and hosted apps, and the closest precedent is named in the brief. The new parts are the visibility-based marketplace/project split (the other sources use a boolean), the data migration with reuse-by-name and idempotency rules, and the startup overwrite that must be aligned with it. Coverage posture is good for skill CRUD and category counts through mocks; there is no existing migration test for skills data and no skill case in the usage or delete tests.

Key risks: the brief has three wrong or stale pointers and several omitted consumers (Section 6); the enum is removed from a public API shared with a separate UI run; unconfirmed proposals (reuse by name, ids, unmapped -> Other, template mapping) must be settled at the spec gate; two code paths (migration, startup script) write the same field and must agree; the bug fix touches assistant publish and sub-assistant flows with many tests that patch `validate_category_ids`.

---

## 8. External References

- `C:\Codemie-repo\EPMCDME-17254-brief\backend.md`: resolved, read in full. Facts used are quoted in Section 1 (mapping table, private-skill rules, API contract, code pointers, migration cases, proposed items, bug EPMCDME-19178, checks, rules).
- `C:\Codemie-repo\codemie_test_harness`, tests `test_item_listing_the_same_category_twice_counts_once`, `test_assistant_saved_with_the_same_category_twice_stores_it_once`: unresolved; no such project or test name under `C:\Codemie-repo` (Glob and Grep). Owners must change them (per brief).
- Jira links in the brief (EPMCDME-17254, -19224, -19178) were not opened (outside the filesystem).
