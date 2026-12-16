# Workspace artifact send to hosted applications (backend) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** Let a user send a chat-workspace file, folder or root into hosted applications as a new app or a new version, and flag chat-uploaded files in the workspace listing.

**Architecture:** One new endpoint in the hosted router so the hosted guards, identity and error shaping apply unchanged. It calls a new async orchestrator that snapshots the workspace bytes (sync workspace service, in a threadpool), then runs hosted's existing create_app, begin_version, transfer and complete_version, with cancel/delete on failure.

**Tech Stack:** FastAPI, SQLModel, async SQLAlchemy (hosted), pytest. Backend only; UI is EPMCDME-17251. Commit per task using the repository's existing convention. Plan guides: `.ai-run/guides/api/rest-api-patterns.md`, `architecture/service-layer-patterns.md`, `testing/testing-patterns.md`.

**Spec:** none; requirements are Jira EPMCDME-17250, research in `technical-analysis.md`.

## Acceptance criteria

(Requirements arrived inline; the Jira criteria AC1-AC13 apply as written.)
- Listing marks chat-uploaded files (AC1). Single .html/.htm send creates app + first version with the file's bytes, enters validation (AC2).
- Folder/root send with explicit paths gives one ZIP of exactly those files, folder-relative (AC3); bad paths refused.
- New-version send leaves live version unchanged (AC4).
- Limit/quota refusals precede reading/storing, naming the limit; chat uploads checked on real bytes (AC5).
- Empty selection, non-HTML file, .zip refused with nothing created (AC6).
- Hosted guard/identity/feature refusals identical to hosted upload (AC7); ownership/manager/project refusals create nothing (AC8); 4 open uploads / 500 apps give hosted's errors (AC9).
- Same send key gives one app and one version (AC10); version holds sent bytes (AC11); failure cancels version and removes or names the new app; retry cancels stale version (AC12).
- Architecture doc updated (AC13).

## Global Constraints

- Limits (unchanged, from hosted capabilities): html 20 MiB, zip 100 MiB, expanded 500 MiB, per file 50 MiB, 5000 files; 4 open uploads; 500 apps; quota `HOSTED_APPS_QUOTA_BYTES`.
- Idempotency-Key matches `[A-Za-z0-9._:-]{16,128}`. No changes to limits, scanning, validation, sharing.
- Do not modify `workspace_archive.py` behaviour (download-all keeps its rules).

## Review Focus

- Folder path that is a prefix-lookalike (`docs` vs `docs2/x`): refused as outside the folder.
- Files differing only by case in the selection: refused, nothing created.
- Selection where every file is excluded (only `.DS_Store`): refused as empty.
- Workspace file overwritten between listing and send: version holds bytes read at send start.
- Same send key with a different body: hosted `IDEMPOTENCY_CONFLICT`, not a second app.

## Assumptions recorded

1. **Endpoint location:** `POST /v1/hosted-applications/workspace-sends` in `rest_api/routers/hosted_applications.py`, JSON body, `Depends(mutation)` + `hosted_actor` + `directory.require`. Refusals (feature off, external account, no verified sign-in, CSRF) are then identical to hosted upload by construction. Workspace router untouched.
2. **Send key:** the request `Idempotency-Key`. Hosted step keys are derived deterministically: `ws:<sha256(key + ":" + step)[:48]>` for steps `app`, `begin`, `complete`, `cancel`. A replay re-enters each step and gets recorded results; a changed body hits hosted's payload digest conflict.
3. **Cleanup:** on failure after begin, cancel the version (`version_action(... "cancel" ...)`). If this send created the app, call `catalog.delete`; if that fails, the error names the app id. On retry with the same key, if the replayed `begin` version is still `uploading` and not complete, cancel it (stale) and begin again with step `begin2`. A retry after success replays everything and returns the same app and version.
4. **Snapshot (AC11):** all bytes are read once into memory before `begin_version`; the ZIP (or the html bytes) and its sha256 are built from that buffer and the same buffer is streamed to `transfer`. Bounded by limits (at most 100 MiB).
5. **Packing:** new module, separate from `workspace_archive.py`. Rules: entries are folder-relative (root = workspace root), contents at ZIP root, no wrapper folder; excluded silently and reported in the response: soft-deleted rows, reserved workspace paths, `__MACOSX/`, `.DS_Store`, dotfile path segments, `*.map` (what the validator would reject); empty folders are not represented; names colliding case-insensitively are refused; deterministic order and timestamps; deflate.
6. **Limits:** checked from row metadata (size, count, sum) before any read. Chat-uploaded rows have size 0 or no checksum, so they are read with a cap of `file_bytes + 1`, and the real size is checked before begin/store. Quota and open-upload/app-count limits are enforced by hosted `begin_version`/`create_app` before bytes are transferred.
7. **New-version etag:** the server loads the app's current etag itself for `If-Match`; manager check comes from `managed_app`.

## Tasks

### Task 1: "Uploaded to the chat" flag on workspace files

**Files:** Modify `src/codemie/rest_api/models/agent_workspace.py:112` (add `uploaded_to_chat: bool = False` to `WorkspaceFileItemResponse`; `from_model` accepts it), `src/codemie/service/agent_workspace_service.py:384,860-891` (set True for virtual upload rows and for persisted rows whose blob owner does not start with `workspace-`, see `_get_blob_owner` `:1137`). Test: `tests/codemie/service/test_agent_workspace_list_uploaded_flag.py`.

**Interfaces:** Produces `WorkspaceFileItemResponse.uploaded_to_chat: bool`. No DB column or migration; existing consumers (toolkit, script response) get the extra field with default False.

- [ ] Test-first: yes — failing test: list for a conversation with one chat upload (virtual), one synced reference row and one workspace-written file returns True, True, False.
- [ ] Implement; run `tests/codemie/service/test_agent_workspace_*` and toolkit test for regressions.

### Task 2: Workspace snapshot and packer

**Files:** Create `src/codemie/service/workspace_send/__init__.py`, `src/codemie/service/workspace_send/packer.py`, `src/codemie/service/workspace_send/snapshot.py`. Modify `src/codemie/service/agent_workspace_service.py` (add method delegating to snapshot). Tests: `tests/codemie/service/workspace_send/test_packer.py`, `test_snapshot.py`.

**Interfaces:**
- Produces `class SendSelection(BaseModel)`: `conversation_id: str`, `mode: Literal["file","folder"]`, `folder: str = ""`, `paths: list[str]`.
- Produces `@dataclass class WorkspaceSnapshot`: `filename: str`, `artifact_kind: Literal["html","zip"]`, `data: bytes`, `sha256: str`, `excluded: list[str]`.
- Produces `AgentWorkspaceService.snapshot_for_send(user: User, selection: SendSelection) -> WorkspaceSnapshot` (sync) raising `ValidationException` for refusals; the orchestrator maps to hosted errors (Task 3).
- Produces `pack_zip(entries: list[tuple[str, bytes]]) -> bytes` in `packer.py` and `select_entries(rows, folder, paths) -> (kept, excluded)`.

- [ ] Test-first: yes — failing tests: single `.html` gives kind html with exact bytes; `.zip` file, `.txt` file and empty `paths` refused; folder send yields a ZIP whose names equal the selected paths minus the folder prefix; `../x`, `docs2/x` for folder `docs`, deleted file and unknown path refused; case-collision refused; `.DS_Store`/`__MACOSX/`/`.map`/dotfiles excluded and listed; all-excluded refused; over-limit metadata (file >50 MiB, >5000 files, expanded >500 MiB, zip >100 MiB, html >20 MiB) refused naming the limit with no blob read (assert read mock not called); chat-upload row of size 0 is read capped and refused by real size; non-owner of conversation refused as missing workspace; file overwritten after snapshot does not change `data`.
- [ ] Implement using `get_workspace` + `ensure_conversation_readable`, `validate_relative_path`, `is_reserved_workspace_path`, and the existing blob read path (`get_file_content`/`_get_workspace_file_or_raise`); limits as named constants in `snapshot.py` with a test asserting they equal the capabilities route literals.

### Task 3: Send orchestrator

**Files:** Create `src/codemie/service/hosted_applications/workspace_send.py`. Test: `tests/codemie/service/hosted_applications/test_workspace_send.py`.

**Interfaces:**
- Consumes `WorkspaceSnapshot`, `HostedActor`, `HostedApplicationCatalog` (`create_app`, `begin_version`, `transfer`, `complete_version`, `version_action`, `delete`).
- Produces `async def send_snapshot(catalog, identity: HostedActor, snapshot: WorkspaceSnapshot, target: NewApp | ExistingApp, send_key: str) -> SendResult` where `SendResult` has `app_id, name, version_id, validation_state`; `NewApp` wraps `AppCreate`, `ExistingApp` has `app_id: UUID`. Step keys per Assumption 2.

- [ ] Test-first: yes — failing tests with a fake/real in-memory catalog: new app + version created once and `complete` queued; existing app gains a version and live version id unchanged; non-manager and no-project-access refused with nothing created; 4 open uploads gives `UPLOAD_CONCURRENCY_LIMIT`, 500 apps gives `APPLICATION_LIMIT`; same key twice yields one app, one version; failure in `transfer` cancels the version and deletes the new app; failure of delete raises error naming the app id; retry with same key after an interrupted send cancels the stale uploading version then completes.
- [ ] Implement; the snapshot bytes stream to `transfer` as an async chunk iterator; `byte_size` and `sha256` come from the snapshot.

### Task 4: Endpoint

**Files:** Modify `src/codemie/rest_api/routers/hosted_applications.py` (new route after `begin`), `src/codemie/rest_api/models/hosted_application_requests.py` (request/response models `WorkspaceSendRequest`: `conversation_id`, `mode`, `folder`, `paths`, `app_id | new_app: AppCreate`; response with `excluded: list[str]`). Test: `tests/codemie/rest_api/routers/test_hosted_applications_workspace_send.py`.

**Interfaces:** Consumes Tasks 2-3. Route runs `snapshot_for_send` via `run_in_threadpool`, requires `Idempotency-Key` header, returns `reply(result, 201)` with the app named.

- [ ] Test-first: yes — failing tests: feature off gives 403 `FEATURE_DISABLED`; external account gives `ACCOUNT_NOT_SUPPORTED`; missing verified identity gives 401; cross-site Origin gives `CSRF_REJECTED`; wrong Content-Type gives 415 (each identical to the begin route's response and nothing created); non-owner conversation refused; success returns app id and name; missing Idempotency-Key refused as hosted refuses it.
- [ ] Implement; map snapshot `ValidationException` to `HostedApplicationError` with the limit named, via the HostedAPIRoute shaping.

### Task 5: Architecture document

**Files:** Modify `docs/hosted-applications/architecture.md` (new subsection near "Create, upload and validate", `:267-307`, and a line in the checks-order section `:955-964`).

**Test-first: no — documentation only.**

- [ ] Record: workspace as a second source of version bytes (server-originated, same begin/transfer/complete and validation as browser); the send key to step-key mapping and cleanup rules; packing rules (folder contents at ZIP root, excluded files, empty folders omitted, case collisions refused, deterministic output); when limits are checked (metadata before read, real bytes for chat uploads, quota at begin).

## Self-review

- Coverage: AC1 T1; AC2-AC6, AC11 T2; AC4, AC9, AC10, AC12 T3; AC7, AC8 T4; AC13 T5.
- negative-constraints: no UI (none planned); no assistant tool; no change to limits/scanning/validation/sharing (limits only mirrored in constants with a parity test, nothing in hosted edited except the new route); activation untouched (version not selected or published).
