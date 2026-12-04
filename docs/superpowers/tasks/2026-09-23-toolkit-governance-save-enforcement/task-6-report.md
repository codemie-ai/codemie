STATUS: DONE

## Commit
`6f9e30392` — EPMCDME-15095: Enforce toolkit governance policy on workflow create/update

## Changed files (exactly these two, verified via `git show --stat HEAD`)
- `src/codemie/service/workflow_service.py` (+10/-1)
- `tests/codemie/service/test_workflow_service.py` (+192/-0)

## Test command and result
```
poetry run pytest tests/codemie/service/test_workflow_service.py -v
```
`EXIT=0` — 95 passed, 1 skipped (pre-existing skip, unrelated), 4 warnings (pre-existing deprecation warnings, unrelated).

RED phase (before implementation) was run first, scoped to only the new tests:
```
poetry run pytest tests/codemie/service/test_workflow_service.py -v -k "create_workflow_rejects or create_workflow_passes or create_workflow_allows or update_workflow_rejects_unapproved or update_workflow_passes_combined or update_workflow_allows_when_no_policy"
```
`EXIT=1` — 5 failed for the expected reason (`AttributeError: <module 'codemie.service.workflow_service'> does not have the attribute 'enforce_toolkit_policy_for_tools'` — not yet imported/wired), 2 passed trivially (the "no policy" tests only assert unaffected pre-existing behavior, so they pass both before and after by design).

## Implementation

1. `create_workflow()` (`src/codemie/service/workflow_service.py`): after `workflow_config.created_by = user.as_user_model()` and before `workflow_config.save(refresh=True)`, builds `tool_names` from `workflow_config.tools` (`.tool`) and `workflow_config.assistants[*].tools` (`.name`), then calls `enforce_toolkit_policy_for_tools(tool_names, user)`.
2. `_update_workflow_values()`: after the yaml-restore-if-unchanged logic (`if not yaml_changed: stored_config.yaml_config = old_yaml`) and before the `if yaml_changed:` persistence branch, builds `tool_names` the same way from `stored_config` (post field-merge / post yaml-parse state) and calls `enforce_toolkit_policy_for_tools(tool_names, user)`.
3. Added `from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools` import.

## Tests added (in `tests/codemie/service/test_workflow_service.py`)
- `test_create_workflow_rejects_unapproved_top_level_tool`
- `test_create_workflow_rejects_unapproved_assistant_step_tool`
- `test_create_workflow_passes_combined_tool_names_to_enforcement` (asserts exact combined tool-name list)
- `test_create_workflow_allows_when_no_policy`
- `test_update_workflow_rejects_unapproved_tool_in_final_merged_state`
- `test_update_workflow_passes_combined_tool_names_to_enforcement` (asserts exact combined tool-name list)
- `test_update_workflow_allows_when_no_policy`

Also added a `_stub_save(workflow)` helper (mirrors the existing `_stub_update` helper, using `object.__setattr__(workflow, "save", mock_save)` since `WorkflowConfig` is a SQLModel table instance that doesn't accept plain method reassignment via normal `patch.object`/attribute set in this codebase's pattern).

## Notes / deviations
- For `update_workflow` tests, the unapproved tool is introduced via `yaml_config` on the incoming `WorkflowConfig` (not a direct `.tools`/`.assistants` override), because `tools`/`assistants` are not in `_editable_non_boolean_fields` — they're only refreshed on `stored_config` via `parse_execution_config()`, triggered when `yaml_config` changes. This matches the task's own note that the check must see "the fully-merged final state," and it does — the enforcement call in `_update_workflow_values` reads `stored_config.tools`/`stored_config.assistants` after that parse has already run.
- `WorkflowMonitoringService.send_create_workflow_metric` / `send_update_workflow_metric` were left unmocked in the new tests, consistent with pre-existing tests in this file (`test_update_workflow`, etc.) that already exercise the real metric call unmocked without issue.
- No pre-existing test required adjustment — all 95 previously-passing tests remain green, including every `test_update_workflow*` and yaml-content-changed test, confirming the new check (which now sits between the yaml-restore-if-unchanged step and the `if yaml_changed:` persistence branch) does not disturb any existing update-path behavior when no toolkit governance policy is active.
