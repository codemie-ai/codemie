# Fix catalog fixture after can_download_live Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Make `test_catalog.py` and `test_publication.py` pass again after commit 35fde17ea9 by giving the SQLite `engine` fixture a `hosted_application_versions` table.

**Architecture:** Test-only. The manager single-app projection now runs `_live_downloadable` (`src/codemie/service/hosted_applications/downloads.py:102`), which joins Version and Attempt. The fixture copies `Attempt.__table__` without its PostgreSQL CHECK constraints, and `Version.__table__` is copied the same way.

**Tech Stack:** pytest, pytest-asyncio, SQLAlchemy, SQLite (aiosqlite).

**Spec:** none (requirements inline: test-only fix, leave the unrelated uncommitted edits, `doctor.json` and `.hosted-apps-storage/` alone).

Commit per task using the repository's existing convention. Stage only the files named in the task.

### Task 1: Add the Version table to the SQLite engine fixture

**Files:**
- Modify: `tests/codemie/service/hosted_applications/test_catalog.py:46-51` (import) and `:167` (table copy loop)

Test-first: yes — `test_catalog.py::test_shared_and_status_describe_the_callers_own_apps` and `test_publication.py::test_activate_on_an_unpublished_app_moves_the_active_and_selected_versions` currently fail with `no such table: hosted_application_versions`, and they are the failing tests that prove the fix.

- [ ] **Step 1: Confirm the failure, then fix it.**
  Run the two tests (Windows needs a stub `fcntl.py` on `PYTHONPATH`; see the technical analysis): `poetry run pytest tests/codemie/service/hosted_applications/test_catalog.py::test_shared_and_status_describe_the_callers_own_apps tests/codemie/service/hosted_applications/test_publication.py::test_activate_on_an_unpublished_app_moves_the_active_and_selected_versions --no-cov -p no:cacheprovider`. Expect `no such table`.
  Then import `HostedApplicationVersions as Version` from `codemie.rest_api.models.hosted_application` alongside `Attempt`, and add `Version.__table__` to the tuple at line 167. The existing `column._copy()` loop already drops the CHECK constraints.
  Re-run the same command. Expect both to pass.

- [ ] **Step 2: Regression check.**
  Run `poetry run pytest tests/codemie/service/hosted_applications/test_catalog.py tests/codemie/service/hosted_applications/test_publication.py tests/codemie/service/hosted_applications/test_access_matrix.py --no-cov -p no:cacheprovider`. Expect no new failures. Failures from the Windows filesystem adapter and `fcntl` are environmental and out of scope.

- [ ] **Step 3: Optional direct test, only if it needs no new harness.**
  If the fixture can already insert an app with an active Version and a stored Attempt in a few lines, add `test_live_downloadable_is_true_for_a_stored_original_and_empty_for_no_active_version` in `test_catalog.py`. It should assert that `_live_downloadable` returns the app id for the stored-original case and an empty set when no app has an `active_version_id`. If it takes more than that, skip it and say so in the commit or handoff.

## Negative constraints

- Do not touch `test_purge.py`, `test_runtime_isolation.py`, `test_share_links_pg.py`, `test_worker.py`, `.ai-run/sdlc-factory/doctor.json` or `.hosted-apps-storage/`. Task 1 changes only `test_catalog.py`.
- Do not change production code. Task 1 is test-only.
