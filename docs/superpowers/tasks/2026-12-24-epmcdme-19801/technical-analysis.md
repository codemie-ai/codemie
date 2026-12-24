# Technical Research

**Task**: project rename delete assets-check member-spend-limits
**Generated**: 2026-12-24
**Research path**: codegraph

---

## 1. Original Context

Verbatim text: `docs/superpowers/tasks/2026-12-24-epmcdme-19801/requirements.local.md` (same directory). Not repeated here. "AC n" below is the n-th acceptance criterion of that file.

---

## 2. Codebase Findings

Short names: **PS** = `src/codemie/service/project/project_service.py`, **AR** = `src/codemie/repository/application_repository.py`, **SS** = `src/codemie/service/settings/settings.py`.

### Existing Implementations

**Purpose A: know which assets a project still has**
- `ApplicationRepository.get_project_entity_counts_bulk` (AR:685-800): one UNION ALL query, returns `{project: {"<type>_count": n}}`. Matches the exact project name.
  - Counts all `assistants.project`, `workflows.project`, `skills.project`, `index_info.project_name` rows.
  - Counts `settings.project_name` only with `setting_type = PROJECT`. No alias filter: the spend-limit flag and `__internal__*` rows are included.
  - Counts `budgets` and `project_budget_groups` only with `deleted_at IS NULL`.
  - Does not count hosted applications or guardrails.
- `HostedApplications` (`src/codemie/rest_api/models/hosted_application.py:66`): `project` is NOT NULL text, indexed, no foreign key. `lifecycle_state` is `active`, `purging` or `purged`. Delete sets `purging` (`service/hosted_applications/catalog.py:1000`); a worker finishes the purge (`maintenance.py:213`); the purged row keeps its `project` until the audit period ends (`retention.py:351`).
- `Guardrail.project_name` (`src/codemie/rest_api/models/guardrail.py:49`): indexed text, no foreign key, no soft delete. `GuardrailAssignment` (`:112`) also has `project_name`, and `entity_id` holds the project name when `entity_type = project`.

**Purpose B: refuse a change while assets remain**
- `_check_has_no_resources(session, project_name, action)` (PS:763-787): raises 409, message `ERRORS.HAS_RESOURCES` (PS:138), `details=str(non_zero)`, a Python dict as a string. It always leaves out `integrations_count`, and returns all counts. Only caller: `delete_project` (PS:835).
- HTTP body: `{"error": {"message", "details", "help"}}` (`src/codemie/rest_api/main.py:1975-2010`).

**Purpose C: rename a project** — `update_project` (PS:337-425), one `get_session()`:
1. Loads the project; admin, maintainer or project admin only (PS:562).
2. If the flag is sent and differs from the stored one, requires Budget Management (PS:363).
3. `_resolve_updated_name` (PS:581): format, duplicate name, then 409 `NAME_ASSIGNED_USERS` if any member exists. Runs whenever `name` is sent, also when it is unchanged.
4. If the name changes: locks the project row, moves repository registrations (PS:387-390).
5. `application_repository.update_project` sets `id` and `name`, then flushes (AR:833-852).
6. If the flag is sent: `SettingsService.set_enforce_member_spend_limits(new name)` (PS:403), before the commit.
7. Activity events, commit, then member allocation resync (PS:424; failures are only logged).

**Purpose D: delete a project** — `delete_project` (PS:790-879); the router owns the session and commit (`src/codemie/rest_api/routers/projects/management.py:181-202`). Order: personal check, members other than the creator, asset check, integrations deleted, soft-deleted budgets and groups detached, row lock, registrations and project deleted, event. `SettingsService.delete_setting` commits in its own session, so integrations are gone even if a later step fails.

**Purpose E: keep the member spend limit flag**
- One `settings` row: alias `project_member_budget_tracking_enabled` (SS:151), type `ENVIRONMENT_VARS`, `setting_type = PROJECT`, one encrypted value `enabled`. No column on `applications`. No cache found on the read path (`retrieve_setting`, SS:2046).
- Write: `set_enforce_member_spend_limits` (SS:1264) → `upsert_project_setting` (SS:365) → `create_setting` → `ensure_application_exists` (SS:450), or `update_settings` when a row exists under that name.
- Readers of `get_enforce_member_spend_limits` (SS:1228), all by project name: `routers/projects/crud.py:192,320`, `management.py:84`, `routers/project_budget_router.py:105,472,571`, `enterprise/litellm/project_member_runtime_sync.py:184,195`, `service/budget/budget_service.py:1850`, `project_budget_service.py:1124,1394,1698,1938,2436,2831`, `shared_project_budget.py:63`, PS:364,384. Bulk reader: SS:1248.

**Purpose F: move an integration to another project name**
- `SettingsTransferService` (`src/codemie/service/settings/settings_transfer_service.py`): changes `settings.project_name` in place under a row lock, encrypted values untouched (`_apply`, :307). It refuses the spend-limit alias as subsystem-managed (:70, :380) and requires both projects to exist (:181). Used by `routers/project_settings.py:180-189` and the user-settings equivalent.
- `RepositoryRegistrationRepository.rename_project` (`service/project/repository_registration_service.py:191`): UPDATE by old name in the caller's transaction.

**Other rename or delete paths**
- No other code renames a project. `UserProjectRepository.rename_project_cascade` (`user_project_repository.py:328`) has only test callers.
- `reconcile_personal_project_on_email_change` (`personal_project_service.py:120`) soft-deletes a personal project with no asset check.
- The provisioning API creates and updates only; no rename or delete found in `provisioning_service.py`.

### Decisions Already in the Code

- **Integrations do not block a delete; they are removed, non-atomically.** PS:779, 838-842. Reason recorded in `docs/superpowers/tasks/2026-09-14-epmcdme-14866-project-deletion-integrations/spec.md` (user-approved).
- **Foreign keys to `applications.id` have no ON UPDATE action**: `budgets` (`a9c8d7e6f5b4:65`), `project_budget_groups` (`fd6943f33934:46`), `project_budget_assignments` and `project_member_budget_assignments` (`a1b2c3d4e5f7:86,131`, ON DELETE CASCADE only), `project_enrichment.application_id` (`d3c838ee6ab9:39`). Delete detaches soft-deleted budgets and groups first (PS:844-845); rename does not. Reason for the difference: none found.
- **Session joining is opt-in.** `get_session()` joins only inside `transactional_session()` (`src/codemie/clients/postgres.py:442-481`). `save()` and `update()` join it; `get_by_fields`, `get_by_id` and `delete()` always open their own session (`rest_api/models/base.py:505-592`), so they do not see uncommitted changes.
- **Row lock convention**: registration, rename and delete lock the project row (`lock_project`, `repository_registration_service.py:119`). The asset check on delete runs before that lock.
- **Counts have two readers**: PS:777 and the project list, `project_visibility_service.py:94`.

### Task Statements Checked Against the Code

- "The only check on a rename is that the project has no members" — holds for assets (PS:593); name format and duplicates are also checked.
- "The check's description names deleted and renamed, but rename does not call it" — holds (PS:771, 835).
- "The check counts assistants, workflows, skills, data sources and budgets" — holds; budget groups are also counted, and integrations are counted but ignored.
- "Hosted applications and guardrails are not counted" — holds.
- "Rename with the flag hangs" — holds from the code. The lookup under the new name finds nothing, so `create_setting` runs; its second session inserts the same primary key that the uncommitted rename holds. Not reproduced here.
- "After the cancel, the rename was committed" — consistent: `ensure_application_exists` swallows all exceptions (`service/user/application_service.py:87-92`).
- "Creating an assistant auto-creates the project with no members" — consistent with `ensure_application_exists`; the creator cannot-be-removed rule was not traced.
- AC 4 (move the flag on rename) — today no code moves it. A rename without the flag leaves the row under the old name; a rename with it would write a second row.
- AC 5 — holds today.
- AC 6 — contradicted in one case: a project whose only leftovers are soft-deleted budgets, groups or budget assignments, or an enrichment row, passes the counts, but the foreign keys above reject the `id` change.
- AC 9 — today's message lists neither type, and does list integrations although delete never blocks on them.
- "Edit Project form sends the flag", "Delete is enabled in the UI" — unverified; the UI is in another repository.
- Non-goal "moving assets on a rename" — no existing mechanism does this.

### Consumers of Changed Contracts

- `get_project_entity_counts_bulk`: PS:777 sums every key except integrations, so any new key blocks a delete automatically. `project_visibility_service.py:94` passes the dict to `ProjectCounters` (`rest_api/models/project.py:26`), which declares five counts and already ignores the budget keys.
- `ProjectCounters` schema: stored in `tests/codemie/rest_api/router_guards/baselines/openapi.json:26867`.
- `HAS_RESOURCES`: used only at PS:784. `{action}` is a template field.
- `set_enforce_member_spend_limits`: only caller PS:404.
- `ensure_application_exists`: many callers (datasources, assistants, Bedrock imports, settings); any of them recreates a project row for an old name.
- `update_project` (service): only caller `management.py:59`. The response then reads the flag by the new name (`management.py:84`).

### Architecture and Layers Affected

API (`routers/projects/management.py`), service (PS, SS), repository (AR), models (read only).

### Integration Points

PostgreSQL row and primary-key locks; LiteLLM member resync after commit (30 s timeout, `project_member_runtime_sync.py:395`).

### Patterns and Conventions

Errors are `ExtendedHTTPException` with texts in `ProjectService.ERRORS`. AR imports models inside the function to avoid import cycles (AR:703).

**Other tables that hold a project name and are not counted**: `user_projects`, `repository_project_registrations` (moved), CodeMinions sessions, per-project enablement and quotas (`rest_api/models/codeminions.py:251,493`, `codeminions_quota.py:43`), user-type `settings`, workflow executions, conversations, usage and activity rows, `user_model_overrides` (tied to `user_projects`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/data/database-patterns.md` (keep transaction boundaries visible), `.ai-run/guides/testing/testing-service-patterns.md` (mock repositories in service tests). No guide covers project rename or delete.

### Architectural Decisions
The EPMCDME-14866 spec named above.

### Derived Conventions
Data that follows a rename moves by an UPDATE in the caller's session, not committed in the helper.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/project/test_project_service_delete_update.py`: delete blocked per asset type, integrations removed, flag saved and resynced. Mocked. Count helpers at :61-86 list the seven keys.
- `tests/codemie/service/project/test_project_registration_lifecycle.py`: the only rename tests; SQLite, real registrations, mocked `application_repository`.
- `tests/codemie/repository/test_application_repository_entity_counts.py`: compiled-SQL checks; the zero-count test (:65) compares the exact key set.
- `tests/codemie/rest_api/routers/test_projects_router.py`: PATCH and DELETE wiring.

### Testing Framework and Patterns
pytest with `unittest.mock`. PostgreSQL tests exist in other areas, enabled by `TEST_LOCAL_PG_URL`.

### Coverage Gaps
- No test for the rename refusal with members, a rename with the flag, or a rename with assets.
- No test runs a rename against PostgreSQL, so neither the hang nor the foreign keys are covered; mocks and SQLite do not reproduce the lock wait.

---

## 5. Configuration and Environment

### Environment Variables
None specific to this area.

### Configuration Files
None found.

### Feature Flags and Deployment Concerns
Budget Management gate on a flag change (`ensure_budget_management_enabled`, PS:366). Delete is refused under an IdP lock (`management.py:185`); PATCH has no such dependency.

---

## 6. Risk Indicators

- Soft-deleted budgets, groups, assignments and enrichment rows pass the asset check but break a rename through foreign keys (Decisions; AC 6).
- Settings reads never join an ambient transaction, so wrapping the rename in `transactional_session()` does not make the flag lookup see uncommitted changes.
- `_check_has_no_resources` always ignores integrations, while AC 1 and AC 4 need them to block a rename, except the flag.
- `__internal__*` project settings are counted but hidden from the integrations list (SS:304): a rename could be refused for a row the user cannot see.
- The ticket does not say whether user-type settings with the project name count as "integrations"; the count excludes them.
- `purging` applications still hold the project name; the ticket exempts only purged ones.
- An asset created between the check and the commit is not blocked: asset creation does not take the project row lock.
- Exact-key tests and, if `ProjectCounters` changes, the OpenAPI baseline are sensitive to new count keys.
- Speculative: proving that the rename no longer hangs needs a PostgreSQL test or a local-stack check.

---

## 7. Summary for Complexity Assessment

The task touches the service and repository layers of project management. The behaviour sits in three existing files: `project_service.py` (rename and delete flow, error text), `application_repository.py` (asset counts) and `settings.py` (spend-limit flag storage). The router and models are read but hold no logic that causes either defect. No other code path renames a project.

Most parts have a precedent: the 409 check already takes an action word, the count query has one block per asset type, and repository registrations already move inside the rename transaction. The less familiar part is the transaction boundary: the flag is an encrypted settings row written through a second session, which causes the hang, and nothing moves that row today. Foreign keys to `applications.id` without ON UPDATE also make a rename fail for projects that keep soft-deleted budget rows.

Delete is well covered by mocked unit tests. Rename has two SQLite tests, and none covers assets, the flag or PostgreSQL locking. The main risks are the session handling, the foreign keys, and which settings rows count as blocking integrations.

---

## 8. External References

None named by the task.

## Facts Added by Review

Researched for the names the spec relies on, after the analysis above was written. Read like the facts layer; where a line here contradicts one above, this one was read later.

- `UserModelOverride`, table `user_model_overrides` - `rest_api/models/user_model_override.py:26-69`. A user's own model list within a project.
- Created with the same keys in `src/external/alembic/versions/bbba81be075b_add_user_model_overrides_table.py:33-49`.
- On rename: the cascade does not fire. `_resolve_updated_name` returns 409 when the project has any `user_projects` row (`service/project/project_service.py:593-595`), and an override cannot exist without one. `user_projects.project_name` itself has no foreign key (`rest_api/models/user_management.py:79`).
- On delete: the creator's membership is removed (`project_service.py:855-856`), and the database deletes that user's override with it. The asset check does not count overrides.
- `SettingsIndexService` - `service/settings/settings_index_service.py:37`. Read-only list of `settings` rows. Neither rename nor delete calls it.
- not `is_admin_or_maintainer`: rows that are both `LITE_LLM` type and have an alias starting `codemie:project:` are hidden (`:125-131`). The prefix is `SettingsService.PROJECT_BUDGET_ALIAS_PREFIX` (`service/settings/settings.py:152`).
- Override tied to membership, not to the application row. Alternative: a key to `applications`. Reason: the row goes and is renamed with the membership (docstring, `user_model_override.py:33-35`). A test pins it (`test_override_is_not_tied_to_the_applications_row`).
- "Precedent: `user_model_override.py:60`" - **holds** for the clause. It differs from the spec's five keys in two ways: its parent is `user_projects`, not `applications.id`, and it is deferrable.
- "The list hides them [project LiteLLM keys] from project admins (`settings_index_service.py:125-131`)" - **holds**.
- Runtime read: `service/llm/user_override_cache.py:50` (`load_user_override`), called from `service/llm/model_access.py:136`, `service/llm/model_availability_service.py:295,377` and `service/llm_service/llm_service.py:1435`; the last one also serves `rest_api/routers/llm_models.py:59`. The lookup is by project name; the answer is remembered for one request only.
- `src/external/alembic/env.py:103`.
- `run`: `rest_api/routers/settings.py:84`, `project_settings.py:84`, `user_settings.py:137`.
- `get_users`: `rest_api/routers/project_settings.py:64`.
- Inherited `_decrypt_fields`: `service/index/index_encrypted_settings_service.py:97`, `service/internal_requests/integrations.py:265`.
