# Technical Research

**Task**: hosted applications can_download_live tests
**Generated**: 2026-12-07
**Research path**: filesystem

---

## 1. Original Context

Fix unit tests which were failing due to the last commit (35fde17ea9 "EPMCDME-17888: Expose can_download_live on the app response for managers") on branch EPMCDME-17888_hosted-app-version-download, MR https://gitbud.epam.com/epm-cdme/codemie/-/merge_requests/5010. Working tree already has uncommitted edits to tests/codemie/service/hosted_applications/{test_purge,test_runtime_isolation,test_share_links_pg,test_worker}.py (possibly an in-progress fix; inspect git diff and decide). Identify which unit tests fail and why (run the narrowest relevant pytest per .ai-run/guides/quality-gates.md / testing guides), and what source or test changes are needed.

---

## 2. Codebase Findings

### Existing Implementations

Purpose: tell a manager whether the live version's original can be downloaded.
- `src/codemie/service/hosted_applications/downloads.py:102` `DownloadServiceMixin._live_downloadable(tx, apps)` (new in HEAD). It runs `select(Version, Attempt)` joined on `source_attempt_id`, filtered by `Version.id.in_(live)`. It returns the app ids for which `download_eligible(version, attempt, self.storage)` is true. It returns early with an empty set when no app has an `active_version_id`.
- `downloads.py:84` `download_eligible`. This is the shared rule also used by `open_original` (line ~141) and by `uploads.py:296` (`can_download` on versions). `self.storage` defaults to `None` (`uploads.py:82`), which makes `storage_holds` false.
- `catalog.py:396` `_project` (HEAD adds lines 411-415). It uses `tx.live_downloadable` when the tx has that attribute. Otherwise it runs `_live_downloadable(tx, [app] if can_manage(...) else [])`, a real DB query for managers.
- `catalog.py:637` list path. It sets `tx.live_downloadable` for managed apps in one query.
- `projections.py:43,92` `app_projection(can_download_live=False)`. The field is emitted only in the manager branch.
- Callers of `_project` that hit the single-app path: `catalog.py:486,498,531,878`, `administration.py:83,90`, `covers.py:150,169`, `publication.py:74`.

### Decisions Already in the Code
- Per-request values are cached on `tx` and read with `hasattr` (`eligible_versions`, `covered`, `category_names`, `live_downloadable`). Tests that stub a helper (`_covered`, `_eligible_versions`) rely on this seam.
- Non-managers never trigger the query (an empty list is passed).

### Task Statements Checked Against the Code
- "Last commit broke unit tests": holds. See Section 4 for the two failing tests.
- "Working-tree edits are possibly an in-progress fix": contradicted. None of the four modified test files touches `can_download_live`, `_live_downloadable`, `Version` or `Attempt` for this feature (see Existing Coverage in Section 4).

### Consumers of Changed Contracts
- `app_projection` has a new default kwarg, so existing callers are unaffected. `test_projections.py:106` covers it and passes.
- `_project` now reads `hosted_application_versions` and `hosted_application_storage_attempts` for manager callers on the single-app path. The SQLite-backed fixtures are the consumers that break (Section 4).

### Architecture and Layers Affected
Service layer (catalog and downloads mixin), projection helper, and the test harnesses with a SQLite fake DB.

### Integration Points
SQLModel `Version` and `Attempt` (hosted application tables) and the storage adapter (`provider`, `owns_namespace`).

### Patterns and Conventions
Mixin methods on `HostedApplicationCatalog`. Tests use `FakeRepository` and `FakeTx` over `sqlite+aiosqlite` with hand-picked tables.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/quality-gates.md` has only `make coverage` for pytest. The testing guides were not needed to localise the failures.

### Architectural Decisions
None found for this field.

### Derived Conventions
Tests that need extra tables copy them into the fixture's SQLite `MetaData` (`test_catalog.py:159-183`).

---

## 4. Testing Landscape

### Existing Coverage
Run: `PYTHONPATH=<dir with a stub fcntl.py> poetry run pytest tests/codemie/service/hosted_applications -q --no-cov -p no:cacheprovider`. The result was 10 failed, 625 passed, 341 skipped, 20 errors. The stub was needed because `fcntl` does not exist on this Windows host, so the conftest import fails without it. Postgres tests skip because `HOSTED_TEST_DATABASE_URL` is unset.

**Failures caused by HEAD (2):**
1. `test_catalog.py::test_shared_and_status_describe_the_callers_own_apps`
2. `test_publication.py::test_activate_on_an_unpublished_app_moves_the_active_and_selected_versions`. It reuses the catalog fixtures.

Both fail with `sqlite3.OperationalError: no such table: hosted_application_versions`. The `engine` fixture (`test_catalog.py:159-189`) creates only `Job`, `Attempt`, `Permission`, `ShareLink`, `ActivityEvent`, a partial `Application`, and `UserDB`, `UserProject`, `App`, `Category`, `Interactions`. It has no `Version` table. A manager projection of an app with an `active_version_id` now runs `_live_downloadable`, which joins `Version` and `Attempt`. `test_access_matrix.py` passes, likely because its apps have no active version.

**Failures not caused by HEAD (environment, Windows or fcntl stub):**
- Filesystem-adapter tests: `test_storage_contract.py[filesystem]`, `test_expiration.py::..provider_neutral_seam`, `test_runtime_isolation.py::{storage_opens..., filesystem_type...}`, and `test_worker.py` filesystem and `no_capture` tests.
- `test_covers.py` errors.
- `test_storage_contract.py[s3-fake|gcs-fake]::namespace_binding`.
- These touch no code from HEAD. They were not individually diagnosed and are expected to pass on Linux CI.

**Uncommitted working-tree edits** (git diff):
- `test_purge.py` adds `row.deleted_at = ...`.
- `test_runtime_isolation.py` moves a PG test onto the `database` fixture.
- `test_share_links_pg.py` passes an extra `"Label"` argument to `arevoke_permission`.
- `test_worker.py` relaxes the lease-beat assertions.
- All four are PG-gated or timing-related. Four of the five modified files have PG tests that skip here, so this run cannot validate them. They are unrelated to `can_download_live` and are not a fix for the two failures above. `.ai-run/sdlc-factory/doctor.json` is also modified, and `.hosted-apps-storage/` is untracked.

### Testing Framework and Patterns
pytest, pytest-asyncio and xdist, with SQLite fakes.

### Coverage Gaps
- `_live_downloadable` has no direct test. `test_projections.py` covers only the projection flag.
- Nothing asserts that `can_download_live` is true for a stored original or false for a non-manager.

---

## 5. Configuration and Environment

`HOSTED_TEST_DATABASE_URL` enables the PG-backed tests (unset here). No flags are involved.

---

## 6. Risk Indicators

- Speculative: the minimal fix is to add `Version.__table__` to the SQLite fixture in `test_catalog.py` (copied via `column._copy()` like `Attempt`). Alternatively the tests could stub `_live_downloadable` the way `_covered` is stubbed. `test_publication.py` inherits whichever is chosen.
- Speculative: `Version` and `Attempt` carry PG-specific types and CHECK constraints. The copy pattern at `test_catalog.py:164-166` already handles this for `Attempt`.
- The extra manager-path query on every single-app `_project` call is new runtime cost, and `hasattr(tx, "live_downloadable")` would be always true on a MagicMock tx.
- Windows hosts cannot run the hosted_applications suite without an `fcntl` stub. Results here are indicative only.
- Uncommitted test edits are unrelated and should not be mixed into the fix commit without review.

---

## 7. Summary for Complexity Assessment

The change surface is small. HEAD added a query that joins `Version` and `Attempt` to the single-app projection path for managers. The SQLite fixture shared by `test_catalog.py` and `test_publication.py` lacks the versions table, so two tests fail with "no such table". Source code looks correct. The fix is test-only and sits in one fixture.

Test posture: the projection flag has a unit test, but the new service query has none. The other 8 failures and 20 errors in my run come from running on Windows with a stub `fcntl` and are unrelated. The working-tree edits touch PG-gated tests and timing assertions and do not address these failures.

---

## 8. External References

None named by the task.
