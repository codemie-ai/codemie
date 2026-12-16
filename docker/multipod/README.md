# Local multi-pod stack (workflow recovery)

Two backend pods (`pod-a`, `pod-b`) share one Postgres and one Redis (AOF on).
Workflow recovery is on, enterprise is installed, and the recovery timings are short.
The stack runs next to the normal developer stack: compose project `codemie-mp`, own ports, own volumes.
It does not start Elasticsearch, k3s or mermaid.

## Prerequisites

- `.env` in the repo root with an LLM configuration (the pods mount it; the compose file overrides
  `PG_URL`, `REDIS_*` and `ELASTIC_URL` from it).
- `GITBUD_TOKEN` with read access to `codemie-enterprise`:
  `export GITBUD_TOKEN=$(glab config get token --host gitbud.epam.com)`.
  The token goes into the build only as a BuildKit secret. It is not stored in an image layer.

## Start and stop

```bash
make multipod-up      # builds codemie-mp-base:local, then the enterprise layer, then starts the stack
make multipod-down    # stops the stack, keeps the data
docker compose -f docker-compose.multipod.yml -p codemie-mp down -v   # also deletes the DB and Redis data
```

Pod B starts only after pod A is healthy (pod A runs the migrations).

| Service | Host port | Override |
|---|---|---|
| pod-a | 18080 | `MP_POD_A_PORT` |
| pod-b | 18081 | `MP_POD_B_PORT` |
| postgres | 15432 | `MP_PG_PORT` |
| redis | 16379 | `MP_REDIS_PORT` |

Check: `curl -s localhost:18080/v1/healthcheck` and `curl -s localhost:18081/v1/healthcheck`.
Both pods log `Workflow recovery service started (redis redis:6379)`:
`docker compose -p codemie-mp logs pod-a pod-b | grep 'Workflow recovery'`.

## Heartbeats

```bash
docker compose -p codemie-mp exec redis redis-cli --scan --pattern 'codemie:platform:heartbeat:pod:*'
docker compose -p codemie-mp exec redis redis-cli GET codemie:platform:heartbeat:pod:pod-a
```

## Kill a pod

```bash
docker kill codemie-mp-pod-a-1
```

The pod stays dead: no restart policy, no `--reload`, and uvicorn runs as PID 1.
After about 6 seconds its heartbeat is stale (dead-after). The detector of EPMCDME-16785 will then
see the pod as dead.

## Recovery record

```bash
docker compose -p codemie-mp exec redis redis-cli GET codemie:workflow:recovery:<execution_id>
```

The stack installs `codemie-enterprise` from the git ref that `poetry.lock` pins on this branch.
After the pin changes, run `make multipod-up` again: it rebuilds the image with the new package.

## Demo scenario (cannot run yet)

> **Blocked** until EPMCDME-16785, EPMCDME-16816 and EPMCDME-16824 are merged.

1. Call the API of pod A as in the normal local stack: header `user-id: dev-local`, or log in with
   `/v1/local-auth` when `.env` has `ENABLE_USER_MANAGEMENT=true`.
2. Create the workflow on pod A. The model must be active for your `.env`
   (`curl -s -H 'user-id: dev-local' localhost:18080/v1/llm_models`); `gpt-4.1-mini` is one of them.

   ```yaml
   assistants:
     - id: a1
       model: gpt-4.1-mini
       system_prompt: Answer with one short sentence.
   states:
     - {id: step1, assistant_id: a1, task: Say "step 1 done", next: {state_id: step2}}
     - {id: step2, assistant_id: a1, task: Say "step 2 done", next: {state_id: step3}}
     - {id: step3, assistant_id: a1, task: Say "step 3 done", next: {state_id: step4}}
     - {id: step4, assistant_id: a1, task: Say "step 4 done", next: {state_id: step5}}
     - {id: step5, assistant_id: a1, task: Say "step 5 done", next: {state_id: end}}
   ```

   ```bash
   body=$(python3 -c 'import json,sys; print(json.dumps({"name": "mp-demo", "description": "recovery demo",
     "project": "dev-local", "mode": "Sequential", "yaml_config": open(sys.argv[1]).read()}))' demo.yaml)
   curl -s -H 'user-id: dev-local' -H 'Content-Type: application/json' -d "$body" localhost:18080/v1/workflows
   ```
3. Start it on pod A: `POST localhost:18080/v1/workflows/{id}/executions` with `{"user_input": "go"}`.
4. Kill pod A after step 2: `docker kill codemie-mp-pod-a-1`.
5. The execution goes `RECOVERING`.
6. Pod B claims it and continues from step 3. Steps 1-2 are not rerun.
7. The execution ends `SUCCEEDED`.
