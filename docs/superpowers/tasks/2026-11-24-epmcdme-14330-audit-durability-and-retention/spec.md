# Spec — EPMCDME-14330: Audit Durability and Retention

## Intent

The activity-events audit trail (`src/codemie/service/activity/`) currently loses data three ways:
recording is off by default, one global nightly purge deletes everything older than 90 days
regardless of which domain it belongs to, and a failed audit-row save is silently swallowed with a
thin log and no counter. This change makes retention domain-aware (with a narrower per-action
exception for login/logout), makes the purge's own log line auditable per domain, and gives
budget-management save failures — the domain with the clearest compliance/financial stakes — a
Prometheus signal and an enriched log instead of silence. It also turns recording on by default.
Backend only; `codemie-ui` and the DB schema are untouched.

## Acceptance Criteria

1. Retention is computed per `ActivityDomain` (`activity_models.py:36-43`): `budget_management`,
   `user_management`, `project_management` default to 2555 days (7 years); `customer_config`,
   `marketplace`, `assistant`, `hosted_application` default to 90 days.
2. `user.login` and `user.logout` (`UserManagementEvent`, `activity_models.py:103-104`) are purged at
   90 days even though their domain (`user_management`) is 7 years.
3. The nightly purge's log line reports a deletion count per domain (and, within
   `user_management`, the login/logout override count separately from the rest of the domain) —
   not one aggregate total.
4. A failed save (`insert`/`async_insert`, `activity_repository.py:236-289`) to a
   `budget_management`-domain event increments a new Prometheus counter and logs domain, event_type,
   actor_id, entity_type, entity_id, and the exception's class and message — never attributes, email,
   or display name. No other domain's failures get the counter or the enriched log. A successful save
   emits nothing new. The triggering business write still commits — including when the new
   counter/log code itself faults — and the existing swallow (no re-raise) and flush-before-try
   ordering (lines 239-240, 272) are unchanged.
5. `ACTIVITY_EVENTS_ENABLED` (`config.py:454`) defaults to `True`.
6. With `ACTIVITY_EVENTS_ENABLED=False`, nothing is recorded and the API's `recording_enabled` field
   still reports `false` (no behavior change needed — this is existing behavior, verified only).
7. The 7-year/90-day/90-day-override values are configuration, not hardcoded, and this change adds
   no DB migration and no new index.

## Non-goals

- No DB migration, no new or changed index. The purge keeps relying solely on the existing
  `ix_activity_events_domain_created_at (domain, created_at)` index.
- No change to `codemie-ui`.
- No change to the `*_many_strict` write paths (`named_grant_service.py`, `share_link_service.py`) —
  they stay blocking and outside this story (D9).
- No counter or enriched log for save failures in any domain other than `budget_management` (D10).
- No change to the swallow-vs-strict exception contract itself, or to the global
  `ACTIVITY_EVENTS_RETENTION_DAYS <= 0` "purge fully off" master switch (`main.py:821-822`) — it
  remains the sole gate for whether the scheduler runs at all; the new per-domain/per-action settings
  only take effect when it's already on.
- No retroactive recovery of rows already purged under the old global 90-day rule.
- No new keys in `.env.example` — new settings are not added there (`test_env_example.py`'s
  `REQUIRED_KEYS` stays unchanged).
- No OTLP metrics path (D8) — Prometheus only.

## Design

**Retention settings shape.** Two new dict-valued `Settings` fields in `config.py`, both *sparse
overrides* (list only the entries that differ from the existing global default), read from their env
var as a JSON object via pydantic-settings' native dict-field parsing — no custom parser. Defaults
are the real `ActivityDomain`/`UserManagementEvent` class attributes, imported directly from
`codemie.service.activity.activity_taxonomy` — never from `activity_models.py` (see below for why
`activity_taxonomy` is the safe import source):

```python
from codemie.service.activity.activity_taxonomy import ActivityDomain, UserManagementEvent

ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN: dict[str, int] = {
    ActivityDomain.BUDGET_MANAGEMENT: 2555,
    ActivityDomain.USER_MANAGEMENT: 2555,
    ActivityDomain.PROJECT_MANAGEMENT: 2555,
}
ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE: dict[str, int] = {
    UserManagementEvent.USER_LOGIN: 90,
    UserManagementEvent.USER_LOGOUT: 90,
}
```

A domain absent from the first map, or an event_type absent from the second, falls back to the
existing scalar `ACTIVITY_EVENTS_RETENTION_DAYS` (default 90) — so the four unlisted domains need no
entry. An explicit `0` in either map means "keep that one group/action forever" (narrower,
explicit-only — never implied by an absent key); this is independent of the existing
`ACTIVITY_EVENTS_RETENTION_DAYS <= 0` master off-switch, which still disables the scheduler entirely
and is checked first.

**Relocation that makes the import safe, and validation.** `activity_models.py` today imports
`codemie.configs` (`activity_models.py:28`) for its logger, and `codemie/configs/__init__.py` imports
`Config` from `config.py` before the package's own later names are bound (`config.py` instantiates
`Config()` at module scope). Importing `ActivityDomain`/`UserManagementEvent` from `activity_models.py`
into `config.py` would therefore close a cycle — `config.py -> activity_models.py -> codemie.configs
package -> config.py` — crashing every app boot.

`activity_taxonomy.py` has none of that baggage — today it is a true leaf (`from __future__ import
annotations` only) whose `EVENT_TAXONOMY` entries are already grouped by comments naming these same
event classes (`activity_taxonomy.py:28-50`). This change relocates the full definitions of
`ActivityDomain`, `ActivityEntityType`, `MarketplaceModerationEvent`, `ProjectManagementEvent`,
`AssistantEvent`, `CustomerConfigEvent`, `UserManagementEvent`, and `BudgetManagementEvent`
(`activity_models.py:36-132`, verbatim — no change to attribute names or string values) from
`activity_models.py` into `activity_taxonomy.py`, which gains no new imports and remains a true leaf.
`activity_models.py` replaces the local class bodies with a re-export —
`from codemie.service.activity.activity_taxonomy import ActivityDomain, ActivityEntityType,
MarketplaceModerationEvent, ProjectManagementEvent, AssistantEvent, CustomerConfigEvent,
UserManagementEvent, BudgetManagementEvent` — alongside its existing `EVENT_TAXONOMY` import from the
same module. This is a pure re-export: every existing call site that does
`from codemie.service.activity.activity_models import ActivityDomain` (or any of the other seven
names) keeps working unchanged — same import path, same class, same values. No file outside
`activity_models.py`, `activity_taxonomy.py`, and `config.py` needs to change. `activity_taxonomy.py`'s
module docstring is updated to also name it as the home of these constant classes, not only the
label/category lookup table it already describes.

With the real classes now reachable one-way (`config.py -> activity_taxonomy.py`, which imports
nothing from `codemie.configs` or `activity_models.py` and so closes no cycle), validation needs no
split: `config.py` extends its existing `model_validator(mode="after")` (`config.py:1223-1226`) to
check, in one place, that every value in both new dicts is a non-negative int, every domain-map key is
one of the seven `ActivityDomain` values, and every event-type-map key is a key in `EVENT_TAXONOMY`
(`activity_taxonomy.py:27`) — all checked against the directly-imported classes, with no string-literal
mirror to keep in sync by hand. Because `config.py` instantiates `Config()` at module scope
(`config.py:1420`), this validator already runs at import time, before any request is served or the
scheduler is wired — fail-fast with no explicit lifespan call needed.

A separate module, `src/codemie/service/activity/activity_retention_policy.py` — outside `configs/**`,
importing `config` one-way (`config.py` never imports it back) — still exists, but only to expose the
two lookup functions the purge and scheduler use (`resolve_domain_cutoff_days(domain)` and
`resolve_event_type_cutoff_days(event_type)`, below): it reads the already-validated config dicts and
falls back to the scalar default when a key is absent, so the resolved, validated retention values
have exactly one source. It performs no validation of its own — `config.py`'s own validator is now the
only place domain/event-type keys are checked.

**Purge (`delete_older_than` and its scheduler caller).** The repository resolves, per domain, the
applicable cutoff(s) via `activity_retention_policy.resolve_domain_cutoff_days(domain)` and
`resolve_event_type_cutoff_days(event_type)` — the two lookup functions in the module above, which
read the (already-validated) config dicts and fall back to the scalar `ACTIVITY_EVENTS_RETENTION_DAYS`
default when a key is absent. Any event-type overrides that apply within a domain are deleted first
under their own (narrower) cutoff; the remainder of the domain is then deleted under the domain's own
cutoff, excluding rows already covered by an override. The query still filters on `domain` (and, for
an override, also on `event_type`) plus `created_at`, so the existing `(domain, created_at)` index
still narrows every statement to its domain's row range — the `event_type` filter on the login/logout
override runs as a scan only within that already-narrowed range, not the full table. This is an
accepted tradeoff (see Open Risks), not a correctness gap. `delete_older_than` returns a
`dict[str, int]` keyed by domain name, with an override's count keyed by its own event_type string
(e.g. `{"budget_management": 12, "user_management": 3, "user.login": 40, "user.logout": 55}`); the
scheduler's existing single log line (`main.py:851-854`) is extended to render this mapping instead
of one `deleted` int. `delete_older_than` has exactly one caller (`main.py:845`) and no existing test,
so this is a clean signature change.

**Budget-failure counter.** A new observability module follows the injectable-`meter` pattern in
`hosted_applications/observability.py` (constructor `meter=None` → `metrics.get_meter(...)`,
`@lru_cache(maxsize=1)` singleton accessor, tested via `InMemoryMetricReader`) — not
`base_monitoring_service.py`'s `send_count_metric`. The counter's attributes are `domain` and
`event_type` only (both bounded-cardinality, since budget event types are a fixed small set); it
never carries `actor_id` or `entity_id` as a label, to avoid repeating `send_count_metric`'s
unbounded-`user_id`-label mistake. The enriched log line (actor_id, entity_type, entity_id, exception
class/message) is separate from the metric and carries no new cardinality risk since it's a log, not
a label set. The increment and the enriched log call are gated on
`event.domain == ActivityDomain.BUDGET_MANAGEMENT` (a plain comparison inside
`activity_repository.py`, which already imports `activity_models` for its own domain — no cycle here,
unlike `config.py`), and are both wrapped together in their own
`with contextlib.suppress(Exception):` block — mirroring the same pattern already used in
`hosted_applications/observability.py:109-123,151-161` — nested *inside* the existing
`except Exception as exc` block in `insert`/`async_insert`, after the existing swallow/flush ordering
(no reordering of lines 239-240/272). This guarantees a fault inside the new counter/log code itself
(e.g. a transient Prometheus-registry error) can never propagate out of `insert`/`async_insert`: only
the pre-existing two-field swallow log (`activity_repository.py:253-257,285-289`, unchanged) is
guaranteed to run; the new counter and enriched log degrade silently as a pair if either raises.

## Decisions

- Sparse per-domain/per-event-type override dicts (only non-default entries) over an exhaustive
  7-key / N-key map — minimizes config surface and lets a never-overridden domain or action fall
  through to the existing scalar default without restating it.
- Two separate flat dicts (one keyed by domain, one by event_type) over one dict with synthetic
  compound keys (e.g. `"user_management.user.login"`) — simpler env-var JSON shape, and the two
  override kinds (domain-level vs. action-level) have independent validation rules.
- pydantic-settings' built-in JSON-from-env parsing for the two new dict fields over a hand-rolled
  parser — no existing dict-valued `Settings` field needed one, and this adds no new mechanism.
- Relocating the eight domain/event-type constant classes (`ActivityDomain`, `ActivityEntityType`,
  `MarketplaceModerationEvent`, `ProjectManagementEvent`, `AssistantEvent`, `CustomerConfigEvent`,
  `UserManagementEvent`, `BudgetManagementEvent`) from `activity_models.py` into `activity_taxonomy.py`,
  with `activity_models.py` re-exporting them, over keeping them in `activity_models.py` and defaulting
  `config.py`'s new dicts to plain string literals — `activity_taxonomy.py` is a confirmed true leaf
  with no import of `codemie.configs` or `activity_models.py`, so `config.py` can import the real
  classes directly with no cycle, and every existing call site importing these names from
  `activity_models` keeps working unchanged via the re-export — AR-1 (supersedes this spec's prior
  string-literal fix for the same finding).
- `config.py`'s two new dicts default to the real `ActivityDomain`/`UserManagementEvent` class
  attributes, imported directly from `activity_taxonomy.py`, over plain string literals mirrored by
  hand — now that the import carries no cycle, the dict keys get the same type-checked, refactor-safe
  values as every other call site, and nothing needs to be kept in sync manually — AR-1.
- Domain/event-type key membership validation stays inside `config.py`'s own existing
  `model_validator` (extended to also check map keys against the now-directly-imported
  `ActivityDomain`/`UserManagementEvent`/`EVENT_TAXONOMY`) over the prior split into a separate
  `activity_retention_policy` module invoked from the app lifespan — that split existed only to dodge
  the import cycle the string-literal design was avoiding; with the cycle gone, validation collapses
  back to one place and still fails at `Config()`'s module-scope construction time, earlier than
  lifespan startup, with no explicit wiring call needed — AR-1.
- The new counter increment and enriched log are wrapped together in their own
  `contextlib.suppress(Exception)`, nested inside the existing `except` block, over leaving them
  unguarded — a fault in the new observability code must never escape `insert`/`async_insert` and turn
  a swallowed audit-save failure into a business-write failure, which is exactly the guarantee AC4
  exists to protect — AR-2.
- No new composite index; the purge's login/logout override continues to rely on the existing
  `(domain, created_at)` index for domain-level narrowing over adding `(domain, event_type,
  created_at)` — AC7/this story forbids a migration, and the existing index already prunes to the
  domain's row range before the event_type filter runs. Accepted tradeoff, not revisited by this
  rewrite (AR-3).
- Counter attributes limited to `domain` + `event_type` (bounded cardinality) over including
  `actor_id`/`entity_id` as labels — those belong in the log line only, per the cardinality mistake
  already flagged in `send_count_metric`.
- `delete_older_than` returns a `dict[str, int]` keyed by domain name (override rows keyed by their
  event_type) over a list of `(domain, event_type, count)` tuples — minimal shape for the one
  existing call site to build its log line from.
- Explicit `0` in a per-domain/per-action override means "keep forever" for that entry only, never
  implied by an absent key, and is independent of the global `ACTIVITY_EVENTS_RETENTION_DAYS <= 0`
  master off-switch — restates the task's settled backward-compatibility decision in terms of the
  concrete dict shape chosen here.
- Only `budget_management` gets the new counter/enriched log, and the existing
  `ACTIVITY_EVENTS_RETENTION_DAYS <= 0` master switch keeps its current "sole gate for the scheduler"
  framing — both accepted as already-intended per the ticket/plan (D10, backward-compat decision) and
  left unchanged by this rewrite (AR-4, AR-5).

## Open Risks

- The login/logout override delete filters on `event_type` within the `user_management` partition
  without a dedicated covering index; accepted per the no-migration constraint — revisit if query
  plans or row counts at a future scale show it matters.
- `activity_taxonomy.py` remaining a true leaf (no import of `codemie.configs` or `activity_models.py`)
  is now load-bearing for `config.py`'s own import safety, not only `activity_models.py`'s — a future
  edit adding an import to `activity_taxonomy.py` would silently reopen the AR-1 cycle through
  `config.py` as well; worth a code comment at the top of the relocated classes noting this.
- `codemie-ui`'s dependency (if any) on the purge log's shape or `recording_enabled` is unverified —
  out of this story's scope, carried from Stage 1.
- A future `ActivityDomain` addition silently defaults to 90 days unless its author adds an override
  entry — intentional (fail-safe default), but worth a code-comment near the new settings so it isn't
  missed.
- `ACTIVITY_EVENTS_ENABLED`'s default flip (AC5) also arms the previously-dormant purge scheduler
  (`main.py:819` is an earlier, independent gate from the `:821-822` retention-days check) for any
  deployment relying on the bare default — accepted as intended by AC5 itself; no documented
  write/purge-load sizing exists for this, which is unchanged by this rewrite (AR-4).
- Only `budget_management` gets the new failure counter/enriched log; `user_management` and
  `project_management` — also newly elevated to 7-year retention — stay as silent on save-failure as
  today. Accepted scope per D10, unchanged by this rewrite (AR-5).
