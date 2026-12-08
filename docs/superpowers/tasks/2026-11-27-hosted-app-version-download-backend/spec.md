# EPMCDME-17888 Hosted-app version download: backend endpoint

## Goal

Owners and managers of a hosted app can download the original uploaded file (HTML or ZIP) of any version that passed validation, and the version list tells clients which versions are downloadable. Sibling UI ticket EPMCDME-17889 depends on both.

## Behavior

Two read routes on the management host, both manager-only (`managed_app`, `repository.py:111`):

- `GET /v1/hosted-applications/{app_id}/versions/{version_id}/original` returns the named version's original.
- `GET /v1/hosted-applications/{app_id}/original` returns the live version's original (`App.active_version_id`).

Neither path collides with `/versions/{version_id}`, because the named form has an extra segment and the live form is not under `/versions`. Both depend on `runtime` (403 `FEATURE_DISABLED` when the feature is off), like the other read routes.

**One eligibility rule, defined once.** A version is downloadable when all of these hold:
- `validation_state='accepted'`, `security_state='clear'` and `upload_state='completed'`.
- Its source attempt is `state='stored'`, with `receipt_digest == artifact_digest` and `confirmed_bytes == expected_bytes`.
- The attempt's provider and namespace belong to the current storage (the check `uploads.py:101` already does).

The rule is a single function next to `_eligible_versions` (`catalog.py:291`). The route and the version projection both call it. It does not require the validation output attempt or the current policy that preview and activation need. Only the original is read, so a stricter rule would refuse files that exist.

**Version list flag.** `_version_projection` (`uploads.py:283`) gains `can_download: bool`, using the eligibility rule above. `get_version` and `list_versions` get it automatically. Blocked, failed, canceled, rejected, uploading, queued, validating and awaiting-configuration versions are false (story AC4).

**Refusals.** All use the existing hosted JSON error shape (`HostedAPIRoute`) and are decided before any byte or header of the file is sent.
- Feature off: 403 `FEATURE_DISABLED`.
- External or unknown user: the existing `directory.require` error.
- Non-manager, unknown or invisible app, unknown version, purging app, version that is not downloadable, and "live" with no live version: 404 `NOT_FOUND`. The same refusal for all of these leaks nothing about hidden versions, and it matches the other manager-only version routes.
- Storage provider or namespace mismatch: 503 `STORAGE_UNAVAILABLE`. Original object missing or its size differs from `confirmed_bytes`: 503 `CONTENT_UNAVAILABLE`.

**Suspension.** The platform rule stays: a manager reads a suspended app and its versions, and only `SUSPEND_GATED_ACTIONS` (`access.py:41`) are refused. Download is not added to that set, so a manager can download from a suspended app. "Quarantined" has no state in the code (app `security_state` is `clear` or `suspended`), so it is covered by the suspended case.

**Streaming.**
1. Open a read transaction and resolve app, version and attempt. Apply the eligibility rule, then close the transaction before touching storage (pool checkout timeout, `catalog.py:72`).
2. Pre-flight `HostedObjectStorage.fingerprint(prefix + "/original")` (`object_storage.py:358`), so storage trouble becomes a normal JSON 503 before headers.
3. Return a `StreamingResponse` over `read_range(key, 0, confirmed_bytes-1)` (`object_storage.py:379`) with `Content-Length = confirmed_bytes`. The body is never held whole in memory (up to 100 MiB).
4. A failure after headers are sent (a window raises 503, or a cleanup deletes the object mid-read) is logged and aborts the connection. The client sees a short body against `Content-Length`. No truncated body is ever closed cleanly.

**Headers.**
- `Content-Type` comes from `artifact_kind` only: `text/html` for html, `application/zip` for zip.
- `Content-Disposition: attachment`, with an ASCII-sanitized `filename` fallback (control characters, quotes and path separators removed) and an RFC 5987 `filename*=UTF-8''<percent-encoded original_filename>`. The stored name is user-supplied, up to 255 characters.
- `X-Content-Type-Options: nosniff`, `Cache-Control: private, no-store`, and the restrictive `Content-Security-Policy` the thumbnail route uses (`routers/hosted_applications.py:358`).

**Retired versions.** `retire_version` (`retention.py:65-89`) sets `canceled` and `blocked` and queues deletion of every attempt, including the original. Such a version is already refused by the eligibility rule, so no downloads are lost. The story's "blocked keeps its original" holds only for scanner rejection (`worker.py:692-696`), and the route does not depend on it. `retention.py` is not changed.

## Acceptance criteria

1. An owner or manager requesting an eligible version, live or not, receives its original with the original file name and artifact type. (story AC1)
2. An owner or manager requesting `/original` without a version receives the live version's original. With no live version, or a live version that is no longer eligible, the request gets 404. (story AC2)
3. A user who can open but not manage the app (non-admin project member, shared user, marketplace viewer) gets 404, with no body bytes and no file headers. (story AC3)
4. A version that is blocked, failed, rejected, canceled or not yet accepted gets 404 for every user, including managers and platform admins. (story AC4)
5. Feature off gives 403 `FEATURE_DISABLED`. An external user, or a missing or invisible app or version, gets the existing hosted error for that case. (story AC5)
6. A manager can download from a suspended app.
7. The version list and single-version responses carry `can_download`, equal to what the route would permit for that version, from one shared function.
8. The response streams in windows. Storage failures before headers return JSON 503. `Content-Disposition` is safe for names containing quotes, newlines, non-ASCII characters or path separators.
9. `openapi.json` and `route_precedence.json` baselines under `tests/codemie/rest_api/router_guards/baselines/` are regenerated, and existing hosted routes keep their precedence.

## Non-goals

- UI download buttons. (story NG1)
- SDK and CodeMie Code clients. (story NG2)
- Download for readers, and download of served (post-validation) files. (story NG3)
- Changing retention or `retire_version`, or adding `download` to `SUSPEND_GATED_ACTIONS`.
- Schema changes, stored MIME types, range requests or resumable downloads.
- Any dependency on sdk-cli-backend-sso.

## Decisions

- Two dedicated `/original` routes (named and live) over one route with an optional query parameter or a `latest` sentinel in `/versions/{version_id}`: this avoids route shadowing and keeps the path static.
- A shared download-eligibility function, narrower than preview eligibility, over reusing `can_preview` / `_eligible_version`: downloads need only the stored original, not the validation output or policy.
- Flag named `can_download`, beside `can_preview` and `can_activate`, over `downloadable`.
- 404 `NOT_FOUND` for every refusal over a distinct 403/409 code: it matches the manager-only version routes and hides existence.
- Managers may download while the app is suspended, over gating download on suspension: this is the platform's existing rule (D2). "Quarantined" is treated as suspended because the code has no separate state.
- Retired versions stay non-downloadable and `retention.py` stays unchanged, over keeping their originals for download.
- Pre-flight size check and release of the DB transaction before streaming, over streaming inside the transaction.
- Mid-stream failure aborts the connection, over sending a clean short body.
- `Content-Type` from `artifact_kind` only, over a stored or sniffed MIME type.

## Assumptions

- `VersionCreate` does not validate `original_filename` beyond length, so the header encoder must handle any characters. This was not verified.
- The begin-version projection `_begin_projection` (`uploads.py:256`) was not read. If it has its own shape, it either gains `can_download` or stays without it, as the plan decides.
- The 10-newest accepted-version retention default was not located. A version whose original has been swept falls under the 503 `CONTENT_UNAVAILABLE` pre-flight.
