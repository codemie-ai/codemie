# Spec: recover a SharePoint datasource stuck in Fetching

**Tickets**: EPMCDME-13219 (parent), EPMCDME-17334 (backend, `codemie`), EPMCDME-17335 (UI, `codemie-ui`) · **Date**: 2026-11-18 · **Size**: L · **Order**: `codemie` first, then `codemie-ui` against its contract.

## Why

A hung Graph call or a dead worker leaves `is_fetching=true` forever, because the watchdog skips Fetching rows (`get_stale_in_progress`, `rest_api/models/index.py:1081`). Plain Save stores config and starts nothing, and the UI hides reindex while Fetching. A forced reindex leaves the old job running, and it later overwrites the new result (repro run 1). Error texts don't say what's wrong. Today the only fix is to delete and recreate the datasource.

## Approaches

Chosen: a persisted run token on `IndexInfo`. It holds across pods and restarts and lets a stale loader stop early, at the cost of a migration. Rejected: an in-memory cancel registry (per process, lost on restart) and registry plus token (the token alone is enough).

## Backend — `codemie` (EPMCDME-17334)

1. **Columns.** Add nullable `run token` and `fetch start` columns (alembic). Only targeted UPDATEs write them. They're excluded from `IndexInfo.update()`, from the API response and from the OpenAPI schema.
2. **Guard.** A job is handed its token at request time and never re-reads it. Every state write is a targeted UPDATE with `WHERE run_token IS NOT DISTINCT FROM :job_token`. That covers the `IndexInfo` writers (`start_fetching`, `start_progress`, `move_progress`, `update_progress`, `complete_progress`, `set_error`, `decrease_progress`), plus `set_queued` and `clear_queued` (converted from `update()`) and SharePoint `_on_process_end`. `_on_process_end` clears only `sharepoint.access_token` and `sharepoint.expires_at`, and only while the token matches. If a guarded UPDATE changes 0 rows, check whether the row exists. A missing row raises `IndexDeletedException` as today. An existing row raises the new `StaleRunException`, which is logged and stops the job with no ES delete, no status write, no `_on_process_end` and no error callback. Other types never get a token, so null matches null and nothing changes for them.
3. **Rotation at request time.** The API or trigger writes a new token before `schedule()` or the concurrency queue, on every SharePoint path:
   - create: set by `IndexInfo.new` / `_init_index` on insert
   - full reindex
   - cron (`reindex_sharepoint`): it reads the saved row first and rotates only if the token is still the one it read, so a recovery save in between wins and the scheduled run is skipped. Microsoft sign-in datasources are skipped too
   - watchdog resume: only after `try_claim_for_resume` succeeds; it changes only the token and otherwise behaves as before
   - recovery save

   A queued job has already invalidated the old one. `start_fetching` and the recovery-save rotation set `fetch start` to now.
4. **Stopping the old job.** Before each ES bulk write, the job re-checks the token and drops the batch on a mismatch (`StaleRunException`). A write or delete that has already passed its check can still land, because all runs share one index (NG11). `SharePointLoader` checks the token before every Graph or token request and between retries, so a stale job stops within one `loader_timeout`. A hung old job keeps its concurrency slot until its current call returns. The new job doesn't wait for it to stop, only for a free slot. `StaleRunException` and the typed SharePoint errors re-raise through the broad handlers in `fetch_remote_stats`, `lazy_load`, `_process_batch` and `_try_commit_stats`.
5. **Recovery save** (`update_knowledge_base_sharepoint`). It applies when the datasource is Fetching AND one of these holds:
   - a fetch-relevant field changed: site URL, `setting_id`, auth type and OAuth fields, a new non-empty `access_token`, include pages/documents/lists, files filter, max file size
   - the integration's `update_date` is later than `fetch start` (NULL `fetch start` counts as changed). The integration is resolved through `SettingsService.retrieve_setting` with the same fallback the job uses.

   Other saves keep today's behaviour. The order is: load the row and snapshot it, compare, check the integration, run the pre-check (`check_sharepoint_connection`; OAuth checks token presence only, and an empty token is a 422 as today, `kb_sharepoint.py:155-161`), call `update_index`, rotate, schedule.
   - Pre-check fails on the details (sign-in, access, integration, a rejected site URL): one targeted UPDATE rotates the token and sets Error with the typed message, clearing `is_fetching`. Config is not saved. Return 422 with `message` = `INCORRECT_DATASOURCE_SETUP_MESSAGE` and `details` = the typed message, the same as create.
   - Pre-check can't run (timeout, no connection, 408, 429, 5xx, an unexpected error): 422 with a "try saving again" text. Neither the row nor its running fetch is touched, and config is not saved. (Changed in review.)
   - Pre-check passes: save, then one UPDATE that rotates the token and sets `fetch start=now`, then schedule `reprocess`. Return `SHAREPOINT_FETCH_RESTARTED` = "Saved. Fetching restarted with the updated details." in the existing response shape.
   - Phases after a passing save (no new state values):

     | Phase | is_fetching | is_queued | error | text | progress | Badge |
     |---|---|---|---|---|---|---|
     | Accepted | true | false | false | cleared | untouched | Fetching |
     | Queued (only if the concurrency limit is on and no slot is free) | false | true | false | unchanged | untouched | Queued |
     | Running (`start_fetching`) | true | false | false | unchanged | reset to 0 | Fetching |

   - A failed recovery leaves the datasource in Error, where today's rules apply ("Save & Reindex").
6. **Time limit.** Add `fetch_timeout_seconds` (default 1800) under `sharepoint_loader` in `config/datasources-config.yaml`. A sweep (`service/index/sharepoint_fetch_sweep.py`) claims SharePoint rows that have `is_fetching=true` and a `fetch start` older than the limit or NULL (this covers rows stuck before deploy). Claims follow the `try_claim_for_resume` pattern. The sweep rotates the token to a new non-null value and sets Error with a message built from the limit in minutes:
   - integration auth: check the site URL and SharePoint integration, then use "Save & Reindex"
   - OAuth: sign in with Microsoft again on the edit page, then use "Save & Reindex"
   - both: if the site is very large, ask an administrator to raise the fetch time limit (added in review, the limit is total age)

   The app starts the sweep (`rest_api/main.py`) and runs it every 60 seconds on its own worker thread, on every pod, whether or not the trigger engine is on. The claim is a conditional UPDATE, so one pod moves a given row. (Changed in review.)

   Other types keep the `is_fetching` exclusion.
7. **Typed errors** (`sharepoint_loader.py`, `datasource/exceptions.py`).
   - Any auth failure raises a typed error: final 401, `invalid_client`, `invalid_tenant`, expired or missing OAuth token. So does a 403/404 on the site lookup or the drives listing.
   - A 403 on the pages or lists listing, or a 403/404 on a library root, skips that section or library and records it in `processing_info.denied_sections`. The run fails with a message naming them only when every enabled section was denied, or when nothing was imported and access is the only cause. (Changed in review.)
   - A single file on 403/404 is still skipped. A run with 0 chunks whose skipped files were all 403 reports a permission error.
   - Each message names the cause in user terms (client ID/secret, tenant ID, site URL, access, Microsoft sign-in), includes non-secret values such as the site URL, and says where to fix it and to use "Save & Reindex". Error codes go to logs only. The 422 `details` and `IndexInfo.text` carry the same text.

## UI — `codemie-ui` (EPMCDME-17335)

1. Plain Save is the recovery action while Fetching. Add no "Save & Reindex" in that state, and leave `canFullReindex` in `DataSourceEditPage.tsx:54-67` as it is.
2. Toast: the existing `toaster.info(data.message)` (`store/dataSources.ts:300`) shows `SHAREPOINT_FETCH_RESTARTED`. Add no second toast.
3. 422 or network failure: the global error toast shows `message` and `details` (`utils/api.ts:123-144`), and the form keeps its values. The edit page then re-reads the datasource and recomputes `canFullIndex`, so the Error state offers "Save & Reindex" without a reload.
4. OAuth: a recovery save needs a fresh token from `SharePointMicrosoftSignIn` (client validation).
5. Error `text` shows inline, without hovering, in full on the details page (`DataSourceDetails.tsx`). The list row (`DataSourceStatus.tsx`) keeps the tooltip only, because EPMCDME-17335 AC4 asks for it "when the user views it" and AC3 names the view and the list separately.
6. The details view shows the current status when it opens and after a save. While the datasource isn't Completed or Error it polls with the list's `REFRESH_TIMEOUT`, because the list already polls (`DataSourcesPage.tsx:92-94`).

## Acceptance criteria

- AC1: An accepted recovery save invalidates the old fetch, even while the new job is Queued. The old loader stops before its next Graph request.
- AC2: A passing recovery save saves the config, starts a new fetch with no reindex request and shows exactly one toast, "Saved. Fetching restarted with the updated details." The badge reads Fetching, or Queued first when the concurrency limit makes the job wait, and then Fetching.
- AC3: Valid details reach Completed with the documents indexed. List and details update without a reload.
- AC4: A Fetching SharePoint datasource can be edited and saved.
- AC5: A Fetching SharePoint datasource with `fetch start` older than `fetch_timeout_seconds`, or NULL, moves to Error with the limit-based message (OAuth variant: Microsoft sign-in). This includes dead workers and rows stuck before deploy.
- AC6: Auth failures and a 403/404 on the site lookup or drives listing give typed messages in user terms with no codes. A denied section or library is skipped and recorded while another one is readable. An all-403 run with 0 chunks reports a permission error. A single-file 403/404 is still skipped.
- AC7: A pre-check that rejects the details returns 422 (typed text in `details`), moves the datasource to Error with the same text and doesn't save the config. If SharePoint can't be checked, the save gets 422, nothing changes and the fetch time limit (AC5) still applies.
- AC8: On every request path, the token is rotated before queueing and the job uses the token it was handed. The old job's state and `_on_process_end` writes are dropped, and so are the ES writes it hasn't started when it fails its token check. An ES write or delete that has already passed the check can still land (NG11). A 0-row guarded write by a stale job raises `StaleRunException`, which never deletes the ES index. A deleted row still raises `IndexDeletedException`.
- AC9: Other types, other SharePoint edits and SharePoint datasources not in Fetching behave as before, except that a newer SharePoint job request invalidates any older running job, and a scheduled SharePoint refresh is skipped when the datasource was deleted, uses Microsoft sign-in, or a newer run took over. The OpenAPI baseline is unchanged.
- AC10: An OAuth recovery save without a token is rejected by the UI validation and by the backend 422.
- AC11 (UI): After a rejected or failed save, the form keeps its values, and the user can correct the details and start a new fetch from the same page without a reload.
- AC12 (UI): A SharePoint datasource in Error shows the full `text` inline, without hovering, on the details page. The list row shows it in the tooltip only.

## Verification

Tests:
- an old job finishing late leaves the new job's index intact
- the sweep and the integration check handle a NULL `fetch start`
- exactly one toast appears on a recovery save
- a full lifecycle of one non-SharePoint datasource is unchanged (null-safe guard)

End to end: the story's run against the mock Graph server (`repro.md` run 2: `repro-hang`, then `ok-site`, plus a still-invalid case).

## Non-goals

- NG1: Behaviour changes to other datasource types.
- NG2: Create-time validation and the create UI.
- NG3: Integration edits reaching a running job by themselves (they're picked up at the next recovery save).
- NG4: Deduping `canFullReindex`, or "Save & Reindex" while Fetching.
- NG5: Page redesign beyond the inline error, the details status and the retry.
- NG6: Fetch speed, or Graph per-call timeout and retry tuning.
- NG7: A time limit for non-SharePoint types.
- NG8: Freeing a hung job's concurrency slot early.
- NG9: Dropped in review: the sweep also runs when `TRIGGER_ENGINE_ENABLED` or `STALE_INDEXING_WATCHDOG_ENABLED` is off.
- NG10: Dropped in review: `reindex_sharepoint` now re-reads the row, because the schedule keeps an old copy of the settings.
- NG11: Isolating document writes between runs. One index per run is covered by EPMCDME-17850. (Added in review.)
- NG12: A time limit based on inactivity instead of total age. (Added in review.)
- NG13: Detecting a plain save made between a scheduled refresh reading the settings and starting. (Added in review.)

## Left to the builder

Column names, how the token is threaded through `schedule()` and `DatasourceConcurrencyManager.run` into the loader, the exact wording of the typed and time-limit messages (the content is fixed above), and the sweep's cadence.
