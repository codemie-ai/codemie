# EPMCDME-14330 Audit Durability and Retention — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make activity-event retention domain-aware (with a login/logout override), make the nightly purge's log per-domain, give `budget_management` save failures a Prometheus counter + enriched log, and turn recording on by default.

**Architecture:** Relocate the domain/event-type constant classes to the already-leaf `activity_taxonomy.py` so `config.py` can import them directly with no import cycle; add two sparse dict-valued retention settings there; a small new policy module resolves per-domain/per-event-type cutoffs with scalar fallback; `delete_older_than` and its one scheduler caller become per-domain/per-override aware; a new injectable-meter observability module (mirroring `hosted_applications/observability.py`) adds a `budget_management`-only failure counter, wired into the existing `insert`/`async_insert` except blocks without disturbing their swallow/flush ordering.

**Tech Stack:** Python, SQLModel/SQLAlchemy, pydantic-settings, OpenTelemetry (Prometheus reader), pytest/pytest-asyncio.

**Spec:** `docs/superpowers/tasks/2026-11-24-epmcdme-14330-audit-durability-and-retention/spec.md`

## Global Constraints

- No DB migration, no new or changed index — purge relies solely on the existing `ix_activity_events_domain_created_at (domain, created_at)`.
- No change to `codemie-ui`.
- No change to `*_many_strict` write paths (`named_grant_service.py`, `share_link_service.py`).
- No counter or enriched log for save failures in any domain other than `budget_management`.
- No change to the swallow-vs-strict exception contract, the flush-before-try ordering (`activity_repository.py:239-240,272`), or the global `ACTIVITY_EVENTS_RETENTION_DAYS <= 0` master off-switch (`main.py:821-822`).
- No new keys in `.env.example` (`test_env_example.py`'s `REQUIRED_KEYS` stays unchanged).
- No OTLP metrics path — Prometheus only, following the injectable-`meter` pattern in `hosted_applications/observability.py`, not `base_monitoring_service.py`'s `send_count_metric`.
- The enriched budget-failure log carries domain, event_type, actor_id, entity_type, entity_id, exception class/message — **never** attributes, email, or display name.
- The new counter's attributes are `domain` + `event_type` only — never `actor_id`/`entity_id` as labels.
- Commit per task using the repository's existing convention (see prior commits on this branch); no new commit-message format is introduced by this plan.

## Review Focus

- A fault inside the new counter/log code itself (e.g. a transient metrics-registry error) while handling a `budget_management` save failure must not escape `insert`/`async_insert` — the business write must still commit (AR-2; Task 5).
- A failed save in a non-`budget_management` domain must get only the pre-existing two-field log line — no counter, no enriched fields (D10/AC4; Task 5).
- An explicit `0` in either new retention dict means "keep that one group/action forever," independent of the global `ACTIVITY_EVENTS_RETENTION_DAYS <= 0` master switch, and is never implied by an absent key (Design "Retention settings shape"; Task 4).
- An unknown domain key in `ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN` or an event_type key not in `EVENT_TAXONOMY` in `ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE` must fail `Config()` construction, not pass silently (Design "Validation"; Task 2).
- A row covered by the `user.login`/`user.logout` override must not also be deleted (double-counted) by `user_management`'s own domain-cutoff delete — the remainder delete must exclude override-covered event_types (AC2/AC3; Task 4).

---

### Task 1: Relocate domain/event-type constants into `activity_taxonomy.py`

**Files:**
- Modify: `src/codemie/service/activity/activity_taxonomy.py` (insert the 8 class bodies verbatim before `EVENT_TAXONOMY`; update module docstring)
- Modify: `src/codemie/service/activity/activity_models.py:28-132` (replace the 8 class bodies with a re-export import alongside the existing `EVENT_TAXONOMY` import)
- Test: `tests/codemie/service/activity/test_activity_taxonomy.py` (new)

**Interfaces:**
- Produces: `codemie.service.activity.activity_taxonomy.{ActivityDomain, ActivityEntityType, MarketplaceModerationEvent, ProjectManagementEvent, AssistantEvent, CustomerConfigEvent, UserManagementEvent, BudgetManagementEvent}` — identical attribute names/values to today; `activity_models` re-exports the same objects (`is`-identical), so every existing `from codemie.service.activity.activity_models import ActivityDomain`-style call site keeps working unchanged.

**Test-first: yes — a test importing `ActivityDomain`/`UserManagementEvent` from `activity_taxonomy` fails today with `ImportError` (the names don't exist there yet).**

- [ ] **Step 1: Write the failing test**

```python
from codemie.service.activity.activity_taxonomy import ActivityDomain, UserManagementEvent
from codemie.service.activity.activity_models import (
    ActivityDomain as ModelActivityDomain,
    UserManagementEvent as ModelUserManagementEvent,
)

def test_taxonomy_is_the_source_and_models_reexports_the_same_objects():
    assert ActivityDomain is ModelActivityDomain
    assert UserManagementEvent is ModelUserManagementEvent
    assert ActivityDomain.BUDGET_MANAGEMENT == "budget_management"
    assert UserManagementEvent.USER_LOGIN == "user.login"
    assert UserManagementEvent.USER_LOGOUT == "user.logout"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/codemie/service/activity/test_activity_taxonomy.py -v`
Expected: FAIL with `ImportError: cannot import name 'ActivityDomain' from 'codemie.service.activity.activity_taxonomy'`

- [ ] **Step 3: Move the 8 classes and re-export**

Move `ActivityDomain`, `ActivityEntityType`, `MarketplaceModerationEvent`, `ProjectManagementEvent`, `AssistantEvent`, `CustomerConfigEvent`, `UserManagementEvent`, `BudgetManagementEvent` (`activity_models.py:36-132`) verbatim into `activity_taxonomy.py`, placed before `EVENT_TAXONOMY` (whose comments already group entries by these class names). In `activity_models.py`, replace lines 36-132 with an import of all 8 names from `activity_taxonomy` added to the existing `EVENT_TAXONOMY` import at line 29. Update `activity_taxonomy.py`'s module docstring to also name it as the home of these constant classes (not only the label/category table).

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/codemie/service/activity/test_activity_taxonomy.py -v`
Expected: PASS

- [ ] **Step 5: Run the existing activity test suite to confirm no call site broke**

Run: `pytest tests/codemie/service/activity/ -v`
Expected: PASS (all existing imports of these 8 names from `activity_models` still resolve)

- [ ] **Step 6: Commit**

---

### Task 2: Per-domain/per-event-type retention settings in `config.py`, and the `ACTIVITY_EVENTS_ENABLED` default flip

**Files:**
- Modify: `src/codemie/configs/config.py:454-455` (flip `ACTIVITY_EVENTS_ENABLED` default to `True`; add the two new dict fields; add the `ActivityDomain`/`UserManagementEvent`/`EVENT_TAXONOMY` import from `activity_taxonomy`)
- Modify: `src/codemie/configs/config.py` (extend the `model_validator(mode="after")` already at `:1221-1226`, or add a sibling one, to validate both new dicts)
- Test: `tests/codemie/configs/test_activity_events_retention_config.py` (new)

**Interfaces:**
- Produces: `config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN: dict[str, int]`, `config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE: dict[str, int]`, `config.ACTIVITY_EVENTS_ENABLED` now defaulting `True`. Consumed by Task 3's `activity_retention_policy` module.

**Test-first: yes — defaults/validation assertions fail today because the two fields don't exist and the default is still `False`.**

- [ ] **Step 1: Write the failing tests**

```python
import pytest
from pydantic import ValidationError
from codemie.configs.config import Config

def test_activity_events_defaults_match_spec():
    c = Config(_env_file=None)
    assert c.ACTIVITY_EVENTS_ENABLED is True
    assert c.ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN == {
        "budget_management": 2555, "user_management": 2555, "project_management": 2555,
    }
    assert c.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE == {"user.login": 90, "user.logout": 90}

def test_rejects_unknown_domain_key():
    with pytest.raises(ValidationError):
        Config(ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN={"not_a_domain": 10})

def test_rejects_unknown_event_type_key():
    with pytest.raises(ValidationError):
        Config(ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE={"not.an.event": 10})

def test_rejects_negative_value_in_either_map():
    with pytest.raises(ValidationError):
        Config(ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN={"budget_management": -1})

def test_zero_is_a_valid_keep_forever_entry():
    c = Config(ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE={"user.login": 0})
    assert c.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE["user.login"] == 0
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/codemie/configs/test_activity_events_retention_config.py -v`
Expected: FAIL (`AttributeError`/default still `False`)

- [ ] **Step 3: Implement the two fields and the validator**

Add near `config.py:454-455`, importing `from codemie.service.activity.activity_taxonomy import ActivityDomain, UserManagementEvent, EVENT_TAXONOMY`:

```python
ACTIVITY_EVENTS_ENABLED: bool = True
ACTIVITY_EVENTS_RETENTION_DAYS: int = 90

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

Extend the `model_validator(mode="after")` at `config.py:1221-1226` (or add a new one next to it) to raise `ValueError` when: any value in either dict is negative; any `ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN` key is not one of `ActivityDomain`'s 7 values (build the valid set from `vars(ActivityDomain)`, not a hand-typed literal); any `ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE` key is not a key of `EVENT_TAXONOMY`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/codemie/configs/test_activity_events_retention_config.py -v`
Expected: PASS

- [ ] **Step 5: Run `test_env_example.py` to confirm no new required key was introduced**

Run: `pytest tests/codemie/configs/test_env_example.py -v`
Expected: PASS unchanged

- [ ] **Step 6: Commit**

---

### Task 3: `activity_retention_policy` lookup module

**Files:**
- Create: `src/codemie/service/activity/activity_retention_policy.py`
- Test: `tests/codemie/service/activity/test_activity_retention_policy.py` (new)

**Interfaces:**
- Consumes: `config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN`, `config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE`, `config.ACTIVITY_EVENTS_RETENTION_DAYS` (Task 2).
- Produces: `resolve_domain_cutoff_days(domain: str) -> int`, `resolve_event_type_cutoff_days(event_type: str) -> int` — consumed by Task 4's `delete_older_than`.

**Test-first: yes — the module and its two functions don't exist yet, so any test against them fails on import.**

- [ ] **Step 1: Write the failing tests**

```python
from unittest.mock import patch
from codemie.service.activity.activity_retention_policy import (
    resolve_domain_cutoff_days, resolve_event_type_cutoff_days,
)

def test_mapped_domain_returns_its_override():
    with patch("codemie.configs.config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {"budget_management": 2555}):
        assert resolve_domain_cutoff_days("budget_management") == 2555

def test_unmapped_domain_falls_back_to_the_scalar_default():
    with patch("codemie.configs.config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {}), \
         patch("codemie.configs.config.ACTIVITY_EVENTS_RETENTION_DAYS", 90):
        assert resolve_domain_cutoff_days("marketplace") == 90

def test_unmapped_event_type_falls_back_to_the_scalar_default():
    with patch("codemie.configs.config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE", {}), \
         patch("codemie.configs.config.ACTIVITY_EVENTS_RETENTION_DAYS", 90):
        assert resolve_event_type_cutoff_days("user.created") == 90
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/codemie/service/activity/test_activity_retention_policy.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement the module**

```python
from __future__ import annotations

from codemie.configs import config


def resolve_domain_cutoff_days(domain: str) -> int:
    return config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN.get(domain, config.ACTIVITY_EVENTS_RETENTION_DAYS)


def resolve_event_type_cutoff_days(event_type: str) -> int:
    return config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE.get(event_type, config.ACTIVITY_EVENTS_RETENTION_DAYS)
```

No validation here — `config.py`'s own validator (Task 2) is the only place domain/event-type keys are checked; these two functions only read already-validated values.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/codemie/service/activity/test_activity_retention_policy.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

---

### Task 4: Per-domain/per-override purge in `delete_older_than`, and the scheduler's per-domain log line

**Files:**
- Modify: `src/codemie/service/activity/activity_repository.py:187-188` (abstract `delete_older_than` signature)
- Modify: `src/codemie/service/activity/activity_repository.py:591-594` (implementation)
- Modify: `src/codemie/rest_api/main.py:842-854` (`_do_purge`'s cutoff computation and the post-purge log line)
- Test: `tests/codemie/service/activity/test_activity_repository_sqlite.py` (extend; real-engine coverage for a per-domain/per-override DELETE)

**Interfaces:**
- Consumes: `activity_retention_policy.resolve_domain_cutoff_days`, `resolve_event_type_cutoff_days` (Task 3); `ActivityDomain`, `UserManagementEvent`, `BudgetManagementEvent`, `ProjectManagementEvent`, `CustomerConfigEvent`, `AssistantEvent`, `MarketplaceModerationEvent` (re-exported from `activity_models`, Task 1).
- Produces: `delete_older_than(self, now: datetime, session: Session) -> dict[str, int]` — `now` stays caller-supplied (computed in `main.py` exactly as today's `cutoff` was), so "where is now decided" is unchanged from today, just pushed one level: `main.py` now passes `now` itself instead of a pre-subtracted `cutoff`, and the repository derives each domain's/override's own cutoff from it. Returned dict is keyed by domain name, with an override's count keyed by its own event_type string (e.g. `{"budget_management": 12, "user_management": 3, "user.login": 40, "user.logout": 55}`).

**Test-first: yes — a real-SQLite test seeding rows across two domains and a login/logout override, asserting the returned dict's per-key counts and that override rows aren't double-deleted by the domain remainder, fails against today's single-`int`-returning implementation.**

- [ ] **Step 1: Write the failing test** in `test_activity_repository_sqlite.py`: seed rows for `user_management` (`user.created`, old), `user_management` (`user.login`, old-but-within-7y-domain-cutoff yet past the 90-day override), and `budget_management` (old); call `delete_older_than(now, session)`; assert the returned dict has `"user.login"` and `"user_management"` as separate keys with the override-only count under `"user.login"` and the non-override remainder under `"user_management"`, and that a second call deletes nothing further (no double counting).

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/codemie/service/activity/test_activity_repository_sqlite.py -v`
Expected: FAIL (`TypeError`: `delete_older_than` still returns an `int` and takes a `cutoff`, not `now`)

- [ ] **Step 3: Implement the new `delete_older_than`**

Change the abstract signature at `:187-188` to `delete_older_than(self, now: datetime, session: Session) -> dict[str, int]`. Rewrite the implementation at `:591-594`:
1. For each `(event_type, days)` in `config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE.items()`: look up the event_type's owning domain (build a small local `event_type -> domain` map from the imported event classes, e.g. `UserManagementEvent` values map to `ActivityDomain.USER_MANAGEMENT`); if `days == 0`, record `0` and skip; otherwise `DELETE WHERE domain = <that domain> AND event_type = event_type AND created_at < now - timedelta(days=days)`, recording `result.rowcount` under the `event_type` key.
2. For each of the 7 `ActivityDomain` values: resolve `days = resolve_domain_cutoff_days(domain)`; if `0`, record `0` and skip; otherwise `DELETE WHERE domain = domain AND created_at < now - timedelta(days=days) AND event_type NOT IN (<override event_types belonging to this domain, from step 1>)` (omit the `NOT IN` clause entirely when none apply), recording `result.rowcount` under the `domain` key.
3. Return the combined dict.

Update `main.py`'s `_do_purge` (`:842-847`) to compute `now = datetime.now(timezone.utc)` and call `activity_event_repository.delete_older_than(now, session)`, and the log line at `:851-854` to render the returned dict (e.g. `f"[activity_events] retention purge: {counts} (as of {now.date()})"`) instead of a single `deleted` int.

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/codemie/service/activity/test_activity_repository_sqlite.py -v`
Expected: PASS

- [ ] **Step 5: Run the full activity test suite plus the marketplace scheduler-pattern tests for a sanity check on the scheduler wiring**

Run: `pytest tests/codemie/service/activity/ tests/codemie/service/marketplace_management/test_audit_retention_job.py -v`
Expected: PASS

- [ ] **Step 6: Commit**

---

### Task 5: Budget-management failure counter + enriched log

**Files:**
- Create: `src/codemie/service/activity/activity_observability.py`
- Modify: `src/codemie/service/activity/activity_repository.py:253-257` (`insert`'s except block)
- Modify: `src/codemie/service/activity/activity_repository.py:285-289` (`async_insert`'s except block)
- Test: `tests/codemie/service/activity/test_activity_observability.py` (new)
- Test: `tests/codemie/service/activity/test_activity_repository.py` (extend)

**Interfaces:**
- Produces: `ActivityEventMonitoring(meter=None)` with `.record_save_failure(domain: str, event_type: str) -> None`, and a module-level `@lru_cache(maxsize=1)` singleton accessor `activity_event_monitoring()` — mirrors `hosted_applications/observability.py`'s `HostedRequestMonitoring`/`hosted_request_monitoring()` shape exactly, so it is testable via `InMemoryMetricReader` the same way.

**Test-first: yes — no counter exists today; a failure on a `budget_management` insert produces no metric and no enriched log field, which the new tests assert and today's code fails.**

- [ ] **Step 1: Write the failing observability test**

```python
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from codemie.service.activity.activity_observability import ActivityEventMonitoring

def test_failure_counter_carries_only_domain_and_event_type():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monitoring = ActivityEventMonitoring(meter=provider.get_meter("activity-test"))
    monitoring.record_save_failure("budget_management", "budget.created")
    points = next(
        m.data.data_points
        for r in reader.get_metrics_data().resource_metrics
        for s in r.scope_metrics
        for m in s.metrics
        if m.name == "activity_events_save_failures"
    )
    assert points[0].attributes == {"domain": "budget_management", "event_type": "budget.created"}
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/codemie/service/activity/test_activity_observability.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `activity_observability.py`**

```python
from __future__ import annotations

from functools import lru_cache
from opentelemetry import metrics


class ActivityEventMonitoring:
    def __init__(self, meter=None):
        meter = meter or metrics.get_meter("codemie-business-metrics")
        self.save_failures = meter.create_counter(
            "activity_events_save_failures",
            description="Audit-event save failures, by domain and event_type (budget_management only)",
        )

    def record_save_failure(self, domain: str, event_type: str) -> None:
        self.save_failures.add(1, {"domain": domain, "event_type": event_type})


@lru_cache(maxsize=1)
def activity_event_monitoring() -> ActivityEventMonitoring:
    return ActivityEventMonitoring()
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/codemie/service/activity/test_activity_observability.py -v`
Expected: PASS

- [ ] **Step 5: Write the failing repository tests** in `test_activity_repository.py`: (a) force an `insert`/`async_insert` failure for a `budget_management` event and assert the logged message now contains `actor_id`, `entity_type`, `entity_id`, and the exception class name, in addition to the existing `domain`/`event_type` fields; (b) force the same failure for a non-`budget_management` domain and assert the log still contains only `domain`+`event_type` (no enriched fields); (c) monkeypatch `activity_event_monitoring()` to return a fake whose `record_save_failure` itself raises, force a `budget_management` failure, and assert `insert`/`async_insert` still returns `None` without raising (AR-2) — the business write (asserted via the caller's own flush/commit continuing) is unaffected.

- [ ] **Step 6: Run tests to verify they fail**

Run: `pytest tests/codemie/service/activity/test_activity_repository.py -v`
Expected: FAIL (today's log has no enriched fields; no counter call exists to monkeypatch)

- [ ] **Step 7: Wire the counter and enriched log into `insert`/`async_insert`**

In each except block (`:253-257` and `:285-289`), after the existing swallow logic and without reordering `:239-240`/`272`, build the log message conditionally and keep a single `logger.error(...)` call (do not add a second log statement):

```python
message = f"[activity_events] insert failed domain={event.domain!r} event_type={event.event_type!r}: {exc}"
if event.domain == ActivityDomain.BUDGET_MANAGEMENT:
    with contextlib.suppress(Exception):
        activity_event_monitoring().record_save_failure(event.domain, event.event_type)
        message = (
            f"[activity_events] insert failed domain={event.domain!r} event_type={event.event_type!r} "
            f"actor_id={event.actor_id!r} entity_type={event.entity_type!r} entity_id={event.entity_id!r} "
            f"exception_class={type(exc).__name__!r}: {exc}"
        )
logger.error(message)
return None
```

(Mirror the same shape in `async_insert`, with its own `async_insert failed` message prefix.) Add `import contextlib` and the `ActivityDomain` import (re-exported from `activity_models`, already imported in this file) at the top of `activity_repository.py`. Never include `attributes`, `actor_email`, or `actor_name` in the message.

- [ ] **Step 8: Run tests to verify they pass**

Run: `pytest tests/codemie/service/activity/test_activity_repository.py tests/codemie/service/activity/test_activity_observability.py -v`
Expected: PASS

- [ ] **Step 9: Run the full activity suite to confirm the existing swallow/propagate pins still hold**

Run: `pytest tests/codemie/service/activity/ -v`
Expected: PASS, including `test_insert_strict_reraises_flush_failure_while_insert_swallows_it` and `test_async_insert_propagates_callers_flush_failure` unchanged

- [ ] **Step 10: Commit**

---

## Negative-constraint pass

- No DB migration / no new index: honored — Task 4's `delete_older_than` rewrite filters only on `domain`, `event_type`, and `created_at`, columns already covered by `ix_activity_events_domain_created_at`; no task adds a migration or an index.
- No `codemie-ui` change: honored — no task touches any UI code or changes the JSON shape of an existing API field; `recording_enabled` is unverified-but-unchanged (Task 2 doesn't touch its read path).
- No change to `*_many_strict` / D9: honored — no task modifies `insert_strict`, `async_insert_strict`, `insert_many_strict`, `async_insert_many_strict`, `named_grant_service.py`, or `share_link_service.py`.
- No counter/enriched log for non-budget domains / D10: honored — Task 5 gates both the counter call and the enriched-message branch on `event.domain == ActivityDomain.BUDGET_MANAGEMENT`; Step 5(b)'s test pins this directly.
- No change to the swallow contract or the flush-before-try ordering: honored — Task 5 nests its new code inside the existing `except` block, after the existing `logger.error`'s position in the control flow, without touching `:239-240`/`272`; Step 9 reruns the two tests that pin this.
- No new `.env.example` keys: honored — Task 2 adds no entry to `.env.example`; Step 5 of Task 2 reruns `test_env_example.py` to confirm.
- No OTLP metrics path: honored — Task 5's module only calls `metrics.get_meter(...)` (the existing Prometheus-bridged meter provider), matching `hosted_applications/observability.py`; no OTLP exporter is introduced.
- Enriched log never carries attributes/email/display name: honored — Task 5's message template lists only `domain`, `event_type`, `actor_id`, `entity_type`, `entity_id`, and the exception class/message; Step 7 states this exclusion explicitly.
- Counter never carries `actor_id`/`entity_id` as a label: honored — Task 5's `record_save_failure(domain, event_type)` signature has no parameter for either.
