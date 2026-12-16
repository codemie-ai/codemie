---
schema_version: 1
id: e2e-stack-scenarios
parent: workflow-recovery-e2e-check
repository: codemie
depends_on: []
---
# Multi-pod stack, MCP Connect stub and manual recovery scenarios — Task

**Date**: 2026-11-03
**Status**: Approved
**Ticket**: EPMCDME-16813
**Parent**: the task "End-to-end check of workflow recovery on several pods"

Child of the task "End-to-end check of workflow recovery on several pods" (FR-20261015-001 Recoverable Workflow Execution, Jira story JBBMAFR-9, client BJB; stories EPMCDME-16767, EPMCDME-16768, EPMCDME-16769, EPMCDME-16770, EPMCDME-16771 and EPMCDME-16772). FR page: https://kb.epam.com/spaces/JBBMAFR/pages/2972487338. Design: spec of 2026-10-26, sections 10, 13, 14, 16 and 19. This child holds the `codemie` part: the multi-pod Compose stack, the stub in the place of MCP Connect, the guide with the fault commands, the manual scenarios with the result table, the mapping of spec 16 and the Kubernetes confirmation. The acceptance criteria are in one section per story, so that each Jira sub-task can be cut from its section. The harness checks are in the sibling child `e2e-harness-checks` (`github-codemie-test-harness`).

---

## Context

- One repository: `codemie`. `codemie/deploy-templates` is used, not changed.
- `codemie/docker-compose.yml` builds the backend with the enterprise package, but has no Redis and a fixed container name. The base service restarts on failure, and a restarted container keeps its pod id (the host name). The Helm chart has a replica count; the drain task adds the grace period.
- No source makes a workflow step fail with HTTP 429 and `Retry-After` today. The OpenAPI tool turns HTTP errors into text. The backend keeps the HTTP error with its status and headers only when MCP Connect itself answers with an HTTP error status: it arrives as `MCPToolExecutionError` with `httpx.HTTPStatusError` as `__cause__`, and the classifier of the failed-step task EPMCDME-16808 unwraps `TaskException.original_exc` and then follows `__cause__` until it finds an HTTP error (its decision D14). An answer 200 with `isError: true` arrives as text only (`toolkit.py`), which the failed-step task classifies as `unknown_error_class`.
- The tasks of the FR already own their single-component checks on a real Redis (D5). This child runs the full chains across pods and does not repeat them.
- Every scenario depends on the delivery of all other tasks of the FR.

---

## Complexity

**Size**: M (19/36) · **Recommended flow**: sdlc-standard

---

## Story

**As a** QA engineer and a member of the platform team, **I want** one repeatable multi-pod stack with a controllable failing tool, and every recovery scenario of the FR run once on it with its result written down, **so that** we know the FR works as a whole before the flag is turned on for a client.

---

## Background

Each task of the FR tests its own part. A pod loss, a drain or a Redis restart crosses all of them at once, and only a run on several pods shows that the parts fit. This child gives the team the multi-pod stack and the stub, runs each scenario of spec 14 and 16 on it by hand, and records the result. The demo case is the recorded run itself.

---

## Acceptance Criteria

Meaning of the terms: the *multi-pod stack* is the local setup of D2: two backend services with the enterprise package and the flag on, one Redis with append-only persistence, one Postgres, short recovery timings. A *recorded result* is a row in the result table of the task (D6): scenario, date, build versions, the steps run, the observed statuses and record values, pass or fail. "Flag on" means `features:workflowRecovery` is true.

### EPMCDME-16767 — The setup

- [ ] Given the repository `codemie`, when an engineer runs one documented command, then the multi-pod stack starts, both backend pods write heartbeats to the same Redis, and a workflow can be started on either pod.
- [ ] Given the multi-pod stack, when an engineer follows the guide of the task, then the guide gives the commands for each fault: kill a pod, stop a pod with a grace period, pause and resume a pod, restart and pause Redis, read a record from Redis.
- [ ] Given the multi-pod stack, when a workflow step calls a test tool, then the stub in the place of MCP Connect (D3) answers `tools/list` with that tool and answers the call as the step input asks: HTTP 503 always; HTTP 503 for the first N calls with key K, then 200; HTTP 429 with `Retry-After` until time T, then 200; hang until time T, then 200; 200 with `isError: true`; or 200. The state is kept per key in the stub, so a retry on another pod gets the next answer.
- [ ] Given a tool step whose stub answers 429 with `Retry-After: 5`, when the step fails, then the failure is classified `transient` with the reason `tool_rate_limited` and a retry time of 5 seconds; this is checked first, before the scenarios that need it.

### EPMCDME-16767 — A workflow survives the loss of its pod

- [ ] Given a workflow with five steps running on pod A, when pod A is killed after step 2 (it is not restarted), then the record shows the takeover reason `pod_lost`, the execution goes `RECOVERING`, pod B claims it, it continues from step 3, steps 1 and 2 are not run again, and it ends `SUCCEEDED`; the result is recorded.
- [ ] Given pod B has no free slot, when pod A is killed with an execution, then the execution waits in `RECOVERING`, the claim is skipped with cause `capacity`, and it starts on pod B when a slot is free; the result is recorded.
- [ ] Given a run of the first scenario with the flag on, when it ends, then the checkpoint writes per step, the recovery record writes per step and their size are recorded next to the single-run measurement of EPMCDME-16756 (cost report).

### EPMCDME-16768 — Operators resolve what recovery cannot fix

- [ ] Given a workflow whose step always fails with HTTP 503, when it runs, then after `max_attempts` launches it is `NEEDS_TRIAGE` with `max_attempts_exhausted`, the API shows the reason, and an operator resume runs it again; the result is recorded.
- [ ] Given a step whose stub answers 200 with `isError: true` and `retry_policy.max_attempts: 1` (D8), when it runs, then it is `NEEDS_TRIAGE` with `unknown_error_class`; the result is recorded.
- [ ] Given `RECOVERING` executions, when the pods are restarted with the flag false, then they are `NEEDS_TRIAGE` with `recovery_disabled`; the result is recorded.

### EPMCDME-16769 — A hung execution is taken over

- [ ] Given an execution on pod A, when pod A is paused longer than the dead-after time and then resumed, then pod B has taken it over, the next write of pod A is rejected, and the execution ends once, on pod B; the result is recorded.
- [ ] Given a workflow with `stall_timeout` and a step that hangs on a live pod, when the stall time passes, then it is taken over as `stalled` and ends on another run; the result is recorded.

### EPMCDME-16770 — A temporary step error is retried later

- [ ] Given a step that gets HTTP 429 with `Retry-After` shorter than the inline window, when it runs, then it is retried inline after that time and the execution is not handed over; the result is recorded.
- [ ] Given a step that gets HTTP 429 with `Retry-After` longer than the inline window, when it runs, then the execution is handed over, waits at least that time in `RECOVERING` with no thread held, and ends `SUCCEEDED` when the stub answers 200; the result is recorded.
- [ ] Given the same wait, when the pod that handed it over is restarted during the wait, then the execution still runs after the time and ends `SUCCEEDED`; the result is recorded.

### EPMCDME-16771 — A rolling restart does not interrupt workflows

- [ ] Given a long workflow on pod A, when pod A is stopped with a grace period longer than the drain window, then its heartbeat shows `draining`, the handover log line and `workflow_recovery_handover_total{reason="planned_handover"}` show the planned handover and the record still has `last_failure_reason` `planned_handover` after the claim (the claim of EPMCDME-16757 keeps the reason), pod B runs it at once, and `attempt` is unchanged; the result is recorded.
- [ ] Given the same on a Kubernetes test environment with two replicas (D7), when the pod is deleted, then the same holds with the grace period of the chart; the result is recorded. If the environment cannot be prepared, the row says "not shown", and the release note of the flag says that drain was shown only on Docker Compose.

### EPMCDME-16772 — A mass outage or a Redis failure causes no recovery storm

- [ ] Given more executions than `WORKFLOW_RECOVERY_MASS_ORPHAN_MIN_EXECUTIONS` and a low threshold, when most owners are lost at once, then the guard blocks every takeover and logs it; the result is recorded.
- [ ] Given the same, when the threshold is raised, the launch limit is 1 and pod B is restarted to read the new values, then the executions are taken over and at most one run starts per launcher pass of a pod; the result is recorded.
- [ ] Given Redis is paused for less than the dead-after time, when the detector runs, then it takes nothing over and running executions go on; when Redis resumes, recovery works again; the result is recorded.
- [ ] Given Redis is restarted with append-only persistence, when it is back, then the records are kept and no execution goes to `NEEDS_TRIAGE`; the result is recorded.
- [ ] Given Redis loses its data (restarted without persistence) while more executions than `WORKFLOW_RECOVERY_MASS_ORPHAN_MIN_EXECUTIONS` run, when the detector runs, then it logs `records_missing_mass` and takes nothing over; with fewer executions, they go to `NEEDS_TRIAGE` with the missing-record reason; the result is recorded.

### Spec 16 and the result table

- [ ] Given the 21 acceptance criteria of spec 16, when the task ends, then each is marked in the result table with the scenario that shows it, or with a named test run of another task on a real Redis (a CI run or a recorded run, with its result); a criterion with neither is marked "not shown", and each "not shown" row names an owner and a follow-up ticket.
- [ ] Given the scenarios, when the task ends, then the result table says for each whether it runs in the harness or by hand on the multi-pod stack, and why.

---

## Out of Scope

- The harness checks of D4 (flag-off full suite, start of the open-source build, the `NEEDS_TRIAGE` reason test): child `e2e-harness-checks` (`github-codemie-test-harness`).
- New CI infrastructure, a chaos tool, and automatic runs of the manual scenarios.
- The single-component checks that the tasks of the FR already own (D5).
- Load and performance tests.
- Changes to `codemie/deploy-templates`.

---

## Decisions

- D1: Design → The scenarios of spec 14 and the criteria of spec 16; two sub-tasks, one per repository (`codemie`: the stack, the stub and the manual scenarios; `github-codemie-test-harness`: the outside checks); the scenarios stay grouped by story — user (2026-11-03), spec 14, 16
- D2: Where do the scenarios run? → On a local multi-pod stack: one extra Docker Compose file in `codemie` with a second backend service on another port, both built with the enterprise package, Redis wired with append-only persistence, and short timings so a run fits in minutes. Both backend services have no restart policy, so a killed pod stays dead; a restart, where a scenario needs one, is a plain start command and keeps the pod id. Faults are plain Docker commands. One confirmation of the drain and the pod loss runs on a Kubernetes test environment with two replicas, because SIGTERM and the grace period come from Kubernetes there — proposed by PO: simplest option, no new infrastructure
- D3: How does a step fail on demand? → A small stub HTTP server in the same Compose file takes the place of MCP Connect (`MCP_CONNECT_URL` points at it). It answers `tools/list` and answers a tool call in the modes of the setup criteria, with state per key, as the arguments select. Only an HTTP error of MCP Connect itself reaches the classifier with its status and headers, through `__cause__` — proposed by PO: the code of the MCP client, architecture review
- D4: What goes into the harness? → Only what can be checked from outside through the SDK: the full run with the flag off, the start of the open-source build, and the reason of a `NEEDS_TRIAGE` execution (stub mode `isError: true`, one attempt, so it ends within the 300-second test timeout). The last test runs only when the target has the flag on and a stub URL is set (a harness setting); on other targets it is skipped, and it runs on the multi-pod stack. The pod and Redis faults run by hand with a recorded result — proposed by PO: the harness cannot kill pods or touch Redis, architecture review
- D5: What does this task not repeat? → The checks that the tasks own on a real Redis: the race of two claims at the component level, the leader lock, the atomic record operations, the heartbeat, the Redis timeout and persistence, and the single-run checkpoint cost measurement. Where such a check ran only on a fake Redis, spec 16 marks it "not shown" or this task shows it with a scenario. This task runs the chains across pods. The race of two claims on two pods is shown by the run of the claim task, cited in the result table — proposed by PO: the criteria of those tasks
- D6: Where is the result table? → One file in the task folder is the source; the `codemie` sub-task in Jira links it and holds a dated copy of its rows — proposed by PO: simplest option, architecture review
- D7: Which Kubernetes environment confirms the drain and the pod loss? → The shared development environment of the team, scaled to two replicas with the flag on and a Redis with AOF, prepared by the engineer of the `codemie` sub-task. If it cannot be prepared, the row says "not shown", and the release note of the flag says that drain was shown only on Docker Compose — proposed by PO: simplest option; the user asked for decisions without questions
- D8: How do the stack and the `isError` scenarios avoid false results? → The `codemie` services of the Compose file run without `--reload` and start the server with `exec`, so SIGTERM reaches the server process and its drain handler. Every scenario with the stub mode `isError: true` sets `retry_policy.max_attempts: 1`, so the step is not retried inline for minutes before triage — user (2026-11-04, review fixes)

---

## Open Questions

- None

---

## Constraints

- Single repository: `codemie` (the Compose file, the stub server, the guide). `codemie/deploy-templates` is used, not changed.
- Sub-task rule: this child is one Jira sub-task (D1); its sections are grouped by story.
- Dependency: the classifier of the failed-step task EPMCDME-16808 unwraps `TaskException.original_exc` and follows `__cause__` of `MCPToolExecutionError` (its D14); without it the 429 check of the setup fails.
- Contracts produced for the sibling child `e2e-harness-checks` (`github-codemie-test-harness`), reference only: the multi-pod stack, the stub URL and the stub mode `isError: true`. The harness `NEEDS_TRIAGE` test runs on this stack; its run is a row of the result table.
- Plan notes (to check at planning, they are not decisions): (1) the stop grace of Docker is 10 seconds by default, below the default drain window of 20; the guide uses a longer grace. (2) The short timings must keep the rules of the bridge task (dead-after at least three heartbeat intervals, stale lease at least three renew intervals). (3) The inline-retry workflow uses a step `retry_policy` with at least 2 attempts. (4) "No thread held" is shown by the active-run count of pod A during the wait. (5) The `codemie` services run without `--reload` and with `exec` (D8); check once, with a log line, that SIGTERM reaches the drain handler. (6) The Compose file adds Redis with AOF and a volume, sets `REDIS_HOST`, and gives the second service its own container name and ports.

---

## Sources

- `codemie` · repository
- the task "End-to-end check of workflow recovery on several pods" · documents
- technical analysis of this task · documents
- FR page https://kb.epam.com/spaces/JBBMAFR/pages/2972487338 and its spec attachment (read: sections 10, 13, 14, 16, 19) · external
