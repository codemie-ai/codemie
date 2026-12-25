# Verification scenarios — EPMCDME-19290

15 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-19290_TC_001 | Access endpoint returns orthogonal role scopes and read-scoped dropdowns | P1 | e2e_api | AC-1 |
| EPMCDME-19290_TC_002 | Isolated events/approvals router and sibling routers enforce disabled-state and global-admin guards | P1 | e2e_api | AC-1 |
| EPMCDME-19290_TC_003 | Zero disclosure on out-of-scope access and omission of task and configuration fields | P1 | e2e_api | AC-1, AC-10 |
| EPMCDME-19290_TC_004 | Paginated Sessions list combines filters and handles nullable missing-reference display fields | P1 | e2e_api | AC-2 |
| EPMCDME-19290_TC_005 | Single Stop ends active work, preserves live checkpoints, skips confirmed stops, and does not wake sleeping sessions | P1 | e2e_api | AC-3, AC-6 |
| EPMCDME-19290_TC_006 | Single Revoke closes approvals, preempts live stop/suspend markers without snapshots, and handles stopped open bindings | P1 | e2e_api | AC-4, AC-6 |
| EPMCDME-19290_TC_007 | Persisted bulk preview, execute, status refresh, and retry enforce frozen targets, two-phase revoke, and ownership | P1 | e2e_api | AC-3, AC-4, AC-6 |
| EPMCDME-19290_TC_008 | scope='all' bulk Stop and Revoke are global-only, ignore filters/selection, and include resumable sessions for Revoke | P1 | e2e_api | AC-5 |
| EPMCDME-19290_TC_009 | Pure Auditor is denied all write and bulk endpoints with 403 and zero side effects | P1 | e2e_api | AC-1 |
| EPMCDME-19290_TC_010 | Paginated Snapshots list filters properly and marks delete_failed retryable | P1 | e2e_api | AC-7 |
| EPMCDME-19290_TC_011 | Snapshot DELETE removes recovery eligibility and returns 409 conflict or distinct 503 failure codes | P1 | e2e_api | AC-7 |
| EPMCDME-19290_TC_012 | Config declarations expose internal link and disabled-state note only on features:codeminions | P1 | e2e_api | AC-8 |
| EPMCDME-19290_TC_013 | Disabled feature flag blocks user work, keeps global admin access, enforces immediate cutoff, and re-enables cleanly | P1 | e2e_api | AC-9, AC-6 |
| EPMCDME-19290_TC_014 | Alembic migration creates bulk tables and five composite descending indexes and persists bulk state | P2 | e2e_db | AC-6 |
| EPMCDME-19290_TC_015 | Admin write and denial boundaries emit sanitized audit records without sensitive payloads | P2 | e2e_api | AC-11 |

### EPMCDME-19290_TC_001 — Access endpoint returns orthogonal role scopes and read-scoped dropdowns

**Preconditions**

- CodeMinions feature flag features:codeminions is enabled
- Test accounts exist for maintainer, global_admin, auditor, project_admin, hybrid_auditor_project_admin, and ordinary_user roles

1. GET /v1/admin/codeminions/access as maintainer and global_admin → 200 with feature_enabled=true, show_nav_entry=true, read_scope='global', write_scope='global', can_read=true, can_write=true, can_bulk_all=true, can_view_unassigned=true, can_manage_unassigned=true, and all active projects with can_write=true
2. GET /v1/admin/codeminions/access as auditor → 200 with read_scope='global', write_scope='none', can_read=true, can_write=false, can_bulk_all=false, can_view_unassigned=true, can_manage_unassigned=false, and projects with can_write=false
3. GET /v1/admin/codeminions/access as project_admin and hybrid_auditor_project_admin → 200 where project_admin sees only administered projects (read_scope='project', write_scope='project', can_view_unassigned=false) and hybrid sees global projects with can_write=true only on administered projects (read_scope='global', write_scope='project')
4. GET /v1/admin/codeminions/access as ordinary_user → 403 Forbidden

- Verification: Assert response status codes and orthogonal scope/capability fields from spec.md API Contract /access section
- Disposition: automate — critical path, executes every release

### EPMCDME-19290_TC_002 — Isolated events/approvals router and sibling routers enforce disabled-state and global-admin guards

**Preconditions**

- A session exists inside a project administered by the project_admin test account
- Test accounts exist for project_admin and auditor

1. With feature enabled, GET /v1/admin/codeminions/sessions/{session_id}/events and /approvals as project_admin and auditor → 403 Forbidden for both roles
2. With feature disabled, send unauthenticated GET requests to /v1/admin/codeminions/sessions/{session_id}/events, /approvals, and sibling projects/public-hosts routes → 404 Not Found on isolated events/approvals and unchanged sibling routers

- Verification: Assert HTTP 403 for non-global roles when enabled and HTTP 404 for unauthenticated requests when disabled (spec.md Authorization & Disabled-State Rules)
- Disposition: automate — critical security boundary for isolated routers

### EPMCDME-19290_TC_003 — Zero disclosure on out-of-scope access and omission of task and configuration fields

**Preconditions**

- Session S1 belongs to project-a with a stored task and configuration
- Session S2 belongs to project-b (outside project_admin scope) and session S3 is unassigned (project is null)

1. GET /v1/admin/codeminions/sessions/S2, /S3, and /nonexistent as project_admin → 404 Not Found with identical generic message 'Session not found' for missing and out-of-scope IDs
2. GET /v1/admin/codeminions/sessions?project=project-b and ?unassigned=true as project_admin → 200 with total=0 and items=[]
3. GET /v1/admin/codeminions/sessions and GET /v1/admin/codeminions/sessions/S1 as global_admin and project_admin → 200 where no response item contains task, configuration, configuration_version, setting_ids, public_hosts, or tool_call_policy

- Verification: Assert generic 404 messages, zero totals for unauthorized filters, and absence of omitted fields (spec.md AC-1 and AC-10)
- Disposition: automate — critical privacy and non-disclosure contract

### EPMCDME-19290_TC_004 — Paginated Sessions list combines filters and handles nullable missing-reference display fields

**Preconditions**

- Sessions exist across multiple projects, unassigned, initiators, assistants, statuses (incl. waking/recovering), and revoked states, including one referencing a soft-deleted assistant or application

1. GET /v1/admin/codeminions/sessions?page=0&per_page=20 as global_admin → 200 with 0-indexed page, per_page, total, total_pages, feature_enabled, items sorted by (created_at DESC, id DESC), UTC ISO-8601 timestamps, and null display fields for missing references
2. GET /v1/admin/codeminions/sessions combining project, unassigned, initiator (email/name substring), codeminion, repeatable status (9 lifecycle values), revoked, started_from, started_to, and session_id → 200 returning only sessions matching all filters; blank/whitespace project parameter is ignored and does not match unassigned rows
3. GET /v1/admin/codeminions/sessions?status=invalid_status as global_admin → 422 Unprocessable Entity with details.code='invalid_status'

- Verification: Assert pagination envelope, sort order, filter intersection semantics, and 422 validation (spec.md API Contract Sessions)
- Disposition: automate — critical path for Sessions search and filtering

### EPMCDME-19290_TC_005 — Single Stop ends active work, preserves live checkpoints, skips confirmed stops, and does not wake sleeping sessions

**Preconditions**

- Sessions exist in active/working, sleeping/suspended, in-flight checkpoint stopping, and stopped+confirmed states within caller write scope

1. POST /v1/admin/codeminions/sessions/{id}/stop for a sleeping session → 200 with action='stop', outcome='completed', shutdown_confirmed=true, without waking the sandbox
2. POST /v1/admin/codeminions/sessions/{id}/stop for a stopping session with a live checkpoint marker → 200 with outcome='pending', reason='stop_in_progress', retryable=true, leaving the checkpoint undisturbed
3. POST /v1/admin/codeminions/sessions/{id}/stop for an already stopped and confirmed session → 200 with outcome='skipped', reason='already_stopped', shutdown_confirmed=true

- Verification: Assert AdminSessionActionResponse outcome, reason, shutdown_confirmed, retryable, and omitted task/configuration fields (spec.md AC-3 and AC-6)
- Disposition: automate — critical single-session Stop lifecycle

### EPMCDME-19290_TC_006 — Single Revoke closes approvals, preempts live stop/suspend markers without snapshots, and handles stopped open bindings

**Preconditions**

- Sessions exist with pending approvals, live stopping/suspending markers, stopped state with open binding, and already revoked+confirmed state

1. POST /v1/admin/codeminions/sessions/{id}/revoke for a session with pending approvals and a live suspending/stopping marker → 200 with session.revoked=true, pending approvals closed, marker cleared without creating a recovery snapshot, and completed only when shutdown_confirmed=true
2. POST /v1/admin/codeminions/sessions/{id}/revoke for a stopped session with an open binding → 200 deleting the bound actor inline and returning shutdown_confirmed=true on success or retryable pending/failed otherwise
3. POST /v1/admin/codeminions/sessions/{id}/revoke for an already revoked and confirmed session → 200 with outcome='skipped', reason='already_revoked'

- Verification: Assert AdminSessionActionResponse fields and confirm no recovery snapshot is created on revoked preemption (spec.md AC-4 and AC-6)
- Disposition: automate — critical single-session Revoke lifecycle

### EPMCDME-19290_TC_007 — Persisted bulk preview, execute, status refresh, and retry enforce frozen targets, two-phase revoke, and ownership

**Preconditions**

- Multiple eligible sessions plus out-of-scope and missing session IDs exist
- Caller has write access (project_admin or global_admin)

1. POST /v1/admin/codeminions/sessions/bulk/preview with scope='selected' containing eligible, out-of-scope, and missing session_ids → 200 returning operation_id, eligible_count, and ineligible_count (counting out-of-scope and missing identically)
2. POST /v1/admin/codeminions/sessions/bulk/preview with scope='filtered' and non-empty excluded_session_ids → 200 excluding the specified IDs from eligible_count; passing excluded_session_ids with scope='selected' or 'all' returns 422
3. POST /v1/admin/codeminions/sessions/bulk/execute with operation_id (then repeat execute once more) → First call returns 200 with counts and results masking out-of-scope/missing as skipped/not_accessible with status=null and revoked=null; duplicate execute returns 409
4. GET /v1/admin/codeminions/sessions/bulk/{operation_id} as another user and as owner; then POST /bulk/{operation_id}/retry as owner → Non-owner receives 404; owner receives refreshed counts promoting confirmed pending rows to completed; retry processes only unfinished retryable items

- Verification: Assert bulk operation envelope, ownership isolation, 409 duplicate execution guard, and outcome transitions (spec.md API Contract Bulk)
- Disposition: automate — critical persisted bulk operation contract

### EPMCDME-19290_TC_008 — scope='all' bulk Stop and Revoke are global-only, ignore filters/selection, and include resumable sessions for Revoke

**Preconditions**

- Sessions exist across multiple projects, unassigned, and stopped-resumable (continue_until > now)
- Test accounts exist for global_admin and project_admin

1. POST /v1/admin/codeminions/sessions/bulk/preview with scope='all' as project_admin → 403 Forbidden
2. POST /v1/admin/codeminions/sessions/bulk/preview with action='revoke', scope='all', and restrictive filters as global_admin → 200 ignoring filters and counting all eligible sessions across all projects, unassigned, and stopped-resumable sessions, returning feature_enabled
3. Execute the previewed operation after role remains global (and verify demoted caller gets 403 on execute) → 200 for global_admin; 403 if caller loses global role before execute

- Verification: Assert role re-check at preview and execute, filter ignoring, and stopped-resumable inclusion (spec.md AC-5)
- Disposition: automate — critical installation-wide bulk guard

### EPMCDME-19290_TC_009 — Pure Auditor is denied all write and bulk endpoints with 403 and zero side effects

**Preconditions**

- CodeMinions is enabled
- An active session and a deletable snapshot exist
- Test account is a pure auditor (is_auditor=true, not admin/maintainer, no administered projects)

1. Send POST stop, POST revoke, DELETE snapshot, POST bulk/preview, POST bulk/execute, GET bulk/{id}, and POST bulk/{id}/retry as auditor → 403 Forbidden on every write and bulk route
2. GET the target session and snapshot afterwards as auditor → 200 with session state, revoked flag, and snapshot state completely unchanged

- Verification: Assert 403 status on every write/bulk route and unchanged resource state on follow-up GET (spec.md AC-1)
- Disposition: automate — critical read-only Auditor enforcement

### EPMCDME-19290_TC_010 — Paginated Snapshots list filters properly and marks delete_failed retryable

**Preconditions**

- Snapshots exist in ready, taking, deleted, and delete_failed states across authorized and unauthorized projects

1. GET /v1/admin/codeminions/snapshots?page=0&per_page=20 combining project, unassigned, initiator, session_id, and repeatable state filters → 200 with 0-indexed pagination envelope, items sorted by (taken_at DESC, id DESC), and zero out-of-scope snapshots
2. Inspect can_delete on ready, delete_failed, taking, and deleted snapshots as writer vs auditor → can_delete=true for writer on ready and delete_failed (when not snapshot_in_progress); false on taking, deleted, and for pure auditor

- Verification: Assert Snapshots pagination, filtering, sort order, and can_delete rules (spec.md AC-7)
- Disposition: automate — critical path for Snapshots admin view

### EPMCDME-19290_TC_011 — Snapshot DELETE removes recovery eligibility and returns 409 conflict or distinct 503 failure codes

**Preconditions**

- Snapshots exist in ready, deleted, taking, and out-of-scope states
- Provider fault conditions can be exercised for pre-fence and post-fence failures

1. DELETE /v1/admin/codeminions/snapshots/{id} for out-of-scope or missing snapshot → 404 Not Found with generic message 'Snapshot not found'
2. DELETE /v1/admin/codeminions/snapshots/{id} for a taking/in-progress snapshot → 409 Conflict with details.code='conflict'
3. DELETE /v1/admin/codeminions/snapshots/{id} for a ready snapshot, then repeat DELETE → 200 with state='deleted' on first and idempotent second call
4. DELETE /v1/admin/codeminions/snapshots/{id} when provider is unavailable pre-fence vs post-fence delete failure → 503 with details.code='provider_unavailable' pre-fence (state unchanged) and 503 with details.code='delete_failed' post-fence (retryable)

- Verification: Assert HTTP 404, 409, idempotent 200, and distinct 503 error codes (spec.md AC-7)
- Disposition: automate — critical snapshot deletion error contract

### EPMCDME-19290_TC_012 — Config declarations expose internal link and disabled-state note only on features:codeminions

**Preconditions**

- Authenticated admin/global user can read GET /v1/config/declarations

1. GET /v1/config/declarations → 200 where the features:codeminions declaration includes link={label:'Manage sessions and snapshots', path:'/settings/administration/codeminions'} and description noting switching off leaves existing sessions running
2. Inspect other declaration entries in the same response → All other declarations have link=null

- Verification: Assert exact link object and null links on other declarations (spec.md AC-8)
- Disposition: automate — critical Customer Configuration link contract

### EPMCDME-19290_TC_013 — Disabled feature flag blocks user work, keeps global admin access, enforces immediate cutoff, and re-enables cleanly

**Preconditions**

- Active and revoked sessions exist
- Global admin can toggle features:codeminions via Customer Configuration

1. Disable features:codeminions and immediately call unauthenticated admin access, project_admin/auditor admin access, and user start/wake/continue → 401 unauthenticated on auth-first admin routes, 404 for project_admin and auditor, and user start/wake/continue blocked immediately without waiting 60s
2. GET /v1/admin/codeminions/access and /sessions as global_admin while disabled → 200 with feature_enabled=false and show_nav_entry=false; existing non-revoked sessions remain neither stopped nor revoked automatically
3. Re-enable features:codeminions → Normal role-based access and new starts resume without pod restart, and previously revoked sessions stay revoked

- Verification: Assert immediate disabled-mode responses, show_nav_entry=false, non-destructive flag toggle, and clean re-enable (spec.md AC-9)
- Disposition: automate — critical incident-response disabled-mode contract

### EPMCDME-19290_TC_014 — Alembic migration creates bulk tables and five composite descending indexes and persists bulk state

**Preconditions**

- Isolated local PostgreSQL database is running and accessible

1. Apply Alembic upgrade to head (including revision b8e4f2a1c9d0) → Migration succeeds cleanly
2. Execute a bulk preview/execute through the admin API and inspect tables and indexes via read-only SQL → codeminions_bulk_operations and codeminions_bulk_operation_items exist with persisted operation/item rows, and all 5 composite DESC indexes exist on codeminions_sessions and codeminions_session_snapshots

- Verification: Forward-only migration followed by API action and read-only SQL inspection of schema, indexes, and persisted rows (spec.md Schema & Migration)
- Disposition: automate — verifies migration and persistence schema end to end

### EPMCDME-19290_TC_015 — Admin write and denial boundaries emit sanitized audit records without sensitive payloads

**Preconditions**

- Backend application log output is captured
- A session with a stored task and configuration exists

1. Perform a single stop with a newline-containing reason and trigger an out-of-scope GET denial → Responses complete with expected status codes
2. Inspect emitted audit log lines for emit_codeminions_admin_audit records → Records include actor_user_id, action, target_type, target_id, project, outcome, and newline-escaped reason, and contain no task, prompt, credentials, or configuration values

- Verification: Inspect structured audit log records emitted during write and denial API calls (spec.md AC-11)
- Disposition: automate — verifies sanitized audit logging boundary

