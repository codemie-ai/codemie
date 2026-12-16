# EPMCDME-16730 Pod heartbeat wiring Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** Pin codemie-enterprise to branch EPMCDME-16729 and prove AC1-AC10 with tests on the existing 16725 bridge.

**Architecture:** No new bridge. Tests drive the real `WorkflowRecoveryService` through `start_workflow_recovery` / `stop_workflow_recovery` (`src/codemie/enterprise/workflow_recovery_service/bridge.py:83,124`). Code changes only where a test exposes a gap.

**Tech Stack:** Python, pytest, Poetry 2.4.0 (via uvx), redis-py 5.

**Spec:** `docs/superpowers/tasks/2026-11-12-16730-pod-heartbeat-backend/spec.md`

Commit per task using the repository's existing convention; subject starts `EPMCDME-16730: `.

## Global Constraints

- Flag `workflowRecovery` default stays off; no new settings; no change to bridge, port, validation, URL builder, `otel_config.py`, `pyroscope_config.py` unless a test fails for an AC.
- Nothing sets `draining` true; no recovery-record or detector logic.
- Tests use only names exported by `codemie_enterprise.workflow_recovery` (`WorkflowRecoveryService`, `PodHeartbeatReader`, `heartbeat_key`, models). No package internals.
- Real-Redis tests skip when Redis is unreachable (address from `REDIS_*` settings). Env `REQUIRE_REAL_REDIS=1` turns that skip into a failure.
- No whole-suite gates, no harness run, no browser checks (later stages own them).
- Any failing test: compare with `origin/main` before blaming this change, not only with S1.
- Shortened intervals must satisfy `validate_settings` (dead_after >= 3x interval, retention > dead_after); every "no key" test needs a positive twin (same fixture, flag on, key appears) so it cannot pass with nothing running.

## Review Focus

- Redis down at start: lifespan must still proceed; measure startup time (Task 3).
- Password in log via `WORKFLOW_RECOVERY_REDIS_URL` and via `REDIS_PASSWORD` fallback (Task 3).
- Late write after `stop()` with slow Redis (Task 4).
- `start()` returning False still logs "started" (Task 4, gap recorded only).
- Settings that fail validation make the bridge return None silently (Task 2 positive twin).

## Task 1: Switch the codemie-enterprise pin to EPMCDME-16729

**Files:** Modify `pyproject.toml:57`, `poetry.lock` (entry near `:1702`).

**Test-first:** no — dependency manifest change; no behavior to test before it. Verified by the lock diff check and Task 2 imports.

- [ ] Stop condition: run `git ls-remote https://gitbud.epam.com/epm-cdme/codemie-enterprise.git EPMCDME-16729`. If gitbud access fails, stop and report; do not edit anything.
- [ ] Change `branch = "EPMCDME-16767_workflow-recovery-pod-loss"` to `branch = "EPMCDME-16729"` on line 57; keep `git` URL and `optional = true`.
- [ ] Run `uvx --from poetry==2.4.0 poetry lock`.
- [ ] Check: `git diff origin/EPMCDME-16767_workflow-recovery-pod-loss -- poetry.lock | grep '^@@'`. Only the codemie-enterprise block (2.3.48 -> 2.3.49, new `resolved_reference`, plus dependencies the package declares) and `content-hash` may change. If other hunks appear: `git checkout origin/EPMCDME-16767_workflow-recovery-pod-loss -- poetry.lock`, rerun the lock, recheck. If drift stays, report it.
- [ ] Note the new `resolved_reference` commit for the MR description (AR-4: pin is temporary, no relock of this entry without review, follow-up ticket/owner for a published version, ask reviewer to post `/sanity`).
- [ ] Commit `pyproject.toml` and `poetry.lock` as the first commit.

## Task 2: Real-service tests through the bridge (AC1, AC2, AC3, AC8, AC9)

**Files:** Create `tests/enterprise/workflow_recovery_service/test_bridge_heartbeat.py`.

**Interfaces:**
- Produces fixture `fake_redis` (in-test class holding a dict, with the methods the writer and reader call: `set(key, value, ex=...)`, `get`, `keys`/`scan_iter` as needed; discover by running) installed with `monkeypatch.setattr(redis.Redis, "from_url", ...)`. Also `make_config(**overrides)` giving intervals 1 s / dead_after 3 s / retention 10 s and a `FakeConfig` accepted by `start_workflow_recovery`.

**Test-first:** yes — each test fails until the Task 1 pin is installed (AC1 import of `PodHeartbeatReader`, `heartbeat_key` fails on the old package) and until the fixture exists.

- [ ] Tests: `test_package_exports_resolve` (AC1: three loader names plus `PodHeartbeatReader`, `heartbeat_key` import); `test_key_written_with_pod_id_from_pod_name` (AC2+AC3: POD_NAME set, after one interval the key `heartbeat_key(pod_id)` holds JSON with `pod_id`, `heartbeat_at`, `draining == false`); `test_pod_id_falls_back_to_hostname` (POD_NAME unset, `socket.gethostname()`); `test_redis_url_override_used` and `test_redis_fallback_settings_used` (AC4: assert the URL given to patched `from_url` is `WORKFLOW_RECOVERY_REDIS_URL`, else the `build_redis_url` result from `REDIS_*`).
- [ ] AC8: `test_flag_off_writes_nothing` (flag False, no key with prefix `codemie:platform:heartbeat:pod:`, twin asserts the same fixture with flag True writes one); `test_flag_default_off_without_customer_config` (`is_workflow_recovery_enabled()` is False with customer config unset).
- [ ] AC9: `test_package_missing_writes_nothing` (`loader.HAS_WORKFLOW_RECOVERY` patched False; `from_url` never called; twin as above).
- [ ] AC10: `test_draining_never_true` asserts `draining` is false in every record written.
- [ ] Run `pytest tests/enterprise/workflow_recovery_service/test_bridge_heartbeat.py -v`; expect pass. Existing `test_bridge.py` stays unchanged.
- [ ] Commit.

## Task 3: Failure and secret-free logs (AC5)

**Files:** Modify `tests/enterprise/workflow_recovery_service/test_bridge_heartbeat.py`.

**Test-first:** yes — `test_no_password_in_logs_*` fails if any log line or exception text carries the password.

- [ ] `test_redis_down_backend_keeps_running[url_override|redis_fallback]`: fake `from_url` client whose calls raise `redis.ConnectionError` with the URL in its message; use password `S3cretPw-xyz` in `WORKFLOW_RECOVERY_REDIS_URL` for one case and in `REDIS_PASSWORD` for the other. Call `start_workflow_recovery`; assert it returns (no raise) and, with `caplog` at DEBUG for all loggers, the password is absent from every `record.getMessage()` and `exc_text`. Also cover a failing write after a successful start (let the first write succeed, then raise).
- [ ] `test_startup_time_redis_unreachable`: time the call with an unreachable real address (`redis://127.0.0.1:1`, timeout 1 s); assert < `START_TIMEOUT_SECONDS`; print the duration (record in MR; lower `START_TIMEOUT_SECONDS` only if it exceeds the readiness probe budget).
- [ ] Run the file; expect pass. If the password leaks, fix in the bridge (log type only) and say so.
- [ ] Commit.

## Task 4: Stop behavior and start() False gap (AC6)

**Files:** Modify `tests/enterprise/workflow_recovery_service/test_bridge_heartbeat.py`.

**Test-first:** yes — `test_no_write_after_stop` fails if a write lands after stop.

- [ ] `test_no_write_after_stop`: start, wait for the first write, `stop_workflow_recovery`, record `heartbeat_at`, sleep > 2 intervals, assert unchanged. Variant with a fake client whose `set` sleeps (slow Redis): assert unchanged after stop returns; if a late write shows up, report it as a package defect (fix belongs in `codemie-enterprise`), mark the variant `xfail(strict=True)` with the reason.
- [ ] `test_started_log_when_start_returns_false`: patch `WorkflowRecoveryService.start` to return False; assert the current log behavior ("started" logged) to record the gap; no bridge change (spec non-goal).
- [ ] Run the file; expect pass. Commit.

## Task 5: Two-pod stale check on real Redis (AC7)

**Files:** Create `tests/enterprise/workflow_recovery_service/test_heartbeat_real_redis.py`.

**Test-first:** yes — `test_stopped_pod_reads_stale_live_pod_not_stale` fails if the writer or reader does not behave across real time.

- [ ] Module-level skip helper: ping Redis from `REDIS_*` settings; unreachable -> `pytest.skip`, unless `REQUIRE_REAL_REDIS=1` -> fail. Mark with the repo's existing integration/slow marker if one exists (check `pyproject.toml` markers).
- [ ] Test: two `WorkflowRecoveryService` instances with distinct `pod_id` (pod ports built from `BackendRecoveryPort` subclass overriding `pod_id()`), unique key namespace per run via pod ids with a uuid suffix; interval 1 s, dead_after 3 s, retention 20 s. Stop pod 1, sleep dead_after + 1 s, then with `PodHeartbeatReader` assert pod 1 is stale and pod 2 is not. Stale is judged by `heartbeat_at` age against dead_after, not key expiry. Positive twin: before stopping, both read not stale. Delete both keys in teardown.
- [ ] Run once against compose Redis (`REQUIRE_REAL_REDIS=1`); paste output into the MR description. Commit.

## Self-review notes

- negative-constraints: Non-goals honored — no bridge/port/validation/otel/pyroscope edits (Task 2-5 are tests only; bridge touched only if a test shows a leak, Task 3); no shared POD_NAME helper (plan note: record owner/ticket for a shared helper before the detector ticket, MR description); `start()` bool left as is (Task 4 records it); nothing sets draining (Task 2 AC10); no flag default change; no harness; no published-version change.
- Plan notes folded: startup time (Task 3), both URL paths in log scan (Task 3), POD_NAME owner (MR description). AR-1/2/3/5 folded into constraints and tasks; AR-4 goes to MR description.
