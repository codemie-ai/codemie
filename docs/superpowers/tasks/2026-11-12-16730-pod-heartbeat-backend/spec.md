# EPMCDME-16730 Pod heartbeat wiring and version bump (codemie)

## Intent

Each enterprise pod must write a heartbeat to Redis, so other pods can see that a pod is gone. The bridge from EPMCDME-16725 already starts and stops the package service (`src/codemie/enterprise/workflow_recovery_service/bridge.py:83,124`, lifespan wiring at `rest_api/main.py:1351,1199`). The heartbeat itself lives in `codemie-enterprise` branch EPMCDME-16729 (MR !82, not in S1). This ticket moves the pin to that branch and proves the acceptance criteria with tests on top of the existing bridge. Flag `workflowRecovery` stays off by default. The MR goes into the S1 branch; the harness is not run.

Facts that differ from the ticket text: the pin on S1 is already a git ref (`pyproject.toml:57`, branch EPMCDME-16767_workflow-recovery-pod-loss), not registry version 2.3.47; no shared POD_NAME helper exists (`port.py:35`, `pyroscope_config.py:136`, `otel_config.py:73`).

## Scope

1. First commit: change the branch in the `codemie-enterprise` git pin (`pyproject.toml:57`) to EPMCDME-16729. Regenerate `poetry.lock` with `uvx --from poetry==2.4.0 poetry lock`. Check every lock hunk: only the `codemie-enterprise` entry (`poetry.lock:~1702`, version 2.3.48 to 2.3.49, new commit) may change, plus dependency changes the package itself declares. Other drift is reverted or reported.
2. Tests on top of the existing bridge (below).
3. Code change only where a test shows a gap for an acceptance criterion.

## Acceptance criteria

- AC1: The pinned package exposes the heartbeat writer, reader and service from `codemie_enterprise.workflow_recovery`; the same names `loader.py:211` imports still resolve.
- AC2: Enterprise edition, flag on, valid settings: the key `codemie:platform:heartbeat:pod:<pod_id>` exists after one heartbeat interval, with `pod_id`, `heartbeat_at` and `draining: false`.
- AC3: `POD_NAME` set gives `pod_id = POD_NAME`; otherwise the host name.
- AC4: `WORKFLOW_RECOVERY_REDIS_URL` set: the heartbeat goes to that Redis; otherwise to the usual `REDIS_*` settings.
- AC5: Heartbeat write fails (Redis down or wrong URL): the backend keeps running, and no log line contains the password of the URL.
- AC6: After the bridge stops the service, the heartbeat key is not updated again.
- AC7: Two pods on one real Redis: one pod stops; after `PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS` the other pod reads it as stale and reads itself as not stale.
- AC8: Flag false in enterprise edition: no key with prefix `codemie:platform:heartbeat:pod:` is created.
- AC9: Open-source edition (package missing): nothing is written to Redis.
- AC10: No recovery-record or detector logic; nothing sets `draining` true.

## Test approach

- Use the real `WorkflowRecoveryService` through the bridge (`start_workflow_recovery`, `stop_workflow_recovery`) with a real-Redis-compatible fixture for AC2 to AC6, AC8, AC9. Existing fake-service tests in `tests/enterprise/workflow_recovery_service/test_bridge.py` stay unchanged.
- AC5 log check: capture all log records during a failing start and a failing write, with a URL that has a distinctive password; assert the password is absent from messages and exception text.
- AC7 needs real expiry, so it runs against a real Redis. The test is skipped when no Redis is reachable (address from the usual `REDIS_*` settings); it is not run in the unit-test selection by default. Pod 1 and pod 2 are two service instances with different `pod_id` in one process, using `PodHeartbeatReader` from the package to judge stale. Intervals are shortened through settings so the test takes seconds.
- Tests use no package internals beyond its exported names.

## Non-goals

- No new bridge; no change to bridge, port, validation or URL builder unless a test fails for an acceptance criterion.
- No recovery-record logic, no detector logic, nothing sets `draining` true.
- No shared POD_NAME helper and no change to `otel_config.py` or `pyroscope_config.py`.
- No change to the default of the flag `workflowRecovery`; no new settings.
- No change to a published version of the package (a later ticket); no harness run; no SDK, UI or harness edits.
- No change to `service.start()` result handling in the bridge (see Risks).

## Decisions

- Pin = git ref to branch EPMCDME-16729 of codemie-enterprise over a published registry version — user
- Lock regenerated with Poetry 2.4.0 — user
- MR is non-draft and targets the S1 branch — user
- No own bridge; reuse the 16725 bridge — user
- Existing pin text in the ticket (registry 2.3.47) is treated as outdated: the change is a branch swap from EPMCDME-16767 to EPMCDME-16729 over a re-pin from the registry.
- Real-Redis tests skip when Redis is unreachable over failing the suite, because the unit-test run has no Redis by default.
- The port keeps its own `pod_id()` over adding a shared POD_NAME helper, because no helper exists and the ticket forbids neither copy nor scope growth beyond this.
- The bridge ignoring the bool from `service.start()` is left as is over fixing it, because no acceptance criterion needs it.

## Risks

- A branch pin follows the branch head; lock and builds change when 16729 moves. Builds need gitbud access.
- `start()` returning False still logs "started" in the bridge (`bridge.py:110,120`); it is a misleading log, not an AC failure.
- Relock may drift other packages; hunks must be checked.
- Dependency change: the MR description asks a reviewer to post `/sanity` (AGENTS.md).
