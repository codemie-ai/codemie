# EPMCDME-18546 (backend): category lists agree with category counts

Parent story EPMCDME-17254, branch EPMCDME-17254, MR !5009. The categories admin page turns the workflow and hosted-app counts into links that open a list filtered by one category. For a platform admin (`users.is_admin`), the list behind each count must hold the same items as the count. Counts come from `count_category_usage` (`src/codemie/repository/category_usage.py:90`): marketplace = `is_global` true, project = every other row, hosted apps with `deleted_at` never counted.

## Findings (from technical-analysis.md)

- Workflow marketplace list (`scope=marketplace`) and project list (no `scope`, `is_global = false`) split like the counts. `workflows.is_global` is NOT NULL, so NULL cannot occur. The category goes in the JSON `filters` param (`{"categories":["<id>"]}`). The filter code is in `workflow_config_index_service.py`, `filter_services.py:78`, `compose_filter_functions.py:89`, not in `workflow_config_repository.py`.
- Both workflow lists drop `mode != SEQUENTIAL` (`workflow_config_index_service.py:75-80`); the counts do not. Legacy autonomous workflows with a category are counted but not listed. Whether such rows exist is unverified.
- Hosted marketplace list (`scope=marketplace`) equals the marketplace count. Deleted apps are excluded the same way in both: a DB CHECK ties `lifecycle_state='active'` to `deleted_at IS NULL`.
- Hosted `scope=project` for a platform admin returns every active app, published ones included (`catalog.py:102-105`, recorded as CORE-18). Its list is therefore project + marketplace apps, longer than the project count. The default `scope` is `mine`, so the page must send `scope=project` or `scope=marketplace`. The list has no total; counting means following `next_cursor`.
- EPMCDME-18547: DELETE of a category is refused while an assistant, workflow or live hosted app uses it (`category_service.py:271`). No list or filter can return a deleted id: hosted lists show only active apps, and `?category=<deleted id>` is 422 `INVALID_FILTER` (`catalog.py:586`). The only residues are `purging`/`purged` hosted apps that keep the id in `categories` (neither counted nor listed), and an assign that races the delete (count-then-delete takes no lock).

## Behavior

1. **Optional hosted-list filter.** `GET /v1/hosted-applications` gets an optional boolean query parameter `is_global`, default `None`. "Set" means `is_global is not None`, in the router default, in the filter terms and in the cursor scope; a truthiness test would drop exactly `false`, the value the page sends. When set, it narrows the rows the scope already allows to apps with `is_global` equal to that value, in every scope. The categories page sends `scope=project&is_global=false` for "project hosted apps" and `scope=marketplace` for "marketplace hosted apps". When the parameter is absent nothing changes: same rows, same cursors, same response. It joins the cursor scope only when set, as `category` does (`catalog.py:581-583`), so cursors minted before it still match, and a cursor minted with one value is refused (`INVALID_CURSOR`) when replayed without it or with the other value. It is not `mine`-only. It is not the existing `status` filter, which is `mine`-only and means something else.
   `is_global` is a stable public parameter, not a workaround to be removed: it stays even if the Project tab changes later. Its OpenAPI description reads: "with scope=project, false excludes published apps".
2. **Workflows: no production change.** Legacy autonomous workflows stay counted and not listed. A test documents the difference. The MR report states the result of the one-off data query for categorised non-sequential workflows (`SELECT count(*) FROM workflows WHERE mode <> 'Sequential' AND categories <> '[]'::jsonb`; the stored enum form is checked in the model first) and lists the three ways to close the gap, none applied here: include non-sequential workflows in the list only when the categories filter is set; make the count exclude them while the delete guard keeps the unfiltered count; migrate the legacy rows. If the result is above zero, the report says so explicitly and names a follow-up ticket as required.
3. **Tests (the main deliverable).** On real data, for a platform admin, for the same rows:
   - Hosted (real PostgreSQL, existing `database`/`live_app` fixtures): `scope=marketplace` and `scope=project&is_global=false`, each followed through `next_cursor`, give the number `count_category_usage` reports for hosted apps (marketplace / project). Deleted apps are in neither list nor count. The fixture admin is an eligible internal user, and 0 items against a count above 0 fails the test. `is_global=false` excludes a published app. A published app in `scope=project` without the filter is returned (pins CORE-18). Unknown category id stays 422 `INVALID_FILTER` (existing behaviour; the workflow list returns an empty 200 for the same input). A cursor minted with `is_global=false` replayed without it, or with `true`, gives `INVALID_CURSOR`; a cursor minted without the parameter still validates. Tests that follow `next_cursor` across a write use `sort=created_desc`.
   - Workflows (real PostgreSQL gated on `TEST_LOCAL_PG_URL`, per-test schema, as `test_workflow_mcp_hook_postgres.py`): marketplace and project lists filtered by a category match the counts; a legacy autonomous workflow with the category is counted and not listed (documents the gap).
   - Compiled-SQL equality tests (`test_catalog.py:1123-1144` style) are extended to the new `is_global` term, so something survives when the real-data tests skip.
   - Router and catalog unit tests for the new parameter: passed through, absent = unchanged, `false` kept, bad value rejected.
   - If a real PostgreSQL is not available in the run environment, the real-data tests are written and skip, and the MR lists AC1, AC2, AC3 and AC5 as NOT VERIFIED, never as passed.
4. **OpenAPI.** The baseline `tests/codemie/rest_api/router_guards/baselines/openapi.json` is regenerated after the rebase (not hand-merged) and contains the new parameter with the description above.
5. **Rebase and MR.**
   - Rebase `EPMCDME-17254` onto `origin/main` in a temporary separate git worktree, resolve conflicts, then move the branch in the main worktree with `git reset --keep`. `.codemie/codemie-cli.config.json` and `.ai-run/sdlc-factory/doctor.json` are never stashed, reverted or committed.
   - Re-run the category tests and the touched router tests after the rebase, then push with `--force-with-lease` to `EPMCDME-17254` only. No new branch, no new MR.
   - Commit subjects start `EPMCDME-18546: ...` (or `EPMCDME-18039: ...` for a fix to the existing usage-count code).
   - Update the MR !5009 description: rebase done, what was checked, the result, the two gaps and how each was handled, which acceptance criteria ran on a real PostgreSQL (naming the run) and which are NOT VERIFIED.
   - The MR report lists the reported-only items: `scope=project` stays wide, autonomous workflows, the maintainer difference, an ineligible admin's empty hosted list, the `purging`/`purged` residue.
   - MR notes: DELETE of a category leaves no reference unless an assign races the delete. For the UI part: a deleted category gives 422 `INVALID_FILTER` on a hosted list (treat it as "category no longer exists") and an empty 200 on a workflow list.

## Acceptance criteria

- AC1: With `scope=marketplace`, the hosted list for a category has as many apps as the marketplace hosted count, for an admin.
- AC2: With `scope=project&is_global=false`, the hosted list for a category has as many apps as the project hosted count, for an admin.
- AC3: Deleted (`purging`/`purged`) hosted apps appear in no hosted list and no count.
- AC4: Without `is_global`, hosted lists return exactly what they return today, including published apps in `scope=project`; a test pins this.
- AC5: Workflow marketplace and project lists filtered by a category have as many items as the matching counts, except legacy autonomous workflows, which a test documents as counted but not listed.
- AC6: A `NULL`-equivalent `is_global` is treated as project everywhere it can occur; for workflows and hosted apps it cannot (NOT NULL), and a test or note says so.
- AC7: Category DELETE leaves no reference a category list or filter can return, unless an assign races the delete (guard test, unknown-id 422, deleted apps not listed); the purging/purged residue and the race are stated in the MR.
- AC8: The OpenAPI baseline matches the code, ruff format and check pass, and the four category test files plus the touched workflow and hosted router tests pass. AC1, AC2, AC3 and AC5 additionally ran (not skipped) at least once on a real PostgreSQL and the MR names the run; otherwise the MR lists them as NOT VERIFIED.
- AC9: The branch is rebased on `origin/main`, pushed with `--force-with-lease` to `EPMCDME-17254` only, the user's two local files are untouched, and the MR description is updated.
- AC10: `is_global=false` is honoured (not treated as unset): a published app is excluded, and a cursor minted with `is_global=false` is refused with `INVALID_CURSOR` when replayed without it or with `true`; a cursor minted before the parameter still validates.
- AC11: The MR report states the data-query result for categorised non-sequential workflows and the three fix options; if the result is above zero it names a follow-up ticket as required.

## Non-goals

- No change to `list_scope`, to who sees what, or to the Project tab (CORE-18 stays).
- No change to `count_category_usage`, the delete guard, or the workflow lists' autonomous-mode filter.
- No fix for the maintainer difference (workflow list treats a maintainer as a member, hosted treats one as a platform admin); reported only.
- No UI work (EPMCDME-18546 UI part, EPMCDME-18547).
- No change to `purging`/`purged` apps' `categories`, and no row lock for assign-vs-delete races.
- No stash, `--autostash`, revert or commit of the user's two local files; no new branch or MR.
- No production change beyond the `is_global` parameter; the other checks are tests only.

## Decisions

- Optional hosted `is_global` filter over changing `scope=project` or leaving the gap: the page can then split project from marketplace without changing who sees what. — user
- Leave autonomous workflows as they are, document by test and report, over changing the counts or adding a list switch: the count change would let the delete guard miss them. — user
- Rebase in a temporary worktree plus `git reset --keep` over autostash or asking the user to move the files. — user
- Regenerate the OpenAPI baseline after the rebase over hand-merging it. — user
- "Platform admin" means `users.is_admin`; the maintainer difference is reported, not fixed. — user
- Parameter named `is_global` (boolean, all scopes) over reusing `status`: `status` is `mine`-only and means draft/published/unpublished.
- The filter is added to the cursor scope only when set, over always: old cursors stay valid.
- Real-data tests per entity (hosted and workflow fixtures are separate) over one combined test: the hosted fixture has no `workflows` table.
- `is_global` is a stable public parameter documented as "with scope=project, false excludes published apps", over a temporary workaround, and over adding `is_global IS NOT TRUE` to `scope=project`. — user, answers AR-4
- Autonomous workflows stay counted and not listed; the MR reports the data-query result and the three fix options, with a follow-up ticket required if the result is above zero. — user, answers AR-2
- "Set" means `is_global is not None` over a truthiness test, which would drop `false`.
- Real-data criteria AC1, AC2, AC3 and AC5 are reported NOT VERIFIED when no real PostgreSQL ran them, over counting a skip as a pass.

## Open risks

- Real PostgreSQL availability (`HOSTED_TEST_DATABASE_URL`, `TEST_LOCAL_PG_URL`) is unverified; without it AC1, AC2, AC3 and AC5 are reported NOT VERIFIED.
- The data query for categorised autonomous workflows is left to the user; the gap may exist in production data, and then needs a follow-up ticket.
- The rebase may conflict in the OpenAPI baseline and `test_hosted_applications_router.py`.
- The UI must send the right parameters (`scope=project&is_global=false`, `scope=marketplace`, JSON `filters` for workflows); the default hosted `scope=mine` shows only the caller's apps, and a bare `scope=project` stays wider than the count.
- An admin whose `users` row is not an eligible internal user gets empty hosted lists.
- A duplicate id inside one `categories` array would make the count exceed the list by one; the hosted write path was not traced.
- Whether a maintainer who is not `is_admin` can open the categories page is unverified.
