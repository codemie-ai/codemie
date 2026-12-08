# Spec: Remove sandbox-shared mode from Code Executor (EPMCDME-15425)

## Intent

Code Executor has two sandbox modes. One is `sandbox-shared`: pooled, long-lived pods with a regex-only security check. The other is `sandbox-jobs`: one Kubernetes Job per execution, with the AST always-block layer. Jobs has been the default since EPMCDME-14806 (commit `c9aaf5b763`). The shared path is extra code to maintain and is the weaker of the two on security, so it is removed for good. After this change Code Executor and the Workspace Script tool run only through jobs. Related context: EPMCDME-14806, EPMCDME-15424, EPMCDME-12781.

## Behaviour after the change

- **Mode resolution** (`models.py:212-216,259-278,414`). An empty value or `sandbox-jobs` resolves to jobs. `sandbox-shared` (case-insensitive) also resolves to jobs, and a WARNING log line says the value is no longer supported and should be removed (`domain=code_executor`). Any other value still raises the existing `ValueError`, whose message now names only `sandbox-jobs`.
- **Code Executor dispatch** (`code_executor_tool.py:511-523`). The tool always validates against the code security policy and then calls `run_via_jobs`. It has no fallback branch.
- **Workspace Script tool** (`workspace_script_runner.py:195-216`). It always uses `_execute_sandbox_script_jobs`. The shared branch and the helpers it inherited from `CodeExecutorTool` go away.
- **Workspace Script Bridge** (`workspace_script_bridge.py:41`). Tool calling no longer depends on the mode. It depends only on `WORKSPACE_SCRIPT_BRIDGE_FEATURE`. The docstring at lines 33-37 is updated.
- **Direct invoke** (`routers/tool.py:117-122`, `config.py:815-817`). This is unchanged. `/v1/tools/code_executor/invoke` still returns 403.
- **Metrics.** The `sandbox_mode` label always reports `sandbox-jobs`.

## Removed

- Shared-only methods in `code_executor_tool.py`: `_run_in_sandbox_with_retry`, `_run_in_sandbox`, `_sandbox_session`, `_acquire_session`, `_validate_code_security`, `_execute_code_sandbox`, `_execute_code_in_locked_session`, `_upload_files_to_sandbox`, `_export_files_from_execution`, `_get_available_pod_name`, `_create_default_pod_manifest`, `_custom_pod_manifest`, `_POD_LOCK_WAIT_MARGIN_SECONDS`. Also `_collect_sandbox_changed_files`, `_is_system_output_path`, `_get_sandbox_file_snapshot` and any other workspace-runner helper that only the shared branch used (`workspace_script_runner.py:38,45-46,145-159`).
- `environment_unavailable` is used by the jobs dispatch (`code_executor_tool.py:534,555`), so it moves from `session_retry.py` to `run_observer.py`, next to `SandboxFailure`. Then `session_retry.py` is deleted whole, together with `SESSION_UNAVAILABLE_MESSAGE`, `SessionNotUsable` and `run_with_session_retry`.
- `llm_sandbox.py` is deleted whole. `apply_llm_sandbox_patch` patches llm-sandbox internals that only `ArtifactSandboxSession` in `session_factory.py` uses, and `is_sandbox_system_file_path` has no caller once `_collect_sandbox_changed_files` is gone. The patch call at `code_executor_tool.py:108-113` and the export in `__init__.py` go too.
- Modules deleted whole: `session_manager.py`, `session_factory.py`, `pod_discovery.py`, `session_retry.py`, `file_upload_service.py`, `llm_sandbox.py`.
- `file_export_service.py` keeps only `store_exported_bytes` and `_publish_line`. The four session methods (lines 66, 92, 124, 154), `_determine_mime_type` and the `SandboxSession` import are removed.
- Config fields and env vars: `session_timeout` / `CODE_EXECUTOR_SESSION_TIMEOUT`, `keep_template` / `CODE_EXECUTOR_KEEP_TEMPLATE`, `skip_environment_setup` / `CODE_EXECUTOR_SKIP_ENVIRONMENT_SETUP`.
- `SandboxMode.SHARED`. The enum keeps `JOBS` only.
- Tests that cover only the removed code: `test_session_manager.py`, `test_session_timer.py`, `test_session_factory.py`, `test_session_retry.py`, `test_file_upload_service_content.py`, the session parts of `test_file_export_service.py`, the shared cases in `test_sandbox_dispatch.py`, and the tests of the removed workspace helpers and `llm_sandbox.py`.

## Acceptance criteria

1. No code path selects or runs a shared/pooled sandbox. A repo grep for `SandboxMode.SHARED` and for `session_manager`/`session_factory`/`pod_discovery`/`session_retry`/`file_upload_service`/`llm_sandbox` imports finds nothing. Code Executor and the Workspace Script tool still import and load.
2. `CODE_EXECUTOR_SANDBOX_MODE` unset, empty or `sandbox-jobs` resolves to jobs, with no warning.
3. `CODE_EXECUTOR_SANDBOX_MODE=sandbox-shared` (any case) resolves to jobs and logs a warning once per process. The warning names the value, says to remove it, and points to the README migration section. Tool init and bridge resolution do not raise.
4. Any other value (for example `pods-isolated`, `foo`) still raises `ValueError`.
5. A Code Executor run in the assistant/tool flow goes through `run_via_jobs`. A test with a mocked runner covers a `print("hi")` execution that returns `hi`.
6. The Workspace Script tool always takes the jobs path, and the bridge enables tool calling whenever its feature flag is on, whatever value the mode variable has.
7. `/v1/tools/code_executor/invoke` returns 403 with the existing message (`test_tool.py:178-193` still passes).
8. Every test fixture or helper that defaulted to or forced SHARED is moved to JOBS (`test_execute_workspace_script_tool.py:181,269`, `test_execution_modes.py:217`, `test_code_executor_tool.py:251`, `test_workspace_script_bridge.py:260`, `test_agent_workspace_toolkit.py:44-56`, `test_models.py:586-642`). Metrics assertions expect `sandbox-jobs`. Tests that patch or assert the removed helpers and fields are updated or deleted: `test_export_path_validation.py:74,98-101`, `test_executor_not_configured.py:38`, `test_security_config.py:213,228`, `test_execution_modes.py:161,172,197,281`, `test_code_executor_tool.py:51-116,266-294`, `test_models.py:55,70-71,86-92,325-331,385-392,448-450`, `test_execute_workspace_script_tool.py:52,282,379-386`.
9. Deployment templates and env examples (`deploy-templates/`, `.env.example`, `standalone/.env.standalone.example`, `docker-compose.yml`, `docker/k3s/manifests/`) do not mention shared mode or the three removed env vars.
10. The code_executor `README.md`, `default_security_policies.yaml:19-20` and the docstrings (`models.py`, `batch_job_runner.py:19`, `code_executor_tool.py:198-212`, `workspace_script_bridge.py:33-37`) describe jobs as the only execution path. They no longer call shared "the default".
11. The README has a "Migration: sandbox-shared removed (EPMCDME-15425)" section. It covers: a leftover value now runs on jobs and logs a warning; the three removed env vars; the `sandbox-shared` metrics label disappearing; and references to EPMCDME-14806, EPMCDME-15424 and EPMCDME-12781. It also lists what a deployment that pinned `sandbox-shared` must check before it upgrades:
    1. The executor Role grants batch `jobs`/`jobs/status` create/get/list/watch/delete. The chart's Role grants these only when `features.tools.code_executor.rbac.enabled` is on (`values.yaml:259-260`, default false).
    2. The RuntimeClass named by `CODE_EXECUTOR_RUNTIME_CLASS_NAME` (default `gvisor`, `models.py:391`) exists, together with the tolerations it needs.
    3. `CODE_EXECUTOR_MAX_POD_POOL_SIZE` now caps concurrent executions per replica, and every run starts its own pod. Size it and the namespace quota to match.
    4. Code that uses `exec`/`eval`/`__import__` is now blocked by the AST layer, and files no longer persist between runs.
    5. If `workspaceScriptBridge` is on, script tool calling turns on with the upgrade. Rollout gates 1-9 in the README (`README.md:422-440`, deny-all egress first) must be checked before that.
    6. After the upgrade, run the cleanup step for orphaned pooled pods: `kubectl delete pod -n <executor namespace> -l 'app=codemie-executor,!job-name'`. This leaves running Job pods alone; they carry the same `app` label but also `job-name`.
12. `CHANGELOG.md` `## [Unreleased]` has an EPMCDME-15425 entry for the removal and the migration.
13. Verification steps include a manual check: an assistant runs `print("hi")` and gets `hi`, and a direct invoke gets 403. They also include the orphaned-pod cleanup from AC11, verified with `kubectl get pod -l 'app=codemie-executor,!job-name'` returning nothing.

## Non-goals

- Changing `deploy-templates/templates/code-executor-rbac.yaml`. A check in the main session found that `batch_job_runner.py` uses jobs create/read_status/delete, pods list, pods/log get and pods/exec, and never creates or deletes pods directly. So the pod `create`/`delete` verbs look unused by jobs mode. Narrowing them is left to a follow-up ticket, after a deployment test. That follow-up waits until the orphaned-pod cleanup (AC11) has run in every environment, because pod `delete` is how the service account removes those pods.
- Changing `HTTP_BLOCKED_TOOLS` or the 403 behaviour.
- Building a real end-to-end Kubernetes smoke-test harness.
- Removing the `llm-sandbox` dependency. Jobs and security code still use it (`models.py:27`, `code_executor_tool.py:27-28`).
- Changing `max_pod_pool_size` or `pod_name_prefix`. Jobs uses both (`batch_job_runner.py:154,190`).
- Changing behaviour of the jobs path itself.
- Updating external dashboards or alerts.

## Decisions

- A leftover `sandbox-shared` resolves to jobs with a warning, over rejecting it with an error or keeping a time-limited alias (AC4 behaviour) — user
- The shared code path, its modules and its tests are fully removed, over only blocking the mode from being selected (removal scope) — user
- `session_timeout`, `keep_template` and `skip_environment_setup` and their env vars are removed and listed in the migration note, over keeping them with an "ignored" warning (shared-only settings) — user
- RBAC stays unchanged, and narrowing pod create/delete goes to a follow-up ticket, over narrowing it here (RBAC scope) — user
- The `SandboxMode` enum and the `sandbox_mode` field are kept with `JOBS` as the only member, over deleting them (keeps the metrics label source and the `from_env` contract)
- The `sandbox_mode` metrics label is kept and always reports `sandbox-jobs`, over dropping the label (dashboard continuity)
- Release notes go in the CHANGELOG Unreleased entry plus a README migration section, over a separate release-notes file (follows the EPMCDME-13877 precedent, `README.md:25-53`)
- AC7 is covered by a mocked-runner `print("hi")` test plus a manual assistant check, over a new real-cluster smoke test (no automated smoke test exists to reuse)
- `environment_unavailable` moves to `run_observer.py` and `session_retry.py` is deleted whole, over keeping `session_retry.py` for that one helper (how to delete mixed modules)
- `llm_sandbox.py` is deleted whole, patch included, over keeping `apply_llm_sandbox_patch` or `is_sandbox_system_file_path` (neither has a consumer once shared mode is gone)
- `file_export_service.py` is cut to `store_exported_bytes` and `_publish_line`, over leaving the split to the builder (how to split the export service)
- Deployments that pinned `sandbox-shared` get their jobs preconditions and the bridge rollout gates in the migration section, with the warning pointing there, over changing the user's accept-with-warning decision (operator readiness for jobs)
- The `sandbox-shared` warning is logged once per process, over logging it on every `from_env` call (log noise)

## Left to the builder

- none

## Risks

- External dashboards or alerts that filter on `sandbox_mode="sandbox-shared"` lose their data. Nobody has checked whether any exist.
- A deployment that pinned `sandbox-shared` and skips the AC11 checklist fails at run time, not at startup: each run waits up to 90 s and then fails with "environment unavailable".
- Nobody has checked which environments still set `sandbox-shared`, or which of them also have `workspaceScriptBridge` on.
- The RBAC narrowing follow-up does not have a ticket yet.
