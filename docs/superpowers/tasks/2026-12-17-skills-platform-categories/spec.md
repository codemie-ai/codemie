# Spec: skills use the platform categories (EPMCDME-19224) and assistant duplicate-category fix (EPMCDME-19178)

Brief: `C:\Codemie-repo\EPMCDME-17254-brief\backend.md`. Research: `technical-analysis.md` (same folder). Size L (24). Commits: `EPMCDME-19224:` for skills, a separate `EPMCDME-19178:` commit for the bug, one MR.

## Goal

Skills stop using the closed `SkillCategory` enum and use the platform categories (admin page) like assistants, workflows and hosted apps. Existing skills are migrated once on release. Skills count in category usage (list, single, create, update responses and the delete guard). The Skills list filters by platform ids. Separately, an assistant sent `[c, c]` stores `[c]`.

## Behavior

1. **Validation (AC-19).** Skill create, update and publish-to-marketplace accept platform category ids only, max 3 (limit unchanged, `skill.py:142`). One new `DatabaseCategoryService` method returns the deduplicated, order-kept list or raises 422 `Invalid category IDs: [...]` naming the invalid ids (built on `_get_categories_by_ids`; `require_existing` is async and session-bound, `validate_category_ids` gives 400 or a bare `ValueError`, so neither yields 422). `SkillService` create, `_build_skill_updates` and `publish_to_marketplace` (`skill_service.py:1333`, writes unchecked today) assign its result. Import keeps `categories=[]`.
2. **Models.** Request and response `categories` become `list[str]`. `to_list_response` / `to_detail_response` return stored values and stop dropping unknown ones. `SkillCategory` is removed; every user is listed in the analysis (Contract 1).
3. **Category list.** `GET /v1/skills/categories` keeps its path and `[{value,label}]`; `value` = platform id, `label` = name, read from the categories table (same order as the admin list). Attach `SkillCategoryResponse` as `response_model`. Docstring says it is a view of the platform list kept for the UI contract.
4. **Filter (AC-24/25).** `categories` filter values are platform ids, applied with the existing OR-ed `@>` filter in `skill_repository.py:268/298-302/471`, in project and marketplace scope. Ids are not checked against the table (unknown id matches nothing); the enum-based 400 in `_parse_categories` (`routers/skill.py:166-198`) goes.
5. **Counts (AC-21).** `category_usage._sources()` gains Skill (no soft delete, `live_only=False`). Each source row carries its own marketplace expression (`Assistant.is_global`, `WorkflowConfig.is_global`, `Skill.visibility == public`); `_grouped_counts` labels that expression instead of reading `model.is_global` (`category_usage.py:104,111`, which Skill lacks). Project = everything else, private included. A skill counts once per category. The inner `jsonb_array_elements_text` select gets a `jsonb_typeof(categories) = 'array'` guard. `CategoryResponse` gains `marketplaceSkillCount` and `projectSkillCount` (int, default 0) next to the hosted-app ones; the total includes them. List, get, create and update responses carry them via `as_counts()`.
6. **Delete guard (AC-23).** `delete_category` builds its counts by looping `_sources()` (replacing its own kind map, `category_service.py:267-271`), counts skills (private included), refuses with the existing 409, and names the skills (`category_usage_names`, no visibility filter, `_MAX_NAMES` 10) under a "skills" label in `_USAGE_LABELS`.
7. **Migration (AC-20).** One new alembic data migration (raw SQL via `op.get_bind()`), `down_revision = 5b8e3a7c9d14`, single head afterwards. The old-to-new mapping is one dict in the migration.
   - **Resolution rule (shared with item 8).** A target is resolved by id; else by the same name (names are unique, `ix_categories_name`); else inserted with its default id and name (`ON CONFLICT DO NOTHING`, then select by name, so a concurrent admin insert does not fail it); else the value goes to Other. "Talent Acquisition" (`talent-acquisition`) and "Other" (`other`) are always ensured, because templates use them and a fresh install has no skills at migration time. Every other target is resolved or created only when a skill actually uses it, so categories an admin deleted are not brought back.
   - Only rows with `jsonb_typeof(categories) = 'array'` are read; non-string elements are skipped; JSON null, scalars, objects, SQL NULL and empty lists are untouched; only rows whose computed list differs are updated.
   - Per skill, each value: an existing platform id stays; else the mapping; else unknown goes to Other. Deduplicate keeping first position (`testing` + `code_review` gives `quality-assurance` once); the result never exceeds the old length. Re-running changes nothing.
   - Mapping: development to `engineering`; testing, code_review to `quality-assurance`; data_analysis to `data-analytics`; documentation to `knowledge-management`; interview, talent_acquisition to Talent Acquisition; other to Other; the other 18 values to the same id with `-` for `_`, resolved by the rule above (a target held under an admin UUID is used by that UUID).
   - Downgrade is a no-op. No backup table (see Open risks).
8. **Startup and templates.** `preconfigured_skills.py:224-260` resolves each template category with the item 7 rule (id, else name, else insert with default id and name, else Other) instead of the enum filter. When the platform list cannot be read or is empty, the `categories` key is left out of the update; it never writes `[]`. The 8 templates in `config/templates/skill/` switch to platform ids using the same mapping; `system_design` becomes `architecture`. Runs after the migration (`main.py:578-590`). The migration cannot import app code, so the mapping and seed rows exist twice (migration, startup script); accepted.
9. **Skill generator.** `generate_skill_details` and `refine_skill_details` read the platform list once (`category_service.get_categories()`) and pass that snapshot to the prompt and to `_validate_categories`. The prompt gets `{id, name, description}` per category, as the assistant generator does. `_validate_categories` uses `filter_valid_category_ids` and caps with `MAX_CATEGORIES_PER_SKILL`, not the literal 3 (`skill_generator_service.py:79,129,178-203,264`). `_SKILL_CATEGORIES` goes. Prompt examples at `skill_generator_prompt.py:157,605` use platform ids.
10. **Other consumers.** `iac_export/exporters/skill.py:50` resolves the stored ids to names with `resolver.resolve_many("category", ids, ExportScope(project=...))`, as `exporters/assistant.py:344-354` does, then sorts them; `SkillExporter` takes a `NameResolver` like `AssistantExporter` (`assistant.py:407,415`). `user_preferences_service.py:160`, `routers/user.py:397`, `skill_monitoring_service.py:61` need no change (raw strings); `user_reactions.py:72` is already `list[str]` (comment only).

## Bug EPMCDME-19178 (own commit)

Create, update and both publish paths store the deduplicated list, in the order sent; an invalid id is still rejected. Sites: `assistant.py:1167-1177` (`_check_categories` discards the result), `management.py:472` (update applies the request list at :476), `_sub_assistants.py:144-145` and `:366` (publish check) with `marketplace.py:581,592`. Each site assigns the validated result; the location (model, callers, or a normalising type) is the plan's call. The assistants' `ValueError` path stays. Publish-preview (`marketplace.py:369`) is assumed not to persist and is not changed. No data migration for assistants (counts already count once). The `codemie_test_harness` changes are the owners' (retire the assistant variant of `test_item_listing_the_same_category_twice_counts_once`, remove the strict xfail from `test_assistant_saved_with_the_same_category_twice_stores_it_once`), mentioned in the MR description.

## Acceptance criteria

- AC-19: skill create, update and publish accept platform ids only and reject others with a 422 naming them; stored list is deduplicated.
- AC-20: after the migration no skill holds a value that is not a platform id; the PG migration test (gated on `TEST_LOCAL_PG_URL`, run with it set) covers: target missing, target under another id (reuse by name), deleted 18-value target (used only), deleted unused target not recreated, Talent Acquisition under a UUID, `testing`+`code_review`, NULL, empty, JSON null, scalar, object, unknown value, re-run; one alembic head.
- AC-21: list, get, create and update category responses carry `marketplaceSkillCount` and `projectSkillCount`; the total includes them; private skills count as project.
- AC-23: deleting a category used only by skills (including private) returns 409 naming the skills.
- AC-24/25: the Skills list filters by platform ids in project and marketplace scope.
- `GET /v1/skills/categories` returns `[{value: id, label: name}]` from the platform table.
- Startup after migration leaves the preconfigured skills on platform ids, including Talent Acquisition under an admin UUID; an unreadable or empty platform list leaves their categories unchanged.
- Generator prompt (id, name, description) and validation use one live platform snapshot per call.
- Skill export carries category names.
- EPMCDME-19178: assistant create, update and both publish paths with `[c, c]` store `[c]`; order of distinct ids kept; invalid id still rejected.
- Checks: `python scripts/check_alembic_heads.py`, ruff check and format, affected suites (brief list), including the PG migration test.

## Non-goals

- Who may manage categories.
- Category support in the SDK and CodeMie Code.
- Any change to the response shape beyond the two new count fields and `categories` becoming platform ids; no UI.
- Migrating assistants already stored with duplicates.
- Soft delete or `is_global` on skills.
- Accepting old enum values from API clients after release.
- A backup table or a downgrade that restores old values.

## Decisions

- Team mapping of the 26 old values to platform categories, as in item 7 — user
- Private skills count as project, are in the total, block a delete and are named in the refusal, as for the other types — user
- Category responses gain `marketplaceSkillCount`/`projectSkillCount`; `/v1/skills/categories` keeps its shape; shared with the UI run, change only together — user
- Skill limit stays 3 — user
- A missing mapped category is reused by name, else created with the default id and name, over always creating (which would hit `ix_categories_name`) — user
- New ids are `talent-acquisition` and `other` — user
- A value with no mapping goes to "Other" over being dropped — user
- Template `system_design` becomes `architecture` — user
- Old enum values sent by clients after release are rejected with 422 naming the ids, over a compatibility mapping — user
- One resolution rule (id, else name, else insert with default id and name, else Other) for the migration and the startup script, over separate rules — user, answers AR-1
- Talent Acquisition and Other are always ensured; other targets are created only when a skill uses them, over creating all 24 — user, answers AR-1
- Startup never clears categories when the platform list is unreadable or empty, over writing `[]` — user, answers AR-1
- Each `_sources()` row carries its own marketplace expression, over a special case in the shared query — user, answers AR-2
- One `DatabaseCategoryService` method returns the normalised list or raises 422, over a wrapper per call site — user, answers AR-3
- Skill export resolves category names like the assistant export, over leaving ids — user, answers AR-4
- Generator reads the platform list once per call and shows id, name, description, over two reads and bare ids — user, answers AR-5
- Migration reads array rows only and inserts with `ON CONFLICT DO NOTHING`, over assuming every row is an array — user, answers AR-6
- Migration is one-way with a no-op downgrade and no backup table, over a backup table — user, answers AR-7
- An id already on the platform list stays unchanged in the migration, over mapping it again (idempotent re-runs, respects admin ids)
- Skill validation errors are 422 naming ids (hosted-app precedent) over assistants' `ValueError` style
- The Skills list filter does not validate ids against the table, over a 400 for unknown ids (a deleted category in a saved link returns an empty list)
- Skills use `visibility == public` as the marketplace flag in `category_usage`, over adding an `is_global` column
- Bug fix location left to the plan, over fixing in one place named here
- Bug fix goes in its own commit in the same MR — user

## Open risks

- **Rollout is not known yet.** The user will ask the release owner whether old and new versions serve together or the release is stop-then-start. If they overlap, an old pod can save `development` after the migration; the new version then rejects edits of that skill with 422.
- The migration is one-way: after a rollback migrated skills keep platform ids the old code does not know, and `testing` + `code_review` cannot be separated again. Therefore take a database backup before the release. The MR description carries these, with the SQL:
  - the mapping statements as stand-alone SQL, to re-run after the rollout (idempotent);
  - `SELECT count(*) FROM skills s WHERE jsonb_typeof(s.categories) = 'array' AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(s.categories) v WHERE v NOT IN (SELECT id FROM categories));` (skills with categories not on the platform list; expected 0);
  - `SELECT jsonb_typeof(categories), count(*) FROM skills GROUP BY 1;` before release (shapes held).
- Removing the enum from the public API is breaking for clients still sending old values (SDK, CodeMie Code; no follow-up owner named); the UI run must ship together.
- A category used by a preconfigured template (for example `presales`) cannot be deleted until the system skills change; the 409 names them. A template category an admin deleted is recreated at startup by the shared rule.
- A skill document apply side that may expect ids is not verified outside `src`.
- Brief pointers corrected by research: `skill_service.py:1272` is `get_assistants_using_skill`, not assistant-to-skill (no such conversion exists); the repository filter is at `skill_repository.py:301` (enum also at :268, :471); `user_reactions.py:72` is already `list[str]`. Omitted in the brief and covered here: enum-typed response models, import-time `_SKILL_CATEGORIES`, prompt examples, `user_preferences_service.py:160`, `routers/user.py:397`, `skill_monitoring_service.py:61`, `marketplace.py:369,592`, `_sub_assistants.py:145`.
- Harness tests and "SDK out of scope" are unverifiable in this repo.
- Many assistant tests patch `validate_category_ids` (`test_contract_baseline.py:416`); the bug fix must make their mocks return a list.
