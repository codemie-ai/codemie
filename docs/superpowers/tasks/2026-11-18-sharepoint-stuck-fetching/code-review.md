---
schema: sdlc-factory/code-review@1
decision: approve
reviewed_head: 3eb5a897c553f11ec975ec6bfdbd20af017754d3
---

# Code review — 2026-11-18-sharepoint-stuck-fetching

**Decision:** approve (check round, confidence final medium · check high)  
**Reviewed head:** `3eb5a89` · **Rounds:** final → check

**Closed:** 8 fixed · 2 moot · 0 decided

Targeted verifier graded all 10 prior blocking findings against source at f3486f5: 8 resolved (CR-003 to its decided comment-only scope) and CR-001/CR-009 superseded as waived by the recorded code-review.final HITL decision. business_review and standards_review carried forward from the final round; no new findings by design.

## Open — 0

## Pre-existing (not blocking) — 1

- **SharePoint update endpoint lacks write-access check** — `src/codemie/rest_api/routers/index/kb_sharepoint.py:386` — `update_knowledge_base_sharepoint` never checks `Ability(user).can(Action.WRITE, kb_index)`, unlike sibling index routers (code_repositories.py, providers.py). The new recovery-save paths (rotate_run_token with error text at :418, fetch restart at :457) let any caller who can resolve the datasource cancel or restart another owner's fetch. Pre-existing: the endpoint already let any caller overwrite the datasource config without an authorization check before this change, and the original task says to stay strictly within ticket scope; adding authorization to this endpoint is a separate security fix.

## Coverage

Graded at the final round; the check round re-verified the findings, not these rows — Open and Closed above are current.

| Acceptance criterion | Status | Notes |
|---|---|---|
| B1 Columns: run token and fetch start via alembic; only targeted UPDATEs write them; excluded from IndexInfo.update() | partial (final round) | update() re-reads run_token/fetch_started_at in one session then merges them back in another; a rotation in between is overwritten (CR-006) |
| B1 Columns excluded from API response and OpenAPI schema | pending-stage-7 | SQLField(exclude=True) with serialization-schema test; OpenAPI baseline diff is Stage 7 evidence |
| B2 Guard: every state write is an UPDATE WHERE run_token IS NOT DISTINCT FROM :job_token | pass | update_progress guarded; set_queued/clear_queued via update_progress; guarded OAuth token clear |
| B2 0-row guarded write: missing row IndexDeletedException, existing row StaleRunException; stale job stops quietly | pass | _raise_for_missed_write; process() returns on StaleRunException; concurrency manager swallows it |
| B2 Other types never get a token; null matches null | pass | tokens issued only on SharePoint paths; non-SharePoint lifecycle tests present |
| B3 Rotation before schedule/queue on every SharePoint path | pass | create, full reindex, cron reindex_sharepoint, watchdog resume, recovery save all rotate |
| B3 start_fetching and recovery-save rotation set fetch start to now | pass | ProgressUpdate(fetch_started_at) and rotate_run_token(set_fetch_start=True) |
| B4 Re-check token before each ES bulk write and drop batch on mismatch | pass | ensure_current_run before add_documents, _process_batch and delete_by_query |
| B4 SharePointLoader checks token before every Graph/token request and between retries | pass | _check_run in token, site id, graph request attempts and downloads |
| B4 StaleRunException and typed errors re-raise through broad handlers | pass | count/section/batch/commit-stats handlers re-raise; tenacity excludes Stale |
| B5 Recovery save trigger: Fetching AND fetch-relevant change or integration update_date > fetch start | pass | _is_recovery_save/_detect_recovery_save; None update_date edge tracked as CR-010 |
| B5 Order: snapshot, compare, integration check, pre-check, update_index, rotate, schedule | pass | detection and precheck before update_index; restart rotates then schedules |
| B5 Pre-check fails: one UPDATE rotates token and sets Error, config not saved, 422 | pass | rotate_run_token(error_text) then 422 before update_index |
| B5 Pre-check passes: save, rotate + fetch start, schedule reprocess, SHAREPOINT_FETCH_RESTARTED | pass | _restart_fetch_after_recovery_save |
| B5 Phase table: Accepted, Queued, Running | pass | set_fetch_start mode clears text/error and sets is_fetching |
| B6 fetch_timeout_seconds (default 1800) under sharepoint_loader config | pass | present; missing lower bound tracked as CR-001 |
| B6 Watchdog sweep expires SharePoint fetches older than limit or NULL with limit-in-minutes message | pass | cron __expire_sharepoint_fetches + try_expire_fetch conditional UPDATE |
| B7 Typed errors for final 401, invalid_client, invalid_tenant, expired/missing OAuth token, site/drive 403/404 | pass | SharePointAuthException/SharePointAccessException raised on token, site and graph paths |
| B7 Single file 403/404 skipped; all-403 0-chunk run reports permission error | pass | forbidden_file_count and _validate_indexing_result |
| B7 Messages name cause in user terms, say where to fix, Save & Reindex | partial (final round) | build_sharepoint_auth_message always says update integration credentials, even for OAuth causes (CR-002) |
| UI1-UI6 frontend behaviour | na | codemie-ui scope (EPMCDME-17335); not part of this backend subtask |
| AC1 Accepted recovery save invalidates old fetch; old loader stops before next Graph request | pass | rotation precedes schedule; loader _check_run |
| AC2 Passing recovery save restarts fetch with one toast and Fetching/Queued badge | pending-stage-7 | backend half present; toast/badge are UI and runtime evidence |
| AC3 Valid details reach Completed with documents indexed | pending-stage-7 | needs end-to-end run against mock Graph |
| AC4 Fetching SharePoint datasource can be edited and saved | pass | update endpoint no longer blocks |
| AC5 Fetching row older than limit or NULL moves to Error with limit-based message | pass | cron sweep + try_expire_fetch |
| AC6 Auth/site/drive failures give typed user-terms messages; single-file 403/404 skipped | partial (final round) | OAuth auth messages point to integration credentials instead of Microsoft sign-in (CR-002) |
| AC7 Failed pre-check returns 422, moves to Error, does not save config | pass | recovery branch rotates with error text and raises 422 before update_index |
| AC8 Token rotated before queueing; old job writes dropped; deleted row still IndexDeletedException | pass | B2-B4 evidence; late-old-job test |
| AC9 Other types and non-Fetching SharePoint unchanged; OpenAPI baseline unchanged | pending-stage-7 | null-safe guard tests present; OpenAPI baseline is execution evidence |
| AC10 OAuth recovery save without token rejected (backend 422) | pass | _recovery_precheck returns typed text -> 422 |
| AC11/AC12 (UI) form keeps values; inline error text | na | codemie-ui scope (EPMCDME-17335) |
| Verification tests: late old job, NULL fetch start, integration check, non-SharePoint lifecycle | pass | named tests present; toast test is codemie-ui |
| Verification: end-to-end run against mock Graph server | pending-stage-7 | runtime evidence owned by Stage 7 |
| NG1/NG7/NG8/NG10 non-goals | pass | sweep limited to SharePoint; slot release unchanged; no extra re-read in reindex_sharepoint |

Standards: commit-format pass · code-quality partial (final round) · security partial (final round)
