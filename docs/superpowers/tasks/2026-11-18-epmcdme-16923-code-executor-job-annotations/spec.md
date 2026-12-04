# EPMCDME-16923: Configurable pod annotations for Code Executor sandbox-jobs pods

## Problem

Operators cannot put annotations on the pods of Code Executor Jobs. A customer needs
`admission.datadoghq.com/python-lib.version: v4.15.2` on them so the Datadog admission controller
injects Python tracing. Helm `podAnnotations` (`deploy-templates/values.yaml:487`) only reaches the API,
ds-pool and proxy-pool pods; Job pods are created at runtime by `BatchJobRunner`
(`src/codemie_tools/data_management/code_executor/batch_job_runner.py:271-297`), whose pod-template
metadata has `labels` and no `annotations` today.

## Approach

Mirror `CODE_EXECUTOR_TOLERATIONS`, the existing operator-set Job-pod setting
(`models.py:70-76`, `models.py:289-304`, `models.py:392`, `batch_job_runner.py:302`):

- New `CodeExecutorConfig` field `pod_annotations: dict[str, str] | None`, default None, read in
  `from_env()` from `CODE_EXECUTOR_POD_ANNOTATIONS`. The env value is a JSON object string, for example
  `{"admission.datadoghq.com/python-lib.version":"v4.15.2"}`. A dict passed directly is also accepted.
- A `mode="before"` validator, written like `validate_tolerations`, with these rules:
  - None, a blank string and `{}` become None.
  - A string is parsed as JSON. Bad JSON raises `ValueError("Invalid pod_annotations JSON: ...")`.
  - A non-object (list, number) is rejected.
  - Every key must be a Kubernetes annotation key: an optional DNS-subdomain prefix (max 253 chars)
    plus `/`, then a name (max 63 chars, alphanumeric at both ends, `-`, `_`, `.` allowed inside).
  - Every value must be a string. Numbers and booleans are rejected, not coerced, so `v4.15.2` and `1`
    cannot silently change type.
  - Each error names the offending key.
- `BatchJobRunner._build_manifest` adds `annotations` to `spec.template.metadata`, next to `labels`, only
  when `cfg.pod_annotations` is set. This is the omit-when-empty idiom of `batch_job_runner.py:301-302`.
  The labels and the Job-level metadata are untouched.
- Because the config is validated at construction, a bad value fails with a clear error before any Job
  is created, and not as a Kubernetes API rejection on every execution.

## Acceptance criteria

1. `CODE_EXECUTOR_POD_ANNOTATIONS` accepts a JSON map of string keys to string values, and
   `CodeExecutorConfig(pod_annotations=...)` accepts a dict.
2. Every Job created by `_build_manifest` carries the configured annotations in
   `spec.template.metadata.annotations`, so they land on the pods.
3. The Datadog annotation with `v4.15.2` is set through `customEnv` in `values.yaml` alone. It needs no
   code change and no custom Job manifest.
4. With the setting absent or empty, the manifest is identical to today's: no `annotations` key.
5. Invalid input (bad JSON, non-object, non-string value, malformed key) raises a validation error that
   names the problem. Tests cover:
   - configured, absent and invalid values in `test_models.py`, in the style of `TestTolerationsValidator`;
   - `from_env` default, JSON and empty cases;
   - manifest-present and manifest-omitted cases in `test_batch_job_runner.py`, in the style of the
     tolerations tests at lines 274-321.
6. Deployment guidance:
   - `values.yaml` gets a commented `customEnv` example (next to the tolerations one, around line 236)
     using the Datadog annotation.
   - The `podAnnotations` comment (`values.yaml:486`, rendered into `deploy-templates/README.md:230`) states
     that it does not reach Code Executor Job pods and points to `CODE_EXECUTOR_POD_ANNOTATIONS`.
   - `src/codemie_tools/data_management/code_executor/README.md` gets a row for the variable in the
     env-var table.

## Non-goals

- No change to sandbox-shared mode. The field lives on the shared `CodeExecutorConfig`, but only
  `BatchJobRunner` reads it.
- No annotations on the Job object's own metadata, and no per-execution or per-user annotations.
- No new Helm value or template for Code Executor settings. Configuration stays env-based via `customEnv`.
- No change to Helm `podAnnotations` behaviour for API pods.
- No annotation-size limit check (the Kubernetes API enforces it) and no deny-list of annotation keys.
- No backfill of the already-undocumented `CODE_EXECUTOR_TOLERATIONS` and `CODE_EXECUTOR_RUNTIME_CLASS_NAME`
  in the Code Executor README.
- Not verified here: that Datadog admission acts on the annotation. That is cluster behaviour outside this repo.

## Decisions

- Env var `CODE_EXECUTOR_POD_ANNOTATIONS` and field `pod_annotations` over `..._ANNOTATIONS`: the name says
  they land on the pod template, not on the Job object.
- JSON object string in one env var over one env var per annotation or a mounted file: this is the
  `CODE_EXECUTOR_TOLERATIONS` precedent, and Datadog keys contain `/` and `.`, which do not fit env var names.
- Validate Kubernetes key syntax in the config over leaving it to the API server: the operator gets one
  clear error at startup instead of a failure on every execution.
- Reject non-string values over coercing them: the value is passed to Kubernetes as written, and a
  silent `str()` hides operator mistakes such as an unquoted number.
- Omit `annotations` when unset over always emitting `{}`: this keeps the default manifest byte-identical (AC4).
- Annotate the pod template only over also annotating the Job: the task asks only for pod annotations.
- Document the variable in the Code Executor README without backfilling the other two: this keeps the diff scoped.

## Risks and assumptions

- Assumption: Code Executor runs in sandbox-jobs mode, which is the default (`CODE_EXECUTOR_SANDBOX_MODE`).
  In sandbox-shared mode the variable is accepted and ignored.
- `deploy-templates/README.md` is generated by helm-docs. The row is regenerated or edited to match the
  `values.yaml` comment, so the two stay in sync.
