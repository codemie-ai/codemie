# Technical Research

**Task**: workflow recovery heartbeat pod_id enterprise bridge
**Generated**: 2026-11-12
**Research path**: codegraph

---

## 1. Original Context

Ticket EPMCDME-16730 "Pod heartbeat wiring and version bump — codemie" (Sub-task of EPMCDME-16728, FR-20261015-001). Story: backend runs the enterprise package heartbeat in every enterprise pod so other pods can tell a pod disappeared.
Delivery (from user): FIRST commit switches the codemie-enterprise pin in pyproject.toml (currently `codemie-enterprise = {version = "2.3.47", source = "codemie-artifact-registry-gcp", optional = true}`) to a git ref of branch EPMCDME-16729 of https://gitbud.epam.com/epm-cdme/codemie-enterprise.git (heartbeat package, MR !82, not yet in S1); lock regenerated with `uvx --from poetry==2.4.0 poetry lock`. Later it will change to a published version. Flag workflowRecovery default off. MR targets S1 branch, not main. Harness is not run.
Acceptance criteria: pinned package contains heartbeat writer/reader; enterprise edition + flag on + valid settings -> heartbeat key of this pod exists in Redis after one interval; POD_NAME set -> pod_id=POD_NAME else host name; WORKFLOW_RECOVERY_REDIS_URL set -> heartbeat goes to that Redis, else usual backend Redis settings; heartbeat write fails (Redis down/wrong URL) -> backend keeps running, logs contain no password of the URL; bridge stops service -> heartbeat not updated again; two pods on one real Redis: stop one, after PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS other reads it as stale and itself not stale (e2e, fake Redis cannot show expiry); flag false in enterprise edition -> no key prefix codemie:platform:heartbeat:pod:; open-source edition -> nothing written to Redis; no recovery record logic, no detector logic, nothing sets draining true.
Decisions: D3 record pod_id/heartbeat_at/draining at key codemie:platform:heartbeat:pod:<pod_id>; D5 Redis = WORKFLOW_RECOVERY_REDIS_URL else usual settings, ops limited by WORKFLOW_RECOVERY_REDIS_OPERATION_TIMEOUT_SECONDS; D6 pod_id from the backend port member pod_id (the only real port member of the prerequisite); D7 draining always false; D11 writer fail-open, logs no URL/password; D16/D21 retention>dead-after check lives in the bridge validation (16725), not here; D18 JSON string, ISO 8601 UTC; D20 pod_url not written. Ticket says two places read POD_NAME (otel_config, pyroscope_config) and the port must use the shared helper from the prerequisite, not add a copy — verify whether that helper exists now.
Read ../codemie-enterprise branch EPMCDME-16729 for the heartbeat API. Focus: what the existing bridge already does for heartbeat, gaps vs the acceptance criteria, lifecycle start/stop in the app lifespan, Redis URL vs host/port settings, log redaction, existing bridge tests, pyproject/poetry.lock effect of a git-ref pin.

(Run note: caller also said the 16725 bridge is already on this branch. Verified below.)

---

## 2. Codebase Findings

### Existing Implementations

**Purpose: run the heartbeat in each enterprise pod, start and stop with the app.** The bridge is complete for this; the work is in the package, which the bridge already calls.
- `src/codemie/enterprise/workflow_recovery_service/bridge.py:83` `start_workflow_recovery(flag_enabled)`: returns None (logs reason) when flag off, package missing (`loader.HAS_WORKFLOW_RECOVERY`), `validate_settings` fails, settings build fails, or `service.start()` raises or exceeds 30 s (then tries `service.stop()`). Otherwise builds `loader.WorkflowRecoveryService(settings, BackendRecoveryPort())`, awaits `start()`, logs `redis host:port` only (`_redis_endpoint`, line 74).
- `bridge.py:45` `_build_settings`: maps all PLATFORM_HEARTBEAT_* and WORKFLOW_RECOVERY_* config to `WorkflowRecoverySettings`, and `RecoveryRedisSettings(url=build_redis_url(config), operation_timeout=WORKFLOW_RECOVERY_REDIS_OPERATION_TIMEOUT_SECONDS)`.
- `bridge.py:124` `stop_workflow_recovery`: `service.stop()` bounded 30 s, swallows errors, logs exception type only. `attach_workflow_recovery(app)` (134) stores the service in `app.state.workflow_recovery_service`; `detach_workflow_recovery(app)` (141) stops it.
- `src/codemie/rest_api/main.py:1351` (`lifespan`, after `_warm_customer_config`, before `_initialize_optional_features`): `await attach_workflow_recovery(app)`. `main.py:1199` (`_shutdown_services`): `await detach_workflow_recovery(app)`. Lifecycle is wired.
- `src/codemie/enterprise/workflow_recovery.py:20` `is_workflow_recovery_enabled()`: false without enterprise; else `customer_config.is_feature_enabled("workflowRecovery")`. Read once at start.
- `src/codemie/enterprise/workflow_recovery_service/redis_url.py:24` `build_redis_url(cfg)`: `WORKFLOW_RECOVERY_REDIS_URL` (stripped) if set, else URL from `REDIS_SSL/PASSWORD(quoted)/HOST/PORT/DB`, `?ssl_cert_reqs=` for rediss only. Returns a plain `str`.
- `src/codemie/enterprise/workflow_recovery_service/validation.py:55` `validate_settings(cfg)`: positive-int checks on 17 settings; relations dead_after >= 3x interval, retention > dead_after (D16/D21 already here).
- `src/codemie/enterprise/workflow_recovery_service/port.py:27` `BackendRecoveryPort`: `pod_id()` real (`os.environ.get("POD_NAME") or socket.gethostname()`, line 35); all other members raise `WorkflowRecoveryNotImplementedError`. Only `pod_id()` is called by the package for the heartbeat.
- `src/codemie/enterprise/loader.py:209-222`: imports `RecoveryRedisSettings`, `WorkflowRecoveryService`, `WorkflowRecoverySettings` from `codemie_enterprise.workflow_recovery`; sets `HAS_WORKFLOW_RECOVERY`. Same import paths still exist on 16729.
- `src/codemie/configs/config.py:604-626`: PLATFORM_HEARTBEAT_INTERVAL 10 / POD_DEAD_AFTER 60 / RETENTION 3600; WORKFLOW_RECOVERY_REDIS_OPERATION_TIMEOUT_SECONDS 5; `WORKFLOW_RECOVERY_REDIS_URL: str | None = None`. `config.py:1346` omits `WORKFLOW_RECOVERY_REDIS_URL` from a keys dump (secret-safe).

**Package side, branch EPMCDME-16729 (checkout of `../codemie-enterprise` is on this branch; read from working tree, no switch).** `src/codemie_enterprise/workflow_recovery/`:
- `service.py` `WorkflowRecoveryService(settings, port, *, redis_client=None)`: `start()` builds `HeartbeatWriter(settings, port.pod_id(), redis_client)`, does one `write_once` in a thread, then starts a daemon writer thread; returns bool (False if already running or superseded by stop). Raises `ValueError` if no Redis URL/client or blank `pod_id`. `stop()` waits first write, joins thread (timeout = operation_timeout + 1). Docstring: "runs the pod heartbeat writer and no other recovery logic yet".
- `writer.py` `HeartbeatWriter.write_once`: `SET codemie:platform:heartbeat:pod:<pod_id>` JSON `{pod_id, heartbeat_at (ISO UTC, Z), draining:false}` with `ex=retention`; on any exception logs class name and pod_id only, returns False. `_run` loop waits `heartbeat_interval` (no jitter).
- `redis_client.py`: sync `redis.Redis.from_url(url.get_secret_value(), socket_timeout=op_timeout, socket_connect_timeout=op_timeout)`.
- `config.py`: `RecoveryRedisSettings.url: SecretStr | None` (blank = None, plain str accepted), `operation_timeout >= 1`. `WorkflowRecoverySettings` has the same field names the bridge passes (extra="forbid"; all 22 names match).
- `models.py`: `PodHeartbeat` (`draining: Literal[False]`), `PodHeartbeatRecord` (tolerant reader), `heartbeat_key`, `HEARTBEAT_KEY_PREFIX`, `RecoveryBackendPort` Protocol (same 7 members as the backend port). `reader.py`: `PodHeartbeatReader`. Exported from `__init__.py`.
- Package version on 16729: `2.3.49`; depends `redis ^5.0.0`.
- Package tests: `tests/workflow_recovery/` test_writer (9), test_service (15), test_reader (14), test_models, test_config, test_heartbeat_models, test_no_core_imports.

**Other touched code:** `pyproject.toml:57`, `poetry.lock:1702-1733`.

### Decisions Already in the Code
- Fail-open: bridge catches everything at start and stop; package writer never raises. Reason: backend must run (module docstring). Log redaction: bridge logs exception type and host:port only; package logs type and pod_id only; URL held as `SecretStr` in package.
- Redis choice D5: `build_redis_url` (see above); no package-side fallback by design (package docstring says bridge substitutes).
- Validation of retention > dead-after lives in `validate_settings` (matches D16/D21).
- Heartbeat is a sync redis client in a daemon thread, not async; stored as plain string JSON with TTL = retention.
- Feature flag read once; change needs restart (`attach_workflow_recovery` docstring).
- POD_NAME helper: none shared. `os.environ.get("POD_NAME")` appears in `configs/otel_config.py:73` (no hostname fallback, attribute `k8s.pod.name`, default ""), `configs/pyroscope_config.py:136` (`POD_NAME or socket.gethostname()`, same fallback as the port), and `port.py:35`. The port is a third copy, not a call to a helper.

### Task Statements Checked Against the Code
- "pin currently `{version = "2.3.47", source = "codemie-artifact-registry-gcp"}`": **contradicted**. `pyproject.toml:57` is already `{git = "https://gitbud.epam.com/epm-cdme/codemie-enterprise.git", branch = "EPMCDME-16767_workflow-recovery-pod-loss", optional = true}`; the lock holds version 2.3.48 resolved to commit `da8f655a4c4b12a5669706c02dab6b4e0ceb02a6`. The registry source block still exists (`pyproject.toml:211`) and other packages may use it.
- "heartbeat package not yet in S1": holds (S1 lock 2.3.48; 16729 is 2.3.49 and contains writer/reader/service).
- "bridge absent": contradicted; bridge, port, validation, URL builder, flag and lifespan wiring are present with tests.
- "port must use the shared helper from the prerequisite": **no shared helper exists**; unverified that one was intended (nothing in `src/codemie` defines one).
- "only real port member is pod_id": holds.
- "bridge stops service -> heartbeat not updated": the package `stop()` joins the thread; bridge calls it in `_shutdown_services`. Stated as holding for the package code; not proven by a backend test.
- "keeps an existing mechanism in place": the POD_NAME read in `otel_config` and `pyroscope_config` stay as separate copies unless changed (consumers: OTel resource attributes, Pyroscope tags).

### Consumers of Changed Contracts
- Changing the pin changes `codemie_enterprise.workflow_recovery` for: `loader.py:211` (three names), `bridge.py` (`WorkflowRecoveryService(settings, port)`, `start()`, `stop()`), `tests/enterprise/workflow_recovery_service/test_bridge.py`. On 16729 all three names and the constructor shape `(settings, port)` are unchanged; `start()` returns bool, which the bridge ignores (it logs "started" even if `start()` returned False).
- No other caller of `heartbeat_key` / `HEARTBEAT_KEY_PREFIX` / `PodHeartbeatReader` exists in `src/codemie` (searched).
- `redis`: package needs `redis ^5.0.0`; backend already locks a redis 5.x (package dependency block in lock lists it).

### Architecture and Layers Affected
Dependency manifest (pyproject, lock); enterprise bridge layer `codemie/enterprise/workflow_recovery_service/`; app lifespan in `rest_api/main.py`. External: `codemie-enterprise` package (separate repo, pinned).

### Integration Points
Backend config -> bridge -> `codemie_enterprise.workflow_recovery` -> Redis (sync client, own connection, not the app's shared Redis client). Customer config `features:workflowRecovery` -> flag.

### Patterns and Conventions
Enterprise seam pattern: `loader.HAS_*` flags with None fallbacks; bridges in `codemie/enterprise/<name>/`; the package never imports `codemie.*` (package test `test_no_core_imports.py`). Logging avoids values (types only).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/development/configuration-patterns.md`, `.ai-run/guides/integration/external-services.md`, `.ai-run/guides/security/README.md` (dependency changes, `/sanity` note in AGENTS.md for dependency MRs) exist per AGENTS.md index; not read in depth. No guide specific to workflow recovery found in this pass.

### Architectural Decisions
D3, D5, D6, D7, D11, D16/D18/D20/D21 from the task; code comments in bridge/validation/package record fail-open and no-secret-logging rules.

### Derived Conventions
Bridge logs never contain URL; package keeps the URL as `SecretStr`.

---

## 4. Testing Landscape

### Existing Coverage
`tests/enterprise/workflow_recovery_service/`: `test_bridge.py` (16 tests, `_FakeService`, log capture; flag off, valid start with settings+port, package ValidationError, invalid settings, start raising, start timeout, missing module, stop, failed-start cleanup, bad URL, stop timeout, attach/detach); `test_port.py` (pod_id POD_NAME / hostname, other members raise); `test_redis_url.py` (5); `test_validation.py`. All use fakes of the service; none runs the real package.

### Testing Framework and Patterns
pytest with asyncio, monkeypatch, `MagicMock/AsyncMock`. Package side has own tests with fakes.

### Coverage Gaps
No backend test with the real `WorkflowRecoveryService` and a fake/real Redis; none for secret absence in logs through the real package; no two-pod e2e (needs real Redis; not run in this ticket). No test asserting open-source edition writes nothing beyond the `package missing` / flag-off branches.

---

## 5. Configuration and Environment

### Environment Variables
`POD_NAME` (port, otel, pyroscope), `POD_NAMESPACE`; `WORKFLOW_RECOVERY_REDIS_URL`, `WORKFLOW_RECOVERY_REDIS_OPERATION_TIMEOUT_SECONDS`, `PLATFORM_HEARTBEAT_INTERVAL_SECONDS`, `PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS`, `PLATFORM_HEARTBEAT_RETENTION_SECONDS`, plus `REDIS_HOST/PORT/PASSWORD/DB/SSL/SSL_CERT_REQS` for fallback.

### Configuration Files
`pyproject.toml:57` pin line (a commented path-dev variant at line 58); extra `enterprise = ["codemie-enterprise"]` (line 196); license allow-list entry line 292; `poetry.lock:1702-1733` entry (`type = "git"`, `reference`, `resolved_reference`). With a git pin the lock stores the branch name and the resolved commit; the version field comes from the package (2.3.49 on 16729). Lock has a `[package.dependencies]` block that regenerates from the package's pyproject; a git-branch pin resolves again to the branch head on every `poetry lock`.

### Feature Flags and Deployment Concerns
Customer config `features:workflowRecovery`, default off (flag function returns False when customer config does not enable it). A branch-based pin needs access to gitbud for installs and the Docker build.

---

## 6. Risk Indicators

- Pin line `pyproject.toml:57` differs from the task text (already a git ref on 16767); the change is a branch swap, and `poetry.lock` entry at 1702 changes version 2.3.48 -> 2.3.49 and the resolved commit. Poetry relock may also touch other packages (lock drift); needs check of the diff.
- Existing mechanism for the same purpose: the bridge already starts the service; keeps in place. See "Existing Implementations". Speculative: little or no bridge code may be needed.
- Bridge ignores the bool from `service.start()`; "started" is logged even when it returns False (`bridge.py:110,120`).
- POD_NAME read in three places, no shared helper (`port.py:35`, `pyroscope_config.py:136`, `otel_config.py:73`); the ticket premise of a prerequisite helper does not hold.
- Branch pin of a private gitbud repo: builds depend on branch head and gitbud access; lock must be regenerated on a later switch to a published version.
- Real-Redis expiry/stale e2e cannot be covered by existing fake-based tests.
- Package heartbeat uses a sync client in a thread, with timeouts equal to `WORKFLOW_RECOVERY_REDIS_OPERATION_TIMEOUT_SECONDS`; first write blocks `start()` up to that timeout (bridge bound 30 s).
- `redis_endpoint` log uses `urlparse`; a wrong URL gives `None:None` or "unparsed", no password.

---

## 7. Summary for Complexity Assessment

The backend already contains the whole enterprise bridge for workflow recovery: flag, settings validation, Redis URL resolution (WORKFLOW_RECOVERY_REDIS_URL else REDIS_* settings), a backend port with a real `pod_id()` (POD_NAME else host name), start and stop bounded by timeouts, fail-open behaviour, secret-free logs, and lifespan attach/detach. The package branch EPMCDME-16729 adds the heartbeat writer, reader and models behind the same `WorkflowRecoveryService(settings, port)` class and the same exported names, with matching settings fields. The visible change surface is `pyproject.toml` (one line) and `poetry.lock` (one package entry, possibly more from relock).

Novelty is low. The pin on S1 is already a git ref, not the registry version the task describes. There is no shared POD_NAME helper; the port is a third copy. Test posture: bridge, port, URL and validation tests exist but use fakes; nothing runs the real package or real Redis, so the expiry and two-pod criteria need an e2e check outside the unit tests.

Key risks: lock churn on regeneration, branch-head instability, ignored `start()` result, and the ticket text diverging from the code on the pin and the helper.

---

## 8. External References

`../codemie-enterprise` branch EPMCDME-16729: resolved (working tree is on that branch; read directly, no git commands run, since no shell was available). Facts needed are in Section 2 "Package side". MR !82 not opened. No other paths named.
