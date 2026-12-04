STATUS: DONE

## Commit
`20dd3edfc` — EPMCDME-15095: Enforce toolkit governance policy on marketplace sub-assistant publish

## Changed files (exact, matches `git show --stat HEAD`)
- `src/codemie/rest_api/routers/assistant.py`
- `tests/codemie/rest_api/routers/test_assistant_marketplace.py`

## What changed
- `_apply_sub_assistant_settings(sub_assistant, settings, user)` now takes `user: User` as a third parameter.
- Inside `if settings.toolkits is not None:`, added `enforce_toolkit_policy(settings.toolkits, user)` immediately before `sub_assistant.toolkits = settings.toolkits`, so a `ValidationException` raised by governance happens strictly before any mutation of `sub_assistant`.
- `settings is None` and `settings.toolkits is None` paths are unchanged — `enforce_toolkit_policy` is not called in either case (verified by test).
- `_publish_single_sub_assistant()` call site updated to `_apply_sub_assistant_settings(sub_assistant, settings, user)`.

## Test command and result
```
poetry run pytest tests/codemie/rest_api/routers/test_assistant_marketplace.py -v > docs/superpowers/tasks/2026-09-23-toolkit-governance-save-enforcement/.test.log 2>&1; echo "EXIT=$?"; tail -60 docs/superpowers/tasks/2026-09-23-toolkit-governance-save-enforcement/.test.log
```
`EXIT=0` — `19 passed, 10 warnings in 78.72s`. This includes all 15 pre-existing tests in the file (no regressions) plus 4 new unit tests.

RED phase (before implementation) was run first with the same command against a scratch log (`.test-red-task7.log`): the 4 new tests failed with `TypeError: _apply_sub_assistant_settings() takes 2 positional arguments but 3 were given` — the expected failure reason (signature not yet updated) — while the 15 pre-existing tests already passed.

## New tests added
`TestApplySubAssistantSettingsToolkitGovernance` in `tests/codemie/rest_api/routers/test_assistant_marketplace.py`, calling `_apply_sub_assistant_settings` directly (no `AsyncClient`, no app startup):
- `test_rejects_unapproved_toolkits_before_mutation` — patches `codemie.rest_api.routers.assistant.enforce_toolkit_policy` to raise `ValidationException`; asserts it propagates, `enforce_toolkit_policy` was called with `(settings.toolkits, user)`, and `sub_assistant.toolkits` is still the original object (`is original_toolkits`) — i.e. never mutated.
- `test_settings_none_skips_enforcement_and_returns_default_global` — `settings=None`; asserts `enforce_toolkit_policy.assert_not_called()` and return value is `True`.
- `test_toolkits_none_skips_enforcement_but_applies_other_settings` — `settings.toolkits=None` but `mcp_servers=[]`, `categories=[]` set; asserts `enforce_toolkit_policy.assert_not_called()` and `sub_assistant.mcp_servers == []` still applies.
- `test_approved_toolkits_are_applied_to_sub_assistant` — patches `codemie.service.toolkit_governance_service.resolve_toolkit_policy` to return `None` (no active policy, real `enforce_toolkit_policy` runs and no-ops); asserts `sub_assistant.toolkits == toolkits` after the call.

## Deviations / notes
- `SubAssistantPublishSettings` and `ToolKitDetails` live in `src/codemie/rest_api/models/assistant.py` (both already re-exported/importable from there; `ToolKitDetails` required a `tools: list[ToolDetails]` field, satisfied with `tools=[]` in the test helper).
- `sub_assistant` in tests is a plain `Assistant(...)` instance (same construction pattern as the existing `assistant` fixture in the file, lines ~31-40) — constructible without DB access.
- No other scope was touched: `create_assistant`/`update_assistant` and the existing `enforce_toolkit_policy` import (already present at line 107) were left untouched, per task instructions.
