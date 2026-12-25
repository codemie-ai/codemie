# Technical Research

**Task**: codeminions admin sessions snapshots
**Generated**: 2026-12-23
**Research path**: filesystem

---

## 1. Original Context

# EPMCDME-19290 — CodeMinions Basic Admin (codemie backend)

## Context
- CodeMinions already supports listing sessions, stopping or revoking one session and inspecting or deleting individual snapshots. Operators lack a common administration screen and bulk actions.
- The current administrative role check covers Maintainers and Global Admins. It lacks project scoping and a read-only Auditor view.
- Disabling CodeMinions can leave sandboxes running while blocking administration and shutdown retries (roadmap log N85).
- Customer Configuration already provides the global switch. Its cards currently support plain descriptions without a navigation link.

## Story
As a global or project administrator, I want to find and manage CodeMinions sessions and snapshots within my authority so that I can release resources, prevent unwanted work from resuming and verify what actually stopped.

## Background
A project administrator needs to manage work across the projects they administer. During a pilot incident, a Maintainer or Global Admin must also be able to disable new work, reach existing sessions and revoke them across the installation. Disabling the feature and ending existing work are separate, explicit actions.

## Acceptance Criteria
- AC1: Given CodeMinions is enabled, when a Maintainer, Global Admin, Project Admin or Auditor opens Settings -> Administration -> CodeMinions, then Sessions opens by default and Snapshots is the only other tab. Maintainers and Global Admins have identical full access across all projects, including unassigned sessions. Auditors have read-only access across the same scope. Project administrators see only projects they administer.
- AC2: Given an ordinary user, an Auditor attempting a write or a project administrator outside the target scope, when they try to discover or change protected data through filters, counts, links, direct requests or mixed selections, then unauthorized data is neither disclosed nor changed. Permissions are checked again at execution. Only Maintainers and Global Admins can modify unassigned sessions or their snapshots. Project administration alone grants no access to session configuration, events or approvals, even within an administered project. Owners retain their independent access.
- AC3: Given authorized sessions, when an authorized viewer opens Sessions, then each row shows session ID, project name, CodeMinion name, initiator, status, start and update times and latest snapshot status. The viewer can combine project, initiator, CodeMinion, status, start date range and session ID filters, clear them and page through results.
- AC4: Given a session, when the viewer chooses View snapshots, then Snapshots opens filtered by that session ID. Selecting the session ID returns to its row in Sessions. Opening a filtered URL restores its tab and filters within the viewer's current permissions.
- AC5: Given sessions across pages, when an authorized operator selects individual rows, a page or all matching sessions, then the selection count and scope are explicit. Changing filters clears stale selections. Stop selected and Revoke selected apply only to confirmed eligible sessions across the selected pages.
- AC6: Given one or more eligible sessions, when an administrator confirms Stop, then active work including background work ends, compute is released and the owner may continue from a retained recovery snapshot while eligible. Stop does not wake a sleeping session or promise recovery without a usable snapshot.
- AC7: Given running, starting, sleeping or stopped sessions, when an administrator confirms Revoke, then the affected sessions permanently lose continuation rights, pending approvals close, running work including background processes terminates and no new recovery snapshot is created. Late events cannot restart revoked work. Revocation alone does not block a new session.
- AC8: Given a Maintainer or Global Admin with any filters or selection, when they choose Stop all sessions or Revoke all sessions, then confirmation explicitly covers all projects and pages regardless of filters, shows the eligible count and warns that new sessions can still start if enabled. Revoke all includes previously stopped resumable sessions. Project administrators can select all matching within their scope but cannot invoke installation-wide actions.
- AC9: Given any Stop or Revoke action, when confirmation opens, then it identifies the target or count and scope and explains irreversibility for Revoke. Cancel changes nothing. Sessions newly matching after confirmation are excluded.
- AC10: Given a partial failure or delayed shutdown, when the administrator checks the outcome, then completed, pending, skipped and failed targets are distinguishable. A revocation marker alone does not count as confirmed shutdown. Unfinished actions can be retried without repeating successful work, including after the feature is disabled by a Maintainer or Global Admin.
- AC11: Given authorized snapshots, when an authorized viewer opens Snapshots, then they can filter by project, initiator, session ID and state and see snapshot ID, session ID, project, CodeMinion, initiator, creation time, reason and state on paginated results.
- AC12: Given an individual snapshot, when an authorized operator chooses Delete, then confirmation identifies the snapshot and warns that deletion is irreversible and can prevent continuation. Cancel preserves it. A successful deletion removes its recovery option. A conflicting operation or failure is reported without showing false success.
- AC13: Given a Maintainer or Global Admin, when they open Customer Configuration, then the CodeMinions card always offers Manage sessions and snapshots and explains that switching off leaves existing work running. The link opens Sessions even with the feature off. Other configuration cards without links remain unchanged.
- AC14: Given the global flag is off, when users try to start, wake or continue CodeMinions work, then those requests are blocked. Switching off alone neither stops nor revokes existing sessions. The CodeMinions navigation entry is hidden for everyone regardless of session count.
- AC15: Given the flag is off, when a Maintainer or Global Admin follows the configuration link or a direct URL, then both tabs and their actions remain available with a disabled-state notice, including after a service restart. Project Admins and Auditors lose access even through saved URLs, previously open pages and direct requests. Re-enabling restores normal role-based access without reversing revocations.
- AC16: Given a session with a saved task, when any authorized user lists sessions, requests session details, or stops or revokes sessions individually or in bulk, then every response omits the `task` field entirely and never echoes the initial prompt in results or errors. The original task remains available internally for execution, recovery and chat history.
- AC17: Given CodeMinions is enabled, when an Auditor uses Sessions or Snapshots, then they can browse, filter and follow links across all projects, including unassigned sessions. They see operational metadata only. Stop, Revoke, retry, snapshot deletion, bulk actions and configuration changes are unavailable. Direct write requests are denied without side effects.

## Out of Scope
- NG1: Dedicated kill switch, persistent user blocks, automatic shutdown on a flag change and visibility based on running session count.
- NG2: Changes to Projects management or a project shortcut.
- NG3: Global defaults, quota and member overrides, sandbox sizing and idle settings.
- NG4: Session transcripts, event and approval inspection, acting on behalf of owners, custom reason notifications, diagnostics, dashboards and the Action audit feature.
- NG5: Bulk snapshot deletion, manual snapshot creation or restoration and retention policy changes.

## Decisions
- D1: Administrative API and Settings -> Administration -> CodeMinions with Sessions and Snapshots as drawn.
- D2: Maintainers and Global Admins can perform all actions, including Stop all and Revoke all. Project Admins can stop and revoke individually or in bulk and delete individual snapshots within their projects. Auditors have read-only access.
- D3: Disable the existing global flag to prevent starts and resumes, then explicitly revoke all sessions. Keep direct administration available to Maintainers and Global Admins only while disabled.
- D4: Support an optional internal link in configuration declarations and display it on the CodeMinions card for Maintainers and Global Admins.
- D5: Freeze confirmed targets, recheck access and distinguish pending cleanup from completion.
- D6: Omit `task` from administrative session responses for all roles. Retain the stored value internally.

## Constraints
- Preserve actor, action, target and outcome at administrative operation boundaries (structured logs/hooks) for later Action audit integration. Keep session contents and credentials out of list/detail/bulk responses.
- Keep `codeminions_projects.py`, `codeminions_admin_projects.py`, and `codeminions_public_hosts.py` disabled-state contracts unchanged.
- Do NOT grant Project Admins or Auditors access to session configuration, events, or approvals endpoints (`/{session_id}/events`, `/{session_id}/approvals`).
- Deployment: `codemie` and `codemie-ui` are released together; change contracts directly without backward-compatibility shims or rollout-order fallbacks.
- Inspect existing routers (`codeminions_admin_sessions.py`, `codeminions_snapshots.py`, `codeminions_gate.py`, `codeminions_projects.py`, `codeminions_admin_projects.py`, `codeminions_public_hosts.py`), services (`codeminions/sessions/service.py`, `reconcile.py`, `snapshot_admin.py`, `codeminions/wiring.py`, `codeminions/feature.py`), DB/persistence layer for sessions & snapshots (SQLAlchemy/Mongo/Postgres — check exact store & models), security (`rest_api/security/authentication.py`, `security/user.py`, Auditor/Project Admin/Maintainer/Global Admin role representations), `rest_api/main.py` wiring, `customer_config_declarations.py` & `rest_api/models/customer_config.py`, and existing unit/API tests.

---

## 2. Codebase Findings

### Existing Implementations

- **Purpose: List, inspect, stop, and revoke CodeMinions sessions as an administrator**
  - `src/codemie/rest_api/routers/codeminions_admin_sessions.py:63-229` — FastAPI router mounted at `/v1/admin/codeminions/sessions` (`rest_api/main.py:1839`). Exposes `GET ""`, `GET "/{session_id}"`, `POST "/{session_id}/stop"`, `POST "/{session_id}/revoke"`, `GET "/{session_id}/events"`, `GET "/{session_id}/approvals"`. Router-level dependencies run in order: `require_codeminions_enabled` (404), `authenticate` (401), `admin_access_only` (403). Returns raw `list[SessionView]` / `SessionView` (no pagination, no filtering, includes `task` and `configuration`). No bulk endpoints.
  - `src/codemie/service/codeminions/sessions/service.py:195-253` — `SessionView` read model includes `task`, `configuration`, `setting_ids`, `tool_call_policy`, raw `state`, `revoked`, `revoked_at`, `project` (technical name only), `user_id` (no display name/email), `latest_snapshot_reason`, `latest_snapshot_state`, `actor_name`. Does NOT include `assistant_id` or CodeMinion name, project display name, or initiator name/email. Uses `revoked_shape(session)` (`user_kinds.py:199`) only to override `stop_reason`.
  - `src/codemie/service/codeminions/sessions/service.py:314-330` — `CodeMinionsSessionService.get(id)` and `list(user_id, conversation_id, assistant_id, owned_only)`. No project filter, status filter, date range filter, session ID filter, pagination, or total count.
  - `src/codemie/service/codeminions/sessions/service.py:837-949` — `revoke(session_id)` marks `revoked=True` via guarded `UPDATE ... WHERE revoked = false` (does not bump `version`), closes pending approvals via `ApprovalService.close_pending(..., "revoked")`, and returns the view. It does NOT stop the actor. The router (`codeminions_admin_sessions.py:173-204`) calls `_stop_revoked_inline()` with `REVOKE_STOP_TIMEOUT_S = 5`, swallowing `TimeoutError` and any `Exception` and returning HTTP 200.
  - `src/codemie/service/codeminions/sessions/service.py:851-1048` — `stop(session_id, stop_reason="admin", after_step=False)` dispatches: `revoked` -> `_hard_stop` (no snapshot, direct unrecorded `session.stop`, delete actor, `-> stopped`); `starting` -> `_hard_stop`; `work` -> `_stop_from_work` (interrupt + checkpoint snapshot, `work -> stopping`, host reply drives durable suspend -> tag -> resume -> `session.stop` -> delete -> `stopped`); `suspended` -> `_stop_suspended` (rewrites latest suspend row reason to `stop`, deletes actor without waking, `-> stopped`). `delete_actor` failure leaves session in `stopping` for `Settler._settle_stopping` (`settle.py:354-367`).
  - `src/codemie/service/codeminions/sessions/states.py:25-34` — `ALLOWED` state transitions: `stopped` and `failed` can only transition to `resuming`, blocked when `revoked=True` (`codeminions_session_repository.py:113-116`).
  - `src/codemie/service/codeminions/sessions/refusals.py:165-192` — `refusal()` returns `SessionRevoked` for `message`/`continue` on revoked sessions, `AlreadyStopping` for `stopping`, `Busy` for live step or `suspending`/`resuming`, `Stopped`/`Failed` for ended sessions.
  - `src/codemie/repository/codeminions_session_repository.py:554-792` — PostgreSQL/SQLModel repository over `codeminions_sessions`, `codeminions_bindings`, `codeminions_session_snapshots` (`src/codemie/rest_api/models/codeminions.py:194-354`). `list()` orders by `(created_at desc, id desc)`. `live_revoked()` (`:591-600`) returns revoked sessions not in `stopped`/`failed`. `task` lives on `codeminions_sessions.task`.

- **Purpose: List, inspect, and delete individual snapshots as an administrator**
  - `src/codemie/rest_api/routers/codeminions_snapshots.py:41-92` — Router at `/v1/admin/codeminions/snapshots` (`main.py:1840`). Same dependency order: `require_codeminions_enabled` -> `authenticate` -> `admin_access_only`. Exposes `GET ""` (`session_id`, `state` filters only; unpaginated `list[SnapshotView]`), `GET "/{snapshot_id}"`, `DELETE "/{snapshot_id}"`.
  - `src/codemie/service/codeminions/sessions/snapshot_admin.py:47-120` — `SnapshotView` exposes `id`, `session_id`, `tag_name`, `uid`, `template_name`, `reason`, `state`, `taken_at`. Omits project, CodeMinion name, and initiator. `delete()` checks `require_available(runtime)` (503), returns deleted row idempotently, rejects `TAKING` or marker-referenced row with 409, and calls `delete_stop_tag()` (`stop_tags.py:40-84`), which clears `continue_until` via version-guarded update before `SnapshotEngine.delete_tag`.
  - `src/codemie/repository/codeminions_session_repository.py:739-750` — `list_snapshots(session_id, state)` orders by `(taken_at desc, id desc)` with no join to sessions, no project/initiator filter, and no pagination.

- **Purpose: Enforce role-based and project-scoped access for admin, maintainer, project admin, and auditor**
  - `src/codemie/rest_api/security/user.py:106-190` — `User` model carries `is_admin`, `is_maintainer`, `is_auditor`, `admin_project_names: list[str]`, `project_names: list[str]`. `resolve_is_admin()` (`:130-142`) forces `is_admin=True` when `config.ENV == "local"` or `is_maintainer` is True. `is_applications_admin` (`:163-164`) returns `len(admin_project_names) > 0 or is_admin_or_maintainer`. `is_application_admin(app_name)` (`:166-167`) checks `app_name in self.admin_project_names`.
  - `src/codemie/rest_api/security/permissions.py:20-43` — Shared helpers `is_admin_or_maintainer(user)` and `is_admin_maintainer_or_auditor(user)`.
  - `src/codemie/rest_api/security/authentication.py:210-369` — Route guards: `admin_access_only` (admin or maintainer), `admin_or_maintainer_or_auditor_access` (read-only admin/maintainer/auditor), `require_customer_config_write` (delegates to admin/maintainer), `project_admin_or_admin_user_detail_access` (reference pattern combining global admin, auditor read-only, and `user_project_repository` project-admin check).
  - `src/codemie/repository/user_project_repository.py:255-320` — DB-backed project-admin checks (`get_admin_projects`, `is_admin`). `user_projects` table (`src/codemie/rest_api/models/user_management.py:75-95`) stores `(user_id, project_name, is_project_admin)`.
  - `src/codemie/rest_api/routers/user_management_router.py:173-200`, `project_budget_router.py:276,689`, `project_settings.py:314` — Existing project-admin scoping patterns across sibling admin routers.

- **Purpose: Gate CodeMinions when globally disabled and retry cleanup/shutdown**
  - `src/codemie/service/codeminions/feature.py:15-39` — Single flag reader `codeminions_enabled()` wrapping `customer_config.is_feature_enabled("codeminions")`.
  - `src/codemie/rest_api/security/codeminions_gate.py:23-25` — `require_codeminions_enabled()` raises 404 when `not feature.codeminions_enabled()`.
  - `src/codemie/service/codeminions/sessions/reconcile.py:267-315` — `Reconciler.run_pass()` returns immediately when `not feature.codeminions_enabled()`. Steps include `settle`, `busy_checkpoints`, `diff`, `revoked` (`_revoked_sessions` via `RevokedStops`), `stopped` (delete leftover actors of stopped sessions), `stop_intents`, `retention`, `pending`, `delete_failed`, `uncertain`.
  - `src/codemie/service/codeminions/wiring.py:368-385` — `reconcile_forever(runtime)` keeps running on the leader lock even when disabled, calling `reconciler(runtime).run_pass()`.
  - `src/codemie/rest_api/main.py:1615-1643` — `_start_codeminions()` always instantiates `CodeMinionsRuntime(config)` and starts `reconcile_forever(runtime)`, but skips `_start_codeminions_pairs` and `_start_codeminions_owner` when `not feature.codeminions_enabled()`.
  - `src/codemie/service/codeminions_chat/turn_sender.py:416,517` — `send()` raises 404 and `stop()` returns early when `not feature.codeminions_enabled()`.
  - `src/codemie/service/codeminions/gateway_caller_kind.py:204` — Denies sandbox gateway calls with `INVALID_CALLER` when `not feature.codeminions_enabled()`.
  - `src/codemie/service/codeminions_chat/feed_minion_source.py:251,259,279` — Returns empty/None when flag is off.

- **Purpose: Expose the CodeMinions switch and card metadata in Customer Configuration**
  - `src/codemie/service/customer_config_declarations.py:105-130,291-355` — `SettingDeclaration` defines `component_id`, `label`, `description`, `fields` (no link field today). `CODEMINIONS` (`component_id="features:codeminions"`) declares `enabled`, `publicHostGroups`, and quota fields.
  - `src/codemie/rest_api/models/customer_config.py:38-45` — `SettingDeclarationResponse` exposes `component_id`, `label`, `description`, `overridden`, `value`, `fields` (no link field today).
  - `src/codemie/rest_api/routers/customer_config.py:74-82` — `GET /v1/config/declarations` gated by `authenticate` and `require_customer_config_write` (Maintainer/Global Admin only).
  - `src/codemie/service/customer_config_service.py:568-595` — `list_settings()` builds dicts from `DECLARATIONS`. `save_setting()`/`reset_setting()` write to `DynamicConfigService`, refresh `override_cache`, and record `ActivityEvent` (`domain=CUSTOMER_CONFIG`).
  - `src/codemie/configs/component_resolution.py:20-126` & `src/codemie/configs/customer_config.py:591-614` — `OverrideCache` populates the module-level snapshot at startup (`main.py:514`) and periodically (`main.py:526`). `customer_config.is_feature_enabled("codeminions")` resolves overrides over YAML dynamically (not frozen at import).

- **Purpose: Preserve actor, action, target, and outcome for future Action audit integration**
  - `src/codemie/rest_api/routers/codeminions_admin_sessions.py:167,183` — Logs `logger.info` with session id, admin user id, and optional `reason` for `stop` and `revoke`. `codeminions_snapshots.py` logs nothing on delete.
  - `src/codemie/service/activity/activity_models.py:61-118` — Existing append-only `activity_events` table and `ActivityEventCreate` model (used by `customer_config_service.py:548`).

- **Other touched code**
  - `src/codemie/rest_api/models/assistant.py:1313` (`assistants` table, `id`, `name`) — source of CodeMinion name (`CodeMinionsSession.assistant_id` references it without an FK).
  - `src/codemie/core/models.py:416-428` (`applications` table, `name`, `display_name`) — source of project display name (`CodeMinionsSession.project` stores technical `name` without an FK; `projects.py:43` uses `get_active_by_name`).
  - `src/codemie/rest_api/models/user_management.py:42-62` (`users` table, `id`, `username`, `email`, `name`) — source of initiator display identity (`CodeMinionsSession.user_id` stores `users.id` without an FK).

### Decisions Already in the Code

- **Flag-before-auth dependency order** — `codeminions_admin_sessions.py:66-70`, `codeminions_snapshots.py:44-48`, `codeminions_admin_projects.py:36-40`, `codeminions_projects.py:32`, `codeminions_public_hosts.py:30`: router-level `require_codeminions_enabled` runs before `authenticate` so unauthenticated calls with flag off get 404. Alternative: auth-first or per-route gate. Recorded reason: router docstrings state it prevents leaking endpoint existence when off.
- **No `task`/secret exposure in logs** — `service.py:21-22`, `main.py:2094`: logs carry IDs, states, error types only. `SessionView` (`service.py:199`) currently exposes `task` in API responses.
- **Revoke is flag-only; stop is best-effort inline + reconciler retry** — `service.py:837-847`, `codeminions_admin_sessions.py:184-204`, `wiring.py:109-123`: `revoke()` never bumps `version` and does not delete compute; inline stop is capped at `REVOKE_STOP_TIMEOUT_S = 5` and errors are swallowed because `Reconciler._revoked_sessions` retries. Alternative: synchronous/blocking revoke-and-stop. Recorded reason: "the revoke is already durable, so the route must not fail here."
- **Data stored without joins/FKs** — `codeminions_sessions` stores `user_id`, `project` (technical name), `assistant_id` with no FK to `users`, `applications`, or `assistants`; `codeminions_session_snapshots` has no `project` or `user_id` column. Admin display/filtering by project display name, CodeMinion name, or initiator requires joining or batched lookups against those tables. `codeminions_sessions` has indexes only on `user_id`, `state`, `assistant_id`, `conversation_id` (no index on `project`, `created_at`, `updated_at`).
- **Dynamic override resolution** — `customer_config_declarations.py:291` places `features:codeminions` in `DECLARATIONS`; `main.py:514-527` refreshes `OverrideCache` on startup and every `CUSTOMER_CONFIG_CACHE_TTL_SECONDS`. Alternative: static YAML/env only.
- **Single shared `CodeMinionsWiring` per process** — `wiring.py:145-160,320-327`: routers, reconciler, and owner share one `OutboxHostChannel`, `SnapshotEngine`, and `CodeMinionsSessionRepository`.
- **Convention for `ENV=local`** — `user.py:130-142` sets `is_admin=True` for every `User` when `config.ENV == "local"`; tests must `monkeypatch.setattr(config, "ENV", "dev")` (`.ai-run/guides/testing/testing-patterns.md:36-46`).
- **Convention for UTC timestamps** — `service.py:256-260`, `codeminions_admin_projects.py:54-58`: DB columns are naive UTC (except `revoked_at`, `stop_requested_at`, `usage_cursor` which are timezone-aware on PG); responses normalize to UTC-aware ISO strings.

### Task Statements Checked Against the Code

- "CodeMinions already supports listing sessions, stopping or revoking one session and inspecting or deleting individual snapshots." — **holds** (`codeminions_admin_sessions.py:140-189`, `codeminions_snapshots.py:72-92`).
- "The current administrative role check covers Maintainers and Global Admins. It lacks project scoping and a read-only Auditor view." — **holds** (`codeminions_admin_sessions.py:69`, `codeminions_snapshots.py:47`, `authentication.py:210-220`; `admin_access_only` checks `user.is_admin_or_maintainer` only).
- "Disabling CodeMinions can leave sandboxes running while blocking administration and shutdown retries (roadmap log N85)." — **holds** (`require_codeminions_enabled` returns 404 on admin routers; `reconcile.py:268` returns early when flag is off; `main.py:1639` skips owner startup when flag is off; `feature.py:24-25` explicitly documents sandboxes keep running).
- "Customer Configuration already provides the global switch. Its cards currently support plain descriptions without a navigation link." — **holds** (`customer_config_declarations.py:105-112,291-300`, `rest_api/models/customer_config.py:38-45`).
- `feature.py:19-20` claim (internal doc) "The flag comes from customer config loaded once at import. It is not runtime config, so 'off' takes effect at process start" — **contradicted** by `customer_config_declarations.py:291`, `customer_config.py:591-614`, `component_resolution.py:92-109`, `main.py:514-527` (`features:codeminions` is dynamically overridden via `DynamicConfigService` and refreshed every `CUSTOMER_CONFIG_CACHE_TTL_SECONDS`; only `main.py:1639` owner startup check is start-time only).
- "AC14: Given the global flag is off, when users try to start, wake or continue CodeMinions work, then those requests are blocked." — **holds** for chat `send()` (`turn_sender.py:416` -> 404) and gateway calls (`gateway_caller_kind.py:204` -> Deny); `codeminions_admin_sessions` has no start/wake/continue routes (removed per test docstring C135).
- "AC16: Omit `task` from administrative session responses... The original task remains available internally for execution, recovery and chat history." — **holds** for internal reads (`service.py:409`, `replace.py:347`, `snapshots.py:629`, `codeminion_turn_materializer.py:611`, `history_pairs.py:291`). Currently `SessionView` (`service.py:199,234`) returns `task` on admin endpoints, and `test_codeminions_admin_sessions.py:233` asserts it.
- "D4: Support an optional internal link in configuration declarations" — **keeps `SettingDeclarationResponse` / `list_settings()` in place** (consumers: `rest_api/routers/customer_config.py:76`, `tests/codemie/rest_api/routers/test_customer_config_router.py:289`).
- "Constraint: Keep `codeminions_projects.py`, `codeminions_admin_projects.py`, and `codeminions_public_hosts.py` disabled-state contracts unchanged." — **keeps `require_codeminions_enabled` dependency in place** for those three routers.
- "Constraint: Do NOT grant Project Admins or Auditors access to session configuration, events, or approvals endpoints (`/{session_id}/events`, `/{session_id}/approvals`)." — **keeps `admin_access_only` (or equivalent global-admin-only guard) on those routes**.

### Consumers of Changed Contracts

- **`SessionView`** (`src/codemie/service/codeminions/sessions/service.py:195`):
  - `src/codemie/rest_api/routers/codeminions_admin_sessions.py:56,141,149,162,178` — returned directly from GET list, GET detail, POST stop, POST revoke.
  - `src/codemie/service/codeminions/sessions/messages.py:63,128,154,186,204` — internal return type annotation (no router exposes `SessionMessages` write methods anymore; only `events()`).
  - `tests/codemie/rest_api/routers/test_codeminions_admin_sessions.py:233` — asserts `got["task"] == "fix the build"` and `list` returns a bare JSON array.
  - `src/codemie/service/codeminions_chat/user_sessions.py` — does NOT use `SessionView` (defines its own user `Session` model).
- **`SnapshotView`** (`src/codemie/service/codeminions/sessions/snapshot_admin.py:47`):
  - `src/codemie/rest_api/routers/codeminions_snapshots.py:39,75,80,88` — returned directly from GET list, GET detail, DELETE.
  - `tests/codemie/rest_api/routers/test_codeminions_snapshots.py:148-157` — asserts bare JSON array and `tag_name`.
- **`require_codeminions_enabled`** (`src/codemie/rest_api/security/codeminions_gate.py:23`):
  - `codeminions_admin_sessions.py:67`, `codeminions_snapshots.py:45`, `codeminions_admin_projects.py:37`, `codeminions_projects.py:32`, `codeminions_public_hosts.py:30`.
  - `tests/codemie/rest_api/security/test_codeminions_gate.py:25-35`.
  - `tests/codemie/rest_api/routers/test_codeminions_admin_sessions.py:155-177` and `test_codeminions_snapshots.py:86-103` — assert 404 when flag off (even with admin credentials) and 403 for non-admin.
- **`SettingDeclaration` / `SettingDeclarationResponse` / `list_settings()`**:
  - `src/codemie/rest_api/routers/customer_config.py:26,76`
  - `src/codemie/service/customer_config_service.py:568-595`
  - `tests/codemie/rest_api/routers/test_customer_config_router.py:289-325`
  - `tests/codemie/service/test_customer_config_declarations.py`
  - `tests/codemie/service/test_customer_config_service.py`
- **`feature.codeminions_enabled()`**:
  - Called in 13 modules (listed above under `Existing Implementations`); note `reconcile.py:268` and `main.py:1639` determine background retry and owner polling when the flag is off.

### Architecture and Layers Affected

- **REST API / Routers**: `codeminions_admin_sessions.py`, `codeminions_snapshots.py`, `customer_config.py` (`rest_api/main.py` already mounts all three).
- **Security / Authorization**: `rest_api/security/codeminions_gate.py`, `rest_api/security/authentication.py`, `rest_api/security/permissions.py`, `rest_api/security/user.py`.
- **Service Layer**: `service/codeminions/sessions/service.py`, `snapshot_admin.py`, `reconcile.py`, `wiring.py`, `feature.py`, `stop_tags.py`, `customer_config_declarations.py`, `customer_config_service.py`.
- **Repository / Persistence Layer**: `repository/codeminions_session_repository.py`, `repository/user_project_repository.py`, `rest_api/models/codeminions.py`, `rest_api/models/customer_config.py` (joins/reads against `assistants`, `applications`, `users`).
- **API Models**: `rest_api/models/customer_config.py`, admin session/snapshot response models.

### Integration Points

- **Internal**: `CodeMinionsSessionService` -> `SnapshotEngine`, `OutboxHostChannel`, `ApprovalService.close_pending`, `CodeMinionsSessionRepository`. `Reconciler` -> `RevokedStops`, `SnapshotRowSteps`, `ChannelSteps`, `CodeMinionsRuntime.port`. `customer_config_service` -> `DynamicConfigService`, `component_resolution`, `activity_event_repository`.
- **External**: Sandbox provider (`runtime.port`: `delete`, `get_snapshot`, `delete_snapshot`, `suspend`, `diff`), host control channel (`OutboxHostChannel` via `RouterTransport` — requires `CODEMINIONS_GATEWAY_BASE_URL` / `CODEMINIONS_LLM_BASE_URL` for egress checks on start/restore/continue, not for stop/revoke/delete).

### Patterns and Conventions

- Modern Python typing (`from __future__ import annotations`, `X | None`, parameterized generics) and Apache 2.0 license headers (`.ai-run/guides/standards/code-quality.md`).
- Module cohesion: extract new cohesive concerns into sibling modules rather than growing 500+ line files (`service.py` is 1138 lines; `codeminions_session_repository.py` is 2024 lines).
- Service raises typed domain errors (`CodeMinionsSessionError` subclasses); routers map them via `_http_error()` to `ExtendedHTTPException`.
- Sync DB operations use `get_session(self._engine)` wrapped in `asyncio.to_thread()` from async methods.
- Guarded writes use optimistic `version` checks in `UPDATE ... WHERE`, never retried in repository.
- Structured logging uses `codemie.configs.logger.logger`; never log tasks, prompts, credentials, or configs.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/standards/code-quality.md` — Ruff config, typing, license headers, module cohesion guidance (relevant).
- `.ai-run/guides/testing/testing-patterns.md` — Test placement, seam tests, `ENV=local` pinning caveat (relevant).
- `.ai-run/guides/development/codeminions-local-stand.md` — Exists (local stand guide, not needed for backend static research).
- No CodeMinions admin architecture guide found under `.ai-run/guides/` or `docs/superpowers/tasks/` for EPMCDME-19290.

### Architectural Decisions
- Inline module docstrings in `codeminions_admin_sessions.py`, `codeminions_snapshots.py`, `codeminions_gate.py`, `service.py`, `reconcile.py`, `stop_tags.py`, `feature.py`, `wiring.py` serve as the recorded design contracts (note `feature.py` docstring drift vs dynamic config overrides).
- Existing `activity_events` pattern (`service/activity/activity_models.py:61`, `customer_config_service.py:548`) is the platform audit trail.

### Derived Conventions
- Admin route tests override `authenticate`, `session_service`, `snapshot_admin_service`, `approval_service`, `session_messages` via `app.dependency_overrides` and use `constrained_sqlite_engine()`.
- Role checks distinguish `is_admin_or_maintainer` (global writes), `is_auditor` (global read-only), and `admin_project_names` / `user_project_repository` (project-scoped admin).
- Naive UTC timestamps in DB are normalized to UTC-aware `datetime` in API responses.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/rest_api/routers/test_codeminions_admin_sessions.py` (605 lines) — flag gate (404 off), non-admin (403), removed routes (404/405), get/list/stop/revoke happy paths, reason length validation (422), inline revoke stop timeout/error handling (5s bound), error mapping (404/409/410/422/503), events paging/cursor, approvals list.
- `tests/codemie/rest_api/routers/test_codeminions_snapshots.py` (203 lines) — flag gate (404 off), non-admin (403), list/get/delete, continue window clearing, 404/409/503 paths.
- `tests/codemie/rest_api/security/test_codeminions_gate.py` (39 lines) — `require_codeminions_enabled` 404/pass and snapshot deadline default.
- `tests/codemie/service/test_customer_config_declarations.py` (314 lines), `tests/codemie/rest_api/routers/test_customer_config_router.py` (464 lines), `tests/codemie/service/test_customer_config_service.py` (649 lines) — declaration registry, response shape, update/reset, dynamic config validation.
- `tests/codemie/repository/test_codeminions_session_repository*.py` — repository guarded transitions and queries.
- `tests/codemie/service/codeminions/sessions/` — unit tests for lifecycle, settle, snapshots, reconcile.

### Testing Framework and Patterns
- `pytest` (with `pytest.ini` setting `ENV=local`), FastAPI `TestClient`, `constrained_sqlite_engine()` harness (`tests/codemie/sqlite_harness.py`), `FakeHostChannel`/`FakePort`/`FakeRuntime` fixtures (`tests/codemie/service/codeminions/sessions/conftest.py`), `caplog` wired to `codemie.configs.logger.logger`.
- Tests asserting `is_admin=False` must `monkeypatch.setattr(config, "ENV", "dev")`.

### Coverage Gaps
- No tests for Project Admin scoping, Auditor read-only access, unassigned session protection, or mixed bulk selections on CodeMinions admin routes.
- No tests for disabled-mode admin access for Maintainers/Global Admins (including after restart) while denying Project Admins and Auditors.
- No tests for bulk stop/revoke, installation-wide stop-all/revoke-all, frozen target sets, partial failures, retry semantics, or outcome categorization (completed/pending/skipped/failed).
- No tests for paginated/filtered session or snapshot queries, cross-table display enrichment (project display name, CodeMinion name, initiator), or omission of `task` and `configuration`.
- No tests for optional link fields on `SettingDeclaration` / `SettingDeclarationResponse`.

---

## 5. Configuration and Environment

### Environment Variables
- `FEATURE_CODEMINIONS` — overrides `features:codeminions` `enabled` at YAML load time (`customer_config.py:165`, `config/customer/customer-config.yaml:403`).
- `CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S` (default 300), `CODEMINIONS_START_DEADLINE_S`, `CODEMINIONS_RESUME_DEADLINE_S`, `CODEMINIONS_RECONCILE_INTERVAL_S`, `CODEMINIONS_SHUTDOWN_DRAIN_S`, `CODEMINIONS_SANDBOX_PROVIDER`, `CODEMINIONS_GATEWAY_BASE_URL`, `CODEMINIONS_LLM_BASE_URL`, `CUSTOMER_CONFIG_CACHE_TTL_SECONDS`.

### Configuration Files
- `config/customer/customer-config.yaml:405-415` — declares `features:codeminions` with `enabled: false` default and quota defaults.
- `src/codemie/service/customer_config_declarations.py:291-355` — declares dynamic overrides for `features:codeminions`.
- `src/external/alembic/versions/8b1d5e6f2a90_codeminions_schema.py`, `c7d1f3a5b9e2_codeminions_chat_reset.py`, `d4f1a8c6b329_codeminions_compute_limits.py` — CodeMinions schema migrations.

### Feature Flags and Deployment Concerns
- `features:codeminions` is read via `feature.codeminions_enabled()` in routers, gateway, chat, reconciler, and lifespan startup (`main.py:1639`).
- `reconcile_forever` uses PostgreSQL advisory lock `CODEMINIONS_RECONCILE_LOCK_ID = 987654341` (`wiring.py:88`).
- `OverrideCache` warms up at lifespan start (`main.py:514`) and refreshes every `CUSTOMER_CONFIG_CACHE_TTL_SECONDS` (`main.py:526`).
- `codemie` and `codemie-ui` deploy together (per task constraints; direct contract changes without backward-compatibility shims).

---

## 6. Risk Indicators

- **Docstring vs runtime behavior drift on `features:codeminions`** — `feature.py:19-20` claims the flag is load-time only, but `customer_config_declarations.py:291` makes it dynamically overridable via `OverrideCache` (`main.py:514-527`). Spec/plan must account for both live toggling and process restart (where `main.py:1639` skips starting the owner).
- **Disabled flag halts reconciliation retries** — `reconcile.py:268` skips the entire pass when `not feature.codeminions_enabled()`. Revoked/stopping sessions whose inline stop timed out or failed (`codeminions_admin_sessions.py:184-204`) are never retried while disabled unless retry/reconciliation handles disabled-mode cleanup.
- **Revoke returns 200 before shutdown is confirmed** — `service.py:837-847` only sets `revoked=True` and closes approvals; `_stop_revoked_inline` (`codeminions_admin_sessions.py:193-204`) caps at 5s and swallows failures. A revocation marker alone is currently indistinguishable from confirmed shutdown unless state/binding/actor cleanup status is surfaced.
- **`SessionView` currently exposes `task` and `configuration`** — `service.py:199-200` and `test_codeminions_admin_sessions.py:233` expose and assert `task` (and `configuration`, `setting_ids`, `tool_call_policy`). Removing `task` (AC16) and restricting sensitive fields requires updating both the admin response model and existing tests.
- **Missing FKs and filter/sort indexes for admin queries** — `codeminions_sessions` stores `project`, `user_id`, `assistant_id` without FKs and lacks indexes on `project`, `created_at`, `updated_at`; `codeminions_session_snapshots` has no `project` or `user_id`. Cross-table lookups/filters (project display name, CodeMinion name, initiator) risk N+1 queries or slow scans on large tables without careful batched SQL queries (and optional indexes).
- **`ENV=local` auto-grants `is_admin=True`** — `user.py:130-142` can mask authorization bugs in tests unless `ENV` is pinned to a non-local value.
- **Sensitive sub-routes share the same router prefix and dependencies** — `/{session_id}/events` and `/{session_id}/approvals` currently live inside `codeminions_admin_sessions.py` with router-level `Depends(admin_access_only)`. Changing router-level dependencies to allow Project Admins or Auditors would accidentally expose events and approvals unless those two routes keep their own stricter global-admin-only dependency (and flag gate).
- **Keeping `codeminions_projects.py`, `codeminions_admin_projects.py`, `codeminions_public_hosts.py` on `require_codeminions_enabled`** — per task statement checked in Section 2, any change to the gate must leave those three routers returning 404 when disabled.
- **Speculative:** Bulk stop/revoke with frozen target snapshots, re-checked permissions at execution, idempotent retries after feature disable, and per-target outcome tracking (completed/pending/skipped/failed) have no existing model or persistence table in `codeminions` today; `service.py` (1138 lines) and `codeminions_session_repository.py` (2024 lines) are already large, favoring dedicated new module(s) for admin query/bulk orchestration.
- **Speculative:** `test_codeminions_admin_sessions.py` and `test_codeminions_snapshots.py` will require updates where they assert bare array responses, 404-when-disabled for Maintainers/Admins, and presence of `task`.
- **No structured audit event hook on snapshot deletion or bulk ops** — `codeminions_admin_sessions.py` uses free-text `logger.info` on stop/revoke; `codeminions_snapshots.py` logs nothing. Preserving actor, action, target, and outcome consistently will need explicit boundary logging/hooks.

---

## 7. Summary for Complexity Assessment

This change spans five backend layers (REST routers, security guards/gates, session/snapshot/config services, PostgreSQL repositories/models, and API schemas) across ~10–15 existing and new modules. Key surfaces include `codeminions_admin_sessions.py`, `codeminions_snapshots.py`, `codeminions_gate.py`, `authentication.py`, `service/codeminions/sessions/service.py`, `snapshot_admin.py`, `reconcile.py`, `repository/codeminions_session_repository.py`, `customer_config_declarations.py`, and `rest_api/models/customer_config.py`, plus keeping `codeminions_projects.py`, `codeminions_admin_projects.py`, and `codeminions_public_hosts.py` unchanged and `/{session_id}/events` + `/{session_id}/approvals` restricted to global admins/maintainers.

Technical novelty is moderate-to-high: while single-session stop/revoke, individual snapshot delete, role flags (`is_admin`, `is_maintainer`, `is_auditor`, `admin_project_names`), and dynamic customer config overrides already exist, the task introduces four new capabilities not present in the codebase: (1) project-scoped + read-only Auditor authorization with unassigned-session protection across both session and snapshot queries/writes, (2) server-side paginated/filtered admin queries enriched from `users`, `applications`, and `assistants` while omitting `task` and sensitive fields, (3) bulk and installation-wide stop/revoke with frozen target sets, per-target outcome states (completed/pending/skipped/failed), and safe retry semantics, and (4) split disabled-mode gating that keeps admin session/snapshot operations and shutdown retries available only to Maintainers/Global Admins while blocking Project Admins, Auditors, and new user work.

Test posture is strong for existing single-item happy paths and strict flag-off 404 checks, but completely empty for project scoping, Auditor read-only access, pagination/filtering, bulk operations, outcome reporting, disabled-mode admin overrides, `task` omission, and config declaration links. Primary risk factors are the docstring-vs-runtime mismatch on `features:codeminions`, `Reconciler.run_pass()` halting all retries when the flag is off, the current 5s fire-and-forget inline revoke stop masking unconfirmed shutdowns, the risk of accidentally widening `/{session_id}/events` and `/{session_id}/approvals` when loosening router-level dependencies, and cross-table query performance without FKs or project/timestamp indexes.

---

## 8. External References

None named by the task.

## Facts Added by Review

Researched for the names the spec relies on, after the analysis above was written. Read like the facts layer; where a line here contradicts one above, this one was read later.

- **`user_kinds.status_of`** (`src/codemie/service/codeminions/sessions/user_kinds.py:231-245`):
- **What it does today**: Maps a `SessionState` value (validating via `SessionState(state).value`) to a user-facing status string. Uses `_STATUS_NAMES` (`user_kinds.py:175-180`: `suspending → "falling_asleep"`, `suspended → "sleeping"`, `resuming → "waking"`, `work → "working"`), returns `"recovering"` (`STATUS_RECOVERING`, `user_kinds.py:182`) when `value == "resuming" and recovery_snapshot_time is not None and recovered_at is None`, and returns all other enum values unchanged (`starting`, `stopping`, `stopped`, `failed`). Does **not** accept or emit `"revoked"` — revocation is projected separately by `revoked_shape()` (`user_kinds.py:199-204`). Raises `ValueError` for unknown strings.
- **Consumers (`src/`)**: `user_kinds.py:298` (`_revoked_event`), `user_kinds.py:344,346` (`status_event_for`), and `src/codemie/service/codeminions_chat/user_sessions.py:827`. **Not** used by `codeminions_admin_sessions.py` or `SessionView.build()` (`service.py:222-253`). Unrelated namesake exists in `scripts/cli_analytics_bench/run_users_cost_bench.py:325`.
- **`SessionState`** (`src/codemie/rest_api/models/codeminions.py:137-145`):
- **What it does today**: `StrEnum` of the 8 persisted session states: `STARTING = "starting"`, `WORK = "work"`, `SUSPENDING = "suspending"`, `SUSPENDED = "suspended"`, `RESUMING = "resuming"`, `STOPPING = "stopping"`, `STOPPED = "stopped"`, `FAILED = "failed"`. Stored as `str` column `CodeMinionsSession.state` (`models/codeminions.py:219`, indexed).
- **`SnapshotRowState`** (`src/codemie/rest_api/models/codeminions.py:158-165`):
- **What it does today**: `StrEnum` of the 7 persisted snapshot row states: `TAKING = "taking"`, `PENDING = "pending"`, `READY = "ready"`, `FAILED = "failed"`, `UNCERTAIN = "uncertain"`, `DELETE_FAILED = "delete_failed"`, `DELETED = "deleted"`. Repository `set_row_state()` (`codeminions_session_repository.py:1159-1176`) refuses moving rows into or out of `TAKING` and clears `claimed_token_enc` on `DELETED`. `TAG_HOLDING_STATES` (`codeminions_session_repository.py:307-310`) includes `PENDING`, `READY`, `UNCERTAIN`, `DELETE_FAILED`; `_RETAINED_ROW_STATES` (`:315`) includes `READY`, `PENDING`, `DELETE_FAILED`.
- **Consumers (`src/`)**: 9 files — `rest_api/models/codeminions.py`, `repository/codeminions_session_repository.py`, `service/codeminions/channel/delivery.py`, and `service/codeminions/sessions/{reconcile,reconcile_rows,service,settle,snapshot_admin,snapshots}.py`. Referenced in 37 total files across `src` and `tests`. Note: `SnapshotView.state` (`snapshot_admin.py:56`) is typed as plain `str`, not `SnapshotRowState`.
- **`SnapshotReason`** (`src/codemie/rest_api/models/codeminions.py:152-155`):
- **What it does today**: `StrEnum` of the 3 snapshot reasons: `PHASE_SWITCH = "phase_switch"`, `SUSPEND = "suspend"`, `STOP = "stop"`. `stop_tags.py` fences continue-source deletion across rows of any reason (`stop_tags.py:17-22,78-84`).
- **Consumers (`src/`)**: 8 files — `rest_api/models/codeminions.py`, `repository/{codeminions_approval_repository,codeminions_session_repository}.py`, `service/codeminions/quota/enforcement.py`, and `service/codeminions/sessions/{lost,replace,service,snapshots}.py`. Referenced in 38 total files across `src` and `tests`. Note: `SnapshotView.reason` (`snapshot_admin.py:55`) and `SessionView.latest_snapshot_reason` (`service.py:212`) are typed as plain `str | None` / `str`.
- **Definition**: Existing symbol exists **only** on the conversation-feed model, **not** on admin session models. Defined on `SourceState.can_stop: bool = False` and `ConversationState.can_stop: bool = False` (`src/codemie/rest_api/models/conversation_feed.py:44,56`), computed in `src/codemie/service/codeminions_chat/feed_minion_source.py:195` as `not ended and stop_phase is None` (where `ended = view.state in _ENDED or view.status == SessionState.STOPPED.value`, and `stop_phase` is `"after_step"`/`"stopping"`). It does **not** check write permissions, `revoked` separately from `view.status == "stopped"`, or open bindings.
- **Consumers (`src/`)**: `feed_minion_source.py:195-197`, `service/conversation/assistant_turns.py:93-94`, `service/conversation/feed_sources.py:151`, `service/conversation/feed_service.py:612`.
- **Admin path**: No `can_stop` field exists today on `SessionView` (`service.py:195-218`) or `codeminions_admin_sessions.py`; the spec's `AdminSessionItem.can_stop` is a **new field** with different semantics (write permission + `not revoked` + non-ended or open binding).
- **Definition**: `CodeMinionsSession.configuration_version: int = Field(default=CONFIGURATION_VERSION_S0)` (`src/codemie/rest_api/models/codeminions.py:217`, where `CONFIGURATION_VERSION_S0 = 1` at `:74`; Alembic migration `src/external/alembic/versions/8b1d5e6f2a90_codeminions_schema.py:143`, non-nullable integer). Exposed on `SessionView.configuration_version: int` (`service.py:202,236`).
- **Consumers (`src/`)**: Only `models/codeminions.py:217` and `service.py:202,236` (and serialized out through `codeminions_admin_sessions.py` endpoints returning `SessionView`). Not read by runtime or repository logic.
- **Tests**: `tests/codemie/migrations/test_add_workspace_file_sync.py:240`, `tests/codemie/service/codeminions/sessions/test_service_start.py:125`, `tests/codemie/rest_api/models/test_codeminions_models.py:107`.
- **Related CodeMinions exception**: `ProviderUnavailable(SandboxError)` is defined in `src/codemie/service/codeminions/sandbox/errors.py:52-57` (subclass of `SandboxError`). Raised by `runtime.py:196,261`, `wiring.py:94`, `sandbox/substrate/channel.py:66`; caught in `reconcile.py:264,308,325` and `reconcile_rows.py:88`.
- **Important path behavior**: `SnapshotEngine.delete_tag()` (`src/codemie/service/codeminions/sessions/snapshots.py:939-953`) catches `SandboxError` (which includes `ProviderUnavailable`), sets row state to `SnapshotRowState.DELETE_FAILED`, logs only `type(exc).__name__`, and returns `SnapshotRowState.DELETE_FAILED` instead of re-raising. `SnapshotAdminService.delete()` (`snapshot_admin.py:97-99`) then returns `SnapshotView` (HTTP `200`).
- **`_delete_failed`** (`src/codemie/service/codeminions/sessions/reconcile.py:586-588`):
- **What it does today**: Async method on `Reconciler` that loads all rows in `SnapshotRowState.DELETE_FAILED` via `self._repo.rows_in_state(SnapshotRowState.DELETE_FAILED)` and calls `self._each("delete_failed", rows, self._rows.retry_delete, key=row_key)`. `retry_delete()` (`reconcile_rows.py:76-78`) calls `self._engine.delete_tag(row.session_id, row)` and logs the resulting state. Today `Reconciler.run_pass()` (`reconcile.py:260-269`) returns immediately when `not feature.codeminions_enabled()`, so `_delete_failed` never runs while the flag is off.
- **Consumers (`src/`)**: Only `Reconciler._after_diff()` (`reconcile.py:294`).
- **Tests**: `tests/codemie/service/codeminions/sessions/test_reconcile.py:938,1107`, `test_snapshots.py:1472`, `test_snapshot_admin.py:201` (exercise the `delete_failed` path / retry behavior).
- **Definition**: **No occurrence in CodeMinions** (`src/codemie/service/codeminions/**`, `src/codemie/rest_api/routers/codeminions*`, `src/codemie/repository/codeminions*`, or matching tests). Existing `codeminions_admin_sessions.py:181` logs `admin={request.state.user.id}` instead.
- **Repo-wide convention**: `actor_user_id=<id>` is an established structured log/parameter convention in `src/codemie/service/provisioning_budget_service.py:300,307,318,342`, `src/codemie/service/user/password_management_service.py:246,270`, `src/codemie/service/user/user_management_service.py:389,432,445,522,555,895`, `user_access_service.py`, `project_assignment_service`, and `rest_api/security/provisioning_access.py`.
- **Definition**: **No occurrence in CodeMinions** (`src/codemie/service/codeminions/**`, `src/codemie/rest_api/routers/codeminions*`, `src/codemie/rest_api/models/codeminion*`, `src/codemie/repository/codeminions*`). Both `list_sessions()` (`codeminions_admin_sessions.py:141`) and `list_snapshots()` (`codeminions_snapshots.py:72`) currently return unpaginated bare `list[...]`.
- **Repo-wide convention**: `per_page` is widely used across non-CodeMinions routers with `PaginationInfo(total, page, per_page)` (`rest_api/models/{cost_center,budget,user_management,project}.py`). For `page` query params in `src/codemie/rest_api/routers/`: **36 endpoints use `ge=0` (0-indexed)**, vs **4 endpoints using `ge=1` (1-indexed)** (`marketplace_management.py:844,1074,1284` and `ai_kata.py:125`). Only `ai_kata_service.py:257-261` computes a `total_pages` value in `src/codemie/service/` (returned under field name `pages`).
- **Page indexing convention**: 36 router endpoints use 0-indexed `page` (`Query(ge=0)`) vs 4 using 1-indexed (`Query(ge=1)`); `PaginationInfo` in `cost_center.py:24`, `budget.py:88`, `user_management.py:413`, `project.py:167` has `{total, page, per_page}` without `total_pages`. Recorded reason: none found.
- **Admin audit log key convention**: Non-CodeMinions services log `actor_user_id=...`; `codeminions_admin_sessions.py:181` logs `admin=...`. Recorded reason: none found.
- **`SnapshotEngine.delete_tag()` catches `SandboxError`**: Converts all `SandboxError` subclasses (including `ProviderUnavailable`) to `SnapshotRowState.DELETE_FAILED` and returns that state instead of raising (`snapshots.py:946-951`). Alternative: re-raise `ProviderUnavailable`. Recorded reason: none found (docstring `:940-941` states `delete_failed` on any non-`NotFound` error).
- **`user_kinds.status_of()` excludes `"revoked"`**: Keeps revocation as a separate projection (`revoked_shape()`, `user_kinds.py:199-204`). Recorded reason: docstring `:201-202` notes a revoke is a flag write and the stop follows.
- **No `configuration_version` consumer in runtime**: Column exists on `codeminions_sessions` (`models/codeminions.py:217`) and is copied into `SessionView` (`service.py:202,236`), with no runtime reader found.
- Spec states `status` uses `user_kinds.status_of`: **holds** (`user_kinds.py:231-245` produces the exact 9 strings `starting|working|falling_asleep|sleeping|waking|recovering|stopping|stopped|failed`; it does not produce `"revoked"`).
- Spec states `AdminSessionItem` omits `configuration_version`: **holds** (`SessionView` currently exposes it at `service.py:202,236`).
- Spec states `Reconciler.run_pass()` skips all work when disabled including `_delete_failed`: **holds** (`reconcile.py:260-269,294,586-588`).
- Spec states `DELETE /snapshots/{id}` returns `503` on provider down or `delete_failed`: **contradicts current `delete_tag()` / `SnapshotAdminService.delete()` behavior** — `delete_tag()` (`snapshots.py:946-951`) swallows `ProviderUnavailable` (a `SandboxError` subclass) into `DELETE_FAILED` and returns it, and `SnapshotAdminService.delete()` (`snapshot_admin.py:97-99`) returns HTTP `200` with `SnapshotView` rather than raising.
- Spec logs `actor_user_id`: **matches repo convention outside CodeMinions** (`provisioning_budget_service.py`, `user_management_service.py`, etc.); current `codeminions_admin_sessions.py:181` uses `admin=`.
- `SessionView` (`src/codemie/service/codeminions/sessions/service.py:195`): used by `service.py` (18 methods), `sessions/messages.py` (4 methods), and `rest_api/routers/codeminions_admin_sessions.py:141,149,162,178`. Omitting `configuration_version` (and `task`/`configuration`/`setting_ids`/`tool_call_policy`) from `AdminSessionItem` leaves internal `SessionView` consumers untouched if `SessionView` itself is preserved, or affects all listed consumers if `SessionView` is modified.
- `SnapshotView` (`src/codemie/service/codeminions/sessions/snapshot_admin.py:48`): used by `snapshot_admin.py` and `rest_api/routers/codeminions_snapshots.py:72,78,86`.
- `SnapshotEngine.delete_tag()` (`src/codemie/service/codeminions/sessions/snapshots.py:939`): called by `snapshots.py:937`, `reconcile_rows.py:77,93`, and `stop_tags.py:54` (which is called by `snapshot_admin.py:97` and `reconcile_rows.py:65`).
- `Reconciler._delete_failed()` (`src/codemie/service/codeminions/sessions/reconcile.py:586`): called only by `Reconciler._after_diff()` (`reconcile.py:294`).
- `SourceState.can_stop` / `ConversationState.can_stop` (`conversation_feed.py:44,56`): unaffected if admin `can_stop` lives on `AdminSessionItem`.
