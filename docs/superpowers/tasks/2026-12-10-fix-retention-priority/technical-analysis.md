# Technical Research

**Task**: activity events retention scheduler configuration
**Generated**: 2026-12-10
**Research path**: filesystem

---

## 1. Original Context

Fix activity events retention logic priority in src/codemie/rest_api/main.py so ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN and ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE always have priority and are not ignored when ACTIVITY_EVENTS_RETENTION_DAYS <= 0. The current logic at main.py:822 checks if ACTIVITY_EVENTS_RETENTION_DAYS <= 0 and returns early, disabling the entire scheduler. This prevents domain and event-type specific retention policies from running. The scheduler should run if ANY domain or event-type has an active (>0) retention period, regardless of the global default setting.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose: Enable retention purges for domains/event-types with active policies**

- `_setup_activity_events_retention_scheduler` — `src/codemie/rest_api/main.py:818-874`. Schedules daily purge job at 02:00 UTC using APScheduler with leader lock. Currently gates scheduler startup on two conditions: `config.ACTIVITY_EVENTS_ENABLED` (line 820) and `config.ACTIVITY_EVENTS_RETENTION_DAYS <= 0` (line 822), returning early if either fails. When global default is <= 0, the entire scheduler never starts, preventing all domain/event-type specific purges from running. No consumer of this scheduler's state exists; it is only initialized from `_lifespan` at `main.py:1397`.

- `activity_event_repository.delete_older_than` — `src/codemie/service/activity/activity_repository.py:661-699`. Implements the actual purge logic. Processes event-type overrides first (lines 666-685), then domain-specific cutoffs (lines 687-698), correctly excluding already-purged event-types from domain purges. Handles 0-days as "keep forever" for both overrides and domains (lines 675-677, 689-690). Called only by `_purge._do_purge` in `main.py:846`. Returns `(area_counts, override_counts)` where area_counts maps domain → total rows deleted (including overrides), and override_counts maps event_type → rows deleted for that override.

- `resolve_domain_cutoff_days` and `resolve_event_type_cutoff_days` — `src/codemie/service/activity/activity_retention_policy.py:21-26`. Fallback helpers that return domain/event-type specific cutoff or fall back to global `ACTIVITY_EVENTS_RETENTION_DAYS`. Not currently used by scheduler gating logic. Consumers: `activity_repository.py:688` (domain resolution), implicitly via `config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE.items()` at line 666.

**Purpose: Store retention policies per domain and event-type**

- `config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN` — `src/codemie/configs/config.py:475-479`. Dict mapping domain string → days. Defaults: `budget_management: 2555, user_management: 2555, project_management: 2555`. Unmapped domains fall back to global `ACTIVITY_EVENTS_RETENTION_DAYS`. Validated at lines 1298-1303: keys must be known ActivityDomain values, values >= 0. 0 means "keep forever" for that domain. Used directly by `delete_older_than` at `activity_repository.py:688`.

- `config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE` — `src/codemie/configs/config.py:482-485`. Dict mapping event_type string → days. Defaults: `user.login: 90, user.logout: 90`. Validated at lines 1304-1308: keys must be in EVENT_TAXONOMY, values >= 0. 0 means "keep forever" for that event_type. Used by `delete_older_than` at `activity_repository.py:666`.

- `config.ACTIVITY_EVENTS_RETENTION_DAYS` — `src/codemie/configs/config.py:473`. Global default, currently `90`. Read at `main.py:822` for scheduler gating, `main.py:855` for logging. Used as fallback by `resolve_domain_cutoff_days` and `resolve_event_type_cutoff_days`. When <= 0, the entire scheduler is disabled today (the bug).

### Decisions Already in the Code

**Decision: Global default <= 0 disables entire scheduler as master off-switch**
- `main.py:822` — Early return when `config.ACTIVITY_EVENTS_RETENTION_DAYS <= 0`. Alternative would have been checking if any domain/event-type has active retention before gating. Recorded reason: "master purge-off switch" design from EPMCDME-14330 (commit f76292c235, see `docs/superpowers/tasks/2026-11-24-epmcdme-14330-audit-durability-and-retention/spec.md:45-47`, which states this was a backward-compatibility decision to preserve existing "purge fully off" behavior). However, the spec contradicts itself: it says "per-domain/per-action settings only take effect when [global] is already on" but also that "explicit 0 in either map means 'keep that one group/action forever' (narrower, explicit-only — never implied by an absent key)" (line 78), which implies per-domain/event-type settings should work independently.

**Decision: 0 days means "keep forever" in domain/event-type maps, distinct from global <= 0**
- `activity_repository.py:675-677, 689-690` — Skip purge when days == 0 for a specific override or domain. Alternative: treat 0 as "use global default" or "purge everything". Recorded reason: spec EPMCDME-14330 line 78 distinguishes "explicit 0 in either map" (keep forever) from "ACTIVITY_EVENTS_RETENTION_DAYS <= 0" (master off-switch). The two concepts serve different purposes but interact badly: when global is <= 0, the scheduler never starts, so domain/event-type 0s have no effect (they never reach the purge logic).

**Convention: Scheduler setup returns early for any disabling condition**
- `main.py:820-823` — Two sequential if-return checks. Similar pattern at `main.py:877` for marketplace audit reaper ("Armed by default, unlike the retention purge"). Stale datasource scheduler at `main.py:811-815` has no such gating. Convention: optional schedulers check their enabling flags and return early.

### Task Statements Checked Against the Code

**"The current logic at main.py:822 checks if ACTIVITY_EVENTS_RETENTION_DAYS <= 0 and returns early"** — Holds. Line 822 contains `if config.ACTIVITY_EVENTS_RETENTION_DAYS <= 0:` followed by `return` at line 823.

**"This prevents domain and event-type specific retention policies from running"** — Holds. When the scheduler never starts, `delete_older_than` is never called. Per-domain/event-type config exists (`config.py:475-485`) and is used by `delete_older_than` (`activity_repository.py:666, 688`), but the scheduler gating at `main.py:822` prevents it from ever executing when global default <= 0.

**"ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN and ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE always have priority"** — Contradicted by design. These dicts do have priority in `delete_older_than` (event-type overrides run first at lines 666-685, then domain-specific at 687-698, excluding override event-types), but they never execute when global default <= 0 because the scheduler never starts. The spec EPMCDME-14330 explicitly preserved this as a "backward compatibility" decision (line 52-55), saying the global setting "remains the sole gate for whether the scheduler runs at all". The task's desired behavior conflicts with that design decision.

**"The scheduler should run if ANY domain or event-type has an active (>0) retention period"** — Keeps mechanism `_setup_activity_events_retention_scheduler` and its consumers (none found except `_lifespan:1397`) in place. Changes the gating condition from checking only global default to checking if any retention policy is active. No consumers of the scheduler's existence found (searched `activity_events_retention_scheduler` repo-wide; only references are setup at `main.py:870` and test stub at `tests/codemie/rest_api/test_activity_events_retention_scheduler.py:58`).

### Consumers of Changed Contracts

**`_setup_activity_events_retention_scheduler` gating contract**
- `_lifespan` — `main.py:1397`. Calls `_setup_activity_events_retention_scheduler(app)` unconditionally during startup. Currently expects the function to silently no-op when retention is fully disabled. If the function starts raising or behaving differently when global default <= 0 but domain/event-type policies exist, this call site is unaffected (still just a call with no return value used). No change expected.

**`config.ACTIVITY_EVENTS_RETENTION_DAYS` read sites**
- `main.py:822` — The gating check being changed. Will need new logic.
- `main.py:855` — Logging default value in purge log line. No change needed; still reports the global default value.
- `activity_retention_policy.py:22, 26` — Fallback when domain/event-type not in map. No change needed; still correct fallback behavior.
- `tests/codemie/rest_api/test_activity_events_retention_scheduler.py:106` — Test sets it to 90 for positive test. No change needed; scheduler should still start when global > 0.

### Architecture and Layers Affected

**Application startup (`main.py`)** — Scheduler initialization in `_lifespan` lifespan context manager. The gating logic at lines 820-823 must be changed.

**Configuration layer (`configs/config.py`)** — No schema changes needed. The existing three settings (`ACTIVITY_EVENTS_RETENTION_DAYS`, `ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN`, `ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE`) already provide the needed information.

**Repository layer (`service/activity/activity_repository.py`)** — No changes needed. `delete_older_than` already correctly handles domain/event-type overrides and 0-day "keep forever" semantics.

### Integration Points

**APScheduler** — `AsyncIOScheduler` and `CronTrigger` from apscheduler package (pyproject.toml:27, version ^3.10.4). Used to schedule the nightly purge job.

**Leader lock** — `async_leader_lock` from `codemie.utils.leader_lock`. Lock ID `987654326` at `main.py:835`. Ensures only one pod runs the purge in a multi-pod deployment.

**PostgreSQL** — Purge runs against `activity_events` table via SQLModel Session. Uses existing index `ix_activity_events_domain_created_at` per EPMCDME-14330 spec (no new index needed).

### Patterns and Conventions

**Configuration validation** — Pydantic `@model_validator` at `config.py:1296-1309`. Validates domain keys against `ActivityDomain` constants, event_type keys against `EVENT_TAXONOMY`, and enforces `>= 0` for all values. This pattern should be followed if adding any new gating logic based on these maps.

**Scheduler gating pattern** — Optional schedulers check enabling conditions and return early (e.g. `main.py:820-823, 877`). The fix will add logic to check if any domain/event-type policy is active, in addition to the global flag.

**Testing pattern for schedulers** — `tests/codemie/rest_api/test_activity_events_retention_scheduler.py` fires the job directly via `scheduler.get_job(...).func()` within a single event loop to test the glue between scheduler and repository. Similar to `tests/codemie/service/marketplace_management/test_audit_retention_job.py`. The fix should be covered by extending this test to cover the new gating logic.

---

## 3. Documentation Findings

### Guides and Architecture Docs

No `.ai-run/guides/` files specifically cover activity events retention scheduler gating. Relevant guides:
- `.ai-run/guides/data/database-patterns.md` — SQLModel and session patterns (not specific to this task)
- `.ai-run/guides/development/configuration-patterns.md` — Config patterns (not specific to this task)

### Architectural Decisions

**Task EPMCDME-14330 — Audit Durability and Retention**
- `docs/superpowers/tasks/2026-11-24-epmcdme-14330-audit-durability-and-retention/` contains spec, plan, and technical-analysis.
- **Spec line 45-47**: "No change to ... the global ACTIVITY_EVENTS_RETENTION_DAYS <= 0 'purge fully off' master switch (main.py:821-822) — it remains the sole gate for whether the scheduler runs at all; the new per-domain/per-action settings only take effect when it's already on."
- **Spec line 52-55**: "Backward compatibility (this session's decision): ACTIVITY_EVENTS_RETENTION_DAYS (global, default 90) stays the master 'purge fully off' switch when <= 0, exactly as today — this must not regress."
- **Spec line 78-81**: "An explicit 0 in either map means 'keep that one group/action forever' (narrower, explicit-only — never implied by an absent key); this is independent of the existing ACTIVITY_EVENTS_RETENTION_DAYS <= 0 master off-switch, which still disables the scheduler entirely and is checked first."
- **Conclusion**: The current behavior was an intentional design decision to preserve backward compatibility. The task now requests changing that decision.

### Derived Conventions

**0-days semantics differ by scope** — Global `ACTIVITY_EVENTS_RETENTION_DAYS <= 0` means "disable all purging" (scheduler doesn't start). Per-domain/event-type `days == 0` means "keep this specific group forever" (skip purge for that group only). This dual meaning creates the current conflict.

**Sparse override pattern** — `ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN` and `ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE` are sparse maps; unmapped keys fall back to global default. This pattern is used throughout the codebase for tiered configuration.

---

## 4. Testing Landscape

### Existing Coverage

**Scheduler wiring tests** — `tests/codemie/rest_api/test_activity_events_retention_scheduler.py`. Three tests covering:
- `test_a_non_leader_pod_purges_nothing` — Leader lock works
- `test_the_leader_invokes_delete_older_than_and_commits` — Job calls repository and commits
- `test_a_failing_purge_does_not_take_the_scheduler_down` — Exception handling in job body

All three tests set `config.ACTIVITY_EVENTS_RETENTION_DAYS = 90` (line 106) to bypass the gating check. No test covers the case where global default <= 0 but domain/event-type policies exist.

**Retention policy resolution tests** — `tests/codemie/service/activity/test_activity_retention_policy.py`. Two tests covering fallback logic in `resolve_domain_cutoff_days` and `resolve_event_type_cutoff_days`. Not related to scheduler gating.

**Config validation tests** — `tests/codemie/configs/test_activity_events_retention_config.py`. Tests validation of domain/event-type maps, rejection of unknown keys, rejection of negative values, and acceptance of 0 as valid "keep forever" (lines 47-49). Not related to scheduler gating.

**Repository purge logic tests** — `tests/codemie/service/activity/test_activity_repository_sqlite.py` lines 96-end (not fully read, but grep shows `delete_older_than` usage). Tests the actual purge implementation against a real SQLite database.

### Testing Framework and Patterns

**Framework** — pytest (pyproject.toml, version constraints in dependencies). Configured via pytest.ini.

**Scheduler test pattern** — Monkeypatch config, leader lock, engine, session, and repository. Install scheduler via `main._setup_activity_events_retention_scheduler(app)`. Fire job once inside `asyncio.run(_scenario())` to avoid loop closure issues. Pattern established in `test_activity_events_retention_scheduler.py` and `test_audit_retention_job.py`.

**Mock pattern for config** — Use `monkeypatch.setattr(config, "ACTIVITY_EVENTS_ENABLED", True)` to override config values in tests.

### Coverage Gaps

**Scheduler gating with mixed retention policies** — No test covers the case where `ACTIVITY_EVENTS_RETENTION_DAYS <= 0` but `ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN` or `ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE` have entries > 0. This is exactly the scenario the task wants to enable.

**Scheduler gating with only 0-day "keep forever" policies** — No test covers the case where global default <= 0 and all domain/event-type policies are 0 (keep forever). Scheduler should not start in this case (nothing to purge).

**Scheduler gating with global > 0 but all overrides 0** — Edge case: global default says "purge after X days" but every domain/event-type says "keep forever". Scheduler should start (to handle unmapped domains/event-types), but current tests don't cover this.

---

## 5. Configuration and Environment

### Environment Variables

**ACTIVITY_EVENTS_ENABLED** — Boolean, default `True` (config.py:472). Gates all event recording and scheduler setup. No change needed for this task.

**ACTIVITY_EVENTS_RETENTION_DAYS** — Integer, default `90` (config.py:473). Global retention cutoff. Used for scheduler gating (the bug) and as fallback for unmapped domains/event-types. The task does not propose changing this variable's meaning, only how it's used for gating.

**ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN** — JSON object (dict), default `{"budget_management": 2555, "user_management": 2555, "project_management": 2555}` (config.py:475-479). Parsed by pydantic-settings' native dict field support. Keys must be known ActivityDomain values. The fix will check this map for active policies.

**ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE** — JSON object (dict), default `{"user.login": 90, "user.logout": 90}` (config.py:482-485). Keys must be in EVENT_TAXONOMY. The fix will check this map for active policies.

### Configuration Files

**config.py** — `src/codemie/configs/config.py`. Contains the Config class with all settings. Lines 472-485 define the four retention settings. Lines 1296-1309 validate the domain/event-type maps.

**.env / .env.example** — Per EPMCDME-14330 spec (line 57-59), new dict-valued settings are NOT added to `.env.example`. Tests enforce exact key set at `tests/codemie/configs/test_env_example.py`. No change needed for this task.

### Feature Flags and Deployment Concerns

**No feature flags** — Activity events retention is controlled by config only, not runtime feature flags.

**Multi-pod deployment** — Leader lock ensures only one pod runs the purge. Lock ID `987654326` at `main.py:835`. No change needed; the fix only affects whether the scheduler starts, not the leader election logic.

**Scheduler startup timing** — Schedulers are initialized in `_lifespan` during app startup. If the new gating logic is expensive (e.g., iterating large config dicts), it could delay startup. However, the dicts are small (< 10 entries each) and the check is straightforward.

---

## 6. Risk Indicators

- **Conflict with documented design decision**: EPMCDME-14330 spec explicitly preserves global default <= 0 as "master off-switch" for backward compatibility. Changing this may surprise deployments that rely on global <= 0 to disable all purging. Mitigation: Check if any domain/event-type policy is active (> 0) before starting scheduler, so global <= 0 still works as off-switch when no other policy is active.

- **Edge case: all policies are 0 (keep forever)**: If global default <= 0 and all domain/event-type entries are 0, the scheduler should NOT start (nothing to purge, all retention is infinite). The fix must distinguish between "has active policies" (> 0) and "has policies that say keep forever" (0). Otherwise, scheduler starts and runs nightly no-op purges forever.

- **Testing gap prevents regression detection**: Current tests always set global > 0, so they don't cover the gating logic being changed. Without new tests, a future refactor could regress the fix.

- **Ambiguous semantics documented in spec**: EPMCDME-14330 spec says per-domain/event-type settings "only take effect when [global] is already on" (line 46) but also that explicit 0 means "keep forever" and is "independent of" the global master switch (line 78-80). The spec contradicts itself. The task resolves this by prioritizing per-domain/event-type policies.

- **No consumer of scheduler state**: Only `_lifespan` calls `_setup_activity_events_retention_scheduler`, and it doesn't use the return value. No code checks whether the scheduler is running. This is good for the fix (no contract to break) but means monitoring/observability won't show when the scheduler starts vs. no-ops.

- **Global default logged in purge line**: `main.py:855` logs the global default value regardless of whether it's used for gating. After the fix, this log line could confuse readers (global says 0 or negative, but purge ran anyway because domain policies are active). Consider adding a note in the log or updating it to reflect the new gating logic.

---

## 7. Summary for Complexity Assessment

The retention scheduler gating logic at `main.py:822` currently checks only the global default (`ACTIVITY_EVENTS_RETENTION_DAYS <= 0`) and returns early, preventing the scheduler from starting even when domain-specific or event-type-specific retention policies exist with active (> 0) cutoffs. The task requests changing this to: start the scheduler if ANY domain or event-type policy is active, regardless of the global default. This touches one file (`main.py`), specifically the gating condition at lines 820-823, and requires distinguishing "active retention policy" (> 0 days) from "keep forever" (0 days).

The existing `delete_older_than` implementation (`activity_repository.py:661-699`) already handles per-domain and per-event-type purges correctly, including fallback to global default for unmapped keys and skipping purges for 0-day policies. No changes needed there. The fix is confined to the scheduler setup function's gating logic.

**Technical novelty**: Low. The fix checks if any value in two config dicts is > 0 before returning early. Standard Python dict iteration.

**Test coverage posture**: Current tests always set global > 0 to bypass the gating check, so they don't cover the scenario being fixed. New test cases are needed for: (1) global <= 0 with active domain policy, (2) global <= 0 with active event-type policy, (3) global <= 0 with all policies 0 (should not start), (4) global <= 0 with no policies (should not start, existing behavior preserved).

**Key risk factors**: This change conflicts with an explicit backward-compatibility decision documented in EPMCDME-14330 spec. The spec says global <= 0 "remains the sole gate" for scheduler startup, but the spec also contradicts itself by saying per-domain/event-type 0s are "independent of" the global switch. The task resolves this by prioritizing per-domain/event-type policies, which is a design change, not just a bug fix. Deployments relying on global <= 0 to disable all purging (even when domain/event-type policies exist) will see behavior change. Additionally, the fix must handle edge cases: all policies 0 (keep forever), no policies defined, and mixed active/forever policies. The existing test harness does not cover the gating logic being changed, so new tests are required to prevent regression.

---

## 8. External References

None named by the task.
