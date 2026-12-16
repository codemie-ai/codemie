# Workflow Execution Status Contract Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** Store and return `RECOVERING` and `NEEDS_TRIAGE` on workflow executions and states without introducing producers or changing lifecycle semantics.

**Architecture:** Extend the existing shared Python and PostgreSQL enums. Exercise the migration on PostgreSQL, then verify persisted execution and state reads through their separate API routes and update only the status enum in the OpenAPI baseline.

**Tech Stack:** Python, SQLModel, PostgreSQL, Alembic, FastAPI, pytest.

**Spec:** `docs/superpowers/tasks/2026-11-05-epmcdme-16720/spec.md`

## Global Constraints

- `RECOVERING = "RECOVERING"` and `NEEDS_TRIAGE = "NEEDS_TRIAGE"`; preserve all seven existing enum members and values, especially `INTERRUPTED = "Interrupted"`.
- The migration is unconditional, idempotent, and irreversible; its downgrade must not remove labels or rewrite historical migrations.
- Do not implement recovery, introduce status producers, add/change `features:workflowRecovery`, or alter abort, polling, final-status, startup-recovery, or history behavior.
- No SDK, UI, harness, enterprise-repository, unrelated API, or route-precedence baseline changes. Enterprise MR !81 is informational; target is this repository's `main`.
- Preserve existing dirty changes. Do not commit, push, open an MR, or modify Jira without explicit permission. Tests are explicitly authorized for implementation.
- Live database tests must use an explicitly provisioned **disposable** PostgreSQL database; never point migration or cleanup operations at a shared or production database. Report missing infrastructure as blocked, not passed.
- Whole-suite quality gates and browser verification are owned by later stages, not this plan.

## File Map

- `src/external/alembic/versions/<new_revision>_add_workflow_recovery_statuses.py`: one new migration on the current Alembic head.
- `tests/codemie/migrations/test_workflow_recovery_statuses.py`: focused PostgreSQL migration coverage.
- `src/codemie/core/workflow_models/workflow_execution.py:31-38`: shared enum; touch validation only if an acceptance test demonstrates a real gap.
- `tests/codemie/core/workflow_models/test_workflow_execution.py`: enum and model validation coverage.
- `tests/codemie/rest_api/routers/test_workflow_execution_status_contract.py`: saved-row API read and rejection coverage.
- `tests/codemie/service/workflow_execution/test_workflow_execution_service.py`: existing-outcome regression coverage.
- `tests/codemie/rest_api/router_guards/baselines/openapi.json`: only the two enum entries.

## Review Focus

1. Repeated or partially applied migration: no duplicate labels and both labels remain usable (Task 1).
2. PostgreSQL schema/search path or uncommitted enum DDL: target the existing type and commit DDL before inserting new labels (Task 1).
3. Existing serialized statuses, especially `Interrupted`: retain exact values and validate both old and new forms (Task 2).
4. Invalid status after model mutation or on API read: reject it rather than persist or return it (Task 2).
5. Flag settings and existing terminal outcomes: neither configuration creates a new producer or changes the old outcomes (Tasks 1 and 2).

---

### Task 1: Extend the PostgreSQL status enum

**Files:** Create `src/external/alembic/versions/<new_revision>_add_workflow_recovery_statuses.py`; create `tests/codemie/migrations/test_workflow_recovery_statuses.py`. Reference `src/external/alembic/versions/d2e3f4a5b6c7_add_authentication_required_to_workflow_status_enum.py:35-40`.

**Interfaces:** Consumes the existing PostgreSQL type `workflowexecutionstatusenum` and the actual current Alembic head. Produces a new revision with `upgrade() -> None` and `downgrade() -> None`; database labels are `RECOVERING` and `NEEDS_TRIAGE`.

**Test-first: yes —** a live PostgreSQL test applying the new revision to the existing seven-label type fails because the revision and labels do not yet exist.

- [ ] Add `test_upgrade_is_idempotent_and_downgrade_preserves_labels`, using an isolated schema in a disposable PostgreSQL database, the legacy seven labels, and the real Alembic operations context/search path. Parameterize initial type state as neither label present and only `RECOVERING` present. For each case call `upgrade`, commit, call `upgrade` again, and assert `pg_enum` contains each new label exactly once; insert both labels into columns representing execution and state, then call `downgrade` and assert both remain. Exercise both flag settings via the existing configuration test seam without adding a flag; assert the same labels and that the migration reads no feature configuration. If that flag has no configuration seam, assert the revision has no flag/config dependency rather than claiming a flag integration was exercised.
- [ ] Run `poetry run pytest tests/codemie/migrations/test_workflow_recovery_statuses.py -v` against the disposable PostgreSQL instance. Expected: failure due to missing revision/labels, not a missing database; if infrastructure is unavailable, stop and report blocked.
- [ ] Check the Alembic head graph from `src/external/alembic/alembic.ini` using the repository's configured environment; use the actual single head as `down_revision`. If multiple heads exist, stop for resolution rather than guessing or rewriting history. Add one revision using `ALTER TYPE workflowexecutionstatusenum ADD VALUE IF NOT EXISTS` for each exact uppercase label and a no-op downgrade. Honor the application's configured schema/search path.
- [ ] Rerun the focused command above. Expected: all cases pass; enum DDL is committed before insert checks, and the disposable schema is cleaned up.

### Task 2: Expose, validate, and document the shared status contract

**Files:** Modify `src/codemie/core/workflow_models/workflow_execution.py:31-38`, `tests/codemie/core/workflow_models/test_workflow_execution.py`, `tests/codemie/service/workflow_execution/test_workflow_execution_service.py`, and `tests/codemie/rest_api/router_guards/baselines/openapi.json`; create `tests/codemie/rest_api/routers/test_workflow_execution_status_contract.py`.

**Interfaces:** Consumes Task 1's migrated `workflowexecutionstatusenum`. Produces `WorkflowExecutionStatusEnum.RECOVERING` and `.NEEDS_TRIAGE`; existing `WorkflowExecution.overall_status`, `WorkflowExecutionState.status`, `WorkflowExecutionResponse.overall_status`, and `WorkflowExecutionStateResponse.status` retain their shared enum types.

**Test-first: yes —** exact enum membership, OpenAPI schema, and persisted API reads fail because the new members are absent.

- [ ] Add `test_execution_status_members_are_backward_compatible` asserting the complete name/value mapping: `IN_PROGRESS: In Progress`, `NOT_STARTED: Not Started`, `INTERRUPTED: Interrupted`, `FAILED: Failed`, `SUCCEEDED: Succeeded`, `ABORTED: Aborted`, `AUTHENTICATION_REQUIRED: AUTHENTICATION_REQUIRED`, `RECOVERING: RECOVERING`, `NEEDS_TRIAGE: NEEDS_TRIAGE`. Assert both model fields accept each new enum and reject `"NOT_A_STATUS"` at construction.
- [ ] Add live PostgreSQL API tests using a disposable database with the actual application schema migrated through Task 1. Parameterize the two new statuses; save an actual execution and state via the existing ORM, then call `GET /v1/workflows/{workflow_id}/executions/{execution_id}` and its `/states` route. Mock authentication/authorization and external cost hydration only, not persistence, service reads, or response construction. Assert HTTP 200 and exact `overall_status` and state `status` values. Commit each write before reading; assert both legacy `INTERRUPTED` fields still serialize as `"Interrupted"`.
- [ ] In the same API test file, test invalid `"NOT_A_STATUS"` after assignment to an execution: the real save/commit must reject it and a subsequent read must not return it as valid. Separately inject an invalid status at the API service-read seam and assert the API cannot return HTTP 200 with that status as a valid execution response. The latter is a corruption/validation seam test, not a claim that PostgreSQL permits invalid enum rows. Add model-level validation only if these boundary tests expose a gap; do not weaken the native enum.
- [ ] Extend focused existing lifecycle tests to capture persisted execution status for `finish`, `fail`, `abort`, `interrupt`, and `mark_authentication_required`; assert respectively `SUCCEEDED`, `FAILED`, `ABORTED`, `INTERRUPTED`, and `AUTHENTICATION_REQUIRED`, never either new member. Exercise both flag settings only if an existing flag seam is available; otherwise explicitly document that no flag exists and verify no new status assignments or feature-flag checks are introduced in the production diff. These are regression guards, not the persisted-read proof.
- [ ] Run `poetry run pytest tests/codemie/core/workflow_models/test_workflow_execution.py -k execution_status_members_are_backward_compatible -v` and `poetry run pytest tests/codemie/rest_api/routers/test_workflow_execution_status_contract.py -v` against the disposable migrated database. Expected: relevant new-member cases fail before implementation; report infrastructure failures separately.
- [ ] Add the two exact enum members without changing the existing seven. Make only a narrowly scoped validation correction if the invalid-status boundary tests proved it necessary; do not alter runtime lifecycle decisions.
- [ ] Update only the `WorkflowExecutionStatusEnum` enum list in `tests/codemie/rest_api/router_guards/baselines/openapi.json`, adding the two uppercase values in generated schema order. Do not run the baseline regeneration utility blindly: it also writes the route-precedence baseline. Compare against the pre-existing baseline so no other content changes.
- [ ] Rerun the two focused commands above; run `poetry run pytest tests/codemie/service/workflow_execution/test_workflow_execution_service.py -v` and `poetry run pytest tests/codemie/rest_api/router_guards/test_openapi_snapshot.py -v`. Expected: focused cases and snapshot pass. The snapshot requires the enterprise package; if absent, report blocked rather than passed. Keep all existing unrelated dirty files intact.

## Negative-constraint pass

- Task 1 uses the existing type, adds only a new unconditional revision, does not remove labels or consult the flag, and does not rewrite migration history.
- Task 2 adds no producer, flag, runtime lifecycle semantics, unrelated API, SDK, UI, harness, enterprise-repository, or route-precedence changes; its only baseline change is the two enum strings.
- Both tasks preserve dirty work, use only disposable database resources, and include no commit, push, Jira, MR, whole-suite, or browser-verification step. Tests are authorized by the caller.

## Deviation after MR review (2026-11-05)

- The live-database tests skipped in CI (they need `CODEMIE_DISPOSABLE_PG_URL`), so they guarded nothing. `test_workflow_recovery_statuses.py` now replays the revision with a mocked `op`, as `test_credentialtypes_enum_migrations.py` does. It also checks that every `WorkflowExecutionStatusEnum` member name is a label added by some migration.
- `test_workflow_execution_status_contract.py` is removed. The model tests, the OpenAPI snapshot and a live API read on the local stack (reported in the MR) cover the API contract.
- The model test no longer pins the full member list. It checks the existing values, the two new values, and rejection of an unknown value.
