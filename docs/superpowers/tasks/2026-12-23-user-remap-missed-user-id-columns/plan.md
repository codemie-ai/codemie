# User Remap Missed User Id Columns Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `UserRemapService` moves every user id that carries access, ownership or user-visible data, and states why it leaves the rest.

**Architecture:** Extend the column tuples in `user_remap_service.py`; add dedicated statements only where a unique key or foreign key needs them. All run on the caller's session; `remap_user` never commits.

**Tech Stack:** Python, SQLModel/SQLAlchemy `text()`, PostgreSQL, pytest with mocks.

**Spec:** `story.md` and `technical-analysis.md` beside this plan.

## Global Constraints

- No new explanatory comments; exclusion reasons are data. No ticket or criterion ids in code or test names.
- Tests mock the database (read `.ai-run/guides/testing/testing-patterns.md`). No new `docs/` pages.
- Fix ruff warnings; `# noqa: S608` for interpolated identifiers, as the file already does.
- Commit per task as `EPMCDME-19808: Description`, blank line at the end of the body, then `Generated with AI`, blank line, `Co-Authored-By: codemie-ai <codemie.ai@gmail.com>`. Do not push.
- Out of scope: repair of users remapped earlier.

## Acceptance criteria

- By-name shares keep their level; only `permissions` rows of principal type user change.
- A share already held by the new id does not fail the remap; one row stays, with the higher level.
- The same hosted applications and assistants (older ones too) stay owned; `share_links` creator and revoker give the new id.
- Each user id column is in a "changed" or an "excluded with reason" list; a test fails on an unlisted column.
- One transaction; a second remap with the same ids changes nothing.

## Assumptions (review at the plan gate)

1. Share merge: the old-id row survives with the higher level, `can_download` of either, and a by-name grant preferred over a link grant. Lost: the new-id row's id, creator, dates. No extra audit event.
2. New id already has hosted quota state: byte counters are added, the old row's `byte_limit` wins. Lost: the other limit. An existing last-opened row of the new id for the same app is dropped. Compute seconds are added; a duplicate quota notice is dropped.
3. No handling for view-session binding or operation idempotency-key collisions: both ids would need the same random digest.
4. Spend ledger `attr_user_id` is changed (users see per-person spend) under the uploader's advisory lock, so a remap can wait for an upload. A later re-delivery of an old row can restore the old id.
5. Integration snapshots inside JSON change only `user_id` (credential lookup checks it); their embedded `created_by.id` keeps the old id.
6. Actor-only columns are excluded; anything showing them keeps the old id.
7. Columns with a database FK are listed too (the run-time FK pass stays): a few zero-row updates.
8. The column test reads `SQLModel.metadata` and `ACS_METADATA`, by column name and Pydantic field types. Model-less tables are listed by hand; a new model-less column or an id in a plain dict JSON column is not detected.
9. No committed PostgreSQL test (mock-only rule, although quality gates ask for one); SQL is checked once on a throwaway database.

**Not covered, outside the transaction:** file blobs and stored file references (the user may lose access to earlier uploads); Elasticsearch metrics history; CLI analytics database (keyed by email); in-memory caches (expire); running sandboxes and in-flight requests, which may still write the old id. Also not covered: ids typed into workflow `yaml_config` text.

## Review Focus

1. Old row is a link grant, new row a by-name grant at the same level: the result must survive link revocation (Task 2).
2. User with no hosted rows: no quota state row appears (Task 3 check).
3. Old id occurring as ordinary text in JSON stays: only the `"user_id": "<id>"` pair changes (Task 1).
4. Id with a quote or non-ASCII character: pattern is JSON-escaped (Task 1).
5. Remap back to a former id with leftover rows: no unique violation (Tasks 2, 3).

---

All tasks use:

**Service:** `src/codemie/service/user/user_remap_service.py` (below `svc`). **Tests:** `tests/codemie/service/user/test_user_remap_service.py`, run with `poetry run pytest <that file> -q`. Add a helper that runs `remap_user` on a `MagicMock` session (lock, preflight, repositories patched as `_remap_event` does) and returns `(whitespace-normalised SQL, params)` per `execute` call.

### Task 1: Plain and JSON id columns

**Files:**
- Modify: `src/codemie/service/user/user_remap_service.py:82-141,260-333`
- Test: `tests/codemie/service/user/test_user_remap_service.py`

Test-first: yes — an `UPDATE` runs for `assistants.creator`, `share_links.created_by`, `share_links.revoked_by`, `hosted_applications.created_by`; for JSON columns, `old_id='a"é'` gives param `old_pair == '"user_id": "a\\"é"'`.

- [ ] Write the tests; run them; expect FAIL.
- [ ] `_PLAIN_ID_COLUMNS`, add:
  - `assistants`: `creator`, `marketplace_decided_by`
  - `codeminions_sessions.user_id`, `ai_katas.creator_id`, `repository_project_registrations.created_by`
  - `conversation_decisions`: `decided_by`, `consumed_by`
  - `hosted_application_storage_attempts.quota_principal_id`, `hosted_application_operations.actor_id`
  - `activity_events.actor_id`, `budgets.owner_user_id`, `user_budget_assignments.user_id`, `user_model_overrides.user_id`
  - `mm_audit_run.triggered_by_id`, `mm_llm_assessment.requested_by_id`, `mm_review_decision.decided_by_id`
  - `codemie.user_enrichment.user_id` (replaces its separate statement at `:260-264`)
- [ ] `_CREATED_BY_JSONB_COLUMNS`, add `hosted_applications.created_by`, `share_links.created_by`, `share_links.revoked_by`.
- [ ] Move the `system_prompt_history` target into `_CREATED_BY_JSONB_ARRAY_COLUMNS` and loop its existing statement.
- [ ] Replace `_USER_ENTITY_JSONB_COLUMNS` and its loop with `_JSONB_USER_ID_COLUMNS`, rewriting the `user_id` key at any depth:
  - `workflows`: `created_by`, `updated_by`, `yaml_config_history`, `assistants`, `tools`
  - `workflow_executions`: `created_by`, `updated_by`
  - `conversations.final_operator_mark`, `background_tasks."user"` (quoted)
  - `assistants`: `toolkits`, `nested_assistants`, `agent_card`
  - `assistant_configurations`: `toolkits`, `mcp_servers`, `agent_card`
  - `skills.toolkits`, `assistant_mcp_servers.options`, `skill_mcp_servers.options`

`old_pair` is `'"user_id": ' + json.dumps(old_id, ensure_ascii=False)`, `new_pair` likewise:

```sql
UPDATE {table} SET {column} = CAST(replace(CAST({column} AS text), :old_pair, :new_pair) AS jsonb)
WHERE strpos(CAST({column} AS text), :old_pair) > 0
```

- [ ] Run tests; expect PASS. Commit.

### Task 2: Merge permission shares

**Files:**
- Modify: `src/codemie/service/user/user_remap_service.py:196-199`
- Test: `tests/codemie/service/user/test_user_remap_service.py`

Test-first: yes — three `permissions` statements run in the order merge, delete, re-key; each restricts every alias to `principal_type = 'USER'`; the merge contains `GREATEST(`, the `can_download` OR and the link-grant `CASE`.

- [ ] Write the test; run it; expect FAIL.
- [ ] Add `_remap_user_grants(session: Session, old_user_id: str, new_user_id: str) -> None`, called from `remap_user`. Merge (`o` old-id row, `n` new-id row, joined on `resource_type`, `resource_id`):

```sql
SET permission_level = GREATEST(o.permission_level, n.permission_level),
    can_download = o.can_download OR n.can_download,
    grant_source = CASE WHEN o.grant_source = 'link' THEN n.grant_source ELSE o.grant_source END,
    source_link_id = CASE WHEN o.grant_source = 'link' THEN n.source_link_id ELSE o.source_link_id END
```

  Then delete the matching `n` rows, then set `principal_id` on the old-id user rows. The `action` enum is declared READ, WRITE, DELETE, so `GREATEST` picks the higher level.
- [ ] Run tests; expect PASS. Commit.

### Task 3: Tables with unique keys, and the spend ledger

**Files:**
- Modify: `src/codemie/service/user/user_remap_service.py:196-199`
- Test: `tests/codemie/service/user/test_user_remap_service.py`

Test-first: yes — order is state upsert, view-session update, state delete; usage upsert adds `seconds` before the old rows are deleted; notices and interactions delete the clashing new-id rows before updating; `pg_advisory_xact_lock(5497854265336876612)` precedes the `litellm_spend_logs` update.

- [ ] Write the tests; run them; expect FAIL.
- [ ] Add `_remap_hosted_user_state`, `_remap_codeminions_quota`, `_remap_hosted_interactions`, `_remap_spend_ledger`, each `(session, old_user_id, new_user_id) -> None`, called from `remap_user`.
  - State (FKs are not deferrable): `INSERT ... SELECT :new_id, <other columns> ... WHERE principal_id = :old_id FOR UPDATE ON CONFLICT (principal_id) DO UPDATE`; then one `UPDATE` of all `hosted_application_view_sessions.principal_id` (a single statement satisfies the self FK); then delete the old state row. On conflict: add `stored_bytes` and `reserved_bytes`, take `EXCLUDED.byte_limit`, `GREATEST` of `auth_revoked_before`, `GREATEST(revision) + 1`.
  - `codeminions_compute_usage`: same insert-select, `ON CONFLICT (project, user_id, month_start, size)` adding `seconds`; delete old rows.
  - `codeminions_quota_notices` clashes on `(scope_kind, scope_key, month)`; `hosted_application_user_interactions` on `app_id`.
  - Ledger: take the lock, update `attr_user_id`; triggers maintain `litellm_spend_hourly`.
- [ ] Run tests; expect PASS.
- [ ] Check Tasks 1-3 SQL once on a throwaway database migrated to head (set up as `tests/codemie/migrations/test_17754_consolidated_revisions_pg.py` does): seed both ids in `permissions`, quota state and usage, an auth context with a child view session, and a toolkit with `settings.user_id`; `remap_user` must commit cleanly with the merged values; a user without hosted rows gets no state row. Drop the database. Commit.

### Task 4: Changed and excluded column lists

**Files:**
- Modify: `src/codemie/service/user/user_remap_service.py:82-93`
- Test: `tests/codemie/service/user/test_user_remap_service.py`

**Interfaces:** Produces `REMAPPED_ID_COLUMNS: tuple[tuple[str, str], ...]` (all column tuples, `_USER_ID_FK_TABLES` included, plus the Task 2 and 3 columns) and `EXCLUDED_ID_COLUMNS: dict[tuple[str, str], str]` (reason).

Test-first: yes — four tests:
- every detected column is in exactly one list;
- every listed column exists in the metadata or in the test's model-less set (`project_spend_tracking.user_id`, `toolkit_governance_policy.updated_by`, `idp_user_snapshots.id`);
- every `REMAPPED_ID_COLUMNS` table and column appears in an executed statement;
- neither a normal nor a second remap calls `session.commit` in `remap_user`; the second (lock returns False, `session.get` finds the new row) executes nothing.

- [ ] Write the tests. Detection: import every `codemie` module whose source contains `table=True`; skip tables mapped by non-`codemie` classes (test fixtures); compare by table name without schema, column without quotes. A column counts when its name matches

```python
r"(^|_)(user_id|principal_id|actor_id|creator_id|owner_id|subject_id|grantor_id|by|by_id|by_user_id|creator|principal|owner|user)$"
```

  or its `PydanticType`/`PydanticListType` model reaches, recursively, `CreatedByUser` or a `user_id`/`principal_id` field. Run; expect FAIL.
- [ ] Define both lists; replace the NOTE comments at `:84-93` with entries. Excluded:
  - Actor records: `assigned_by` on the three budget assignment tables; `updated_by` of `dynamic_config`, `codeminions_projects`, `hosted_application_covers`, `toolkit_governance_policy`; `updated_by_id` of `admin_global_default`, `llm_model_status`; `integration_gateway_audit.user_id`; `activity_events.attributes`; `hosted_application_operations.audit_details`, `replay_body`.
  - Not a user id: `agent_workspace_files.blob_owner`, `origin_blob_owner` (blob location); `codeminions_owner_leases.owner_id` (process); `conversations.active_turn_owner` (counter); `end_user`, `attr_principal` of both ledger tables (principal names).
  - Other: `litellm_spend_hourly.attr_user_id` (trigger-maintained); `idp_user_snapshots.id` (no reader or writer); `acs_subject.id` and each detected `acs_*` column (access control system moves rights itself).
- [ ] A further detected column: classify it by the rule "data the user sees or uses is changed" and report it. Run tests, then `make ruff`; expect PASS. Commit.
