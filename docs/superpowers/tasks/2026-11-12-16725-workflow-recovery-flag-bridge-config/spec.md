# EPMCDME-16725 (backend) - Workflow recovery flag, bridge and settings - Spec

Source: approved story `/Users/oleg_sotnichenko/codemie-dev/docs/stories/2026-11-02-workflow-recovery-flag-bridge-config/story.md` (D1-D20 are fixed, except D19 as changed below). Facts about today's code: `technical-analysis.md` in this folder. Size L. MR targets branch `EPMCDME-16767_workflow-recovery-pod-loss`.

## Goal

One flag `features:workflowRecovery` (off by default) starts the `codemie_enterprise.workflow_recovery` service in enterprise pods. The bridge validates ~21 env settings, injects a minimal `RecoveryBackendPort`, and stops the service on shutdown. OSS without the package starts as today. No heartbeat, record or detector logic.

## Behaviour

- Flag: add component `features:workflowRecovery` with `enabled: false` to `config/customer/customer-config.yaml`, with the same "customer ConfigMap must add it" comment as `features:workspaceScriptBridge`. Absent = off. No admin/UI entry (D11).
- Read once at startup in `lifespan`, right after the customer config is warmed (`_warm_customer_config`) and before the config refresh is scheduled, via the existing `is_workflow_recovery_enabled()`. A later flag change or config refresh does not start or stop the service; it needs a restart. The helper stays live for checkpoint policy (`workflows/workflow.py:1141`); that difference is accepted — user.
- Loader: add a `codemie_enterprise.workflow_recovery` try/except ImportError block to `enterprise/loader.py` (`HAS_WORKFLOW_RECOVERY`, `has_workflow_recovery()`), re-exported in `enterprise/__init__.py`. Import opens no Redis connection. Flag true plus no package, or a package without the module: one log line with the reason, backend runs.
- Start: when enterprise + flag true, the bridge builds settings, validates, builds the port, starts the service once, stores it on `app.state`, and logs one line "recovery service started" (no claim of a heartbeat; Redis host and port only, never the password). `start()` is bounded by a bridge-owned constant timeout (30 s, no new setting); a timeout counts as a start failure. When off: one line "recovery off" with the reason (flag off / package missing / invalid settings / start failed).
- Stop: `_shutdown_services` stops the service in try/except (plugin service precedent).
- Fail open: any validation or start failure (including a raise or timeout in `start()`) logs the reason (exception type and setting names only, never values) and leaves recovery off; the lifespan completes and the backend runs.
- One worker: flag-on supports one worker per pod (one `pod_id` per process); the default `WORKERS` is 1.

## Settings

- ~21 flat fields in `Config` with the story defaults and names (the list in the story is the contract). `WORKFLOW_RECOVERY_REDIS_URL` defaults to unset.
- The numeric fields must tolerate a non-number in the env, so that `Config` still loads and the bridge can name the bad setting and keep recovery off. The annotation form is left to the plan.
- Validation in the bridge (D5, D10, D20): all seconds/items settings are numbers > 0; dead-after >= 3x heartbeat interval; lease stale >= 3x lease renew; leader TTL > leader renew; heartbeat retention > dead-after. Exactly 3x passes.
- Jitter, mass-orphan threshold and missing-record action: the bridge adds no check. The package model keeps its rule: jitter in (0,1], threshold in (0,1], a known action. Jitter 0 is invalid: recovery stays off with the reason in the log. This changes story D19 (the bridge does not validate these; the package does, and 0 is not accepted) — user, answers AR-5. The bridge catches the package `ValidationError` in the same fail-open path (log field names, recovery off). No duplicate range checks in the bridge. Wider range checks belong to the later child mass-outage-bridge (EPMCDME-16792).
- Redis (D9, D18): if `WORKFLOW_RECOVERY_REDIS_URL` is set, pass only it. Else build one URL from `REDIS_HOST/PORT/DB/PASSWORD/SSL`: `rediss://` when SSL is on, password URL-quoted. Add `ssl_cert_reqs` (from `REDIS_SSL_CERT_REQS`) to the URL only when the scheme is `rediss://`; never for `redis://`. Reason: redis-py 5.3.1 `from_url` reads `ssl_cert_reqs` from the query only for `rediss://` (SSLConnection, cert_reqs applied), and for `redis://` the parameter raises TypeError at connect — user, answers AR-1. `REDIS_*` timeouts are not mapped; the package has its own `WORKFLOW_RECOVERY_REDIS_OPERATION_TIMEOUT_SECONDS`.
- Masking: add `WORKFLOW_RECOVERY_REDIS_URL` to the explicit drop list in `Config.to_safe_dict` (`config.py:1284`), as `PG_URL` is. The key is dropped, not partly masked. The built URL is never logged.

## Port

- A class in the bridge implementing `RecoveryBackendPort`. `pod_id()` returns `POD_NAME`, else `socket.gethostname()` (same rule as `pyroscope_config.py:136`). `has_local_capacity`, `is_draining` (sync) and `list_recovery_candidates`, `mark_execution_recovering`, `mark_execution_triage`, `resume_locally` (all `async def`, as the package Protocol awaits them) raise one named `WorkflowRecoveryNotImplementedError` (subclass of `NotImplementedError`).
- No `codemie.*` import by the package (D3); the bridge imports package names only through `loader` or lazily inside functions.

## Name clash

The flat module `enterprise/workflow_recovery.py` stays unchanged: `is_workflow_recovery_enabled` keeps its dotted path (patched by five test files, used at `workflows/workflow.py:1141`). The bridge lives in a new folder with a different name, `enterprise/workflow_recovery_service/`.

## Dependency pin

- In `pyproject.toml` replace the registry version of `codemie-enterprise` with a git dependency on the gitbud repo `epm-cdme/codemie-enterprise`, branch `EPMCDME-16767_workflow-recovery-pod-loss`, still `optional = true`, extra `enterprise` kept. Regenerate `poetry.lock` (git entry, new content-hash).
- The pin is deliberate: branch `EPMCDME-16767` is the S1 stacked branch and does not go to main — user, answers AR-2. The user returns the pin to a published version before S1 merges to main (recorded in MR !4816). The story AC "pinned version is a published version" moves there; it is out of scope for this ticket, owner = user. The MR description says so.
- Stop condition: the plan and implementation verify `poetry lock` and `poetry check`, and the MR pipeline. If CI cannot fetch the private `codemie-enterprise` git dependency, the run STOPS and tells the user — user.

## Acceptance criteria

1. Shipped customer config reads the flag as off; a config without the component reads off and starts.
2. OSS with flag true starts without error, no recovery module is loaded, nothing is written to Redis.
3. Enterprise + flag false: service not started, one "off" log line with the reason.
4. Enterprise + flag true + valid settings: service started exactly once with the settings and the port; one "started" line; stopped on shutdown.
5. Package without the module: service not started, reason logged, backend runs.
6. Each failed rule (29/10 heartbeat, 29/10 lease, 10/10 leader, 60/60 retention) keeps recovery off with the reason logged; 30/10 and retention 61/60 pass.
7. A non-number, zero or negative seconds/items setting keeps recovery off and the log names the setting.
8. Defaults reach the service unchanged; a set value reaches it.
9. Redis URL unset: URL built from `REDIS_*` (SSL, password, db cases); `ssl_cert_reqs` is in the URL only for `rediss://`, never for `redis://`; set: only that URL passes. A test builds the client from the URL without connecting and asserts `connection_class` is SSLConnection and `cert_reqs` equals the setting.
10. `to_safe_dict` has no `WORKFLOW_RECOVERY_REDIS_URL`.
11. `pod_id` returns `POD_NAME`, else hostname; every other member raises the named error (async ones when awaited).
12. A package `ValidationError` keeps recovery off and the backend running. Jitter 0 is invalid (rule 0 < jitter <= 1), as is jitter 1.5: both give "recovery off" with the reason; jitter 1 passes.
13. Existing `is_workflow_recovery_enabled` tests pass unchanged.
14. `pyproject.toml` and `poetry.lock` pin the git ref, and `poetry lock` and `poetry check` pass. The MR pipeline resolves the dependency; if not, the run stops and tells the user.
15. Flag changed after startup and config refreshed: service state is unchanged until restart.
16. `start()` raises or times out: recovery off, exception type logged, lifespan completes. The success log line makes no heartbeat claim.

## Non-goals

- Heartbeat, recovery record, detector, launcher or drain logic; real port members beyond `pod_id`.
- Bridge range checks for jitter, threshold, action (the package validates them); the MASS_ORPHAN_MIN_EXECUTIONS setting.
- Admin settings or UI entry for the flag; SDK, UI or harness changes (none expected; those repos were not searched).
- Docker, CI or `Makefile` credentials for the private gitbud git dependency.
- Restoring a published `codemie-enterprise` version before S1 merges to main (owner: user, MR !4816).
- Turning the flag off live; hot reload of the flag.
- Moving or renaming `enterprise/workflow_recovery.py`.

## Decisions

- Keep the flat `workflow_recovery.py` and name the bridge folder `workflow_recovery_service/` over turning the module into a package.
- Read the flag once at startup in `lifespan`, right after the customer config warm, over reading it live; a flag change needs a restart — user, answers AR-3.
- Bound `start()` with a 30 s bridge constant over a new setting or no bound.
- Jitter 0 is invalid (package rule 0 < jitter <= 1), recovery off, over accepting 0 as pass-through — user, answers AR-5.
- `ssl_cert_reqs` in the Redis URL only for `rediss://` over adding it for every scheme — user, answers AR-1.
- Drop `WORKFLOW_RECOVERY_REDIS_URL` from `to_safe_dict` via the explicit list over a URL-suffix rule or partial masking.
- Build the Redis URL from `REDIS_*` over a new Redis client path.
- Catch the package `ValidationError` in the fail-open path over duplicating range checks in the bridge.
- Async port stubs raising `WorkflowRecoveryNotImplementedError` (a `NotImplementedError` subclass) over plain `NotImplementedError`.
- Numeric settings kept lenient in `Config` and validated in the bridge over strict typed fields that would stop the backend.
- Git-ref pin by branch in `pyproject.toml` over a commit `rev`; the lock records the commit.
- Keep the git pin on the S1 stacked branch and move the "published version" AC to the S1-to-main step (owner: user) over blocking this MR on a package release — user, answers AR-2.
- Stop the run if CI cannot fetch the private git dependency over adding Docker/CI credentials in this MR — user, answers AR-2.

## Risks

- Private gitbud access for `poetry lock` and Docker builds is unverified (builder stage has only the GCP secret, `Dockerfile:27-33`); handled by the stop condition.
- The 16767 branch API was not checked (local enterprise checkout is on 16729); the plan must check the settings, service and port against the branch before coding.
