# Edit custom cohorts - Plan

Implements `spec.md`. Every task starts with its failing tests, leaves the tree green and can be committed alone. Backend and UI are built in parallel by two agents. The section "API contract" in the spec is binding for both.

Branch in both repositories: `EPMCDME-19241_project-models-over-cohort`.

## Rules for every task

- Leave the user's uncommitted local files alone and stage files by name.
- Do not restart the UI, backend or containers. The backend runs without `--reload`, so it shows the new API only after a restart by the coordinator.
- Run the related tests only, plus `make ruff` in the backend, and `npm run typecheck` and `npm run lint` in the UI.
- No migration and no new configuration.

## Acceptance coverage

| Criteria | Tasks |
|---|---|
| AC1 | U4 |
| AC2 | B1, U2, U3 |
| AC3, AC5 | B2, U1, U3 |
| AC4 | B1, B2, U1 |
| AC6, AC7, AC9, AC12 | B2, B3 |
| AC8, AC10, AC11 | B2, B4 |
| AC13 | U1, U2 |
| AC14 | U2, U3 |
| All, in the browser | V1 |

## Backend (`codemie`)

### B1. User list marks the cohort's members

Files:
- `src/codemie/repository/user_enrichment_repository.py`
- `src/codemie/rest_api/routers/cohorts.py`
- `tests/codemie/repository/test_user_enrichment_repository.py`
- `tests/codemie/rest_api/routers/test_cohorts_router.py`

Tests first:
- members come first and are marked; the others follow by email; paging does not repeat or skip anyone;
- an inactive member, an external member and a member email without a platform user are listed; inactive non-members are not;
- filters and search apply to members too; `in_cohort_total` counts only the matching members;
- a stored lower-case email matches a mixed-case platform email;
- members of another cohort are not marked;
- the router passes `cohort_id` on, and without it calls the existing query with the same arguments; a non-admin gets 403; with the feature off the list is empty.

Change:
- Add `search_users_for_cohort(session, cohort_id, text, filters, page, per_page)`, returning the rows, the total and the member total. It is a full outer join of the platform users with this cohort's members on the lower-cased email. A row is kept when the user is eligible or is a member. `search_users` keeps its behaviour; share the text condition and columns between the two.
- `EnrichmentUserItem` gets `in_cohort: bool = False`, `EnrichmentUserListResponse` gets `in_cohort_total: int = 0`. One existing test compares a whole item and needs the new field.

### B2. Edit in the service, in one transaction

Files:
- `src/codemie/repository/cohort_repository.py`
- `src/codemie/service/cohort/cohort_service.py`
- `tests/codemie/service/cohort/test_cohort_edit.py` (new)
- `tests/codemie/service/cohort/test_cohort_creation.py` (unchanged, must stay green)

Tests first:
- one removed, one added, the rest stay; the count equals the stored rows;
- filters add to the current members; an exception wins over a filter; a chosen email wins over an exception;
- removing an email that is no longer a member or a platform user is accepted; an unknown chosen email is refused;
- an empty result is refused; growing past the limit is refused; reducing or renaming a cohort already over the limit works;
- rename, change of letter case only, name taken by a custom cohort, name taken by a predefined value; an unchanged name is not checked when a predefined value now equals it;
- a name conflict together with member changes saves neither; an error between removing and adding leaves everything as it was;
- models and default model stay; the status is `Ready` throughout;
- `Creating`, timed-out `Creating`, `Failed` and predefined cohorts are refused, an unknown id is not found;
- `cohort_list_for_user` limits an added person and no longer limits a removed one.

Change:
- Repository: `lock(session, cohort_id)` (select for update, no commit), `member_emails(session, cohort_id)` and `save_edit(...)`, which removes and adds members in batches, updates name, count and `updated_at`, and commits once. The module docstring says every method commits its own write; adjust it for `lock`.
- Service: `edit_cohort(session, cohort_id, selection, name=None)` returning `CohortStatusResult`. Order: resolve, lock, check status, check name if changed, resolve the selection, compare with the current members, save. Any error rolls back.
- Move the request-size and unknown-user checks out of `create_cohort` into a helper used by both. Edit skips the unknown check for exceptions.
- `_validate_name` accepts the id of the cohort being renamed and ignores that cohort.
- `delete_cohort` calls `lock` first.

### B3. Route

Files:
- `src/codemie/rest_api/routers/cohorts.py`
- `tests/codemie/rest_api/routers/test_cohorts_router.py`

Tests first: 200 with id, name, status and count; every refusal in the spec's table with its code; an unknown body field gives 422; no background task is scheduled; with the feature off nothing is read.

Change: `PATCH /cohorts/{cohort_id}` with `_require_cohorts_enabled`. Move the three selection fields and their size check from `CreateCohortRequest` to a shared base model. `UpdateCohortRequest` adds the optional name.

### B4. PostgreSQL checks

File: `tests/codemie/service/cohort/test_cohort_edit_pg.py` (new). SQLite ignores row locks, so these need PostgreSQL:
- the member-marking query of B1 returns the same result as on SQLite;
- two overlapping edits are both kept and the count is right;
- an edit overlapping a delete, in both orders, ends without a deadlock and leaves no members;
- while an edit is uncommitted, a second connection still sees the old members and `Ready`;
- replacing 10,000 members is timed and the figure reported. If it takes more than about 5 seconds, stop and report. Run it early, because the UI is built in parallel.

Run: `HOSTED_TEST_DATABASE_URL=<isolated database> make test-pg PG_TESTS="tests/codemie/service/cohort/test_cohort_edit_pg.py"`. Use a throwaway container named `edit-cohort-*` on a free port and remove it afterwards, never the running `postgres` container.

## UI (`codemie-ui`)

Paths are under `src/pages/settings/administration/cohortsManagement/` unless they start with `src/`.

### U1. Selection starts from the current members

Files: `hooks/useCohortSelection.ts`, `__tests__/useCohortSelection.test.ts`, `src/store/cohorts.ts` (the `in_cohort` type only).

Tests first (the existing ones stay unchanged):
- with 50 members the count starts at 50 and member rows are ticked;
- unticking a member lowers the count and sends an exception; re-ticking restores the start state with no change left;
- an untick survives page, search and filter changes;
- Select all adds only the matching non-members to the count, restores unticked members that match the filter and keeps other unticks;
- Select all is not offered when every match is already selected;
- the change summary gives the right added and removed numbers.

Change: two optional inputs, `memberCount` and `memberTotal` (members among the matching users), both 0 for create. Exceptions keep the user row, not only the email, so that member unticks can be told from select-all exceptions. New outputs: `added`, `removed`, `hasChanges`.

### U2. Store and shared form

Files: `src/store/cohorts.ts`, `src/store/__tests__/cohorts.test.ts`, `components/CohortForm.tsx` (new), `CreateCohortPage.tsx`.

Tests first:
- `updateCohort` sends PATCH, shows a toast and drops the cached members of that cohort;
- a rejected save reaches the caller and shows no success toast;
- `loadEnrichmentUsers` stores `in_cohort_total`, and 0 when the response has none;
- `CreateCohortPage.test.tsx` passes unchanged.

Change: move the form out of `CreateCohortPage` into `CohortForm` (name, search, filters, counter, table, unsaved-changes popup). Its props are the title, submit label, leave message, the cohort being edited if any, and the submit and leave actions. `CreateCohortPage` becomes a thin wrapper. The form clears the stored users when it opens, so a failed load cannot show the ticks of another cohort.

### U3. Edit page and route

Files: `EditCohortPage.tsx` (new), `__tests__/EditCohortPage.test.tsx` (new), `src/router.tsx`, `src/__tests__/router.test.tsx`, `src/constants/routes.ts`, `src/constants/pageTitles.ts`, `src/pages/settings/administration/utils/goBackAdministration.ts`.

Tests first:
- the form waits for a fresh load of the cohort, then shows its name and member count;
- the user list is requested with `cohort_id`;
- Save is disabled until something changes; the name is sent only when it changed; the body holds only the changes;
- a refusal is shown with its reason (`details`, not only `message`; `cohortErrorMessage` reads only `message` today) and the changes stay; the unsaved-changes popup appears;
- predefined, `Creating`, `Failed` and missing cohorts show a message, not the form;
- Back, Cancel and Save return to the page the admin came from, or to the cohort's page after opening the address directly.

Change: route `cohorts/:cohortId/edit` with the two guards the other cohort routes have. Going back uses the existing `navigateBack` helper, as projects do.

### U4. Entry points

Files: `CohortsManagementPage.tsx`, `CohortDetailsPage.tsx` and their tests.

Tests first: "Edit Cohort" in the menu and on the page for a Ready custom cohort opens the edit address; disabled while `Creating`; absent for `Failed` and predefined cohorts.

Change: an "Edit Cohort" menu item after "View"; an "Edit Cohort" button in the page header through `SettingsLayout`'s `rightContent`. The settings layout mock in `CohortDetailsPage.test.tsx` must render the header content.

## Verification

### V1. In the running application (arranged by the coordinator after a backend restart)

A temporary end-to-end test through `docs/e2e/e2e.sh` (see `docs/e2e/verifying-changes.md`), with test cohorts it creates and deletes itself:
1. create a cohort, assign models, edit it from the menu: one person removed, one added;
2. check the count, the Members tab and the unchanged models;
3. check through the API that the added person is limited and the removed one is not;
4. rename from the cohort's page, then try a taken name;
5. add a group with Select all and compare the count shown with the count stored.


### V2. Finish

Self-review of both diffs against the acceptance criteria, then a report with the commands run and anything not verified. No push and no merge request.
