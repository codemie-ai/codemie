STATUS: DONE

## Summary

Added `tests/codemie/service/test_toolkit_governance_enforcement_crosspath.py`, a single new
test module that submits the same unapproved toolkit/tool selection (toolkit `Git`, tool
`git_clone` — an approved toolkit but a not-approved tool, exercising `_check_entry`'s
stricter tool-subset branch) through all ten call sites wired to `enforce_toolkit_policy`
/ `enforce_toolkit_policy_for_tools` in Tasks 2-7. No production code was touched.

## Commit

`584cb03b1` — "EPMCDME-15095: Add cross-path toolkit governance enforcement test"

## Changed file

- `tests/codemie/service/test_toolkit_governance_enforcement_crosspath.py` (new, 615 lines)

`git show --stat HEAD` confirms exactly this one file changed.

## Test command and result

```
poetry run pytest tests/codemie/service/test_toolkit_governance_enforcement_crosspath.py -v
```
`EXIT=0` — **13 passed**, 0 failed (ran twice: once before the ruff cleanup, once after,
both green; final run after the commit not repeated since the commit itself made no code
changes beyond the committed file).

Breakdown:
- 10 required call-site tests (one per site, one class per site: `TestSite1AssistantCreate`
  … `TestSite10MarketplaceSubAssistantPublish`), each patching only that site's imported
  `enforce_toolkit_policy`/`enforce_toolkit_policy_for_tools` name, asserting
  `pytest.raises(ValidationException)` and that the site's persistence call
  (`Assistant.save`, `AssistantRepository.update`, `new_config.save`, `SkillRepository.create`,
  `SkillRepository.update`, assistant `skill_ids` mutation / `_update_called`, workflow
  `save`/`update`) was never reached.
- 3 bonus sanity tests (`TestRealPolicySanityCheck`) using the real, unmocked
  `enforce_toolkit_policy` / `_check_entry` against a policy fixture that approves toolkit
  `Git` with only tool `git_read_file` — confirms the ten mocked `side_effect`s above are
  backed by real governance-service behavior, not just a plausible string.

Also ran `poetry run ruff check` on the new file — clean (0 errors) after removing two
unused workflow-model imports and two unused `started = [...]` list-comprehension results
flagged as dead code.

## Deviations from the task's recipes (all cosmetic, no wiring surprises)

- Site 3 (rollback): the reference file path in the task text
  (`tests/codemie/service/test_assistant_version_service_critical.py`) does not exist — the
  real committed test lives at
  `tests/codemie/service/assistant/test_assistant_version_service_critical.py`. Not imported
  from; I built the mock inline per the task's own recipe, so this had no effect on my file.
- Site 5/6/7 (skill update/attach): built `owner_user`/`sample_skill` inline (matching
  `test_skill_service.py`'s fixture shapes) rather than importing its fixtures, since those
  are function-scoped pytest fixtures, not importable helpers. `create_assistant_mock` (a
  plain module-level function) IS imported directly from
  `tests.codemie.service.test_skill_service`, reusing the exact proven `Owned`-interface mock
  rig instead of hand-rolling a new one.
- For sites 6/7, set `sample_skill.toolkits = [UNAPPROVED_TOOLKIT]` (the shared payload) so
  the assertion `mock_enforce.assert_called_once_with(sample_skill.toolkits or [], owner)`
  reflects the same Git/git_clone payload used everywhere else, rather than an empty list.
- No call site's wiring appeared broken — all ten guards fired exactly as documented in
  their own Task 2-7 commits; no `STATUS: BLOCKED` condition was encountered.

## Verification of own work

- All 13 tests green in the run above.
- `git show --stat HEAD` shows exactly one file (`tests/codemie/service/test_toolkit_governance_enforcement_crosspath.py`) changed, 615 insertions, 0 deletions elsewhere.
- `poetry run ruff check` clean on the new file.
