# Checkpoint Every Workflow Implementation Plan

> **For agentic workers:** Implement task-by-task using the factory's chosen execution workflow.

**Goal:** Persist complete latest checkpoints under the recovery rules and report whether the writing graph's definition may have changed.

**Architecture:** Isolate checkpoint writes from other execution-row writers. Choose saver policy per execution and bind the metadata timestamp to the compiled graph that actually writes, including pooled and resumed graphs.

**Tech Stack:** Python, LangGraph, SQLModel/SQLAlchemy, PostgreSQL, pytest.

**Spec:** `docs/superpowers/tasks/2026-11-10-epmcdme-16756/spec.md`

## Global Constraints

- `workflowRecovery` is absent from codemie main and the enterprise bridge is not merged: do not block on it or assume its wiring works. Task 2 provides one edition-plus-flag enablement seam, defaulting to `False`; tests patch this seam. If `features:*` components already exist, read the flag there; otherwise keep a simple false-default seam. The bridge story owns real integration. Reconcile the baseline with possibly open EPMCDME-16717 backend !4735, SDK #67, UI !2260 and harness #40.
- Production activation waits for EPMCDME-16777 (16778/16779), including verification that its guard prevents overlapping resumes and live-old-worker duplicate effects. Do not block resume merely for `IN_PROGRESS`.
- Keep complete, unbounded, latest-only checkpoints, existing checkpoint-write failure and pause behavior, and no-op `put_writes`. No partial writes, fencing, cleanup, per-workflow switch, new store, column or migration. Do not define pre-enablement execution behavior.
- Signal only whether definition changed since the graph writing the latest checkpoint loaded it; no compatibility or prior-state lineage checks, hash or extra identity data. Same-`update_date` collisions are accepted. No signal-based resume block or confirmation.
- The user permits a local commit per implementation task using the repository's ticket convention; never push or commit pre-existing `.codemie/codemie-cli.config.json`. Execute **Task 1 only**, then stop for the user; Tasks 2–6 need a later go-ahead.
- Measurement results go only to a local task-dir file; the user handles any Jira attachment. This instruction supersedes the spec's Jira-attachment requirement. Do not write to or upload anything to Jira.

## Review Focus

- Stale writers and both transaction commit orders preserve abort and checkpoint — Task 1.
- Pooled graphs must not leak saver policy, graph timestamp or user context — Tasks 2–3.
- Legacy/malformed metadata is unknown, distinct from missing records — Task 3.
- Cross-workflow resume and wrong-state edits reject before side effects — Task 4.
- Large states and parallel failures preserve complete super-step boundaries — Task 5.

### Task 1: Isolate checkpoint writes from other row writers

**Files:** Modify `src/codemie/workflows/checkpoint_saver.py:90-161`, `src/codemie/core/workflow_models/workflow_execution.py:149-175`, and execution writers in `src/codemie/service/workflow_execution/workflow_execution_service.py`, `src/codemie/service/workflow_service.py` and `src/codemie/workflows/nodes/sub_workflow_node.py:104-160` as needed. Test `tests/codemie/workflows/test_checkpoint_saver.py`; create `tests/codemie/workflows/test_checkpoint_postgres_concurrency.py`.

**Interfaces:** `CheckpointSaver.put(config, checkpoint, metadata, *args)` retains its return contract. Ordinary existing-execution `save`/`update` must never write `checkpoints`; intentional checkpoint operations are explicit writers.

Test-first: yes — `test_put_updates_only_checkpoints` fails on the full-row UPDATE; PostgreSQL concurrency tests fail when a stale abort writer erases the checkpoint.

- [ ] Add focused failing tests and run `poetry run pytest tests/codemie/workflows/test_checkpoint_saver.py tests/codemie/workflows/test_checkpoint_postgres_concurrency.py -v`. Instrument SQL to assert exactly one UPDATE whose SET contains only `checkpoints` for each put.
- [ ] Make `put` and eligible last-output edit explicit checkpoint-only writes. Audit all execution-row ORM and direct/bulk writers, including status, output, tokens, history and child references: existing-row writes must exclude checkpoints even from stale objects; preserve inserts, other fields and missing-row/error behavior.
- [ ] Gate the PostgreSQL integration tests on explicit `TEST_LOCAL_PG_URL`, already used by live PostgreSQL tests in `tests/codemie/repository/cli_analytics/postgres/test_live_session_subagent_cost.py` and `tests/codemie/service/pg_conversations.py`. If unset, skip with a clear reason so `make test` remains safe; never fall back to `PG_URL` or a default connection. Use it only for a verified disposable local database with isolated test objects; reject an unsafe target and never print the URL or credentials.
- [ ] When a disposable local stand is available, run `poetry run pytest tests/codemie/workflows/test_checkpoint_postgres_concurrency.py -v` with `TEST_LOCAL_PG_URL` supplied securely in the environment. Use independent sessions and deterministic barriers to force **both** abort/put commit orders, including abort reading the old checkpoint before put commits. In both, assert ABORTED, latest committed checkpoint and the executor's next abort check; cover stale `save` and `update`. Record sanitized results or an explicit unavailable/skip reason in `docs/superpowers/tasks/2026-11-10-epmcdme-16756/checkpoint-concurrency.local.md`; rerun the combined focused command and require PASS for tests actually run. A skip is not a PostgreSQL pass. Stop after Task 1.

### Task 2: Apply saver policy to running and pooled graphs

**Files:** Modify `src/codemie/workflows/workflow.py:329-415,1072-1078,1130-1140`, `src/codemie/service/workflow_pool.py:30-115`, `src/codemie/workflows/nodes/sub_workflow_node.py:80-140`. Create `tests/codemie/workflows/test_workflow_checkpoint_policy.py`; extend `tests/codemie/workflows/nodes/test_sub_workflow_node.py`.

**Interfaces:** One codemie edition-plus-flag enablement seam defaults to `False`; tests patch it and the bridge story owns real wiring. Attach a saver for pause states, enabled enterprise recovery, or resume with an existing checkpoint. Keep pause compilation independent; `thread_id` remains the actual execution ID.

Test-first: yes — `test_checkpoint_policy_matrix` fails for missing saver cases and `test_pooled_subworkflow_policy_and_reset` fails on incorrect pooled policy or leaked context.

- [ ] Test enterprise flag on/off, missing flag, OSS incorrectly enabled, pause/non-pause and resume with/without a checkpoint. Run `poetry run pytest tests/codemie/workflows/test_workflow_checkpoint_policy.py tests/codemie/workflows/nodes/test_sub_workflow_node.py -v` and confirm relevant failures.
- [ ] At the execution boundary use the single false-default edition-plus-flag seam and existing checkpoint presence on resume. Read existing `features:*` components if available; otherwise leave the simple seam for bridge-story integration, with no assumption that bridge is merged. Warmup has no execution; reuse pooled compiled graphs only when their saver policy fits, otherwise compile an execution-compatible graph, including bypassing incompatible pooled graphs on resume. Never mutate shared graphs; reset injected user context on release.
- [ ] Cover pooled children with flag on/off, distinct parent/child IDs, reuse after policy changes, resume after restart with flag off and an existing checkpoint, pause off/no checkpoint, and non-pause off/no checkpoint with no added saver or per-step writes. Rerun focused tests and require PASS.

### Task 3: Bind the change signal to the actual writing graph

**Files:** Modify `src/codemie/workflows/checkpoint_saver.py:32-104`, `src/codemie/workflows/workflow.py:399-415,1112-1140`, `src/codemie/service/workflow_pool.py:66-115`, `src/codemie/service/workflow_execution/workflow_execution_service.py`. Extend `tests/codemie/workflows/test_checkpoint_saver.py` and `tests/codemie/workflows/test_workflow_checkpoint_policy.py`; create `tests/codemie/service/workflow_execution/test_checkpoint_definition_signal.py`.

**Interfaces:** `CheckpointSaver(definition_update_date: datetime | None)` is graph-bound; `put` overwrites reserved serialized metadata key `workflow_definition_update_date` with its ISO timestamp, not caller data. Provide `get_checkpoint_definition_change(workflow_id: str, execution_id: str) -> Literal["may_have_changed", "not_changed", "unknown"]`; missing workflow or checkpoint raises a distinct not-found error.

Test-first: yes — `test_graph_writer_timestamp_survives_definition_save` compiles at T1, saves at T2, then expects checkpoint T1 and `may_have_changed`; missing/malformed metadata must be `unknown`.

- [ ] Add failing tests for metadata serialization, forged-key overwrite, equal/later dates, save without YAML change, legacy/malformed metadata and missing workflow/checkpoint. Run `poetry run pytest tests/codemie/workflows/test_checkpoint_saver.py tests/codemie/workflows/test_workflow_checkpoint_policy.py tests/codemie/service/workflow_execution/test_checkpoint_definition_signal.py -v`.
- [ ] Capture the definition timestamp at actual graph compilation, never from execution creation, checkpoint time, a fresh database read, caller metadata or a newer executor config. A pooled graph compiled at T1 and reused after a same-YAML save at T2 must still write T1; child writes use the child's graph and execution ID.
- [ ] Explicitly test normal writes, pooled reuse, subworkflow, `update_state` with resume input, and resume with a newly compiled definition: each latest checkpoint uses the actual writing graph's timestamp. Later current date means `may_have_changed`, equal means `not_changed`, missing/unparseable means `unknown`; do not claim unchanged on an indeterminate comparison. Resume ignores the signal. Rerun focused tests to PASS.

### Task 4: Reject mismatched resumes and ineligible output edits

**Files:** Modify `src/codemie/rest_api/routers/workflow_executions.py:395-504`, `src/codemie/service/workflow_execution/workflow_update_output_service.py:25-55`; extend `tests/codemie/service/workflow_execution/test_workflow_update_output_service.py`; create `tests/codemie/rest_api/routers/test_workflow_checkpoint_guards.py`.

**Interfaces:** Pass URL `workflow_id` to `WorkflowUpdateOutputService.run`; check execution association, state ownership (`WorkflowExecutionState.execution_id`) and `INTERRUPTED` status before mutations. Existing authorization remains unchanged.

Test-first: yes — `test_resume_mismatch_has_no_side_effects` fails for streaming/background and `test_edit_rejects_wrong_associations_or_status_before_writes` fails for wrong workflow, state or status.

- [ ] Add tests proving zero history, summary, checkpoint access, scheduling, state or thought side effects on applicable rejection; run `poetry run pytest tests/codemie/rest_api/routers/test_workflow_checkpoint_guards.py tests/codemie/service/workflow_execution/test_workflow_update_output_service.py -v` and confirm failures.
- [ ] Guard resume before request-summary creation, history mutation, checkpoint access, executor creation and scheduling in both modes. Guard edits before all state/thought/checkpoint writes; keep successful interrupted edit/resume with flag on/off. Do not promise multi-record atomicity. Rerun focused tests to PASS.

### Task 5: Pin real checkpoint and resume behavior

**Files:** Extend `tests/codemie/workflows/test_checkpoint_saver.py`, `tests/codemie/workflows/test_workflow_checkpoint_policy.py`, `tests/codemie/workflows/test_workflow_resume_input.py`; create `tests/codemie/workflows/test_checkpoint_execution.py`.

**Interfaces:** Exercise Tasks 1–3 via real graph execution and the existing manual-resume path, not saver mocks alone.

Test-first: yes — `test_five_steps_keep_latest` fails if completed-step messages/context or the single final checkpoint are wrong; `test_failed_parallel_step_discards_partial_sibling` fails if partial results replace the prior super-step.

- [ ] Add tests for first/further/final steps, step-three failure, parallel success with all branch results, failed sibling without partial results, child execution ID, >1 MB unchanged round-trip, and no-op `put_writes`.
- [ ] Test manual resume after step two and after step-three failure without replaying steps one/two; after restart/flag off, step three also replaces the checkpoint. Test pause/status/edit/resume unchanged with flag on/off and no changed-definition confirmation.
- [ ] Run `poetry run pytest tests/codemie/workflows/test_checkpoint_execution.py tests/codemie/workflows/test_workflow_resume_input.py -v` before corrections; if prior tasks already make assertions pass, record that rather than manufacture a failure. Make only needed corrections and rerun to PASS.

### Task 6: Protect response contracts and measure cost

**Files:** Check `src/codemie/core/workflow_models/workflow_execution.py:300-321`, `src/codemie/service/workflow_service.py:622-665`, `src/codemie/rest_api/routers/workflow_executions.py:172-235`; create `tests/codemie/rest_api/routers/test_checkpoint_response_contract.py`, `tests/codemie/workflows/test_checkpoint_measurement.py` and, if needed, `scripts/measure_workflow_checkpoints.py`.

**Interfaces:** List/detail keep `WorkflowExecutionResponse` without checkpoint payload or metadata. Measurement reports observed values and repeatable steps, not a pass/fail budget.

Test-first: yes — `test_measurement_reports_all_fields_and_na_without_checkpoint` fails without instrumentation or when absent checkpoint measurements are zero; `test_list_and_detail_exclude_checkpoint_payload` pins both response contracts.

- [ ] Add tests and run `poetry run pytest tests/codemie/rest_api/routers/test_checkpoint_response_contract.py tests/codemie/workflows/test_checkpoint_measurement.py -v`; preserve existing response shape and change it only if needed.
- [ ] Instrument repeatable same-small/same-large flag-off/on runs, at least one with state >1 MB. Record workflow identity, step count, state sizes, final/max checkpoint bytes, mean/max put time, database statements per step including step-record writes, total runtime, environment and reproduction. Absent checkpoint size/write time is N/A.
- [ ] Measure representative list/detail query bytes and latency and retained checkpoint size/growth; identify operational follow-up if warranted, without mandating cleanup. Run on suitable local PostgreSQL and write sanitized actual results and repeatable steps only to `docs/superpowers/tasks/2026-11-10-epmcdme-16756/checkpoint-measurements.local.md`; the user handles attachment. Report an unavailable environment as a blocker, never invent data or access Jira. Rerun focused tests to PASS.

## Negative-constraint pass

Tasks 1–6 preserve latest-only unbounded storage, no partial writes, schema, fencing, cleanup or pause/failure changes. Tasks 2–3 prohibit client timestamps, hashes/extra identity and compatibility/lineage checks; Tasks 3–4 add no resume confirmation or running-status guard. Task 4 does not promise edit atomicity; Task 6 sets no budget or size cap. No task adds a per-workflow switch, specifies pre-enablement behavior or enables production recovery before the deferred guard.
