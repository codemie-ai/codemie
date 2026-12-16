# Technical Research

**Task**: hosted-applications chat workspace artifact send upload version
**Generated**: 2026-12-01
**Research path**: filesystem

---

## 1. Original Context

Jira EPMCDME-17250 "Send a chat workspace artifact to hosted applications: backend", parent EPMCDME-17248.

## Context
- The chat workspace keeps flat, path-keyed file rows per person and conversation over the platform file store. Folders exist only as path prefixes, and nothing packs workspace files into a ZIP. Files the user uploaded to the chat appear as unpersisted rows with no size or checksum.
- The hosted-apps upload is browser-driven: create the app, begin a version, stream the bytes, complete, then validation (validator and ClamAV). The server side already accepts any byte stream, so a server-originated source needs only an adapter.
- Hosted-apps writes require a verified sign-in recorded on the incoming request and pass a cross-site request guard that is applied only in the hosted-apps router. Mutations are idempotent and versioned (Idempotency-Key, If-Match).
- Limits: HTML, ZIP, expanded, per-file size and file count from capabilities; 4 unfinished uploads per creator, expiring after 24 hours; 500 apps per owner; storage quota.

## Story
As a CodeMie user, I want the platform to send a file, folder or the root of my chat workspace into hosted applications on the server, as a new app or a new version of an app I manage, so that the workspace send action (and later an assistant tool) can publish without my downloading and re-uploading the files.

## Background
This child delivers the server side of the parent story: the send itself, its packing, its checks and its failure handling. The workspace browser action in `chat-artifact-send-ui` calls it. The later assistant tool story will reuse it, so it does not depend on the UI.

## Acceptance Criteria
- AC1: Given the user's own conversation workspace, when they list its files, then each file says whether the user uploaded it to the chat, so the send dialog can mark those files.
- AC2: Send of one .html/.htm workspace file as a new application with a name, description and project the user has access to: a hosted app exists in that project whose first version holds that file's bytes, the version enters the same scan and validation as a browser upload, and the response names the app so the caller can open its page.
- AC3: Send of a folder or workspace root with an explicit list of selected file paths: the version is one ZIP holding exactly those files with paths relative to the folder, packed by the rules in the hosted-applications architecture document. Paths outside the folder, deleted files, and paths not in the workspace are refused.
- AC4: Send as a new version of an app the user manages: the app gains a new version and its live version does not change.
- AC5: Files or selection breaking a hosted-apps limit or the user's quota are refused before any bytes are read or stored, error names the limit. Limits for files the user uploaded to the chat are checked against their real bytes.
- AC6: Empty selection, a file type other than HTML for a single-file send, or a .zip file: refused, nothing created.
- AC7: Caller cannot create hosted apps (hosted apps off, external account, no verified sign-in), or the request is cross-site and fails the hosted-apps request guard: refused exactly as the hosted-apps upload refuses it, nothing created.
- AC8: Caller who does not own the conversation, does not manage the target app, or has no access to the chosen project: refused, nothing created or uploaded.
- AC9: User already has 4 unfinished uploads or 500 apps: refused with the hosted-apps upload's error.
- AC10: Same send retried with the same send key after network error or double click: only one app and one version exist.
- AC11: Workspace file changes after a send: the version holds the bytes that were sent.
- AC12: Send fails after it started: unfinished version is cancelled, and a new app created by that send is removed or named in the error. A retry with the same send key also cancels that send's stale unfinished version if the server stopped mid-send.
- AC13: The hosted-applications architecture document (docs/hosted-applications/architecture.md) records the workspace as a second source of version bytes and the folder packing rules: folder contents at ZIP root, excluded files, empty folders, name-case collisions, and when limits are checked.

## Out of Scope
Any UI; an assistant tool calling the send; activation, site root and entry choice; changes to limits, scanning, validation or sharing.

## Constraints
Lands before or with chat-artifact-send-ui. Produces for it: the send operation (single file, folder with selected paths; new app or new version; send key), its refusals, and the "uploaded to the chat" flag on workspace files.

(Note from caller: Jira attachments sdlc-* belong to another story and were not used.)

---

## 2. Codebase Findings

Guides read: `.ai-run/guides/` exists (api, architecture, data, security). Paths below are under `src/codemie/`.

### Existing Implementations

**Purpose A: list workspace files and mark those the user uploaded to the chat (AC1)**
- `service/agent_workspace_service.py:384` `list_files`: DB rows (`repository.list_files`) plus virtual rows from `_get_conversation_uploaded_files` (`:860`) whose path is not shadowed by a DB row. Virtual rows are built with `checksum=""`, `size=0`, `version=0`, `workspace_id=""` (`:882-891`); they come from USER-role messages' `file_names` in `Conversation.history` (`:897-908`), skipping unsafe or source-owned blob refs.
- `rest_api/models/agent_workspace.py:112` `WorkspaceFileItemResponse` (path, mime_type, checksum, size, version, update_date). No "uploaded" field exists. `AgentWorkspaceFile` (`:37`) has no source/kind column.
- Another way uploads become rows: `sync_uploaded_files` (`:198`) persists them as references (blob_owner/blob_name stay the upload's blob; real size and sha256 computed from the blob at `:813-819`) and `create_workspace` (`:170`) calls it. So an uploaded file can be a persisted reference row (real size/checksum) or a virtual row (size 0). Persisted rows distinguish upload only by blob_owner not starting with `workspace-` (`_get_blob_owner`, `:1137`); no flag stored.
- Consumers of `list_files`/`WorkspaceFileItemResponse`: router `routers/agent_workspace.py:132-145` (GET `/v1/workspaces/{id}/files`), `codemie_tools/data_management/workspace/tools.py:113` (assistant toolkit `list_workspace_files`), `ExecuteWorkspaceScriptResponse.workspace_files` (`models/agent_workspace.py:184`), `_sync_execution_files` (`:738`), `upsert_*` returns.

**Purpose B: read the bytes of workspace files, and zip them**
- `service/workspace_archive.py:72` `build_workspace_archive` (download-all): zips every listed file in memory (`ZIP_DEFLATED`), entry name = stored path, reads bytes with mime `application/octet-stream` (`:169-187`), skips unreadable or unsafe-name files into `_SKIPPED_FILES.txt`, caps by `config.WORKSPACE_DOWNLOAD_MAX_FILES=200` / `WORKSPACE_DOWNLOAD_MAX_BYTES=104857600` (`configs/config.py:682-684`). It is the only ZIP packer for workspace files; it takes the whole workspace, not a selection, has no folder-relative paths and no case-collision handling. Consumers: `agent_workspace_service.py:619`, router download-all, tests `test_agent_workspace_service_download_archive.py`, `test_agent_workspace_download_all.py`.
- `service/agent_workspace_service.py:419` `get_file_content` / `:496` `download_file` read blob bytes; `_get_workspace_file_or_raise` (`:850`) resolves a path to a row, DB rows first (non-deleted), then virtual uploads; `repository.soft_delete_file` marks `deleted_at` (`:551`).
- Path rules: `service/file_service/workspace_path_rules.py` (`validate_relative_path`, `is_reserved_workspace_path`, `is_artifact_path`); `MAX_WORKSPACE_PATH_LENGTH`.
- Ownership: `get_workspace` (`:307`) = `repository.get_by_id_for_user(workspace_id, user.id)` + `ensure_conversation_readable` (`workspace_archive.py:156`, uses `Ability(user).can(READ, conversation)`; failure looks like missing workspace). A workspace row is per (conversation_id, user_id).

**Purpose C: create an app, begin a version, store bytes, complete, validate (AC2, AC4, AC9, AC10)**
All under `service/hosted_applications/`, exposed as `runtime.catalog` (`HostedApplicationCatalog`, `catalog.py`; mixins `UploadServiceMixin` in `uploads.py`, `ReceivingServiceMixin` in `receiving.py`, versions in `versions.py`).
- `catalog.py:416` `create_app(identity, request, key)`: `is_eligible`, `require_project_access(platform, project)` (`:85`, uses `user.has_access_to_application`), `tx.lock_quota`, `tx.operation("app.create","catalog",payload,key)` for idempotent replay, `MAX_APPLICATIONS_PER_OWNER = 500` (`:63`) counted over active apps of the creator -> `APPLICATION_LIMIT` 409. Request `AppCreate` (`rest_api/models/hosted_application_requests.py:58`: name, description, project, shared, categories; description and name normalised there).
- `uploads.py:161` `begin_version(identity, app_id, request, if_match, key)`: `tx.managed_app(lock=True)`, `tx.operation("version.create", app.id, ...)`, `check_etag(if_match,"app",...)` (If-Match mandatory, else 428), open-upload count over the creator's apps with `validation_state=="uploading"` vs `MAX_OPEN_UPLOADS = 4` (`:41`) -> `UPLOAD_CONCURRENCY_LIMIT` 409; `MAX_RETAINED_VERSIONS=100`; reserves `byte_size + expansion_bound + 6 MiB` of quota (`QUOTA_EXCEEDED` 409); version upload expires `now + 24h` (`:219`); creates a storage `Attempt` with prefix. Request `VersionCreate` (`:111`): filename (no `/`, <=255 bytes), `artifact_kind` html|zip, suffix must match (`.html/.htm` or `.zip`), `byte_size` 1..20 MiB html / 100 MiB zip, optional sha256, routing_mode/hints. A version does not change the live version (activation is a separate `select-version`/publish step).
- `receiving.py:146` `transfer(identity, app_id, version_id, generation, if_match, stream)`: takes an async byte iterator (`_bounded` wraps it with 60 s idle, 900 s total), claims the attempt, writes through `storage.writer(...).put("original", chunks, expected_size, expected_digest)`, then `_commit_receipt` (moves reserved to stored bytes). It is already source-agnostic (the `stream` is `request.stream()` only in the router).
- `uploads.py:406` `complete_version(identity, app_id, version_id, UploadComplete{generation, upload_id, sha256}, if_match, key)`: requires the stored receipt digest to match, `_validation_capacity` (2 running validations per creator), queues a `validate` Job (validator + ClamAV worker, `worker.py`).
- `versions.py:329` `version_action(..., "cancel", ...)`: cancels jobs, marks attempts `delete_requested`, sets version `canceled`; refuses accepted/canceled/rejected versions (`VALIDATION_IMMUTABLE`). Delete app: `catalog.delete` (router `DELETE /hosted-applications/{id}`, 202, If-Match + key).
- Idempotency: `repository/hosted_applications/repository.py:169` `operation()`: key must match `[A-Za-z0-9._:-]{16,128}`; keyed by (actor, action, target, HMAC key digest); payload digest mismatch -> `IDEMPOTENCY_CONFLICT`; replay body kept 24 h then `IDEMPOTENCY_EXPIRED`. Each existing step (create, begin, complete, cancel) has its own operation record.
- Transaction/identity: `repository.transaction(user, recorded_identity, write=True)` raises `AUTHENTICATION_REQUIRED` 401 when no verified identity (`:306`); `directory.require(identity)` precedes each service call.
- Consumer routes: `rest_api/routers/hosted_applications.py` (`create :333`, `begin :428`, `transfer :450`, `complete :476`, `cancel :573`), tests `tests/codemie/rest_api/routers/test_hosted_applications_router.py`.

**Purpose D: refuse at the request edge exactly as hosted-apps does (AC7)**
- `rest_api/security/hosted_applications.py`: `hosted_actor` (`:83`; external user -> `ACCOUNT_NOT_SUPPORTED` 403; identity from `request.state.hosted_identity`, None when absent/mismatched/`x-bind-key`/`user-id` header), `guard_mutation` (`:90`: duplicate critical headers, exact Content-Type, Origin in `settings.ui_origins`, Sec-Fetch headers, bearer-only otherwise -> `CSRF_REJECTED` 403 / `UNSUPPORTED_MEDIA_TYPE` 415). `routers/hosted_applications.py:73,84` `runtime()` (`FEATURE_DISABLED` 403 when `app.state.hosted_applications` absent/disabled) and `mutation()` (picks the mime by path suffix: `/cover`, `/artifact`, else JSON; calls `guard_mutation`). `HostedAPIRoute` (`hosted_apps_gateway/management.py:150`) gives hosted error shaping (`HostedApplicationError`, safe 503). `request.state.hosted_identity` is set in `core/hosted_applications/identity.py:213-230`.
- The guard is a FastAPI dependency in the hosted router only; `agent_workspace.py` router uses plain `authenticate` and `ExtendedHTTPException` 400/500 shaping (`_as_http_error`), so the workspace router has none of this.

**Purpose E: hosted-apps limits**
- `capabilities` route (`routers/hosted_applications.py:115-147`): hard-coded `html_bytes 20 MiB, zip_bytes 100 MiB, expanded_bytes 500 MiB, file_bytes 50 MiB, files 5000`. Duplicated in `VersionCreate` (20/100 MiB), `uploads.expansion_bound` (500 MiB), validator `core/hosted_applications/validation.py`. Quota: `config.HOSTED_APPS_QUOTA_BYTES` default 2 GiB, `tx.quota` (stored + reserved vs byte_limit); `GET /hosted-applications/usage`.
- Validator rules already applied to ZIP contents (`core/hosted_applications/validation.py`): case-fold path collision -> `ARCHIVE_PATH_COLLISION` (`:350`), `__MACOSX/` and `.DS_Store` handling (`:310,378`), forbidden parts/dotfiles/`.map` (`:219-222`), path canonicalisation `core/hosted_applications/paths.py` (`canonical_artifact_path`, reserved prefix).

### Decisions Already in the Code
- Convention: hosted mutations are a two-/three-call protocol (begin -> transfer -> complete), each with `Idempotency-Key` and `If-Match` etags (`protocol.py:36-46`). Upload bytes never pass through a service API taking a path; they pass an async chunk iterator (`receiving.py:146`).
- Convention: hosted services take `identity: HostedActor` (user + recorded sign-in) and open `repository.transaction(*identity, write=True)`; non-hosted services take `User`. Workspace service is synchronous (sync repository, sync file repository); hosted services are async (SQLAlchemy async sessions). The two layers use different DB sessions/transactions; no existing code calls one from the other. (`artifact_publisher.py` and `agent_workspace_service.py` do not import hosted code: grep of `hosted` in them found nothing.)
- Decision: workspace-native files shadow conversation uploads on path collision (`agent_workspace_service.py:861-866`); uploaded files are never copied (`:204`, "without copying blob content").
- Decision: uploads are recorded as chat-message `file_names` (USER role only, `:904-907`); the assistant's own published files in history are excluded.
- Decision: workspace download archive reads whole files in memory and caps at 200 files / 100 MB; hosted-apps caps at 5000 files, 100 MiB zip, 500 MiB expanded (different constants, no shared definition).
- Decision: hosted caps (4 uploads, 500 apps, 100 retained versions) are enforced inside the locked transactions, not in request models.
- Decision: the app create idempotency target is the constant `"catalog"` (`catalog.py:429`), the key is per actor+action; a replay requires the same payload digest.
- Decision: platform access to a project uses `user.has_access_to_application(project)` on the `platform_user` copy (roles from `users`/`user_projects`, not the token) (`access.py:58`).
- Stored vs needed form: workspace rows store size/checksum only when persisted; "uploaded to the chat" is derivable per path from message history (virtual rows) or blob_owner (reference rows) but is not stored as a field (see Purpose A).

### Task Statements Checked Against the Code
- "flat, path-keyed file rows per person and conversation": holds (`AgentWorkspace` unique per conversation+user, `agent_workspace.py:28`; `AgentWorkspaceFile.path`).
- "Folders exist only as path prefixes": holds (no folder table; `AgentWorkspaceFolderOwner` is skill seeding only, `:54`).
- "nothing packs workspace files into a ZIP": contradicted in part. `workspace_archive.py` packs the whole workspace for download-all; it has no selection, no folder-relative paths and is not hosted-compatible (200 files / 100 MB, adds `_SKIPPED_FILES.txt`). Nothing packs a selection.
- "Files the user uploaded appear as unpersisted rows with no size or checksum": holds for virtual rows (`:882-891`); contradicted in part: `sync_uploaded_files` and `create_workspace` persist reference rows with real size/checksum, and a persisted reference row shadows the virtual one.
- "The server side already accepts any byte stream, so a server-originated source needs only an adapter": holds for `transfer` (`receiving.py:146`, takes an async iterable). Bookkeeping around it (`begin_version`, `complete_version`) is separate calls with their own operations/etags; the adapter must also supply identity (`HostedActor`), `generation`, `if_match` etags and keys.
- "guard applied only in the hosted-apps router": holds (`routers/hosted_applications.py:84`; `guard_mutation` referenced nowhere else in `src/codemie`).
- "4 unfinished uploads per creator, expiring after 24 hours": holds (`uploads.py:41,219`). Note the count is `validation_state=="uploading"` only; a version after `complete` no longer counts.
- "500 apps per owner": holds (`catalog.py:63`).
- "Limits ... from capabilities": holds; capabilities values are literals in the router (`:140-145`), not read from settings.
- AC12 "a new app created by that send is removed": keeps existing mechanism in place: app delete is async, 202, needs If-Match and key (`routers :599`, `catalog.delete`); cancel is `version_action` (`versions.py:329`), refuses accepted/rejected/canceled.
- AC9 "refused with the hosted-apps upload's error": the errors are `UPLOAD_CONCURRENCY_LIMIT` (409) and `APPLICATION_LIMIT` (409) (`HostedApplicationError`).
- AC13 "architecture doc records ...": `docs/hosted-applications/architecture.md` (1003 lines) describes a browser source only ("Create, upload and validate", lines 267-307; "Are sizes and other checks enforced first?", `:955-964`); no workspace-source or folder-packing text (headings listed; flow diagram actor is `UI`). Doc names no packing rules yet.
- AC5 "limits checked before bytes read or stored": for HTML, `VersionCreate` already refuses by declared `byte_size`; for uploaded-to-chat files rows have `size=0`, so declared size is unknown without reading the blob (see Purpose A). Existing list shows `size` from the row; `get_file_content` computes real size only after reading (`:432-435`).

### Consumers of Changed Contracts
- `WorkspaceFileItemResponse` / `list_files` (adding an uploaded flag): `routers/agent_workspace.py:132-145`; `codemie_tools/data_management/workspace/tools.py:113` (assistant tool output); `ExecuteWorkspaceScriptResponse.workspace_files`; `upsert_binary_file`, `upsert_text_file`, `sync_uploaded_files`, `register_generated_files`, `_sync_execution_files` all return it via `from_model`. Tests: `tests/codemie/service/test_agent_workspace_*`, `tests/codemie_tools/data_management/workspace/test_agent_workspace_toolkit.py`. `generated_files_reader.py:50` calls `repository.list_files` directly (unaffected by a response-model change).
- `AgentWorkspaceFile` (if a column were considered): `repository/agent_workspace_repository.py`, migrations (`tests/codemie/migrations/test_add_agent_workspace_folder_owners.py` shows migration test convention). No new column is asserted here.
- Hosted `catalog` methods (reuse of `create_app`, `begin_version`, `transfer`, `complete_version`, `version_action`): only the hosted router calls them (`routers/hosted_applications.py`); `runtime.py:128,166` wires `catalog.storage`. Router tests `test_hosted_applications_router.py`.
- `workspace_archive.py` (if reused for ZIP packing): download-all route and `AgentWorkspaceService.build_workspace_archive`, with its audit/metric `workspace_archive_download`.

### Architecture and Layers Affected
Router (agent_workspace router, and/or hosted router) -> service (`AgentWorkspaceService` sync; hosted `HostedApplicationCatalog` async) -> repositories (`AgentWorkspaceRepository`, hosted `HostedApplicationRepository`/`HostedTransaction`, file repository `FileRepositoryFactory`, hosted object storage `storage.writer`) -> models (`AgentWorkspaceFile`, hosted `HostedApplications/Versions/Operations/StorageAttempts`). Docs layer: `docs/hosted-applications/architecture.md`.

### Integration Points
- Workspace service -> hosted catalog: none today. Hosted runtime instance is on `request.app.state.hosted_applications` (`routers:73-77`), not a module singleton; `AgentWorkspaceService` is a module-level singleton in its router (`:50`).
- Verified sign-in lives on `request.state`, set by hosted identity middleware (`identity.py`); any caller outside a request has no `HostedActor`.
- Conversation access: `Conversation.find_owner_ref`, `Ability(user).can(Action.READ, conversation)`.
- Validator service (`HOSTED_APPS_VALIDATOR_URL`) and ClamAV via the validation worker, started by the complete step.

### Patterns and Conventions
- Hosted errors: `HostedApplicationError(code, message, status)`; workspace errors: `ValidationException` -> 400 `ExtendedHTTPException`.
- Idempotent mutation: `tx.operation(action, target, payload, key, app_id=)` then `tx.finish(op, response, status)`.
- Locks: quota row then app row (`managed_app(lock=True)`); doc section "Lock order" `architecture.md:649`.
- Routers: thin; services hold logic (`.ai-run/guides/api/rest-api-patterns.md`, `architecture/layered-architecture.md`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/` present; P0 guides named by AGENTS.md: `api/rest-api-patterns.md`, `api/endpoint-conventions.md`, `architecture/layered-architecture.md`, `architecture/service-layer-patterns.md`, `data/*`, `development/security-patterns.md`. No guide named for hosted applications or workspaces.
- `docs/hosted-applications/architecture.md`: sections Decisions, Backend components, Data model, Flows (create/upload/validate), Lock order, Security boundaries (CSRF row `:758`), Background processing, Configuration, "Are sizes and other checks enforced first?". Operations table `:204` (idempotency 24 h replay, audit 180 days).

### Architectural Decisions
- Architecture doc "Decisions" (`:24`) and security boundaries; no ADR directory searched beyond `docs/`.

### Derived Conventions
- See Section 2 "Patterns and Conventions".

---

## 4. Testing Landscape

### Existing Coverage
- Workspace: `tests/codemie/service/test_agent_workspace_*` (glob, missing_blobs, skill_rows, run_files, artifacts, conversation_access, download_archive, reserved_paths, script_run, tool_calling), `tests/codemie/repository/test_agent_workspace_repository.py`, `tests/codemie/rest_api/routers/test_agent_workspace_download_all.py`, toolkit test.
- Hosted: `tests/codemie/rest_api/routers/test_hosted_applications_router.py`; other hosted tests exist under `tests/` (not enumerated beyond router; globbed pattern matched only this file by name).

### Testing Framework and Patterns
- pytest 8.4 (pytest.ini), conventions in `.ai-run/guides/testing/*`; AGENTS.md: write/run tests only when asked.

### Coverage Gaps
- No tests for any workspace -> hosted flow (none exists). `workspace_archive` has no selection-based or hosted-compatible test.

---

## 5. Configuration and Environment

### Environment Variables
- `HOSTED_APPS_QUOTA_BYTES` (2 GiB default), `HOSTED_APPS_STORAGE_DIR/_BUCKET`, `HOSTED_APPS_CREDENTIAL_SECRET` (idempotency HMAC), `HOSTED_APPS_VALIDATOR_URL/_KEY`, `HOSTED_APPS_CONTENT_DOMAIN` (`configs/config.py:103-124`); `WORKSPACE_DOWNLOAD_MAX_FILES` (200) and `WORKSPACE_DOWNLOAD_MAX_BYTES` (100 MB) (`:682-684`).

### Configuration Files
- `core/hosted_applications/settings.py` (`HostedSettings`: `enabled`, `ui_origins`, `launch_policy()`).

### Feature Flags and Deployment Concerns
- Hosted feature on/off via `settings.enabled`, surfaced as `FEATURE_DISABLED` 403 (`routers:73-77`). Ingress timeouts must cover 900 s uploads (`receiving.py:35` comment).

---

## 6. Risk Indicators

- Two service layers with different execution models: sync `AgentWorkspaceService` and async hosted catalog; no existing bridge between them. Where the send operation lives determines which request-guard and error-shaping applies (workspace router has none of `guard_mutation`/`hosted_actor`/`HostedAPIRoute`).
- The hosted flow is three separately idempotent, separately committed transactions (create, begin, transfer, complete); no existing single-transaction send, so AC10/AC12 (single send key, cleanup of partial state, stale unfinished version on retry) have no existing mechanism; cancel and app delete have constraints (`VALIDATION_IMMUTABLE`, If-Match, 202 async) (`versions.py:347`, router `:599`). Speculative: a send key would need mapping onto several hosted operation keys or a new record.
- "Uploaded to the chat" is not stored on `AgentWorkspaceFile` or in `WorkspaceFileItemResponse`; both virtual and reference rows exist (Purpose A). Speculative: the flag may need derivation from history/blob_owner or a stored value.
- AC5 "real bytes" for uploaded files: virtual rows have size 0 and no checksum (`:882-891`), so size must come from the blob read; hosted `begin_version` requires `byte_size` and optional sha256 up front (`VersionCreate`), and for ZIP the packed size is only known after packing (in-memory packing precedent: `workspace_archive.py`, whole workspace bytes in memory).
- Hosted limits are duplicated literals (capabilities route, `VersionCreate`, `expansion_bound`, validator); no single shared constant to check from the workspace side. Workspace and hosted ZIP rules differ (200 vs 5000 files; `_SKIPPED_FILES.txt`; validator forbids dotfiles, `.map`, forbidden names, case-fold collisions) so a workspace file the validator would reject can pass an early size check.
- The task's "keeps `workspace_archive` in place" is not stated; the archive module remains a separate packer for download-all (consumers: download-all route, tests above), the send's packing rules are new (AC13) and the architecture doc has no workspace section.
- AC7: guard checks are in `routers/hosted_applications.py` (`runtime`, `mutation`) and depend on exact Content-Type per path suffix (`/artifact`, `/cover`, else JSON), so a new endpoint's media type must fit that function or `guard_mutation(mime=...)`.
- Concurrency: two sends sharing a creator quota row are serialised by `lock_quota`; workspace file edits between read and complete (AC11) are not locked by any existing workspace mechanism (`_upsert_workspace_file_content` increments `version`, overwrites the blob at the same name `write_file`, no versioned blob).
- `AgentWorkspaceFile` blob for workspace-native files is keyed by path (`blob_name=normalized_path`, owner `workspace-<id>`): an overwrite replaces the stored object, so reading after metadata check is a race window (relevant to AC11).
- Test coverage: no tests for cross-service flow; a migration (if a column is added) has precedent in `tests/codemie/migrations/`.

---

## 7. Summary for Complexity Assessment

Layers: REST router(s), the sync workspace service, the async hosted catalog service/repository/storage, workspace and hosted models, and one architecture doc. Existing code already provides every hosted step (create_app, begin_version, byte-stream `transfer`, complete_version, cancel), the idempotency, quota, limit and ownership checks, and the validator pipeline; workspace side provides ownership checks, file reads and a whole-workspace in-memory zip. What does not exist: any call from workspace to hosted code, a selection/folder ZIP packer, an "uploaded to chat" flag on file listings, a single send key spanning hosted's separate create/begin/transfer/complete operations, and a send-time cleanup path (cancel exists; app removal is async delete with If-Match).

Technical novelty is moderate: the pieces compose from existing patterns but cross the sync/async and workspace/hosted boundary for the first time, and the hosted request guard and identity are bound to the hosted router and the incoming request. Doc work (AC13) is plain prose in `docs/hosted-applications/architecture.md`.

Test posture: both areas have strong unit and router tests to copy from; nothing covers a combined flow. Key risks: idempotency/cleanup spanning multiple hosted transactions, size/limit knowledge for chat-uploaded rows (size 0), duplicated literal limits, the overwrite race for AC11, and where the guard/identity applies.

---

## 8. External References

None named by the task.
