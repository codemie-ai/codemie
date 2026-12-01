# Technical Research

**Task**: user-management auth user-provider config (EPMCDME-18034)
**Generated**: 2026-11-27
**Research path**: filesystem

---

## 1. Original Context

Review https://jiraeu.epam.com/browse/EPMCDME-18034 and implement. The main goal is to remove ENABLE_USER_MANAGEMENT and treat everything in the codebase as ENABLE_USER_MANAGEMENT=true

Ticket EPMCDME-18034 "[G0] Remove the ENABLE_USER_MANAGEMENT switch and the JWT-claims mode (codemie)" - body (abridged to its requirements; full text was supplied by the caller):

- What: remove the switch, `LegacyJwtUserProvider` (`rest_api/security/user_providers/legacy_jwt.py`) and every "user management off" path. Afterwards every user has a users row, roles and memberships in the DB; behavior = today with the switch true.
- Scope (backend only; UI flag is EPMCDME-18035): `configs/config.py`, `configs/customer_config.py`; `user_providers/{factory,base,persistent}.py`, `security/authentication.py`, `security/user.py`; `rest_api/main.py` (incl. ServiceNow router registration), `routers/{user,user_management_router,user_profile_router,local_auth_router,auth,cost_centers,hosted_applications}.py`, provisioning package registration, `projects/_common.py`, `assistant/management.py`, `analytics/spending.py`, `enterprise/litellm/proxy_router.py`, `enterprise/idp/dependencies.py`; services `cli_analytics_project_gate.py`, `analytics/handlers/user_handler.py`, `assistant_share_service.py`, `budget/attribution_resolver.py`, `permission/named_grant_service.py`, `user/idp_user_snapshot_service.py`, `user/user_by_id_loader.py`, `triggers/bindings/utils.py`, `models/permission.py`, `models/user_management.py`, `core/hosted_applications/settings.py`; `deploy-templates/values.yaml`, `hosted-applications/README.md`; tests that set/patch the switch or exercise JWT-claims mode. Customer config keeps `features:userManagement` with enabled=true.
- Out of scope: Keycloak bulk import `is_super_admin` fix, `VITE_ENABLE_USER_MANAGEMENT` (EPMCDME-18035), migrating existing JWT-claims deployments.
- Why: stakeholders decided (2026-10-09) the platform always keeps users, roles, memberships in its DB; ACS (EPMCDME-18030) needs one identity model. "35 source/config files and 92 test files reference the switch or the JWT-claims provider."
- AC1-10: switch removed everywhere (env var no effect); JWT-claims mode removed, Persistent provider only; first login creates user row seeded from IdP claims (admin flag, memberships, project-admin flags, KB names, as `create_user_from_idp`); later logins sync profile only (`sync_idp_user_profile`); every switch-gated router/endpoint always on (user mgmt, profile, cost centers, local auth, hosted apps, provisioning, LiteLLM proxy, ServiceNow router registration, user/assistant-share/budget-attribution paths), switch-off branches deleted; CLI-analytics gate always checks DB memberships; local-IdP superadmin bootstrap always runs; `features:userManagement` stays enabled=true and is not derived from the switch; API contract and router-guard/OpenAPI baselines unchanged except switch-dependent differences; no test runs in switch-off/JWT-claims mode or patches the switch; unit suite and quality gates pass.
- Note: file list may be stale; grep real tree for ENABLE_USER_MANAGEMENT / enable_user_management / LegacyJwtUserProvider / legacy_jwt incl. env files, docs, helm, scripts, enterprise package, tests; report inventory with counts per area.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A - one identity model: users, roles, memberships always in DB.**
- Persistent path already exists and is the "switch on" behavior: `PersistentUserProvider` (`rest_api/security/user_providers/persistent.py:77`) -> `_coalesced_authenticate` (leader/follower) -> `AuthenticationService.authenticate_persistent_user` (`service/user/authentication_service.py:545`): loads row; existing user -> `_sync_existing_user` (profile sync); unknown -> `_create_or_recover_user` -> `create_user_from_idp` (`:182`, seeds admin from `ADMIN_USER_ID`/`ADMIN_ROLE_NAME` at `:199`, `project_limit=USER_PROJECT_LIMIT` for non-admin). Budget sync on first login; `sync_idp_user_profile` at `:302`. Dev-header path `authenticate_dev_header` (`:671`) for `ENV=local`.
- JWT-claims path: `LegacyJwtUserProvider` (`legacy_jwt.py`, 69 lines; `idp.authenticate`, ensures username-named workspace via `idp_workspace_name`, writes `IdpUserSnapshot` via `idp_user_snapshot_service.remember`). Selected only in `factory.get_user_provider` (`factory.py:29-36`). Consumers of the factory: `authentication.py:140` only.
- IDP-claims-only support code (exists solely for that mode; consumers listed):
  - `service/user/idp_user_snapshot_service.py` (`remember`, `current_user_from_snapshot`, hourly prune); `repository/idp_user_snapshot_repository.py`; model `IdpUserSnapshot` (`rest_api/models/user_management.py:96`, table `idp_user_snapshots`); registered in `external/alembic/env.py:94`. Config `IDP_USER_SNAPSHOT_MAX_AGE_HOURS`, `IDP_USER_SNAPSHOT_IDENTITY_RETENTION_DAYS` (`config.py:331,334`). Readers: `user_by_id_loader.py:72,92` (gated by `_reads_snapshot` `:61-63`), `legacy_jwt.py`. Tests referencing snapshot/IDP-claims: 9 files (see Section 4).
  - `security/user.py`: `idp_workspace_name` (`:73`), `derive_idp_default_project` (`:78`), `personal_workspace_names` switch branch (`:94`), `User.effective_default_project` off-branch (`:220-224`), `User.resolve_is_admin` off-branch (`:170-173`, recomputes admin from `ADMIN_USER_ID`/`ADMIN_ROLE_NAME`). Consumers: `attribution_resolver.py:30,105,121` (`_idp_default_project` returns None when switch on), `routers/user.py:71-82` (`_get_user_response`), `legacy_jwt.py`.
  - `enterprise/idp/dependencies.py:164-176` `_warn_if_snapshots_rely_on_a_gateway` (logs only when switch off and JWKS off).
  - `LocalIdp.authenticate(allow_stand_in=...)` (`security/idp/local.py:80`): `authentication.py:134-136` passes `allow_stand_in=not config.ENABLE_USER_MANAGEMENT` for HMAC-signed loopback; only caller of `LocalIdp()`; param default `True`.
  - `triggers/bindings/utils.py:62` `_may_stand_in`: `(ENV=="local" or not switch) and not has_row`.

**Purpose B - always-on routers/endpoints (switch gates, same behavior as switch on).**
- `rest_api/main.py:1618-1625` conditional include of `user_management_router`, `user_profile_router`, `local_auth_router` (also `IDP_PROVIDER=="local"`), `activity_events_router`, `project_activity_events_router` (the last two are not named in the ticket). `main.py:1133` `_initialize_jwt_keys`, `:1147` `_bootstrap_superadmin` (requires switch + `SUPERADMIN_EMAIL/PASSWORD` + local IdP), `:1168` `_run_keycloak_migration` (requires switch + `KEYCLOAK_MIGRATION_ENABLED` + keycloak).
- 400 "User management not enabled" guards: `user_management_router.py` (22 gates, one per endpoint, `_USER_MGMT_NOT_ENABLED`), `cost_centers.py` (`_ensure_user_management_enabled`, 8 uses), `projects/_common.py:85` helper (used in `crud.py` 4, `membership.py` 3, `repositories.py` 2, `management.py` 4, `_common.py` 3), `user_profile_router.py:66`, `local_auth_router.py` (6 gates `:99,134,155,178,199,219`), `assistant/management.py:723` `_require_user_management` (7 uses), `hosted_applications.py:85` dependency `user_management` (8 route uses `:236-331`, error code `USER_MANAGEMENT_DISABLED`), `analytics/spending.py:279` (`user_id` param rejected) and description text at `:338`.
- Other gates: `routers/auth.py:53` (CLI login local-cookie branch), `provisioning/__init__.py:51` (`mount_provisioning_api`; still needs `PROVISIONING_API_ENABLED`), `enterprise/litellm/proxy_router.py:601` (live membership check), `service/analytics/cli_analytics_project_gate.py:115` and `:326` (live membership check, two sites), `service/analytics/handlers/user_handler.py:162` (admin users list from DB), `service/assistant/assistant_share_service.py:122`, `rest_api/models/permission.py:217` (`live_grants` returns empty without switch), `service/permission/named_grant_service.py:677` (`load_class_grants` short-circuit), `core/hosted_applications/settings.py:159` (`identity_authority` raises "Hosted applications need user management").
- ServiceNow: no switch-gated ServiceNow router exists in this tree (see statements).

**Purpose C - setting definition and exposure.**
- `configs/config.py:328` definition; `:336` comment on `USER_PROJECT_LIMIT`; `:354` comment; `:1321-1332` `_apply_idp_managed_mode` (called from finalize `:1317`) sets `ENABLE_USER_MANAGEMENT = True` when `IDP_MANAGED_ENABLED` (also rejects `IDP_PROVIDER=local`); `customer_config.py:196-200` builds `features:userManagement` component with `enabled=config.ENABLE_USER_MANAGEMENT` (id key `CONFIG_IDS["userManagement"]`, `customer_config.py:32`).
- Deployment/docs referencing the name: `.env.example:57` (`ENABLE_USER_MANAGEMENT=true`), `deploy-templates/values.yaml:164` (comment only), `hosted-applications/README.md:94,154,243-244`, `.ai-run/guides/api/provisioning-api.md:11`, `.ai-run/guides/testing/testing-patterns.md` (2 lines, "Config-Derived User Flags" section), `.ai-run/guides/development/security-patterns.md` (1), `docs/a2a-integration.md:39`, `docs/hosted-applications/architecture.md:626,900`, `docs/marketplace-management-feature-flags.md:95-97`, `docs/operations/idp-managed-users.md:21`. `standalone/docker/entrypoint.sh:70` sets `VITE_ENABLE_USER_MANAGEMENT` (UI var, EPMCDME-18035). Local `.env` not read (secret-guarded); it may carry the variable.

**Inventory (case-insensitive: ENABLE_USER_MANAGEMENT / enable_user_management / LegacyJwtUserProvider / legacy_jwt; files)**
- `src/`: 33 files (31 `.py` + none in alembic; counted incl. `legacy_jwt.py` itself); config/deploy/docs outside src: `.env.example` 1, `deploy-templates/values.yaml` 1, `hosted-applications/README.md` 1, `standalone/docker/entrypoint.sh` 1 (VITE only), `.ai-run/guides` 3, `docs/` non-superpowers 4, `docs/superpowers/**` 132 historical task/spec/review artifacts (not part of the contract).
- `tests/`: 92 files, 463 occurrences. By dir: `codemie/rest_api` 53, `codemie/service` 27, `codemie/core` 3, `codemie/configs` 3, `codemie/triggers` 2, `unit/routers` 1, `enterprise/litellm` 1, `codemie/workflows` 1, `codemie/agents` 1. 4 files reference `LegacyJwtUserProvider`/`legacy_jwt`: `service/budget/test_attribution_matrix_end_to_end.py`, `rest_api/security/test_user_provider_factory.py`, `.../test_legacy_jwt_default_project.py`, `.../test_hosted_identity_seam.py`. ~31 files set the switch False (115 lines).
- Sibling repos (out of this repo): `codemie-enterprise` 0, `codemie-helm-charts` 0, `codemie-ui` 9 (docs only), `codemie-onboarding` 1 (README), `codemie-code` 1 (e2e backend_app.py).
- `pytest.ini` and `tests/conftest.py` do not set the switch; no CI/Makefile/docker/gitlab/github reference.

### Decisions Already in the Code
- Config default is `False` (`config.py:328`) while production is documented as true (`docs/marketplace-management-feature-flags.md:95`, `.env.example:57`). Any test that does not patch the flag currently runs in switch-off mode (and `pytest.ini` `ENV=local` makes every `User` admin).
- Router-guard profile already pins `"ENABLE_USER_MANAGEMENT": "true"` (`tests/codemie/rest_api/router_guards/guarded_app.py:54`), so `baselines/openapi.json` and `route_precedence.json` already reflect switch-on.
- `User.is_admin` is recomputed from config only when switch off (`user.py:170`); with switch on the DB-supplied value is kept. Recorded in `.ai-run/guides/testing/testing-patterns.md` (Config-Derived User Flags; cites `user.py:142`, now `:160`).
- `IDP_MANAGED_ENABLED` forces the switch on (`config.py:1330-1332`, `docs/operations/idp-managed-users.md:21`); not named by the ticket.
- Snapshot design (EPMCDME-16625 D7/D8/AR-5) deliberately kept scheduled/webhook runs identity-bearing in JWT mode; with rows always present, `load_user_by_id` already returns the DB user first (`user_by_id_loader.py:73-80`).
- Convention for gates: 400 `ExtendedHTTPException` "User management not enabled" per endpoint; tests per router patch `config.ENABLE_USER_MANAGEMENT` (mock-based, per memory "tests match area style").
- Profile sync vs seed split already exists (`_sync_existing_user` vs `create_user_from_idp`) - the AC3/AC4 contract is the current persistent behavior.

### Task Statements Checked Against the Code
- "35 source/config files": src 33 + `.env.example`, `values.yaml`, README = 36 incl. legacy_jwt.py; roughly holds. "92 test files": holds (92).
- "ServiceNow router registration in main.py": contradicted. No `servicenow` in `main.py` or `routers/`; the ServiceNow router (commit cc7f1104d2, EPMCDME-16127) was replaced by the provisioning API (EPMCDME-16905, `routers/provisioning/`); registration is `mount_provisioning_api(app)` at `main.py:1627`. Only `service/settings/settings*.py` mention ServiceNow (unrelated ITSM toolkit).
- Ticket file list omits: `main.py` lifespan helpers (`:1133,1147,1168`), `activity_events_router`/`project_activity_events_router` registration, `IDP_MANAGED_ENABLED` coupling (`config.py:1321-1332`), `IDP_USER_SNAPSHOT_*` settings, `IdpUserSnapshot` model/repository/alembic registration, `user_by_id_loader` consumers (`idp/local.py:115-119`, `triggers/bindings/utils.py:55`), `.env.example:57`, `.ai-run/guides` (3 files), 4 `docs/` pages, `docs/superpowers` historical files, `router_guards/guarded_app.py:54`.
- "Customer configuration keeps features:userManagement enabled=true; no code derives it from the switch": today it IS derived (`customer_config.py:199`); `tests/codemie/configs/test_customer_config.py` covers it.
- "Hosted apps startup refuses without user management": holds (`core/hosted_applications/settings.py:159-160`, README `:243`).
- "Persistent provider is the only provider / first login creates user, later login syncs profile only": holds as current switch-on behavior (`authentication_service.py:545-600`).
- "API contract unchanged; baselines match switch on": holds for profile env (`guarded_app.py:54`). One baseline-visible text: `spending.py:338` description "Only valid when ENABLE_USER_MANAGEMENT=True." is in `baselines/openapi.json` (lines ~45607, 45621).
- "Setting the env var has no effect": `Config` is a pydantic settings class; whether extra env vars are ignored depends on its `extra` setting - unverified here (not checked in `config.py` model_config).
- "Keycloak bulk import is_super_admin" out of scope: `main.py:1168` `_run_keycloak_migration` keeps the switch condition today, so removing it touches adjacent code (keeps `enterprise/migration` in place).

### Consumers of Changed Contracts
- `config.ENABLE_USER_MANAGEMENT` readers: 24 src files above (all in Purpose A/B/C). Plus test patches (463 occurrences / 91 files) and `guarded_app.py:54` env pin.
- `get_user_provider()` / `UserProvider` protocol: `authentication.py` only; `base.py` docstring lists both providers. `test_user_provider_factory.py` covers factory.
- `idp_workspace_name`, `derive_idp_default_project`, `personal_workspace_names`: `attribution_resolver.py`, `legacy_jwt.py`, `user.py`; 1 test file references them (`test_attribution_matrix_end_to_end.py` area).
- `IdpUserSnapshot*` (service, repository, model, alembic env, config keys): consumers listed under Purpose A; tests: `test_idp_user_snapshot_service.py`, `test_idp_user_snapshot_repository.py`, `triggers/bindings/test_trigger_user.py`, `test_deactivated_trigger_owner.py`, `rest_api/security/test_user.py`, `test_authentication.py`, `idp/test_local_idp.py`, `test_legacy_jwt_default_project.py`, `service/budget/test_attribution_matrix_end_to_end.py`.
- `user_management` dependency / `HostedApplicationError("USER_MANAGEMENT_DISABLED")`: `hosted_applications.py`; `test_hosted_applications_router.py`.
- `_ensure_user_management_enabled` / `_require_user_management` helpers: cost_centers, projects/{crud,membership,repositories,management,_common}, assistant/management; tests per router set the flag True/False.
- `Config.ENABLE_USER_MANAGEMENT` via env `ENABLE_USER_MANAGEMENT`: `.env.example`, chart comment, README. `codemie-helm-charts` has no reference.
- `User.is_admin` recompute: every `User(...)` constructed in tests under `ENV=local` or default config (non-patching tests run switch-off).

### Architecture and Layers Affected
Config (`configs`), security (providers, `User`, `authentication.py`, idp), API routers + `main.py` registration/lifespan, services (analytics, budget, permission, user, assistant), models/repositories (`IdpUserSnapshot`), enterprise integrations (litellm proxy, idp), core hosted applications settings, deployment/docs, tests.

### Integration Points
- `authentication.py` -> `user_providers.factory` -> persistent provider -> `AuthenticationService` -> `user_repository`, `user_project_repository`, `budget_service`, `personal_project_service`.
- `triggers/bindings/utils.py` and `idp/local.py` -> `user_by_id_loader` -> `idp_user_snapshot_repository`.
- `attribution_resolver` -> `security/user.py` helpers; `legacy_jwt` -> `authentication_service.ensure_project_exists`.
- Enterprise package (`src/codemie/enterprise/*`) registers IdPs via `enterprise/idp/dependencies.py`; external `codemie-enterprise` has no references.

### Patterns and Conventions
- Typed exceptions `ExtendedHTTPException` (`error-handling.md`); module-level `config` import from `codemie.configs`; Apache header on files; no explanatory comments in changes (memory); Ruff gates (`make ruff`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/api/provisioning-api.md:11` states mount requires both flags. `.ai-run/guides/testing/testing-patterns.md` "Config-Derived User Flags" tells tests to pin `ENABLE_USER_MANAGEMENT`; `security-patterns.md` 1 mention. `docs/hosted-applications/architecture.md`, `docs/operations/idp-managed-users.md`, `docs/marketplace-management-feature-flags.md`, `docs/a2a-integration.md` mention the switch.
- `hosted-applications/README.md` lines 94, 154, 243-244 (ticket-named).

### Architectural Decisions
- EPMCDME-16625 (snapshot D7/D8/AR-1/AR-5/AR-9), EPMCDME-10160 (user management), EPMCDME-13491 (local auth bearer JWT; `docs/superpowers/specs/2026-07-14-epmcdme-13491-...`) - recorded in code comments and `docs/superpowers`.

### Derived Conventions
- Memory notes: SDLC runs must write tests (TDD), no docs/<feature>.md pages, tests mock-based like neighbours, no code comments.

---

## 4. Testing Landscape

### Existing Coverage
- Per-area tests exist for every touched module: `tests/codemie/rest_api/routers/` (user, user_management, projects, cost_centers, local_auth, user_profile, hosted_applications, analytics, cli_analytics gate/evidence, assistant_share), `tests/codemie/rest_api/security/` (authentication, user, user_provider_factory, legacy_jwt_default_project, hosted_identity_seam, `idp/test_local_idp.py`), `tests/codemie/service/{budget,analytics,assistant,user,permission}`, `tests/codemie/triggers/bindings/`, `tests/codemie/configs/{test_config,test_customer_config}.py`, `tests/codemie/core/hosted_applications/test_settings.py`, `tests/codemie/rest_api/test_main_keycloak_migration.py`, `tests/codemie/rest_api/models/test_permission_grants.py`, `tests/unit/routers/test_assistant_sharing_security.py` (3 patches True), `tests/enterprise/litellm/test_cli_attribution_chain.py`, router guards `tests/codemie/rest_api/router_guards/` (test_baseline, openapi snapshot, route precedence, guarded app profile; `test_guarded_app_profile.py:36` ids "user_management_router (ENABLE_USER_MANAGEMENT)").
- Files that exist purely for removed behavior: `test_legacy_jwt_default_project.py`, `test_idp_user_snapshot_service.py`, `repository/test_idp_user_snapshot_repository.py`; mixed: `test_user_provider_factory.py`, `test_attribution_matrix_end_to_end.py`, `test_user.py`, `test_authentication.py`, `test_local_idp.py`, trigger binding tests.

### Testing Framework and Patterns
pytest (xdist `-n 3`, `--import-mode=importlib`, `pytest.ini`), `ENV=local`, `PG_URL` dummy; `patch("...config.ENABLE_USER_MANAGEMENT", True/False)` or `monkeypatch.setattr`; mock-based sessions/repositories (no real Postgres in area).

### Coverage Gaps
- Tests that never mention the flag but construct `User`/call auth paths run with the default False; their behavior under always-true (e.g., `is_admin` handling, `load_class_grants`, `live_grants`) is not asserted anywhere explicitly. First-login seeding (AC3/AC4) is covered in the existing authentication service tests (not re-verified in depth here).

---

## 5. Configuration and Environment

### Environment Variables
- `ENABLE_USER_MANAGEMENT` (to be removed); related: `IDP_MANAGED_ENABLED`, `IDP_PROVIDER`, `ADMIN_USER_ID`, `ADMIN_ROLE_NAME`, `SUPERADMIN_EMAIL`, `SUPERADMIN_PASSWORD`, `PROVISIONING_API_ENABLED`, `KEYCLOAK_MIGRATION_ENABLED`, `USER_PROJECT_LIMIT`, `IDP_USER_SNAPSHOT_MAX_AGE_HOURS`, `IDP_USER_SNAPSHOT_IDENTITY_RETENTION_DAYS`, `JWKS_VALIDATION_ENABLED`.
- `ADMIN_USER_ID`/`ADMIN_ROLE_NAME` other readers: `authentication_service.py:199`, `idp_sync_service.py:313-329`, `enterprise/migration/coordinator.py:119-120`.

### Configuration Files
- `configs/config.py` (settings, `_apply_idp_managed_mode`), `configs/customer_config.py`, `.env.example:57`, `deploy-templates/values.yaml:164` (comment), `pytest.ini`, `config/` (no references).

### Feature Flags and Deployment Concerns
- No chart template sets the variable (only a values comment); sibling helm repo has none. Existing JWT-claims deployments depend on DB migration being done by platform team (out of scope). Table `idp_user_snapshots` and its alembic migration exist; `external/alembic/env.py:94` imports the model.

---

## 6. Risk Indicators

- Inventory breadth: 33 src files, 91-92 test files, 463 test references; large mechanical surface across 6+ packages.
- Default-off in tests: unpatched tests currently run with switch False; flipping to always-true changes behavior of tests that never mention the flag (`User.is_admin` no longer recomputed from roles; `ENV=local` still forces admin at `user.py:166`).
- Ticket's ServiceNow instruction is stale (no such router; see statements); provisioning mount is the real equivalent.
- Unnamed gates exist: `activity_events_router`, `project_activity_events_router` registration (`main.py:1620-1625`), lifespan helpers `main.py:1133,1147,1168`, `IDP_MANAGED_ENABLED` coupling (`config.py:1321-1332`), `docs/operations/idp-managed-users.md:21`.
- Keeping `IdpUserSnapshot` model/table/config keys/alembic registration is a decision: the ticket lists `idp_user_snapshot_service.py` and the model file but not the table drop. Speculative: removing the model may need a migration; spec must decide.
- `user_by_id_loader` / `idp/local.py` `allow_stand_in` / `triggers/bindings/utils._may_stand_in` interplay with `ENV=local` stand-ins: only the `not switch` half goes away.
- `spending.py:338` description feeds `baselines/openapi.json` (AC9 allows only switch-dependent diffs).
- `Config` extra-env handling unverified (AC1 "env var has no effect").
- `.ai-run/guides/testing/testing-patterns.md` and `provisioning-api.md` document the switch; AGENTS.md says guides are source of truth (docs ticket scope: README and values only; memory says no feature docs in repo).
- Existing `Customer config` test and `User` model docstrings/comments cite the switch.
- Audit note (memory): none of the removed paths alter persistence write patterns; first-login create path unchanged.

---

## 7. Summary for Complexity Assessment

The switch is read in 24 src modules (33 files mention switch or legacy provider) across config, security (provider factory, `User`, `authentication.py`, `LocalIdp`), 10 routers plus `main.py` registration and lifespan helpers, and services (analytics gates, budget attribution, permissions, hosted-apps settings, trigger owner loading). The persistent provider, `create_user_from_idp` and profile-only sync already implement AC3/AC4 under switch on, so the change is deletion of off-branches plus removal of JWT-claims support code (`legacy_jwt.py`, snapshot service/repository/model, IDP-claims derivation helpers, `IDP_USER_SNAPSHOT_*` settings). `customer_config` must emit `enabled=True` constant.

Test surface is the dominant cost: 92 files / 463 references, ~31 files setting the switch False, 3 files dedicated to removed behavior and several mixed. The unit default is switch-off, so unpatched tests change semantics when the default becomes true. Router-guard baselines already use the switch-on profile; only one OpenAPI description string references the switch.

Risks: stale ticket list (ServiceNow router absent; unnamed `activity_events` routers, `IDP_MANAGED_ENABLED`, `idp_user_snapshots` table), the table/migration decision, `.env.example`/guides/docs updates, and unverified env-var-ignored behavior.

---

## 8. External References

None named by the task as a path. The Jira ticket URL (https://jiraeu.epam.com/browse/EPMCDME-18034) was not fetched (memory: Jira only via codemie-jira-assistant); its body was taken from `task_context`.
