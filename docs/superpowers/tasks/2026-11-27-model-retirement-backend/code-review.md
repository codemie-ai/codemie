---
schema: sdlc-factory/code-review@1
decision: approve
reviewed_head: c4b998b9c53284273c146d0f092ed3a42ecbbb4c
---

# Code review — 2026-11-27-model-retirement-backend

**Decision:** approve (check round, confidence final high · check high)  
**Reviewed head:** `c4b998b` · **Rounds:** final → check

**Closed:** 1 fixed · 0 moot · 0 decided

CR-001 resolved: TestMigrateAssistantsRealSql runs _migrate_assistants on real SQLite tables and asserts base/deployment mapping, trimming, image clearing, max-version-only configuration rewrite and rowcounts (3, 3). The test was read, not executed (Stage 7 owns execution).

## Open — 0

## Coverage

Graded at the final round; the check round re-verified the findings, not these rows — Open and Closed above are current.

| Acceptance criterion | Status | Notes |
|---|---|---|
| 1. RETIRED added to ModelStatus, stored and returned by admin status list | pass | enum, openapi baseline, status list test |
| 2. POST /admin/llm/{base_name}/retire, admin_access_only, four counts | pass | thin router delegating to retire_model_with_status |
| 3. Validation before any write: 404, 400, 409 | pass | _resolve_for_retirement plus locked status checks |
| 4. Reference matching, assistants, configs, workflows, image_generation_model rules | pass | _migrate_assistants/_migrate_workflows; old endpoints untouched |
| 5. Atomic transaction, locks, cache refresh after commit, skipped workflows reported | pass | new _migrate_* helpers used instead of extending _retire_*; equivalent behavior |
| 6. Retired terminal on single and bulk, setting Retired rejected | pass | _set_status_under_lock under row lock |
| 7. is_unavailable replaces DISABLED checks; Retired hidden incl. include_all | pass | visibility, selection guards, router options |
| 8. Rollout: no retirement until all pods run release | na | operational/release-note requirement |
| 9. References outside assets not blocked | pass | no blocking logic added |
| AC-A: migration, Retired status, four counts, image model rule | pass | TestMigrateAssistants, TestMigrateWorkflows, happy path |
| AC-B: rejections return item 3 codes and change nothing | pass | 400/404/409 tests |
| AC-C: forced failure leaves assets and status unchanged | pass | rollback test; asset rollback relies on mocked helpers |
| AC-D: Retired status changes rejected even with stale cache | pass | router tests for 409, bulk per-item, 400 |
| AC-E: regular users do not see/select Retired; admins do | pass | visibility and router tests |
| AC-F: unknown source/target returns 404, no change | pass | test_404_for_unknown_name |
| AC-G: old retire endpoints behave as before | pass | test_old_retire_routes_unchanged |
| AC-H: non-admin gets 403 | pass | admin_access_only dependency test |
| AC-I: GET /admin/llm/status returns retired model | pass | persisted retired row test |

Standards: commit-format pass · code-quality pass · security pass
