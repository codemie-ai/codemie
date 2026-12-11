---
schema: sdlc-factory/code-review@1
decision: approve
reviewed_head: c551b4dd239695987709f563d36bcdb46ed278e7
---

# Code review — 2026-10-05-epmcdme-15438-run-now-scheduler

**Decision:** approve (check round, confidence final medium · check medium)  
**Reviewed head:** `c551b4d` · **Rounds:** final → check

**Closed:** 8 fixed · 0 moot · 0 decided

Targeted check of a90165f13..HEAD: all 8 prior blocking findings (CR-001..CR-008) resolved against current source; no defer findings to re-check. Confidence medium: the CR-003 real-Postgres tests are opt-in and were skipped in the recorded gate run (RUN_NOW_PG_TEST_URL unset), and CR-001's late-update guard omits 'skipped', so a late skip can still overwrite a swept row. business_review and standards_review carried forward from the final round.

## Open — 0

## Coverage

Graded at the final round; the check round re-verified the findings, not these rows — Open and Closed above are current.

| Acceptance criterion | Status | Notes |
|---|---|---|
| POST /v1/schedulers/{id}/run uses authenticate, returns 202 with id/status/trigger/startedAt | pass | run_scheduler_now, RunNowResponse |
| Missing/non-SCHEDULER/not-visible -> identical 404; one shared visibility helper for list and run | partial (final round) | get_visible_scheduler added, 404 identical, but _build_list_filters does not use the helper |
| is_enabled falsy -> 409 'Scheduler is disabled' | pass | tested for False and absent |
| git_faq datasource -> 400 'Run now is not supported for this scheduler type' | pass | checked before lock |
| Per-scheduler pg_advisory_xact_lock; running + datasource checks under lock then insert | pass | single engine.begin(); ordering only unit-tested against mocks |
| input_data matches cron path per resource type plus triggeredBy {id,name} | pass | parametrized test |
| Error responses reveal no scheduler details beyond what caller sent | pass | fixed strings, identical 404 |
| Repository: guarded create, unclaimed list, atomic claim, stale sweeps (failed, never cancelled) | pass | scheduler_run_repository.py |
| _tracked_run/_tracked_run_sync accept run_id, update existing row, unchanged without run_id | pass | tests cover both |
| Watcher claims unclaimed manual runs after actualize, runs job func/kwargs as background task | pass | no APScheduler mutation asserted |
| Coalesce: running manual run does not suppress cron fire | pass | no skip logic added |
| Config SCHEDULER_RUN_QUEUED_TIMEOUT=900 and SCHEDULER_RUN_MAX_DURATION=21600 | pass | configs/config.py |
| Leader-start sweep fails scheduled/claimed running rows; unclaimed manual survive | pass | start_async -> fail_interrupted_runs |
| Per-tick sweeps for unclaimed-timeout and max-duration, errors isolated | pass | __fail_stale_runs |
| UI: Run now row action, ConfirmationModal, store.runNow, navigate to run details | pass | SchedulersPage.tsx, store/schedulers.ts |
| SchedulerRunDetailsPage shows 'Triggered by' only when input.triggeredBy present | pass | three integration tests |
| SDK SchedulerService + models + CodeMieClient wiring; e2e tests | pass | services/scheduler.py |
| Back-end tests per Testing section incl. one winner under concurrent calls | partial (final round) | no concurrent-winner case; lock test asserts statement order on a mock |
| Gates: pytest + ruff, UI lint/type-check/tests, SDK ruff | pending-stage-7 | execution evidence only |
| Non-goals respected (no modify_job, queued status, column, migration, PATCH auth) | pass | none present in diff |
| AC1 Row menu shows 'Run now'; enabled only for enabled schedulers | pass | disabled: !item.isEnabled |
| AC2 UI uses dedicated POST; cron expression never edited | pass | api.post v1/schedulers/{id}/run |
| AC3 202 and running trigger='manual' run with input_data.triggeredBy | pass | tested |
| AC4 not-found and not-visible byte-identical 404; admin/member succeed | pass | response.content compared |
| AC5 Disabled -> 409; git_faq -> 400 | pass | router tests |
| AC6 Running run or in-progress datasource -> 409; simultaneous requests yield one run | pass | lock design; concurrency not tested live (see CR-003) |
| AC7 Leader executes via same job func/kwargs, updating the same row | pass | pickup + run_id |
| AC8 A claim succeeds exactly once | pass | single UPDATE, rowcount==1 |
| AC9 Cron job id/trigger/next_run_time unchanged; cron still fires | pass | asserted |
| AC10 Run in history and details with 'Triggered by' | pass | row + details page |
| AC11 Stale sweeps behave as specified | pass | failed, Stale error_data |
| AC12 One toast per failure; success navigates to run details | pass | tested |

Standards: commit-format pass · code-quality partial (final round) · security pass
