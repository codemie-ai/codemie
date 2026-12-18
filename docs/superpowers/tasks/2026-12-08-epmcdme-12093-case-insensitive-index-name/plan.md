# Case-insensitive datasource name uniqueness (EPMCDME-12093 backend) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Creating or moving a datasource whose name differs from an existing one in the same project only by letter case is rejected with 409.

**Architecture:** Add one new `IndexInfo` classmethod that matches `repo_name` case-insensitively, and call it only from the three uniqueness paths. The shared `filter_by_project_and_repo` methods are not touched.

**Tech Stack:** Python, SQLModel/SQLAlchemy, FastAPI routers, pytest + `unittest.mock`.

**Spec:** none (requirements came inline; see Acceptance criteria and Assumptions).

## Acceptance criteria

- [ ] `proj` + `MyRepo` is rejected with 409 when `proj` + `myrepo` exists; the same applies in the other direction.
- [ ] The 409 text is unchanged: `An index with the name '<requested name>' already exists in the project '<project>'.` (message and help constants unchanged).
- [ ] The same name in a different project, and a genuinely new name, are still accepted.
- [ ] Moving `MyRepo` into a project that already has `myrepo` is rejected with 409, in both move checks (`_validate_project_change`, `FileDatasourceService.validate_project_change`).
- [ ] Update, delete, reindex and assistant-context lookups behave as before (`filter_by_project_and_repo` is unchanged).

## Assumptions (decided by the caller, not reopened)

1. `IndexInfo.filter_by_project_and_repo` and `FilteredIndexInfo.filter_by_project_and_repo` keep exact matching. About 30 name-based lookups take `[0]` of them; making them case-insensitive could resolve a request to the wrong row when case-variant rows already exist.
2. New lookup: `func.lower(repo_name) == repo_name.lower()`, with `project_name` still compared exactly so the btree index on `project_name` stays usable. Style reference: `src/codemie/repository/application_repository.py:193`.
3. It is used ONLY by `_index_unique_check` and the two inline project-move 409 checks.

## Out of scope (handoff and risks)

- No DB migration, no `lower(repo_name)` index, no unique constraint. Concurrent creates can still race, and `lower(repo_name)` is not served by the existing gin trgm index (the `project_name` btree narrows the scan).
- Collisions that are not case-only (`My Repo` vs `my_repo`; legacy `uses_legacy_es_naming` rows that collide across projects) stay open.
- Case-variant duplicates that may already exist in the data are not cleaned up.
- Edit/update paths do not call the uniqueness check and are unchanged.
- `../codemie-test-harness` is not changed; a harness test for the case-variant 409 is proposed to the user separately.

## Review Focus

- Requested name `MyRepo` vs stored `myrepo` in the same project: 409, and `details` echoes `MyRepo`. (Task 2 test.)
- Same name in another project: not rejected. (Task 2 test.)
- The predicate must not wrap `project_name` in `lower()`. (Task 1 test.)
- No uniqueness path may still call the exact-match method, or a case variant slips through. (Tasks 2 and 3 tests assert it is not called.)

## Global Constraints

- Commit per task using the repository's existing convention: `EPMCDME-12093: <Capitalised sentence>`. No commits to `main`, no push, no MR, do not touch `stash@{0}`.
- NEVER stage `.ai-run/sdlc-factory/doctor.json` (unrelated, written by the pre-flight doctor). Stage files by explicit path, never `git add -A` or `git add .`.
- Apache license header on every new Python file (none expected); ruff line length 120.
- Do not run `make gitleaks`, `make test` and `make ruff` chained. Run each gate on its own and report each result.

## File Structure

- Modify `src/codemie/rest_api/models/index.py` (new classmethod next to `filter_by_project_and_repo`, ~:1458).
- Modify `src/codemie/rest_api/routers/index/_common.py` (`_index_unique_check` :93, `_validate_project_change` :207).
- Modify `src/codemie/service/datasource/file_datasource_service.py` (:169).
- Tests: `tests/codemie/rest_api/models/test_index_info.py`, `tests/codemie/rest_api/routers/test_index_git_validation.py`, `tests/codemie/rest_api/routers/test_contract_baseline.py`, `tests/codemie/service/datasource/test_file_datasource_service.py`.

---

### Task 1: Case-insensitive uniqueness lookup on `IndexInfo`

**Files:**
- Modify: `src/codemie/rest_api/models/index.py` (after `filter_by_project_and_repo`, ~:1458-1468)
- Test: `tests/codemie/rest_api/models/test_index_info.py` (use the existing `_mock_session` helper, ~:680; SQL assertions follow `test_try_expire_fetch_sql_filters_sharepoint_type`, ~:967)

**Interfaces:**
- Produces: `IndexInfo.filter_by_project_and_repo_ignore_case(cls, project_name: str, repo_name: str) -> Sequence["IndexInfo"]`. Same shape as `filter_by_project_and_repo` (session, `select(cls)`, `order_by(cls.date.desc())`, `.all()`). Only the `repo_name` predicate differs.

Test-first: yes — `test_filter_by_project_and_repo_ignore_case_sql` fails with AttributeError because the method does not exist.

- [ ] **Step 1: Write the failing test.** In `test_index_info.py` add a test that calls `IndexInfo.filter_by_project_and_repo_ignore_case("Proj", "MyRepo")` with `_mock_session(mocker)` (set `session.exec.return_value.all.return_value = []`). Take `stmt = session.exec.call_args[0][0]`, `sql = str(stmt.compile(dialect=postgresql.dialect()))`. Assert: `"lower(index_info.repo_name) = lower(" in sql` (or the equivalent bind form the dialect emits), `"index_info.project_name = " in sql`, `"lower(index_info.project_name" not in sql`, `"ORDER BY index_info.date DESC" in sql`, and `stmt.compile().params.values()` contains `"myrepo"` (lowered) and `"Proj"` (exact). Add a second small test that the method returns what `session.exec(...).all()` returns.
- [ ] **Step 2: Run** `poetry run pytest tests/codemie/rest_api/models/test_index_info.py -k ignore_case -v`. Expected: FAIL (AttributeError).
- [ ] **Step 3: Implement** the classmethod with the signature above, using `func.lower(cls.repo_name) == repo_name.lower()` and `cls.project_name == project_name` inside `and_`. `func` is already imported (`index.py:41`). Docstring: states it is for uniqueness checks only and why the shared method stays exact.
- [ ] **Step 4: Run** the same command. Expected: PASS. Then commit this task's two files by path.

---

### Task 2: Switch `_common.py` uniqueness paths and fix stale patches

**Files:**
- Modify: `src/codemie/rest_api/routers/index/_common.py:94` (`_index_unique_check`) and `:207` (`_validate_project_change`): replace the `IndexInfo.filter_by_project_and_repo(...)` call with `IndexInfo.filter_by_project_and_repo_ignore_case(...)`. Message, details and help text stay byte-identical.
- Test: `tests/codemie/rest_api/routers/test_index_git_validation.py` (patches at :34, :91, :147, :199 target `_common.IndexInfo.filter_by_project_and_repo`; the patches at :254+ target `code_repositories` name lookups and stay as they are)
- Test: `tests/codemie/rest_api/routers/test_contract_baseline.py:227` (Azure DevOps work item create; `unique = _patch_index(stack, "IndexInfo.filter_by_project_and_repo")` must point to the new method)

**Interfaces:**
- Consumes: `IndexInfo.filter_by_project_and_repo_ignore_case` from Task 1.

Test-first: yes — the new `TestCaseInsensitiveUniqueness` tests fail because `_index_unique_check` still calls the exact-match method.

- [ ] **Step 1: Write the failing tests.** In `test_index_git_validation.py` add `class TestCaseInsensitiveUniqueness`, driving `create_index_application` like the existing tests there (same Mock request/user setup). Patch `codemie.rest_api.routers.index._common.IndexInfo.filter_by_project_and_repo_ignore_case` with a `side_effect` that filters a list of existing rows by exact `project_name` and `repo_name.lower()`; also patch `_common.IndexInfo.filter_by_project_and_repo` and assert it is never called. Cases:
  - existing `("proj", "myrepo")`, request name `MyRepo` in `proj`: `pytest.raises(ExtendedHTTPException)`, `exc_info.value.code == 409`, `details == "An index with the name 'MyRepo' already exists in the project 'proj'."`.
  - existing `("proj", "myrepo")`, request name `myrepo` in `proj`: 409 (same case).
  - existing `("other", "myrepo")`, request `MyRepo` in `proj`: no exception.
  - Add a direct `_validate_project_change("proj", "old", "MyRepo", user)` case: existing `("proj", "myrepo")` gives 409 (mock `Application.get_by_id` and `user.has_access_to_application`).
- [ ] **Step 2: Run** `poetry run pytest tests/codemie/rest_api/routers/test_index_git_validation.py -k CaseInsensitive -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the two call-site swaps in `_common.py`.
- [ ] **Step 4: Fix stale patches.** Retarget the four `_common` patches in `test_index_git_validation.py` and the one in `test_contract_baseline.py:227` to `filter_by_project_and_repo_ignore_case`. Then run `poetry run pytest tests/codemie/rest_api/routers -q` and retarget any other test that now reaches the real new method on a create or project-move path (a patch of `IndexInfo.filter_by_project_and_repo` used only to make the uniqueness check pass). Leave patches that serve name lookups (reindex, update, delete) untouched. Expected: all pass.
- [ ] **Step 5: Commit** the changed files by explicit path.

---

### Task 3: Switch `FileDatasourceService.validate_project_change`

**Files:**
- Modify: `src/codemie/service/datasource/file_datasource_service.py:169` (same swap; message, details and help stay identical). `find_or_raise` at :80 is a name lookup and stays exact.
- Test: `tests/codemie/service/datasource/test_file_datasource_service.py:197-219` (patches at :202 and :215)

**Interfaces:**
- Consumes: `IndexInfo.filter_by_project_and_repo_ignore_case` from Task 1.

Test-first: yes — `test_raises_409_when_only_case_differs` fails because the service still calls the exact-match method.

- [ ] **Step 1: Write the failing test.** Next to `test_raises_409_when_index_already_exists_in_target_project`, add `test_raises_409_when_only_case_differs`. Patch `file_datasource_service.IndexInfo.filter_by_project_and_repo_ignore_case` with a `side_effect` returning a row only when the `repo_name` matches `"myrepo"` case-insensitively. Call `validate_project_change("new_project", "old_project", "MyRepo", mock_user)` and assert 409. Also patch `filter_by_project_and_repo` and assert it is not called.
- [ ] **Step 2: Run** `poetry run pytest tests/codemie/service/datasource/test_file_datasource_service.py -k case_differs -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the swap at :169, and retarget the two existing patches (:202, :215) to the new method name.
- [ ] **Step 4: Run** `poetry run pytest tests/codemie/service/datasource/test_file_datasource_service.py -v`. Expected: PASS. Commit by explicit path.

---

## Negative-constraint check

- "Do not change `filter_by_project_and_repo` semantics": no task edits either method (Task 1 adds a new one; Tasks 2 and 3 only change callers on uniqueness paths).
- "409 message/details/help text identical": Tasks 2 and 3 swap only the lookup call. Tests assert the exact details string.
- "Do not implement" items (migration, `lower()` index, non-case collisions, update paths, harness repo): no task touches them.
- "Never stage `doctor.json`": stated in Global Constraints; every commit step stages by explicit path.
