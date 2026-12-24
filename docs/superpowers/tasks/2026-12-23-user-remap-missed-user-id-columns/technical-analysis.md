# Technical Research

**Task**: user remap, permissions sharing, ownership columns, user id migration (EPMCDME-19808)
**Generated**: 2026-12-23
**Research path**: filesystem (worktree codemie-main at f0af1fdcb3)

---

## 1. Original Context

Implement the fix for Jira bug EPMCDME-19808. The full ticket, with its nine acceptance criteria, is at /Users/bohdan_maliar/Projects/codemie-dev/codemie-main/docs/superpowers/tasks/2026-12-23-user-remap-missed-user-id-columns/story.md — read it first and treat it as the verbatim requirements.

Method note: the column inventory comes from (a) `SQLModel.metadata` after importing all model modules (108 tables) and (b) the catalog of a throwaway Postgres migrated to Alembic head `a7d3c5e19b24` (133 tables, partitions excluded; database dropped afterwards). Paths below are relative to `src/codemie/` unless they start with `src/` or `tests/`. `svc` = `service/user/user_remap_service.py`.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: move a user to a new id, keeping access and ownership**

- Entry: `POST /v1/admin/users/remap`, `rest_api/routers/user_management_router.py:269-277`, guard `admin_access_only`. ACS permission `user:remap` (`src/codemie_acs/service/registry/catalog.py:253`, `route_links/users.py:76`). Endpoint is also in the IdP-lock request list (`tests/codemie/rest_api/test_idp_lock_requests.py:64`). No other caller of the service.
- Request `UserRemapRequest` (`rest_api/models/user_management.py:255-272`: two non-blank strings). Response `CodeMieUserDetail` (`:291-312`): user, projects, knowledge bases. **No per-table counts are reported** anywhere (no rowcount is read).
- `remap_user_flow` (svc:147-161): one `get_session()`, one `session.commit()`; an exception leaves the `with` uncommitted. The detail view is read after commit.
- `remap_user` (svc:163-220), in order:
  1. `SELECT ... FOR UPDATE` on old `users` row (svc:222-230). If absent: return the row at `new_user_id` if it exists (no writes, no audit event), else 404 (svc:189-193). This is the second-run behaviour.
  2. 409 if `new_user_id` already has a `users` row (svc:232-241). Only `users` is checked.
  3. `SET CONSTRAINTS ALL DEFERRED`; update `users.id`; `_USER_ID_FK_TABLES` (svc:70-76); `codemie.user_enrichment` (svc:261).
  4. `_PLAIN_ID_COLUMNS` (svc:94-120).
  5. Run-time FK pass: every single-column FK to `users.id` in `public`/`codemie` from `pg_constraint` (svc:52-67, 275-283). Composite FKs are skipped (`array_length(conkey,1)=1`).
  6. JSONB: `_CREATED_BY_JSONB_COLUMNS` `{id}` (svc:124-135), `_USER_ENTITY_JSONB_COLUMNS` `{user_id}` (svc:138-141), `assistants.system_prompt_history[].created_by.id` (svc:311-333).
  7. `USER_REMAPPED` activity event in the same session (svc:205-219).
- **Collision handling: none.** No pre-delete, merge or ON CONFLICT. A unique violation raises and aborts the whole remap.
- Not done by the remap: no `invalidate_user_from_cache` (`service/user/authentication_service.py:72`, used by other user mutations), no token-exchange cache eviction (`service/security/token_exchange_service.py:51`), nothing outside Postgres.

**Inventory: handled today** (unique/PK containing the column in brackets)

- Fixed lists, `user_id`: `user_projects` [(user_id,project_name); (user_id) where is_default], `user_knowledge_bases` [(user_id,kb_name)], `email_verification_tokens`, `user_preferences` [PK], `user_profile_settings` [PK], `user_enrichment`, `a2a_tasks`, `agent_workspaces` [(conversation_id,user_id)], `assistant_clone_event`, `assistant_prompt_variable_mapping` [(assistant_id,user_id)], `assistant_user_interaction` [(assistant_id,user_id)], `assistant_user_mapping` [(assistant_id,user_id,workflow_id)], `conversation_analytics`, `conversation_folders`, `conversations`, `conversation_metrics`, `kata_user_interaction` [(kata_id,user_id)], `leaderboard_entries`, `mcp_configs`, `project_member_budget_assignments` [(project_name,budget_category,user_id) active], `project_spend_tracking` [(project_name,budget_id,user_id,spend_date) member_budget rows; no model class in `src/`], `settings`, `skill_events`, `skill_user_interaction` [(skill_id,user_id)], `user_data`, `user_kata_progress` [(user_id,kata_id)].
- Fixed lists, string: `applications.created_by`, `budgets.created_by`, `cost_centers.created_by`, `project_budget_groups.created_by`, `shared_conversations.shared_by_user_id`.
- Fixed lists, JSONB: `assistants.created_by`, `assistants.system_prompt_history`, `assistant_configurations.created_by`, `guardrails.created_by`, `guardrail_assignments.created_by`, `index_info.created_by`/`updated_by`, `mcp_configs.created_by`, `permissions.created_by`, `settings.created_by`, `skills.created_by` [(name, created_by->>'id', project)], `workflows.created_by`, `workflow_executions.created_by`.
- **Only by the run-time FK pass** (in no list): `activity_events.actor_id`, `assistants.marketplace_decided_by`, `budgets.owner_user_id`, `user_budget_assignments.user_id` [PK (user_id,category)], `user_model_overrides.user_id` [(user_id,project_name)], `mm_audit_run.triggered_by_id`, `mm_llm_assessment.requested_by_id`, `mm_review_decision.decided_by_id`.

**Inventory: NOT handled** (column | keys | who sees or uses it)

Access / ownership named by the ticket:
- `permissions.principal_id` where `principal_type='USER'` | UQ (resource_type,resource_id,principal_type,principal_id) | every named and link grant: `live_grants` (`rest_api/models/permission.py:217-231`), `service/permission/named_grant_service.py:110-111,223-224,255` (an orphan id is listed to the owner as a raw id, `:504-510`), hosted catalog (`service/hosted_applications/catalog.py:194`), download grants (`download_grants.py:84-105`).
- `hosted_applications.created_by` (JSONB `id`) | index on `created_by->>'id'`, not unique; CHECK on purged rows covers only username/name | ownership (`rest_api/models/hosted_application.py:145-146`), 50-app limit (`catalog.py:524-527`), open uploads (`uploads.py:82,455`), quota-state lock (`maintenance.py:260`, `retention.py:185`, `retry.py:100`).
- `assistants.creator` (string, default `"system"`, `rest_api/models/assistant.py:857`) | none | `is_owned_by` when `created_by` empty (`:1052-1055`); list filter `creator == id OR created_by.id == id` (`service/assistant/list_access.py:39`); `service/iac_export/references.py:166`; grant descriptor fallback (`grant_descriptor.py:52`); icon backfill; marketplace (`entity_adapter.py:109`).
- `share_links.created_by`, `revoked_by` (JSONB CreatedByUser `id`) | no unique on them | share-link ownership and audit.

Functional data keyed by user id:
- `codeminions_sessions.user_id` | none | session list and ownership (`repository/codeminions_session_repository.py:562`), quota admission (`service/codeminions/quota/admission.py:102,165`), `repository/caller_snapshot.py:114-121` joins it to `users.id`, warnings (`quota/warning.py:53`).
- `codeminions_compute_usage.user_id` | UQ (project,user_id,month_start,size) | monthly compute quota.
- `codeminions_quota_notices.user_id` | UQ (user_id,scope_kind,scope_key,month) | de-duplicates quota warnings.
- `hosted_application_user_state.principal_id` | **PK** | storage byte limit, stored/reserved bytes, `auth_revoked_before`.
- `hosted_application_view_sessions.principal_id` | UQ (principal_id,id,kind); UQ (principal_id,auth_binding_digest) for auth_context; **non-deferrable** FKs `principal_id -> user_state.principal_id` and self `(principal_id,parent_id,parent_kind)`, both ON DELETE RESTRICT, no ON UPDATE (`src/external/alembic/versions/e3b7c1a95d42_add_hosted_applications.py:255-258`) | short-lived view credentials (`service/hosted_applications/launch.py`).
- `hosted_application_user_interactions.user_id` | PK (app_id,user_id) | last-opened record (`repository/hosted_applications/usage_repository.py:42`).
- `hosted_application_storage_attempts.quota_principal_id` (not named by the ticket) | none unique | quota accounting: `maintenance.py:137,199`, `worker.py:184`, pairs with `user_state.principal_id`.
- `hosted_application_operations.actor_id` (not named) | UQ (actor_id,action,target_id,key_digest) | idempotency replay lookup (`uploads.py:309`), operation audit.
- `repository_project_registrations.created_by` | PK is normalized_remote | written with `user.id` (`service/project/repository_registration_service.py:148`, `rest_api/routers/projects/repositories.py:92`).
- `workflows.updated_by` (not named; JSONB `user_id`) | none | shown in workflow responses (`core/workflow_models/workflow_config.py:553`).
- `workflow_executions.updated_by` (JSONB `user_id`) | none | execution responses.
- `workflows.yaml_config_history[].created_by.user_id` (not named) | JSONB array | version history (`service/workflow/workflow_version_service.py:46-67`).
- `conversations.final_operator_mark.operator.user_id` (not named) | JSONB | operator feedback record (`rest_api/models/conversation.py:158`).
- `background_tasks."user"` JSONB `user_id` (not named) | none | `service/background_tasks_service.py:28`.
- `conversation_decisions.decided_by`, `consumed_by` (not named) | none (uniques are on subject_key) | `decided_by` gets `user.id` (`rest_api/routers/conversation/decisions.py:135`), returned by `service/codeminions/approvals.py:163`.
- `ai_katas.creator_id` (not named) | none | kata author (`service/ai_kata_service.py:120`; `"system"` for imported ones).
- Embedded integration objects in JSON (not named): `settings.user_id` / `settings.created_by` / `mcp_connect_auth_token.{user_id,created_by}` inside `assistants.toolkits|nested_assistants`, `assistant_configurations.toolkits|mcp_servers`, `skills.toolkits`, `workflows.assistants|tools`. Persisted types allow them; whether each save path keeps `user_id` is unverified. MCP resolution passes `mcp_server.settings.user_id` to the lookup (`service/mcp/toolkit_service.py:1646-1647`), and a USER setting whose `user_id` differs is rejected (`service/settings/settings_handler.py:183-199`). `agent_card.user_id` also exists in the type (meaning not traced).

Actor-only / records:
- `project_budget_assignments.assigned_by`, `project_member_budget_assignments.assigned_by`, `user_budget_assignments.assigned_by` (also literal `"system"`)
- `dynamic_config.updated_by` (`service/customer_config_service.py:491`), `codeminions_projects.updated_by` (`rest_api/routers/codeminions_admin_projects.py:75`), `admin_global_default.updated_by_id`, `llm_model_status.updated_by_id` (beside `updated_by_name`), `hosted_application_covers.updated_by` (`service/hosted_applications/covers.py:140`), `toolkit_governance_policy.updated_by` (table without a model; no writer found in `src/`)
- `integration_gateway_audit.user_id` (and `caller_sub`, the IdP subject)
- Audit JSON that holds ids: `activity_events.attributes` (the remap event itself records `old_id`), `hosted_application_operations.audit_details`/`replay_body`

Analytics / ledger (users see these figures):
- `litellm_spend_logs.attr_user_id` and trigger-maintained `litellm_spend_hourly.attr_user_id` (in a unique index): per-person budget spend matches `attr_user_id == user id`, with an alias fallback on `attr_principal` (`repository/spend_logs_repository.py:330,419,437,465`). `end_user`, `attr_principal`, `user_api_key_alias` hold principal strings, not verified as ids.

Access-control system tables (separate `MetaData`, `src/codemie_acs/models.py`, not in `SQLModel.metadata`): `acs_subject.id` (PK), `acs_member.subject_id` (PK), `acs_object.owner_id`, `acs_grant.principal_id`, `acs_assignment.subject_id|grantor_id` (UQ with subject_id), `acs_override.subject_id|grantor_id`, `acs_sync_error.subject_id`, `acs_evidence_gap.subject_id`. Only registry/permission tables are written by code in this repo; no writer of the user-bearing rows was found.

Other: `idp_user_snapshots.id` (model-less, migration `b5c6d7e8f901`) may be a user id; no reader or writer found in `src/`. `users.id` itself. Not user ids: `agent_workspace_files.blob_owner`/`origin_blob_owner` (`workspace-<id>`, `service/agent_workspace_service.py:1515`, or uploader storage key, excluded at svc:89-93), `codeminions_owner_leases.owner_id`, `codeminions_bindings.actor_uid`, `cohort_member.email`.

**Non-database stores keyed by user id (remap touches none)**

- File storage: uploads are written with `owner=user.id` (`rest_api/routers/files.py:289,335`, `service/datasource/file_datasource_service.py:249-254`) and the owner is encoded in stored references. Download Rule A is `owner == user.id` (`service/file_service/download_rules.py:228-230`); no rule for a plain (non-workspace) attachment of one's own conversation was found. Shared-conversation rule compares `file_object.owner == shared.shared_by_user_id` (`:203`), a column the remap rewrites. File-datasource reindex builds kept paths with `owner = index.created_by.id` (`file_datasource_service.py:397-398`), also rewritten. Runtime effect unverified.
- Elasticsearch metrics indices: `attributes.user_id.keyword` / `user_id.keyword` (`service/analytics/query_builder.py:40`, `service/analytics/handlers/*`, `service/leaderboard/collector.py:77`, `service/usage_attribution/constants.py:40`). History stays under the old id.
- `user_id.keyword` in `conversation_folders`, `user_data`, `settings` queries is a Postgres column, not ES.
- CLI analytics database (`src/external/alembic_cli_analytics/versions/`) is keyed by `user_email`; no codemie user id column found (the svc:84-87 comment mentions `cli_analytics.user_id`).
- In-memory caches: auth user cache, token exchange `auth_token:<user_id>:...`, PMBA resolution cache.

**Permissions table** (`rest_api/models/permission.py:63-145`)

- `principal_type` DB enum `principaltype`: labels `APPLICATION`, `USER` (stored as names; raw SQL compares `'USER'`). APPLICATION rows match `principal_id == user.username` (`:131-137`).
- `permission_level` DB enum `action`: `READ`, `WRITE`, `DELETE`, ordered READ < WRITE < DELETE in code (`core/ability.py:32-45`, `levels_covering`); the column is nullable=False, though `named_grant_service.py` `_grant_events` still guards `or Action.READ`.
- `resource_type`: datasource, assistant, hosted_application (enum also carries legacy workflow). `resource_id` UUID, no FK.
- Unique `unique_resource_principal` (resource_type, resource_id, principal_type, principal_id).
- Other per-row data: `grant_source` (NULL/'name'/'link', CHECK ties 'link' to `source_link_id`), `source_link_id` FK share_links (RESTRICT), `can_download`, `created_by`, dates.

### Decisions Already in the Code

- Remap is a PK change on one row, never a merge (svc:173; `user_management.py:255-260`). Alternative: merge two users.
- Raw SQL over explicit (table, column) tuples in the service; FKs discovered from `pg_constraint` (svc:48-51). Models are not consulted.
- FKs into `users` must be DEFERRABLE INITIALLY DEFERRED (`src/external/alembic/versions/c6f1a2b3d4e5_defer_users_fks_for_id_remap.py`); later migrations declare it explicitly (`bbba81be075b:33-49`). Hosted-application FKs on `principal_id` are not deferrable, and `SET CONSTRAINTS` has no effect on them.
- Exclusions are recorded as NOTE comments, not as a data structure (svc:84-93): `cli_analytics.user_id`, `agent_workspace_files.blob_owner`.
- Collision rule for grants already in the code (`upsert_statement`, `named_grant_service.py:147-181`): a conflicting link grant becomes a name grant at the new level; a name grant is raised only when its level does not cover it. A link open never overwrites an existing row (`:184-198`). `can_download` is not touched by either.
- Mapping of ids to tables is by table name without schema (search_path `codemie,public`, `clients/postgres.py:161`), except `codemie.user_enrichment`.
- Data direction: hosted `user_state` keys rows by principal id as PK with RESTRICT children; the remap needs to re-key it, which it was not built for. JSON arrays are rewritten element by element with `jsonb_agg` (svc:311-333).

### Task Statements Checked Against the Code

- "Lists in user_remap_service.py are not complete; FK columns are found at run time" — holds (single-column FKs; svc:52-67).
- `permissions.principal_id`, `hosted_applications.created_by`, `assistants.creator`, `share_links.created_by/revoked_by` not remapped — holds.
- `user_model_overrides.user_id` "the lists do not have" — holds as to lists; **already repointed** by the FK pass (`fk_user_model_overrides_user_id`) and by ON UPDATE CASCADE from `user_projects`.
- Other listed columns (CodeMinions session/usage/notices, hosted state/view sessions/interactions, repository registrations, `workflow_executions.updated_by`) not remapped — holds.
- "Columns that only record who did an action, e.g. assigned_by, updated_by, actor_id" — mixed: `activity_events.actor_id` already handled via FK; `hosted_application_operations.actor_id` also drives idempotency lookup.
- "All changes stay in the one transaction" — holds today (svc:158-160; activity insert uses the same session).
- "A second remap changes nothing, as today" — holds (svc:189-192); it returns before any column update.
- "The new access control system ... moves the rights of the user to the new id" — unverified: no synchronisation job or DB trigger for it in this repo (only `litellm_spend_logs` has triggers); the `acs_*` tables exist.
- AC7 "each column with a user id in the database models" — the models do not cover every such column: `project_spend_tracking`, `toolkit_governance_policy`, `idp_user_snapshots` have no SQLModel class; `codemie_acs` uses its own `MetaData`; ids also sit inside JSON columns whose model type does not reveal them by column name.

### Consumers of Changed Contracts

- `UserRemapService`: router (`user_management_router.py:58,277`) and two test files (Section 4). No other importer.
- `_PLAIN_ID_COLUMNS` and sibling tuples: referenced only inside svc (searched `src/`, `tests/`).
- `USER_REMAPPED` event: taxonomy `service/activity/activity_taxonomy.py:122,196`.
- Response shape `CodeMieUserDetail` is shared by other user-management endpoints.

### Architecture and Layers Affected

Service layer (svc, raw SQL); data layer (Postgres tables above, hosted-application constraints); API layer only as caller. Domains whose data is rewritten: permissions/sharing, hosted applications, assistants, workflows, CodeMinions.

### Integration Points

`clients/postgres.get_session`, `user_repository`, `activity_event_repository`, `user_management_service.get_user_with_relationships`. External stores holding user ids: file storage, Elasticsearch, LiteLLM ledger tables (in Postgres).

### Patterns and Conventions

`text()` statements with bound parameters and `# noqa: S608` for interpolated identifiers; static methods on `UserRemapService`; `ExtendedHTTPException`; caller owns the commit.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/data/database-patterns.md`, `development/security-patterns.md`, `testing/testing-patterns.md`, `quality-gates.md` apply generically. No guide describes the remap. `integration/cli-analytics-storage.md` is cited by svc:86.

### Architectural Decisions
The rationale lives in docstrings: svc module docstring and NOTE blocks, `c6f1a2b3d4e5` docstring, `rest_api/models/user_model_override.py:34-35` (follows a user id remap via deferrable FKs).

### Derived Conventions
New FKs to `users` are declared deferrable so the remap works; new plain user id columns are added to the svc tuples by hand (nothing enforces it).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/user/test_user_remap_service.py` (51 lines): two tests of the audit event label; all update steps are patched out.
- `tests/codemie/rest_api/routers/test_user_management_router_authorization.py:376-480`: admin gate, delegation, request validation.
- `tests/codemie/migrations/test_bbba81be075b_add_user_model_overrides_table.py:67`: FK is deferrable.

### Testing Framework and Patterns
pytest; root unit suite mocks the DB (`pytest.ini:9` sets an unreachable `PG_URL`). Real-Postgres tests in the root tree are gated on `HOSTED_TEST_DATABASE_URL` (e.g. `tests/codemie/migrations/test_17754_consolidated_revisions_pg.py`, which creates a throwaway DB and runs `alembic upgrade`). `tests/codemie_acs/` has its own `pytest-acs.ini` and Postgres (`make test-acs`).
Model-walking precedent: `test_models_match_migrated_schema` in the same PG file compares all of `SQLModel.metadata` to the migrated schema; its imports come from `src/external/alembic/env.py` (an explicit list). No test classifies columns across all models.

### Coverage Gaps
No test of any column update, of the FK discovery, of collisions, of rollback, or of idempotency. No column-completeness test.

---

## 5. Configuration and Environment

### Environment Variables
`PG_URL` / `POSTGRES_*`, `DEFAULT_DB_SCHEMA`; `CLI_ANALYTICS_PG_URL` (separate analytics DB); `HOSTED_TEST_DATABASE_URL` (PG tests).

### Configuration Files
`pytest.ini`, `pytest-acs.ini`, `src/external/alembic/`.

### Feature Flags and Deployment Concerns
No flag gates the remap service. The router docstring of the existing test mentions a feature-flag check, but the route code has only `admin_access_only`. Ticket: the fix must be on `main` before the first deployment starts access-control synchronisation.

---

## 6. Risk Indicators

- Speculative: an in-place UPDATE of `hosted_application_user_state.principal_id` while `hosted_application_view_sessions` rows reference it fails on the non-deferrable RESTRICT FKs (including the composite self-FK).
- Speculative: unique/PK collisions under the new id are possible where no `users` FK guards the table (`permissions`, hosted state/interactions, compute usage, notices, mappings, preferences); any one aborts the whole remap today. The preflight checks `users` only.
- Speculative: `permissions` merge involves more than level: `grant_source`/`source_link_id` CHECK, `can_download`; `principal_id` of APPLICATION rows is a username and must be distinguished by `principal_type`.
- Speculative: `codeminions_compute_usage` rows with the same key would carry seconds that a plain "keep one" drops.
- Speculative: `hosted_application_storage_attempts.quota_principal_id` is not in the ticket list; re-keying `user_state` without it would split quota accounting.
- File storage keyed by old user id is outside the ticket's column scope, yet rewritten columns (`shared_by_user_id`, `index_info.created_by.id`) are used as blob owners (Section 2, non-database stores). Runtime unverified.
- Embedded `settings.user_id` in assistant/workflow JSON can reject a personal integration after remap; persistence of the field unverified.
- Spend ledger `attr_user_id` and ES metrics stay on the old id (personal spend/usage history).
- "Database models" in AC7 omit model-less tables, `codemie_acs` tables and ids inside JSON; column names vary (`created_by`, `creator`, `creator_id`, `principal_id`, `quota_principal_id`, `updated_by_id`, `subject_id`, `id`), and `created_by` sometimes holds non-id values (`"system"`).
- Near-zero test coverage of the remap; meaningful verification of collisions and constraints needs real Postgres, while the root unit suite is mocked.
- The ACS synchronisation the ticket depends on is not in this repo (unverified).

---

## 7. Summary for Complexity Assessment

The change surface is narrow in layers and wide in data: one service (`user_remap_service.py`) plus tests, with no API contract change evident. The data it covers is broad: beyond about 40 columns handled today (lists plus FK discovery), the research found the ticket's four access/ownership columns, about a dozen further functional columns (CodeMinions, hosted applications, workflow JSON, decisions, katas), a similar number of actor-only columns, nested ids in integration JSON, spend-ledger columns, `acs_*` tables, and non-database stores.

Novelty is moderate. The remap today only does blind UPDATEs; it has no collision handling. Unique keys on several missing columns, and a primary key with non-deferrable RESTRICT foreign keys on the hosted-application principal tables, are cases the current mechanism has not dealt with. JSON array rewriting has one precedent (`system_prompt_history`). A completeness test over models has no direct precedent; the closest is the PG metadata-comparison test.

Test coverage is very low (two audit-label tests plus router authorization). Main risk factors: authorization data (grant merge must not change APPLICATION rows or widen/narrow levels wrongly), single-transaction failure on any collision or FK, completeness of the inventory, and verification needing a real Postgres.

---

## 8. External References

`/Users/bohdan_maliar/Projects/codemie-dev/codemie-main/docs/superpowers/tasks/2026-12-23-user-remap-missed-user-id-columns/story.md` — resolved. Acceptance criteria, condensed: (1) every by-name share stays available at the same level; (2) only `permissions` rows of principal type user change; an application row with the same text does not; (3) if the new id already has a share on the asset, no failure, one row stays with the higher level; (4) same hosted applications and assistants owned, older assistants included; (5) `share_links` creator and revoker give the new id; (6) each other user id column is in one of two lists in code: changed, or excluded with a reason; data the user sees or uses is changed; (7) an automated test finds each user id column in the database models and fails when one is in neither list; (8) one transaction, all or nothing; (9) a second remap with the same ids changes nothing. Out of scope: repair of users remapped before the fix. Note: finding is from source review at `f0af1fdcb3`, not reproduced.
