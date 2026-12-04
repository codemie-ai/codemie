# Technical Research

**Task**: code-executor sandbox-jobs pod annotations
**Generated**: 2026-11-18
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-16923 — Allow configurable pod annotations for Code Executor sandbox-jobs pods.

Description: Allow operators to configure annotations on the Kubernetes pods created for Code Executor executions in sandbox-jobs mode. A customer wants to enable Datadog Python tracing on Code Executor Job pods using the annotation `admission.datadoghq.com/python-lib.version` with value `v4.15.2`. The existing Helm `podAnnotations` value applies to the main CodeMie API pod, not to the dynamically created Job pods. Add a configuration mechanism for annotations on the Job pod template. This task is limited to sandbox-jobs; it does not change sandbox-shared.

Preconditions: Code Executor is configured to use sandbox-jobs; the deployment operator can configure Code Executor environment settings; the customer's cluster has the Datadog admission setup required to act on the annotation.

Scenarios of use:
1. An operator configures an annotation map containing `admission.datadoghq.com/python-lib.version` = `v4.15.2`.
2. Code Executor starts an execution in sandbox-jobs mode.
3. The resulting Job pod has the configured annotation in its pod metadata.
4. If no annotations are configured, Job creation continues with its current behavior.

Affected areas: Code Executor configuration and validation; `BatchJobRunner` Kubernetes Job pod-template metadata; deployment configuration guidance and tests.

Acceptance criteria:
1. Operators can configure a map of string annotation keys and values for sandbox-jobs pods.
2. Every newly created Code Executor Job includes the configured annotations in `spec.template.metadata.annotations` of the Job, so they appear on its pods.
3. The Datadog annotation and version above can be configured without a code change or a custom Job manifest.
4. With no annotations configured, Job creation and execution remain unchanged.
5. Invalid annotation configuration is rejected with a clear error; tests cover configured, absent, and invalid values.
6. Deployment guidance explains how to supply the configuration and distinguishes Job pod annotations from the Helm `podAnnotations` value for API pods.

---

## 2. Codebase Findings

**IMPORTANT - checkout state.** The checked-out branch `EPMCDME-16923` is based on `02118cd3d` (2026-05-13) and is 879 commits behind `origin/main` (`32b8d69d2`, 2026-11-18). `BatchJobRunner`, `SandboxMode`, `CodeExecutorConfig.tolerations`, and the sandbox-jobs files do NOT exist in the working tree (`src/codemie_tools/data_management/code_executor/` has no `batch_job_runner.py`; `grep BatchJobRunner` over the tree finds nothing). All paths below were read from `origin/main` via `git show origin/main:<path>` (a second checkout, `/Users/Kamil_Filipek/_git/cdmp/plain_cdme_repos/codemie`, also holds this code). Line numbers are `origin/main` at `32b8d69d2`. The branch must be rebased/merged onto `origin/main` before implementation.

Repo type: Python 3.12 / FastAPI / Poetry, Helm chart in `deploy-templates/`.

### Existing Implementations

Purpose A: "Operator sets pod-level scheduling/metadata for Code Executor Job pods without a code change." The closest existing mechanism is `tolerations` (same shape of need):
- `CodeExecutorConfig.tolerations` — `src/codemie_tools/data_management/code_executor/models.py` (field `tolerations: list[dict] | None`, default None; description says "JSON string accepted"). Pydantic `field_validator("tolerations", mode="before")` `validate_tolerations`: None/""/[] -> None; str -> `json.loads` (error `Invalid tolerations JSON: ...`); non-list -> `ValueError("Invalid tolerations type ...")`. Does not validate element contents.
- `CodeExecutorConfig.from_env()` — same file: `tolerations=os.getenv("CODE_EXECUTOR_TOLERATIONS", "")`; env-var list in the docstring lists `CODE_EXECUTOR_TOLERATIONS`. `from_env()` is the single env entry point (every setting is `CODE_EXECUTOR_*`).
- `BatchJobRunner._build_manifest` — `batch_job_runner.py:~272-410`. Builds the Job dict. Pod template metadata is at `batch_job_runner.py:290-297`: `spec.template.metadata` contains only `labels` (`app`, `component`, `created-by-env`); NO `annotations` key today. Job-level `metadata` (line ~277) also labels only. Conditional-inclusion idiom at lines 301-302: `**({"runtimeClassName": ...} if cfg.runtime_class_name else {})`, `**({"tolerations": cfg.tolerations} if cfg.tolerations else {})`.
- Consumers of the manifest: `create_namespaced_job(body=manifest)` in the same runner (tests read `batch.create_namespaced_job.call_args.kwargs["body"]`).
- Operator-facing surface for tolerations: `deploy-templates/values.yaml:236-242` — commented `customEnv` example (`CODE_EXECUTOR_RUNTIME_CLASS_NAME`, `CODE_EXECUTOR_TOLERATIONS` with a JSON string value) under a comment "Tolerations for Code Executor sandbox Job pods (sandbox-jobs mode only). Independent from the top-level `tolerations`..." ; `values.yaml:1185-1188` top-level `tolerations` comment cross-references that example; `deploy-templates/README.md:340` (helm-docs generated table row) repeats the distinction.

Purpose B: "Annotations on API pods" (the thing the task says is NOT the answer):
- `podAnnotations` — `deploy-templates/values.yaml:487` (`podAnnotations: {}`), rendered by `{{- with .Values.podAnnotations }}` in `templates/deployment.yaml:17`, `rollout.yaml:23`, `ds-pool/deployment-ds-pool.yaml:17`, `ds-pool/rollout-ds-pool.yaml:23`, `proxy-pool/deployment-proxy-pool.yaml:17`, `proxy-pool/rollout-proxy-pool.yaml:23`; documented `deploy-templates/README.md:230` ("Annotations to be added to AI/Run API pods"). Applies to API / ds-pool / proxy-pool pods only; no template renders Job pods (Jobs are created at runtime by `BatchJobRunner`). Distance: does not reach Job pods.

Purpose C: "Annotations on Job pods in sandbox-shared mode" — not in scope. Shared pods are created by the third-party `llm_sandbox` library path (`llm_sandbox.py`, `pod_discovery.py` contain no manifest/annotation code). None found for annotations anywhere in `src/codemie_tools/data_management/code_executor/` (grepped `annotations`, `metadata`, `labels`).

Other touched code:
- `tests/codemie_tools/data_management/code_executor/test_batch_job_runner.py` — `_make_config(**overrides)` (line 33) and tests `test_manifest_includes_tolerations_when_set` (274) / `test_manifest_omits_tolerations_when_empty` (299).
- `tests/codemie_tools/data_management/code_executor/test_models.py:524-579` — `TestTolerationsValidator` (None, "", [], default, list preserved, JSON string parsed, invalid JSON raises, non-list raises, `from_env` default/JSON/empty).
- `src/codemie_tools/data_management/code_executor/README.md` — Code Executor env-var tables (lines ~62-110); `CODE_EXECUTOR_TOLERATIONS` and `CODE_EXECUTOR_RUNTIME_CLASS_NAME` are NOT listed there (only mentioned in `models.py`, `values.yaml`, `deploy-templates/README.md`, `.env.example:87` for runtime class).

### Decisions Already in the Code
- Convention: every Job-pod setting is a `CodeExecutorConfig` pydantic field populated in `from_env()` from `CODE_EXECUTOR_<NAME>`; complex values (lists) arrive as a JSON string parsed by a `mode="before"` validator (`validate_tolerations`). Alternative (separate config file / Helm-rendered manifest) — none found. Reason: none recorded, but `docs/superpowers/tasks/2026-09-24-epmcdme-13877/technical-analysis.md:289` notes values.yaml carries these env vars as `customEnv` comments.
- Optional manifest keys are omitted when unset/empty (`... if cfg.x else {}`), keeping default manifests unchanged (`batch_job_runner.py:301-302`).
- Validators raise `ValueError` with the field name in the message (pydantic wraps as `ValidationError`); tests use `pytest.raises` / `assertRaises` on the config constructor.
- Operators supply Code Executor settings via the API's `customEnv` in `values.yaml`; there is no dedicated Helm value for Code Executor Job settings, and the chart does not template these env vars. `features.tools.code_executor` in values.yaml holds only `namespace` and `rbac`.
- Annotation data form: needed as `dict[str, str]`; env var is a string, so the form conversion (JSON string -> dict) is the same one tolerations uses (JSON -> list).

### Task Statements Checked Against the Code
- "The existing Helm `podAnnotations` value applies to the main CodeMie API pod, not to the dynamically created Job pods" — holds (`values.yaml:487`, templates above; `batch_job_runner.py:290-297` shows Job pods get no chart-supplied annotations).
- "Add a configuration mechanism for annotations on the Job pod template" — pod template currently has labels only (`batch_job_runner.py:291-296`); holds that nothing exists today.
- "Limited to sandbox-jobs; does not change sandbox-shared" — holds: `BatchJobRunner` is the jobs path; shared mode uses `llm_sandbox`. `CodeExecutorConfig` is shared by both modes, so a new field is visible to both even if only jobs reads it. `SandboxMode.JOBS` is the default (`models.py`), so jobs is on unless overridden.
- "Job creation remains unchanged with no annotations" — holds as a requirement the existing omit-when-empty idiom (`:301-302`) supports; manifest tests exist for the tolerations analogue.
- "Code Executor environment settings can be configured by the operator" — holds (`customEnv`, `CODE_EXECUTOR_*`).
- "Datadog admission acts on the annotation" — unverified (outside repo; cluster behaviour). Would be settled by Datadog admission-controller docs / a live cluster.

### Consumers of Changed Contracts
- `CodeExecutorConfig` (new field would be added): constructed in `from_env()`; consumers — `code_executor_tool.py:249` (`base_config = CodeExecutorConfig.from_env()` then overrides), `service/workspace_script_bridge.py:41` (`from_env().sandbox_mode`), `sandbox_restrictions.py:36`, `session_factory.py:36`, `batch_job_runner.py:48,143,152,704` (`config` param), `tool_node.py:239` (comment: always calls `from_env()`). None enumerate fields positionally; additive field with default None is non-breaking for them (`_make_config` in tests builds via kwargs).
- `_build_manifest` output (dict) — consumers: `create_namespaced_job`; tests inspecting `spec.template.metadata`/`spec`. Searched `annotations` and `template` in `tests/codemie_tools`: no existing assertion on `spec.template.metadata` shape beyond the tolerations/runtimeClass tests reading `pod_spec`.
- Helm `customEnv`/values docs: `deploy-templates/README.md` is helm-docs generated from `values.yaml` comments (`# --`); a README row exists for `podAnnotations` (line 230) and `tolerations` (line 340).

### Architecture and Layers Affected
- Tool/config layer: `CodeExecutorConfig` (models.py). Kubernetes integration layer: `BatchJobRunner._build_manifest`. Deployment layer: `deploy-templates/values.yaml` (+ generated `README.md`), Code Executor `README.md`. API/service/repository layers not involved.

### Integration Points
- Kubernetes `batch/v1` Job via `KubernetesClientManager.get_batch_client()`; Job pod annotations are consumed by the Datadog admission controller in the customer cluster (outside repo).

### Patterns and Conventions
- See Decisions. Apache license header in each file; pydantic `Field(description=...)`; f-string logging; tests are unittest-class or pytest-function style with `MagicMock` Kubernetes clients and `patch("...batch_job_runner.KubernetesClientManager")`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.codemie/guides/` exists (agents, api, architecture, data, development, integration, standards, testing); the relevant ones per `AGENTS.md` are `development/configuration-patterns.md`, `testing/testing-patterns.md`, `development/error-handling.md` (not opened in detail; research limited to the code precedent).
- `src/codemie_tools/data_management/code_executor/README.md` documents env vars but omits tolerations/runtime class.

### Architectural Decisions
- No ADR. Inline: `batch_job_runner.py:300` comment on runtimeClassName omission being a security risk; `values.yaml:236-238` and `:1185-1187` comments record that API-pod `tolerations` and Job-pod `CODE_EXECUTOR_TOLERATIONS` are independent.

### Derived Conventions
- Operator guidance for Job-pod settings lives as a commented `customEnv` example in `values.yaml` plus a cross-reference comment on the API-pod equivalent value; `deploy-templates/README.md` is regenerated from `# --` comments.

---

## 4. Testing Landscape

### Existing Coverage
- `test_batch_job_runner.py` (manifest: runtimeClass set/omitted, tolerations set/omitted); `test_models.py` (`TestTolerationsValidator`, `from_env` cases); `test_execution_modes.py`, `test_code_executor_tool.py`.

### Testing Framework and Patterns
- pytest 8.3 (some unittest.TestCase classes); mocks for `batch`/`core` clients, `_patch_runner_internals`, `_terminal_status`, `_pod` helpers; `patch.dict(os.environ, {...}, clear=False)` for `from_env`.

### Coverage Gaps
- No tests for pod-template metadata/annotations (nothing exists). Per `AGENTS.md`, tests are written only when explicitly requested; the task's acceptance criterion 5 requests them.

---

## 5. Configuration and Environment

### Environment Variables
- Existing analogues: `CODE_EXECUTOR_TOLERATIONS` (JSON list), `CODE_EXECUTOR_RUNTIME_CLASS_NAME`, `CODE_EXECUTOR_SANDBOX_MODE` (default `sandbox-jobs`), `CODE_EXECUTOR_NAMESPACE`. No annotations env var exists.

### Configuration Files
- `deploy-templates/values.yaml` (`customEnv` list ~line 236; `podAnnotations` 487; `features.tools.code_executor` ~247), `deploy-templates/README.md` (generated), `.env.example:80-90` (Code Executor local settings), `src/codemie_tools/data_management/code_executor/README.md`.

### Feature Flags and Deployment Concerns
- Code Executor enabled via `CODE_EXECUTOR_ENABLED` (see `code_executor_availability.py`); executor RBAC in `templates/code-executor-rbac.yaml` (Role manages pods/Jobs in executor namespace; not examined for annotation relevance). No flag needed for annotations in existing patterns.

---

## 6. Risk Indicators

- The working branch lacks all sandbox-jobs code (879 commits behind `origin/main`); any file-based analysis of the branch tree finds nothing. Rebase/merge is a prerequisite.
- Keeps an existing mechanism in place: Helm `podAnnotations` (API/ds-pool/proxy-pool pods only) stays as is; see Existing Implementations purpose B. Documentation must distinguish the two.
- Speculative: no existing precedent for a `dict[str, str]` config field; validator would need to define rules for key/value types and K8s annotation key syntax. The tolerations validator checks container type only, not contents.
- Speculative: the `deploy-templates/README.md` is helm-docs generated; hand-edits to it may be overwritten.
- Speculative: Code Executor `README.md` env-var table omits tolerations/runtime class, so there is no complete table to extend consistently.
- `CodeExecutorConfig` is shared with sandbox-shared; a new field is visible to both modes even though only the jobs manifest would read it.
- The pod-template manifest has no `annotations` key today and no existing assertions on `spec.template.metadata`; test coverage for this area is new.
- Datadog behaviour is outside the repo (unverified).

---

## 7. Summary for Complexity Assessment

The change sits in three small places on `origin/main`: the `CodeExecutorConfig` model and `from_env()` in `models.py`, the pod-template metadata in `BatchJobRunner._build_manifest` (`batch_job_runner.py:290-297`), and operator docs (`values.yaml` `customEnv` comment, generated `deploy-templates/README.md`, Code Executor `README.md`). No API/service/repository/DB/migration layer is involved. A near-identical feature, `CODE_EXECUTOR_TOLERATIONS`, already exists across all of these places, including its validator, manifest idiom, and test files, so the pattern is established rather than novel.

Test posture is good for the analogue: `test_models.py` has a full validator test class and `test_batch_job_runner.py` has set/omitted manifest tests, both reusable as templates. There are no tests of pod-template metadata today. The one new element is a string-to-string map type with an operator-supplied JSON string env var; no existing `dict` config field was found.

Main risks: the working branch is far behind `origin/main` and does not contain the code at all (rebase needed), documentation convention is inconsistent (Code Executor README lacks tolerations), and validation rules for annotation keys/values are not defined by any existing precedent. The Helm `podAnnotations` mechanism stays in place and must be documented as separate.

---

## 8. External References

None named by the task.
