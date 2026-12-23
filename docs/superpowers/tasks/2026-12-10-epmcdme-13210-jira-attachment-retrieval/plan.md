# EPMCDME-13210 Jira non-image attachment retrieval Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** `generic_jira_tool` retrieves pptx/docx/xlsx/xlsb/pdf/csv attachments into the conversation workspace; File Analysis and Code Executor read them by path, with no bytes in LLM text.

**Architecture:** Route A of the spec. An opt-in `download_attachment` GET parameter streams the file with the tool's Jira credentials and writes through an injected writer bound by `ToolkitService`. `GeneratedFileSource` gains a path read used by a new stored-file File Analysis tool and by `CodeExecutorTool.stored_file_paths`.

**Tech Stack:** Python, pydantic tools, atlassian-python-api, pytest.

**Spec:** `docs/superpowers/tasks/2026-12-10-epmcdme-13210-jira-attachment-retrieval/spec.md` (analysis: `technical-analysis.md`, same dir)

Commit per task using the repository's existing convention (`EPMCDME-13210: Description`). Whole-suite gates, live scenarios and the MR are run by the calling flow, not here. `codemie_tools` must not import `codemie.*` storage: storage reaches tools only through injected callables bound in `ToolkitService`. Tests sit beside the area (`tests/codemie_tools/...`, `tests/codemie/...`); mock Jira at `jira.request`.

## Global Constraints

- Extensions allowed (lowercased filename extension, MIME neither required nor trusted): `pptx docx xlsx xlsb pdf csv`; `.xls` unsupported.
- `JIRA_ATTACHMENT_MAX_BYTES` default 26214400; `JIRA_ATTACHMENT_MAX_UNCOMPRESSED_BYTES` default 104857600; both in `configs/config.py` beside `JIRA_COPY_*` (:194-195).
- Timeouts: connect 10 s, read 60 s. Stream aborts at cap+1 bytes; byte count must equal declared size.
- Stored path `attachments/<digits id>/<name>`; result JSON `{"name","workspace_path","size"}` only.
- Redirects: never auto-followed; at most one hop, only to a same-origin `Location`; foreign host = transfer failure; same-host login/sso redirect = authentication failure.
- Authentication failed = 401, same-host login redirect, HTML body for a non-HTML format. 403 = access denied. Nothing stored on any failure.
- Image flow, copy flow, SharePoint output and tests stay unchanged (NG2, NG7).

## Review Focus

- Filename with `..`, NUL, or path separator in the attachment name: refused before any download (Task 1, 5).
- Attachment id not digits, or two attachments with one filename: error, not a guess (Task 5).
- Zero-byte attachment and declared size 0 vs real bytes: size mismatch is a transfer failure (Task 5).
- Writer returns but read-back differs and cleanup fails: no path returned, logged (Task 3).
- Stored path of another conversation or `attachments/../x`: refused by the reader (Task 7).

---

### Task 1: Shared constants, extension table, filename validator, config

**Files:**
- Create: `src/codemie_tools/base/stored_file_types.py`
- Modify: `src/codemie/configs/config.py:194-195`; `src/codemie/service/workspace_path_rules.py`
- Test: `tests/codemie_tools/base/test_stored_file_types.py`

**Interfaces:**
- Produces: `STORED_FILE_TYPES: dict[str, StoredFileType]` (`StoredFileType(mime: str, zip_based: bool)`); `lookup(filename) -> StoredFileType | None`; `validate_stored_filename(name) -> None` (raises `ValueError`; same rules as `FileUploadService`: no NUL, length limit, reserved names, no separators); `BINARY_PROTECTED_PREFIXES = ("attachments/",)` in `workspace_path_rules.py`; config fields `JIRA_ATTACHMENT_MAX_BYTES`, `JIRA_ATTACHMENT_MAX_UNCOMPRESSED_BYTES`.

Test-first: yes — parametrized `lookup` returns the right MIME for six extensions (xlsb gets the macro-enabled MIME), `None` for `.xls`/`.exe`/`.md`; `validate_stored_filename` rejects `a/b`, `..`, NUL, reserved names.

- [ ] Write the failing tests, run them (FAIL), implement, run (PASS). Reuse the validation in `code_executor/file_upload_service.py` by importing or moving its rule into this module; do not duplicate it.

### Task 2: Neutral workspace errors

**Files:**
- Create: `src/codemie_tools/base/workspace_errors.py`
- Modify: `src/codemie_tools/sharepoint/workspace_errors.py` (thin binding, same messages)
- Test: `tests/codemie_tools/base/test_workspace_errors.py`; existing `tests/codemie_tools/sharepoint/test_workspace_errors.py` must pass unchanged.

**Interfaces:**
- Produces: error classes for creation, save, verification and cleanup failures taking `vendor: str`; the SharePoint module exposes the same names with `vendor="SharePoint"`.

Test-first: yes — a Jira-vendor error message names Jira not SharePoint; SharePoint messages are byte-identical to today.

- [ ] Write the failing test, run, implement, run both test files.

### Task 3: Generalized workspace writer

**Files:**
- Modify: `src/codemie/service/sharepoint_workspace_service.py:23-47` (extract shared writer; `save_sharepoint_file` keeps `sharepoint/` prefix and behavior)
- Create: `src/codemie/service/stored_file_service.py` if the shared writer is clearer outside the SharePoint module
- Test: `tests/codemie/service/test_stored_file_service.py`; existing SharePoint workspace tests unchanged.

**Interfaces:**
- Consumes: Task 1 table, Task 2 errors.
- Produces: `save_stored_file(*, conversation_id, user_id, path: str, content: bytes, mime: str, vendor: str) -> str` (returns workspace path). Compares read-back by SHA-256; on mismatch deletes the copy and, if delete fails, logs and raises without returning a path. Refuses paths outside `BINARY_PROTECTED_PREFIXES` unless a prefix argument is given by the SharePoint wrapper.

Test-first: yes — mismatch deletes and raises; mismatch plus failing delete logs and raises; no conversation raises; MIME passed through is the one stored (not sniffed); SharePoint wrapper still stores under `sharepoint/<uuid>/<name>`.

- [ ] Failing tests, run, implement, run.

### Task 4: Shared origin helper

**Files:**
- Create: `src/codemie_tools/core/project_management/jira/origin.py`
- Modify: `jira/attachment_mixin.py:63-93` (use helper, behavior kept)
- Test: `tests/codemie_tools/core/project_management/jira/test_origin.py`; `test_attachment_mixin.py` unchanged.

**Interfaces:**
- Produces: `same_origin(url: str, allowed_bases: Iterable[str]) -> bool` comparing parsed `(scheme, netloc)`; no `startswith`.

Test-first: yes — `https://jira.example.com.evil.net/x` vs `https://jira.example.com` is False; Cloud gateway base accepted when passed in `allowed_bases` (synthetic URL, AC13).

- [ ] Failing test, run, implement, refactor mixin, run both files.

### Task 5: Download core and error classification

**Files:**
- Create: `src/codemie_tools/core/project_management/jira/attachment_download.py`
- Test: `tests/codemie_tools/core/project_management/jira/test_attachment_download.py`

**Interfaces:**
- Consumes: Tasks 1, 2, 4. Produces: `download_attachment(tool_jira, issue_json: dict, selector: str, *, allowed_bases, writer, max_bytes, max_uncompressed) -> dict` returning the result JSON dict; raises five classes in this module: `AuthenticationFailed`, `AccessDenied`, `UnsupportedType`, `TooLarge`, `TransferFailed` (user-facing messages, each a `ToolException`). `writer` is the callable `(path, content, mime) -> str` or `None` (no conversation message).

Steps run in spec order (conversation, extension, declared size, origin, reuse check via an injected `exists(path, size)`, download, zip ceiling, write). Reading the zip directory uses `zipfile` on the buffered bytes, summing `ZipInfo.file_size`.

First, confirm the redirect mechanism: read `atlassian/rest_client.py` `request(...)` in the installed package. If it forwards `**kwargs` to `requests`, call `jira.request(..., advanced_mode=True, absolute=True, stream=True, allow_redirects=False, timeout=(10, 60))`; otherwise issue the call on `jira._session` directly with the same arguments. Record the finding in a code comment. Follow at most one hop manually through the same call.

Test-first: yes — parametrized over six formats (real xlsb MIME) stores and returns path; `.xls` renamed-xlsx refused; mocked 401 / 403 / 404 / 5xx / timeout; 302 same-host to `/login` = auth failed, 302 same-host other = followed once, 302 foreign host = transfer failure with no credentials sent (assert the second request is never made); 200 HTML for xlsx = auth failed; fake stream longer than cap aborts at cap+1; short body = transfer failure; crafted high-ratio xlsx = too large; non-digit id, duplicate filename, unknown name = error; in every failure the writer mock is not called; seam assert on bytes handed to the writer.

- [ ] Failing tests, run, implement, run.

### Task 6: Wire into `generic_jira_tool` and ToolkitService

**Files:**
- Modify: `jira/tools.py` (`JiraInput` :80, `is_safe` :145, `written_refs` :148, param stripping beside :274-282, single-issue branch), `jira/tools_vars.py` (description), `src/codemie/service/tools/toolkit_service.py` (new bind next to :689 / `_bind_sharepoint_file_operations` :1040)
- Test: `tests/codemie_tools/core/project_management/jira/test_download_attachment_tool.py`, `tests/codemie/service/tools/test_toolkit_service.py`, `test_tools_vars.py`, `test_written_refs.py`

**Interfaces:**
- Consumes: Task 5, Task 3 writer. Produces: tool field `download_attachment: str | None` on `JiraInput`; private writer/exists callables on the tool; `_bind_jira_attachment_operations(...)` sets them only when `conversation_id` exists.

Test-first: yes — plain issue GET and search with attachments call no writer (AC1a); `download_attachment` GET returns only name/path/size (AC2); `is_safe` False and `written_refs == (workspace_path,)` (AC1b); no writer gives the "no conversation" message; repeating the call with an existing file returns the same path and makes no download (AC14); image extraction output of the same issue is unchanged (AC6b, AC12); ToolkitService binds a writer with a conversation and `None` without.

- [ ] Failing tests, run, implement, run. The description documents the parameter and names the stored-file tool and Code Executor.

### Task 7: Path read on `GeneratedFileSource` and workspace read refusal

**Files:**
- Modify: `src/codemie_tools/base/generated_files.py:46-54`, `src/codemie/service/generated_files_reader.py:30-74`, `src/codemie_tools/data_management/workspace/tools.py:117-160`
- Test: `tests/codemie/service/test_generated_files_reader.py`, `tests/codemie_tools/data_management/workspace/test_read_workspace_file.py`

**Interfaces:**
- Produces: `GeneratedFileSource.read_stored(path: str) -> tuple[str, bytes]` (raises `ToolException` for a path outside `BINARY_PROTECTED_PREFIXES`, with traversal, or not in this conversation and user).

Confluence check: `list_generated`/`read_generated` and the Confluence attachment tests must stay green and untouched (open risk 2); add one assertion that Confluence listing excludes `attachments/` binaries only if it currently listed them, otherwise leave as is. Test fakes implementing the Protocol elsewhere (`grep -rn "read_generated"` under `tests/`) get a stub `read_stored`.

Test-first: yes — reads own file; refuses `attachments/../x`, `sharepoint/x`, another conversation (AC11); `ReadWorkspaceFileTool` on `attachments/...` returns a refusal pointing to the stored-file tool and no base64 (AC2a).

- [ ] Failing tests, run, implement, run Confluence tests too.

### Task 8: Stored-file File Analysis tool

**Files:**
- Create: `src/codemie_tools/file_analysis/stored_file_tool.py`
- Modify: `src/codemie_tools/file_analysis/toolkit.py`, `toolkit_service.py` (add when a conversation exists and the Jira tool is present, independent of the File Analysis toolkit; near `add_file_tools` :1600 / `_generated_files_dependency` :1077)
- Test: `tests/codemie_tools/file_analysis/test_stored_file_tool.py`, `tests/codemie/service/tools/test_toolkit_service_file_tools.py`

**Interfaces:**
- Consumes: Task 7 reader, Task 1 table. Produces: tool `stored_file_analysis` with args `path: str`, `query: str | None`; dispatches by extension to existing processors, output bounded by existing limits; re-checks the uncompressed ceiling before parsing zip formats.

Test-first: yes — each of six formats returns text from a fixture; xlsx lists sheets/columns/values (AC3, AC6); over-ceiling file refused; present with Jira tool and no File Analysis toolkit; absent without a conversation or without the Jira tool.

- [ ] Failing tests, run, implement, run.

### Task 9: `stored_file_paths` on CodeExecutorTool

**Files:**
- Modify: `src/codemie_tools/data_management/code_executor/code_executor_tool.py:579,985`, `batch_job_runner.py:164`, `file_system/toolkit.py:150`, `toolkit_service.py` (inject reader)
- Test: `tests/codemie_tools/data_management/code_executor/test_stored_file_paths.py`

**Interfaces:**
- Consumes: Task 7 reader. Produces: optional arg `stored_file_paths: list[str]`; one resolver `_resolve_stored_inputs(paths) -> list[tuple[str, bytes]]` used by direct and jobs modes; names clashing with request inputs raise.

Test-first: yes — both modes upload the resolved name and bytes (assert the upload call); clash with a request input is an error; no reader bound gives a clear error; omitting the arg leaves behavior unchanged (AC4, AC6a).

- [ ] Failing tests, run, implement, run.

### Task 10: Schema consumer check

**Files:**
- Modify (only where a finding requires it): `jira/tools_vars.py`, `src/codemie/templates/agents/*` mentions of Jira or Code Executor, `src/codemie_tools/data_management/file_system/tools_vars.py`
- Test: existing `test_tools_vars.py` files plus a snapshot-style assertion that each changed description mentions its new parameter or tool.

Search for consumers: `grep` for `generic_jira_tool`, `CodeExecutorTool`, and tool-name lists under `src/codemie/templates`, assistant generator prompts, toolkit metadata and `docs/workspace-script-sdk.md`. Record findings in the digest; fix prompts that enumerate Code Executor arguments or Jira parameters.

Test-first: no — consumer audit and description text; asserted by the existing tools_vars tests extended in Tasks 6 and 9.

- [ ] Audit, update, run the touched test files.

### Task 11: Cross-cutting regression tests

**Files:**
- Test: `tests/codemie_tools/core/project_management/jira/test_attachment_regression.py`

Test-first: yes — image artifacts, copy flow, upload and issue search outputs equal pre-change fixtures (AC12); authentication, authorization, unsupported, and transfer messages are four distinct strings (AC7-AC10).

- [ ] Write tests, run; fix only regressions they reveal.

---

## Spec coverage

AC1/1a/1b/2: T5, T6. AC2a: T7. AC3/6: T8. AC4/6a: T9. AC5: T6 plus T8 (live in Stage 7). AC6b/12: T6, T11. AC7-10: T5, T11. AC11: T7. AC13: T4, T5. AC14: T6, T7.
Risk (1): T5 first paragraph. (2): T7. (3): T10. (4): line references checked this run against the checkout (`tools.py:80,145,148,274,524`, `generated_files.py:46`, `toolkit_service.py:689,1040,1077,1600`); implementers re-confirm at edit time.
negative-constraints: honored. No image-flow origin check (NG2: T4 touches only the copy flow; T6 adds no image changes). No auto-followed redirects (T5). No bytes in LLM text (T6 result JSON, T7 refusal). No request-time upload or `execute_workspace_script` change (NG7: no task touches them). No frontend, SDK, CLI.
