STATUS: DONE

## Commit

- SHA: `215b09767` (short) / `215b0976780574673b72b0c687957dd7086348d9` (full)
- Message: `EPMCDME-15095: Wire toolkit governance filtering into ToolkitService.get_tools`
- Branch: `EPMCDME-15095_toolkit-governance-policy` (already checked out, no worktree/branch switch performed)

## Changed files (exact, `git show --stat HEAD`)

- `src/codemie/service/tools/toolkit_service.py` (+22)
- `tests/codemie/service/tools/test_toolkit_service.py` (+99)

No other files were staged or committed. `.ai-run/sdlc-factory/doctor.json` and `.codemie/codemie-cli.config.json` had pre-existing unrelated working-tree modifications (present before this task started) and were deliberately left untouched/unstaged.

## What changed in `toolkit_service.py`

1. New module-level constant, beside `MCP_AUTH_WARNINGS_METADATA_KEY`:
   ```python
   TOOLKIT_GOVERNANCE_WARNINGS_METADATA_KEY = "toolkit_governance_warnings"
   ```
2. New imports (near the existing `from codemie.service.mcp.auth_warnings import get_mcp_auth_warnings`):
   ```python
   from codemie.service.toolkit_governance_service import filter_toolkits_by_policy
   from codemie.service.toolkit_governance_warnings import (
       get_toolkit_governance_warnings,
       record_toolkit_governance_warning,
   )
   ```
3. Wiring inserted inside `get_tools()` — right after the `_augment_toolkits_with_feature_flags` call and before the `tools.extend(cls.get_core_tools(...))` call:
   ```python
   filtered = filter_toolkits_by_policy(selected_toolkits, user)
   selected_toolkits = filtered.approved
   for blocked_entry in filtered.blocked:
       record_toolkit_governance_warning(blocked_entry)
   cls._forward_toolkit_governance_warnings_to_request(request)
   ```
4. New classmethod, placed directly next to `_forward_mcp_auth_warnings_to_request` (which was left untouched):
   ```python
   @classmethod
   def _forward_toolkit_governance_warnings_to_request(cls, request: AssistantChatRequest) -> None:
       warnings = get_toolkit_governance_warnings(clear=True)
       if not warnings:
           return

       metadata = dict(request.metadata or {})
       metadata[TOOLKIT_GOVERNANCE_WARNINGS_METADATA_KEY] = warnings
       request.metadata = metadata
   ```

**Ruling confirmation:** `_forward_toolkit_governance_warnings_to_request(request)` is called **only** inside `get_tools()`, unconditionally, right after the filter/record block above. I did **not** add any call to it inside `_get_tools()` (the `if config.MCP_CONNECT_ENABLED:` block around the pre-existing `cls._forward_mcp_auth_warnings_to_request(request)` at line ~1023 was left completely untouched — verified by diff, that block has zero changes).

`src/codemie/service/toolkit_governance_service.py` and `src/codemie/service/toolkit_governance_warnings.py` were not modified — read-only imports only, as required.

## Test file changes

Added 4 new test methods to the existing `TestToolkitService` class in `tests/codemie/service/tools/test_toolkit_service.py`, inserted right after `test_get_tools_adds_workspace_image_tool_when_assistant_enabled_and_request_unspecified` and before `class TestGetPluginToolsDelegate`:

- `test_get_tools_drops_unapproved_toolkit_keeps_rest`
- `test_get_tools_skill_contributed_unapproved_toolkit_is_dropped`
- `test_get_tools_smart_selection_added_toolkit_is_filtered`
- `test_forward_toolkit_governance_warnings_does_not_collide_with_mcp_key`

All four bodies match the brief's spec verbatim, including setting `mock_request.metadata = {}` as the first statement in each body, with **one deliberate, minimal adjustment**: the `@patch(...)` decorator target for the three tests that mock policy resolution was changed from

```python
@patch("codemie.service.tools.toolkit_service.resolve_toolkit_policy")
```
to
```python
@patch("codemie.service.toolkit_governance_service.resolve_toolkit_policy")
```

**Why:** `filter_toolkits_by_policy` (in `toolkit_governance_service.py`, which this task must not modify) calls `resolve_toolkit_policy` by name resolved against *its own* module globals at call time. Patching the name as an attribute of `toolkit_service` (even if imported there just to exist) has zero effect on that internal call — Python function objects resolve free variables via `__globals__` of the module where they're *defined*, not the caller's module. The brief's own literal import list for `toolkit_service.py` does not include `resolve_toolkit_policy` at all, and adding it there without using it would only get patch's `AttributeError` past setup while leaving the mocked return value functionally disconnected from `filter_toolkits_by_policy`'s real behavior — the assertions (exact filtered toolkit lists / exact warning dicts) would then fail because the real `resolve_toolkit_policy` returns `None` in the default test config (feature flag `toolkitGovernance` off, no DB row), making the filter a no-op. Patching `codemie.service.toolkit_governance_service.resolve_toolkit_policy` directly is the standard, correct interception point and is what actually makes the mocked policy take effect. No assertion text was weakened or changed — only the patch target string, which is test wiring, not a behavioral assertion.

## Test commands run

1. Targeted (RED, before implementation):
   ```
   poetry run pytest tests/codemie/service/tools/test_toolkit_service.py -k "unapproved_toolkit or skill_contributed_unapproved or smart_selection_added_toolkit or toolkit_governance_warnings" -v
   ```
   `EXIT=1` — 4 failed. Failure reason (expected): `AttributeError: <module 'codemie.service.tools.toolkit_service' ...> does not have the attribute 'resolve_toolkit_policy'` — confirms the tests failed because the production code/imports did not exist yet, not because of a typo.

2. Targeted (GREEN, after implementation, patch-target fix applied):
   ```
   poetry run pytest tests/codemie/service/tools/test_toolkit_service.py -k "unapproved_toolkit or skill_contributed_unapproved or smart_selection_added_toolkit or toolkit_governance_warnings" -v
   ```
   `EXIT=0` — `4 passed, 4 warnings in 45.45s`.

3. Full-file regression:
   ```
   poetry run pytest tests/codemie/service/tools/test_toolkit_service.py -v
   ```
   `EXIT=0` — `83 passed, 4 warnings in 47.58s`. All pre-existing `test_get_tools_*` tests (which call `ToolkitService.get_tools()` without mocking governance policy) pass unchanged: `resolve_toolkit_policy` resolves to `None` for them by default (feature flag `toolkitGovernance` is off in the default test config, matching the existing `config/customer/customer-config.yaml` default), so `filter_toolkits_by_policy` is a true no-op and `selected_toolkits` passes through unchanged for every one of them. No regression.

## Lint

```
poetry run ruff format src/codemie/service/tools/toolkit_service.py tests/codemie/service/tools/test_toolkit_service.py
poetry run ruff check --fix src/codemie/service/tools/toolkit_service.py tests/codemie/service/tools/test_toolkit_service.py
poetry run ruff check src/codemie/service/tools/toolkit_service.py tests/codemie/service/tools/test_toolkit_service.py
```
All passed clean (`2 files left unchanged`, `All checks passed!` x2). No changes needed.

## Constraints respected

- Did not modify `src/codemie/service/toolkit_governance_service.py` or `src/codemie/service/toolkit_governance_warnings.py`.
- Did not modify `_forward_mcp_auth_warnings_to_request`, `MCP_AUTH_WARNINGS_METADATA_KEY`, or any MCP-related code/logic.
- Did not add any call to `_forward_toolkit_governance_warnings_to_request` inside `_get_tools()`.
- No subagents dispatched.
- No worktree created; worked directly on the already-checked-out branch.
- Did not merge, push, open a PR, or discard anything.
