# EPMCDME-18034: Remove the ENABLE_USER_MANAGEMENT switch and the JWT-claims mode

## Intent

Stakeholders decided (2026-10-09) that the platform always keeps users, roles and project memberships in its own DB, and ACS (EPMCDME-18030) needs one identity model. The backend therefore behaves exactly as it does today with `ENABLE_USER_MANAGEMENT=true`, and everything that exists only for the switch-off (JWT-claims) mode is deleted. Backend only: the UI variable `VITE_ENABLE_USER_MANAGEMENT` (EPMCDME-18035), the Keycloak bulk-import `is_super_admin` fix and migrating existing JWT-claims deployments are out of scope.

Source of truth for "today with the switch on": `PersistentUserProvider` (`rest_api/security/user_providers/persistent.py:77`) and `AuthenticationService.authenticate_persistent_user` (`service/user/authentication_service.py:545`). This is a deletion task, not a redesign; no new behavior is introduced.

## Approach

Considered: (1) delete the switch and every off-branch, keeping on-branch behavior, and delete the JWT-claims-only support code; (2) leave the setting as a deprecated always-true constant; (3) split into a switch-removal ticket and a JWT-code-removal ticket. Chosen: 1. A constant (2) leaves dead conditionals and misleads readers; a split (3) leaves a half-state where `legacy_jwt.py` is unreachable but still tested.

## Scope

1. **Setting.** Remove `ENABLE_USER_MANAGEMENT` from `configs/config.py` (definition, comments at `:336,:354`). `Config` has `extra="ignore"` (`config.py:1160`), so a leftover env var is silently ignored with no extra code. `IDP_MANAGED_ENABLED` stays; `_apply_idp_managed_mode` keeps only its rejection of `IDP_PROVIDER=local` and loses the switch-forcing lines.
2. **User provider.** Delete `legacy_jwt.py`, the factory selection and the protocol docstring mention of it. `authentication.py` uses the persistent provider directly. No code path reads membership, roles or project-admin from JWT claims.
3. **JWT-claims support code, deleted.** `idp_user_snapshot_service.py`, `idp_user_snapshot_repository.py`, the `IdpUserSnapshot` model and its `alembic/env.py` import, `IDP_USER_SNAPSHOT_*` settings, the snapshot half of `user_by_id_loader.py` (`_reads_snapshot`, `with_snapshot`), `idp_workspace_name`, `derive_idp_default_project`, the off-branches of `personal_workspace_names`, `User.effective_default_project` and `User.resolve_is_admin` in `security/user.py`, the `attribution_resolver.py` `_idp_default_project` fallback, `routers/user.py` `_get_user_response` snapshot/derivation branch, and `enterprise/idp/dependencies.py` `_warn_if_snapshots_rely_on_a_gateway`. `User.resolve_is_admin` keeps the `ENV=local` admin rule and otherwise keeps the DB-supplied value.
4. **Local IdP stand-ins.** `LocalIdp.authenticate` loses the `allow_stand_in` and `with_snapshot` parameters: signed loopback callbacks always need an active users row, and the stand-in user exists only on the `ENV=local` early return. `triggers/bindings/utils._may_stand_in` becomes `ENV == "local" and not has_row`.
5. **Routers and endpoints always on.** Delete every "User management not enabled" guard and helper (`user_management_router`, `cost_centers`, `projects/_common.py` helper and its uses in crud/membership/repositories/management, `user_profile_router`, `local_auth_router`, `assistant/management.py` `_require_user_management`, `hosted_applications.py` `user_management` dependency and `USER_MANAGEMENT_DISABLED` code, `analytics/spending.py` `user_id` rejection). `main.py` registers `user_management_router`, `user_profile_router`, `local_auth_router` (still only for `IDP_PROVIDER=="local"`), `activity_events_router` and `project_activity_events_router` unconditionally. `mount_provisioning_api` and `litellm/proxy_router.py` lose the switch check; provisioning still requires `PROVISIONING_API_ENABLED`. `routers/auth.py:53` takes the switch-on branch.
6. **Services.** Switch-off short-circuits are removed so the switch-on branch is unconditional: `cli_analytics_project_gate.py` (both sites), `analytics/handlers/user_handler.py`, `assistant_share_service.py`, `models/permission.py` `live_grants`, `named_grant_service.py` `load_class_grants`, `budget/attribution_resolver.py`.
7. **Lifespan (`main.py`).** `_initialize_jwt_keys`, `_bootstrap_superadmin` and `_run_keycloak_migration` lose the switch condition only; their other conditions (`SUPERADMIN_EMAIL/PASSWORD`, local IdP; `KEYCLOAK_MIGRATION_ENABLED`, keycloak) stay.
8. **Hosted apps.** `core/hosted_applications/settings.py` `identity_authority` no longer raises "Hosted applications need user management", so startup no longer refuses on that account.
9. **Customer config.** `customer_config.py` emits `features:userManagement` with `enabled=True` as a constant, not read from config.
10. **OpenAPI.** The sentence "Only valid when ENABLE_USER_MANAGEMENT=True." is removed from the `user_id` query description in `spending.py:338`, and the two affected lines in `tests/codemie/rest_api/router_guards/baselines/openapi.json` are updated. This is the only baseline difference. The `ENABLE_USER_MANAGEMENT: "true"` pin in `router_guards/guarded_app.py:54` and the id text at `test_guarded_app_profile.py:36` are removed.
11. **Text updates.** Remove the switch from `.env.example:57`, `deploy-templates/values.yaml:164`, `hosted-applications/README.md` (`:94,154,243-244`), the three `.ai-run/guides` mentions (`api/provisioning-api.md:11`, `testing/testing-patterns.md` "Config-Derived User Flags", `development/security-patterns.md`), and the four existing `docs/` pages that name it (`a2a-integration.md`, `hosted-applications/architecture.md`, `marketplace-management-feature-flags.md`, `operations/idp-managed-users.md`), keeping edits to deleting or rewording the stale sentence. No new docs pages. `docs/superpowers/**` history is untouched.
12. **Tests.** Remove every patch, monkeypatch and env pin of the switch (about 92 files); delete tests whose only subject is the removed behavior (`test_legacy_jwt_default_project.py`, `test_idp_user_snapshot_service.py`, `test_idp_user_snapshot_repository.py`, the legacy-provider cases of `test_user_provider_factory.py`, `test_hosted_identity_seam.py`, `test_attribution_matrix_end_to_end.py`) and every switch-off assertion in mixed files. Add or keep mock-based tests, in the style of each neighbouring file, for: first login seeding the users row from IdP claims, a later login syncing profile only, the `features:userManagement` constant, the CLI analytics gate always using DB memberships, superadmin bootstrap running on the local-IdP path, and an `ENABLE_USER_MANAGEMENT` env var having no effect on `Config`. Tests that never mentioned the switch ran with it off by default; they are re-run and fixed individually, with no global conftest fixture.

## Acceptance criteria

1. The switch is absent from backend `src/`, `tests/`, `values.yaml` and README; setting the env var has no effect.
2. `LegacyJwtUserProvider` and the factory selection are deleted; no path takes membership, roles or project-admin from JWT claims.
3. First login of an unknown IdP user creates a users row seeded from IdP claims (admin flag, project memberships, project-admin flags, KB names) as `create_user_from_idp` does today.
4. Later logins sync only profile fields (`sync_idp_user_profile`) and never re-seed roles, memberships or project-admin.
5. All previously gated routers and endpoints are always registered with switch-on behavior; every switch-off branch is deleted.
6. The CLI analytics project gate always checks DB memberships.
7. Local-IdP superadmin bootstrap always runs on the persistent path and creates a superadmin users row with the admin role.
8. `features:userManagement` is enabled=true as a constant.
9. Route list and router-guard baselines are unchanged except the removed `spending.py` description sentence.
10. Regression tests of user, project, budget and analytics routers pass, no test runs in switch-off or JWT mode, and the full unit suite and `make ruff` pass.

## Non-goals

- Keycloak bulk import `is_super_admin` fix.
- `VITE_ENABLE_USER_MANAGEMENT` and any UI or `standalone/docker/entrypoint.sh` change (EPMCDME-18035).
- Migrating existing JWT-claims deployments or backfilling users rows for them.
- Dropping the `idp_user_snapshots` table or adding an alembic migration.
- Changes to sibling repos (`codemie-ui`, `codemie-code`, `codemie-onboarding`).
- New feature docs pages, explanatory code comments, or behavior changes to the persistent login path.
- Any ServiceNow router work.

## Decisions

- The ticket's ServiceNow router registration is dropped from scope over recreating it: no such router exists in this tree, the provisioning API replaced it (`main.py:1627`); the provisioning mount is handled instead.
- `activity_events_router` and `project_activity_events_router` become unconditional over staying gated: they sit under the same switch and are covered by AC5.
- The three lifespan helpers keep their non-switch conditions over being made unconditional: only the switch is in scope.
- `IDP_MANAGED_ENABLED` stays with its local-IdP rejection over being removed: the switch-forcing is the only part that depends on the removed setting.
- The `IdpUserSnapshot` model, service, repository and `IDP_USER_SNAPSHOT_*` settings are deleted over kept: they exist only to support JWT-claims mode and the ticket names the service and model files.
- The `idp_user_snapshots` table is left in place with no drop migration over dropping it now: removing the code first keeps a rollback to the previous release working, and the orphan table can be dropped later in a separate migration.
- `LocalIdp.allow_stand_in` and `with_snapshot` parameters are removed over kept as dead parameters: with the switch always on, the former is always False.
- `_may_stand_in` keeps the `ENV == "local"` half over deleting the function: only the `not switch` half goes.
- Env var behavior relies on `Config` `extra="ignore"` over adding an explicit rejection of the old name.
- The `spending.py` description sentence is removed and the OpenAPI baseline updated over leaving stale text: it names a setting that no longer exists.
- Tests that relied on the unpatched default (switch off) are fixed one by one over adding a global fixture: a fixture would hide which tests depend on user-management behavior.
- `.ai-run/guides` and the four existing `docs/` pages drop the stale switch text over being left: guides are the source of truth. `docs/superpowers/**` history is left alone.
- `customer_config` emits a literal `enabled=True` over reading any config value.

## Open risks

- Existing JWT-claims deployments that upgrade without a DB migration break at login; migrating them is explicitly out of scope.
- Tests that never touched the switch ran with it off, so some may fail only after the default flips; the full unit suite must be run to find them.
- Sibling repos still mention the switch (`codemie-ui` docs, `codemie-onboarding`, `codemie-code`); they need their own follow-up.
- `.env` files on developer machines may still carry the variable; it is ignored.
