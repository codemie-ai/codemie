# Remove sandbox-shared mode (EPMCDME-15425) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Code Executor and the Workspace Script tool run only through sandbox-jobs; the shared (pooled) path, its modules, settings and tests are gone, and a leftover `sandbox-shared` value resolves to jobs with a one-time warning.

**Architecture:** Cut the callers first (tool dispatch, workspace runner, bridge gate), then delete the now-unreferenced session stack, then shrink the config. Docs and release notes come last. Paths are relative to `src/codemie_tools/data_management/code_executor/` (tests: `tests/codemie_tools/data_management/code_executor/`) unless given in full.

**Tech Stack:** Python, Pydantic, pytest/unittest, `unittest.mock`.

**Spec:** `docs/superpowers/tasks/2026-12-02-epmcdme-15425/spec.md`

Commit per task using the repository's existing convention.

## Global Constraints

- Leave unchanged: `deploy-templates/templates/code-executor-rbac.yaml`, `HTTP_BLOCKED_TOOLS` and the 403 in `routers/tool.py`, the `llm-sandbox` dependency in `pyproject.toml`, the `max_pod_pool_size`/`pod_name_prefix` fields and defaults, and the behaviour of `batch_job_runner.py`/`run_via_jobs`.
- `SandboxMode` keeps `JOBS = "sandbox-jobs"` only. The `sandbox_mode` field and the metrics label stay and always report `sandbox-jobs`.
- Logs use the `key=value ..., domain=code_executor` format.

## Review Focus

- `CODE_EXECUTOR_SANDBOX_MODE=Sandbox-SHARED` (mixed case) must resolve to jobs and warn, not raise (Task 5 test).
- Repeated `from_env()` calls (every tool init, the bridge, sandbox_restrictions) must log the warning only once per process (Task 5 test).
- `pods-isolated` / `foo` must still raise after the alias is added (Task 5 test).
- After `llm_sandbox.py` is deleted, `import` of `code_executor_tool` and `workspace_script_runner` must succeed (Task 4 import test).
- The bridge gives tool calling with the feature on and the mode env set to `sandbox-shared` (Task 3 test).

---

### Task 1: Code Executor dispatch is jobs-only

**Files:**
- Modify: `run_observer.py` (add `environment_unavailable` next to `SandboxFailure` at :48, body moved verbatim from `session_retry.py:28`)
- Modify: `code_executor_tool.py`: imports :38-61, patch call :107-113, class docstring :198-212, dispatch :506-555, and every shared-only member listed in spec "Removed" bullet 1
- Test: `test_sandbox_dispatch.py`, `test_code_executor_tool.py`, `test_execution_modes.py`, `test_export_path_validation.py`, `test_executor_not_configured.py`, `test_security_config.py`

**Interfaces:**
- Produces: `run_observer.environment_unavailable(detail: str) -> str`. `code_executor_tool` no longer imports `session_manager`, `session_retry`, `file_upload_service` or `llm_sandbox`.

- [ ] **Step 1: Write the failing tests** in `test_sandbox_dispatch.py`. `test_print_hi_runs_via_jobs`: build the tool with default config, patch `code_executor_tool.run_via_jobs` to return `"hi"`, call `execute('print("hi")')`, and assert the result is `"hi"` and the mock was called once. `test_dispatch_has_no_shared_fallback`: assert `not hasattr(CodeExecutorTool, "_run_in_sandbox_with_retry")`. `test_environment_unavailable_lives_in_run_observer`: `from ...run_observer import environment_unavailable`.
- [ ] **Step 2:** Run `pytest tests/codemie_tools/data_management/code_executor/test_sandbox_dispatch.py -v`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement.** `execute` always calls `_validate_code_security_policy(code)` and then `run_via_jobs(...)` with the same arguments, with no `if` and no fallback. Remove the `NotOpenSessionError` except branch, its import and the `SESSION_UNAVAILABLE_MESSAGE` use. Import `environment_unavailable` from `run_observer`. Delete the shared-only members and the `apply_llm_sandbox_patch` call/import. Keep `_format_execution_result`, `_log_execution_timing`, `_store_exported_bytes`, `_export_service` and `_validate_code_security_policy`. Rewrite the class docstring :198-212 to describe one Job per execution.
- [ ] **Step 4: Update the tests.** Delete the shared dispatch cases in `test_sandbox_dispatch.py` (:38-90, :288, :327, :479-525) and change the metrics assertion at :575 to `"sandbox-jobs"`. In `test_code_executor_tool.py` delete or retarget :51-116 and :266-294 and switch :251 to `SandboxMode.JOBS`. In `test_execution_modes.py` drop the `SandboxSessionManager` patches (:161, :172, :197, :281) in favour of patching `run_via_jobs`, and switch :217 to JOBS. Fix the removed-helper patches in `test_export_path_validation.py:74,98-101`, `test_executor_not_configured.py:38` and `test_security_config.py:213,228`.
- [ ] **Step 5:** Run `pytest tests/codemie_tools/data_management/code_executor -v`. Expected: PASS. The test files of modules that Task 4 deletes still pass, because the modules still exist.

Test-first: yes — `test_print_hi_runs_via_jobs` / `test_dispatch_has_no_shared_fallback` fail while the shared fallback branch exists.

### Task 2: Workspace Script tool is jobs-only

**Files:**
- Modify: `src/codemie_tools/data_management/workspace/workspace_script_runner.py:36-46,145-216`
- Test: `tests/codemie_tools/data_management/workspace/test_execute_workspace_script_tool.py`

**Interfaces:**
- Consumes: Task 1's `CodeExecutorTool` without the shared helpers.

- [ ] **Step 1: Write the failing test.** `test_workspace_script_always_uses_jobs`: build a runner with default config, patch `_execute_sandbox_script_jobs`, call `execute_script("main.py")`, and assert it was called once. Add `test_shared_helpers_removed`: assert `not hasattr(WorkspaceScriptRunner, "_collect_sandbox_changed_files")`.
- [ ] **Step 2:** Run the file. Expected: `test_shared_helpers_removed` FAILS.
- [ ] **Step 3: Implement.** `_execute_sandbox_script` calls `_execute_sandbox_script_jobs` unconditionally. Delete lines 198-218, `_collect_sandbox_changed_files`, `_get_sandbox_file_snapshot`, the module-level `_is_system_output_path`, and the imports of `is_sandbox_system_file_path`, `SandboxMode` and `FileExportService` if they are now unused. Keep `_get_input_file_hashes`/`_hash_content`, because the jobs path at :236 uses them.
- [ ] **Step 4: Update the tests.** `_make_runner` (:181) defaults to `SandboxMode.JOBS`, and so does :269. Delete `test_workspace_script_shared_mode_still_uses_sandbox_session` (`test_sandbox_dispatch.py:445`) and the removed-helper tests at :52, :282 and :379-386. Run `pytest tests/codemie_tools/data_management/workspace -v`. Expected: PASS.

Test-first: yes — `test_shared_helpers_removed` fails while the shared helpers exist.

### Task 3: Bridge tool calling ignores the sandbox mode

**Files:**
- Modify: `src/codemie/service/workspace_script_bridge.py:21,33-42`
- Test: `tests/codemie/service/test_workspace_script_bridge.py:260`, `tests/codemie_tools/data_management/workspace/test_agent_workspace_toolkit.py:44-56`

- [ ] **Step 1: Write the failing test.** Rewrite the test at `test_workspace_script_bridge.py:260`: with the bridge feature on and `CODE_EXECUTOR_SANDBOX_MODE=sandbox-shared`, `resolve_tool_calling_settings` returns non-None settings. Keep a feature-off case that returns None.
- [ ] **Step 2:** Run the file. Expected: FAIL (returns None today).
- [ ] **Step 3: Implement.** Remove the `sandbox_mode != JOBS` check at :41-42 and the `SandboxMode` import if it is now unused. Keep the `from_env()` call if it supplies other settings. Rewrite the :33-37 docstring so the only gate is `WORKSPACE_SCRIPT_BRIDGE_FEATURE`.
- [ ] **Step 4:** Move the SHARED fixtures in `test_agent_workspace_toolkit.py:44-56` to JOBS. Run both files. Expected: PASS. This passes before Task 5 because the validator still maps the string to SHARED and the gate no longer reads it.

Test-first: yes — the bridge returns None for `sandbox-shared` with the feature on.

### Task 4: Delete the session stack and cut FileExportService

**Files:**
- Delete: `session_manager.py`, `session_factory.py`, `pod_discovery.py`, `session_retry.py`, `file_upload_service.py`, `llm_sandbox.py`
- Delete tests: `test_session_manager.py`, `test_session_timer.py`, `test_session_factory.py`, `test_session_retry.py`, `test_file_upload_service_content.py`, and any `llm_sandbox` test
- Modify: `file_export_service.py` (keep `store_exported_bytes` and `_publish_line`; remove the methods at :66, :92, :124, :154, `_determine_mime_type` and the `SandboxSession` import :31), `__init__.py:29,32,38` (drop the `apply_llm_sandbox_patch` export)
- Test: `test_file_export_service.py` (drop the session tests), new `test_package_imports.py`

- [ ] **Step 1: Write the failing test** `test_package_imports.py`. It imports `code_executor_tool` and `workspace_script_runner`, asserts `"apply_llm_sandbox_patch" not in code_executor.__all__`, and asserts `importlib.util.find_spec` is None for each deleted module.
- [ ] **Step 2:** Run it. Expected: FAIL on the `__all__` and find_spec assertions.
- [ ] **Step 3: Implement** the deletions and the cut.
- [ ] **Step 4:** Run `grep -rnE "SandboxMode\.SHARED|session_manager|session_factory|pod_discovery|session_retry|file_upload_service|code_executor\.llm_sandbox|apply_llm_sandbox_patch" src tests`. Expected: no hits (Task 5 removes any `SandboxMode.SHARED` hit in `models.py`/`test_models.py`). Then run `pytest tests/codemie_tools/data_management -v`. Expected: PASS.

Test-first: yes — `test_package_imports.py` fails while the modules and the export exist.

### Task 5: Config: JOBS-only enum, sandbox-shared alias with a one-time warning, shared fields removed

**Files:**
- Modify: `models.py:40-44` (enum), `:194-195,212-216` (descriptions), `:259-278` (validator), `:374-375,414` (`from_env` docstring/env), and the `session_timeout`/`keep_template`/`skip_environment_setup` fields with their `from_env` reads
- Test: `test_models.py` (:55, :70-71, :86-92, :325-331, :385-392, :448-450, :586-642)

**Interfaces:**
- Produces: module-level `_SHARED_MODE_WARNED: bool = False` in `models.py`. Tests reset it with `monkeypatch.setattr(models, "_SHARED_MODE_WARNED", False)`.

- [ ] **Step 1: Write the failing tests.**
  - `test_sandbox_shared_resolves_to_jobs_with_warning`: parametrize over `"sandbox-shared"` and `"Sandbox-SHARED"`. Assert `sandbox_mode is SandboxMode.JOBS`. Assert one WARNING record whose message contains `sandbox-shared`, `remove` and `Migration: sandbox-shared removed (EPMCDME-15425)`.
  - `test_sandbox_shared_warning_once_per_process`: two `from_env()` calls with the env set produce one WARNING.
  - `test_jobs_or_empty_no_warning`: unset, `""` and `"sandbox-jobs"` give JOBS and no WARNING.
  - `test_unknown_mode_raises`: `foo` and `pods-isolated` raise `ValueError`, and the message names `sandbox-jobs` but not `sandbox-shared`.
  - `test_shared_only_fields_removed`: `"session_timeout"`, `"keep_template"` and `"skip_environment_setup"` are not in `CodeExecutorConfig.model_fields`.
- [ ] **Step 2:** Run `pytest tests/codemie_tools/data_management/code_executor/test_models.py -v`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement.** Remove `SandboxMode.SHARED`. In the validator, a lowercased `sandbox-shared` returns `JOBS`, and on first occurrence it logs the WARNING (`domain=code_executor`) and sets the flag. Remove the three fields and their env reads (`CODE_EXECUTOR_SESSION_TIMEOUT`, `CODE_EXECUTOR_KEEP_TEMPLATE`, `CODE_EXECUTOR_SKIP_ENVIRONMENT_SETUP`). Rewrite the descriptions and docstrings so jobs is the only mode.
- [ ] **Step 4:** Replace `test_sandbox_mode_string_shared` and `test_from_env_reads_sandbox_mode_shared`, and update or delete the field tests at the listed lines. Run `pytest tests/codemie_tools tests/codemie/service/test_workspace_script_bridge.py -v`. Expected: PASS.

Test-first: yes — `test_sandbox_shared_resolves_to_jobs_with_warning` fails because the value maps to SHARED today.

### Task 6: Docs, deployment examples and release notes

**Files:**
- Modify: code_executor `README.md` (:15, :17, :48-53, :85, :204, :250, :271-272, :434, plus a new migration section next to the EPMCDME-13877 one at :25-53), `default_security_policies.yaml:19-20`, `batch_job_runner.py:19` docstring, `CHANGELOG.md` `## [Unreleased]`
- Check: `.env.example`, `standalone/.env.standalone.example`, `deploy-templates/`, `docker-compose.yml`, `docker/k3s/manifests/`

- [ ] **Step 1:** Make these edits:
  - Rewrite the README and YAML text so jobs is the only execution path, and drop every "shared is the default" claim.
  - Add the section `## Migration: sandbox-shared removed (EPMCDME-15425)` with every item from spec AC11: the warning-and-jobs fallback, the three removed env vars, the `sandbox-shared` metrics label going away, references to EPMCDME-14806, EPMCDME-15424 and EPMCDME-12781, and pre-upgrade checks 1-6 copied verbatim, including `kubectl delete pod -n <executor namespace> -l 'app=codemie-executor,!job-name'`.
  - Add `- [EPMCDME-15425](<jira link>) ...` under Unreleased in the existing link format.
  - Run `grep -rnE "sandbox-shared|SESSION_TIMEOUT|KEEP_TEMPLATE|SKIP_ENVIRONMENT_SETUP"` on the checked paths and remove any hit. The two env example files could not be read during planning. Do not touch `code-executor-rbac.yaml`.

Test-first: no — documentation and config text only.

---

## Negative-constraint pass

- Keep RBAC unchanged: Task 6 forbids editing `code-executor-rbac.yaml`, and no task touches it.
- Keep `HTTP_BLOCKED_TOOLS` and the 403: no task touches `routers/tool.py` or `config.py`, and `test_tool.py:178-193` stays.
- Keep the `llm-sandbox` dependency: Task 4 deletes the local `llm_sandbox.py` module only, and `pyproject.toml` is untouched.
- Keep `max_pod_pool_size`/`pod_name_prefix`: Task 5 removes only the three shared fields.
- Keep jobs-path behaviour: Task 1 keeps the `run_via_jobs` arguments, and no task edits `batch_job_runner.py` beyond its docstring.
- No end-to-end Kubernetes harness: Task 1 uses a mocked runner.
- Update no external dashboards: no task does.
- Do not reject `sandbox-shared`: Task 5 aliases it with a warning.
