# Code Executor Job Pod Annotations Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Operators set annotations on Code Executor sandbox-jobs pods through `CODE_EXECUTOR_POD_ANNOTATIONS`.

**Architecture:** Mirror `CODE_EXECUTOR_TOLERATIONS`: a `CodeExecutorConfig.pod_annotations` field with a `mode="before"` validator, read in `from_env()`, rendered by `BatchJobRunner._build_manifest` into `spec.template.metadata.annotations` only when set.

**Tech Stack:** Python 3.12, pydantic, kubernetes client, pytest, Helm `values.yaml`.

**Spec:** `docs/superpowers/tasks/2026-11-18-epmcdme-16923-code-executor-job-annotations/spec.md`

Commit per task using the repository's existing convention. All paths below are under `src/codemie_tools/data_management/code_executor/` or `tests/codemie_tools/data_management/code_executor/` unless stated. Line numbers are `origin/main` (`32b8d69d2`).

**Prerequisite:** branch `EPMCDME-16923` is 879 commits behind `origin/main` and has no `batch_job_runner.py`. Rebase or merge `origin/main` before Task 1.

## Global Constraints

- Env var `CODE_EXECUTOR_POD_ANNOTATIONS`, field `pod_annotations: dict[str, str] | None`, default None.
- Key: optional DNS-subdomain prefix (max 253) plus `/`, then name (max 63, alphanumeric at both ends, `-` `_` `.` inside). Values must be `str`; numbers and bools are rejected, not coerced. Each error names the offending key.
- Annotations go on `spec.template.metadata` only, never on the Job's own metadata or labels. Absent or empty means no `annotations` key.
- No change to sandbox-shared, Helm `podAnnotations`, or any Helm template. Do not backfill tolerations or runtime class in the Code Executor README.
- `BatchJobRunner` is a process-wide singleton: tests that vary `pod_annotations` must set `BatchJobRunner._instance = None` in setUp.

## Review Focus

- Datadog key `admission.datadoghq.com/python-lib.version` with `v4.15.2` must be accepted (an over-strict key pattern would reject the customer's only key). Pinned in Tasks 1 and 2.
- Empty-string value `{"a.io/x": ""}` is a valid Kubernetes annotation and must be kept. Task 1.
- JSON `null`, a JSON list, and a number are rejected as non-objects. Task 1.
- Key with two `/`, an over-long name (64 chars), a name ending in `-`, and a non-string key from a direct dict are rejected. Task 1.
- Unset field leaves the manifest identical, with no `annotations` key and `labels` unchanged. Task 2.

---

### Task 1: `pod_annotations` config field, validator and `from_env`

**Files:**
- Modify: `models.py` (field next to `tolerations` at ~70-76; validator next to `validate_tolerations` at ~289-304; `from_env()` at ~392 and its env-var docstring)
- Test: `test_models.py` (new `TestPodAnnotationsValidator` after `TestTolerationsValidator`, ~524-579)

**Interfaces:**
- Produces: `CodeExecutorConfig.pod_annotations: dict[str, str] | None`; module-level `_parse_json_or_native(value: object, field_name: str) -> object | None` (None, blank string and empty container give None; string is `json.loads`-ed, error `Invalid {field_name} JSON: ...`) and `_validate_annotation_key(key: object) -> None` (raises `ValueError` naming the key). Leave `validate_tolerations` untouched.

Test-first: yes — `CodeExecutorConfig(pod_annotations={"bad key": "x"})` must raise `ValidationError` naming `bad key`, and `from_env()` with the Datadog JSON must return the dict; neither exists before the change.

- [ ] **Step 1: Write failing tests** in `TestPodAnnotationsValidator`, following `TestTolerationsValidator` style (`pytest.raises(ValidationError)`; `patch.dict(os.environ, ..., clear=False)` for `from_env`):
  - None, `""`, `"  "`, `{}` give `None`; default is `None`.
  - dict preserved; JSON string parsed; both with `{"admission.datadoghq.com/python-lib.version": "v4.15.2"}`; a key with dots in prefix and name (`"a.b.io/c.d-e_f"`) and an unprefixed key (`"team"`) accepted; empty-string value kept.
  - Raise: bad JSON (message contains `Invalid pod_annotations JSON`), `"null"`, `"[]"`-style list, number, int value, bool value, key with two `/`, 64-char name, name ending `-`, 254-char prefix, empty key, non-str key in a direct dict. Assert the message contains the key for key and value errors.
  - `from_env`: unset gives `None`; Datadog JSON gives the dict; `""` gives `None`.
- [ ] **Step 2:** Run `pytest tests/codemie_tools/data_management/code_executor/test_models.py -k PodAnnotations -v`. Expected: FAIL (field unknown).
- [ ] **Step 3:** Implement the two module-level helpers, the field (`Field(default=None, description=...)`, mention JSON string accepted), `@field_validator("pod_annotations", mode="before")` calling them (non-dict after parsing raises `ValueError("Invalid pod_annotations type ...")`; values checked with `isinstance(v, str)`), `pod_annotations=os.getenv("CODE_EXECUTOR_POD_ANNOTATIONS", "")` in `from_env()`, and `CODE_EXECUTOR_POD_ANNOTATIONS` in the `from_env` docstring list.
- [ ] **Step 4:** Re-run the command from Step 2. Expected: PASS, and the full `test_models.py` still passes.

### Task 2: Render annotations in the Job pod template

**Files:**
- Modify: `batch_job_runner.py:290-297` (`_build_manifest`, `spec.template.metadata`)
- Test: `test_batch_job_runner.py` (next to `test_manifest_includes_tolerations_when_set` at ~274 and `test_manifest_omits_tolerations_when_empty` at ~299; reuse `_make_config(**overrides)` and the `batch.create_namespaced_job.call_args.kwargs["body"]` read)

**Interfaces:**
- Consumes: `CodeExecutorConfig.pod_annotations` from Task 1.

Test-first: yes — a manifest built with the Datadog `pod_annotations` must carry them in `spec.template.metadata.annotations`; today the key is absent.

- [ ] **Step 1: Write failing tests**, with `BatchJobRunner._instance = None` in setUp:
  - `test_manifest_includes_pod_annotations_when_set`: config with `{"admission.datadoghq.com/python-lib.version": "v4.15.2"}`; assert `body["spec"]["template"]["metadata"]["annotations"]` equals it, `labels` still has `app`, `component`, `created-by-env`, and `"annotations" not in body["metadata"]`.
  - `test_manifest_omits_pod_annotations_when_unset`: default config and `pod_annotations={}`; assert `"annotations" not in body["spec"]["template"]["metadata"]`.
- [ ] **Step 2:** Run `pytest tests/codemie_tools/data_management/code_executor/test_batch_job_runner.py -k pod_annotations -v`. Expected: the "set" test FAILS.
- [ ] **Step 3:** In `_build_manifest`, add `**({"annotations": dict(cfg.pod_annotations)} if cfg.pod_annotations else {})` to the template metadata, beside `labels`, using the idiom at `:301-302`. The Job-level metadata is untouched.
- [ ] **Step 4:** Re-run Step 2's command, then the whole `test_batch_job_runner.py`. Expected: PASS.

### Task 3: Deployment guidance

**Files:**
- Modify: `deploy-templates/values.yaml` (commented `customEnv` example beside tolerations at ~236-242; `podAnnotations` comment at ~486-487)
- Modify: `deploy-templates/README.md:230` (helm-docs row for `podAnnotations`; edit to match the `values.yaml` comment, or regenerate with helm-docs if available)
- Modify: `src/codemie_tools/data_management/code_executor/README.md` (one row in the env-var table, ~62-110)

Test-first: no — documentation only, no behaviour to assert.

- [ ] **Step 1:** Add the docs:
  - `values.yaml` `customEnv` example using `CODE_EXECUTOR_POD_ANNOTATIONS` with value `'{"admission.datadoghq.com/python-lib.version":"v4.15.2"}'`. The comment must say: sandbox-jobs only; applied verbatim to the Job pod template and acted on by cluster controllers, so only the Datadog library-version annotation is covered here; the injected init container and tracer start count against each run's pod-start budget, and a library image unreachable from the executor namespace leaves the pod Pending for the whole ~90 s budget while holding a pool slot; takes effect for Jobs created after the API pods restart; independent from Helm `podAnnotations`.
  - Deployment prerequisite (architecture review AR-2, known risk, no code): the Datadog admission controller may also require an opt-in pod label such as `admission.datadoghq.com/enabled: "true"` or `mutateUnlabelled` / namespace-wide injection configured on the cluster. This feature sets annotations only. Say so in the same comment and in the README row.
  - `podAnnotations` comment: it reaches API, ds-pool and proxy-pool pods only, not Code Executor Job pods; see `CODE_EXECUTOR_POD_ANNOTATIONS`. Mirror it in `deploy-templates/README.md:230`.
  - Code Executor README row: variable, JSON object of string keys and values, default empty, sandbox-jobs only (ignored in sandbox-shared), same caveats in one line.
- [ ] **Step 2:** Check that `values.yaml` still parses (`python -c "import yaml; yaml.safe_load(open('deploy-templates/values.yaml'))"`). Expected: no error.
