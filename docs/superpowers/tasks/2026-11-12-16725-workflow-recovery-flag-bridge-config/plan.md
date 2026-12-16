# Workflow recovery flag, bridge and settings Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Flag `features:workflowRecovery` starts and stops the `codemie_enterprise.workflow_recovery` service through a fail-open backend bridge.

**Architecture:** Flat env settings in `Config`; a loader guard; a new bridge folder `enterprise/workflow_recovery_service/` (settings build, validation, Redis URL, port, start/stop); lifespan reads the flag once after `_warm_customer_config`. Commit per task using the repository's existing convention (ticket EPMCDME-16725).

**Tech Stack:** Python, pydantic settings, pytest, redis-py 5.3.1, Poetry.

**Spec:** `docs/superpowers/tasks/2026-11-12-16725-workflow-recovery-flag-bridge-config/spec.md` (facts: `technical-analysis.md` in the same folder).

## Global Constraints

- Keep flat `src/codemie/enterprise/workflow_recovery.py` unchanged; bridge folder is `workflow_recovery_service/`.
- Package must not import `codemie.*`; bridge imports package names only via `loader` or lazily inside functions.
- Logs: exception type and setting names only, never values; Redis host and port only, never password or built URL.
- Success log: "recovery service started" (no heartbeat claim). `start()` bounded by a 30 s module constant.
- Bridge range checks: only the rules in the spec. No jitter, threshold or action checks (package `ValidationError` is caught instead).
- Apache/EPAM licence header on new source files. Tests that import `codemie_enterprise` go in `tests/enterprise/workflow_recovery_service/`.
- No whole-suite gate, browser or manual tasks here.

## Review Focus

- Env value `abc` for a numeric setting: `Config` still loads; recovery off, log names the setting (Task 3, 4).
- Redis password with `@`, `/`, `:`: URL-quoted (Task 4).
- `REDIS_SSL_CERT_REQS` with plain `redis://`: not added (Task 4).
- `start()` hangs: timeout, lifespan completes (Task 5).
- Flag true, package without module: one log line, boot continues (Task 5).

## Files

- Modify: `pyproject.toml`, `poetry.lock`, `config/customer/customer-config.yaml`, `src/codemie/configs/config.py`, `src/codemie/enterprise/loader.py`, `src/codemie/enterprise/__init__.py`, `src/codemie/rest_api/main.py`
- Create: `src/codemie/enterprise/workflow_recovery_service/{__init__,port,validation,redis_url,bridge}.py`
- Tests: `tests/codemie/configs/`, `tests/enterprise/workflow_recovery_service/`, `tests/codemie/rest_api/` (lifespan helpers)

### Task 1: Check the package API on branch 16767

**Test-first: no — read-only check, no code**

- [ ] `git -C /Users/oleg_sotnichenko/codemie-dev/codemie-enterprise fetch`, then read with `git show origin/EPMCDME-16767_workflow-recovery-pod-loss:src/codemie_enterprise/workflow_recovery/{__init__,config,service,models}.py`. Do not touch that checkout's working tree.
- [ ] Compare with the analysis (section 2, Purpose E): `WorkflowRecoverySettings` field names and defaults, `RecoveryRedisSettings(url, operation_timeout)`, `WorkflowRecoveryService(settings, port, *, redis_client=None)` with `async start()/stop()`, `RecoveryBackendPort` members. Where names differ, use the branch names in all later tasks and note the difference in the final report. If the module is missing on the branch, STOP and return needs_input.

### Task 2: Git pin of `codemie-enterprise`

**Test-first: no — dependency metadata, checked by `poetry check`**

- [ ] `pyproject.toml:57`: replace the registry version with `{git = "https://gitbud.epam.com/epm-cdme/codemie-enterprise.git", branch = "EPMCDME-16767_workflow-recovery-pod-loss", optional = true}`; drop `source`; keep extra `enterprise` (:196).
- [ ] Run `poetry lock` then `poetry check`; lock must hold a git entry and a new content-hash. If the private repo cannot be fetched (auth/network), STOP and return needs_input to the user. Do not add Docker/CI credentials.
- [ ] Run `poetry install -E enterprise` so later tests can import the package.

### Task 3: Settings, flag, masking

**Test-first: yes — `test_workflow_recovery_defaults_and_bad_number_loads`: `Config(WORKFLOW_RECOVERY_HEARTBEAT_INTERVAL_SECONDS="abc")` does not raise; `test_shipped_yaml_flag_off`: shipped config reads `features:workflowRecovery` as off; `test_to_safe_dict_drops_recovery_redis_url`**

**Interfaces:** Produces: `Config.WORKFLOW_RECOVERY_*` fields (names from the story list, defaults from the story; Task 1 confirms package field mapping), `Config.WORKFLOW_RECOVERY_REDIS_URL: str | None = None`.

- [ ] Write the three tests (existing files `tests/codemie/configs/test_customer_config.py` and a config test file; follow neighbours). Assert one set value and one default reach `Config`.
- [ ] `config.py` (near Redis fields :569-577): add ~21 flat fields. Numeric fields use a lenient annotation (`int | str` style) so a non-number loads. Add `WORKFLOW_RECOVERY_REDIS_URL` to the explicit drop list in `to_safe_dict` (:1284).
- [ ] `customer-config.yaml` (near :328): add component `features:workflowRecovery`, `enabled: false`, with the "customer ConfigMap must add it" comment copied from `workspaceScriptBridge`.

### Task 4: Bridge building blocks

**Test-first: yes — `tests/enterprise/workflow_recovery_service/test_validation.py`, `test_redis_url.py`, `test_port.py`:**
- validation: 29/10 heartbeat, 29/10 lease, 10/10 leader, 60/60 retention fail; 30/10 and retention 61/60 pass; zero, negative and `"abc"` name the setting
- URL: set URL passes alone; built from `REDIS_*` for plain, SSL, password and db cases; `ssl_cert_reqs` only for `rediss://`; `Redis.from_url(...)` gives `SSLConnection` with `cert_reqs` equal to the setting
- port: `pod_id()` is `POD_NAME`, else hostname; the other six members raise `WorkflowRecoveryNotImplementedError` (async ones when awaited)

**Interfaces:**
- Produces: `validate_settings(cfg: Config) -> list[str]` (names of failed settings, empty = valid) in `validation.py`.
- Produces: `build_redis_url(cfg: Config) -> str` in `redis_url.py` (password via `urllib.parse.quote`).
- Produces: `class WorkflowRecoveryNotImplementedError(NotImplementedError)` and `class BackendRecoveryPort` (implements `RecoveryBackendPort`; sync `has_local_capacity`, `is_draining`, `pod_id`; async `list_recovery_candidates`, `mark_execution_recovering`, `mark_execution_triage`, `resume_locally`) in `port.py`.

- [ ] Write the tests, run to see them fail, implement the three modules, run again.

### Task 5: Loader guard and bridge start/stop

**Test-first: yes — `tests/enterprise/workflow_recovery_service/test_bridge.py`: flag false logs off, `start()` not called; valid settings call `start()` once with settings and port; invalid settings, package `ValidationError` (jitter 0 and 1.5 off, 1 passes), `start()` raising, and `start()` exceeding the timeout all give `None` and an off log; missing module gives a reason log. `tests/enterprise/test_loader.py`: `HAS_WORKFLOW_RECOVERY` false on ImportError**

**Interfaces:**
- Consumes: Task 4 functions; `is_workflow_recovery_enabled()` from `codemie.enterprise.workflow_recovery`.
- Produces: `START_TIMEOUT_SECONDS = 30`, `async def start_workflow_recovery(flag_enabled: bool) -> WorkflowRecoveryService | None`, `async def stop_workflow_recovery(service) -> None` in `bridge.py`; `HAS_WORKFLOW_RECOVERY`, `has_workflow_recovery()` in `loader.py` and `enterprise/__init__.py`.

- [ ] Write the tests and see them fail.
- [ ] `loader.py`: add a try/except ImportError block after the migration block (:191) importing `WorkflowRecoverySettings`, `RecoveryRedisSettings`, `WorkflowRecoveryService`; no Redis connection on import. Re-export.
- [ ] `bridge.py`: follow `build_spend_uploader_service` (`spend_uploader/dependencies.py:120`) fail-open style. Order: flag, package, validate, build settings (catch `ValidationError`, log field names), `asyncio.wait_for(service.start(), START_TIMEOUT_SECONDS)`. Logs: "recovery off: <reason>" or "recovery service started" with Redis host and port only.

### Task 6: Lifespan wiring

**Test-first: yes — `test_lifespan_reads_flag_once_after_warm`: the flag helper is called once after `_warm_customer_config` and before the refresh is scheduled; a later flag change does not call the bridge again; `test_shutdown_stops_recovery_service`: `_shutdown_services` calls stop, and a raise in stop is swallowed**

- [ ] `main.py` lifespan (:1286): after `_warm_customer_config()` and before the customer-config refresh is scheduled, call `start_workflow_recovery(is_workflow_recovery_enabled())` and store the result in `app.state.workflow_recovery_service`.
- [ ] `_shutdown_services` (:1175): stop the service in try/except, following the plugin service precedent.
- [ ] Run the existing five `is_workflow_recovery_enabled` test files unchanged; they must pass.

## Self-review

- Coverage: AC 1 (T3), 2-5, 12, 15-16 (T5, T6), 6-7 (T4), 8-9 (T3, T4), 10 (T3), 11 (T4), 13 (T6), 14 (T2).
- Negative constraints: no bridge jitter/threshold/action check (T5 uses the package error); no keys logged with values (Global Constraints); flat module untouched (T6 runs its tests); no Docker/CI credentials (T2); no hot reload (T6, read once). negative-constraints: checked.
