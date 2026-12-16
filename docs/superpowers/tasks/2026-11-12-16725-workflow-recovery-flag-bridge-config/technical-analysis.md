# Technical Research

**Task**: enterprise bridge feature-flag customer-config settings (EPMCDME-16725, backend `codemie`)
**Generated**: 2026-11-12
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-16725 — Feature flag `features:workflowRecovery` (default off), enterprise bridge and service configuration for workflow recovery — BACKEND part in repo `codemie` (/Users/oleg_sotnichenko/codemie-dev/codemie, pass projectPath of this repo to codegraph). Full approved story (requirements, acceptance criteria, decisions D1-D20): /Users/oleg_sotnichenko/codemie-dev/docs/stories/2026-11-02-workflow-recovery-flag-bridge-config/story.md — read it first, it is the requirement source. Summary: flag in the shipped customer configuration (default off, missing = off, read at startup only); loader guard so OSS edition without codemie-enterprise starts even with flag true (catch failed import, no Redis connection on import); a bridge folder in codemie/src/codemie/enterprise/ that starts/stops the recovery service from codemie_enterprise.workflow_recovery once with settings + injected RecoveryBackendPort (pod_id real from POD_NAME else hostname; other members raise one named NotImplemented error type); ~21 flat env-backed settings with defaults (listed in story); WORKFLOW_RECOVERY_REDIS_URL vs usual Redis settings as one Redis settings object, password masked in logs; startup validation (heartbeat dead-after >= 3x interval, lease stale >= 3x renew, leader TTL > renew, retention > dead-after, numeric settings positive) -> service stays off with logged reason, backend keeps running; no heartbeat/record/detector logic. Also: switch the `codemie-enterprise` pin in codemie/pyproject.toml (and lock file) to a git ref of branch EPMCDME-16767_workflow-recovery-pod-loss in the codemie-enterprise repo (temporary, instead of a published version) — research how the pin is declared and how the lock/Docker build consume it. Branch EPMCDME-16725 is based on origin/EPMCDME-16767_workflow-recovery-pod-loss (MR target is that branch, not main). Sibling enterprise work (EPMCDME-16727) is in /Users/oleg_sotnichenko/codemie-dev/codemie-enterprise — check whether codemie_enterprise.workflow_recovery already exists there on that branch and its settings/service/port API so the bridge matches it. Cross-repo coupling: also note if SDK/UI/harness need changes (expected none: flag not in UI/admin settings, D11).

feature_area: enterprise bridge feature-flag customer-config settings

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: read the flag `features:workflowRecovery`.**
- `src/codemie/enterprise/workflow_recovery.py:20` `is_workflow_recovery_enabled()` already exists (a flat module, not a folder). Returns False without `loader.has_enterprise()`, else `customer_config.is_feature_enabled("workflowRecovery")`. Consumers: `src/codemie/workflows/workflow.py:1141` (checkpoint policy), `scripts/measure_workflow_checkpoints.py:199-205`, tests patch the dotted name `codemie.enterprise.workflow_recovery.is_workflow_recovery_enabled` in `tests/codemie/workflows/test_workflow_checkpoint_policy.py`, `test_checkpoint_execution.py`, `tests/codemie/rest_api/routers/test_workflow_checkpoint_guards.py`. Added by EPMCDME-16756/16720 commits on this branch line.
- `CustomerConfig.is_feature_enabled` `src/codemie/configs/customer_config.py:519` -> `is_component_enabled` (:511) -> `resolve_component`; id is `features:<key>`; absent component = False. `FEATURE_*` env override only applies where the component exists (`_apply_feature_env_override`, :140). 59 callers.
- The flag is NOT in `config/customer/customer-config.yaml` (grep: no `workflowRecovery`). Sibling flags there: `features:subWorkflow` (:310, `enabled: false`), `features:workspaceScriptBridge` (:328) whose comment states "A customer ConfigMap that replaces this file must add this component itself" — same wording as the story.

**Purpose B: start/stop an optional enterprise feature with the app.**
- Loader `src/codemie/enterprise/loader.py`: one `try: from codemie_enterprise.<x> import ...; HAS_X = True / except ImportError: names = None; HAS_X = False` block per feature (LiteLLM :94, spend uploader :123, plugin :139, IDP :164, migration :191). No `workflow_recovery` block yet. Re-exported in `src/codemie/enterprise/__init__.py` (HAS_*, has_*() helpers).
- Per-feature bridge folders: `enterprise/spend_uploader/dependencies.py` (`build_spend_uploader_service` :120 fails open: logs, returns None; logs type only, not message, because values may be secrets), `litellm/`, `plugin/`, `idp/`, `mcp_auth/`. Each has `dependencies.py`/`__init__.py`.
- Lifecycle: `lifespan` `src/codemie/rest_api/main.py:1286`: `_initialize_enterprise_services(app)` (:329, stores service on `app.state`), `_warm_customer_config()` (flag values dynamic-loaded before `_initialize_optional_features` :558); shutdown via `_shutdown_services(app, tasks)` (:1175; shuts plugin service with try/except). Plugin service precedent: `_initialize_plugin_service` then `app.state.plugin_service` + `set_global_plugin_service`.
- Startup validation precedent: `_check_usage_attribution_settings` (:579, no-op when feature off, catches and logs), `_check_sharepoint_pkce_redis`.

**Purpose C: backend settings as flat env settings.** `src/codemie/configs/config.py` (pydantic settings). Redis: `REDIS_HOST/PORT/DB/PASSWORD/SSL` (:569-573), `REDIS_SSL_CERT_REQS`, `REDIS_CONNECT_TIMEOUT_SECONDS`, `REDIS_TIMEOUT_SECONDS` (:575-577). Redis client build: `src/codemie/clients/redis.py:34 create_redis_client()` (no URL setting anywhere; `usage_attribution/cache.py:283` builds a second client the same way). No `WORKFLOW_RECOVERY_*` / `PLATFORM_HEARTBEAT_*` / `WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD` settings exist.
- Log masking: `Config.to_safe_dict` `config.py:1284`, called at `lifespan` start (`main.py:1287`). Drops keys whose lowercase name ends with `key`/`password`/`secret`/`token`, plus explicit list `PG_URL`, `CLI_ANALYTICS_PG_URL`, `LITELLM_SPEND_UPLOADER_LITELLM_DB_URL`, `ELASTIC_URL`, `AZURE_STORAGE_CONNECTION_STRING`. `WORKFLOW_RECOVERY_REDIS_URL` ends in `URL`, so it would print unmasked unless added to that list (drops the key, not a partial mask).

**Purpose D: pod id.** `POD_NAME` is read ad hoc: `configs/otel_config.py:73`, `configs/pyroscope_config.py:136` (`os.environ.get("POD_NAME") or socket.gethostname()` — same rule the story wants). Not a Config field.

**Purpose E: enterprise-side API the bridge must match** (`/Users/oleg_sotnichenko/codemie-dev/codemie-enterprise/src/codemie_enterprise/workflow_recovery/`). Local checkout HEAD is `EPMCDME-16729` (pyproject version 2.3.49), not branch `EPMCDME-16767_workflow-recovery-pod-loss`; the module exists in it, but whether it equals the 16767 branch tip is unverified.
- Exports (`__init__.py`): `WorkflowRecoverySettings`, `RecoveryRedisSettings`, `WorkflowRecoveryService`, `RecoveryBackendPort`, `RecoveryCandidate`, `PodHeartbeat*`, `heartbeat_key`, errors.
- `WorkflowRecoverySettings` (`config.py:32`, frozen, `extra="forbid"`, reads no env): `heartbeat_interval`, `pod_dead_after`, `retention`, `detector_interval`, `launcher_interval`, `lease_renew_interval`, `lease_stale_after`, `progress_write_interval`, `max_launches_per_pass`, `max_concurrent_executions_per_pod`, `jitter` (gt 0, le 1), `mass_orphan_threshold` (gt 0, le 1), `inline_max_wait`, `default_max_attempts`, `leader_lock_ttl`, `leader_lock_renew_interval`, `drain_window`, `record_retention`, `missing_record_action` (`Literal["alert","needs_triage"]`), `redis: RecoveryRedisSettings`. All ints `ge=1`. Defaults equal the story defaults. 20 fields + redis; story counts 21 env settings (the 21st is the Redis URL).
- `RecoveryRedisSettings` (`config.py:10`): `url: SecretStr | None` and `operation_timeout` (default 5, = `WORKFLOW_RECOVERY_REDIS_OPERATION_TIMEOUT_SECONDS`). Takes ONE URL; comment says "the backend bridge substitutes its own Redis before it builds these settings". There are no host/port/db/ssl fields: the bridge must build a URL from `REDIS_HOST/PORT/DB/PASSWORD/SSL` (and `REDIS_SSL_CERT_REQS`, which a URL cannot express).
- `WorkflowRecoveryService(settings, port, *, redis_client=None)` (`service.py:17`): `async start() -> bool`, `async stop()`, `is_running`. `start()` raises `ValueError` without a Redis client/URL or when `port.pod_id()` is blank; a Redis failure does not fail `start()`. Today it runs only the heartbeat writer thread.
- `RecoveryBackendPort` (`models.py:90`, `runtime_checkable` Protocol): `async list_recovery_candidates(limit) -> list[RecoveryCandidate]`, `async mark_execution_recovering(execution_id, reason)`, `async mark_execution_triage(execution_id, reason)`, `async resume_locally(execution_id, generation)`, sync `has_local_capacity() -> bool`, sync `pod_id() -> str`, sync `is_draining() -> bool`. Three are async, so stubs must be `async def` to satisfy callers that await them.
- Package validates `ge=1` itself, with pydantic `ValidationError`; the story puts jitter/threshold/action range checks in a later child (D19), so the bridge in this story must not reject but the package model will (jitter 0 or >1 raise at model build).

**Other touched code**
- `pyproject.toml:57` pin; `poetry.lock:1702`; `Dockerfile:15-38`; `Makefile:19`.

### Decisions Already in the Code

- Optional enterprise feature = try/except ImportError in `loader.py`, one block per module, flag `HAS_*`; none found to guard against a *non-ImportError* failure on import (the story needs "no Redis connection on import"; `codemie_enterprise.workflow_recovery.__init__` imports `redis` and `service` but opens no connection at import in the local checkout).
- Fail-open for optional services: log + return None (`build_spend_uploader_service`, plugin shutdown try/except). Logs exception type only where values may be secret.
- Flags are customer-config components, absent = False; customer ConfigMaps that replace the shipped file must add components themselves (comment at yaml :324-326).
- Existing seam `is_workflow_recovery_enabled()` already combines enterprise presence and the flag; the story says the flag is read at start-up only, while `is_feature_enabled` reads the live (dynamic/refreshed) config (`_schedule_customer_config_refresh` in lifespan). Reading it once at startup is the bridge's choice; the helper itself does not cache.
- Data the task needs in a form it was not stored for: Redis is stored as host/port/db/password/ssl fields, the package needs one URL (`SecretStr`). Usual alternative: `redis.Redis(host=..., ...)` as in `clients/redis.py:37`.

### Task Statements Checked Against the Code

- "flag in the shipped customer configuration" — holds as target: not present today in `config/customer/customer-config.yaml`; absent = off already works.
- "a bridge folder in `codemie/src/codemie/enterprise/`" — a flat file `enterprise/workflow_recovery.py` with the same dotted name already exists and is patched by name in 5+ test sites and used by `workflows/workflow.py:1141`. Creating a package folder `workflow_recovery/` of the same name conflicts with it (keeps an existing mechanism in place; consumers listed above).
- "pod_id real from POD_NAME else hostname" — holds; same rule at `pyroscope_config.py:136`.
- "password masked in logs" — contradicted for URL: `to_safe_dict` masks by key suffix and an explicit list; `*_URL` is not covered.
- "read at startup only" — holds only if the bridge reads once; `is_feature_enabled` itself is live.
- "pin ... to a git ref" — holds as a change; see Integration Points.
- "SDK/UI/harness need no change" — holds: no `workflowRecovery`/`features:` list in the harness checked here beyond a repo grep of `codemie`; SDK/UI/harness repos were not searched (out of the indexed repo). Unverified there.
- "published package version contains workflow_recovery" (story AC) — in tension with the temporary git ref asked by the task; the AC needs a released version later.

### Consumers of Changed Contracts

- `is_workflow_recovery_enabled` (module path `codemie.enterprise.workflow_recovery`): `workflows/workflow.py:1141`, `scripts/measure_workflow_checkpoints.py:205`, tests above. Any move into a package `__init__` must keep the name importable and patchable at that dotted path.
- `Config` new fields: `to_safe_dict` (log line at startup), `config.py` is read everywhere; no consumer breaks by adding fields.
- `customer-config.yaml` new component: `CustomerConfig._load_config` requires `settings` per component; `features:*` list is also read by UI via customer config endpoint (not searched). Config copies in helm/other repos not found in this repo.
- `codemie-enterprise` pin: `Dockerfile:32`, `Makefile:19`, `pyproject.toml:196` extras, `poetry.lock:1702`.

### Architecture and Layers Affected

Config layer (`configs/config.py`, `customer-config.yaml`), enterprise integration layer (`enterprise/loader.py`, new bridge, `enterprise/__init__.py`), app lifecycle (`rest_api/main.py` lifespan and `_shutdown_services`), dependency management (pyproject/lock/Docker).

### Integration Points

- **Pin today**: `pyproject.toml:57` `codemie-enterprise = {version = "2.3.47", source = "codemie-artifact-registry-gcp", optional = true}`; `:58` has a commented path form; extra `enterprise` (:196); explicit source `codemie-artifact-registry-gcp` (GCP Artifact Registry, :211, `priority = "explicit"`). Lock entry `poetry.lock:1702` has `type = "legacy"`, URL and two wheel/sdist hashes; transitive deps include `redis >=5,<6`.
- **Lock consumption**: `Dockerfile:32` `poetry install --only main -E enterprise --no-root` after `poetry self add keyrings.google-artifactregistry-auth` with a secret `google_credentials`; `Makefile:19` `poetry install -E enterprise --sync`; `INSTALL_ENTERPRISE=false` skips it. A git dependency (`{git = "https://gitbud.epam.com/epm-cdme/codemie-enterprise.git", rev/branch = "EPMCDME-16767_workflow-recovery-pod-loss", optional = true}`) drops `source`, makes the lock entry `type = "git"` with `resolved_reference`; `poetry lock` needs git access to gitbud (private; remote of the local enterprise checkout is `https://gitbud.epam.com/epm-cdme/codemie-enterprise.git`). The Docker builder stage has no visible git credentials or `git` use for that host (only the GCP secret) — whether the base builder image has git and can reach gitbud was not verified. `poetry.lock` has `content-hash` that must be regenerated. Branch name uses `EPMCDME-16767_workflow-recovery-pod-loss` (underscore) as given; the local enterprise checkout has branches `main`, `EPMCDME-16727-workflow-recovery-service-skeleton` configured and HEAD `EPMCDME-16729`, so the 16767 branch is not available locally for verification.
- Redis URL building from `REDIS_*` has no helper; `clients/redis.py` and `usage_attribution/cache.py` each build clients inline.
- Tests: `tests/enterprise/conftest.py` + `test_graceful_degradation.py` + `test_loader.py` (also `tests/codemie/enterprise/test_loader.py`) cover the ImportError-guard pattern.

### Patterns and Conventions

- `loader.py` try/except ImportError blocks with `None` fallbacks and `# type: ignore`; `has_*()` helpers; re-export in `enterprise/__init__.py`.
- Licence header (Apache, EPAM) on new source files.
- Config fields: UPPER_CASE with defaults in `config.py`; log lines via `from codemie.configs import logger`.
- Bridge `dependencies.py` modules import from `codemie.enterprise.loader`, never from `codemie_enterprise` at top level outside the loader (except lazy imports inside functions, e.g. `mcp_auth/_uri.py:193`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
Guides under `.ai-run/guides/` listed in AGENTS.md (not read in depth here): `development/configuration-patterns.md`, `architecture/project-structure.md`, `architecture/layered-architecture.md`, `standards/code-quality.md`. No dedicated guide for enterprise bridges found by codegraph.

### Architectural Decisions
Story decisions D1-D20 (see story.md). D3: enterprise package must not import `codemie.*`.

### Derived Conventions
Bridge fails open; one named exception type for stubs (D12); reasons logged without values of secrets.

---

## 4. Testing Landscape

### Existing Coverage
- Loader guard pattern: `tests/enterprise/test_graceful_degradation.py`, `tests/enterprise/test_loader.py`, `tests/codemie/enterprise/test_loader.py`.
- Bridge tests live in `tests/enterprise/<feature>/` (litellm, mcp_auth, observability, switchyard, migration, langfuse) — these need `codemie_enterprise` installed (pre_push excludes `tests/enterprise`).
- Flag consumers: the five checkpoint test files above (patch `is_workflow_recovery_enabled`).
- Customer config: `tests/codemie/configs/test_customer_config.py`, `test_customer_config_override.py`.

### Testing Framework and Patterns
pytest (`^8.3.1`), pytest-asyncio, pytest-mock, pytest-env; `unittest.mock.patch` by dotted path.

### Coverage Gaps
No tests for a shipped-yaml flag value, for `to_safe_dict` URL masking, or for any recovery settings/validation.

---

## 5. Configuration and Environment

### Environment Variables
Existing: `REDIS_HOST/PORT/DB/PASSWORD/SSL/SSL_CERT_REQS/CONNECT_TIMEOUT_SECONDS/TIMEOUT_SECONDS`, `POD_NAME` (read via `os.environ`, not `Config`), `FEATURE_*` overrides for existing components. New ones: the 21 listed in story (none exist today).

### Configuration Files
`config/customer/customer-config.yaml` (shipped; `components` list required non-empty), `pyproject.toml`, `poetry.lock`, `Dockerfile`.

### Feature Flags and Deployment Concerns
Customer ConfigMaps replacing the shipped YAML need the component added by the customer. `to_safe_dict` startup logging as above. Docker `INSTALL_ENTERPRISE` arg; standalone `standalone/Dockerfile:75` installs without extras.

---

## 6. Risk Indicators

- Name clash: existing flat `src/codemie/enterprise/workflow_recovery.py` (patched by dotted path in 5 test files, used in `workflows/workflow.py:1141`) vs the "bridge folder" (see Task Statements). Existing mechanism kept in place for the same purpose.
- `WORKFLOW_RECOVERY_REDIS_URL` unmasked by `to_safe_dict` (`config.py:1284`) unless handled; story AC requires masking.
- Package requires one Redis URL; backend has host/port/db/password/ssl/cert_reqs fields and no URL builder; `REDIS_SSL_CERT_REQS` not expressible in a URL.
- Package model rejects jitter/threshold out of (0,1] and bad action at construction; bridge-vs-package validation order matters (D19 defers these checks).
- Port members `list_recovery_candidates`, `mark_execution_*`, `resume_locally` are async in the package Protocol.
- Git-ref pin: private gitbud repo needs credentials in Docker build/CI/local; `poetry.lock` hash regeneration; branch not present in local enterprise checkout (HEAD EPMCDME-16729), so the actual API of 16767 tip is unverified. Story AC (published version) conflicts with the temporary pin.
- Docker builder stage is wired for GCP artifact registry auth only (`Dockerfile:27-33`).
- Speculative: SDK/UI/harness changes are not expected (flag outside admin settings, D11); those repos were not searched.
- No tests in repo yet for `tests/enterprise` run without the package installed for the new bridge.

---

## 7. Summary for Complexity Assessment

The change touches the config layer (about 21 new flat settings, one YAML component, a log-masking entry), the enterprise integration layer (a loader try/except block, a bridge with service lifecycle, port, validation, Redis-URL assembly) and the app lifecycle (start in lifespan after customer config is warmed, stop in `_shutdown_services`), plus dependency files. Surface is one repository; SDK/UI/harness are not expected to change.

Most pieces have a close precedent (loader guard, spend-uploader fail-open bridge, customer-config components, usage-attribution startup check). Novel parts: a Protocol-typed port with one real member and named-error stubs, URL assembly from the Redis fields, and a git-ref dependency instead of the artifact-registry version. The enterprise API (settings, service, port) already exists in the sibling checkout and is straightforward to match.

Test posture: loader guard and bridge test patterns exist, nothing covers the new behaviour. Key risks: name clash with the existing `workflow_recovery.py` module, unmasked Redis URL in the startup config log, Redis field-to-URL mapping, and git-pin credentials in Docker/CI/lock regeneration.

---

## 8. External References

- `/Users/oleg_sotnichenko/codemie-dev/docs/stories/2026-11-02-workflow-recovery-flag-bridge-config/story.md` — resolved, read. Facts used: behaviour table (OSS/enterprise x flag), 21 settings with defaults (above in AC), validations (dead-after >= 3x interval; stale >= 3x renew; leader TTL > renew; retention > dead-after; seconds/items settings numeric and > 0; exactly 3x passes), D5 (failed validation: service off, backend runs), D9/D18 (one Redis settings object: URL or usual Redis settings), D12 (only `pod_id` real; others raise one named error), D17 (port minimum members; later tasks add), D19 (jitter/threshold/action checks deferred to a later child), D20 (retention check in this bridge).
- Sibling code `/Users/oleg_sotnichenko/codemie-dev/codemie-enterprise/src/codemie_enterprise/workflow_recovery/` — resolved, read (`config.py`, `service.py`, `models.py`, `__init__.py`); checkout HEAD is branch EPMCDME-16729, not 16767.
- FR page https://kb.epam.com/... named in the story, not named by the task as source of truth; not read.
