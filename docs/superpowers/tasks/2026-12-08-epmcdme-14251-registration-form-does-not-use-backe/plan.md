# EPMCDME-18552: expose PASSWORD_MIN_LENGTH in GET /v1/config - Plan

Spec: `spec.md` in this directory. Backend only (repo `codemie`). Commit per task using the repository's existing convention (EPMCDME-18552 ticket reference).

## Task 1: Add the `passwordMinLength` runtime component

Files: `src/codemie/configs/customer_config.py`, `tests/codemie/configs/test_customer_config.py`

- Add `"passwordMinLength": "passwordMinLength"` to `CONFIG_IDS` (`customer_config.py:30-63`), next to `mcpAuthOrigin` (no `features:` prefix).
- In `_get_runtime_config`, right after the `mcpAuthOrigin` append (`:211-216`), append a `Component` with `id=CONFIG_IDS["passwordMinLength"]` and `ComponentSetting(enabled=True, value=config.PASSWORD_MIN_LENGTH)`. Read the attribute on every build; add no default or env var.
- Tests in `TestRuntimeFeatures` (`test_customer_config.py:334+`), same patching style as `test_runtime_features_enterprise_installed` (`:348-396`): set `mock_config.PASSWORD_MIN_LENGTH` to 12, then 14, and assert the component exists once with `settings.value` equal to that int (AC1, AC2 via rebuilt config, AC5).
- The existing tests that mock `config` with a `MagicMock` also get the new component, so update the hard-coded counts: `:156` 16 to 17, `:386` 17 to 18, and the matching comments (`:148-155`, `:378-379`). Set `mock_config.PASSWORD_MIN_LENGTH = 12` in those tests. Run the whole file and fix any other count that moves (AC4). Do not touch component order.

Test-first: yes - a test asserting `passwordMinLength` is present with `value == 12` (and 14 after the setting changes) fails with no component found before the change; the updated 17/18 counts fail before it too.

## Task 2: Cover the public `/v1/config` response and check consumers

Files: `tests/codemie/rest_api/routers/test_customer_config_router.py`, `tests/codemie/service/test_customer_config_service.py`

- Follow the existing `GET /v1/config` test in the router test file: with `PASSWORD_MIN_LENGTH` patched, assert the unauthenticated response contains `{"id": "passwordMinLength", "settings": {"enabled": true, "value": N}}` with an integer `value`, and that existing ids (`idpProvider`, `mcpAuthOrigin`) are still present.
- In the service tests, check whether anything asserts the exact set or count of `resolve_components()` / `CONFIG_IDS` values (`customer_config_service.py:174,284-287`). Update only what the new id breaks. No YAML or DB-override tests need the id, since `CONFIG_IDS` ids are excluded from overrides.
- Briefly grep `codemie-sdk` for `/v1/config` consumers that reject unknown ids (arch-review plan note). Report the result in the task summary. Change nothing there, which is NG2/NG5.

Test-first: yes - the router test asserting the `passwordMinLength` entry in the JSON body fails before Task 1 lands, and passes after it. Do this task's assertions first if run in order.

## Negative constraints

- NG1 (no change to the minimum, default 12, or any validation): no task edits `config.py`, the request models or the services.
- NG2 (no frontend change): Task 2 only reads `codemie-sdk`.
- NG3/NG4 (no Keycloak, no other rules, no live reload): not touched; value is read at config build, restart-to-apply.
- NG5 (no new endpoint, schema or YAML entry): Task 1 adds only a `CONFIG_IDS` entry and a runtime component.
