STATUS: DONE

## Commit
`45e754d08` — "EPMCDME-15095: Enforce toolkit governance policy on skill create/update"

## Exact changed file list (from `git show --stat HEAD`)
- `src/codemie/service/skill_service.py` (13 insertions, 2 deletions... net +11/-2 within the diff stat combined line)
- `tests/codemie/service/test_skill_service.py`

(`git show --stat HEAD` totals: `2 files changed, 178 insertions(+), 2 deletions(-)`)

## What changed in `skill_service.py`
1. Added imports: `from codemie.rest_api.models.assistant import ToolKitDetails` and
   `from codemie.service.toolkit_governance_service import enforce_toolkit_policy`.
2. `FrontmatterResult` gained a new field `toolkits: list[ToolKitDetails] | None = None`,
   appended last with a default so the sole existing call site
   (`FrontmatterResult(name=..., description=..., content=...)`, keyword-only) keeps working
   unchanged. No positional-arg call sites existed anywhere in src or tests, so no ordering
   conflict arose.
3. `create_skill()`: calls `enforce_toolkit_policy(request.toolkits or [], user)` right before
   `SkillRepository.create(skill_data)`.
4. `update_skill()`: after `updates.update(SkillService._build_skill_updates(request, skill))`,
   calls `enforce_toolkit_policy(updates["toolkits"], user)` only when `"toolkits" in updates`
   (i.e. only when `request.toolkits is not None`), before `SkillRepository.update(...)`.
5. `_parse_frontmatter()`: reads `metadata.get("toolkits")`; when present, parses each dict
   entry into `ToolKitDetails(**entry)`; when absent, `toolkits` is `None` (matches existing
   `name`/`description` shape — no behavior change for files without a `toolkits` field).
6. `import_skill()`: passes `toolkits=result.toolkits or []` into the built `SkillCreateRequest`.
   No separate enforcement call added in `import_skill` — it relies entirely on
   `create_skill()`'s own check.

## Tests added (7 new tests)
- `TestFrontmatterParsing`: `test_parse_frontmatter_without_toolkits_returns_none`,
  `test_parse_frontmatter_with_toolkits_returns_parsed_list`
- `TestCreateSkill`: `test_create_skill_rejects_when_toolkit_policy_violated`,
  `test_create_skill_persists_unchanged_when_toolkit_policy_flag_off`
- `TestUpdateSkill`: `test_update_skill_rejects_when_toolkits_set_and_policy_violated`,
  `test_update_skill_does_not_check_toolkit_policy_when_toolkits_not_set`
- `TestImportSkill`: `test_import_skill_with_unapproved_toolkits_raises_via_create_skill`

Also added `ValidationException` to the top-level test imports (`codemie.core.exceptions`).

## Test command and result
`poetry run pytest tests/codemie/service/test_skill_service.py -v > docs/superpowers/tasks/2026-09-23-toolkit-governance-save-enforcement/.test.log 2>&1; echo "EXIT=$?"`

- RED run (before implementation): `EXIT=1`, 25 failed / 93 passed — 6 failures were the new
  tests failing with `AttributeError: <module 'codemie.service.skill_service'> does not have
  the attribute 'enforce_toolkit_policy'` (expected reason: function not wired yet), plus 19
  pre-existing failures verified to already exist on this branch before any of my edits (see
  below).
- GREEN run (after implementation): `EXIT=1` (see concern below), 19 failed / 99 passed — all
  7 new tests pass; the 19 failing tests are byte-for-byte the same pre-existing failures
  present on the unmodified branch (confirmed via `git stash` + re-run: same 19 test names
  fail with the same assertion, e.g. admin/permission checks in `TestAccessControl`,
  `TestDeleteSkill`, `TestExportSkill`, `TestAssistantSkillOperations`,
  `TestMarketplaceOperations`, `TestEdgeCases`, `TestUpdateSkill::test_update_skill_permission_denied`).
  None of these tests were touched by this task and none belong to toolkit-governance
  behavior — they appear to be a pre-existing test-isolation issue (User admin-status config
  leaking across tests / `is_admin` evaluation), unrelated to files I own.

## Concerns / deviations
- The full-file run's exit code is 1 because of the 19 pre-existing, unrelated failures
  (confirmed present before my changes via `git stash`). A filtered run of only the
  toolkit-governance-relevant tests (`-k "toolkit_policy or toolkits_returns"`) is fully green:
  `5 passed`.
- No `FrontmatterResult` field-ordering conflicts: the one production call site
  (`_parse_frontmatter`) and all test constructions use keyword args, so appending
  `toolkits` last was safe and no existing code needed updating.
- `SkillCreateRequest.toolkits` and `SkillUpdateRequest.toolkits` have different defaults
  (`default_factory=list` vs `default=None`) per the pre-existing schema, which is why
  `create_skill` normalizes with `request.toolkits or []` while `update_skill` gates on
  `"toolkits" in updates` — both per the task spec.
