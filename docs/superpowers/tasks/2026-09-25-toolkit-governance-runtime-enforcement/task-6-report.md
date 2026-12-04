STATUS: DONE

## Commit

- SHA: `f509057e6dab93e9be2b7b18229b3eef524866b8`
- Branch: `EPMCDME-15095_toolkit-governance-policy`
- Subject: `EPMCDME-15095: Wire toolkit governance enforcement into HedgingToolService fast path`

## Changed files (exact, confirmed via `git show --stat HEAD`)

- `src/codemie/service/tools/hedging_tool_service.py` (+8/-3)
- `src/codemie/rest_api/handlers/hedged_handler.py` (+1/-1)
- `tests/codemie/service/tools/test_hedging_tool_service.py` (+23)

No other files were staged or committed (`.ai-run/sdlc-factory/doctor.json` and
`.codemie/codemie-cli.config.json`, which showed modified in git status at task start from
prior unrelated work, were left untouched and unstaged).

## Implementation summary

- `src/codemie/service/tools/hedging_tool_service.py`:
  - Added `from codemie.service.toolkit_governance_service import enforce_toolkit_policy_for_tools`.
  - `get_tool_definition(cls, tool_name: str, user: User | None = None)` — added optional `user`
    kwarg (default `None`, so all pre-existing no-arg call sites are unaffected); calls
    `enforce_toolkit_policy_for_tools([tool_name], user)` once the matching tool is found in the
    toolkit loop, before returning `tool.tool_class`.
  - `instantiate(cls, hedging_cfg: HedgingConfig, user: User | None = None)` — added optional
    `user` kwarg, threaded through to `cls.get_tool_definition(tool_name, user)`.
  - `User` was already imported at module top; no import change needed there.
  - No import or call to `record_toolkit_governance_warning` was added (per constraint).
  - `invoke_provider_tool()` and the DSP/provider-tool path were not touched.
- `src/codemie/rest_api/handlers/hedged_handler.py`:
  - In `_invoke_internal_tool` (inside the existing `try/except Exception as e:` block, which was
    not otherwise modified), changed `HedgingToolService.instantiate(cfg)` to
    `HedgingToolService.instantiate(cfg, self.user)`.
- `tests/codemie/service/tools/test_hedging_tool_service.py`:
  - Added `TestGetToolDefinitionGovernance` class (placed directly above `TestInstantiate`,
    right after `TestGetToolDefinition`) with two tests exactly as specified in the task:
    - `test_raises_when_toolkit_not_approved` — mocks `enforce_toolkit_policy_for_tools` to raise
      `ValidationException`, asserts `get_tool_definition("my_tool", user=Mock())` propagates it,
      and asserts the mock was called with `(["my_tool"], <the user arg>)`.
    - `test_existing_calls_without_user_still_work` — regression test calling
      `get_tool_definition("my_tool")` with no `user` arg and no mocking of
      `enforce_toolkit_policy_for_tools`, confirming the real function resolves to a no-op with
      `user=None` in this repo's default test config (governance flag off) and
      `result is expected_class` still holds.

## Test commands run (exact) and results

1. RED check (before implementation):
   ```
   poetry run pytest tests/codemie/service/tools/test_hedging_tool_service.py -k governance -v > "docs/superpowers/tasks/2026-09-25-toolkit-governance-runtime-enforcement/.test.log" 2>&1; echo "EXIT=$?"; tail -40 "docs/superpowers/tasks/2026-09-25-toolkit-governance-runtime-enforcement/.test.log"
   ```
   Result: `EXIT=1` — 1 failed, 1 passed. Failure was
   `AttributeError: <module 'codemie.service.tools.hedging_tool_service' ...> does not have the
   attribute 'enforce_toolkit_policy_for_tools'` on `test_raises_when_toolkit_not_approved`
   (expected reason — the patch target didn't exist yet; the other new test passed trivially
   since it doesn't depend on the new code path). Confirmed RED for the correct reason before
   any production code was written.

2. GREEN check (targeted, after implementation):
   ```
   poetry run pytest tests/codemie/service/tools/test_hedging_tool_service.py -k governance -v > "docs/superpowers/tasks/2026-09-25-toolkit-governance-runtime-enforcement/.test.log" 2>&1; echo "EXIT=$?"; tail -40 "docs/superpowers/tasks/2026-09-25-toolkit-governance-runtime-enforcement/.test.log"
   ```
   Result: `EXIT=0` — `2 passed, 4 warnings in 35.57s`.

3. Full-file regression check:
   ```
   poetry run pytest tests/codemie/service/tools/test_hedging_tool_service.py -v > "docs/superpowers/tasks/2026-09-25-toolkit-governance-runtime-enforcement/.test-full.log" 2>&1; echo "EXIT=$?"; tail -60 "docs/superpowers/tasks/2026-09-25-toolkit-governance-runtime-enforcement/.test-full.log"
   ```
   Result: `EXIT=0` — `54 passed, 4 warnings in 34.96s` (52 pre-existing tests + 2 new governance
   tests, all green).

   Explicit confirmation: every pre-existing test in `TestGetToolDefinition` (4 tests:
   `test_returns_tool_class_when_found`, `test_returns_none_when_not_found`,
   `test_searches_multiple_toolkits`, `test_returns_none_when_registry_is_empty`) and
   `TestInstantiate` (3 tests: `test_returns_instance_when_found`,
   `test_raises_value_error_when_not_found`, `test_raises_value_error_message_includes_registry_hint`)
   passed unmodified — all of them call `get_tool_definition`/`instantiate` without a `user` arg,
   confirming the new optional kwarg is fully backward compatible. All other pre-existing classes
   (`TestBuildTemplateContext`, `TestEvaluateResultCondition`, `TestExtractProviderResult`,
   `TestInvokeProviderTool`, `TestResolveDatasource`) also passed unchanged.

4. Ruff on the three touched files:
   ```
   poetry run ruff format src/codemie/service/tools/hedging_tool_service.py src/codemie/rest_api/handlers/hedged_handler.py tests/codemie/service/tools/test_hedging_tool_service.py
   poetry run ruff check --fix src/codemie/service/tools/hedging_tool_service.py src/codemie/rest_api/handlers/hedged_handler.py tests/codemie/service/tools/test_hedging_tool_service.py
   poetry run ruff check src/codemie/service/tools/hedging_tool_service.py src/codemie/rest_api/handlers/hedged_handler.py tests/codemie/service/tools/test_hedging_tool_service.py
   ```
   Result: `3 files left unchanged`, `All checks passed!` (twice).

## Notes / decisions

- `enforce_toolkit_policy_for_tools([tool_name], user)` is called exactly once, inside the
  matching-tool branch of the loop in `get_tool_definition`, before returning `tool.tool_class` —
  matches the spec precisely.
- Confirmed via `git show --stat HEAD` that only the three intended files were part of the commit.
- No worktree created, no branch switch, no merge/push/PR — worked directly on
  `EPMCDME-15095_toolkit-governance-policy` as instructed.
