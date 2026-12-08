# Technical Research

**Task**: s3 file-repository files-router mermaid-cache sandbox-links (EPMCDME-16172: 17503, 17505, 17504)
**Generated**: 2026-11-25
**Research path**: filesystem

---

## 1. Original Context

Ticket: EPMCDME-16172 (parent), one run, one branch, one MR. Subtasks in order: EPMCDME-17503, EPMCDME-17505, EPMCDME-17504. Branch EPMCDME-16172_s3-missing-file-404 (from origin/main f26da53daa).

Context: A customer on 2.50.0 (S3) got HTTP 500 on file links. Already fixed on main (no work): the str(e) leak in the 500 body (72803b33aa); the altered-owner link (download_rules.can_download returns 404 without reaching S3); EPMCDME-14735 merged (862fd34ebd), sandbox_links.py and agent.py line numbers in 17504 are stale.
Still broken on main:
1. A missing S3 object returns 500 instead of 404. AWSFileRepository.read_file (src/codemie/repository/aws_file_repository.py:48-59) logs every ClientError at ERROR (line 58) and re-raises. In src/codemie/rest_api/routers/files.py, read_file (route ~238, function ~246) turns only FileNotFoundError into 404 (~292); anything else becomes generic 500 (~299). Happens for any S3 error incl. plain NoSuchKey.
2. Probes that treat a read error as a miss log at ERROR in the repository: Mermaid cache probe (create_mermaid_diagram ~392, suppress(Exception) ~406) and markdown_cache_service.get_or_convert (reads <file>-md-cache.md for every uploaded file).
3. No warning when the model alters a file link.

Task 1 (EPMCDME-17503): missing S3 key (with s3:ListBucket) returns 404 "File not found"; existing files unchanged. Other storage failures (AccessDenied, throttling, server error) stay non-404 server error with actionable ERROR log; AccessDenied never read as "missing". 5xx body never contains bucket name, role ARN or raw error text (regression test). Confirmed missing object logged at WARNING from the files endpoint read, with decoded owner and file name, no bucket name or raw storage error text. Unchanged: 400 malformed token, 404 for denied and missing (same body), filesystem backend. Tests: NoSuchKey, S3 404, AccessDenied as real failure, other codes, router for missing file and storage error on S3 path.
Task 2 (EPMCDME-17505): new diagram POST /v1/files/diagram/mermaid returns 200 and its own cache-miss read is not logged at ERROR or WARNING; probe keeps ignoring every error. Should follow from task 1 if repository stops logging a confirmed miss at ERROR and router does the WARNING (also quiets markdown-cache probe and other readers). Add test for Mermaid case, and markdown-cache if cheap. No confirm-before-publish or client retry.
Task 3 (EPMCDME-17504): if a link in the final answer was not produced by any tool in this conversation but its decoded file name and type equal those of a tool-produced link, deliver answer text unchanged and show a visible warning. No warning when all links are identical to tool links or match none. Warn only, no rewrite. Relevant: SANDBOX_FILE_RE in src/codemie/service/file_service/sandbox_links.py:31, import at agent.py:33 and use at agent.py:155, Code Executor prompt src/codemie_tools/data_management/code_executor/tools_vars.py:72-73. Warning presentation (text appended to answer vs separate stream message) and whether codemie-ui needs a change are OPEN questions for the user; defer task 3 if unsettled.

Decisions made: backend role has s3:ListBucket (deployment precondition); changed link gets warning only; GCP and Azure repositories out of scope.
Open design questions: (1) Where does missing-object mapping live — repository raising FileNotFoundError for NoSuchKey/404/NotFound (hosted_applications/s3_backend.py:58 already has MISSING_CODES and checks HTTP status) vs router. Check ALL other readers of the file repository for broad-except vs FileNotFoundError expectations: agent_workspace_service, workspace_archive, skill_service and skill_file_storage, workflow_icon_service, assistant_icon_service, markdown_cache_service, file_loader (datasource), toolkit_settings_service, MCP artifact publisher. (2) WARNING logged in router, repository logs confirmed miss at DEBUG/none. (3) Does the server-side ERROR keep the bucket name? Open for ticket owner.
Existing tests: tests/codemie/repository/test_aws_file_repository.py patches boto3.client and has only success-path tests. Token format: base64 of "10~text/plain" + "36~<owner-uuid>" + "<len>~<file name>"; FileObject.to_encoded_url() in codemie_tools.base.file_object.
Please map every caller of the repository read_file (and sibling GCP/Azure repos' interface contract, which must stay consistent), and the test files that cover them.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: a missing stored file is reported as "not found", not a server error**
- `src/codemie/repository/aws_file_repository.py:48-60` `AWSFileRepository.read_file`: `get_object`; catches `(BotoCoreError, ClientError)`, `logger.error(... bucket {self.root_bucket}: {e})` at :58 (bucket name and raw error in the log), re-raises unchanged. No code inspection. Siblings `write_file`/`delete_file`/`create_directory` use the same log-and-reraise shape (:44, :69, :79).
- `src/codemie/rest_api/routers/files.py:246-301` `read_file` route: 400 on `ValueError` from `FileObject.from_encoded_url` (:251-259); authorization runs before storage in its own try (:265-271, fails closed to the shared 404 via `_raise_file_not_found`); storage try (:273-301): `FileNotFoundError` -> `_raise_file_not_found()` (:292); any other `Exception` -> `logger.exception(... file_name={file_name!r}, user_id=...)` (:295, logs the raw encoded token, not decoded owner/name) and a generic 500 body (:296-301, static text; no bucket/raw error in the body).
- `src/codemie/repository/file_system_repository.py:75-` `read_file`: filesystem backend; what it raises on a missing file is the existing `FileNotFoundError` convention the router relies on (router test sets `read_file.side_effect = FileNotFoundError`, `tests/codemie/rest_api/routers/test_files.py:160`).
- `src/codemie/repository/gcp_file_repository.py:51` and `azure_file_repository.py:64`: `read_file` has no try/except and no mapping; raw SDK exceptions propagate (GCP `NotFound`, Azure `ResourceNotFoundError`). Both signatures add `path: str = None` that base lacks. Out of scope per task.
- `src/codemie/repository/base_file_repository.py:57-68`: abstract `read_file(file_name, owner, mime_type=None) -> FileObject`; docstring states no failure contract (no "raises FileNotFoundError").
- Existing S3 missing-key classification: `src/codemie/repository/hosted_applications/s3_backend.py:58` `MISSING_CODES = frozenset({"NoSuchKey", "404", "NotFound"})`; used at :214, :259, :271 as `code in MISSING_CODES or status == 404` (code from `ClientError.response["Error"]["Code"]`, status from `ResponseMetadata.HTTPStatusCode`). A separate repository class (hosted apps), not shared with `AWSFileRepository`.
- Shared 404 body: `_raise_file_not_found` in files.py (used by denial and missing; test `test_read_file_404_parity_denial_equals_genuine_missing`, test_files.py:2118).

**Purpose B: a cache probe that expects a miss does not log an error**
- `files.py:392-414` `create_mermaid_diagram`: `contextlib.suppress(Exception)` around `fs_repo.read_file(filename, owner=user.id)` (:406-407); on miss generates diagram and `write_file`. Every first-time diagram on S3 hits the ERROR at aws_file_repository.py:58.
- `src/codemie/service/file_service/markdown_cache_service.py:55-70` `get_or_convert`: reads `<name>-md-cache.md` via `repo.read_file`; `except Exception` -> `logger.debug(... treating as miss)`. Also swallows everything. `MarkdownCacheService().invalidate(...)` is called on upload (files.py:324, :370).
- Both probes catch every exception; neither distinguishes miss from real failure.

**Purpose C: warn when a link in the answer differs from tool-produced links**
- `src/codemie/service/file_service/sandbox_links.py:31` `SANDBOX_FILE_RE = re.compile(r"sandbox:/v1/files/[^\s)\]>\"'`]+")`; :37 helper returning token tails (prefix stripped).
- `src/codemie/agents/tools/agent.py:33` import, :155 `_extract_sandbox_urls` (recurses str / BaseModel / dict / lists) used by `_extract_generated_file_urls` (:~143-146, `dict.fromkeys` dedupe) and a "register generated files in workspace" path (:~137-145, `except Exception` -> warning). Today it extracts links from the response only for workspace registration; nothing compares them with tool output or warns.
- `src/codemie_tools/data_management/code_executor/tools_vars.py:72-73` prompt: "Returns: File 'name', URL `sandbox:/v1/files/[base64]` ... preserve sandbox:/ protocol". Tool-side export: `code_executor_tool.py` `_store_exported_bytes` (:~930) returns the sandbox URLs.
- Decode: `FileObject.from_encoded_url` / `to_encoded_url` in `codemie_tools.base.file_object` (token format given in task). Existing link rules: `src/codemie/service/file_service/download_rules.py` (`can_download`), `blob_ref_rules.py`.
- Presentation of a warning: nothing found yet for either option (text append vs separate stream message); not researched in codemie-ui (task marks it open).

**Other touched code**: none beyond the above.

### Decisions Already in the Code
- Router convention: a missing file is `FileNotFoundError` (files.py:292; test_files.py:160, :373 mocks). Mermaid/markdown probes and `agent_workspace_service.py:803` (`except FileNotFoundError`) are written to the same contract; AWS does not honour it today.
- Router puts authorization outside the storage try, because `ExtendedHTTPException` subclasses `Exception` and the bare except would turn 404 into 500 (comment files.py:261-264). Any new except clause inside the try must keep that in mind.
- Denied and missing share one 404 body (files.py `_raise_file_not_found`; test_files.py:2118) - recorded as a parity test.
- Convention for S3 missing codes lives in `hosted_applications/s3_backend.py:58`, using code OR HTTP status 404; no shared helper exists. Reason: none found.
- Repository-level logging convention: every backend write/read failure logged at ERROR with bucket and raw exception then re-raised (aws_file_repository.py:44,58,69,79). Bucket name appears in these server-side logs; whether to keep it is an open question (3).
- Readers have no common failure contract: several catch broad `Exception` (see Consumers), one catches `FileNotFoundError` only, several catch nothing.
- Deployment precondition (task): `s3:ListBucket` on the role, without which S3 returns 403 AccessDenied for a missing key instead of 404 NoSuchKey.

### Task Statements Checked Against the Code
- "AWSFileRepository.read_file logs every ClientError at ERROR (line 58) and re-raises": holds (aws_file_repository.py:57-59).
- "router turns only FileNotFoundError into 404 (~292); anything else generic 500 (~299)": holds (files.py:292-301).
- "str(e) leak in 500 body fixed": holds - body is static text (files.py:296-301). The `ExtendedHTTPException` details are literal.
- "altered-owner link returns 404 without reaching S3 (download_rules.can_download)": holds structurally - authorization precedes `load_content` (files.py:265-274). Not traced into `can_download` internals.
- "Mermaid probe ~392/~406 uses suppress(Exception)": holds (files.py:392,406).
- "markdown_cache_service.get_or_convert reads <file>-md-cache.md for every uploaded file": holds for every `get_or_convert` call (markdown_cache_service.py:61); callers of `get_or_convert` not enumerated.
- "hosted_applications/s3_backend.py:58 already has MISSING_CODES and checks HTTP status": holds (:58, :214, :259, :271).
- "sandbox_links.py:31 / agent.py:33, :155 line numbers": SANDBOX_FILE_RE at sandbox_links.py:31, import agent.py:33, use agent.py:155 all hold; the task text calls these stale elsewhere, but they currently match.
- "tests/.../test_aws_file_repository.py has only success-path tests": holds (test_write_file, test_read_file, test_create_directory, test_write_csv_file, test_write_pdf_file). Fixture `aws_repo` patches `boto3.client`, bucket "test_bucket".
- "Mermaid is a new endpoint": the route exists today (files.py:387); "new" means the ticket's reproducer. Existing mermaid tests mock `read_file.side_effect = FileNotFoundError`, so none exercise an S3 `ClientError`.
- "s3:ListBucket role / AccessDenied vs NoSuchKey semantic": unverified (AWS behaviour outside this repo; AWS S3 docs/a recorded botocore error sample would settle it).
- "Keeps a mechanism in place": the "repository stops logging a confirmed miss at ERROR, router does the WARNING" decision keeps `suppress(Exception)` (files.py:406) and the markdown `except Exception` (markdown_cache_service.py:63-66) in place; consumers listed below.

### Consumers of Changed Contracts
Contract: what `FileRepository.read_file` raises for a missing blob (and what it logs). Every caller of `read_file` (found by name across `src/`):

| Caller (file:line) | Handling today | Expects |
|---|---|---|
| `files.py:274` via `FileService.load_content` (file_service.py:38-43) | `FileNotFoundError` -> 404; else 500 | FileNotFoundError |
| `files.py:407` Mermaid probe | `suppress(Exception)` | anything |
| `markdown_cache_service.py:61` | `except Exception` -> DEBUG | anything |
| `file_service.py:34` `get_file_object` (used by `core/utils.py:517`, `export_utils.py:185`, `image_service.py:80`, `get_image_base64` -> `search_kb.py:217`) | no catch in FileService; `core/utils.py:518-523` catches `ValueError` (error log) then `Exception` (warning, falls back to content-less FileObject); `image_service.py:80` and `export_utils.py:185` show no catch in the lines read | mixed |
| `agent_workspace_service.py:296` `_assert_blob_readable` | `except Exception` -> `ValidationException("File ... not found")` (comment lists FileNotFoundError, KeyError, ClientError, Azure ResourceNotFoundError) | anything |
| `agent_workspace_service.py:420` `get_file_content` | no catch | propagates |
| `agent_workspace_service.py:497` `download_file` | no catch | propagates |
| `agent_workspace_service.py:582` `_grep_file` | `except Exception` -> warning, skip | anything |
| `agent_workspace_service.py:626` `_collect_input_file` | `except Exception` -> warning, adds user warning | anything |
| `agent_workspace_service.py:803` register file ref | `except FileNotFoundError` -> `repository_file = None` (**only** FileNotFoundError; S3 miss currently propagates a `ClientError`) | FileNotFoundError |
| `workspace_archive.py:181` | `except Exception` -> warning, entry skipped | anything |
| `generated_files_reader.py:85` | no catch (ToolException only for size) | propagates |
| `skill_file_storage.py:46-47` -> `skill_service.py:467` `_read_stored_companion_file` | no catch at either | propagates |
| `workflow_icon_service.py:119` | `except Exception` -> DEBUG, returns False | anything |
| `assistant_icon_service.py:103` | `except Exception` -> warning + `_reject` | anything |
| `datasource/loader/file_loader.py:115, :121` | no catch around `read_file` (the later try at :122+ covers extraction) | propagates |
| `codemie_tools/.../code_executor_tool.py:922`, `file_upload_service.py:102` | `file_upload_service` wraps in `except Exception` -> ToolException with `str(e)`; code_executor_tool.py:922 path not seen to catch | anything / propagates |

Not callers of repository `read_file`: `toolkit_settings_service.py:239-246` and `mcp/toolkit.py:496` only construct `ArtifactPublisherService(file_repository)`; its `_read_file` (artifact_publisher.py:113) reads local `Path`, not the repository. `kb_files.py`, `file_datasource_service.py`, `file_extraction_utils.py`, `workflow_service.py` reference `FileRepositoryFactory` (no `read_file` calls found).

Sibling interface contract: GCP and Azure `read_file` take an extra `path` argument and raise SDK-native exceptions; `FileSystemRepository` (not a `FileRepository` subclass check done) raises per its own implementation. Base docstring has no raises clause. Tests: `tests/codemie/repository/test_gcp_file_repository.py`, `test_azure_file_repository.py`, `test_file_system_repository.py`.

Consumer effect (facts): if AWS raised `FileNotFoundError` for a miss, callers with `except Exception` are unaffected in outcome; `agent_workspace_service.py:803` would start taking its `None` branch; callers with no catch (`get_file_content`, `download_file`, `generated_files_reader`, `skill_service`, `file_loader`) would see `FileNotFoundError` instead of `ClientError`. Callers' tests that mock `ClientError`: not found.

### Architecture and Layers Affected
- Repository (`src/codemie/repository/aws_file_repository.py`, base contract), REST router (`rest_api/routers/files.py`), service (`file_service/*`, `markdown_cache_service.py`), agent runtime (`agents/tools/agent.py`) for task 3, tool prompt (`codemie_tools/.../tools_vars.py`).

### Integration Points
- boto3 S3 client (`s3_client.get_object`), `botocore.exceptions.ClientError` (`response["Error"]["Code"]`, `ResponseMetadata.HTTPStatusCode`).
- `FileRepositoryFactory.get_current_repository()` (`repository/repository_factory.py`) selects backend.
- Task 3: streaming/answer path in `agents/tools/agent.py`; codemie-ui consumption not inspected.

### Patterns and Conventions
- Log-and-reraise in repositories; static-body `ExtendedHTTPException` in routers; `logger.exception`/f-string logging; repo guides: `.ai-run/guides/development/error-handling.md`, `logging-patterns.md`, `api/endpoint-conventions.md`, `testing/testing-api-patterns.md` (not read in full; AGENTS.md routes there).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists (routed by AGENTS.md: error-handling, logging-patterns, security-patterns, rest-api-patterns, testing-patterns). Not read in depth in this pass; grep of guides for S3 missing-key handling not done.

### Architectural Decisions
No ADR found for file-repository failure contract. Inline comments: files.py:261-264 (auth outside try), agent_workspace_service.py:294-295 and :619, workspace_archive.py:184 ("storage backends raise different not-found errors").

### Derived Conventions
Callers state in comments that backends signal a missing blob differently (FileNotFoundError, KeyError, ClientError, ResourceNotFoundError), i.e. no unified contract exists today.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/repository/test_aws_file_repository.py` - success paths only (write, read, create_directory, csv, pdf).
- `tests/codemie/repository/test_gcp_file_repository.py`, `test_azure_file_repository.py`, `test_file_system_repository.py`.
- `tests/codemie/rest_api/routers/test_files.py` - `test_read_file_not_found` (:158, FileNotFoundError mock), wrong-owner 404 (:1694), 404 parity (:2118), auth-outside-try (:2157), mermaid tests (:351 new file, :393 existing, :433 syntax error, :475 service unavailable; all mock `read_file.side_effect = FileNotFoundError`). No ClientError / 500 / caplog use found (`caplog` grep returned nothing).
- `tests/codemie/service/file_service/test_file_service.py`, `test_markdown_cache_service.py`, `test_download_rules.py`, `test_sandbox_links.py`, `test_mermaid_service.py`.
- Readers: `tests/codemie/service/test_agent_workspace_service_missing_blobs.py`, `..._run_files.py`, `..._artifacts.py`, `..._download_archive.py`, `..._reserved_paths.py`, `..._conversation_access.py`; `test_generated_files_reader.py`; `test_skill_file_storage.py`, `test_skill_service.py`; `test_workflow_icon_service.py`; `assistant/test_assistant_icon_service.py`, `test_assistant_icon_backfill.py`; `datasource/loader/test_file_loader.py`; `codemie_tools/data_management/code_executor/test_file_upload_service_content.py`, `test_code_executor_tool.py`.
- `tests/codemie/service/hosted_applications/test_storage_contract.py` and `storage_fakes.py` - existing contract-test pattern around missing keys for the hosted-apps S3 backend (reusable pattern, not inspected).
- Task 3 candidates: `tests/codemie/agents/tools/` has no agent.py link-extraction test file listed at top level (`test_abstract_agent.py` only); `test_sandbox_links.py` covers the regex helper.

### Testing Framework and Patterns
pytest; `unittest.mock` (`patch('boto3.client')`, `MagicMock`), pytest-mock `mocker`, async router tests with `authenticated_user` / `auth_headers` fixtures.

### Coverage Gaps
- AWS `read_file` error paths: none (NoSuchKey, 404, AccessDenied, throttling).
- Router: no S3-style `ClientError` test, no 500-body regression test, no log-level assertion.
- Mermaid log-level behaviour and markdown-cache miss logging: untested.
- `agent_workspace_service.py:803` against a non-FileNotFoundError miss; `file_loader`, `skill_service`, `generated_files_reader` missing-blob behaviour not seen tested.
- Task 3 link comparison: no code, no tests.

---

## 5. Configuration and Environment

### Environment Variables
`config.AWS_S3_REGION`, `config.AWS_S3_BUCKET_NAME` (aws_file_repository.py:26); `config.FILES_STORAGE_MAX_UPLOAD_SIZE`, `config.FILES_STORAGE_DIR` (filesystem). Backend selection in `repository_factory.py` (not read).

### Configuration Files
None specific found for this task.

### Feature Flags and Deployment Concerns
No flag found. Deployment precondition from task: role needs `s3:ListBucket`; without it S3 returns 403 for absent keys.

---

## 6. Risk Indicators

- Existing mechanism kept in place: probes' blanket `suppress(Exception)` (files.py:406) and markdown `except Exception` (markdown_cache_service.py:63) - see Consumers; they hide real storage failures as misses.
- `agent_workspace_service.py:803` is the only caller that catches `FileNotFoundError` alone; an S3 miss presently escapes it as `ClientError`. Changing the exception type changes its behaviour.
- Callers with no catch (`get_file_content`, `download_file`, `generated_files_reader.py:85`, `skill_service.py:467`, `file_loader.py:115/121`) receive a different exception type if the repository maps misses; their callers' handling not traced.
- GCP/Azure `read_file` do not raise `FileNotFoundError`, so router 404 behaviour stays backend-inconsistent (out of scope per task); base docstring has no failure contract.
- `AccessDenied` also returns 403 for missing keys without `s3:ListBucket`; classification depends on a deployment precondition (unverified outside repo).
- Logging: files.py:295 logs the raw encoded token, not decoded owner/name; aws_file_repository.py:58 includes bucket and raw error; the ticket requires no bucket/raw text in the new WARNING.
- Router try block swallows `ExtendedHTTPException` as 500 if auth moved inside (comment :261).
- Speculative: the test file for the router lacks `caplog`-style log assertions, so log-level requirements need a new pattern.
- Speculative: task 3 touches the agent response path with no existing tests and an open presentation decision (text vs stream message, UI impact); `codemie-ui` and SDK contract implications unresearched.
- Guides under `.ai-run/guides/` were not read in depth.

---

## 7. Summary for Complexity Assessment

Tasks 1 and 2 are backend-only and centre on `aws_file_repository.py:48-60` and the storage try block in `files.py:273-301`, with the Mermaid probe (files.py:406) and markdown cache probe (markdown_cache_service.py:61) as the quiet-on-miss consumers. The existing contract (router, probes, `agent_workspace_service.py:803`) is `FileNotFoundError` for a miss; AWS currently raises `ClientError`, and GCP/Azure raise SDK-native errors. An S3 missing-code set already exists in `hosted_applications/s3_backend.py:58` but is not shared.

About 17 distinct call sites read the repository; roughly half catch `Exception`, one catches `FileNotFoundError` only, and about six catch nothing. Test coverage of AWS error paths, ClientError on the router, and log levels is absent; the repository test file and router test file are the natural places and have established mock patterns (patched `boto3.client`; `mocker` repo mock). Surface: 2 source files for tasks 1-2 plus tests, possibly a shared helper.

Task 3 touches `agents/tools/agent.py` (link extraction already exists at :155) and a presentation choice that is open and may reach codemie-ui; no tests exist for this path. Novelty: low for 1-2, moderate for 3 because of the open design and untested agent code.

---

## 8. External References

None named by the task. (Mentioned internal commits 72803b33aa, 862fd34ebd were not opened.)
