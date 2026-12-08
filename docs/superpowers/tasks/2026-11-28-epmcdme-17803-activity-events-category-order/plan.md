# Alphabetical activity-event categories Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task.

**Goal:** `GET /v1/projects/<id>/activity-events/metadata` returns `categories` as Account, Budget, Members, Settings.

**Architecture:** Reorder the single `CATEGORIES` tuple in the taxonomy. Both return sites in the service (`list(CATEGORIES)`) inherit it, and the existing tests that compare to `list(CATEGORIES)` stay green. Sorting only in the service would break those tests and leave two sites to keep in sync. The UI needs no change, because the shared MultiSelect already sorts client-side. The verification tests live in the separate `codemie-test-harness` repo.

**Tech Stack:** Python (codemie); pytest/hamcrest (codemie-test-harness, a separate git repo).

**Spec:** none. Requirements were inline in the ticket (see Acceptance criteria).

No backend tests are written or run unless the user asks. Commit, push and open an MR only when the user asks, using each repository's convention.
- codemie: branch `EPMCDME-17803_sort-activity-event-categories`, subject `EPMCDME-17803: Sort activity event categories alphabetically`.
- codemie-test-harness (public repo): branch `test/activity-category-order` cut from main, commit and PR title `test(test-harness): <subject>`. Stage only the named files, never `git add -A`. No ticket key anywhere (branch, commit, PR, files, comments, xfail reason).
- Merge order: the backend fix must be live before the harness PR lands, because the strict xfail becomes XPASS (a failure) until then.

## Acceptance criteria

- [ ] Metadata endpoint returns `categories` == Account, Budget, Members, Settings, with no "Other".
- [ ] History modal Category filter lists the same set in that order (no UI change).
- [ ] `test_totals_sort_order_and_category_options_come_from_the_api` has no xfail and passes.
- [ ] A new API test asserts alphabetical category order and passes.

negative-constraints: do not add "Other"/FALLBACK_CATEGORY. Task 1 changes only the order of the existing four values. Do not write or run backend tests unprompted (project rule), and keep the ticket key out of the harness repo. All three tasks honour these.

### Task 1: Reorder taxonomy constant (repo: codemie)

**Files:**
- Modify: `src/codemie/service/activity/activity_taxonomy.py:24`

- [ ] **Step 1:** Change `CATEGORIES` to `("Account", "Budget", "Members", "Settings")`. Keep it a literal tuple and add a short comment that the order is alphabetical and visible in the API.
- [ ] **Step 2:** Run the gates one at a time: `make ruff`, then `make license-check`. These are not tests.
- [ ] **Step 3 (only when the user asks for an MR):** Open the MR as Draft, following `.gitlab/merge_request_templates/Default.md`. It is squash-merged. The description needs a `## Test harness` section (see `.ai-run/guides/testing/local-verification.md`). It holds the pasted terminal summary of `make test-harness` as a code block, with no screenshots. It may link the public harness PR, which carries no ticket key. Say in the description that the harness PR lands after this fix is live.

Test-first: no — the harness API test (Task 2) and the UI test (Task 3) are the verification.

### Task 2: New API test for category order (repo: codemie-test-harness)

**Files:**
- Create: `codemie_test_harness/tests/activity/test_activity_events_project_metadata.py`

- [ ] **Step 1:** Fixture check, already done in planning. The `trail_project` fixture (`tests/activity/conftest.py:143-154`) creates a project through `project_utils` and yields `TrailProject(name, instance_id)`, where `instance_id` is the detail's `project_instance_id`. That is the id `activity_utils.get_project_event_metadata(project_instance_id)` takes (`tests/utils/activity_utils.py:187`). Use `activity_utils` and `trail_project`. If the first run shows the metadata call fails for this project, stop and report it.
- [ ] **Step 2:** Create the file with the licence header copied from `scripts/license_template.txt` (same as `test_activity_events_filters.py`) and a module docstring. Write `test_project_metadata_categories_are_alphabetical(activity_utils, trail_project)`, marked `@pytest.mark.activity` and `@pytest.mark.api`. Call `get_project_event_metadata(trail_project.instance_id)`, then make two hamcrest `assert_that` checks, each with a clear failure message:
  - `metadata.categories` is `equal_to(["Account", "Budget", "Members", "Settings"])`. The message says the fixed set and order is expected. This also rules out "Other".
  - `metadata.categories` is `equal_to(sorted(metadata.categories))`. The message says categories must be alphabetical.

  No ticket key in the docstring or comments.
- [ ] **Step 3:** Run `pytest codemie_test_harness/tests/activity/test_activity_events_project_metadata.py` against a stand running the Task 1 backend. Expect PASS. Against an unfixed backend it fails on order.
- [ ] **Step 4:** Gates before the PR: `poetry run ruff check .`, `poetry run ruff format --check .`, `make license-check`, `make scan-internal`. `make scan-internal` exits 0 only when `HARNESS_SCAN_PATTERNS` or `HARNESS_SCAN_CUSTOMER_NAMES` is set and nothing matches. It exits 2 when neither is set, which means the scan was not configured. Report exit 2 as skipped, not as passed and not as a failure.

Test-first: yes — fails against the current backend because the API returns Budget, Members, Settings, Account.

### Task 3: Remove xfail from UI test (repo: codemie-test-harness)

**Files:**
- Modify: `codemie_test_harness/tests/ui/project_history/test_project_history_modal.py:154-160`

- [ ] **Step 1:** Delete the `@pytest.mark.xfail(...)` decorator (lines 154-160), keeping the `# @case project-history-modal_TC_003` comment and the other decorators. Keep the `pytest` import, since other markers use it. Remove any nearby comment that says the API order differs from the modal.
- [ ] **Step 2:** Run the test against a stand with the backend fix. Expect PASS. Before the fix is live, the test fails on order, so this change must land after the backend deploy.
- [ ] **Step 3:** Run the same gates as Task 2 Step 4. Both harness tasks go into one PR, titled `test(test-harness): <subject>`.

Test-first: no — the existing test is the check, and it passes only once the backend fix is deployed.
