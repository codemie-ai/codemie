# Technical Research

**Task**: code_executor sandbox config deployment
**Generated**: 2026-12-02
**Research path**: filesystem

---

## 1. Original Context

Jira EPMCDME-15425 — the full ticket text (summary, description, acceptance criteria) is in docs/superpowers/tasks/2026-12-02-epmcdme-15425/ticket.local.md; read it first. Summary: Deprecate and remove sandbox-shared / shared (pooled) mode for Code Executor so it uses only the sandbox-jobs execution path. Covers code, CODE_EXECUTOR_SANDBOX_MODE handling (safe behaviour when sandbox-shared is still configured), deployment templates/env examples, documentation, release notes, regression tests. Direct invocation via /v1/tools/code_executor/invoke must stay disabled (403).

---

## 2. Codebase Findings

All paths below are relative to `src/codemie_tools/data_management/code_executor/` unless they are given in full.

### Existing Implementations

**Purpose A: choosing the sandbox mode from configuration**
- `models.py:40-44`: `SandboxMode` enum with `SHARED = "sandbox-shared"` and `JOBS = "sandbox-jobs"`.
- `models.py:212-216`: the `sandbox_mode` field defaults to `JOBS`. Its description still lists `'sandbox-shared' (pooled long-lived pods)`.
- `models.py:259-278`: `validate_sandbox_mode` turns an empty value into JOBS, lowercases the value, and maps `sandbox-shared` to SHARED and `sandbox-jobs` to JOBS. Any other value raises `ValueError("Invalid sandbox_mode: ... Must be 'sandbox-shared' or 'sandbox-jobs'")`.
- `models.py:414`: `from_env` reads `CODE_EXECUTOR_SANDBOX_MODE` with default `"sandbox-jobs"`. Docstring at `models.py:374-375`.
- `from_env` is called from `code_executor_tool.py:261` (every tool `__init__`), `sandbox_restrictions.py:36` and `src/codemie/service/workspace_script_bridge.py:41`. An invalid value therefore raises wherever the tool or the bridge is built. There is no startup-time check.

**Purpose B: the shared (pooled) execution path, which is the thing being removed**
- `code_executor_tool.py:511-523`: dispatch. If `sandbox_mode == JOBS`, it calls `_validate_code_security_policy` and then `run_via_jobs(...)`. Otherwise it falls through to `_run_in_sandbox_with_retry` (shared).
- Methods in `code_executor_tool.py` used only by shared mode:
  - `_run_in_sandbox_with_retry` (~561) and `_run_in_sandbox` (~574): pod lock and session timer refresh
  - `_sandbox_session` (~662) and `_acquire_session` (~673): `SandboxSessionManager.get_session`
  - `_validate_code_security` (~722): `session.is_safe`, regex-only, no AST layer
  - `_execute_code_sandbox` (~787) and `_execute_code_in_locked_session`
  - `_upload_files_to_sandbox` (~643) and `_export_files_from_execution` (~954)
  - `_get_available_pod_name` (320, already marked DEPRECATED, returns None), `_create_default_pod_manifest` (342), `_custom_pod_manifest` (228) and `_POD_LOCK_WAIT_MARGIN_SECONDS` (72)
- Modules whose only consumers are the shared path:
  - `session_manager.py` (590 lines; imported only by `code_executor_tool.py:55,807`)
  - `session_factory.py` (293) and `pod_discovery.py` (291) (imported only by `session_manager.py:38-39`)
  - `session_retry.py` (65; only `code_executor_tool.py:56-61`)
  - `file_upload_service.py` (session-based; only `code_executor_tool.py:39`)
- Config fields read only by the shared stack:
  - `session_timeout` (`session_factory.py:268`, `llm_sandbox.py:68`)
  - `keep_template` (`session_factory.py:85`)
  - `skip_environment_setup` (`session_factory.py:270`, `llm_sandbox.py:94`)

**Purpose C: the jobs path that remains**
- `batch_job_runner.py`: `run_via_jobs` and `BatchJobRunner` (one `V1Job` per execution).
- Jobs mode uses the Kubernetes calls `create_namespaced_job` (363), `read_namespaced_pod_log` (543), `list_namespaced_pod` (570), `delete_namespaced_job` (586) and an exec tar channel. It also uses `job_bridge.py`, `exec_runner.py`, `tool_call_channel.py` and `k8s_client_manager.py`.
- `max_pod_pool_size` sizes the jobs semaphore (`batch_job_runner.py:154`). `pod_name_prefix` names the Job (`:190`). Both are shared with the pooled path.

**Purpose D: the workspace script tool, which has a second mode switch**
- `src/codemie_tools/data_management/workspace/workspace_script_runner.py:195`: `if sandbox_mode == JOBS` goes to `_execute_sandbox_script_jobs`. Otherwise lines 198-216 run through the inherited shared helpers: `_sandbox_session`, `_upload_files_to_sandbox`, `_validate_code_security`, `_execute_code_sandbox`, `_collect_sandbox_changed_files` and `_export_files_from_execution`.
- `src/codemie/service/workspace_script_bridge.py:41`: tool calling is off when the mode is not JOBS. The docstring at lines 33-37 explains this by "a pooled sandbox has none".

**Purpose E: blocking direct HTTP invocation**
- `src/codemie/rest_api/routers/tool.py:117-122`: `invoke_tool` raises 403 `"Direct invocation of '{tool_name}' via this endpoint is disabled."` when the name is in `config.HTTP_BLOCKED_TOOLS`.
- `src/codemie/configs/config.py:815-817`: the default is `["code_executor"]`.
- This does not depend on the sandbox mode.

**Other touched code**
- `file_export_service.py`: has session-based methods (lines 66, 92, 124, 154) and also `store_exported_bytes`. The latter is used by the jobs path (`code_executor_tool.py` `_store_exported_bytes`) and by the workspace runner.
- `llm_sandbox.py`: `apply_llm_sandbox_patch` is applied when `code_executor_tool.py:107-110` loads (it patches the llm-sandbox k8s upload). `is_sandbox_system_file_path` is used by `workspace_script_runner.py:38`.

### Decisions Already in the Code
- Jobs became the default in commit `c9aaf5b763` ("EPMCDME-14806: Default sandbox mode to sandbox-jobs"). Earlier history: `52415c1d7b` (EPMCDME-12784) added jobs mode and `222a1eaef8` made shared the default.
- An unknown mode value fails closed: `models.py:276` raises. The only silent fallback is for an empty value.
- Precedent for a renamed or deprecated config value: `security_threshold` accepts `"SAFE"` as a deprecated alias (`models.py:321-322`) and documents it in `from_env` (`models.py:369`). There is also a precedent for a migration section in the README: "Migration: CODE_EXECUTOR_SECURITY_THRESHOLD semantics changed (EPMCDME-13877)" (`README.md:25-53`).
- Precedent for a removed enum value: `test_models.py` has `test_sandbox_mode_pods_isolated_string_no_longer_valid`. An earlier `pods-isolated` mode was removed and its string now raises.
- The direct-invoke block is a config list (`HTTP_BLOCKED_TOOLS`), not tied to the sandbox mode.
- The metrics label `sandbox_mode` is a free string from `config.sandbox_mode.value`. Workspace runs report `"unknown"` when no runner was built.

### Task Statements Checked Against the Code
- "jobs mode the default" holds (`models.py:213,414`).
- "Direct invocation ... returns 403 with message ..." holds (`tool.py:118-122`, `config.py:815`). A test exists (`tests/codemie/rest_api/routers/test_tool.py:178`).
- "Code Executor references to multiple sandbox modes, including legacy sandbox-shared" holds. See Purposes A, B and D and the docs list below.
- "Deployment templates and environment examples no longer promote shared mode": nothing in `deploy-templates/`, `docker-compose.yml`, `standalone/` or `docker/k3s/manifests/` sets `CODE_EXECUTOR_SANDBOX_MODE`. `deploy-templates/values.yaml:242` only says "(sandbox-jobs mode only)". `.env.example` and `standalone/.env.standalone.example` were not readable (a hook blocks `.env` paths), so whether they mention shared mode is **unverified**.
- "Existing Code Executor smoke test ... print("hi")": I found no automated `print("hi")` smoke test. The README "Smoke check" (`README.md:442-464`) is for the Workspace Script Bridge SDK. This is **unverified**: it comes from the user's manual evidence.
- "Security context exists around sandbox-shared": holds. `README.md:48-53`, `models.py:194-195` and `default_security_policies.yaml:19-20` state that the shared path skips the AST always-block layer. These texts still call SHARED "the default", which has been stale since EPMCDME-14806.

### Consumers of Changed Contracts
Contracts: `SandboxMode.SHARED`, the string `sandbox-shared`, the shared-only helpers and modules.
- `SandboxMode` importers:
  - `code_executor_tool.py:44,511`
  - `workspace_script_runner.py:39,195`
  - `src/codemie/service/workspace_script_bridge.py:21,41`
  - `__init__.py` exports `ExecutionMode`, not `SandboxMode`
- `sandbox_mode.value` consumers (metrics label values):
  - `code_executor_tool.py:473,507,924`
  - `src/codemie/service/agent_workspace_service.py:714`
  - `src/codemie_tools/base/execution_timing.py:128`
  - `src/codemie/service/monitoring/code_execution_monitoring_service.py:58,81,150`
  - `metrics_constants.py:143`
  - Dashboards outside the repo filtering on `sandbox-shared` are unverified.
- Shared helpers inherited by `workspace_script_runner.py:198-214` (listed in Purpose D).
- Docs and docstrings that name shared mode:
  - `README.md:15,17,48-53,85,204,250,271-272,434`
  - `default_security_policies.yaml:19-20`
  - `models.py:194-195,214,276,374`
  - `batch_job_runner.py:19` ("matching the ephemeral pods path")
  - `code_executor_tool.py:198-212` (class docstring "Session Lifetime Management")
  - `src/codemie/service/workspace_script_bridge.py:33-37`
- The `llm-sandbox[k8s] ^0.3.21` dependency (`pyproject.toml:167`) is also used by the jobs and shared-neutral code (`SecurityPolicy`, `SecurityIssueSeverity` in `models.py:27`, exceptions in `code_executor_tool.py:27-28`), so it is not shared-only.

### Architecture and Layers Affected
- **Tool config**: `models.py`.
- **Tool runtime**:
  - `code_executor_tool.py`
  - the session stack (`session_manager.py`, `session_factory.py`, `pod_discovery.py`, `session_retry.py`, `file_upload_service.py`, parts of `file_export_service.py`)
  - `workspace_script_runner.py`
- **Service**: `workspace_script_bridge.py`, `agent_workspace_service.py` and monitoring (label only).
- **API**: `routers/tool.py` (403, unchanged).
- **Deployment**: `deploy-templates/values.yaml`, `templates/code-executor-rbac.yaml`, `deploy-templates/README.md`.
- **Docs**: the code_executor `README.md` and `CHANGELOG.md`.

### Integration Points
- Kubernetes through the `kubernetes` client (jobs) and `llm_sandbox` `ArtifactSandboxSession` (shared, `session_factory.py:26,89,173`).
- RBAC Role (`deploy-templates/templates/code-executor-rbac.yaml:9-21`) grants: pods `create/get/list/watch/delete`, `pods/exec`, `pods/log`, and batch `jobs`/`jobs/status`.

### Patterns and Conventions
- Pydantic `field_validator(mode="before")` with string-to-enum maps and a `ValueError` on unknown values.
- `from_env` with `os.getenv` defaults.
- `ToolException` for runtime errors shown to the user.
- Logs use `key=value ..., domain=code_executor`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` has no Code Executor or sandbox-mode content (searched for `code_executor`, `CODE_EXECUTOR`, `sandbox_mode`). The source of truth is `src/codemie_tools/data_management/code_executor/README.md`. `docs/workspace-script-sdk.md` does not mention the mode.

### Architectural Decisions
No ADRs. The decisions are recorded in commit history (above), in the README migration section (EPMCDME-13877), and in the bridge docstring (jobs-only bridge).

### Derived Conventions
Release notes: `CHANGELOG.md` uses Keep a Changelog with an `## [Unreleased]` section of `- [TICKET](jira link) text` lines. The current Unreleased entries are old MDTUGPT plus EPMCDME-9553. Migration guidance for config changes goes into the component README.

---

## 4. Testing Landscape

### Existing Coverage
Shared-mode references, by file:
- `tests/codemie_tools/data_management/code_executor/test_models.py:586-642`: SHARED enum value, string parsing and env parsing (`test_sandbox_mode_string_shared`, `test_from_env_reads_sandbox_mode_shared`), plus the invalid-value and pods-isolated rejection tests.
- `test_sandbox_dispatch.py`:
  - shared session dispatch at lines 38-90, 288, 327, 445 (`test_workspace_script_shared_mode_still_uses_sandbox_session`) and 479-525
  - jobs dispatch at lines 94-200 and 369-440
  - metrics assert `"sandbox-shared"` at line 575
- `test_session_manager.py`, `test_session_timer.py` (86), `test_session_factory.py`, `test_session_retry.py` (45), `test_file_upload_service_content.py`, and `test_file_export_service.py` (session parts).
- `test_execution_modes.py:217` and `test_code_executor_tool.py:251` force SHARED.
- `tests/codemie_tools/data_management/workspace/test_execute_workspace_script_tool.py:181`: the `_make_runner` helper **defaults** to `SandboxMode.SHARED`. Also line 269.
- `tests/codemie/service/test_workspace_script_bridge.py:260` (env `sandbox-shared` turns the bridge off) and `tests/codemie_tools/data_management/workspace/test_agent_workspace_toolkit.py:44-56`.
- 403: `tests/codemie/rest_api/routers/test_tool.py:178-193`.

### Testing Framework and Patterns
- pytest, with many `unittest.TestCase` classes.
- `unittest.mock.patch` / `patch.dict(os.environ, ..., clear=True)` and `monkeypatch.setenv`.
- Tools are built through `_make_tool(mode)` helpers with `config.model_copy(update={"sandbox_mode": ...})`.

### Coverage Gaps
- No end-to-end assistant-flow test running `print("hi")`. The jobs path is covered by mocked `BatchJobRunner`/`run_via_jobs` tests.
- No test for how a removed or deprecated value is handled at the `from_env` call sites (tool init, bridge resolution).

---

## 5. Configuration and Environment

### Environment Variables
- `CODE_EXECUTOR_SANDBOX_MODE`: default `sandbox-jobs` (`models.py:414`).
- Other `CODE_EXECUTOR_*` variables read only by the shared stack: `CODE_EXECUTOR_SESSION_TIMEOUT`, `CODE_EXECUTOR_KEEP_TEMPLATE`, `CODE_EXECUTOR_SKIP_ENVIRONMENT_SETUP`.
- `CODE_EXECUTOR_MAX_POD_POOL_SIZE` and `CODE_EXECUTOR_POD_NAME_PREFIX` are also used by jobs.
- `CODE_EXECUTOR_ENABLED` and `STANDALONE` (`code_executor_tool.py:80-85`).

### Configuration Files
- `deploy-templates/values.yaml:242-248`: a commented `customEnv` example (runtime class and tolerations, "sandbox-jobs mode only").
- `values.yaml:252-262`: the namespace and RBAC toggles, documented in `deploy-templates/README.md:84-86,340`.
- `docker-compose.yml:57`: only the kubeconfig path.
- `docker/k3s/manifests/code-executor.yaml`: namespace, image prepull and deny-all NetworkPolicy. No mode setting.

### Feature Flags and Deployment Concerns
- `dynamicCodeInterpreter` customer flag (standalone check, `code_executor_tool.py:635-641`).
- `WORKSPACE_SCRIPT_BRIDGE_FEATURE` (`workspace_script_bridge.py:39`).
- `HTTP_BLOCKED_TOOLS` (`config.py:815`).

---

## 6. Risk Indicators

- The workspace script runner has its own shared branch (`workspace_script_runner.py:195-216`) and inherits the shared helpers. Removing helpers from `CodeExecutorTool` affects it too.
- `test_execute_workspace_script_tool.py:181` defaults its fixture to SHARED, so many workspace tests silently exercise the shared path.
- `file_export_service.py` and `llm_sandbox.py` mix shared-only code with code that jobs and workspace need (`store_exported_bytes`, `is_sandbox_system_file_path`, `apply_llm_sandbox_patch`). They are not cleanly deletable as whole files.
- The config is validated lazily, at each `from_env` call (tool init, bridge, sandbox_restrictions), so the behaviour when `sandbox-shared` is set shows up at runtime rather than at startup.
- The metrics label value `sandbox-shared` disappears. Any external dashboards or alerts filtering on it are unverified.
- Stale security docs still call SHARED "the default" (`README.md:48-53`, `models.py:194-195`, `default_security_policies.yaml:19-20`).
- Speculative: the RBAC `pods` create/delete verbs (`code-executor-rbac.yaml:11`) may exist for llm-sandbox pod creation in shared mode. The jobs path code seen only lists pods. Exec and log access was not traced in full.
- `.env.example` and `standalone/.env.standalone.example` could not be inspected (blocked by a hook). Whether they reference shared mode is unknown.
- `CHANGELOG.md` Unreleased is stale, so the release-note location convention is weak.

---

## 7. Summary for Complexity Assessment

The change sits in the code_executor tool package. It covers the mode config (`models.py`), the dispatch and shared-only methods in `code_executor_tool.py`, and four or five shared-only modules (`session_manager`, `session_factory`, `pod_discovery`, `session_retry`, `file_upload_service`, about 1,400 lines) whose only consumer is the shared branch. A second shared branch lives in `workspace_script_runner.py`, and a mode gate sits in `workspace_script_bridge.py`. The jobs path (`batch_job_runner.py`) is self-contained and already the default since EPMCDME-14806. The 403 block is an independent config list and already has a test.

There is nothing technically new. The codebase already has a precedent for a removed mode string raising (`pods-isolated`) and for a deprecated alias (`SAFE`), plus a README migration section pattern. Deployment templates do not set `CODE_EXECUTOR_SANDBOX_MODE`; the env example files are unverified. The docs to update are concentrated in the code_executor README, the security YAML comment and the docstrings.

Test impact is wide but mechanical. About ten test files reference SHARED, and six of them test shared-only modules (session manager, timer, factory, retry, upload). A workspace test fixture defaults to SHARED. There is no automated end-to-end `print("hi")` test. Key risks: the helpers that the workspace runner inherits, the mixed-purpose modules (`file_export_service`, `llm_sandbox`), lazy runtime validation of the env var, and the metrics label change.

---

## 8. External References

- `docs/superpowers/tasks/2026-12-02-epmcdme-15425/ticket.local.md`: resolved. AC4: if `CODE_EXECUTOR_SANDBOX_MODE=sandbox-shared` is still provided, it must be "rejected with a clear error, ignored in favor of jobs mode, or migrated through deployment configuration" (the choice is not made in the ticket). AC6: 403 stays. AC7: smoke `print("hi")` through the assistant/tool flow. AC8-AC10: templates, docs, release notes. AC11: regression tests for jobs success and for rejected/removed shared config. AC12: reference EPMCDME-14806, EPMCDME-15424, EPMCDME-12781.
- EPMCDME-14806: not opened in Jira. Commit `c9aaf5b763` confirms it made jobs the default. EPMCDME-15424 and EPMCDME-12781 are unresolved (not in the repo; nothing in reach describes them).
