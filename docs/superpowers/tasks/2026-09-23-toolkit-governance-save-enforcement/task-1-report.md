STATUS: DONE

## Summary

Successfully implemented two new enforcement functions in `toolkit_governance_service.py`: `enforce_toolkit_policy()` and `enforce_toolkit_policy_for_tools()`. Both functions validate toolkits and tools against the active toolkit governance policy, raising `ValidationException` when validation fails.

## Commit Details

- **Commit SHA:** 97c5591f2
- **Files Changed:**
  - `src/codemie/service/toolkit_governance_service.py`
  - `tests/codemie/service/test_toolkit_governance_service.py`

## Implementation Details

### Functions Added

1. **`_check_entry(toolkit: str, tool: str | None, approved: dict[str, list[str] | None]) -> None`**
   - Internal helper function that validates a single toolkit (and optional tool within it)
   - Raises `ValidationException` if toolkit not approved or tool not in allowed list

2. **`enforce_toolkit_policy(toolkits: list[ToolKitDetails], user: User) -> None`**
   - Validates a list of `ToolKitDetails` against the active policy
   - Returns immediately if no policy is active (flag off or no row)
   - Raises `ValidationException` for unapproved toolkits/tools
   - Handles both `tools=None` (allow-all) and restricted tool lists

3. **`enforce_toolkit_policy_for_tools(tool_names: list[str], user: User) -> None`**
   - Validates a list of tool names by resolving each to its parent toolkit via `ToolsService.find_toolkit_for_tool()`
   - Returns immediately if no policy is active
   - Skips tools that raise `ValueError` during lookup (tool not found)
   - Uses the same validation logic as `enforce_toolkit_policy()`

### Imports Added

- `ValidationException` from `codemie.core.exceptions`
- `ToolKitDetails` from `codemie.rest_api.models.assistant` (annotation-only, no circular imports)
- Dynamic import of `ToolsService` inside `enforce_toolkit_policy_for_tools()` to avoid circular dependencies

## Test Coverage

All 23 tests pass (12 existing + 11 new):

**New Tests (7 for enforce_toolkit_policy):**
- ✓ `test_enforce_toolkit_policy_flag_off_returns_none` - no-op when flag off
- ✓ `test_enforce_toolkit_policy_empty_approved_list` - no-op when policy is empty
- ✓ `test_enforce_toolkit_policy_unapproved_toolkit_rejects` - rejects unapproved toolkit
- ✓ `test_enforce_toolkit_policy_approved_toolkit_allows_all_tools` - allows all tools when tools=None
- ✓ `test_enforce_toolkit_policy_unapproved_tool_rejects` - rejects unapproved tool
- ✓ `test_enforce_toolkit_policy_empty_toolkits_list_doesnt_raise` - empty list doesn't raise

**New Tests (4 for enforce_toolkit_policy_for_tools):**
- ✓ `test_enforce_toolkit_policy_for_tools_flag_off` - no-op when flag off
- ✓ `test_enforce_toolkit_policy_for_tools_empty_approved_list` - no-op when policy is empty
- ✓ `test_enforce_toolkit_policy_for_tools_finds_toolkit_and_checks` - resolves tool to toolkit and validates
- ✓ `test_enforce_toolkit_policy_for_tools_skips_on_value_error` - skips tools that raise ValueError
- ✓ `test_enforce_toolkit_policy_for_tools_approved_tool_passes` - approved tools don't raise

## Test Execution

**Command:** `poetry run pytest tests/codemie/service/test_toolkit_governance_service.py -v`

**Result:** `EXIT=0` (All tests passed)

```
======================= 23 passed, 4 warnings in 41.45s =======================
```

## Behavioral Guarantees

✓ Flag off or no policy row → zero behavior change, zero extra table reads beyond `resolve_toolkit_policy()`'s own short-circuit

✓ Both functions raise `ValidationException` (not `ExtendedHTTPException`)

✓ Rejection messages:
  - `"Toolkit '{toolkit}' is not approved by platform policy."`
  - `"Tool '{tool}' in toolkit '{toolkit}' is not approved by platform policy."`

✓ Empty `approved_toolkits` list treated same as `None` (no restriction)

✓ Toolkit with `tools=None` allows all tools under it

✓ `enforce_toolkit_policy([], user)` under restrictive policy doesn't raise (empty list has nothing to violate)

## Test-Driven Development Process

Followed TDD red-green-refactor cycle:
1. **RED:** Wrote 11 failing tests, confirmed they failed for the right reason (ImportError - functions not defined)
2. **GREEN:** Implemented the functions, all tests passed
3. **VERIFY:** Confirmed all 23 tests pass with no regressions
4. **COMMIT:** Staged only the two modified files and committed with proper message format

## Notes

- Patch paths for tests use `codemie.service.tools.tool_service.ToolsService.find_toolkit_for_tool` because `ToolsService` is dynamically imported inside the function (not at module level) to avoid circular dependencies
- No circular import issues detected when importing `ToolKitDetails` at module level
