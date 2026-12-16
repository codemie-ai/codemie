# Technical Research

**Task**: docker-compose multi-pod workflow-recovery redis-heartbeat
**Generated**: 2026-11-13
**Research path**: filesystem
**Repository**: `/Users/oleg_sotnichenko/codemie-dev/codemie-16813` at `8a4f16986f` (EPMCDME-16730 on top of EPMCDME-16725, based on the S1 branch).

---

## 1. Original Context

read /Users/oleg_sotnichenko/codemie-dev/codemie-16813/docs/superpowers/tasks/2026-11-13-epmcdme-16813-multipod-stack/requirements.local.md verbatim (that is the scope; story.md next to it is the full parent story for context only). An earlier PO analysis for the full story (written against main, before the S1 branch code) is at po-technical-analysis.local.md in the same folder — reuse its facts but verify against the current branch.

Scope (from `requirements.local.md`): (1) one documented command starts a stack with two backend services (pod A, pod B), shared Postgres, one Redis with AOF, flag `features:workflowRecovery` on, enterprise present, short timings; no restart policy, no `--reload`, `exec` start; own project name `-p codemie-mp`, no clashing container names, configurable host ports; reuse `docker-compose.yml` plus one extra Compose file. (2) A short guide: `docker kill`, read a recovery record and heartbeats in Redis. (3) The demo scenario as manual steps, marked "cannot run yet" (detector EPMCDME-16785, launcher EPMCDME-16816/16824 not merged). Out of scope: MCP stub, 429/503, drain, pause, Redis faults, NEEDS_TRIAGE, Kubernetes, result table. Do not change the `codemie-enterprise` pin.

---

## 2. Codebase Findings

Corrections to the PO analysis (written against workspace `codemie-dev/docker-compose.yaml`, not this repo): the repo file is `docker-compose.yml`; it has **no `redis` service**, it uses profiles, and every service except `litellm` has a fixed `container_name`. Recovery code now exists (flag, bridge, heartbeat).

### Existing Implementations

**Purpose A — turn recovery on in a pod**
- Flag: `src/codemie/enterprise/workflow_recovery.py:21-27` `is_workflow_recovery_enabled()` = `loader.has_enterprise()` AND `customer_config.is_feature_enabled("workflowRecovery")` (component `features:workflowRecovery`). YAML entry `config/customer/customer-config.yaml:339-343`, `enabled: false`. Not in the DB-override declarations (`src/codemie/service/customer_config_declarations.py`; grep `workflowRecovery`: no hit), so only the YAML file sets it.
- File location: `CUSTOMER_CONFIG_DIR` (`src/codemie/configs/config.py:166`, a `Config` field, so env-overridable; default `<repo>/config/customer`); file name fixed `customer-config.yaml` (`src/codemie/configs/customer_config.py:85`). Compose mounts `./config:/app/config`.
- Read once in lifespan: `src/codemie/rest_api/main.py:1348-1351` `_warm_customer_config()` then `attach_workflow_recovery(app)`; stop in `_shutdown_services` (`main.py:1199`). Flag change needs a restart.
- Bridge `src/codemie/enterprise/workflow_recovery_service/bridge.py:83-128` fails open: logs `Workflow recovery off: <reason>` (`flag off`, `package missing`, `invalid settings: <names>`, `start failed (<Type>)`, `start returned False ...`) or `Workflow recovery service started (redis <host>:<port>)` (`:127`). These log lines are the observable start signal.

**Purpose B — Redis connection of recovery**
- `redis_url.py:24-36` `build_redis_url`: `WORKFLOW_RECOVERY_REDIS_URL` if set, else `redis[s]://[:<REDIS_PASSWORD>@]<REDIS_HOST>:<REDIS_PORT>/<REDIS_DB>`. Backend Redis settings `config.py:594-602`: `REDIS_HOST="localhost"`, `REDIS_PORT=6379`, `REDIS_DB=0`, `REDIS_PASSWORD=""`, `REDIS_SSL=False`. No `REDIS_*` in compose env nor in `codemie-16813/.env`.

**Purpose C — recovery timings and validation**
- `config.py:604-626` (all `LenientInt` unless noted): `PLATFORM_HEARTBEAT_INTERVAL_SECONDS=10`, `PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS=60`, `PLATFORM_HEARTBEAT_RETENTION_SECONDS=3600`, `WORKFLOW_RECOVERY_DETECTOR_INTERVAL_SECONDS=30`, `..._LAUNCHER_INTERVAL_SECONDS=10`, `..._LEASE_RENEW_INTERVAL_SECONDS=10`, `..._LEASE_STALE_AFTER_SECONDS=90`, `..._PROGRESS_WRITE_INTERVAL_SECONDS=10`, `..._MAX_LAUNCHES_PER_PASS=5`, `WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD=5`, `WORKFLOW_RECOVERY_JITTER=0.25` (float), `..._MASS_ORPHAN_THRESHOLD=0.5` (float), `..._INLINE_MAX_WAIT_SECONDS=10`, `..._DEFAULT_MAX_ATTEMPTS=3`, `..._LEADER_LOCK_TTL_SECONDS=30`, `..._LEADER_LOCK_RENEW_INTERVAL_SECONDS=10`, `..._DRAIN_WINDOW_SECONDS=20`, `..._RETENTION_SECONDS=604800`, `..._MISSING_RECORD_ACTION="needs_triage"` (str), `..._REDIS_OPERATION_TIMEOUT_SECONDS=5`, `WORKFLOW_RECOVERY_REDIS_URL=None`.
- Rules `validation.py:22-65`: every count setting a positive int; `POD_DEAD_AFTER >= 3 × HEARTBEAT_INTERVAL`; `LEASE_STALE_AFTER >= 3 × LEASE_RENEW_INTERVAL`; `LEADER_LOCK_TTL > LEADER_LOCK_RENEW_INTERVAL`; `HEARTBEAT_RETENTION > POD_DEAD_AFTER`. Package model adds `jitter` and `mass_orphan_threshold` in (0, 1], `missing_record_action` in `alert|needs_triage` (enterprise `config.py`). Failure keeps recovery off, backend still runs.

**Purpose D — pod identity and heartbeat**
- `port.py:34-35` `pod_id()` = env `POD_NAME`, else `socket.gethostname()`. In Compose, hostname defaults to the container id (12 hex) unless `hostname:` is set.
- Pinned package (`poetry.lock:1702-1733`: git `codemie-enterprise` branch `EPMCDME-16729`, commit `b381359`, version 2.3.49): `workflow_recovery/` has only `config, errors, models, reader, redis_client, service, writer`. `service.start()` does the first `write_once` then starts daemon thread `workflow-recovery-heartbeat`; Redis failure never fails start. `writer.write_once`: `SET codemie:platform:heartbeat:pod:<pod_id> <json> EX <retention>`; JSON `{"pod_id","heartbeat_at":"...Z","draining":false}`; fixed interval, no jitter.
- Recovery record key `codemie:workflow:recovery:<execution_id>` (`record.py:32`, `record_key()`) exists **only** in the venv copy, not in the pin (see Decisions).

**Purpose E — start a workflow on a chosen pod**
- `POST /v1/workflows/{workflow_id}/executions` (`src/codemie/rest_api/routers/workflow_executions.py:221-226`), body `CreateWorkflowExecutionRequest` (`src/codemie/core/workflow_models/workflow_execution.py:370`: `user_input`, `stream`, `conversation_id`, ...). Runs in the process of the pod that took the request. Auth for local IDP: router prefix `/v1/local-auth` (`local_auth_router.py:50`); `.env.example` has `IDP_PROVIDER=local`, `SUPERADMIN_EMAIL/PASSWORD`.

**Other touched code**
- `docker-compose.yml` service `codemie`: `container_name: codemie`, `profiles: [app, full]`, `depends_on` elasticsearch/postgres/k3s `service_healthy`, build with `secrets: google_credentials` (no `INSTALL_ENTERPRISE` arg, so the Dockerfile default `true` applies), bind mounts `./src`, `./.env`, `./config`, `./.kube-local:/kube:ro`, ports `8080:8080`, `9091:9091`, `restart: on-failure`, command `poetry run uvicorn ... --reload`. Other fixed names: `mermaid-server`(8082), `k3s`(127.0.0.1:6443), `postgres`(5432), `elasticsearch`(9200), `jaeger`, `kibana`, `pyroscope`, `prometheus`, `grafana`. Named volumes are project-scoped; secret file `${HOME}/.config/gcloud/application_default_credentials.json` required.
- `Dockerfile:16,28-40`: `ARG INSTALL_ENTERPRISE=true`; enterprise path does `poetry self add keyrings.google-artifactregistry-auth` + `poetry install --only main -E enterprise --no-root`; CMD `sh -c "poetry run uvicorn ... --root-path $SUFFIX"`.
- Startup dependencies (`main.py:1289-1359`): `_initialize_database_and_defaults` runs `alembic_upgrade_postgres()` (`postgres.py:280-287`, **no advisory lock**; only enterprise MCP-auth migrations take `pg_advisory_xact_lock`). ES optional: `RETRIEVAL_BACKEND` (`config.py:105`, `elasticsearch|none`) — with `none`, `ElasticSearchClient.is_configured()` is false and startup only warns. k3s: used only by code executor at run time (`k8s_client_manager.py:32` checks `CODE_EXECUTOR_KUBECONFIG_PATH`/`KUBERNETES_SERVICE_HOST`); no startup check found.

### Decisions Already in the Code
- Pin vs venv: `pyproject.toml:57` pins git branch `EPMCDME-16729` (b381359, heartbeat only). Local venv `codemie-h9H5l9Ay-py3.12` holds `codemie_enterprise` 2.3.50 from branch `EPMCDME-16758` (`973c8cf`, `direct_url.json`) with `record.py`, `record_store.py`, `lease_loop.py`. A Docker build from the lock gets heartbeat only.
- Recovery reads no env inside the package; the bridge maps `Config` → `WorkflowRecoverySettings` (`bridge.py:45-71`).
- Flag only via YAML file, read once at start.
- Default service `command` uses `--reload`; Dockerfile CMD uses `sh -c` without `exec`.
- Workspace-level `codemie-dev/docker-compose.yaml:258-273` has `redis:7` with `--requirepass ${REDIS_AUTH:-myredissecret}`, profile `full`, no AOF; that file is outside the repo.

### Task Statements Checked Against the Code
- "Reuse the existing `docker-compose.yml`" — holds (file exists); it has no Redis, so the extra file must bring one.
- "No fixed container names that clash (`postgres`, `codemie`, ...)" — contradicted by base file: `container_name` is set on `codemie`, `postgres`, `elasticsearch`, `k3s`, `mermaid-server` (base services). An override file inherits them.
- "Enterprise package present" — Dockerfile default already installs it, but via Google Artifact Registry keyring; the pin is a gitbud git URL with no credential mechanism in the build. Unverified that the build can fetch it.
- "Both pods write heartbeats to the same Redis" — holds given flag on, enterprise present, valid settings and `REDIS_HOST` reachable (bridge + pinned writer).
- "Read a recovery record" — the pinned package writes no record; key name confirmed only in venv `EPMCDME-16758`.
- PO "Docker `stop` grace 10 s < drain 20 s" — drain out of scope here.

### Consumers of Changed Contracts
None found: the task adds a Compose file and a guide. Searched for consumers of `docker-compose.yml` (Makefile has only a gitleaks `docker run`; no CI reference grep hit). `codemie-ui` is not in this compose file.

### Architecture and Layers Affected
Infrastructure only (Compose, Docker build); runtime read of settings (`Config`, customer config); enterprise bridge observed through logs and Redis.

### Integration Points
Backend → Postgres (migrations, executions), → Redis (heartbeat via enterprise), → ES (optional), → k3s (optional at run time). Two pods share Postgres and Redis.

### Patterns and Conventions
Profiles via `COMPOSE_PROFILES`; settings by env on `Config`; `standalone/docker-compose.standalone.yml` precedent for a second compose file with own `name: codemie-standalone` (it still uses `container_name`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists (agents, api, architecture, development, testing, workflows, ...); none covers compose multi-pod. `standalone/README.md` documents an external customer-config directory pattern.

### Architectural Decisions
Story D2 (one extra Compose file, no restart policy), D8 (no `--reload`, `exec`). Bridge docstrings: fail open, flag needs restart.

### Derived Conventions
Docs under `docs/` are flat markdown files; README covers local compose.

---

## 4. Testing Landscape

### Existing Coverage
`tests/enterprise/workflow_recovery_service/` (bridge, heartbeat through bridge, port, redis_url, validation); `test_heartbeat_real_redis.py` opt-in with `REQUIRE_REAL_REDIS=1`, marker `real_redis` (`pytest.ini:19`), uses `REDIS_*` settings.

### Testing Framework and Patterns
pytest; markers `real_redis`, `enterprise` (`--skip-enterprise`).

### Coverage Gaps
No automated check of Compose files; the stack is verified by hand.

---

## 5. Configuration and Environment

### Environment Variables
`REDIS_HOST/PORT/DB/PASSWORD/SSL`, `WORKFLOW_RECOVERY_REDIS_URL`, the timing variables of Purpose C, `POD_NAME`, `CUSTOMER_CONFIG_DIR`, `RETRIEVAL_BACKEND`, `ELASTIC_URL`, `PG_URL`, `CODE_EXECUTOR_KUBECONFIG_PATH`, `SUFFIX` (Dockerfile CMD), `IDP_PROVIDER`, `SUPERADMIN_*`.

### Configuration Files
`docker-compose.yml`, `Dockerfile`, `.env` (gitignored, mounted), `config/customer/customer-config.yaml`, `pyproject.toml`/`poetry.lock` (pin).

### Feature Flags and Deployment Concerns
`features:workflowRecovery` (YAML only). Secret `google_credentials` must exist on host. `.kube-local/` is a bind mount shared by any k3s started from this checkout.

---

## 6. Risk Indicators

- Fixed `container_name` in `docker-compose.yml` on base services; an override must reset them (Compose 5.6.1 is installed locally; `!reset`/`!override` YAML tags exist in Compose ≥2.24) or the stack must not start those services.
- Base services `postgres`, `elasticsearch`, `k3s`, `mermaid-server` have no profile, so they always start with the base file; fixed host ports 5432, 9200, 6443, 8082 clash with a running stack.
- k3s writes `./.kube-local/kubeconfig*.yaml` at start (`entrypoint` deletes them first): a second k3s from the same checkout overwrites the normal stack's kubeconfig.
- Enterprise in the image: pin is a gitbud git URL; the Dockerfile only sets up a GCP keyring. Build may fail without gitbud credentials.
- Pinned enterprise `b381359` has heartbeat only, no recovery record code; the guide's "read a recovery record" refers to a key the pinned build never writes.
- `alembic_upgrade_postgres` has no lock: two pods starting together on an empty DB both run migrations.
- `pod_id` = hostname = container id unless `hostname:` or `POD_NAME` is set; heartbeat keys then carry random ids.
- Default heartbeat retention 3600 s keeps a dead pod's key for an hour; validation requires retention > dead-after.
- Dockerfile CMD is `sh -c` without `exec`; the base `command` has `--reload` (D8).
- Speculative: an override can set `CUSTOMER_CONFIG_DIR` to a copied directory with the flag on instead of editing the tracked YAML.

---

## 7. Summary for Complexity Assessment

The task is infrastructure plus one guide: an extra Compose file next to `docker-compose.yml` and a markdown guide. No product code changes. The recovery side is already in the branch: flag `features:workflowRecovery` in `config/customer/customer-config.yaml` (YAML only, read once in lifespan), bridge that builds the Redis URL from `REDIS_*` or `WORKFLOW_RECOVERY_REDIS_URL`, validates 17 count settings plus four ratio rules, and logs a clear started/off line. Pod id is `POD_NAME` or hostname. The pinned package writes `codemie:platform:heartbeat:pod:<pod_id>` every `PLATFORM_HEARTBEAT_INTERVAL_SECONDS` with TTL = retention.

The friction is in the base Compose file: it has no Redis, fixed `container_name` on all base services, always-on Postgres/ES/k3s/mermaid with fixed host ports, `--reload` and `restart: on-failure` on `codemie`, and a k3s bind mount into `./.kube-local`. ES can be skipped with `RETRIEVAL_BACKEND=none`; k3s is not needed at startup. Main migrations have no lock. The image build installs enterprise through a GCP keyring, while the pin is a gitbud git URL.

Tests: none apply to Compose; verification is manual. Key risks: name/port clashes with the developer stack, enterprise install in Docker, migration race at first start, and the recovery record key that the pinned package does not yet write.

---

## 8. External References

- `requirements.local.md` (run_dir) — resolved; scope summarized in Section 1.
- `story.md` (run_dir) — resolved; D2, D8 and plan notes (6) used: Compose adds Redis with AOF and a volume, sets `REDIS_HOST`, second service own container name and ports; short timings keep dead-after ≥ 3 × heartbeat and stale lease ≥ 3 × renew.
- `po-technical-analysis.local.md` (run_dir) — resolved; facts about `restart: on-failure`, Redis without AOF and `INSTALL_ENTERPRISE=false` describe the workspace `codemie-dev/docker-compose.yaml`, not the repo file. Key names confirmed against code.
- Enterprise package: pinned commit `b381359` read from `/Users/oleg_sotnichenko/codemie-dev/codemie-enterprise` git objects; venv `/Users/oleg_sotnichenko/Library/Caches/pypoetry/virtualenvs/codemie-h9H5l9Ay-py3.12/lib/python3.12/site-packages/codemie_enterprise` is 2.3.50 from `EPMCDME-16758` (`973c8cf`).
