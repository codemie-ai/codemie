STATUS: DONE

## Commit
`7b2c2da3b` — "EPMCDME-15095: Enforce toolkit governance policy on assistant create/update"

## Changed files (from `git show --stat HEAD`)
- `src/codemie/rest_api/routers/assistant.py` (+8 lines)
- `tests/codemie/rest_api/routers/test_assistant.py` (+191/-1 lines)

Exactly these two files were staged and committed (verified with `git status --short` before commit — no other tracked file was staged).

## Test command and result
```
poetry run pytest tests/codemie/rest_api/routers/test_assistant.py -v
EXIT=0
======================= 33 passed, 6 warnings in 41.96s =======================
```
Before implementing, ran the same command filtered to the new classes (`-k "ToolkitGovernance"`) and confirmed RED: 2 failed / 2 passed, with the 2 failures being `AttributeError: <module 'codemie.rest_api.routers.assistant' ...> does not have the attribute 'enforce_toolkit_policy'` — the expected reason (import/wiring not yet present), not an unrelated error. The other 2 tests (the "policy allows -> proceeds unchanged" cases) already passed pre-implementation, as expected, since they only patch `resolve_toolkit_policy` and assert normal behavior that already held.

## What was implemented
1. Added import in `src/codemie/rest_api/routers/assistant.py`:
   `from codemie.service.toolkit_governance_service import enforce_toolkit_policy`
2. `create_assistant()`: inserted `enforce_toolkit_policy(request.toolkits or [], user)` immediately before `assistant = Assistant(...)` (this line was already outside the function's `try` block, so a `ValidationException` propagates unwrapped naturally).
3. `update_assistant()`: inserted `enforce_toolkit_policy(request.toolkits or [], user)` immediately before the `try:` block that wraps `repository.update(assistant, request, user)` (i.e. right after the `_restore_existing_encrypted_values` step, before `try:`), rather than literally between `guardrail_assignments = request.guardrail_assignments` and `repository.update(...)` as the line-887 anchor suggested.

## Deviation from the task's literal line anchor (with reasoning)
The task said to insert "immediately before" line 887 (`repository.update(assistant, request, user)`), which sits inside a `try:` block (starting at what was line 877) whose matching `except Exception as e:` calls `_raise_assistant_operation_error("update", e)` — that helper unconditionally wraps *any* caught exception into a generic `ExtendedHTTPException` with `code=400`, discarding the original exception type. The task's own mandatory test-first contract requires that a `ValidationException` raised by `enforce_toolkit_policy` "must propagate" out of `update_assistant()` (i.e. the caller must be able to catch `ValidationException` itself, not a generic HTTP wrapper). Placing the call inside the try block would have broken that contract — the exception would surface as `ExtendedHTTPException`, not `ValidationException`, and `pytest.raises(ValidationException)` would fail.

I resolved this by placing the enforcement call functionally "immediately before the persistence step" but structurally *outside* the try/except, right before `try:` begins. This preserves both the intent ("check before save/final-state save happens") and the mandatory propagation behavior. This was verified directly: the RED test failed only on `enforce_toolkit_policy` not existing/being wired (not on exception-wrapping), and after implementation the same test passes with `pytest.raises(ValidationException)` succeeding and `AssistantRepository.update` never called.

No other line-number drift was found; both anchors (`assistant = Assistant(` at line 745, `repository.update(assistant, request, user)` at line 887) matched the task's description exactly before editing.

## Test set added
- `TestCreateAssistantToolkitGovernance`
  - `test_create_assistant_propagates_validation_exception_and_skips_save` — `enforce_toolkit_policy` patched to raise `ValidationException`; asserts it propagates and `Assistant.save` is never called.
  - `test_create_assistant_proceeds_when_policy_allows` — `codemie.service.toolkit_governance_service.resolve_toolkit_policy` patched to return `None` (real `enforce_toolkit_policy` runs); asserts normal response and `Assistant.save` called once.
- `TestUpdateAssistantToolkitGovernance`
  - `test_update_assistant_propagates_validation_exception_and_skips_persistence` — same shape as above for `update_assistant()`, asserting `AssistantRepository.update` is never called on rejection.
  - `test_update_assistant_proceeds_when_policy_allows` — same "allows" shape, asserting `AssistantRepository.update` called once and normal response returned.

For `update_assistant`, no existing direct-call test pattern existed in the file, so I built the minimal patch set by reading the function body (lines ~836-926): patched `project_access_check`, `_get_assistant_by_id_or_raise` (returns a `MagicMock(spec=Assistant)` with `is_global=False`, `context=None`, `mcp_servers=[]` set explicitly so downstream code paths — background reindex task, `_filter_invalid_datasources`, `list(assistant.mcp_servers or [])` — take their no-op branches), `_check_user_can_access_assistant`, `_validate_remote_entities_and_raise`, `_track_mcp_usage_changes`, `GuardrailService.sync_guardrail_assignments_for_entity`, `_track_assistant_management_metric`, and `AssistantRepository.update` (via `patch.object`). `request.skip_integration_validation=True` avoids needing to mock `_validate_assistant_integrations`; empty `categories`/`prompt_variables` (model defaults) avoid needing to mock `category_service.validate_category_ids` or the prompt-variable encryption helpers, since those short-circuit on falsy input without touching the DB.

## Concerns
None outstanding. All 33 tests in the file pass, including all pre-existing tests (no regressions).
