# Backend: expose PASSWORD_MIN_LENGTH in the public customer config — Spec

**Ticket**: EPMCDME-14251, backend sub-task EPMCDME-18552 (repo `codemie` only; the Sign Up frontend, EPMCDME-18553, is a separate run)
**Size**: S (backend share of the L cross-repo assessment)

## Goal

The unauthenticated Sign Up page cannot learn the enforced minimum password length: nothing in `GET /v1/config` carries it. Expose the value the backend already enforces (`config.PASSWORD_MIN_LENGTH`, `configs/config.py:428`) in that response, so the frontend sub-task can show and enforce the same number.

## Behavior

- `GET /v1/config` is public (`routers/customer_config.py:69-71`, no `Depends(authenticate)`). It returns `List[Component]`, and `ComponentSetting` allows extra keys (`configs/component_resolution.py:31-39`).
- A new runtime component is added in `CustomerConfig._get_runtime_config` (`configs/customer_config.py`), next to `idpProvider` and `mcpAuthOrigin` (`:204-216`). A matching entry is added to `CONFIG_IDS` (`:30-63`).
- Its value is read from `config.PASSWORD_MIN_LENGTH` each time the config is built. That is the same attribute the register, reset, change and admin-create request models use (`rest_api/models/user_management.py:156,182,189,209`). No second default and no new env var exist. As those models read it at import, a changed value takes effect after a restart, and so does this response.

## Contract for the frontend sub-task

Component entry in the `GET /v1/config` list:

```json
{"id": "passwordMinLength", "settings": {"enabled": true, "value": 12}}
```

- `id` is `passwordMinLength` (no `features:` prefix, like `idpProvider`).
- `settings.value` is a JSON integer equal to `PASSWORD_MIN_LENGTH`.
- `settings.enabled` is always `true`; the frontend reads `value` only.
- The entry is always present, for every IdP provider. It is additive; existing entries are unchanged.

## Acceptance criteria

- AC1: With `PASSWORD_MIN_LENGTH=N`, an unauthenticated `GET /v1/config` includes the `passwordMinLength` component with integer `value` N. (task AC1)
- AC2: After the setting changes from 12 to 14 and the backend restarts, the response carries 14. (task AC2)
- AC3: The value is read from `config.PASSWORD_MIN_LENGTH`, the attribute the four request models validate against; no new default or setting is added. (task AC3)
- AC4: The change is additive: existing components and their order are untouched, and no existing consumer test breaks. (task AC4)
- AC5: Unit tests cover the new component's value at the default and at a non-default setting, and its presence in the runtime config list. (task AC4)

## Non-goals

- NG1: Changing the minimum, its default of 12, or any validation in the request models and services.
- NG2: Any frontend change (Sign Up form, store, tests); that is EPMCDME-18553.
- NG3: Keycloak password policy or Keycloak theme pages.
- NG4: Exposing other password rules (number, uppercase, lowercase), or making the value changeable without restart.
- NG5: A new endpoint, a new schema, or a YAML entry in `customer-config.yaml`.

## Decisions

- Component id `passwordMinLength` with integer `settings.value` over a boolean-style `features:*` flag or a new endpoint: it follows the `idpProvider` / `mcpAuthOrigin` precedent, and the frontend already reads such values.
- Runtime-computed component over a YAML-declared one: the value must be the one the backend enforces, so it comes from `config` with no second copy.
- Always emit the component, regardless of `IDP_PROVIDER`, over emitting only for local auth: the value is harmless for Keycloak and the frontend decides where to use it.
- Value kept as `int`, not a string: it is a number, and the contract is simpler for the frontend.
- Restart-to-apply over live reload: the request models read it at import, so a live value would drift from what is enforced.

## Open risks

- A test that asserts the exact set or count of runtime components may need updating; the implementer checks `tests/codemie/service/test_customer_config_service.py` and nearby tests.
- The frontend must treat a missing component as "unknown" (older backend); that is covered by the frontend sub-task.
