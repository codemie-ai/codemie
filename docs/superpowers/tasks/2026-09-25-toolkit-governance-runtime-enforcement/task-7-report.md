STATUS: DONE

## Task 7 of 7 — Cross-path flag-off no-op verification for toolkit governance

Pure verification task, no production code added. One new test file was created that
asserts all five runtime enforcement routes wired in Tasks 3-6 are true no-ops when
`resolve_toolkit_policy()` returns `None` (governance flag off / no DB row).

## Commit

- SHA: `48aa620bd3071e86e8e9cd0ae68689814b83a97a`
- Subject: `EPMCDME-15095: Add cross-path flag-off no-op verification for toolkit governance`
- Branch: `EPMCDME-15095_toolkit-governance-policy` (already checked out, no worktree used)

## Changed file (exactly one, verified via `git show --stat HEAD`)

`tests/codemie/service/test_toolkit_governance_runtime_enforcement_crosspath.py` (197 insertions, new file)

No production files were touched. `toolkit_governance_service.py`, `toolkit_governance_warnings.py`,
`toolkit_service.py`, `tool_node.py`, `tool_execution_service.py`, `hedging_tool_service.py`, and
`hedged_handler.py` are unchanged by this task.

## Process notes

- All four `@patch(...)` targets for `resolve_toolkit_policy` were pointed at
  `"codemie.service.toolkit_governance_service.resolve_toolkit_policy"` per the correction in the
  task brief — confirmed correct, no `AttributeError`s.
- For Test 2 (`ToolNode._execute_regular_tool`), read
  `test_tc_tnc_014_regular_tool_node_no_limit_when_not_configured` in
  `tests/codemie/workflows/test_tool_node_context.py` in full before writing. That reference test
  patches `codemie.workflows.nodes.tool_node.process_values`, but inspection of
  `process_values()` (`src/codemie/service/tools/dynamic_value_utils.py:410`) showed it
  short-circuits to `copy.deepcopy(source_values)` when both `context` and `initial_dynamic_vals`
  are falsy — which holds here (`context_store` is `{}`, `mock_tool_config.tool_args` is a plain
  `{"arg1": "value1"}` with no template placeholders). So the real `process_values` was safe to
  run unmocked, exactly as given in the task's exact-body spec. No deviation from the spec was
  needed; all four test bodies were used verbatim.
- No genuine regression was found in any of the five wired call sites — all four tests passed on
  the first run.

## Verification

Test command:
```
poetry run pytest tests/codemie/service/test_toolkit_governance_runtime_enforcement_crosspath.py -v > "docs/superpowers/tasks/2026-09-25-toolkit-governance-runtime-enforcement/.test.log" 2>&1; echo "EXIT=$?"; tail -60 "docs/superpowers/tasks/2026-09-25-toolkit-governance-runtime-enforcement/.test.log"
```

Result: `EXIT=0`

Individual test results (from the log, both pytest-xdist workers):
- `test_get_tools_unchanged_when_policy_off` — PASSED
- `test_execute_regular_tool_unchanged_when_policy_off` — PASSED
- `test_invoke_unchanged_when_policy_off` — PASSED
- `test_hedging_instantiate_unchanged_when_policy_off` — PASSED

Final summary line: `======================= 4 passed, 4 warnings in 38.04s ========================`

(The 4 warnings are pre-existing `LangChainPendingDeprecationWarning` / `FutureWarning` noise from
`langgraph`/`google-auth` third-party imports, unrelated to this change.)

Ruff: `poetry run ruff format . && poetry run ruff check --fix . && poetry run ruff check .` run
scoped to the one new file — `ruff format` reformatted it once (line wrapping), `ruff check --fix`
and `ruff check` both reported "All checks passed!" with zero remaining issues. Tests were re-run
after the reformat and still passed 4/4 (`EXIT=0`).

## Constraints followed

- No production code changes.
- No existing test files modified.
- No subagents dispatched.
- No worktree created, no branch switch.
- No merge/push/PR.
