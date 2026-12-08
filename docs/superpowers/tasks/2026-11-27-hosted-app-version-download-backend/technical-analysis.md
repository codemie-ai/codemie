# Technical Research

**Task**: hosted apps version download original
**Generated**: 2026-11-27
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-17888 "Hosted-app version download: backend endpoint", backend part of parent EPMCDME-17228.

### Context
- The backend keeps the original uploaded file (HTML or ZIP) of every retained version at the attempt prefix `.../original`, with its original file name. Accepted versions (10 newest by default) and rejected, failed or canceled ones (30 days) are retained; a version blocked by a security finding loses its served files but keeps the original.
- No route returns the original today, in the UI or the API.
- Owners and app managers are already distinguished from readers (project members, shared users, marketplace viewers) by the hosted catalog's manage check.

### Story
As an owner or manager of a hosted app, I want to download the original file of any version that passed validation so that I can change it and upload it as a new version.

### Background
Today nobody can get an app's files back after upload. The UI (version-download-ui), both SDKs and CodeMie Code (sdk-cli-*) will all download through this one endpoint.

### Acceptance Criteria
- AC1: Given the owner or a manager of an app, when they request a version that passed validation, live or not, then they receive its original uploaded file with its original file name and type. (parent AC9, AC10)
- AC2: Given an app with a live version, when its owner or a manager requests the live version without naming one, then they receive the live version's original. (parent AC9, D19)
- AC3 (negative): Given a user who can open the app but not update it (project member who is not a project admin, shared user, marketplace viewer), when they request any version's file, then the request is refused and no bytes are sent. (parent AC17, D9, D20)
- AC4 (negative): Given a version blocked by a security finding, failed validation or canceled, when anyone requests its file, then the request is refused. (parent AC17a, D21)
- AC5 (negative): Given the feature is off, the user is external, or the app or version does not exist or is not visible to the user, when they request a download, then the request is refused with the same kind of error the other hosted routes give.

### Out of Scope
- NG1: The UI buttons. NG2: SDK and CodeMie Code clients. NG3: Download for readers and of served files.

### Decisions
- D1: Who downloads, and what -> owners and managers; the original upload of versions that passed validation only.
- D2: Suspended or quarantined apps -> follow the platform's existing rule for managers on such apps; the spec settles it.

### Constraints
- Independent of sdk-cli-backend-sso; lands first. UI and SDK depend on it.
- The endpoint is a read; it streams the stored object and does not load it whole into memory (up to 100 MiB).
- Note: the UI story also expects a per-version "downloadable" flag from the server in the version list (UI decision D2: the server's per-version flag decides what is downloadable; blocked, failed, canceled, rejected, not-yet-accepted versions are not downloadable). Research whether the version list response already carries something usable or needs a new field.

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: manager-only access to an app's versions**
- `src/codemie/repository/hosted_applications/repository.py:111` `HostedTransaction.managed_app(app_id, user, states=("active",), action=WRITE)`: returns the app only if `access.manageable` (`core/hosted_applications/access.py:230`) holds, else `not_found()` 404 `NOT_FOUND` (`repository.py:47`). Manager = creator, project admin of the app's project, or platform admin/maintainer, and an eligible (non-external, active) user, read from `users`/`user_projects`. Named grants never admit (`MANAGER_GRANT_ACTIONS` empty, `access.py:45`). Not gated on `security_state`, so a manager passes while the app is suspended.
- Used by every owner-side version route: `list_versions`, `validation_report` (`service/hosted_applications/versions.py:114,190`), `get_version` (`uploads.py:261`), configure/cancel/retry. They all start with `await self.directory.require(identity)`.
- Readers vs managers: `readable` (`access.py:258`) and `list_scope`/`get_app` (`catalog.py:93,469`) distinguish them; `can_manage` is in `projections.py:28`.
- Reader-facing 403 vs 404 split exists only for sharing (`catalog.py:621` `_sharing_app`: a reader gets 403 `ACCESS_DENIED`, a non-reader 404). Version routes give a manager-only 404 to everyone else.

**Purpose B: the stored original of a version**
- Written in `service/hosted_applications/receiving.py:164` as `writer.put("original", ...)` under the upload attempt's `prefix`. Read internally by the validation worker: `worker.py:387` `self.storage.read_range(source["prefix"] + "/original", 0, source["confirmed_bytes"] - 1)`.
- Locating it: `Version.source_attempt_id` -> `HostedApplicationStorageAttempts` (`rest_api/models/hosted_application.py:288`, `kind='upload'`, `prefix`, `provider`, `namespace`, `state`, `confirmed_bytes`, `receipt_digest`). `uploads.py:101` `_attempt(tx, version)` loads it and already checks `provider == storage.provider` and `storage.owns_namespace(namespace)` (503 `STORAGE_UNAVAILABLE` otherwise).
- File name and type: `Version.original_filename` (String 255, set from `request.filename` at `uploads.py:211`) and `Version.artifact_kind` in `('html','zip')`. No stored MIME type; type is derivable from `artifact_kind` only.
- Streaming reader: `repository/hosted_applications/object_storage.py:379` `HostedObjectStorage.read_range(key, start, end)` is an async generator, one GET per `WINDOW_BYTES` window, raises 503 `CONTENT_UNAVAILABLE` if a window is short (never serves a truncated body). `fingerprint(key)` (`:358`) gives size. `read_small` (`:369`) is whole-object and bounded by `maximum`.
- Integrity data to hand: `attempt.confirmed_bytes`, `attempt.receipt_digest`, `version.artifact_digest` (set once accepted), `expected_bytes`.

**Purpose C: which versions "passed validation" / are downloadable**
- `catalog.py:291` `_eligible_versions` / `:375` `_eligible_version`: joins version, validate job, source attempt, accepted output attempt and requires `validation_state='accepted'`, `security_state='clear'`, `upload_state='completed'`, job passed, digests matching, source attempt `state='stored'` with `receipt_digest == artifact_digest` and `confirmed_bytes == expected_bytes`, namespace/provider ownership, current policy. It requires the validation OUTPUT attempt to be stored too, which is stronger than what the original needs.
- Version-list projection `uploads.py:283` `_version_projection` already returns, per version: `filename`, `artifact_kind`, `expected_bytes`, `validation_state`, `security_state`, `can_preview` (= eligible), `can_activate` (= eligible and not suspension-refused). Single source for both `get_version` and `list_versions` (`versions.py:173`). There is no `can_download`/`downloadable` key anywhere in `src/` (grep `can_download` hits only the unrelated file-service rule).
- Retirement: `retention.py:65` `retire_version` sets `validation_state='canceled'`, `security_state='blocked'` and queues `delete_requested` on all attempts of the version (so its original is deleted). `worker.py:693-696` sets `security_state='blocked'` on `ARTIFACT_REJECTION_CODES` findings but only marks the validation output `delete_requested` (source/original stays) and sets `validation_state` to `rejected` or `failed`. Retention of rejected: `retention.py:112` `rejected_days=30`.

**Purpose D: live version without naming one (AC2)**
- `App.active_version_id` (live) vs `App.selected_version_id` (managers' working version); managers' catalog cards use `selected_version_id` (`catalog.py:395`). `launch.py` `purpose="owner_preview"|"published_view"` takes optional `version_id` (`routers/hosted_applications.py:58`). Not read in detail here: how launch resolves "no version named".

**Purpose E: a download-style streamed response on the management host**
- Closest precedent: `GET /v1/hosted-applications/{app_id}/thumbnail` (`routers/hosted_applications.py:358`): runs live authorization first, returns a plain `Response` with `Cache-Control: private, no-store`, `X-Content-Type-Options: nosniff`, restrictive `Content-Security-Policy`, `Content-Disposition: inline; filename="application-preview"`. It is a small body, not streamed. No `StreamingResponse` or `attachment` Content-Disposition exists in `src/codemie/**hosted**` (grep found none).
- The content gateway (`hosted_apps_gateway/content.py`) serves files on a separate host; not a management route.

**Other touched code**
- `src/codemie/rest_api/routers/hosted_applications.py`: router, `route_class=HostedAPIRoute`, `runtime()` dependency (`:74`, 403 `FEATURE_DISABLED` when off), `hosted_actor` dependency, `reply()` JSON helper (`:104`). Read routes depend on `runtime`; mutation routes on `mutation` (`guard_mutation`: CSRF/mime/body-size guard).
- `src/codemie/hosted_apps_gateway/management.py`: `HostedAPIRoute` wraps hosted errors into `{"error":{"message","details":{"code"}}}` JSON with `Cache-Control: no-store`; `_BOUNDED_PREFIXES`/`_STREAMED_ARTIFACT` regexes (`:33-35`) bound request bodies for `/v1/hosted-applications/`.
- `src/codemie/service/hosted_applications/runtime.py`: builds `value.catalog`, `value.storage` wiring (not read in detail).

### Decisions Already in the Code

- Manager gate for version-level reads: `managed_app` returning 404 (never 403) to non-managers; `.../versions*` read routes use it (`versions.py:124,195`, `uploads.py:264`). Alternative: the sharing 403/404 split (`catalog.py:621`). Reason recorded: none found for versions.
- Suspension: only `SUSPEND_GATED_ACTIONS = {activate, publish, share_on, move}` are refused on a suspended app (`access.py:41`); `refuses()` raises on an action not in that set (`_gated`, `access.py:93`). Managers read the app while suspended (`catalog.py:96` comment, `readable`). Viewers are excluded while suspended (`_viewer`, `access.py:221`). Version read routes (`list_versions`, `get_version`, `validation_report`) have no suspension check. Quarantine is not a state in the code: `security_state IN ('clear','suspended')` on apps (`hosted_application.py:70`), `('clear','blocked')` on versions (`:174`).
- App lifecycle: `managed_app` defaults `states=("active",)`, so purging/purged apps 404.
- Errors: `HostedApplicationError(code, message, status)` (`core/hosted_applications/errors.py`); feature off = 403 `FEATURE_DISABLED`; external or unknown account = `directory.require` / `account_not_supported`; not visible = 404 `NOT_FOUND`; storage trouble = 503 `CONTENT_UNAVAILABLE` / `STORAGE_UNAVAILABLE` / `UPLOAD_UNAVAILABLE`.
- Read routes use a `repository.transaction(*identity)` (read, not write) and release it before streaming only where the code does so; `validation_report` reads DB state in the transaction and storage after it (`versions.py:194-198`), the convention for storage reads that should not hold a pool connection (hosted pool checkout timeout 2.0 s, `catalog.py:72` comment).
- Data direction: the original's key is computed as `attempt.prefix + "/original"` (no stored key column); size is `attempt.confirmed_bytes`.
- Version routes are not cached: `reply()` sets `Cache-Control: no-store`.
- Router guard baselines pin routes: `tests/codemie/rest_api/router_guards/baselines/openapi.json` and `route_precedence.json` (6 `hosted-applications` entries) list existing routes; a new route changes them.

### Task Statements Checked Against the Code

- "original at attempt prefix `.../original` with its original file name": holds (`receiving.py:165`, `uploads.py:211`, `worker.py:387`).
- "Accepted 10 newest by default; rejected/failed/canceled 30 days": partly verified: 30 days `retention.py:112` (`rejected_days`); the 10-newest default for accepted was not located in this pass. Also `MAX_RETAINED_VERSIONS` (`uploads.py:203`) caps total rows.
- "Blocked version loses its served files but keeps the original": holds for scanner-blocked (`worker.py:692-696`: only the validation output attempt is `delete_requested`). Contradicted for `retire_version` (`retention.py:79-89`): blocked AND all attempts of the version, original included, queued for deletion.
- "No route returns the original today": holds (no route or `/original` reader outside `worker.py:387`).
- "Owners and app managers are distinguished by the hosted catalog's manage check": holds (`manageable`, `managed_app`, `can_manage`).
- AC4 "blocked, failed or canceled refused": the existing eligibility definition (`catalog.py:328-338`) already excludes all of these plus `rejected`, `uploading`, `queued`, `validating`, `awaiting_configuration`. A reachable state the story does not name: an accepted version whose later `security_state` flips to blocked via `retire_version`.
- AC3 "project member who is not a project admin, shared user, marketplace viewer refused": holds under `managed_app` (404 for them; the story says "refused", no status named).
- AC5 "same kind of error as other hosted routes": holds (see Decisions: 403 `FEATURE_DISABLED`, 404 `NOT_FOUND`).
- "UI D2: version list carries per-version flag": contradicted that one exists: `_version_projection` has `can_preview`/`can_activate`, no download flag. `can_preview` equals `eligible`, which also requires the validation output attempt; the list route returns it per version (`versions.py:178`).
- D2 "suspended or quarantined apps follow the platform's existing rule for managers": the existing rule is that managers still reach the app and read-side version routes while suspended; only the four gated actions refuse. "Quarantined" has no state of its own in the code (searched `quarantin` in model/access files). Unverified for "quarantined".
- "Streams, does not load whole (up to 100 MiB)": `zip_bytes` limit 100 MiB (`routers/hosted_applications.py:149`); `read_range` streams in windows. Holds as a capability; no existing response streams a body.

### Consumers of Changed Contracts

- If the per-version flag is added to `_version_projection`: consumers are `get_version` (`uploads.py:281`), `list_versions` (`versions.py:174`), and the begin-version projection `_begin_projection` (`uploads.py:256`, not read; may build a different shape). Tests: `tests/codemie/service/hosted_applications/test_uploads.py`, `test_version_messages.py`, `test_activation.py`, `test_catalog.py`, `test_projections.py` (not opened). OpenAPI baseline `tests/codemie/rest_api/router_guards/baselines/openapi.json` lists the routes.
- New route under `/v1/hosted-applications/{app_id}/versions/...`: affects `route_precedence.json` and `openapi.json` baselines and `_BOUNDED_PREFIXES` handling in `management.py`; the `{version_id}`-less "live" form must not collide with `/versions/{version_id}` or `/versions` ordering (FastAPI first-match).
- `HostedAPIRoute` error wrapper (`management.py`) formats errors raised before the response starts; errors after a streaming response has begun are not covered by it (existing code has no streaming precedent).
- Retention/sweep (`retention.py`, `sweep.py`, `retry.py`) delete the original: a download concurrent with `delete_requested` of the attempt gets `read_range` 503 `CONTENT_UNAVAILABLE` or a short window.

### Architecture and Layers Affected

- REST router (`rest_api/routers/hosted_applications.py`) -> catalog service mixins (`service/hosted_applications/{uploads,versions}.py`, `HostedApplicationCatalog`) -> repository transaction (`managed_app`) and `HostedObjectStorage` (`repository/hosted_applications/object_storage.py`, backends filesystem/S3/GCS). Models in `rest_api/models/hosted_application.py`. No new table fields are needed to find the original (version row + source attempt exist); see Risk Indicators for speculation.

### Integration Points

- Storage backends: `filesystem.py`, `s3_backend.py`, `gcs_backend.py` implement `ObjectOps.get_range` (`object_storage.py:133`).
- Account directory: `HostedApplicationDirectory.require` (`service/hosted_applications/directory.py`) for external/unknown users.
- Hosted identity seam: `hosted_actor` / `hosted_identity` (`rest_api/security/hosted_applications.py`), logout cutoff applied at transaction open.

### Patterns and Conventions

- Router functions are thin; service methods take `(identity, app_id, ...)`, call `directory.require`, open `repository.transaction(*identity)`, use `managed_app`, then return dicts that the router wraps with `reply()`.
- Every hosted route returns hosted-shaped JSON errors via `HostedAPIRoute`; responses carry `Cache-Control: no-store` (or `private, no-store`).
- Thumbnail route is the pattern for per-resource binary responses with security headers (`nosniff`, CSP, Content-Disposition).
- Files carry the Apache license header; ruff rules in `.ai-run/guides/quality-gates.md`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/` exists (AGENTS.md index). No hosted-applications guide found by glob (`*hosted*`). Relevant general guides: `api/rest-api-patterns.md`, `api/endpoint-conventions.md`, `development/error-handling.md`, `development/security-patterns.md`, `testing/testing-api-patterns.md`. Not read in this pass.

### Architectural Decisions
- Inline recorded decisions in code: suspend gating (`access.py:41`), `MANAGER_GRANT_ACTIONS` comment (view-only grants, D9), "No moderation scope (S-28)" (`catalog.py:65`), eligibility "one code policy permits preview and activation alike" (`uploads.py:267`).

### Derived Conventions
- See Patterns above. No design doc for hosted apps found under `docs/` in this pass.

---

## 4. Testing Landscape

### Existing Coverage
- Router: `tests/codemie/rest_api/routers/test_hosted_applications_router.py`, `test_hosted_thumbnail_route.py` (monkeypatched service, asserts header behavior after authorization).
- Service: `tests/codemie/service/hosted_applications/` has `test_uploads.py`, `test_catalog.py`, `test_access_matrix.py`, `test_activation.py`, `test_retention.py`, `test_worker.py`, `test_storage_contract.py`, `test_version_messages.py`, `test_projections.py`, `test_transaction.py`, `test_query_plans.py`, `test_schema_parity.py`; fakes in `storage_fakes.py`; `conftest.py`.
- Core: `tests/codemie/core/hosted_applications/test_access.py`.

### Testing Framework and Patterns
- pytest (async tests), monkeypatched services for router tests, `storage_fakes.py` for storage, Postgres-backed tests for SQL (`test_share_links_pg.py`). `test_access_matrix.py` likely a role/state matrix to extend (not opened).

### Coverage Gaps
- No test touches the stored original being read outside the worker; no streaming-response test precedent; no `can_download`-like flag tests.

---

## 5. Configuration and Environment

### Environment Variables
- Feature switch: `request.app.state.hosted_applications.settings.enabled` (`routers/hosted_applications.py:76`); `config.ENABLE_USER_MANAGEMENT` for share routes only. Hosted settings class under `core/hosted_applications` (`test_settings.py`); individual variable names not enumerated here.

### Configuration Files
- Retention windows are constructor defaults in `retention.py:~110` (`rejected_days=30`, `audit_days=180`); accepted-version count not located.

### Feature Flags and Deployment Concerns
- Management host only (`HostedAPIRoute`, "trusted management host"); content gateway on a separate host. Deployment manifests tested in `tests/codemie/core/hosted_applications/test_deployment_manifests.py`.

---

## 6. Risk Indicators

- Speculative: the download needs its own eligibility definition. `_eligible_versions` (`catalog.py:291`) requires the validation output attempt stored and policy permit; the original only needs the source attempt stored. A scanner-blocked version keeps its original but fails `security_state='clear'`. Reusing `_eligible_version` and the new flag as `can_preview` could diverge.
- Speculative: the version-list flag and the download route must share one definition (as `can_activate`'s "one definition" comment in `uploads.py:284`), otherwise the UI flag and server refusal can disagree.
- `retire_version` deletes the original of a blocked version (`retention.py:79-89`) while the scanner path keeps it: the task context treats "blocked keeps the original" as uniform (contradicted in part).
- No streaming-response precedent in hosted code: error handling mid-stream (`HostedAPIRoute` wraps only pre-response errors), the transaction/connection is best released before streaming (pool checkout timeout 2 s), and a concurrent cleanup can truncate; `read_range` raises 503 on a short window, which after headers are sent becomes a broken stream.
- Content type: no stored MIME; only `artifact_kind` (html/zip). Content-Disposition with a 255-char user-supplied `original_filename` needs header-safe encoding (RFC 5987); the file is user-controlled content so `nosniff` and an attachment disposition matter. Filename is unvalidated beyond length on the version row (not verified in `VersionCreate`).
- Route ordering and baselines: a "live" form without a version id must not shadow `/versions/{version_id}`; `openapi.json`/`route_precedence.json` baselines must be regenerated.
- Existing mechanism kept in place by D2: the platform rule that suspension only gates four actions and managers read while suspended; a download of a suspended app by its manager would be allowed unless the spec adds `"download"` to `SUSPEND_GATED_ACTIONS` (a change that also feeds `refused_actions` -> `suspension_refuses` on app projections to clients).
- "Quarantined" has no code state; D2's wording is unverified.
- Docs gap: no hosted-apps guide in `.ai-run/guides/`; accepted-version retention (10 newest) not located.
- AC2 "live version without naming one": resolving `active_version_id` for managers when none is live is unspecified (no live version case).

---

## 7. Summary for Complexity Assessment

The change sits in three layers that already exist: one REST route in `rest_api/routers/hosted_applications.py`, one service method next to `get_version`/`list_versions` in the catalog mixins, and a read through `HostedObjectStorage.read_range`. All inputs exist: the manager gate (`managed_app`), the version row (`original_filename`, `artifact_kind`), the source attempt (`prefix`, `confirmed_bytes`, `receipt_digest`) and a streaming reader. No schema change is visible for locating or naming the file. The version list already carries `filename`, `artifact_kind`, `validation_state`, `security_state`, `can_preview` and `can_activate`, but no download flag.

Novelty is moderate: hosted code has no streaming response or attachment disposition yet; the closest precedent is the thumbnail route's header set. Eligibility for "passed validation" has an existing, stricter definition (`_eligible_versions`) and the version projection is the one place that shapes the list flag, so the route and the flag should resolve from the same rule. The suspension rule (D2) is existing behavior and needs a decision.

Test posture: strong service and router test infrastructure with storage fakes and an access matrix; nothing covers reading the original outside the worker or streaming responses. Main risks are mid-stream failure handling, header encoding of the original name, divergence between the flag and the route, retire-vs-scanner differences in what survives of the original, and regenerating router baselines.

---

## 8. External References

None named by the task.
