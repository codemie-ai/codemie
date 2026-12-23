# EPMCDME-13210: Retrieve and analyze non-image Jira attachments — Spec

Size L (24/36). Repository: `codemie` only. Inputs: `story.md` (D1-D11 kept), `technical-analysis.md` (claims re-checked on the current checkout; line numbers drifted by a few lines, no claim changed), `test-plan.md`, architecture review (`arch-review/`).

## Problem

The Generic Jira Tool shows non-image attachments as metadata only. File Analysis and `CodeExecutorTool` only see files attached to the chat request: File Analysis builds a per-type tool only for file types present at build time (`codemie_tools/file_analysis/toolkit.py`), and CSV files are preloaded as dataframes. A file fetched mid-turn therefore has no route to them today.

## Design

**1. Retrieval (Jira tool).** `generic_jira_tool` gets one explicit opt-in parameter on a single-issue GET, `download_attachment` (attachment id or exact filename), stripped from the payload like `copy_attachments` (`jira/tools.py:274-282`). Plain reads and searches never download (story AC1a, AC12). The tool resolves the attachment in `fields.attachment`; an unknown or ambiguous name is an error. Order of checks, nothing stored before the last step passes:
1. a conversation exists (writer bound), else the "no conversation" message (D5);
2. extension (lowercased, from the filename) is one of `pptx docx xlsx xlsb pdf csv`, from the single extension table (see 4); MIME is neither required nor trusted (the xlsb attachment reports the macro-enabled MIME). `.xls` is unsupported even if its bytes are an xlsx. The filename also passes `FileUploadService`'s rule (no NUL, length limit, reserved names, no path separators) through one shared validator;
3. declared size is within `JIRA_ATTACHMENT_MAX_BYTES` (new env, default 26214400 = 25 MB, `configs/config.py` next to the `JIRA_COPY_*` settings);
4. the attachment link's `(scheme, netloc)` equals that of the connected Jira (`jira.url`) or of the request base (Cloud OAuth gateway); a shared helper in the Jira package, extracted from the inline check in `attachment_mixin.py:63-93`, which keeps its behavior;
5. reuse: the stored path is `attachments/<attachment id>/<name>` (id must be digits). If that file already exists in the conversation with the declared size, its path is returned without a new download;
6. authenticated streaming download via the Jira client (the image-flow call shape, `tools.py:524`), no cookies, nothing fetched from the sandbox. Timeouts: connect 10 s, read 60 s. The stream aborts at cap+1 bytes; the byte count must equal the declared size;
7. for zip-based formats (`pptx docx xlsx xlsb`) the sum of uncompressed entry sizes, read from the zip directory before any parsing, must be within `JIRA_ATTACHMENT_MAX_UNCOMPRESSED_BYTES` (new env, default 104857600 = 100 MB), else "too large". The File Analysis tool re-checks it before parsing;
8. write through the injected writer.

**Redirect policy (explicit assumption, see risks).** Redirects are not auto-followed. A 3xx is followed at most one hop, and only when the `Location` host passes the same origin check as step 4; credentials are never sent to any other host. A redirect to another host (for example a Cloud media host) is refused as a transfer failure with a message naming the redirect, not as an authentication failure. A same-host redirect to a login page (path contains `login` or `sso`, case-insensitive) is an authentication failure. A 2xx HTML body for a non-HTML format is also an authentication failure. Authentication failed is therefore limited to: 401, a same-host redirect to a login page, an HTML body for a non-HTML format.

The result is JSON `{"name", "workspace_path", "size"}`, never bytes. `is_safe` returns False and `written_refs` returns `workspace_path` when `download_attachment` is set, mirroring `sharepoint/tools.py:130-140`. The tool description (`jira/tools_vars.py`) documents the parameter and says to analyze the file with the stored-file tool or Code Executor.

**2. Errors.** Two layers. Writer errors (creation, save, verification, cleanup) move to a neutral `codemie_tools/base/workspace_errors.py` with the vendor name as a parameter; `sharepoint/workspace_errors.py` becomes a thin binding with the same messages, so SharePoint output and tests are unchanged. The Jira module adds only its five user-facing classes: authentication failed, access denied (403 on the issue or the attachment), unsupported type, too large, retrieval or transfer failed (404, 5xx, timeout, off-host redirect, interrupted or short download). Nothing is stored on any of them. A write whose read-back SHA-256 differs is deleted; if that cleanup itself fails, the path is not returned and the failure is logged (best effort, tested).

**3. Storage.** `save_sharepoint_file` (`service/sharepoint_workspace_service.py:47`) is generalized into a shared writer taking a path prefix, MIME type and vendor name; the SharePoint wrapper keeps its `sharepoint/` prefix and behavior. Read-back is compared by SHA-256 and the copy is not held next to the original. MIME comes from the extension table (not the byte sniffing at :23). The writer is bound in `ToolkitService` next to `_bind_sharepoint_file_operations` (`toolkit_service.py:1040`) and is `None` without a conversation.

**4. Same-turn and later-turn read (route A).** One reader, not two: `GeneratedFileSource` (`codemie_tools/base/generated_files.py:46`, bound at `toolkit_service.py:1077` to user and conversation) gets a path read, `read_stored(path) -> (name, bytes)`, accepted only for prefixes in one set, `BINARY_PROTECTED_PREFIXES = ("attachments/",)`, defined beside `service/workspace_path_rules.py` and used by the reader, the writer and the `ReadWorkspaceFileTool` refusal. Traversal and other conversations' files are refused. Confluence behavior is unchanged. One module holds the extension table `ext -> (MIME, processor)` used by the Jira check, the writer and File Analysis dispatch.
- File Analysis gets one new tool, named by function (stored-file analysis), that takes a stored path and runs the existing per-format processors, returning bounded text under the existing output limits. It is added whenever a conversation exists and the assistant has the Jira tool, independent of the assistant's own File Analysis toolkit, so a Jira assistant never downloads a file nothing can read.
- `CodeExecutorTool` gets an optional `stored_file_paths` argument. Bytes are resolved by the reader on the backend through one resolver used by both execution modes (direct, `code_executor_tool.py:579`, and jobs, `:985` and `batch_job_runner.py:164`), and uploaded by name like request inputs; a name clash with a request input is an error. `execute_workspace_script` is unchanged.
- `ReadWorkspaceFileTool` (`workspace/tools.py:117-160`) refuses protected prefixes with a message pointing to the tools above, so bytes never enter LLM text (AC2a).
- Later turns: the workspace file persists, and the reader and tool are bound again each request, so the same path works in the next turn without a new download (AC14).
- The request-fixed input design stays; making File Analysis and Code Executor resolve workspace files lazily for every producer is recorded as follow-up FU-2.

## Acceptance criteria

- AC1: With a user who may see the issue and attachment, an explicit `download_attachment` call retrieves the `.xlsx` with the tool's own Jira credentials, no cookies, nothing fetched inside Code Executor. (story AC1)
- AC1a: Issue reads and searches with attachments download and store nothing; the tool description documents the parameter. (story AC1a)
- AC1b: A retrieval has `is_safe` False and `written_refs` equal to the stored path. (story AC1b)
- AC2: The result holds name, path and size only; no content in model text. (story AC2)
- AC2a: `ReadWorkspaceFileTool` on a stored attachment returns no bytes. (story AC2a)
- AC3: In the same turn the new File Analysis tool reads the stored `.xlsx` via its path, also when the assistant has no File Analysis toolkit of its own. (story AC3)
- AC4: In the same turn `CodeExecutorTool` with `stored_file_paths` opens and parses the `.xlsx` in the sandbox, in both execution modes. (story AC4)
- AC5: Asked to identify and analyze an Excel attachment, the assistant retrieves it and reports workbook content (sheets, columns, values). (story AC5)
- AC6: Each of the six formats is stored and returned the same way and readable by the File Analysis tool in the same turn; the xlsb with the macro-enabled MIME is accepted. (story AC6)
- AC6a: Each format can be passed to Code Executor; where it cannot parse one, the assistant says so. (story AC6a)
- AC6b: Image attachments behave exactly as today. (story AC6b)
- AC7: A 401, a same-host redirect to a login page, or an HTML body for a non-HTML format gives an authentication-failed message; nothing stored. (story AC7)
- AC8: 403 gives an access-denied message; nothing stored or exposed. (story AC8)
- AC9: A type outside the six (`.xls`, `.exe`, `.md`), a file over the size limit, or a zip-based file over the uncompressed ceiling is refused as unsupported or too large; nothing stored. (story AC9)
- AC10: 404, 5xx, a timeout, an off-host redirect, an interrupted download or a size mismatch gives a retrieval-failed message and no path is returned; if cleanup of a partial write fails, that is logged. (story AC10)
- AC11: Another user or conversation using the path is refused. (story AC11)
- AC12: Issue read, search, upload and copy results and image analysis are unchanged. (story AC12)
- AC13: A link with a foreign host (`jira.example.com.evil.net`) is refused with nothing fetched; the Cloud gateway form of the connected instance is accepted. A redirect to a foreign host is refused and carries no credentials. (story AC13)
- AC14: In a later turn of the same conversation the stored path is readable by the stored-file tool and by `stored_file_paths` without re-downloading; repeating the same retrieval returns the same path. (story D4)

## Verification (per test-plan.md)

Unit tests with mocked `jira.request` under `tests/codemie_tools/core/project_management/jira/`, modeled on `tests/codemie_tools/sharepoint/`, including seam asserts on the bytes handed to the writer; service tests for write/read-back, reader scoping (AC11), the `ReadWorkspaceFileTool` refusal and the cleanup-failure branch; parametrized over six formats with the real xlsb MIME and a renamed-xlsx `.xls`; a mocked-302 case per policy branch (same-host login, same-host other, foreign host); a crafted high-ratio xlsx for the uncompressed ceiling; abort-at-cap with a streamed fake. Over-limit (AC9) is unit-only; AC8 is a mocked 403 only; AC13 on Cloud is a synthetic-URL unit test (no Cloud site; say so in the MR). Live on EPMCDMETST-78137 (Data Center): AC3-AC5, a second-turn read (AC14), positive control of file present after success and absent after failure, per-format Code Executor outcome recorded; AC7 last, with the revoked token.

## Non-goals

- NG1: Indexing Jira attachments into the datasource (`include_attachments`); separate ticket. (story NG1)
- NG2: Changing image download, the copy flow, or adding the origin check to the image download (follow-up FU-1). (story NG2)
- NG3: Uploading files to Jira or editing attachments. (story NG3)
- NG4: Frontend, SDK or CLI changes. (story NG4)
- NG5: New parsing capability in File Analysis or Code Executor; HTML and Markdown attachments (follow-up ticket). (story NG5)
- NG6: Retrieval in runs without a conversation. (story NG6)
- NG7: Changing request-time upload handling, `execute_workspace_script`, or reading SharePoint files through the new reader.

## Decisions

- Route A (call-time reader, new File Analysis tool, `stored_file_paths` on `CodeExecutorTool`) over a shared per-request file list, workspace-script-only, or next-turn availability; answers D4's open route — user
- Image origin check goes to a separate follow-up ticket with an owner (FU-1, to be named in the MR note); the image flow stays unchanged here — user (Q1)
- Size limit 25 MB default from new env `JIRA_ATTACHMENT_MAX_BYTES` over a constant — user (Q2)
- Allow-list decided by lowercased filename extension over MIME or both, because of the xlsb MIME and the renamed `.xls`
- Retrieval is an opt-in `download_attachment` parameter on single-issue GET over a separate tool, matching `copy_attachments`; D8 kept
- Shared writer with prefix, MIME and vendor parameters, SharePoint wrapper unchanged, over a Jira copy (D9)
- Writer errors in a neutral base module with the vendor as parameter over SharePoint-named errors shown to Jira users
- Stored files live under `attachments/<attachment id>/<name>` over a uuid path, so repeats reuse the file
- One reader: `GeneratedFileSource` extended with a path read over a second `StoredFileReader` protocol
- One prefix set and one extension table, each defined in one place
- Stored-file tool gated on a conversation and the Jira tool, not on the assistant's File Analysis toolkit
- Redirects not auto-followed, at most one same-host hop, foreign-host redirect refused as transfer failure over treating a redirect as authentication failure
- Authentication failed limited to 401, same-host login redirect, or HTML body for a non-HTML format over any redirect or HTML page
- Streaming download aborting at cap+1 with 10 s connect and 60 s read timeouts over buffering the whole body
- Uncompressed-size ceiling 100 MB for zip formats (env-configurable) checked before parsing, over parsing in the sandbox only
- D4's second sentence (later turns) kept, with AC14
- Lazy workspace-aware file inputs for every producer recorded as follow-up FU-2 over doing it here
- D1-D3, D5-D7, D10, D11 kept as in the story; no departure from D1-D11

## Open risks and assumptions

- Assumption, not verified: the Jira Cloud attachment link and its redirect behavior. The safe default above makes Cloud retrieval fail with a clear transfer message if Cloud answers with a redirect to a media host, rather than risk a false "authentication failed" or an unchecked fetch. Cloud support needs a recorded Cloud response (the host set to allow) or a live Cloud check as an MR gate; this needs the requester. Covered here only by synthetic-URL and mocked-302 unit tests; testable live on Data Center (jiraeu) only.
- Whether the Jira client lets redirects be disabled per call is unchecked; the plan must confirm it or perform the request one hop at a time.
- jiraeu's answer to an expired token (401 or an HTML login page) is unconfirmed until the live invalid-token run; the login-path pattern may need adjusting.
- Sandbox image `codemie-code-executor:2.58.0` parsing of the six formats is unchecked; AC6a allows an honest "cannot parse". Peak memory and zip-bomb behavior of the processors are not measured; the crafted-xlsx test settles it.
- The new File Analysis tool and the `CodeExecutorTool` argument change tool schemas that assistant prompts may depend on; the plan must check consumers.
- AC8 has no live check; AC9 oversize is unit-only.
- FU-1 (image origin check), FU-2 (lazy inputs), the HTML/Markdown ticket and a SharePoint-through-reader follow-up have no ticket or owner yet.
