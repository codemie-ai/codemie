# EPMCDME-16813 Multi-pod Stack Implementation Plan

> **For agentic workers:** Use superpowers:subagent-driven-development or superpowers:executing-plans. Steps use `- [ ]` syntax.

**Goal:** One command starts a side-by-side local stack with two backend pods, shared Postgres and an AOF Redis, workflow recovery on, enterprise installed, short timings. A short guide explains how to use it.

**Architecture:** A new standalone file `docker-compose.multipod.yml` (`name: codemie-mp`) reuses the base file through `extends:` (services `codemie`, `postgres`). It does not merge with `-f`, so ES, k3s and mermaid never start. The image is the repo Dockerfile built with `INSTALL_ENTERPRISE=false`, plus a thin layer that installs enterprise from the gitbud pin with a BuildKit secret. Make targets wrap the build and `up`.

**Tech Stack:** Docker Compose 5.6.1 (`!reset`/`!override` tags), BuildKit secrets, Poetry, redis:7.

**Spec:** `requirements.local.md` in this folder (story.md is context only). Facts come from `technical-analysis.md`.

Commit per task using the repository's existing convention.

## Acceptance criteria

- [ ] `make multipod-up` (with `GITBUD_TOKEN` set) starts project `codemie-mp`: `postgres`, `redis`, `pod-a` and `pod-b`. No ES, k3s or mermaid.
- [ ] Both pods log `Workflow recovery service started (redis redis:6379)`. Redis holds `codemie:platform:heartbeat:pod:pod-a` and `...:pod-b`.
- [ ] Each pod answers `GET /v1/healthcheck` on its own host port (default 18080 / 18081). A workflow can be started on either pod.
- [ ] The stack runs while the developer stack is up: no `container_name`, and no host port from 8080, 5432, 6379, 6390, 9200, 5173, 8085, 8086. The developer stack's volumes and `./.kube-local` are not touched.
- [ ] `docker kill` on a pod leaves it dead: no restart policy, no `--reload`, uvicorn runs as PID 1 via `exec`.
- [ ] One guide, `docker/multipod/README.md`, covers start/stop, heartbeats, `docker kill`, the recovery record and the demo scenario. The demo scenario is marked as blocked by EPMCDME-16785, 16816 and 16824.

## Global Constraints

- Do not change `pyproject.toml`/`poetry.lock` (enterprise pin), `Dockerfile`, `docker-compose.yml` or `config/customer/customer-config.yaml`.
- The gitbud token must never land in an image layer, git config or a committed file. Pass it only through a BuildKit secret, and give it to git only through `GIT_CONFIG_COUNT/KEY_0/VALUE_0` env vars in the same `RUN`.
- Default host ports (each overridable by an env var): pod A `${MP_POD_A_PORT:-18080}`, pod B `${MP_POD_B_PORT:-18081}`, postgres `${MP_PG_PORT:-15432}`, redis `${MP_REDIS_PORT:-16379}`.
- Named volumes are declared in the new file only. The project name namespaces them as `codemie-mp_*`.
- New non-markdown files carry the Apache header if `make license-check FILE=<path>` requires one. Copy it from `Dockerfile:1-13`.

## Review Focus

1. A missing `GITBUD_TOKEN` must fail fast with a clear message, not with a git 401 deep inside the build. Test: Task 1, step 3.
2. If pod B starts before pod A finishes Alembic on an empty DB, the migrations race. Pod B must wait for pod A to be `service_healthy`. Test: Task 3, step 3.
3. `extends` inherits `container_name`, `profiles`, `restart`, the `.kube-local` mount and the named volumes from `codemie`. Each must be reset. Test: `config` output check in Task 3.
4. The developer's `.env` can set `PG_URL`/`ELASTIC_URL`/`REDIS_*`. The compose `environment:` must override them, because env wins over dotenv. Test: Task 3, step 3 (log line names `redis:6379`).
5. Short timings that break a ratio rule turn recovery off without an error (`Workflow recovery off: invalid settings`). Test: Task 3, step 3 log check.

---

### Task 1: Enterprise image layer and Make targets

**Files:**
- Create: `docker/multipod/Dockerfile`
- Modify: `Makefile` (add `multipod-up`, `multipod-down` next to `run:`, line ~83; add both to `.PHONY` if the file uses it)

**Interfaces:**
- Produces: base image tag `codemie-mp-base:local`. Build arg `BASE_IMAGE` (default `codemie-mp-base:local`). Build secret id `gitbud_token`. Make targets `multipod-up` and `multipod-down`.

Test-first: no — Docker build and Make targets have no unit-test surface. Verification is the build plus an import check.

- [ ] **Step 1:** Write `docker/multipod/Dockerfile`:
  - `ARG BASE_IMAGE=codemie-mp-base:local`, then `FROM ${BASE_IMAGE}`, running as the image user `codemie`. `/venv` subdirectories are owner-writable; only the top directory is 555.
  - One `RUN --mount=type=secret,id=gitbud_token,required=true,uid=1001` that reads the token from `/run/secrets/gitbud_token` and sets `GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=url.https://oauth2:$TOKEN@gitbud.epam.com/.insteadOf GIT_CONFIG_VALUE_0=https://gitbud.epam.com/` inline.
  - In the same `RUN`: `POETRY_CACHE_DIR=/tmp/pc poetry install --only main -E enterprise --no-root` in `/app`, then `rm -rf /tmp/pc`.
- [ ] **Step 2:** Add the Make targets:
  - `multipod-up`: fail with `GITBUD_TOKEN is not set (try: export GITBUD_TOKEN=$$(glab config get token --host gitbud.epam.com))` when the variable is empty. Then run `docker build --build-arg INSTALL_ENTERPRISE=false -t codemie-mp-base:local .` and `docker compose -f docker-compose.multipod.yml -p codemie-mp up -d --build`.
  - `multipod-down`: `docker compose -f docker-compose.multipod.yml -p codemie-mp down`. Volumes are kept; the guide documents `-v`.
- [ ] **Step 3:** Verify. `make multipod-up` with `GITBUD_TOKEN` unset prints the message and exits non-zero. Build `docker/multipod/Dockerfile` by hand with the secret (`docker build --secret id=gitbud_token,env=GITBUD_TOKEN -f docker/multipod/Dockerfile -t mp-check .`). Then `docker run --rm mp-check /venv/bin/python -c "import codemie_enterprise.workflow_recovery"` exits 0. `docker history --no-trunc mp-check | grep -c oauth2` prints 0.

### Task 2: Customer config with recovery on

**Files:**
- Create: `docker/multipod/customer/customer-config.yaml`

**Interfaces:**
- Produces: the directory `docker/multipod/customer/`. Task 3 mounts it read-only at `/app/mp-customer` and sets `CUSTOMER_CONFIG_DIR=/app/mp-customer`.

Test-first: no — static YAML. Startup log in Task 3 proves it.

- [ ] **Step 1:** Write a minimal file. It holds `---`, `components:` and a single entry copied from `config/customer/customer-config.yaml:339-343` with `enabled: true`. Add a comment that this file exists only for the multi-pod stack. `managed-mcp-servers.yaml` is optional (`managed_mcp_config.py:18-20`), so no other file is needed. Add a licence header if `make license-check FILE=` asks for one.

### Task 3: `docker-compose.multipod.yml`

**Files:**
- Create: `docker-compose.multipod.yml`

**Interfaces:**
- Consumes: the Task 1 Dockerfile, build arg and secret. The Task 2 directory.
- Produces: services `postgres`, `redis`, `pod-a`, `pod-b`. Image `codemie-mp-backend:local`. Top-level `name: codemie-mp`.

Test-first: no — Compose YAML has no automated test. Verification is `config` plus one live start.

- [ ] **Step 1:** Write the file:
  - **postgres:** `extends: {file: docker-compose.yml, service: postgres}`, `container_name: !reset null`, `ports: !override ["${MP_PG_PORT:-15432}:5432"]`, `volumes: !override [postgres_data:/var/lib/postgresql/data]`.
  - **redis:** `redis:7`, `command: ["redis-server","--appendonly","yes"]`, volume `redis_data:/data`, port `${MP_REDIS_PORT:-16379}:6379`, healthcheck `redis-cli ping`.
  - **pod-a:** `extends: {file: docker-compose.yml, service: codemie}`, with these overrides:
    - Reset: `container_name: !reset null`, `profiles: !reset []`, `restart: "no"`.
    - `build: !override {context: ., dockerfile: docker/multipod/Dockerfile, args: {BASE_IMAGE: codemie-mp-base:local}, secrets: [gitbud_token]}`, `image: codemie-mp-backend:local`.
    - `volumes: !override [./src:/app/src, ./.env:/app/.env, ./docker/multipod/customer:/app/mp-customer:ro]`. No `.kube-local`, no base named volumes.
    - `ports: !override ["${MP_POD_A_PORT:-18080}:8080"]`, `hostname: pod-a`.
    - `depends_on: !override {postgres: {condition: service_healthy}, redis: {condition: service_healthy}}`.
    - `command: !override ["sh","-c","exec /venv/bin/uvicorn codemie.rest_api.main:app --app-dir /app/src --host=0.0.0.0 --port=8080"]`.
    - Healthcheck: `/venv/bin/python -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/v1/healthcheck')"`, interval 5s, retries 60, start_period 60s.
    - `environment: !override` (mapping form):
      - Connections: `PG_URL=postgresql://postgres:password@postgres:5432/postgres`, `REDIS_HOST=redis`, `REDIS_PORT=6379`, `RETRIEVAL_BACKEND=none`.
      - Base values kept: `GOOGLE_APPLICATION_CREDENTIALS=/app/credentials.json`, `KEYCLOAK_LOGOUT_URL` as in base.
      - `CUSTOMER_CONFIG_DIR=/app/mp-customer`, `POD_NAME=pod-a`.
      - Timings: `PLATFORM_HEARTBEAT_INTERVAL_SECONDS=2`, `PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS=6`, `PLATFORM_HEARTBEAT_RETENTION_SECONDS=60`, `WORKFLOW_RECOVERY_DETECTOR_INTERVAL_SECONDS=3`, `WORKFLOW_RECOVERY_LAUNCHER_INTERVAL_SECONDS=2`, `WORKFLOW_RECOVERY_LEASE_RENEW_INTERVAL_SECONDS=2`, `WORKFLOW_RECOVERY_LEASE_STALE_AFTER_SECONDS=6`, `WORKFLOW_RECOVERY_PROGRESS_WRITE_INTERVAL_SECONDS=2`, `WORKFLOW_RECOVERY_LEADER_LOCK_TTL_SECONDS=6`, `WORKFLOW_RECOVERY_LEADER_LOCK_RENEW_INTERVAL_SECONDS=2`.
    - Confirm the exact names against `src/codemie/configs/config.py:604-626` and the rules in `validation.py:22-65`.
  - **pod-b:** `extends: {service: pod-a}`, `hostname: pod-b`, `POD_NAME: pod-b` in `environment`, `ports: !override ["${MP_POD_B_PORT:-18081}:8080"]`, `depends_on: !override {pod-a: {condition: service_healthy}}`. Pod B has no own Alembic window.
  - **Top level:** `volumes: {postgres_data: {}, redis_data: {}}` and `secrets: {gitbud_token: {environment: GITBUD_TOKEN}}`.
- [ ] **Step 2:** `GITBUD_TOKEN=x docker compose -f docker-compose.multipod.yml -p codemie-mp config` passes. The output has no `container_name`, no `restart: on-failure`, no `--reload`, no `/kube`, no `elasticsearch`/`k3s`/`mermaid` service, and only `codemie-mp_*` volumes.
- [ ] **Step 3:** Run `make multipod-up` with the developer stack running.
  - `docker compose -p codemie-mp logs pod-a pod-b | grep 'Workflow recovery'` shows `started (redis redis:6379)` for both pods. Pod B starts only after pod A is healthy.
  - `docker compose -p codemie-mp exec redis redis-cli --scan --pattern 'codemie:platform:heartbeat:pod:*'` lists `pod-a` and `pod-b`.
  - `curl -s localhost:18080/v1/healthcheck` and `curl -s localhost:18081/v1/healthcheck` both return 200.
  - `docker kill codemie-mp-pod-a-1` leaves it `Exited` (no restart).

### Task 4: Guide

**Files:**
- Create: `docker/multipod/README.md`

Test-first: no — documentation.

- [ ] **Step 1:** Write one short guide (about 60 lines) with these sections:
  1. **Purpose and prerequisites:** `.env` with an LLM config, and `GITBUD_TOKEN` (suggest `export GITBUD_TOKEN=$(glab config get token --host gitbud.epam.com)`).
  2. **Start/stop:** `make multipod-up`, `make multipod-down`, and `down -v` for a clean DB. Ports, and the env vars that override them.
  3. **Heartbeats:** the Task 3 `--scan` command, plus `redis-cli GET codemie:platform:heartbeat:pod:pod-a`.
  4. **Kill a pod:** `docker kill codemie-mp-pod-a-1`.
  5. **Recovery record:** `redis-cli GET codemie:workflow:recovery:<execution_id>`. State that the pinned enterprise build (2.3.49) does not write this record yet.
  6. **Demo scenario (cannot run yet):** a banner says it is blocked until EPMCDME-16785, EPMCDME-16816 and EPMCDME-16824 are merged. Then the numbered manual steps:
     1. Log in to pod A (local IDP, `/v1/local-auth`).
     2. Start a 5-step workflow with `POST /v1/workflows/{id}/executions` on port 18080.
     3. Kill pod A after step 2.
     4. The execution goes `RECOVERING`.
     5. Pod B claims it and continues from step 3. Steps 1-2 are not rerun.
     6. The execution ends `SUCCEEDED`.
  - Do not cover anything that is out of scope.

---

**negative-constraints:**
- Enterprise pin not changed: Global Constraints, Task 1.
- Main `Dockerfile` and `docker-compose.yml` not changed: Tasks 1 and 3 add new files only.
- No restart policy, no `--reload`, server started with `exec`: Task 3, pod-a.
- No clashing container names or default ports, configurable ports, own project name: Task 3.
- No ES, k3s, mermaid or `.kube-local`, and no reuse of developer volumes: Task 3 (standalone file, mounts reset).
- Token not in a layer or in git config: Task 1.
- Tracked `customer-config.yaml` not edited: Task 2 uses its own directory.
- One short guide, no extra docs: Task 4.
- Out-of-scope items (MCP stub, 429/503, drain, pause, Redis faults, NEEDS_TRIAGE, mass outage, Kubernetes, cost report, result table): no task covers them.
