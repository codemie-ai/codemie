# Technical Research

**Task**: activity-events audit retention observability-metrics
**Generated**: 2026-11-24
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-14330 — Audit Durability and Retention (repo `codemie`, backend only). An already-approved
implementation plan exists for this ticket (written and approved by the user in an earlier plan-mode
session this same day, based on direct codebase verification against the ticket's own attachments).
Use the requirements, decisions and codebase facts below as ground truth; your job is to write this
run's required `technical-analysis.md` (with "Codebase Findings", "Risk Indicators", "Decisions
Already in the Code" and "Task Statements Checked Against the Code" sections) by independently
re-verifying each fact against the current source tree on branch EPMCDME-14330-Audit-Durability-and-Retention,
flagging anything that has since drifted.

## Ticket intent
The activity trail loses data three ways today: recording is off by default (`config.py:454`), one
global DELETE purges everything older than 90 days regardless of domain
(`activity_repository.py:591`, scheduled in `main.py:817-870`), and a failed save is swallowed with a
log that names only domain + event_type (`activity_repository.py:253-257, 285-289`) and no counter.
The story makes budget/users/projects records last 7 years (login/logout stay 90 days), reports
deletions per area, raises a Prometheus counter + enriched error log when a **budget** record fails
to save, and turns recording on by default. `codemie-ui` is untouched.

Acceptance criteria / decisions already settled (ticket D1-D10 + this session's plan-mode discussion):
- AC1-5: retention periods are per `ActivityDomain` group (7 groups: USER_MANAGEMENT, BUDGET_MANAGEMENT,
  PROJECT_MANAGEMENT, CUSTOMER_CONFIG, MARKETPLACE, ASSISTANT, HOSTED_APPLICATION — `activity_models.py:36-43`).
  budget_management/user_management/project_management = 7 years (2555 days); everything else defaults
  to 90 days; `user.login`/`user.logout` are a per-ACTION override to 90 days even though their domain
  (user_management) is 7 years, because UserManagementEvent mixes session events with governance events
  in the same domain.
- AC6: purge reports per-domain deletion counts in the log line, not just a total.
- AC7-9: a failed save to a **budget_management** domain event increments a new Prometheus counter and
  logs an enriched error (domain, event_type, actor_id, entity_type, entity_id, exception class/message)
  — never attributes/email/display name; the business operation must still commit (never block/rollback
  on an audit-save failure); success emits nothing new.
- AC10: `ACTIVITY_EVENTS_ENABLED` flips default from False to True.
- AC11: with the flag disabled, nothing is recorded and `recording_enabled=false` is still returned by
  the API (verification only, no behavior change).
- AC12: the 7-year/90-day defaults are config values, not hardcoded; config-only change, no migration.
- D8: metrics are Prometheus-only (`PrometheusMetricReader`, `PROMETHEUS_ENABLED=False` by default,
  separate server on :9091 started in app lifespan `main.py:1347`, not mounted in the main FastAPI app).
  No OTLP metrics path exists (OTLP, where enabled, is traces-only).
- D9: access-grant and share-link audit writes use only the `*_many_strict` repository variants
  (`named_grant_service.py`, `share_link_service.py`), never the swallow path — they stay blocking,
  untouched by this story.
- D10: only budget_management failures get the new counter/alerted-log treatment (not all domains).
- Backward compatibility (this session's decision): `ACTIVITY_EVENTS_RETENTION_DAYS` (global, default 90)
  stays the master "purge fully off" switch when `<= 0`, exactly as today — this must not regress.
  New finer-grained per-group/per-action retention settings are additive and only apply when the
  master switch is on. Per-group/per-action value of `0` is a separate, narrower, explicit-only
  concept meaning "keep that specific group/action forever".
- `.env.example` must NOT gain new keys for any new settings (`tests/codemie/configs/test_env_example.py`
  enforces an exact key set) — any new dict-valued settings are documented but not added there.
- No DB migration is needed or expected: `ix_activity_events_domain_created_at (domain, created_at)`
  composite index already exists and should cover per-domain purge filtering.

Please verify all of the above against current source (it may have moved since this morning's
plan-mode research), and in particular re-confirm: `config.py` line numbers/values for
`ACTIVITY_EVENTS_ENABLED`/`ACTIVITY_EVENTS_RETENTION_DAYS`, the `activity_repository.py` swallow
(`insert`/`async_insert`) vs strict (`insert_strict`/`async_insert_strict`/`*_many_strict`) split,
`delete_older_than` (abstract + impl + its one caller in `main.py`), the
`_setup_activity_events_retention_scheduler` gating/lock-id/cron in `main.py`, `ActivityDomain` /
`EVENT_TAXONOMY` / `UserManagementEvent` in `activity_models.py`, the Prometheus-only metrics path
(`otel_config.py`, `prometheus_config.py`, `hosted_applications/observability.py` as the
injectable-meter pattern template vs `monitoring/base_monitoring_service.py`'s
`send_count_metric` which puts `user_id` as an unbounded-cardinality label — flag that as the wrong
fit), `metrics_constants.py`, and relevant existing tests (`tests/codemie/service/activity/*`,
`tests/codemie/service/marketplace_management/test_audit_retention_job.py` for the
leader-lock/scheduler test pattern, `tests/codemie/service/hosted_applications/test_observability.py`
for the `InMemoryMetricReader` counter-test pattern, and any test currently relying on
`ACTIVITY_EVENTS_ENABLED` defaulting to False).

---

## 2. Codebase Findings

### Existing Implementations

**Recording default (whether events are captured at all)**
- `config.ACTIVITY_EVENTS_ENABLED: bool = False` — `src/codemie/configs/config.py:454`. Confirmed verbatim
  at this exact line. Read by every repository method (`insert`, `insert_strict`, `async_insert`,
  `async_insert_strict`, `insert_many_strict`, `async_insert_many_strict` — all gate on it first) and by
  `_setup_activity_events_retention_scheduler` (`main.py:819`, returns early when off) and by
  `find_by_project_instance_id` (`activity_repository.py:468`, returns `([], 0)` when off). The API's
  `recording_enabled` field (ticket AC11) is a direct read of this same flag — distance from the purpose
  is zero, no separate "enabled" computation exists.

**Global retention window / master switch**
- `config.ACTIVITY_EVENTS_RETENTION_DAYS: int = 90` — `config.py:455`. Read only by
  `_setup_activity_events_retention_scheduler` (`main.py:821, 843, 853, 869`): `<= 0` short-circuits the
  whole scheduler setup (`main.py:821-822`, no job is ever registered), matching the ticket's "master
  purge-off switch" claim exactly. No other reader exists.
- Sibling precedent for "0 means forever/off" already in the same config class: `MARKETPLACE_AUDIT_RETENTION_DAYS:
  int = 0` (`config.py:1021`, 0 = purge disabled, asserted by
  `tests/codemie/service/marketplace_management/test_audit_retention_job.py:44-59`) and
  `CLI_ANALYTICS_SESSION_RETENTION_DAYS: int = 0` (`config.py:253`, comment: "0 keeps the per-session
  tables ... forever"). Both are plain scalar `int` fields — no dict-valued retention setting exists
  anywhere in `config.py` today (searched `Dict[`/`dict[` across the file; only unrelated masking-dict
  code at lines 1362/1364 matched).

**Purge mechanism (single global DELETE)**
- `SQLActivityEventRepository.delete_older_than(cutoff, session)` — abstract at
  `activity_repository.py:187-188`, implementation at `activity_repository.py:591-594`:
  `delete(ActivityEvent).where(ActivityEvent.created_at < cutoff)`, one unconditional cutoff, no domain
  filter. Its only caller is `_setup_activity_events_retention_scheduler._purge._do_purge`
  (`main.py:842-847`), itself only reachable through the daily APScheduler job. No other caller found
  (searched `delete_older_than` repo-wide — the only other hit is the unrelated
  `marketplace_audit_retention_repository.delete_older_than` at `main.py:996-998`, a different table).
- Scheduler wiring, confirmed verbatim: `_lock_id = 987654326` (`main.py:834`), `async_leader_lock(_lock_id)`
  guard (`main.py:837`), `CronTrigger.from_crontab("0 2 * * *", timezone="UTC")` daily at 02:00 UTC
  (`main.py:861`), registered from `_lifespan` at `main.py:1397`. The log line after purge
  (`main.py:851-854`) reports only `deleted` (a single int) and `cutoff_date` — one number, no per-domain
  breakdown, confirming AC6 is unmet today.

**Domain/event taxonomy (what "per-domain retention" would key off)**
- `ActivityDomain` — 7 string constants exactly as the ticket lists, `activity_models.py:36-43`.
- `UserManagementEvent` — `activity_models.py:98-109`, includes `USER_LOGIN = "user.login"` (103) and
  `USER_LOGOUT = "user.logout"` (104) alongside governance events (`USER_CREATED`, `USER_DEACTIVATED`,
  `USER_PROJECT_ASSIGNED`, etc.) in the same class/domain — confirms the ticket's "mixes session events
  with governance events" claim.
- `EVENT_TAXONOMY: dict[str, tuple[str, str]]` (`activity_taxonomy.py:27`) and derived
  `CATEGORY_EVENT_TYPES: dict[str, set[str]]` (`activity_taxonomy.py:93-95`) map `event_type` → (label,
  UI category) — an existing per-event_type dict keyed exactly the way a per-action retention override
  would need to be keyed, though it currently carries display metadata, not retention.
- `user.login`/`user.logout` emission sites: `authentication_service.py:729` (inside `async_insert` at
  line 726) and `authentication_service.py:819` (inside `async_insert` at line 816); logout is also
  emitted from `local_auth_router.py:252` via `async_insert` (`local_auth_router.py:249`). All three go
  through the swallow path, same as other `user_management` events — no special-casing exists today.

**Swallow vs strict write paths (where a failed-save counter/log would hook)**
- Swallow (`insert`, `async_insert`): catch-all `try/except Exception` that logs and returns `None`
  without re-raising — `insert` at `activity_repository.py:236-257` (catch block `253-257`), `async_insert`
  at `268-289` (catch block `285-289`). Both logs name only `domain` and `event_type`
  (`f"[activity_events] insert failed domain={event.domain!r} event_type={event.event_type!r}: {exc}"`),
  confirming the ticket's claim verbatim at these exact lines. No `actor_id`, `entity_type`, `entity_id`,
  or exception class are logged; no counter of any kind exists on this path.
- Strict (`insert_strict`, `async_insert_strict`, `insert_many_strict`, `async_insert_many_strict`):
  `activity_repository.py:259-266, 291-298, 300-307, 309-318` — no `try/except`, failures propagate to
  the caller's transaction.
- Swallow-path callers across every domain (searched `activity_event_repository\.(insert|async_insert)\(`
  repo-wide, 50+ call sites): `budget_service.py` (lines 295, 421, 503, 892, 1415, 1458, 1557, 1574),
  `project_budget_service.py` (13 sites), `bulk_member_override.py:205`,
  `active_project_budget_restore_service.py:92`, `inactive_cost_center_budget_stop_service.py:57`,
  `inactive_project_budget_stop_service.py:52` — all `domain=ActivityDomain.BUDGET_MANAGEMENT` (confirmed
  at e.g. `budget_service.py:297,423,505,894,1417,1460,1559,1576`); plus `user_management_service.py`,
  `project_service.py`, `project_assignment_service.py`, `authentication_service.py`,
  `registration_service.py`, `idp_sync_service.py`, `user_remap_service.py`,
  `customer_config_service.py:408`, `personal_project_service.py:87`, `local_auth_router.py:249`,
  `marketplace_management.py:2169`, `marketplace_management/queue_service.py:1305`,
  `customer_config.py:102` for other domains. Because `insert`/`async_insert` are the single shared
  swallow path, a domain-conditional metric/log change inside `activity_repository.py` itself reaches
  all of these call sites uniformly without touching any of them; special-casing at the call-site level
  instead would require touching only the `BUDGET_MANAGEMENT` subset above.
- Strict-only callers (D9): `named_grant_service.py` (`insert_many_strict` at lines 552, 577, 588, 608,
  627, 647; `async_insert_many_strict` at 703, 724, 734, 750, 766, 785) and `share_link_service.py`
  (`async_insert_many_strict` at 157, 197) — confirmed: neither file calls `insert`/`async_insert`/
  `insert_strict`/`async_insert_strict`, only the `*_many_strict` variants, as the ticket states.

**Metrics / observability (where a new Prometheus counter would be built)**
- Metrics are OTel-instrumented and bridged to Prometheus only when enabled:
  `config.PROMETHEUS_ENABLED: bool = False` (`config.py:748`), `PROMETHEUS_METRICS_PORT: int = 9091`
  (`config.py:751`), `PROMETHEUS_METRICS_HOST: str = "0.0.0.0"` (`config.py:750`).
  `configure_prometheus_metrics()` (`otel_config.py:79-95`) builds a `MeterProvider` with
  `opentelemetry.exporter.prometheus.PrometheusMetricReader` (import + instantiation at lines 90, 93) —
  no-ops when `PROMETHEUS_ENABLED` is False. `start_metrics_server()`
  (`prometheus_config.py:49-71`) runs an isolated Uvicorn server on `PROMETHEUS_METRICS_HOST:PORT`
  serving `prometheus_client.make_asgi_app()` — a separate ASGI app, not mounted on the main FastAPI
  `app`; started from the lifespan at `main.py:1347-1350` only `if config.PROMETHEUS_ENABLED`.
- OTLP in `otel_config.py` imports only `OTLPSpanExporter` (trace export, line 22) — no OTLP metric
  exporter import anywhere in the file; `configure_opentelemetry` (traces) is a separate function from
  `configure_prometheus_metrics` (metrics). Confirms D8's "OTLP, where enabled, is traces-only" exactly.
- Injectable-meter pattern template: `hosted_applications/observability.py`. `HostedApplicationsMonitoring.__init__`
  and `HostedRequestMonitoring.__init__` both accept `meter=None` and default to
  `metrics.get_meter('codemie-business-metrics')` (lines 56-60, 134-135) — a plain OTel counter/histogram
  with a fixed, small attribute set (`operation`, `status`, `route`, `result`, `kind`) and `@lru_cache(maxsize=1)`
  module-level singleton accessor (`hosted_request_monitoring()`, line 180-182). Fully exercised by
  `tests/codemie/service/hosted_applications/test_observability.py:22-60` using
  `opentelemetry.sdk.metrics.export.InMemoryMetricReader` + a fresh `MeterProvider` passed in as `meter=`,
  with an explicit assertion that only a fixed attribute set is ever present (`test_observability.py:47`:
  `assert set(point.attributes).issubset({'state', 'kind', 'operation'})`).
- Wrong-fit counterexample (flagged by the ticket, confirmed in code):
  `BaseMonitoringService.send_count_metric` (`base_monitoring_service.py:160-` ) unconditionally injects
  `MetricsAttributes.USER_ID` into the metric's attributes when not already present
  (`base_monitoring_service.py:172-173`, same pattern for histograms at 224-225) — `user_id` is an
  unbounded-cardinality label, confirmed by reading `logging_user_id.get("-")` being merged straight into
  the Prometheus/OTel attribute dict. `metrics_constants.py` defines dozens of existing metric names/attribute
  keys (`MetricsAttributes` class, lines 106-187) but none scoped to activity-event failures or budget-audit
  failures specifically — no existing constant would collide with a new counter name.

**Access-grant/share-link strict writes (D9 scope boundary)**
- Confirmed above under swallow/strict split: both files use only `*_many_strict`. No change required
  there by this story; they are named here because D9 explicitly excludes them, and the file-level search
  (not just the two call sites the ticket names) found no other `insert`/`async_insert` usage in either file.

### Decisions Already in the Code

- **Swallow-by-design, not an oversight**: the module docstring at `activity_repository.py:17-19` states
  `insert()`/`async_insert()` "swallow a failure of the event row only; a failure of the caller's own
  pending writes propagates" — this is a recorded, deliberate choice, not a bug. Any change adding a
  counter/alerted log on failure must preserve the swallow (never re-raise), which the ticket's AC7-9
  "must still commit" requirement is consistent with.
- **Flush-before-try pattern**: both `insert` (line 241) and `async_insert` (line 273) flush the caller's
  pending writes *before* entering the `try/except`, with an inline comment explaining why
  (`activity_repository.py:239-240, 272`) — so the caller's own failure is never misattributed to the
  audit write. A metrics/logging change inside the `except` block does not touch this ordering.
- **0-as-sentinel convention already exists, with two different meanings**: `MARKETPLACE_AUDIT_RETENTION_DAYS
  = 0` means "purge disabled" (global master switch shape); `CLI_ANALYTICS_SESSION_RETENTION_DAYS = 0`
  means "keep forever" (narrower, explicit-only shape). Both conventions are already live in `config.py`
  for different settings — the ticket's distinction between the master switch's `<=0` ("purge fully off")
  and a per-group/per-action `0` ("keep that one forever") does not invent a new idiom; it combines two
  idioms the codebase already uses separately onto two different settings.
- **No existing dict-valued `Settings` field**: every retention-style setting found
  (`ACTIVITY_EVENTS_RETENTION_DAYS`, `MARKETPLACE_AUDIT_RETENTION_DAYS`, `CLI_ANALYTICS_*_RETENTION_DAYS`,
  `IDP_USER_SNAPSHOT_IDENTITY_RETENTION_DAYS` at `config.py:318`) is a scalar `int`/`Field(...)`. A
  per-`ActivityDomain`-group (and per-action) retention map would be the first dict-valued setting in this
  class — there is no established in-repo convention for how such a field is declared, parsed from env,
  or validated; the nearest precedent is the cross-field `model_validator` at `config.py:1223-1226`
  (`CLI_ANALYTICS_ROLLUP_RETENTION_DAYS` vs `CLI_ANALYTICS_RAW_RETENTION_DAYS`) for validating one
  retention setting against another.
- **`.env.example` key-set is pinned exactly**: `tests/codemie/configs/test_env_example.py:26-47` defines
  `REQUIRED_KEYS` as a fixed set and asserts both no missing keys (line 60-63) *and* no extra keys
  (line 66-69) — any new setting this story adds must stay out of `.env.example` or this test fails.
  Confirmed: none of `ACTIVITY_EVENTS_ENABLED`/`ACTIVITY_EVENTS_RETENTION_DAYS` nor any retention-style
  setting checked above is in `REQUIRED_KEYS` today.
- **Per-domain purge index already exists**: `ix_activity_events_domain_created_at` on `(domain, created_at)`
  — `activity_models.py:187-191` (`__table_args__`). Table also carries
  `ix_activity_events_actor_id_created_at`, `ix_activity_events_entity_type_entity_id`,
  `ix_activity_events_project_name_created_at`, `ix_activity_events_project_instance_id_created_at` (lines
  174-193) — no index exists on `event_type` alone or on `(domain, event_type, created_at)`; a per-action
  override (e.g. `user.login`/`user.logout`) filtered independently of domain would not have a composite
  index covering `(event_type, created_at)` the way the per-domain case is covered.

### Task Statements Checked Against the Code

- "recording is off by default (`config.py:454`)" — **holds**, verbatim (`ACTIVITY_EVENTS_ENABLED: bool = False`).
- "one global DELETE purges everything older than 90 days regardless of domain (`activity_repository.py:591`...)"
  — **holds**, verbatim (`delete(ActivityEvent).where(ActivityEvent.created_at < cutoff)`, no domain filter).
- "scheduled in `main.py:817-870`" — **holds**, function spans exactly 817-870 as read.
- "a failed save is swallowed with a log that names only domain + event_type
  (`activity_repository.py:253-257, 285-289`)" — **holds**, verbatim at both line ranges.
- D8 "metrics are Prometheus-only ... separate server on :9091 ... not mounted in the main FastAPI app" —
  **holds** (`main.py:1347-1350`, `prometheus_config.py:49-71`, port 9091 at `config.py:751`).
- D8 "No OTLP metrics path exists (OTLP, where enabled, is traces-only)" — **holds** (only `OTLPSpanExporter`
  imported in `otel_config.py`, no OTLP metric exporter anywhere in the file).
- D9 "access-grant and share-link audit writes use only the `*_many_strict` repository variants ... never
  the swallow path" — **holds** for both named files (confirmed by grepping every
  `activity_event_repository.*` call in each).
- `send_count_metric` "puts `user_id` as an unbounded-cardinality label — flag that as the wrong fit" —
  **holds**: confirmed at `base_monitoring_service.py:172-173` and `224-225`.
- Backward-compat statement: "`ACTIVITY_EVENTS_RETENTION_DAYS` ... stays the master 'purge fully off'
  switch when `<= 0`, exactly as today" — **keeps an existing mechanism in place**: the `main.py:821-822`
  early-return on `<= 0` is exactly this mechanism; its only consumer is
  `_setup_activity_events_retention_scheduler` itself (no other reader of this setting exists), so keeping
  it in place has no other consumer to break.
- "No DB migration is needed or expected: `ix_activity_events_domain_created_at (domain, created_at)` ...
  should cover per-domain purge filtering" — **holds** for the per-domain index's existence and shape
  (confirmed at `activity_models.py:187-191`); whether it is *sufficient* for a per-action
  (`user.login`/`user.logout`) override is a design question (no `event_type`-covering index exists) —
  flagged under Risk Indicators, not contradicted here since the statement is scoped to "per-domain."
- "any test currently relying on `ACTIVITY_EVENTS_ENABLED` defaulting to False" — **contradicted**: every
  test found that references `ACTIVITY_EVENTS_ENABLED` (8 files, ~13 sites) sets it explicitly via
  `monkeypatch.setattr`/`patch.object`/mock assignment to either `True` or `False`; none asserts or relies
  on the bare class default. Flipping the default to `True` (AC10) does not, by itself, change the
  observed behavior of any existing test in this search.
- "no changes to codemie-ui" — **unverified**: `codemie-ui` is a separate repository/package not present
  under this checkout's `src/`; nothing in reach here confirms or contradicts a UI dependency on the
  changed defaults or log shape (the API's JSON contract for `recording_enabled` and purge summaries is
  what a UI would consume, and this analysis did not find that UI code to check against it).

### Consumers of Changed Contracts

- **`ActivityEventRepository.delete_older_than` signature/behavior** — one caller only
  (`main.py:845`, inside `_setup_activity_events_retention_scheduler`). No other production code or test
  calls it directly (`tests/codemie/service/activity/*` has no test exercising `delete_older_than` —
  searched `delete_older_than|retention` across that test directory, zero matches). A signature change
  (e.g. returning per-domain counts instead of a single int) has exactly one call site to update and no
  existing test to update.
- **`insert`/`async_insert` exception-handling behavior** — every call site listed under Existing
  Implementations above (50+ sites across budget, user, project, customer_config, marketplace domains)
  depends on these two methods never raising and always returning `ActivityEvent | None`. A change that
  adds a counter/log inside the shared `except` block changes behavior for all of them uniformly (metric
  only fires for `BUDGET_MANAGEMENT` per D10, but the code path executes for every domain); none of these
  callers currently branch on the return value's success/failure beyond discarding it, so none breaks
  from the addition itself.
- **`config.ACTIVITY_EVENTS_ENABLED` default value** — read by the repository gate methods, the scheduler
  gate, `find_by_project_instance_id`, and (per the ticket) the API's `recording_enabled` field. All
  existing tests referencing it set it explicitly (see Task Statements above), so no consumer was found
  that depends on the bare default specifically.
- **`ActivityDomain` / `UserManagementEvent` constants** — read wherever `domain=ActivityDomain.X` or
  `event_type=UserManagementEvent.Y` is passed to the repository (all call sites enumerated above); none
  of these call sites compute or read a retention value today, so introducing a new retention lookup
  keyed by these same constants has no existing reader to break — it would be a net-new consumer, not a
  changed one.

### Architecture and Layers Affected

- **Config layer**: `src/codemie/configs/config.py` (`Settings` class) — new/changed scalar and
  (speculatively, see Risk Indicators) structured retention settings; `ACTIVITY_EVENTS_ENABLED` default flip.
- **Repository layer**: `src/codemie/service/activity/activity_repository.py` — `delete_older_than`
  (per-domain filtering/reporting), `insert`/`async_insert` exception handling (metric + enriched log).
- **Scheduling/lifespan layer**: `src/codemie/rest_api/main.py` — `_setup_activity_events_retention_scheduler`
  (per-domain purge invocation and log line).
- **Observability layer**: new counter construction, most likely following the
  `hosted_applications/observability.py` injectable-meter pattern rather than `base_monitoring_service.py`'s
  `send_count_metric`, given the user_id-cardinality mismatch flagged above.
- **Domain/model layer**: `activity_models.py` (`ActivityDomain`, `UserManagementEvent`) — read, not
  necessarily changed, by whichever layer implements the per-group/per-action retention lookup.

### Integration Points

- Internal: scheduler (`main.py`) → repository (`activity_repository.py`) → Postgres (`ActivityEvent`
  table via `PostgresClient.get_engine()`); `async_leader_lock` (`codemie.utils.leader_lock`) coordinates
  multi-pod scheduling, reused unchanged from the existing marketplace-audit precedent.
- External: Prometheus scrape target at `PROMETHEUS_METRICS_HOST:PROMETHEUS_METRICS_PORT` (default
  `0.0.0.0:9091`), served by a standalone `prometheus_client.make_asgi_app()` Uvicorn server, independent
  of the main FastAPI app's port.

### Patterns and Conventions

- Repository ABC + single SQL implementation + module-level singleton instance
  (`activity_event_repository: ActivityEventRepository = SQLActivityEventRepository()`,
  `activity_repository.py:597`) — the established DI/registry shape for this domain.
- Injectable-`meter` constructor parameter + `@lru_cache(maxsize=1)` singleton accessor
  (`hosted_applications/observability.py`) is the established pattern for OTel counters that must be
  testable with `InMemoryMetricReader` without touching the global `metrics.get_meter_provider()`.
- Daily APScheduler job + `async_leader_lock` + log-and-continue on failure is the established pattern for
  retention/reaper jobs (`_setup_activity_events_retention_scheduler`,
  `_setup_marketplace_audit_retention_scheduler`, `_setup_marketplace_audit_reaper_scheduler`), documented
  explicitly as mirrored in `test_audit_retention_job.py:15-22`'s module docstring.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`AGENTS.md` at the repo root points to `.ai-run/guides/` as the source of truth; the task did not ask for
a guide-category deep read beyond what Steps 0-2 already covered via source. Relevant guides by category
(not re-read in full here, listed for traceability): `.ai-run/guides/data/repository-patterns.md`
(repository layer conventions), `.ai-run/guides/development/configuration-patterns.md` (config/env
conventions), `.ai-run/guides/development/logging-patterns.md` (safe contextual logging — relevant to the
enriched error log's "never attributes/email/display name" constraint).

### Architectural Decisions
No standalone ADR file found for activity-events retention; the closest recorded design rationale lives
inline: the repository module docstring (`activity_repository.py:17-19`, swallow-vs-strict rationale) and
the `test_audit_retention_job.py` module docstring (`lines 15-27`, scheduler-pattern rationale pointing
back at `_setup_activity_events_retention_scheduler` as "the existing precedent").

### Derived Conventions
Config settings for retention are scalar `int` fields with a documented sentinel meaning (0 = off or 0 =
forever, varies by setting, always explained in an adjacent comment); cross-setting validation uses a
`model_validator(mode="after")` on the `Settings` class (`config.py:1223-1226` is the only example found).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/activity/test_activity_repository.py` — swallow vs strict behavior for
  `insert`/`insert_strict`/`async_insert`/`async_insert_strict` when enabled/disabled, including
  `test_insert_strict_reraises_flush_failure_while_insert_swallows_it` (line 138) and
  `test_async_insert_propagates_callers_flush_failure` (line 240) — these pin exactly the swallow/propagate
  contract this story must not break.
- `tests/codemie/service/activity/test_activity_repository_sqlite.py` — `test_insert_swallows_event_row_failure_and_caller_commits`
  (line 78) against a real SQLite engine; no assertion today about any counter or enriched log fields.
- `tests/codemie/service/activity/test_activity_event_service.py` and
  `tests/codemie/rest_api/routers/test_project_activity_events_router.py` — both explicitly toggle
  `ACTIVITY_EVENTS_ENABLED` per test (see Task Statements above).
- `tests/codemie/service/marketplace_management/test_audit_retention_job.py` — the leader-lock + single-event-loop
  scheduler test pattern (`_run_one_purge` helper, lines 62-80) this story's new/changed scheduler tests
  would most directly mirror.
- `tests/codemie/service/hosted_applications/test_observability.py` — the `InMemoryMetricReader` +
  injectable-`meter` counter-assertion pattern (lines 22-60) this story's new counter tests would most
  directly mirror.

### Testing Framework and Patterns
`pytest` with `pytest.mark.asyncio` for async paths; `monkeypatch`/`unittest.mock.patch.object` for config
toggles; a hand-rolled `RecordingSession`/`_Session` fake session object pattern in permission-service
tests (`test_named_grant_service.py`) rather than a shared fixture; SQLite-backed integration tests
alongside pure-mock unit tests for the same repository (`test_activity_repository.py` vs
`test_activity_repository_sqlite.py`).

### Coverage Gaps
- No existing test exercises `delete_older_than` directly (repository-level), nor any per-domain purge
  reporting (because the feature doesn't exist yet) — confirmed by searching `delete_older_than|retention`
  across `tests/codemie/service/activity/`, zero matches.
- No existing test exercises a counter or enriched-log assertion on `insert`/`async_insert` failure (the
  two existing failure tests above assert only that the caller's write survives, not the log content or
  any metric).
- No existing config test validates a per-group/per-action retention mapping (none exists yet); the
  nearest analog, `test_env_example.py`, only guards the flat key-set, not value shapes.

---

## 5. Configuration and Environment

### Environment Variables
- `ACTIVITY_EVENTS_ENABLED` (bool, default `False` today, pydantic-settings env var of the same name) —
  not in `.env.example`'s `REQUIRED_KEYS`.
- `ACTIVITY_EVENTS_RETENTION_DAYS` (int, default `90`) — not in `.env.example`'s `REQUIRED_KEYS`.
- Sibling retention env vars for comparison: `MARKETPLACE_AUDIT_RETENTION_DAYS` (default `0`),
  `CLI_ANALYTICS_RAW_RETENTION_DAYS`/`CLI_ANALYTICS_ROLLUP_RETENTION_DAYS`/`CLI_ANALYTICS_SESSION_RETENTION_DAYS`,
  `IDP_USER_SNAPSHOT_IDENTITY_RETENTION_DAYS` — none in `REQUIRED_KEYS` either.
- `PROMETHEUS_ENABLED` (default `False`), `PROMETHEUS_ENDPOINT` (default `/metrics`),
  `PROMETHEUS_METRICS_HOST` (default `0.0.0.0`), `PROMETHEUS_METRICS_PORT` (default `9091`).

### Configuration Files
- `src/codemie/configs/config.py` — the single `Settings` (pydantic-settings) class holding every
  env-backed value above.
- `.env.example` — governed by the exact-key-set test (`test_env_example.py`); confirmed no retention or
  Prometheus key from this domain is present, and the test will fail if any new key is added.

### Feature Flags and Deployment Concerns
`ACTIVITY_EVENTS_ENABLED` and `PROMETHEUS_ENABLED` are the two feature-flag-shaped toggles in this domain.
No Dockerfile/CI reference to `ACTIVITY_EVENTS_*` or the Prometheus port was searched for beyond
`config.py`/`main.py` (out of scope for a config-only, no-migration change per AC12).

---

## 6. Risk Indicators

- Per-group/per-action retention needs a new settings shape (likely dict-valued, keyed by `ActivityDomain`
  and/or event_type) with **no existing precedent** in `config.py` — every retention setting found today
  is a scalar int (see Decisions Already in the Code). Speculative: this is the single largest novelty
  surface in the story; how such a setting is declared, defaulted, and kept out of `.env.example` while
  staying "config, not hardcoded" (AC12) is an open design question, not a solved pattern.
- The per-domain purge index (`ix_activity_events_domain_created_at`) covers domain-level filtering but
  **no index covers `event_type` or `(event_type, created_at)`** — a per-action override for
  `user.login`/`user.logout` inside the 7-year `user_management` domain would filter on `event_type` within
  that domain without a dedicated composite index backing it.
- `insert`/`async_insert` are a **shared swallow path across all domains** (50+ call sites, 10+ files); a
  domain-conditional metric/log addition inside `activity_repository.py` must not regress the swallow
  guarantee or the flush-before-try ordering for any of the non-budget domains that pass through the same
  code.
- `send_count_metric` (`base_monitoring_service.py`) — the codebase's general-purpose metric helper — bakes
  in an unbounded-cardinality `user_id` label (see Existing Implementations); using it as-is for the new
  budget-save-failure counter would be the wrong fit per the ticket's own flag, pointing instead at the
  `hosted_applications/observability.py` injectable-meter pattern.
- Backward-compat statement keeps `ACTIVITY_EVENTS_RETENTION_DAYS <= 0` as the master "purge fully off"
  switch in place (see Task Statements Checked Against the Code) — its only consumer
  (`_setup_activity_events_retention_scheduler`) has no other reader, so the risk of this constraint is low,
  but any new per-group retention logic must still be gated behind this same early-return.
- `codemie-ui` dependency on the changed API shape (`recording_enabled`, any new purge-summary or
  per-domain-count field) is **unverified** — the UI code is not present in this checkout to check against.
- No existing test exercises `delete_older_than` or any insert-failure metric/log content (see Coverage
  Gaps) — any change here starts from zero regression coverage on the exact surfaces the story touches.

---

## 7. Summary for Complexity Assessment

The change touches four layers: config (`config.py`, new retention settings + one default flip), repository
(`activity_repository.py`, `delete_older_than` per-domain reporting + `insert`/`async_insert` failure-path
metric/log), scheduling (`main.py`'s `_setup_activity_events_retention_scheduler`, per-domain purge
invocation and logging), and observability (a new Prometheus counter, most plausibly following the
`hosted_applications/observability.py` injectable-meter pattern rather than the cardinality-unsafe
`send_count_metric`). Every file and line the ticket named was independently re-verified against the
current branch and matches exactly — no drift was found between the morning's plan-mode research and the
source as it stands now, including the swallow-path log lines, the scheduler's lock id and cron, the
Prometheus-only/OTLP-traces-only metrics split, and the D9 strict-only boundary for named grants and share
links.

Technical novelty is concentrated in one place: there is no existing dict-valued or per-domain-keyed
setting in `config.py`, so the retention-by-group (and narrower per-action override) mechanism has no
in-repo precedent to follow, unlike the metric (which has a clean template) and the scheduler (which has
two prior working examples). Test coverage posture is thin exactly where the story changes behavior:
`delete_older_than` has no direct test today, and the two existing insert-failure tests assert only that
the caller's write survives, not any log/metric content — both are net-new test surfaces, not
modifications of passing assertions. Key risk factors are the missing `event_type`-covering index for a
per-action retention override, the shared-swallow-path blast radius across every non-budget domain, and
the unverified `codemie-ui` contract dependency on any new API-visible field.

---

## 8. External References

None named by the task. The ticket references its own JIRA attachments ("this morning's plan-mode
research," "the ticket's own attachments") but gives no path or URL to them in `task_context`; all facts
in this document were re-verified directly against the current source tree instead.
