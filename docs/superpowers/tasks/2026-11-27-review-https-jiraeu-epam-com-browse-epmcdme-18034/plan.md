# EPMCDME-18034 Implementation Plan: remove ENABLE_USER_MANAGEMENT

**Goal:** the backend behaves as it does today with the switch true; all switch-off and JWT-claims code is deleted. Spec: `spec.md`; research: `technical-analysis.md`.

**Conventions:** Commit per task using the repository's existing convention. No explanatory code comments. No new docs pages. Tests are mock-based like their neighbours. Tests that never mentioned the switch ran switch-off, so fix them in the task that changes their package; where a test is about admin, membership or grants, assert on an explicit non-admin `User` (`ENV=local` makes every `User` admin, `security/user.py:166-169`). The config key stays defined until Task 8 so patches in not-yet-converted tests still resolve. Each task ends with its package's tests green (`poetry run pytest <paths>`); the whole-suite gate is owned by the calling flow.

**Decisions applied from the arch review:** AR-1 and AR-3 as written in the spec (no seed, no alembic exclusion, table untouched). AR-2: `LocalIdp.authenticate` keeps `allow_stand_in` (the unregistered-provider fallback at `persistent.py:123` must keep its stand-in); only `with_snapshot` goes. This deviates from spec Scope 4 and is called out in the digest. AR-4 and AR-5 are applied in Task 9 and Task 10. `factory.py` is deleted along with the legacy provider.

---

### Task 1: Provider selection and login entry points

**Files:** delete `rest_api/security/user_providers/legacy_jwt.py` and `factory.py`; modify `user_providers/base.py:29-30`, `persistent.py:79`, `security/authentication.py:103-148`, `security/idp/local.py:79-136`, `service/user/authentication_service.py` (delete `ensure_project_exists`, only caller was `legacy_jwt.py:58`).

- [ ] `authenticate` builds `PersistentUserProvider()` directly; the signed-loopback call passes the constant `allow_stand_in=False`; drop the switch docstring and stale comments. `LocalIdp.authenticate` drops `with_snapshot` and snapshot-reading text; `aload_user_by_id` is called without it.
- [ ] Tests under `tests/codemie/rest_api/security/`: delete `test_legacy_jwt_default_project.py`; drop legacy cases from `test_user_provider_factory.py` (delete the file if nothing is left); fix `test_hosted_identity_seam.py`, `test_authentication.py`, `idp/test_local_idp.py`. Keep or add first-login seeding (`create_user_from_idp`) and later-login profile-only sync (`sync_idp_user_profile`) cases in `tests/codemie/service/user/` authentication-service tests.

Test-first: yes — `authenticate` with an unknown IdP user calls `create_user_from_idp` once; a second login for the same user calls only `sync_idp_user_profile`, never re-seeding roles, memberships or project-admin; a signed-loopback call for an id with no row raises 401 "User is not active".

### Task 2: Snapshot (JWT-claims) support code

**Files:** delete `service/user/idp_user_snapshot_service.py`, `repository/idp_user_snapshot_repository.py`, `IdpUserSnapshot` in `rest_api/models/user_management.py:96`; modify `external/alembic/env.py:94` (remove the import only), `service/user/user_by_id_loader.py:61-92` (`_reads_snapshot`, `with_snapshot`), `triggers/bindings/utils.py:50-62`, `enterprise/idp/dependencies.py:164-176`, `configs/config.py:331,334` (`IDP_USER_SNAPSHOT_*`).

- [ ] `_may_stand_in` becomes `config.ENV == "local" and not has_row`. `user_by_id_loader` returns the DB user only. Delete `_warn_if_snapshots_rely_on_a_gateway` and its call. Do not drop the table or add a migration.
- [ ] Tests: delete `service/user/test_idp_user_snapshot_service.py` and `repository/test_idp_user_snapshot_repository.py`; fix `triggers/bindings/test_trigger_user.py`, `test_deactivated_trigger_owner.py`, `service/user` loader tests, `idp/test_local_idp.py` snapshot cases.

Test-first: yes — `resolve_trigger_user` for an owner with no row outside `ENV=local` returns None, and with `ENV=local` returns the stand-in; `load_user_by_id` never touches a snapshot repository.

### Task 3: User model and attribution helpers

**Files:** `rest_api/security/user.py:73-94,135-136,161-173,214-224`; `service/budget/attribution_resolver.py:30,103-121`; `rest_api/routers/user.py:71-82`; `service/analytics/cli_analytics_project_gate.py:287`.

- [ ] Delete `idp_workspace_name`, `derive_idp_default_project`, `personal_workspace_names` and `AttributionInput.personal_projects` (its check duplicates the email test in `_is_personal`), plus `_idp_default_project`. `resolve_is_admin` keeps the `ENV=local` rule and otherwise the DB-supplied value; `effective_default_project` is a one-line delegate to `resolve_default_project`, or inline it at both call sites; remove the switch from docstrings. `_get_user_response` always uses the DB path.
- [ ] Tests: fix `tests/codemie/rest_api/security/test_user.py`, `tests/codemie/service/budget/test_attribution_matrix_end_to_end.py` (delete legacy cases), `routers/test_user*.py`.

Test-first: yes — `User` with `is_admin=False` and no `ENV=local` stays non-admin whatever `ADMIN_USER_ID`/`ADMIN_ROLE_NAME` say; the attribution resolver never derives a default project from project names.

### Task 4: Service-layer gates

**Files:** `service/analytics/cli_analytics_project_gate.py:115,326`, `service/analytics/handlers/user_handler.py:162`, `service/assistant/assistant_share_service.py:122`, `rest_api/models/permission.py:217`, `service/permission/named_grant_service.py:677`.

- [ ] Each switch condition is deleted so the switch-on branch is unconditional. Remove patches and switch-off cases in `tests/codemie/service/{analytics,assistant,permission,budget}/`, `tests/codemie/rest_api/models/test_permission_grants.py`, `tests/unit/routers/test_assistant_sharing_security.py`, the CLI analytics gate and evidence tests.

Test-first: yes — a non-admin user without a DB membership for the requested project is rejected by the CLI analytics gate (no config patched); `live_grants` and `load_class_grants` query the DB for a non-admin user.

### Task 5: Routers A (user, profile, local auth, cost centers, auth)

**Files:** `routers/user_management_router.py` (22 gates and `_USER_MGMT_NOT_ENABLED`), `user_profile_router.py:66`, `local_auth_router.py:99-219` (6 gates), `cost_centers.py` (`_ensure_user_management_enabled`, 8 uses), `auth.py:53` (take the switch-on branch).

- [ ] Delete guards and helpers; keep every `Depends` auth guard in place. Remove switch patches and "not enabled" 400 cases in the matching `tests/codemie/rest_api/routers/` files.

Test-first: yes — a user-management endpoint and a cost-center endpoint respond normally with no config patched; the CLI login local-cookie branch in `auth.py` is taken.

### Task 6: Routers B (projects, assistant, hosted apps, spending)

**Files:** `routers/projects/_common.py:85` helper and its uses in `crud.py`, `membership.py`, `repositories.py`, `management.py`, `_common.py`; `routers/assistant/management.py:723` (`_require_user_management`, 7 uses); `routers/hosted_applications.py:85,236-331`; `routers/analytics/spending.py:279,338`; `tests/codemie/rest_api/router_guards/baselines/openapi.json` (the two description lines, about 45607 and 45621).

- [ ] Hosted-apps routes: replace the `user_management` dependency with `Depends(runtime)` and keep the auth `Depends` (the baseline pins the posture); delete the `USER_MANAGEMENT_DISABLED` code. `spending.py`: `user_id` is always accepted; remove "Only valid when ENABLE_USER_MANAGEMENT=True." from the description and update the baseline JSON to match. Fix the matching router tests, `test_hosted_applications_router.py` included.

Test-first: yes — the spending route accepts `user_id` with no config patched; the OpenAPI baseline comparison fails until the description edit lands in both places.

### Task 7: Registration, lifespan, enterprise and hosted settings

**Files:** `rest_api/main.py:1133,1147,1168,1618-1627`; `routers/provisioning/__init__.py:51` (still needs `PROVISIONING_API_ENABLED`); `enterprise/litellm/proxy_router.py:601`; `core/hosted_applications/settings.py:159`; `tests/codemie/rest_api/router_guards/guarded_app.py:54` (remove the env pin) and `test_guarded_app_profile.py:36` (id text).

- [ ] `user_management_router`, `user_profile_router`, `activity_events_router`, `project_activity_events_router` are included unconditionally; `local_auth_router` only when `IDP_PROVIDER == "local"`. The three lifespan helpers lose only the switch condition. `identity_authority` no longer raises. Fix `test_main_keycloak_migration.py`, `tests/enterprise/litellm/test_cli_attribution_chain.py`, `tests/codemie/core/hosted_applications/test_settings.py`, router-guard tests (route list and baselines unchanged apart from Task 6).

Test-first: yes — with `SUPERADMIN_EMAIL`/`SUPERADMIN_PASSWORD` set and a local IdP, `_bootstrap_superadmin` runs and creates an admin-role superadmin users row; hosted `identity_authority` returns without raising.

### Task 8: Config setting and customer config

**Files:** `configs/config.py:328,336,354,1317-1332`; `configs/customer_config.py:196-200`; `tests/codemie/configs/{test_config,test_customer_config}.py`.

- [ ] Remove the setting and the two stale comments. `_apply_idp_managed_mode` keeps only the `IDP_PROVIDER=local` rejection. `features:userManagement` is emitted with a literal `enabled=True`. Remove any remaining patches in `tests/codemie/{workflows,agents,core}` and elsewhere that fail now that the attribute is gone.

Test-first: yes — a `Config` built with env `ENABLE_USER_MANAGEMENT=false` has no such attribute and loads without error (`extra="ignore"`); the customer config component `features:userManagement` is `enabled=True` with no config input.

### Task 9: Config, deploy and docs text

**Files:** `.env.example:57`, `deploy-templates/values.yaml:164`, `hosted-applications/README.md:94,154,243-244`, `.ai-run/guides/api/provisioning-api.md:11`, `.ai-run/guides/testing/testing-patterns.md` ("Config-Derived User Flags"), `.ai-run/guides/development/security-patterns.md:40-47`, `.ai-run/guides/integration/budget-attribution.md:37,39,50` (snapshot and JWT-claims sections), `docs/a2a-integration.md:39`, `docs/hosted-applications/architecture.md:626,900`, `docs/marketplace-management-feature-flags.md:95-97`, `docs/operations/idp-managed-users.md:21`.

- [ ] Delete or reword the stale sentences only; remove references to `legacy_jwt.py`, the snapshot and `IDP_USER_SNAPSHOT_MAX_AGE_HOURS`. Leave `docs/superpowers/**` and `standalone/docker/entrypoint.sh` alone.

Test-first: no — text-only edits.

### Task 10: Final repo-wide check

- [ ] Grep `ENABLE_USER_MANAGEMENT|enable_user_management|LegacyJwtUserProvider|legacy_jwt|idp_user_snapshot|IdpUserSnapshot|IDP_USER_SNAPSHOT` over `src/`, `tests/`, `.env.example`, `deploy-templates/`, `hosted-applications/`, `.ai-run/`, `docs/` excluding `docs/superpowers/`. The only allowed hits: the `Config` no-effect test, the unchanged `external/alembic` migration history, and the `VITE_ENABLE_USER_MANAGEMENT` UI variable. Fix any leftover patch or reference found.

Test-first: no — verification of earlier tasks.

---

**Negative-constraint pass:** no backfill or seed (honored: no task adds one); no table drop or migration (Task 2 leaves it); no `VITE_`/UI/sibling-repo edits (Task 9 and 10 exclude them); no ServiceNow work (none); no persistent-login behaviour change (Task 1 keeps the stand-in, adds no new refusal); no new docs pages or code comments (conventions); trigger-owner lookup-error handling stays out (not in any task).
