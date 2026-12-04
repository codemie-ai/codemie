STATUS: DONE

# EPMCDME-15095: Toolkit Governance Runtime Enforcement in ToolNode

## Summary

Successfully implemented runtime enforcement of toolkit governance policy in the ToolNode workflow execution layer. The implementation adds a single validation call before tool execution that raises `ValidationException` if the tool is not approved by the active governance policy, preventing execution of blocked tools in workflows.

## Implementation Details

### Changes Made

**File 1: `src/codemie/workflows/nodes/tool_node.py`**
- Added import: `from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools`
- Added single enforcement call in `_execute_regular_tool()` method immediately before `ToolsService.find_tool_from_config()`:
  ```python
  enforce_toolkit_policy_for_tools([self._tool_config.tool], self.user)
  ```

**File 2: `tests/codemie/workflows/test_tool_node_context.py`**
- Added comprehensive test: `test_execute_regular_tool_raises_when_tool_not_approved`
  - Verifies enforcement function is called with correct tool name and user
  - Confirms `ValidationException` is raised when tool not approved
  - Verifies that `find_tool_from_config` is not called when enforcement fails
  - Uses proper mock patching with 4 decorators in correct order

## Test Results

### Targeted Test (RED → GREEN)
```
Test: test_execute_regular_tool_raises_when_tool_not_approved
Initial run (RED): FAILED - Import not found (expected)
Final run (GREEN): PASSED - ValidationException raised correctly
```

Command:
```bash
poetry run pytest tests/codemie/workflows/test_tool_node_context.py::test_execute_regular_tool_raises_when_tool_not_approved -v
```
Result: `EXIT=0 (PASSED)`

### Full Regression Test
```bash
poetry run pytest tests/codemie/workflows/test_tool_node_context.py -v
```
Result: `23 passed` - All existing tests continue to pass with no regressions

Test output tail shows:
- test_tc_tnc_001 through test_tc_tnc_019: All PASSED
- test_execute_regular_tool_raises_when_tool_not_approved: PASSED
- Total: 23 passed, 4 warnings (pre-existing warnings)

### Code Quality
```bash
poetry run ruff format src/codemie/workflows/nodes/tool_node.py tests/codemie/workflows/test_tool_node_context.py
poetry run ruff check --fix src/codemie/workflows/nodes/tool_node.py tests/codemie/workflows/test_tool_node_context.py
poetry run ruff check src/codemie/workflows/nodes/tool_node.py tests/codemie/workflows/test_tool_node_context.py
```
Result: All checks passed - 2 files left unchanged

## Commit Information

**Commit SHA:** `bd9ef2ab5fd03c52006e46cf5c740d284ebc1399`

**Commit Message:**
```
EPMCDME-15095: Wire toolkit governance enforcement into ToolNode._execute_regular_tool

Implement runtime enforcement of toolkit governance policy by calling
enforce_toolkit_policy_for_tools before tool execution. The call validates
that the tool is approved and raises ValidationException if not, preventing
execution of governance-blocked tools in workflows.

Generated with AI

Co-Authored-By: codemie-ai <codemie.ai@gmail.com>
```

**Changed Files (2 total):**
1. `src/codemie/workflows/nodes/tool_node.py` (+3 lines)
2. `tests/codemie/workflows/test_tool_node_context.py` (+59 lines)

**Total Changes:** 62 insertions

## Design Notes

- The enforcement call is placed strategically BEFORE `ToolsService.find_tool_from_config()` to fail fast if the tool is not approved
- No warnings channel used - this route is raise-shaped and propagates `ValidationException` uncaught (per spec)
- The call occurs in regular tool execution path only (not MCP path per scope)
- Existing tests do not fail because they mock or bypass `enforce_toolkit_policy_for_tools`, and when unmocked, the function returns immediately (no-op) when no active policy exists (default test config)
- The implementation is minimal and focused - exactly one line of code, one import

## Verification Checklist

- [x] Test written first (RED phase)
- [x] Test failed for expected reason (import missing)
- [x] Implementation added
- [x] Test passed (GREEN phase)
- [x] Full regression suite passed (23 tests)
- [x] Code formatted with ruff (all checks passed)
- [x] Commit created with proper message format
- [x] Changed files match specification (exactly 2 files)
- [x] Commit SHA recorded

## Testing Scope

The implementation is covered by:
1. **New test:** `test_execute_regular_tool_raises_when_tool_not_approved` - Validates the enforcement behavior
2. **Existing tests:** All 22 existing tests in `test_tool_node_context.py` continue to pass - validates no regressions in normal execution paths

The full test suite confirms the integration does not break any existing functionality while correctly implementing the required enforcement behavior.
