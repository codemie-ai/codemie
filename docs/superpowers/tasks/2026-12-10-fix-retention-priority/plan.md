# Fix Activity Events Retention Priority Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Enable activity events retention scheduler when domain or event-type specific policies are active, regardless of global default setting.

**Architecture:** Single-function change to scheduler gating logic in `main.py:820-823`. Check if any retention policy (global, domain-specific, or event-type-specific) has an active cutoff (>0 days) before starting the scheduler. The repository's purge implementation already handles per-domain and per-event-type logic correctly.

**Tech Stack:** Python 3.x, FastAPI, APScheduler, pytest

**Spec:** Requirements provided inline; this implements user clarification that domain and event-type settings should ALWAYS take priority with no master off-switch.

## Global Constraints

- Must preserve existing behavior when no domain or event-type policies exist: scheduler does not start when `ACTIVITY_EVENTS_RETENTION_DAYS <= 0` and no other policies are active.
- 0-day semantics: Per-domain/event-type `0` means "keep this group forever" (skip purge for that group), NOT "inactive policy". Only values `> 0` are active policies.
- Must follow repository's TDD pattern: write failing test first, verify failure, implement, verify pass, commit.
- Commit messages follow repository convention (determined by existing history).

## Review Focus

- Edge case: `ACTIVITY_EVENTS_RETENTION_DAYS <= 0`, empty `ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN`, empty `ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE` → scheduler should NOT start (no active policies).
- Edge case: `ACTIVITY_EVENTS_RETENTION_DAYS <= 0`, all domain/event-type values are `0` → scheduler should NOT start (all "keep forever", no purges to run).
- Edge case: `ACTIVITY_EVENTS_RETENTION_DAYS <= 0`, at least one domain value `> 0` → scheduler SHOULD start.
- Edge case: `ACTIVITY_EVENTS_RETENTION_DAYS <= 0`, at least one event-type value `> 0` → scheduler SHOULD start.
- Backward compatibility: `ACTIVITY_EVENTS_RETENTION_DAYS > 0` → scheduler SHOULD start regardless of domain/event-type maps (existing behavior preserved).

---

### Task 1: Update scheduler gating logic to check domain and event-type policies

**Files:**
- Modify: `src/codemie/rest_api/main.py:820-823`

**Interfaces:**
- Consumes: `config.ACTIVITY_EVENTS_ENABLED` (bool), `config.ACTIVITY_EVENTS_RETENTION_DAYS` (int), `config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN` (dict[str, int]), `config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE` (dict[str, int])
- Produces: `_setup_activity_events_retention_scheduler(app: FastAPI) -> None` with updated gating logic

**Test-first: yes — Failing test for scheduler startup when global default <= 0 but domain policy is active**

- [ ] **Step 1: Write failing test `test_scheduler_starts_when_domain_policy_active_despite_global_disabled`**

Add to `tests/codemie/rest_api/test_activity_events_retention_scheduler.py`:

```python
def test_scheduler_starts_when_domain_policy_active_despite_global_disabled(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scheduler starts when global default <= 0 but at least one domain policy is active (> 0)."""
    from codemie.configs import config
    from codemie.rest_api import main

    monkeypatch.setattr(config, "ACTIVITY_EVENTS_ENABLED", True)
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS", 0)  # Global disabled
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {"budget_management": 90})
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE", {})

    main._setup_activity_events_retention_scheduler(app)
    
    assert hasattr(app.state, "activity_events_retention_scheduler"), \
        "Scheduler should start when domain policy is active"
    app.state.activity_events_retention_scheduler.shutdown(wait=False)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/codemie/rest_api/test_activity_events_retention_scheduler.py::test_scheduler_starts_when_domain_policy_active_despite_global_disabled -v`

Expected: FAIL with assertion error (scheduler not found in app.state)

- [ ] **Step 3: Write failing test `test_scheduler_starts_when_event_type_policy_active_despite_global_disabled`**

Add to same test file:

```python
def test_scheduler_starts_when_event_type_policy_active_despite_global_disabled(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scheduler starts when global default <= 0 but at least one event-type policy is active (> 0)."""
    from codemie.configs import config
    from codemie.rest_api import main

    monkeypatch.setattr(config, "ACTIVITY_EVENTS_ENABLED", True)
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS", -1)  # Global disabled
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {})
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE", {"user.login": 30})

    main._setup_activity_events_retention_scheduler(app)
    
    assert hasattr(app.state, "activity_events_retention_scheduler"), \
        "Scheduler should start when event-type policy is active"
    app.state.activity_events_retention_scheduler.shutdown(wait=False)
```

- [ ] **Step 4: Run test to verify it fails**

Run: `pytest tests/codemie/rest_api/test_activity_events_retention_scheduler.py::test_scheduler_starts_when_event_type_policy_active_despite_global_disabled -v`

Expected: FAIL with assertion error

- [ ] **Step 5: Write failing test `test_scheduler_does_not_start_when_all_policies_inactive`**

Add to same test file:

```python
def test_scheduler_does_not_start_when_all_policies_inactive(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scheduler does not start when global <= 0 and all domain/event-type values are 0 or absent."""
    from codemie.configs import config
    from codemie.rest_api import main

    monkeypatch.setattr(config, "ACTIVITY_EVENTS_ENABLED", True)
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS", 0)
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {"budget_management": 0})
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE", {"user.login": 0})

    main._setup_activity_events_retention_scheduler(app)
    
    assert not hasattr(app.state, "activity_events_retention_scheduler"), \
        "Scheduler should not start when all policies say 'keep forever' (0) or are disabled"
```

- [ ] **Step 6: Run test to verify it fails**

Run: `pytest tests/codemie/rest_api/test_activity_events_retention_scheduler.py::test_scheduler_does_not_start_when_all_policies_inactive -v`

Expected: FAIL (scheduler incorrectly starts because current code doesn't check domain/event-type maps)

- [ ] **Step 7: Implement updated gating logic in `_setup_activity_events_retention_scheduler`**

Replace lines 820-823 in `src/codemie/rest_api/main.py`:

```python
def _setup_activity_events_retention_scheduler(app: FastAPI):
    """Schedule a daily purge of activity events older than ACTIVITY_EVENTS_RETENTION_DAYS."""
    if not config.ACTIVITY_EVENTS_ENABLED:
        return
    
    # Check if any retention policy is active (> 0 days)
    has_active_policy = (
        config.ACTIVITY_EVENTS_RETENTION_DAYS > 0
        or any(days > 0 for days in config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN.values())
        or any(days > 0 for days in config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE.values())
    )
    if not has_active_policy:
        return
```

The rest of the function remains unchanged (lines 825-874).

- [ ] **Step 8: Run all retention scheduler tests to verify they pass**

Run: `pytest tests/codemie/rest_api/test_activity_events_retention_scheduler.py -v`

Expected: All tests PASS, including the three new tests and the three existing tests

- [ ] **Step 9: Verify existing tests still pass**

Run: `pytest tests/codemie/rest_api/test_activity_events_retention_scheduler.py::test_a_non_leader_pod_purges_nothing -v`
Run: `pytest tests/codemie/rest_api/test_activity_events_retention_scheduler.py::test_the_leader_invokes_delete_older_than_and_commits -v`
Run: `pytest tests/codemie/rest_api/test_activity_events_retention_scheduler.py::test_a_failing_purge_does_not_take_the_scheduler_down -v`

Expected: All PASS (existing behavior preserved when global > 0)

- [ ] **Step 10: Commit**

```bash
git add src/codemie/rest_api/main.py tests/codemie/rest_api/test_activity_events_retention_scheduler.py
git commit -m "fix: allow domain/event-type retention policies when global default disabled

Enable activity events retention scheduler when domain or event-type
specific policies have active (>0) retention periods, regardless of
ACTIVITY_EVENTS_RETENTION_DAYS setting. Preserves backward compatibility:
scheduler still doesn't start when all policies are inactive.

EPMCDME-14330"
```

---

## Negative Constraints Check

**Requirement**: "Domain and event-type settings should ALWAYS take priority with no master off-switch."

**Honored by**: Task 1 removes the master off-switch by checking all three config sources. The global default is now one of three peers, not a gate on the others.

**No task violates it**: The change preserves global default as a valid way to enable the scheduler (when > 0), but it no longer blocks domain/event-type policies from activating the scheduler on their own.

**Additional constraint**: "0-day semantics: per-domain/event-type 0 means 'keep this group forever', not 'active policy'."

**Honored by**: Task 1 Step 7 uses `days > 0` checks, excluding 0 from the "active policy" test.

**No negative constraints stated in requirements beyond these two design principles.**
