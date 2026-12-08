# Hosted-app version download (EPMCDME-17888) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Managers download the original upload of an eligible version (named or live), and version responses carry `can_download`.

**Architecture:** One pure predicate `download_eligible(version, attempt)` over loaded rows feeds the version projection and the route. A service method resolves rows in a read transaction, releases it, pre-flights storage, and returns a `StreamingResponse` over `HostedObjectStorage.read_range`. Two static `/original` routes avoid shadowing `/versions/{version_id}`.

**Tech Stack:** FastAPI, SQLModel, pytest (async), `HostedObjectStorage`.

**Spec:** `docs/superpowers/tasks/2026-11-27-hosted-app-version-download-backend/spec.md`

Commit per task using the repository's existing convention.

## Global Constraints

- Manager gate is the single call `tx.managed_app(app_id, identity.user)`; every refusal on a version is 404 `NOT_FOUND`; feature off is 403 `FEATURE_DISABLED` (via `runtime`).
- `retention.py` and `SUSPEND_GATED_ACTIONS` (`core/hosted_applications/access.py:41`) are not changed; no schema change.
- Digest is not re-verified on download (non-goal). No range or resumable requests.
- Content-Type comes only from `artifact_kind`, kept in one constant map.
- Apache license header on new files; ruff per `.ai-run/guides/quality-gates.md`.

## Review Focus

- Filename with quotes, CR/LF, non-ASCII, path separators, 255 chars: header stays valid and cannot inject.
- Live version missing or no longer eligible: 404, no headers.
- Storage failure after headers: logged, client gets fewer bytes than `Content-Length`.
- Stale-volume or swept original: JSON 503 before headers, never a partial 200.
- Many slow concurrent downloads: bounded memory (each window up to 8 MiB).

---

### Task 1: Eligibility predicate and `can_download` flag

**Files:**
- Create: `src/codemie/service/hosted_applications/downloads.py`
- Modify: `src/codemie/service/hosted_applications/uploads.py:283-299` (`_version_projection`), call sites `uploads.py:281`, `versions.py:173-180`
- Modify: `src/codemie/service/hosted_applications/catalog.py:291` (comment only)
- Test: `tests/codemie/service/hosted_applications/test_downloads.py`, extend `test_uploads.py` / `test_version_messages.py`

**Interfaces:**
- Produces: `download_eligible(version, attempt) -> bool` in `downloads.py`; `_version_projection(..., eligible, can_download: bool)` adds key `"can_download"`.

- [ ] **Step 1: Failing tests** in `test_downloads.py`: `test_download_eligible_true_for_accepted_clear_completed_stored_source` and one false case each for: validation_state in (rejected, failed, canceled, uploading, queued, validating, awaiting_configuration), security_state `blocked`, upload_state not `completed`, attempt `None`, attempt state not `stored`, `receipt_digest != artifact_digest`, `confirmed_bytes != expected_bytes`, kind not `upload`. Add `test_can_download_in_get_and_list_versions` asserting the key is present and equals the predicate, and that a version whose output attempt is missing but source stored is `can_download=True, can_preview=False`.
- [ ] **Step 2:** Run `pytest tests/codemie/service/hosted_applications/test_downloads.py -v`; expect FAIL (import).
- [ ] **Step 3:** Implement `download_eligible` as a pure Python predicate (no provider/namespace check: storage availability is checked separately by the route, so the flag never fails a list on a stale volume). Add a comment that this is deliberately narrower than `_eligible_versions` (no validation output attempt, no policy), and a parity test that every version `_eligible_versions` accepts is also `download_eligible`.
- [ ] **Step 4:** In `_version_projection` add `can_download=download_eligible(version, attempt)` and the response key beside `can_preview`; no signature change needed for callers since `attempt` is already passed (`attempts.get(...)` may be `None` in `list_versions`). `_begin_projection` (`uploads.py:147`) is unchanged: a version just begun is never downloadable.
- [ ] **Step 5:** Run the touched service tests; expect PASS. Update any projection-shape assertions in `test_projections.py`.

### Task 2: Streaming service method and header builder

**Files:**
- Modify: `src/codemie/service/hosted_applications/downloads.py`, `uploads.py` (add `open_original` next to `get_version`, `uploads.py:261`)
- Test: `tests/codemie/service/hosted_applications/test_downloads.py` (uses `storage_fakes.py`)

**Interfaces:**
- Consumes: `download_eligible` (Task 1), `HostedObjectStorage.fingerprint/read_range` (`repository/hosted_applications/object_storage.py:358,379`), `_attempt`-style provider/namespace check (`uploads.py:112`).
- Produces: `async def open_original(self, identity, app_id, version_id: UUID | None) -> OriginalDownload`; `OriginalDownload(body: AsyncIterator[bytes], size: int, kind: str, filename: str)`; `CONTENT_TYPES = {"html": "text/html", "zip": "application/zip"}`; `content_disposition(filename: str) -> str`.

- [ ] **Step 1: Failing tests:**
  - `test_content_disposition_is_safe`: parametrized over `'a"b.html'`, `"a\r\nSet-Cookie: x.html"`, `"../etc/pass.zip"`, `"naïve ünï.zip"`, a 255-char name; assert result starts with `attachment;`, contains no CR/LF/raw quote injection/`/`/`\` in the ASCII `filename=`, contains `filename*=UTF-8''` with percent-encoding, and is latin-1 encodable.
  - `test_open_original_named_and_live`: manager gets bytes equal to the stored object; live (`version_id=None`) resolves `app.active_version_id`.
  - `test_open_original_refusals`: 404 `NOT_FOUND` for reader, ineligible version, unknown version, no live version, live version no longer eligible, purging app; 503 `STORAGE_UNAVAILABLE` on provider/namespace mismatch; 503 `CONTENT_UNAVAILABLE` when the object is missing or its size differs from `confirmed_bytes`. All raise before the body is consumed.
  - `test_open_original_allowed_on_suspended_app`.
  - `test_open_original_releases_transaction_before_storage` (fake storage asserts no open transaction).
  - `test_concurrent_downloads_are_bounded`: with the ceiling set to N, N+1 simultaneous bodies keep at most N reading.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Implement `open_original`: `directory.require`; transaction; `managed_app`; resolve version (named via `_owned_version`, or `app.active_version_id`, `None` -> `not_found()`); load source attempt; `download_eligible` else `not_found()`; then provider/namespace check (503); exit transaction; `fingerprint(prefix + "/original")` must equal `confirmed_bytes` else 503 `CONTENT_UNAVAILABLE`. Body generator wraps `read_range(key, 0, confirmed_bytes - 1)` under a module-level `asyncio.Semaphore` (ceiling constant `MAX_CONCURRENT_DOWNLOADS = 8`), logs and re-raises on failure so the connection aborts.
- [ ] **Step 4:** Implement `content_disposition`: ASCII fallback with control chars, quotes, `/`, `\` and non-ASCII removed (default `"download"` if empty), plus `filename*=UTF-8''` from `urllib.parse.quote`.
- [ ] **Step 5:** Run the file; expect PASS. Also find where the accepted-version "10 newest" default lives (grep `retention.py`, `uploads.py:203`) and note it in the digest only; no code change.

### Task 3: Routes, baselines and mid-stream test

**Files:**
- Modify: `src/codemie/rest_api/routers/hosted_applications.py` (add two GET routes near the version routes, `:448` and `:545`)
- Regenerate: `tests/codemie/rest_api/router_guards/baselines/openapi.json`, `route_precedence.json`
- Test: `tests/codemie/rest_api/routers/test_hosted_download_route.py` (model on `test_hosted_thumbnail_route.py`)

**Interfaces:**
- Consumes: `value.catalog.open_original`, `content_disposition`, `CONTENT_TYPES`.
- Produces: `GET /v1/hosted-applications/{app_id}/versions/{version_id}/original` and `GET /v1/hosted-applications/{app_id}/original`, both `Depends(runtime)`, returning `StreamingResponse`.

- [ ] **Step 1: Failing tests** (monkeypatched service):
  - `test_download_headers`: `Content-Type` by kind, `Content-Disposition` from builder, `Content-Length == size`, `X-Content-Type-Options: nosniff`, `Cache-Control: private, no-store`, thumbnail CSP.
  - `test_refusal_has_json_error_and_no_file_headers` (404 and 503 raised before response; hosted error shape, no `Content-Disposition`).
  - `test_feature_off_is_403_feature_disabled`.
  - `test_midstream_failure_truncates`: through the real app stack (`TestClient`/ASGI transport as the thumbnail test does) with a fake whose second `read_range` window raises; assert the client receives fewer bytes than `Content-Length` (or a transport error) and the failure is logged.
  - `test_original_routes_do_not_shadow_versions_routes`: `GET .../versions/{id}` still hits `get_version`.
- [ ] **Step 2:** Run; expect FAIL.
- [ ] **Step 3:** Add both routes; the live route is declared so `/original` and `/versions/...` never overlap. Build headers in one helper used by both routes.
- [ ] **Step 4:** Regenerate the two baselines with the repo's router-guard regeneration command (see `tests/codemie/rest_api/router_guards/` and `.ai-run/guides/testing/testing-api-patterns.md`); confirm the diff only adds the two routes and existing `hosted-applications` entries keep their order.
- [ ] **Step 5:** Run `pytest tests/codemie/rest_api/routers/test_hosted_download_route.py tests/codemie/rest_api/router_guards -v`; expect PASS.
