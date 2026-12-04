STATUS: DONE

## Commit

`66b077aea` — "EPMCDME-15095: Enforce toolkit governance policy on skill attach"

## Changed files (exactly matches `git show --stat HEAD`)

- `src/codemie/service/skill_service.py` (+9 lines)
- `tests/codemie/service/test_skill_service.py` (+93 lines)

## Implementation

- `attach_skill_to_assistant()`: added `enforce_toolkit_policy(skill.toolkits or [], user)` right after `SkillService._raise_if_no_access(user, skill, Action.READ)` and before `current_skill_ids = assistant.skill_ids or []` (the mutation).
- `bulk_attach_skill_to_assistants()`: added `enforce_toolkit_policy(skill.toolkits or [], user)` once, right after the shared `SkillService._raise_if_no_access(user, skill, Action.READ)` and before the `for assistant_id in assistant_ids:` loop — so it's checked once for the skill, not per target assistant, and raises before any assistant is touched.

## Tests added (in `TestAssistantSkillOperations`)

- `test_attach_skill_blocked_by_toolkit_policy` — patches `enforce_toolkit_policy` to raise `ValidationException`; asserts it propagates and the assistant is never mutated (`skill_id not in skill_ids`, `_update_called is False`).
- `test_attach_skill_succeeds_with_no_toolkits` — real `enforce_toolkit_policy` (unmocked) with `sample_skill.toolkits == []`; attach proceeds normally.
- `test_bulk_attach_skill_blocked_by_toolkit_policy` — patches `enforce_toolkit_policy` to raise; asserts it's called exactly once (`mock_enforce.assert_called_once_with(...)`), `Assistant.find_by_id` is never called, and no assistant is mutated.
- `test_bulk_attach_skill_succeeds_with_no_toolkits` — real `enforce_toolkit_policy` (unmocked); both assistants attach successfully (`success_count == 2`).

## Test commands run and results

1. RED (before implementation):
   `poetry run pytest tests/codemie/service/test_skill_service.py -k "attach_skill or bulk_attach" -v`
   → `EXIT=1`, `4 failed, 7 passed`. The two new "blocked" tests failed with `Failed: DID NOT RAISE <class 'codemie.core.exceptions.ValidationException'>` — the expected reason (wiring not yet implemented). The other 2 failures (`test_attach_skill_no_read_access`, `test_attach_skill_not_owner_of_assistant`) are pre-existing baseline noise, confirmed unrelated (see baseline run below).

2. GREEN (after implementation), targeted:
   `poetry run pytest tests/codemie/service/test_skill_service.py -k "attach_skill or bulk_attach" -v`
   → `EXIT=1` (2 pre-existing failures still present), but all 4 new tests: `test_attach_skill_blocked_by_toolkit_policy`, `test_attach_skill_succeeds_with_no_toolkits`, `test_bulk_attach_skill_blocked_by_toolkit_policy`, `test_bulk_attach_skill_succeeds_with_no_toolkits` → **PASSED**. Full targeted result: `9 passed, 2 failed` (the 2 failures are the same pre-existing baseline tests).

3. Baseline (via `git stash` / `git stash pop`), full file, before this task's changes:
   `poetry run pytest tests/codemie/service/test_skill_service.py -v`
   → `EXIT=1`, `19 failed, 99 passed`.

4. Full file, after this task's changes:
   `poetry run pytest tests/codemie/service/test_skill_service.py -v`
   → `EXIT=1`, `19 failed, 103 passed`.

**Baseline confirmation:** the pre-existing failure count stayed exactly at 19 (same failing test names as baseline — `TestAccessControl.*`, `TestExportSkill::test_export_skill_permission_denied`, `TestAssistantSkillOperations::test_attach_skill_not_owner_of_assistant`, `TestAssistantSkillOperations::test_attach_skill_no_read_access`, `TestAssistantSkillOperations::test_detach_skill_not_owner_of_assistant`, `TestUpdateSkill::test_update_skill_permission_denied`, `TestMarketplaceOperations::*_not_owner`, `TestDeleteSkill::test_delete_skill_permission_denied`, `TestEdgeCases::*`). It did not grow. Passed count grew from 99 to 103 (the 4 new tests), confirming no regressions were introduced.

## Concerns / deviations

None. Scope was held strictly to `attach_skill_to_assistant` and `bulk_attach_skill_to_assistants`; `create_skill`, `update_skill`, `_build_skill_updates`, `_parse_frontmatter`, `import_skill`, and `FrontmatterResult` were not touched (verified via `git show --stat HEAD` showing only the two owned files, and by reading the diff before committing — only the two intended call sites were added).
