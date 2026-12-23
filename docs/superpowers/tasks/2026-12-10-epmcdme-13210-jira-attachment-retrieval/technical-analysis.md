# Technical Research

**Task**: jira generic toolkit attachment download file storage code executor file analysis xlsx (EPMCDME-13210)
**Generated**: 2026-12-08
**Research path**: filesystem
**Workspace root**: /Users/Oleh_Fylypiv/codemie-dev (repos: codemie, codemie-ui, codemie-sdk, codemie-code; no revision recorded, `codemie` HEAD 3404508534). Paths below are `codemie:` unless prefixed.

---

## 1. Original Context

EPMCDME-13210 (Jira story). As a CodeMie assistant user, I want the assistant to retrieve non-image (e.g. .xlsx) attachments from Jira issues via the Generic Jira Tool and hand them to File Analysis / Code Executor via a secure file reference, so binary content never passes through the LLM context.

Background: Code Executor runs in an isolated pod without the user's SSO cookies; Jira attachments are SSO-protected. A workaround via OpenAPI Tool + Bearer token retrieves binary, but binary cannot be transferred through LLM context to Code Executor.

ALREADY DELIVERED (EPMCDME-10952, Prod 2.20.0): Generic Jira Tool downloads image attachments (PNG, JPEG, GIF, WebP) with the authenticated Jira session and passes them to a multimodal model. Attachment copy between issues (optional OCR) runs in memory on the backend and re-uploads to the target ticket.

STILL MISSING (this story): (1) Retrieval of non-image attachments such as .xlsx: the tool filters on image MIME types, so any other attachment stays metadata-only. (2) A secure file reference (stored file or downloaded bytes) so binary content never goes through the LLM context. (3) File Analysis and Code Executor accepting the file as input. (4) Separate error messages for authentication, authorization, unsupported type and transfer failure.

Suggested approach (from the ticket comment): reuse the authenticated download and the origin check from the image and copy flows, store the result through the existing file storage, return a file reference from the tool.

Acceptance criteria (unchanged): 1. Supported way to retrieve Jira issue attachments incl. Excel for users with sufficient Jira permissions. 2. SSO-protected attachments accessed via authenticated backend/tool mechanism, not browser session cookies inside Code Executor. 3. Generic Jira Tool (or equivalent) exposes retrieved attachments as a supported file reference / temp storage object / equivalent secure mechanism. 4. Binary content not passed through LLM text context. 5. File Analysis and/or Code Executor can receive the Excel attachment as accessible file or path. 6. Code Executor can parse .xlsx retrieved from Jira. 7. Assistant gives meaningful analysis of Excel content. 8. On failure, assistant explains whether auth, authorization, unsupported file type, unavailable endpoint or transfer failure. 9. Access control preserved. 10. Existing Jira issue metadata retrieval unaffected. 11. Supports example flow: identify Excel attachment on Jira issue then analyze its content.

OUT OF SCOPE: Jira datasource (knowledge_base_jira) include_attachments indexing gap — tracked in a separate ticket.

Research questions: where the Generic Jira toolkit lives (jira_get_issue, jira_search), where the image MIME filter / authenticated download / origin check live (EPMCDME-10952), what existing file storage + file reference mechanism exists (and how chat-uploaded files reach File Analysis and Code Executor), how Code Executor receives input files, and whether frontend / SDK / CLI repos are affected or not.

---

## 2. Codebase Findings

### Repository impact
- `codemie`: **affected** — all tool, storage and execution code below.
- `codemie-ui`: **not_affected (evidence-limited)** — no `generic_jira` tool-specific rendering found (only integration/settings/datasource files mention Jira); UI has `src/utils/sandboxFileLink.ts` for sandbox file links; no UI code keyed on SharePoint's `workspace_path` result (grep `workspace_path|download_to_workspace` returned only releaseNotes.json). Not opened further.
- `codemie-sdk`: **not_affected** — Jira hits are datasource/integration models and tests only.
- `codemie-code`: **not_affected** — Jira hits are MCP config, datasource and integration CLI commands only.

### Existing Implementations

**Purpose A: Generic Jira Tool reads Jira issues and attachment metadata**
- There is no `jira_get_issue` / `jira_search` tool. One tool, `generic_jira_tool`: `GenericJiraIssueTool(CodeMieTool, FileToolMixin, JiraAttachmentMixin)`, `src/codemie_tools/core/project_management/jira/tools.py:128`, `script_callable = True` (:129). Name/description/`GENERIC_JIRA_TOOL` in `jira/tools_vars.py` (the description text at `tools_vars.py` "Image attachments" bullet documents the image auto-download; no text on non-image retrieval). Toolkit wrapper `core/project_management/toolkit.py`. Input schema `JiraInput` (method, relative_url, params) `tools.py:76`.
- Request path `_perform` (`tools.py:251`): GET issue → `_handle_get_request` (:329) → `HttpResult`; for single-issue GETs (`SINGLE_ISSUE_PATTERN` `^/rest/api/\d+/issue/[A-Za-z]+-\d+$`, :50) `_extract_image_attachments` (:477) builds a `JiraMultimodalResponse` (:53). The model always sees the `fields.attachment` JSON (filename, `content` URL, `mimeType`, `size`) as text when `attachment` is requested; non-image attachments therefore are metadata-only today.
- Cloud/OAuth variants: `config.cloud` or `auth_type == "oauth"` use base `https://api.atlassian.com/ex/jira/{cloudId}` (`_resolve_oauth` :224) and search `/rest/api/3/search/jql` (:193).

**Purpose B: authenticated attachment download and origin check (EPMCDME-10952 and copy flow)**
- Image MIME filter: `tools.py:499` (`IMAGE_MIME_TYPES`, `MAX_IMAGE_SIZE_BYTES = 5 MB` from `codemie_tools/base/image_constants.py:20`; cap `MAX_IMAGES_PER_RESPONSE = 5`, `tools.py:49`). A second, independent `IMAGE_MIME_TYPES` set (adds nothing; same 5 types) is in `jira/attachment_mixin.py:24`, used by OCR (:134).
- Authenticated download for images: `_download_attachment_as_base64` (`tools.py:511`) — `self.jira.request(GET, path=content_url, advanced_mode=True, absolute=True)`; returns base64 or `None` on non-200/exception (all failures collapse to `None`, logged only). Output goes to `ToolMessage.artifact` via `_post_process_output_content` (:561) and is injected into the model by `_image_artifact_pre_model_hook` (`src/codemie/agents/langgraph_agent.py:473`) — this is the path that puts bytes in LLM context.
- Origin check: **only** in the copy flow, `JiraAttachmentMixin._copy_single_attachment` (`attachment_mixin.py:63-93`): compares parsed `(scheme, netloc)` of `content_url` vs `self.jira.url` (comment cites the `startswith` lookalike-host SSRF); returns status `failed`/`skipped`, never an error message. Covered by `tests/codemie_tools/core/project_management/jira/test_attachment_mixin.py::test_copy_single_attachment_rejects_lookalike_host`.
- Size/count caps for copy: `JIRA_COPY_MAX_ATTACHMENT_BYTES`, `JIRA_COPY_MAX_ATTACHMENTS` (`src/codemie/configs/config.py:194-195`, default -1 = unlimited). Pre-flight (metadata) fetch for all MIME types: `_fetch_all_attachments` (`attachment_mixin.py:36`, swallows errors → `[]`).
- Full-bytes-in-memory download with a size check after the fact: `attachment_mixin.py:95-113`.

**Purpose C: store a downloaded file and hand back a reference, without bytes in LLM context** — the closest existing sibling is SharePoint
- `SharePointTool` `operation="download_to_workspace"` (`codemie_tools/sharepoint/tools.py:42,65,296-319`): authenticated Graph download (`fetch_file`, 25 MB `_WORKSPACE_DOWNLOAD_LIMIT` :41), writes via an injected callable `_workspace_writer`, returns JSON with `workspace_path` (no bytes). `written_refs` (:134) reports that path.
- Writer wiring: `ToolkitService._bind_sharepoint_file_operations` (`src/codemie/service/tools/toolkit_service.py:1040`, called :689 after `get_core_tools`); writer is `save_sharepoint_file` (`src/codemie/service/sharepoint_workspace_service.py:47`): needs `conversation_id`, rejects path separators in name, `get_or_create_workspace_for_conversation`, stores at `sharepoint/<uuid>/<name>` via `AgentWorkspaceService.upsert_binary_file` (`agent_workspace_service.py:117`), verifies bytes by read-back, deletes on mismatch; typed errors in `codemie_tools/sharepoint/workspace_errors.py`. `_mime_type()` there only detects PNG/JPEG, else `application/octet-stream` (xlsx would be stored as octet-stream unless the caller passes a MIME type).
- Tests for that pattern: `tests/codemie_tools/sharepoint/test_file_operations.py`, `test_workspace_errors.py`, and `tests/codemie/service/tools/test_toolkit_service.py` (binds).
- Other storage, already present: generic blob `FileRepository` (`src/codemie/repository/base_file_repository.py`; backends file_system/aws/azure/gcp, selected by `FileRepositoryFactory`), `FileObject` (`codemie_tools/base/file_object.py`; encoded ref = base64 of `[mime, owner, name]` via `to_encoded_url`), `ArtifactPublisher`/`publish_artifact` (`codemie_tools/base/artifact_publishing.py`, `artifact_storage.py`; producers get publisher + `PublishContext(user_id, conversation_id, turn_id)`; used by Code Executor exports `file_export_service.py`), and `GeneratedFileSource` (`codemie_tools/base/generated_files.py`, read-only list/read of workspace files; bound by `ToolkitService._generated_files_dependency` :1075 only for tools declaring a `generated_files` field — Confluence).

**Purpose D: File Analysis receives a file**
- Chat uploads: request `file_names` (encoded refs) + conversation history (USER messages only; assistant `file_names` excluded, `core/utils.py:~615`) → `build_unique_file_objects_list` (`core/utils.py:665`) → `FileObject`s **at request/tool-build time** (`ToolkitService._get_file_objects_from_request` :140) → `ToolkitService.add_file_tools` (:1600) → `MarkdownCacheService.get_preconverted` + `FileAnalysisToolkit.get_toolkit(files=...)` (`codemie_tools/file_analysis/toolkit.py`) → per-type tools (`XlsxTool` accepts xlsx/xls/xlsb MIME, `file_analysis/xlsx/tools.py:96`) that filter `config.input_files` via `FileToolMixin._get_supported_files` (`codemie_tools/base/file_tool_mixin.py`). Built only when `file_objects` is non-empty or the File Analysis toolkit is configured (`toolkit_service.py:729`).
- No File Analysis code references the agent workspace (grep `workspace` in `codemie_tools/file_analysis` — none). Files in a conversation workspace reach File Analysis only if they are in the request's `file_names`/history.

**Purpose E: Code Executor receives a file**
- Two executors:
  1. `CodeExecutorTool` (FileSystem toolkit, `codemie_tools/data_management/file_system/toolkit.py:150`): `input_files` = the same request-time `FileObject`s (`toolkit_settings_service.py:211-246`); uploaded to the sandbox workdir by name through `FileUploadService` (`code_executor/file_upload_service.py`; rejects absolute / `..` names) or bytes via `_read_input_file_bytes` (`code_executor_tool.py:985`, jobs mode `batch_job_runner.py:164`). Files published back through `FileExportService`.
  2. `ExecuteWorkspaceScriptTool` (`codemie_tools/data_management/workspace/execute_workspace_script_tool.py`, toolkit `workspace/toolkit.py`, `AGENT_WORKSPACE_TOOLKIT`; requires `conversation_id`; `execute_workspace_script` hidden unless customer feature `workspaceScriptRunner`): runs a workspace script with **all workspace files** as input — `AgentWorkspaceService.get_workspace_input_files` (`agent_workspace_service.py:605`) reads each workspace file's blob (`_collect_input_file` :629) at run time; the script's workspace includes chat uploads (`_workspace_source_files` :615 / `sync_uploaded_files` :198). So a file written to the workspace mid-turn is visible to the next script run, but not to `CodeExecutorTool.input_files` or File Analysis tools (built once per request).
- Workspace read/write tools: `ListWorkspaceFilesTool`, `ReadWorkspaceFileTool` (returns binary as base64 in the tool result — bytes into LLM context, `workspace/tools.py:117-160`), grep, write, edit, delete.
- Code Executor sandbox: isolated pod (k8s, `pod_discovery.py`, `batch_job_runner.py`); no Jira credentials or cookies enter it. Scripts can call platform tools through `codemie_runtime_sdk.call_tool("generic_jira_tool", ...)` (`docs/workspace-script-sdk.md`); `JiraMultimodalResponse.to_script_result` (`tools.py:69`) returns text only, never images.

**Purpose F: error reporting on Jira failures**
- Model path: `execute` → `_perform(raise_for_status=True)` → `self.jira.raise_for_status(response)` (`tools.py:338`); an HTTP error becomes the base `CodeMieTool._run` `ToolException` wrapper (`codemie_tool.py:172-189`) with no 401/403 distinction code in the Jira tool. Script path (`_execute_for_script`, `raise_for_status=False`) returns status as data. Attachment helpers return only `None`/`"failed"`/`"skipped"`. `validate_jira_creds` raises `InvalidCredentialsError` only for missing URL (`jira/utils.py:30`). No existing 4-way (auth/authz/unsupported/transfer) classification in the Jira tool; SharePoint has the nearest analogue (`_REAUTH_MESSAGE`, `_NOT_SIGNED_IN_MESSAGE`, `workspace_errors`).

**Other touched code**
- `jira/models.py` (`JiraConfig`: url, username, token, cloud, auth_type, integration_id, cloud_id, acting_user_id — config inherits `FileConfigMixin` use via `self.config.input_files` in `_resolve_files` for the upload direction, `tools.py:254`).
- `CodeMieTool._limit_output_content` / `_post_process_output_content` (content_and_artifact response format, `tools.py:138`).

### Decisions Already in the Code
- Binary-to-model transport for Jira images is `ToolMessage.artifact` + `_image_artifact_pre_model_hook` (`langgraph_agent.py:473`); for non-multimodal use SharePoint chose a different design: store and return a path (`sharepoint/tools.py:312`). Reason recorded: none found (guide `.ai-run/guides/integration/jira-integration.md` only documents `written_refs`).
- Tool does not hold storage: writers are injected post-construction by `ToolkitService` (`_bind_sharepoint_file_operations`; `_generated_files_dependency`), tool fields are `PrivateAttr` callables (`sharepoint/tools.py:117-118`). Convention for any tool needing the workspace.
- Origin check is per-flow code, not shared: `(scheme, netloc)` comparison inline in `_copy_single_attachment`; image download has none (`content_url` taken from the Jira response and fetched with `absolute=True`).
- Workspace blob/path rules: names reject `/`, `\`, `.`/`..` (`sharepoint_workspace_service.py:48`); `artifacts/` paths immutable (`_refuse_artifact`, `workspace_path_rules.py:84`); reserved paths refused (`code_executor/reserved_paths.py`); `blob_ref_rules.is_safe_blob_ref` forbids traversal in owner/name.
- Request-time file list: File Analysis and `CodeExecutorTool` take `FileObject`s resolved once per request; workspace files are re-read at each script run. Stored → read direction differs by consumer (see Purpose D/E).
- Opt-in explicit flags for expensive/mutating Jira behavior (`copy_attachments`, `ocr_images` stripped before the request, `tools.py:264-274`) — convention for new params; tool description text is where the model is told (`tools_vars.py`).
- Size caps differ by flow: images 5 MB hard-coded; copy via env (`-1` unlimited); SharePoint workspace download 25 MB constant.

### Task Statements Checked Against the Code
- "tool filters on image MIME types, so any other attachment stays metadata-only" — **holds** (`tools.py:499`; attachment JSON still reaches the model as text).
- "Generic Jira Tool downloads image attachments with the authenticated Jira session" — **holds** (`tools.py:511-524`).
- "Attachment copy runs in memory on the backend and re-uploads to the target ticket" — **holds** (`attachment_mixin.py:95-125`).
- "reuse the origin check from the image and copy flows" — **contradicted in part**: origin check exists only in the copy flow (`attachment_mixin.py:85-93`); the image download path has none (`tools.py:511`).
- "store the result through the existing file storage, return a file reference from the tool" — **holds as a pattern**: SharePoint `download_to_workspace` does exactly this (`sharepoint/tools.py:312`); no Jira equivalent exists.
- "File Analysis and Code Executor accepting the file as input" — File Analysis: inputs only from request `file_names`/history (`toolkit_service.py:140,1618`), not from the workspace; Code Executor tool: same `input_files`; workspace script tool: reads workspace files per run. **Keeps mechanisms in place**: chat-upload `file_names` flow (consumers: `add_file_tools`, `get_file_system_toolkit`, `_inject_runtime_dependencies` :1124) and workspace-run input (`get_workspace_input_files`; consumers: `execute_workspace_script_tool`, `workspace_script_runner.py`).
- "Code Executor runs in an isolated pod without the user's SSO cookies" — holds in code (k8s pod/jobs; no Jira credential injection in `code_executor/`), inferred rather than tested; unverified for cluster network policy (outside repo).
- "A workaround via OpenAPI Tool + Bearer token retrieves binary" — unverified (outside repo; OpenAPI tool lives at `codemie_tools/open_api/`, not read).
- "Excel can be parsed by Code Executor" — `XlsxTool`/`xlsx/processor.py` parses in File Analysis; sandbox library availability in the executor image not checked (unverified).
- "Prod 2.20.0 / EPMCDME-10952" — no `10952` string in `src` or docs; unverified (commit `69dffc35de` EPMCDME-11264 added the copy/OCR flow; `3d12b0499b` EPMCDME-14273 added the GitLab image analogue).

### Consumers of Changed Contracts
- `GenericJiraIssueTool._perform` return types (`HttpResult` | `JiraMultimodalResponse`) — consumers: `_limit_output_content` (:549), `_post_process_output_content` (:561), `JiraMultimodalResponse.to_script_result` (:69, used by script bridge `service/script_tool_calls/handler.py`), `written_refs` (:144, parses `HTTP: METHOD url -> status ...` text; truncation report `agents/truncation_report.py`), tests `test_image_attachments.py`, `test_written_refs.py`, `test_tools.py`.
- `JiraInput` schema / tool description (`tools_vars.py`) — consumers: Tool UI/metadata (`codemie-ui` renders toolkit metadata generically), assistant generator prompts (`templates/agents/*` mention Jira), `tests/.../test_tools_vars.py`.
- `ToolkitService._bind_sharepoint_file_operations` (:1040) — only SharePoint; a second tool would be a new binding call alongside (:689).
- `AgentWorkspaceService.upsert_binary_file` (:117) — consumers: sharepoint writer, workspace write tools, script run sync.
- `IMAGE_MIME_TYPES` in `base/image_constants.py` — consumers: Jira `tools.py:30`, GitLab `vcs/gitlab/image_download.py`; a second copy in `attachment_mixin.py:24`.
- `FileToolMixin._resolve_files` — Jira upload direction (attaching conversation files to issues) uses `config.input_files`; unaffected unless download shares names.

### Architecture and Layers Affected
Tool layer (`codemie_tools/core/project_management/jira/`), tool-assembly service (`codemie/service/tools/toolkit_service.py`), workspace/storage service (`agent_workspace_service.py`, file repository), execution layer (workspace script runner / Code Executor / File Analysis toolkit). Layering rule from AGENTS: `codemie_tools` must not import `codemie.*` storage (see `artifact_publishing.py` header; sharepoint injects a callable).

### Integration Points
Jira REST (`atlassian.Jira`, `/rest/api/2|3/issue/{key}` with `fields=attachment`, absolute `content` URLs); OAuth Cloud gateway `api.atlassian.com/ex/jira/{cloudId}`; Postgres workspace tables via `AgentWorkspaceRepository`; blob storage (`FileRepositoryFactory`); k8s sandbox pods.

### Patterns and Conventions
Injected capability callables via `PrivateAttr` + `ToolkitService` binding; JSON results with a path/ref; `written_refs` override for write-ish operations; `is_safe` override when an op writes (SharePoint returns not-safe for `download_to_workspace`, `sharepoint/tools.py:131`; Jira `is_safe` is `_http_method_is_safe`, `tools.py:141`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/integration/jira-integration.md` — covers `written_refs` only; nothing on attachments.
- `.ai-run/guides/agents/agent-tools.md`, `custom-tool-creation.md`, `tool-overview.md` — tool patterns (not read in depth); `docs/workspace-script-sdk.md` — scripts calling `generic_jira_tool`; code executor README (referenced) for operators.
- No ADR or spec for EPMCDME-10952/11264 found under `docs/` or `.ai-run/`.

### Architectural Decisions
None recorded for attachment handling. SharePoint workspace download review notes live at `docs/superpowers/tasks/2026-11-26-epmcdme-17058/code-review.md` and `2026-11-30-epmcdme-18133/code-review.md` (not read).

### Derived Conventions
See Decisions Already in the Code.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie_tools/core/project_management/jira/`: `test_image_attachments.py` (extraction, base64 download, artifacts, `JiraMultimodalResponse`, token limiting), `test_attachment_mixin.py` (fetch-all, copy, lookalike host, caps, OCR), `test_tools.py`, `test_tools_additional.py`, `test_written_refs.py`, `test_tools_vars.py`, `test_tools_lazy_oauth.py`, `conftest.py`.
- SharePoint file-op tests (`tests/codemie_tools/sharepoint/test_file_operations.py` etc.), `tests/codemie/service/tools/test_toolkit_service*.py` (incl. `_generated_files`, `_file_tools`).

### Testing Framework and Patterns
pytest (`pytest.ini`), MagicMock for `jira.request`, fixtures `tool`/`mixin_tool`; guide `.ai-run/guides/testing/testing-patterns.md`.

### Coverage Gaps
No test covers non-image download, workspace write from the Jira tool, error classification on 401/403, or the image path's origin handling. File Analysis from a mid-turn workspace file has no test (no code path).

---

## 5. Configuration and Environment

### Environment Variables
`JIRA_COPY_MAX_ATTACHMENT_BYTES`, `JIRA_COPY_MAX_ATTACHMENTS` (`config.py:194-195`); `JIRA_OAUTH_ENABLED`, `JIRA_OAUTH_SCOPES` (`config.py:596-598`; scopes include `read:jira-work`). Code Executor flags: `code_executor_available(config)` (`configs/code_executor_availability.py`), `FileSystemToolkit.is_code_executor_enabled()`.

### Configuration Files
`src/codemie/configs/config.py`; `customer_config` features `workspaceScriptRunner`, `features:workspaceScriptBridge`.

### Feature Flags and Deployment Concerns
Code Executor off by default (operator switch); `execute_workspace_script` gated by `workspaceScriptRunner`; script tool calling needs jobs mode. No Jira-attachment flag exists.

---

## 6. Risk Indicators

- Chat uploads reach File Analysis / `CodeExecutorTool` only through request-built `FileObject`s (`toolkit_service.py:140,1618`); File Analysis has no workspace read path — the AC 5 handoff target for a file produced mid-turn has no existing route to those two tools (only `execute_workspace_script`, itself feature-flag gated).
- Keeps in place: chat-upload `file_names` flow and workspace-run input (see Task Statements); both have separate consumers.
- Image download (`tools.py:511`) has no origin check; the suggested "reuse the origin check" has only the copy-flow implementation (`attachment_mixin.py:85`), which is inline, not a shared helper.
- `ReadWorkspaceFileTool` returns binary as base64 text (`workspace/tools.py:117`) — any flow that tells the model to read the stored file there violates AC 4.
- Jira tool's `is_safe`/`written_refs` treat GET as read-only (`tools.py:141-171`); a GET that writes a workspace file would sit under that classification (compare SharePoint override `sharepoint/tools.py:131-139`).
- No 401/403/transfer distinction exists in Jira code (AC 8): download helpers return `None`/`"failed"`; model-path errors go through generic `ToolException` wrapping.
- `_mime_type` in `sharepoint_workspace_service.py:25` returns `octet-stream` for non-PNG/JPEG; xlsx type routing in `XlsxTool` is MIME-then-extension (`file_tool_mixin.py:_is_supported_file`), so extension fallback applies only if tool declares extensions.
- Speculative: workspace storage requires `conversation_id`; runs without a conversation (workflows, triggers, script bridge) get no writer, as for SharePoint (`toolkit_service.py:689`, `sharepoint_workspace_service.py:48`).
- Speculative: Jira Cloud OAuth gateway vs. basic-auth URLs make attachment `content` host differ from `jira.url` (`api.atlassian.com/ex/jira/{cloudId}` vs. `*.atlassian.net`), which the `(scheme, netloc)` comparison would flag; not verified against real responses (no recorded sample found).
- Size ceiling for non-image files is undefined (5 MB image constant, unlimited env copy cap, 25 MB SharePoint).
- Docs gap: no recorded decision/ADR for EPMCDME-10952; tool description in `tools_vars.py` has no guidance on non-image attachments.

---

## 7. Summary for Complexity Assessment

The work is backend-only in `codemie` and spans three layers: the Jira tool (`jira/tools.py`, `attachment_mixin.py`, `tools_vars.py`), tool assembly (`toolkit_service.py`) and the workspace storage service. Frontend, SDK and CLI repos show no tool-specific Jira coupling. A closely matching precedent exists: SharePoint's `download_to_workspace` (authenticated download, injected workspace writer bound by `ToolkitService`, JSON result carrying only a path, `written_refs`/`is_safe` overrides, typed errors, tests). The Jira download and origin-check building blocks exist but are split between two flows (image download without origin check; copy flow with origin check but returning only status strings).

The main structural fact is that file consumers differ: File Analysis and `CodeExecutorTool` are fed request-time `FileObject`s from chat `file_names`, while the workspace script tool reads workspace files at run time and File Analysis never reads the workspace. So where the stored Jira file can be consumed (AC 5/6) depends on which of these routes the story must cover; none is wired today for a file created mid-turn.

Test coverage near the Jira attachment code is good for image and copy flows and absent for non-image retrieval, error classification and workspace writing. Risk areas: a new read/write boundary for a tool classified as read-only on GET, MIME handling for xlsx in workspace storage, OAuth-gateway vs `jira.url` origin comparison, and the four-way error taxonomy with no current analogue in Jira code.

---

## 8. External References

None named by the task. (Ticket text refers to EPMCDME-10952 and a Jira comment; neither is a path or URL, and no spec file for either was found in `docs/` or `.ai-run/`.)
