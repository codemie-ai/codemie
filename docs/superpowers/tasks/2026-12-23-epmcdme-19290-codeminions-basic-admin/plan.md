# EPMCDME-19290 CodeMinions Basic Admin Implementation Plan

> **For agentic workers:** Use `superpowers:subagent-driven-development` or `superpowers:executing-plans` task-by-task. Commit per task using the repository's existing convention.

**Goal:** Add role/project-scoped CodeMinions session & snapshot admin APIs, persisted bulk stop/revoke, immediate cross-pod disabled enforcement & post-restart cleanup, Customer Configuration link, and `task`/`configuration`-free responses (`spec.md`).

**Architecture:** Sibling modules under `src/codemie/service/codeminions/sessions/` isolate batched queries, a generic bounded-batch runner, `AdminSessionActions`, and sanitized audit logging. Auth-first multi-role routes split from an isolated flag-first `events`/`approvals` router; `OwnerSupervisor`, `Reconciler`, `Settler`, and `SnapshotEngine` gain dynamic flag gating and `allow_wake_or_replace=False` cleanup.

**Tech Stack:** Python 3.12, FastAPI, SQLModel/SQLAlchemy, Alembic, asyncpg `LISTEN`/`NOTIFY`, pytest.

---

### Task 1: Bulk Tables Migration, Models, Composite Indexes & Repository

Test-first: yes — SQLite test for `CodeMinionsBulkRepository` (create, single-winner `claim_execution`, item updates, 0-indexed paging, `retryable_items`, `prune_expired`) and migration tables + 5 composite indexes.

**Files:**
- Create: `src/external/alembic/versions/b8e4f2a1c9d0_codeminions_admin_bulk_and_indexes.py`
- Modify: `src/codemie/rest_api/models/codeminions.py:340-354`
- Create: `src/codemie/repository/codeminions_bulk_repository.py`
- Test: `tests/codemie/repository/test_codeminions_bulk_repository.py`

- [ ] **Step 1:** Write failing test above; run `cd codemie && poetry run pytest` on the `Test:` file (FAIL).
- [ ] **Step 2:** Add `BulkOperationStatus`, `BulkItemOutcome`, `CodeMinionsBulkOperation`, `CodeMinionsBulkOperationItem` (FK cascade, unique `(operation_id, session_id)`) in `models/codeminions.py:340-354`; add migration (`down_revision = "a7d3c5e19b24"`) for both tables + 5 composite indexes (`sessions(project|user_id|_, created_at DESC, id DESC)`, `snapshots(session_id|_, taken_at DESC, id DESC)`); add `CodeMinionsBulkRepository`.
- [ ] **Step 3:** Re-run Step 1 (PASS).

---

### Task 2: Cross-Pod Flag Invalidation, DB Role Guard & Audit Emitter

Test-first: yes — pin `config.ENV = "dev"` and test single-query DB roles + `get_admin_projects` (4 roles, Hybrid, demotion, `ENV=="local"`), disabled `401`/`404`/`200`, `LISTEN`/`NOTIFY` on `features:codeminions`, and escaped `emit_codeminions_admin_audit`.

**Files:**
- Modify: `src/codemie/service/codeminions/feature.py:1-39`
- Create: `src/codemie/service/codeminions/flag_invalidation.py`
- Modify: `src/codemie/service/customer_config_service.py:480-519`
- Modify: `src/codemie/rest_api/main.py:515-535`
- Modify: `src/codemie/rest_api/security/codeminions_gate.py:1-25`
- Modify: `src/codemie/service/codeminions_chat/turn_sender.py:410-425`
- Modify: `src/codemie/service/codeminions/gateway_caller_kind.py:198-212`
- Create: `src/codemie/rest_api/security/codeminions_admin_access.py`
- Create: `src/codemie/service/codeminions/sessions/admin_audit.py`
- Test: `tests/codemie/rest_api/security/test_codeminions_admin_access.py`
- Test: `tests/codemie/service/codeminions/sessions/test_admin_audit.py`

- [ ] **Step 1:** Write failing tests above; run `cd codemie && poetry run pytest` on the `Test:` files (FAIL).
- [ ] **Step 2:** Add `flag_invalidation.py` (`LISTEN`/`NOTIFY` per `live_wake/listener.py` -> `refresh_overrides()`), wire in `main.py:515-535`, broadcast on `features:codeminions` in `customer_config_service.py:480-519`, update `feature.py` docstring + `codeminions_enabled_fresh()` at gate boundaries (`codeminions_gate.py`, `turn_sender.py`, `gateway_caller_kind.py`, `codeminions_admin_access.py`). Add `codeminions_admin_access.py` (`AdminAccessContext`, `read_scope`/`write_scope`, auth-first deps reading `codeminions_enabled_fresh()` for admin auth, `/access`, and writes) and `admin_audit.py` (`emit_codeminions_admin_audit` with `actor_user_id`, `action`, `target_type`, `target_id`, `project`, `outcome`, escaped `reason`; never `task`/`configuration`).
- [ ] **Step 3:** Re-run Step 1 + `tests/codemie/rest_api/security/test_codeminions_gate.py` (PASS).

---

### Task 3: Dynamic Owner Startup, Disabled Cleanup & Revoked Preemption

Test-first: yes — test disabled-boot pairs/`OwnerSupervisor` init + runtime re-enable, `allow_wake_or_replace=False`, revoked preemption of `stopping`/`suspending` without snapshots, `Settler._forceable_step` skipping revoked rows, `stopped`+open-binding delete, disabled `Reconciler` filtered settle (only `stopping`, stop-requested `suspending`/`resuming`, revoked `resuming`/`starting`; unaffected sessions untouched) + retry after provider outage/restart, and bulk TTL pruning in both enabled and disabled passes.

**Files:**
- Modify: `src/codemie/rest_api/main.py:1615-1645`
- Modify: `src/codemie/service/codeminions/channel/owner.py:240-310`
- Modify: `src/codemie/repository/codeminions_lease_repository.py:1-120`
- Modify: `src/codemie/service/codeminions/sessions/service.py:835-1050`
- Modify: `src/codemie/service/codeminions/sessions/refusals.py:165-192`
- Modify: `src/codemie/service/codeminions/sessions/settle.py:210-310`
- Modify: `src/codemie/service/codeminions/sessions/snapshots.py:765-835`
- Modify: `src/codemie/service/codeminions/sessions/reconcile.py:255-335`
- Modify: `src/codemie/service/codeminions/wiring.py:109-125,255-275`
- Modify: `src/codemie/repository/codeminions_session_repository.py:590-615,800-815`
- Test: `tests/codemie/service/codeminions/sessions/test_disabled_cleanup_and_revoke.py`

- [ ] **Step 1:** Write failing tests above; run `cd codemie && poetry run pytest` on the `Test:` file (FAIL).
- [ ] **Step 2:** Remove boot return at `main.py:1639-1643`; gate `OwnerSupervisor._claim`/`lease_repo.claim` on `feature.codeminions_enabled()` (stopping/revoked bindings only off). Add `allow_wake_or_replace=False` across `_stop_from_work`, `Settler`, `_finish_pre_stop` (`finish_stop_row`, no replace/`resume_actor`). Preempt live `stopping`/`suspending` markers on revoked hard-stop without snapshots, skip `_forceable_step` when revoked, delete `stopped`+open-binding inline (`live_revoked`), add a filtered disabled settle candidate query (`codeminions_session_repository.py:800-815`) + disabled `_settle` (`reconcile.py:330`) settling only `stopping`, stop-requested `suspending`/`resuming`, and revoked `resuming`/`starting` rows while leaving unaffected sessions untouched, wire `bulk_repo` into `reconciler()` (`wiring.py:255-275`, defaulting from `self._repo.engine`), and run bulk TTL prune in both enabled `_after_diff()` and disabled cleanup-only `Reconciler.run_pass()` (filtered `settle`, `_stop_intents`, `_revoked_sessions`, `_stopped`, `_failed`, `_delete_failed`, `_uncertain`, bulk TTL prune).
- [ ] **Step 3:** Re-run Step 1 + `tests/codemie/service/codeminions/sessions/test_reconcile.py` (PASS).

---

### Task 4: Status SQL Predicates, Admin Models & O(1) Batched Queries

Test-first: yes — pin `config.ENV = "dev"` and test 9 `status_sql_predicate` values (`waking`/`recovering` + `revoked`), O(1) SQL query count, all filters (blank `project` ignored, `initiator` substring pre-paging), nullable deleted-ref names, read-scoped `/access` (Hybrid `can_write`), and omitted `task`/`configuration`.

**Files:**
- Modify: `src/codemie/service/codeminions/sessions/user_kinds.py:230-255`
- Create: `src/codemie/rest_api/models/codeminions_admin.py`
- Create: `src/codemie/service/codeminions/sessions/admin_queries.py`
- Test: `tests/codemie/service/codeminions/sessions/test_admin_queries.py`

- [ ] **Step 1:** Write failing tests above; run `cd codemie && poetry run pytest` on the `Test:` file (FAIL).
- [ ] **Step 2:** Colocate `ADMIN_STATUS_VALUES` and `status_sql_predicate` with `status_of` in `user_kinds.py:230-255`. Define spec models in `models/codeminions_admin.py` (`AdminSessionItem` omits `task`, `configuration`, `configuration_version`, `setting_ids`, `public_hosts`, `tool_call_policy`). Add `AdminQueryService` with 0-indexed paging, pre-paging SQL filters, O(1) batched `open_bindings`/`latest_snapshot`/`applications`/`assistants`/`users` loads, `shutdown_confirmed`/`can_stop`/`can_revoke`/`can_delete` (`delete_failed` retryable), and UTC timestamps.
- [ ] **Step 3:** Re-run Step 1 (PASS).

---

### Task 5: Generic Batch Runner, `AdminSessionActions` & Snapshot Delete 503

Test-first: yes — pin `config.ENV = "dev"` and test `BoundedBatchRunner` bounds, single `stop`/`revoke` (live checkpoint preserved; actor-delete retry only on unmarked `stopping` or `stopped`+open binding), bulk `preview`/`execute`/`status`/`retry` (two-phase 100% SQL revoke, demotion/`not_accessible` masking, frozen targets, status promotion), and `SnapshotDeleteFailed`.

**Files:**
- Create: `src/codemie/service/codeminions/sessions/batch_runner.py`
- Create: `src/codemie/service/codeminions/sessions/admin_actions.py`
- Modify: `src/codemie/service/codeminions/sessions/errors.py:1-90`
- Modify: `src/codemie/service/codeminions/sessions/snapshot_admin.py:45-120`
- Modify: `src/codemie/service/codeminions/wiring.py:140-375`
- Test: `tests/codemie/service/codeminions/sessions/test_batch_runner.py`
- Test: `tests/codemie/service/codeminions/sessions/test_admin_actions.py`
- Test: `tests/codemie/service/codeminions/sessions/test_snapshot_admin.py`

- [ ] **Step 1:** Write failing tests above; run `cd codemie && poetry run pytest` on the `Test:` files (FAIL).
- [ ] **Step 2:** Create `batch_runner.py` (process-wide semaphore `<= min(6, PG_POOL_SIZE // 2)`, 5s/target, 25s budget with >=2s headroom) and `admin_actions.py` (`AdminSessionActions`, fixed reason codes, audit hooks, `404` non-owner, `409` duplicate execute, global `scope="all"` `403`, `pending`->`completed` promotion). Add `SnapshotDeleteFailed` in `errors.py`, raise in `snapshot_admin.py` on `DELETE_FAILED`, and wire in `wiring.py`.
- [ ] **Step 3:** Re-run Step 1 (PASS).

---

### Task 6: Isolated Events/Approvals Router, Admin Routers & Config Link

Test-first: yes — pin `config.ENV = "dev"` and test AC-1..AC-11 routes: `/access`, paged Sessions/Snapshots, single & bulk routes, isolated flag-first `events`/`approvals` (`404` unauth off, `403` non-global), unchanged sibling `404` off, distinct snapshot `503` codes, and `GET /v1/config/declarations` CodeMinions `link` + description.

**Files:**
- Modify: `src/codemie/rest_api/routers/codeminions_admin_sessions.py:1-229`
- Modify: `src/codemie/rest_api/routers/codeminions_snapshots.py:1-92`
- Modify: `src/codemie/rest_api/main.py:1835-1848`
- Modify: `src/codemie/service/customer_config_declarations.py:105-130,290-305`
- Modify: `src/codemie/rest_api/models/customer_config.py:35-48`
- Modify: `src/codemie/service/customer_config_service.py:568-595`
- Test: `tests/codemie/rest_api/routers/test_codeminions_admin_sessions.py`
- Test: `tests/codemie/rest_api/routers/test_codeminions_snapshots.py`
- Test: `tests/codemie/rest_api/routers/test_customer_config_router.py`
- Test: `tests/codemie/service/test_customer_config_declarations.py`

- [ ] **Step 1:** Update/expand `Test:` files above; run `cd codemie && poetry run pytest` on them (FAIL).
- [ ] **Step 2:** Split `events_approvals_router` (`[require_codeminions_enabled, authenticate, admin_access_only]`) and `access_router` in `codeminions_admin_sessions.py`; remove `_stop_revoked_inline`; move sessions & snapshots routers to auth-first multi-role guards checking scope strictly before service calls, generic `"Session not found"`/`"Snapshot not found"` `404`, fixed error codes (no raw `str(exc)`), distinct snapshot `503` (`provider_unavailable` vs `delete_failed`), and audit emission. Mount new routers in `main.py:1835-1848` leaving sibling routers untouched. Add `SettingLink`/`SettingLinkResponse` + `CODEMINIONS` `link` (`/settings/administration/codeminions`) & description in `customer_config_declarations.py`, `models/customer_config.py`, and `customer_config_service.py:568-595`.
- [ ] **Step 3:** Re-run Step 1 (PASS).
