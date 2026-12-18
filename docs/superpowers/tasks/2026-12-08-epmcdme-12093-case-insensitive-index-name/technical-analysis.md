# Technical Research

**Task**: datasource index uniqueness case-insensitive repo_name
**Generated**: 2026-12-08
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-12093 follow-up (backend). Make the datasource name uniqueness check case-insensitive so that creating a datasource named "MyRepo" is rejected with 409 when "myrepo" already exists in the same project.
Why: the UI MR !2436 (codemie-ui, EPMCDME-12093) now preserves the case the user typed for Git/SVN/Git FAQ datasource names (before, the UI lowercased them). A reviewer comment on that MR says: "The backend accepts the name as sent and checks uniqueness with an exact match (`_index_unique_check` -> `IndexInfo.filter_by_project_and_repo`, `repo_name == ...`). The repository row id and the Elasticsearch index are built from the lowercased name (`GitRepo.identifier_from_fields` / `SVNRepo.identifier_from_fields` -> `sanitize_es_index_name`, which calls `.lower()`). `proj` + `MyRepo` and `proj` + `myrepo` both resolve to `proj-myrepo-code`. A user who creates `MyRepo` in a project that already has `myrepo` gets a new datasource that fails on `repo.save()` (duplicate primary key in `repositories`) and stays in the error state. If the user then deletes that failed datasource, `IndexInfo.delete()` looks up `GitRepo` and the Elasticsearch index by the lowercased identifier, so it deletes the repository row and the embeddings of the existing `myrepo` datasource. The same applies to Git FAQ (`KnowledgeBase(name=f"{project}-{name}").get_identifier()` is lowercased too). Recommendation: make the backend uniqueness check case-insensitive, as `application_repository.py:193` already does for project names (`func.lower(Application.name) == name.lower()`), and add a test that `MyRepo` is rejected with 409 when `myrepo` exists in the same project."
Already verified by the caller on origin/main: `_index_unique_check` is at src/codemie/rest_api/routers/index/_common.py:92 (exact match, 409 INDEX_EXISTS_MESSAGE); `IndexInfo.filter_by_project_and_repo` at src/codemie/rest_api/models/index.py:1458 (exact `repo_name ==`; there is a second `filter_by_project_and_repo` at ~:1626 — find out which class); identifiers at src/codemie/core/models.py:288/337 (`sanitize_es_index_name`, :552, lowercases); `IndexInfo.delete()` at index.py:~1556.
Decision from the user for this run: the fix is the backend only, and the sdlc-light flow is used. Scope question answered in this document: callers and paths (1), collision vs uuid-keyed types (2), existing data and migration (3), 409 wording (4), existing tests (5), quality gates (6).

(Paths below are relative to `/Users/Yaraslau_Byshyk/Development/codemie-dev/codemie` unless noted. Note: the working tree has one unrelated modified file, `.ai-run/sdlc-factory/doctor.json`.)

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: reject a datasource whose name already exists in a project.**

- `_index_unique_check(project_name, repo_name)` — `src/codemie/rest_api/routers/index/_common.py:93`. Calls `IndexInfo.filter_by_project_and_repo`; any hit raises `ExtendedHTTPException` 409, message `INDEX_EXISTS_MESSAGE`, details `An index with the name '{repo_name}' already exists in the project '{project_name}'.`, help `INDEX_EXISTS_HELP`. It echoes the requested name, not the stored one.
- `IndexInfo.filter_by_project_and_repo(project_name, repo_name)` — `src/codemie/rest_api/models/index.py:1458`. Classmethod on the `IndexInfo` table model. `where project_name == X and repo_name == Y`, ordered by `date desc`, all types.
- `FilteredIndexInfo.filter_by_project_and_repo` — `index.py:1626`. Same exact match plus `cls.get_filter()`. Subclasses: `CodeIndexInfo` (:1668; types `code`/`summary`/`chunk`), `KnowledgeBaseIndexInfo` (:1679; `knowledge_base_*`, `llm_routing*`, `platform_*`), `ProviderIndexInfo` (:1690; `provider*`).
- Duplicate inline 409 copies (same exact lookup, same wording):
  - `_validate_project_change` — `_common.py:207`. Used on move to another project (`new_project_name`).
  - `FileDatasourceService.validate_project_change` — `src/codemie/service/datasource/file_datasource_service.py:169`. It has its own `_INDEX_EXISTS_MESSAGE`.
- Create-time callers of `_index_unique_check` (all take `request.name` unchanged):
  - Code and SVN: `code_repositories.py:135` (git), `:188` (svn).
  - Git FAQ: `kb_git_faq.py:57`.
  - Atlassian: `kb_atlassian.py:69`, `:118`, `:162` (confluence, jira, xray).
  - Azure DevOps: `kb_azure_devops.py:59`, `:178` (wiki, work item).
  - Others: `kb_xwiki.py:55`, `kb_sharepoint.py:92`, `kb_google.py:59`, `kb_files.py:70`, `providers.py:62` (provider; name read from a raw dict).
  - Everything is under `src/codemie/rest_api/routers/index/`. No separate API v1 route set found; the same routers serve the UI and API.
- Creation paths with NO uniqueness check: the platform/assistant datasource processor (`src/codemie/datasource/platform/base_platform_processor.py:179`) is get-or-create. It reuses the first `filter_by_project_and_repo` hit. Provider import (`service/provider/datasource/provider_datasource_import_service.py:134-148`) dedups by provider `datasource_id`, not by name. Bedrock KB sync (`service/aws_bedrock/bedrock_knowledge_base_service.py:568`) builds `repo_name = f"{setting.id}-{kb name}"` and dedups by bedrock KB id. Scheduler: no name-based creation found.

**Purpose B: look a datasource up by name (not uniqueness).** These use the same two `filter_by_project_and_repo` methods and then take `[0]`. They are consumers of any change to those methods:
- `code_repositories.py:249`, `:281`, `:341`
- `svn_index_service.py:80`
- `code_datasource_processor.py:219`
- `code_toolkit.py:196`
- `file_datasource_service.py:80` (`find_or_raise`)
- `toolkit_service.py:2053`, `:2126`
- `toolkit_settings_service.py:320`
- `hedging_tool_service.py:153`
- `tool_execution_service.py:416`
- `kb_sharepoint.py:482`, `kb_xwiki.py:104`, `kb_google.py:140,179`, `kb_atlassian.py:210,291,395`, `kb_azure_devops.py:98,216`, `kb_git_faq.py:152,224`
- Also `IndexInfo.find_by_name_and_type` (`index.py:~1480`, exact `repo_name == name`) and `_repository_support.py:154,203` (Python-side `repo.name == repo_name` on `GitRepo`/`SVNRepo`).

**Purpose C: what collides (derived from the lowercased name).**
- `GitRepo.identifier_from_fields` — `src/codemie/core/models.py:~288`: `sanitize_es_index_name(f"{app_id}-{name}-{index_type}")`. The result is the `repositories` primary id (`GitRepo.save` sets `id = get_identifier()`).
- `SVNRepo.identifier_from_fields` — `models.py:~337`: `...-svn-...`. The result is the `svn_repositories` primary id.
- `sanitize_es_index_name` — `models.py:~552`. It lowercases and also maps `" \"\\/,|>?*<:#"` to `_`.
- `IndexInfo.get_index_identifier` — `index.py:1505`. KB, llm_routing and platform types use `KnowledgeBase(name=f"{project}-{repo}").get_identifier()` (lowercased). If `uses_legacy_es_naming` is true, the name is `repo_name` only, with no project prefix. Code types use `sanitize_es_index_name(project-repo-type)`.
- `IndexInfo.delete()` — `index.py:~1556`. For code indexes it deletes `GitRepo.find_by_id(<lowercased id>)`. For Git FAQ it calls `cleanup_local_repo(project, repo_name)`. It deletes the ES index by the lowercased identifier, then scheduler/webhook integrations, then the row.
- The `IndexInfo` primary key is a uuid (`index.py:835`, `uuid4()`), so two `IndexInfo` rows with case-variant names do not collide in the DB. The `ix_index_info_repo_name` index is gin `gin_trgm_ops` (non-unique). There is no unique constraint on `(project_name, repo_name)`.

**Reference for the recommended style:** `ApplicationRepository.get_by_name_case_insensitive` — `src/codemie/repository/application_repository.py:192` (`func.lower(Application.name) == name.lower()`). `func` is already imported in `index.py` (`from sqlalchemy import ColumnElement, case, func, type_coerce`, line 41).

**Other touched code:** none beyond the above.

### Decisions Already in the Code
- The system treats names as case-insensitive in storage derivation (ES index and `repositories` / `svn_repositories` ids lowercase the name) but case-sensitive in the DB uniqueness lookup. There is no recorded reason for the mismatch ("none found").
- A uniqueness check is done only by application code (`_index_unique_check`), never by a DB constraint. Race conditions are not covered.
- The 409 wording is duplicated in three places (`_common.py:93`, `_common.py:207`, `file_datasource_service.py:169`) and is asserted by the harness (see Section 4).
- Convention: ticket-first commits (`EPMCDME-12093: ...`), ruff line length 120, Apache license header on every Python file.

### Task Statements Checked Against the Code
- "`_index_unique_check` -> `filter_by_project_and_repo`, exact match": holds. `_common.py:94`, `index.py:1458`. The call passes `IndexInfo`, so the first (`IndexInfo`) method is the one used. The second (`index.py:1626`) is on `FilteredIndexInfo`, used by `CodeIndexInfo` / `KnowledgeBaseIndexInfo` / `ProviderIndexInfo`.
- "Row id and ES index built from the lowercased name": holds for Git, SVN (`models.py` identifiers) and KB types (`index.py:1512-1521`).
- "A duplicate fails on `repo.save()` (duplicate primary key)": holds in principle (`save` sets `id` from `get_identifier()`); not run.
- "Git FAQ uses `KnowledgeBase(name=f"{project}-{name}").get_identifier()`": holds (`index.py:1517`); except for `uses_legacy_es_naming` rows, which use `repo_name` only.
- "Delete removes the existing datasource's repository row and embeddings": holds for code types (`delete()` uses the lowercased id for `GitRepo.find_by_id` and the ES index). Not run.
- "Making the lookup case-insensitive in `filter_by_project_and_repo` fixes it": keeps the shared name-lookup mechanism in place. Both methods are used by about 30 name-based lookups (Purpose B). A change to them also changes those lookups, not only creation.

### Consumers of Changed Contracts
If `filter_by_project_and_repo` (either class) changes its matching rule, every Purpose B caller above changes behaviour: a name that differs only by case now resolves to a row. With one match nothing visible changes. With two case-variant rows, `[0]` (newest by `date desc`) wins, so a request for the older name acts on the newer row (update, delete, reindex, assistant context). Test mocks patch `IndexInfo.filter_by_project_and_repo` by dotted path (see Section 4), so renaming or adding a method makes these patches stale.

### Architecture and Layers Affected
- Router layer: `src/codemie/rest_api/routers/index/_common.py` (shared check) and the 12 datasource routers that call it.
- Model/repository layer: `IndexInfo` and `FilteredIndexInfo` classmethods in `src/codemie/rest_api/models/index.py` (SQLModel `select`, `and_`).
- Service layer: `FileDatasourceService.validate_project_change`.

### Integration Points
- PostgreSQL `index_info` (btree on `project_name`, gin trgm on `repo_name`). Elasticsearch index and `repositories` / `svn_repositories` tables are the collision targets.
- Harness `codemie-test-harness` (separate repo) calls the 409 over HTTP.

### Patterns and Conventions
- Classmethod query helpers on the SQLModel table classes with `Session(cls.get_engine())`.
- Case-insensitive lookup precedent: `func.lower(col) == value.lower()` in `application_repository.py:192`.
- Name-based tests mock the lookup via `patch('<module>.IndexInfo.filter_by_project_and_repo')`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/`: `project.md`, `quality-gates.md`, `standards/code-quality.md`, `standards/git-workflow.md`, `testing/testing-patterns.md`, `testing/testing-api-patterns.md`, `testing/testing-service-patterns.md`, `testing/local-verification.md`. `docs/superpowers/tasks/` holds earlier run folders as format examples.

### Architectural Decisions
None found about datasource name case or uniqueness. `uses_legacy_es_naming` comment (`index.py:387`) records the EPMCDME-10809 naming change.

### Derived Conventions
Ticket-prefixed commits; draft MR; `make test-harness` output pasted in the MR description (`quality-gates.md`).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/rest_api/routers/test_index_git_validation.py` — create and reindex of Git datasource. Patches `codemie.rest_api.routers.index._common.IndexInfo.filter_by_project_and_repo` (lines 34, 91, 147, 199) and `...code_repositories.IndexInfo.filter_by_project_and_repo` (254+). Direct calls of the router function with `Mock` request/user. This is the nearest template for a "MyRepo rejected when myrepo exists (409)" test, and no existing case there asserts the 409.
- `tests/codemie/rest_api/routers/test_index_git_faq.py` — patches `kb_git_faq._index_unique_check` (lines 77, 112) and `KnowledgeBaseIndexInfo.filter_by_project_and_repo`.
- `tests/codemie/service/datasource/test_file_datasource_service.py:197-215` — `validate_project_change` 409 and success cases (patching `file_datasource_service.IndexInfo.filter_by_project_and_repo`).
- `tests/codemie/rest_api/models/test_index_info.py:456-469` — tests for identifier lowercasing (`test_code_index_lowercased`).
- Name-lookup mocks (stale if a method is renamed): `tests/codemie/service/tools/test_toolkit_service.py:1249,1263,1314,1326`, `test_toolkit_service_context_override.py:299-316,502`, `test_tool_execution_multikind_baseline.py:71`, `test_toolkit_settings_service.py:174`, `test_hedging_tool_service.py:598`, `tests/codemie/rest_api/test_xwiki_index_endpoints.py:111`, `tests/codemie/datasource/code/test_background_processing.py`, `.../svn/test_svn_index_service.py:95`, `.../platform_tests/test_assistant_datasource_processor.py:38-91`.
- No direct unit test of `_index_unique_check` or of the SQL in `filter_by_project_and_repo` found. No SQL-level test of either method found.
- Harness (read-only, in `/Users/Yaraslau_Byshyk/Development/codemie-dev/codemie-test-harness/codemie_test_harness/tests/`): `assistant/datasource/test_code_datasource.py:~196-210` `test_create_code_datasource_with_existing_name` asserts 409 and the exact text `An index with the name '<name>' already exists in the project '<PROJECT_NAME>'.` Files containing 409: `assistant/datasource/test_{jira,azure_devops_work_items,confluence,azure_devops_wiki,google}_datasource.py`, `assistant/test_assistant_sharing.py`, `assistant/tools/mcp/test_mcp_config_linked_usage.py`, `assistant/tool_permissions/conftest.py`, `conftest.py`.

### Testing Framework and Patterns
pytest (`make test` = `poetry run pytest tests/`), `unittest.mock` (`patch`, `Mock`, `MagicMock`), `pytest.raises(ExtendedHTTPException)` with `exc_info.value.code`. PostgreSQL-only SQL tests are named `*_pg.py` (for example `tests/codemie/repository/test_decision_expiry_pg.py`, `tests/codemie/service/permission/test_named_grant_service_pg.py`) and skip unless `HOSTED_TEST_DATABASE_URL` is set.

### Coverage Gaps
- No test asserts the case-variant behaviour at any level.
- The SQL predicate itself is untested (mocks replace it). A real predicate check needs a `*_pg.py` test or an SQL compile assertion; `quality-gates.md` says a skipped PG test is unverified, not passed.

---

## 5. Configuration and Environment

### Environment Variables
None related. The harness uses `PROJECT_NAME`.

### Configuration Files
Alembic lives at `src/external/alembic` (`alembic.ini`, `env.py`, `versions/`, README.MD), not under `src/codemie/migrations` (that holds only `__init__.py`). `pyproject.toml` ruff `line-length = 120`. `Makefile` targets: `test`, `test-pg`, `ruff`, `lint-imports`, `license-check`, `gitleaks`, `verify`, `test-harness`, `coverage`, `sonar-local`.

### Feature Flags and Deployment Concerns
None found. Existing indexes on `index_info`: `project_name` btree, `repo_name` gin trgm (`index.py:416-445`). A `lower(repo_name)` predicate is not served by either.

---

## 6. Risk Indicators

- The existing `filter_by_project_and_repo` mechanism is shared by about 30 name-based lookups (Section 2, Purpose B). Changing its match rule (decision to keep and alter the shared method) also changes update/delete/reindex/assistant-context resolution, not only creation. See "Consumers of Changed Contracts".
- Speculative: the three duplicated inline 409 blocks (`_common.py:93`, `:207`, `file_datasource_service.py:169`) are separate code paths. A fix in the shared lookup covers all three, but a fix only in `_index_unique_check` leaves the two project-move checks exact.
- Speculative: existing data may already contain case-variant duplicates. For code/SVN types, the `repositories` primary id prevents the second one from persisting (the row fails, per the reviewer). For KB types, `IndexInfo` has a uuid key and no unique constraint, so two rows differing only by case can exist today, sharing one lowercased ES index. Not verified against any database. Editing or reindexing an existing row does not call the uniqueness check, so edits are not blocked. Project moves and name-based lookups are the affected paths.
- `sanitize_es_index_name` also maps spaces and `/ , | > ? * < : #` etc. to `_`. Names such as `My Repo` and `my_repo` collide in the same way but are not covered by a case-only check.
- Legacy KB rows (`uses_legacy_es_naming`) have an ES index named from `repo_name` only, so collisions there span projects. A per-project case-insensitive check does not address that.
- `project_name` is lowercased in the identifier too, but project names are handled by Application lookups. Whether to also lowercase `project_name` in the predicate is a design choice; it would bypass the `project_name` btree index. Only `repo_name` has the case-mismatch the task describes.
- Test mocks patch `IndexInfo.filter_by_project_and_repo` by dotted path in about 20 files; a new or renamed method makes those patches stale or silently inactive.
- No unique constraint at the DB level means a race between two simultaneous creates is not closed by an application-level check.
- Harness asserts exact 409 text with the requested name; wording changes would break `test_code_datasource.py` and sibling harness tests.

---

## 7. Summary for Complexity Assessment

The change touches the model layer (`IndexInfo` / `FilteredIndexInfo` query classmethods in `src/codemie/rest_api/models/index.py`), the shared router check (`_common.py`), and one service (`file_datasource_service.py`). The 12 datasource routers and the platform, provider and bedrock paths need no code edit if the lookup is fixed centrally; they all call `_index_unique_check`, or create no named duplicate. The collision on `repositories` / `svn_repositories` ids applies to Git and SVN. The shared ES index name (lowercased `project-repo`) applies to Git, SVN and all knowledge-base types. `IndexInfo` rows are uuid-keyed, so for those the check only prevents co-existing rows. The file surface is small (about 3 source files, plus tests). No migration or config is required for the check itself; no unique constraint exists today.

There is no technical novelty: `func.lower(col) == value.lower()` already exists in `application_repository.py:192`. The main uncertainty is blast radius: the same lookup methods serve about 30 name-resolution paths, and existing case-variant rows (if any) change which row `[0]` returns. Tests for the lookup are all mock-based, so the SQL predicate has no coverage today; the nearest templates are `test_index_git_validation.py` (router level) and `test_file_datasource_service.py:197` (service level). A real predicate test would need a `*_pg.py` file.

Gates for the plan (from `.ai-run/guides/quality-gates.md`): `make ruff` (includes `lint-imports`), `make license-check`, `make test` (pytest over `tests/`), `make test-pg` only if a `*_pg.py` test is added (needs `HOSTED_TEST_DATABASE_URL`), `make gitleaks` (Docker), `make verify`, and `make test-harness` output pasted into the MR description under `## Test harness`. Commits use the `EPMCDME-12093: ` prefix; MRs start as draft.

---

## 8. External References

None named by the task.

(The task points at the UI MR !2436 and a reviewer comment; the comment is quoted in Section 1. The MR itself was not fetched. The harness path `/Users/Yaraslau_Byshyk/Development/codemie-dev/codemie-test-harness` was named only for read-only listing; its findings are in Section 4. The harness test is under `codemie_test_harness/tests/...`, not `tests/...` as given in the task.)
