STATUS: DONE

## Commit
`2e0559650` — "EPMCDME-15095: Enforce toolkit governance policy on assistant rollback"

## Changed files (exactly these two, verified with `git show --stat HEAD`)
- `src/codemie/service/assistant/assistant_version_service.py`
- `tests/codemie/service/assistant/test_assistant_version_service_critical.py`

## Implementation
In `rollback_to_version()` (`src/codemie/service/assistant/assistant_version_service.py`):
- Added import: `from codemie.service.toolkit_governance_service import enforce_toolkit_policy`
- Added `enforce_toolkit_policy(target_config.toolkits or [], user)` immediately before
  `new_config.save()` (was line 298, now shifted by the new import line). Checks the
  **target version's** stored toolkits (the version being restored to), not the assistant's
  current live state, matching the task spec.

## Tests added
`tests/codemie/service/assistant/test_assistant_version_service_critical.py`,
new class `TestRollbackToVersionToolkitGovernance`:
1. `test_rollback_raises_when_target_version_toolkits_not_approved` — patches
   `codemie.service.assistant.assistant_version_service.enforce_toolkit_policy` to raise
   `ValidationException`, asserts it propagates out of `rollback_to_version()`, asserts
   `enforce_toolkit_policy` was called with `(target_config.toolkits, mock_user)`, and
   asserts `new_config.save` was never called.
2. `test_rollback_saves_when_toolkit_policy_is_flag_off` — no toolkit-governance mocking
   (flag off by default in test config), confirms rollback proceeds normally and `save()`
   IS called — regression guard for the existing happy path.

Followed the sibling file's established mocking shape: `@patch('codemie.service.assistant.
assistant_version_service.AssistantConfiguration')` + `@patch.object(AssistantVersionService,
'get_version')`, plus a new `@patch(...enforce_toolkit_policy)` for the failure case.

## Test commands run and results

1. TDD RED (before implementation):
```
poetry run pytest tests/codemie/service/assistant/test_assistant_version_service_critical.py -v
```
EXIT=1 — 1 failed, 13 passed. Failure was `AttributeError: <module
'codemie.service.assistant.assistant_version_service' ...> does not have the attribute
'enforce_toolkit_policy'` on the `test_rollback_raises_when_target_version_toolkits_not_approved`
test — correct RED reason (patch target doesn't exist yet, i.e. wiring absent). The
regression-guard test (`test_rollback_saves_when_toolkit_policy_is_flag_off`) already passed
pre-implementation, as expected (save() was always called on the unmodified code path).

2. TDD GREEN (after implementation):
```
poetry run pytest tests/codemie/service/assistant/test_assistant_version_service_critical.py -v
```
EXIT=0 — 14 passed.

3. Sibling regression check (existing `TestRollbackToVersion` class, out of scope, not modified):
```
poetry run pytest tests/codemie/service/assistant/test_assistant_version_service.py -v
```
EXIT=0 — 19 passed. No changes were needed to that file or its `mock_config` fixture —
`mock_config.toolkits` already defaulted to `[]`, so with toolkit governance flag-off in test
config, `enforce_toolkit_policy` no-ops and all pre-existing assertions (including
`mock_new_config.save.assert_called_once()`) still hold.

## Concerns / deviations
None. No fixture changes were required in either test file. `enforce_toolkit_policy` signature
matched exactly what was documented in the prior-work context
(`enforce_toolkit_policy(toolkits: list[ToolKitDetails], user: User) -> None`, raising
`codemie.core.exceptions.ValidationException`).
