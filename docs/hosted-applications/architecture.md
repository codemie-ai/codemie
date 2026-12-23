# Hosted Applications architecture

Hosted Applications lets CodeMie users upload a single HTML file or a ZIP of a prebuilt static
web app (React, Angular, Vue, plain HTML) into one of their projects, keep it for themselves and the
project's managers, share it with the project's members, publish it to the marketplace for every eligible
internal user, and open it inside the CodeMie UI at `/apps/{id}`. Access follows the platform access model
(project, creator, `Ability`), not a hosted-only audience or grant list.
The backend stores and serves files. Uploaded code runs only in the viewer's browser, on a
separate origin, and never with CodeMie credentials. There is no server-side rendering of applications
for viewers, no build step and no container per application. One exception exists: the validator pod
takes one picture of each accepted version's start page (D7).

Feature ticket: EPMCDME-15659. Feature flag: the customer-config component `features:hostedApplications`
(off by default; `FEATURE_HOSTED_APPLICATIONS` overrides it). One switch turns the feature on for the UI
and the API together.
Operations runbook: [`hosted-applications/README.md`](../../hosted-applications/README.md).

## Terms

**Automatic cover**: the JPEG that the validator captures for an accepted version (D7). It differs from a
bundled `preview.*` raster, which is a file inside the upload. It also differs from a manager's Preview, which
launches the selected version.

## Decisions

| # | Decision | Rejected alternative and why | Cost we accept |
|---|---|---|---|
| D1 | Static artifacts only; apps execute in the viewer's browser. The one exception is the preview picture (D7). | A container or function per app: a runtime to patch, scale and isolate for every upload. | Apps cannot run server code or call external APIs (`connect-src 'self'`). Apps that need a backend do not fit. |
| D2 | The feature lives in the existing backend process and stores everything in the existing PostgreSQL database, in the core `codemie` schema, through the same Alembic chain. | A separate service with its own database: a second deployment, a second authentication path and a copy of the user directory. | Content traffic shares CPU with the management API. It gets its own capped connection pool and concurrency limits so it cannot starve core features. |
| D3 | Uploaded content is served from a separate registrable domain, one origin per version: `v-<version-id-hex>.<content-domain>`. | Serving under the CodeMie origin: uploaded JavaScript would run with the user's CodeMie cookies and storage. One shared content origin: every app could read every other app's storage and cookies. | Wildcard DNS and a wildcard TLS certificate on a second domain. Embedded viewing needs partitioned third-party cookies; browsers that block them use the "Open in new tab" path. |
| D4 | Server-side viewing sessions, re-authorized against the database on every content request. | Signed URLs or tokens in links: they leak through history, screenshots and copied links, and cannot be revoked. | Every content request performs an authorization query, which reads the access rule from `users` and `user_projects` in the same statement. Mitigated by one combined query (at most two per content request) and `no-cache` revalidation (304) instead of `no-store`. |
| D5 | Untrusted archives are parsed by a separate validator service inside a kernel sandbox (Landlock, seccomp, rlimits) and scanned by ClamAV, in two private pods (validator, clamd) outside the API pods; a NetworkPolicy admits only the validator to clamd. | Parsing ZIP and HTML inside the API process, next to database credentials. Validator and clamd as sidecars of every API pod: ClamAV's minutes-long signature load would decide whether the API pod is ready, and a scanner compromise would share the API pod's network and service account. | Two more Deployments, one replica each (a validation result lives in the pod that produced it). Validation pauses while either pod restarts; queued uploads wait. Scan traffic crosses the pod network, guarded by the clamd NetworkPolicy. The clamd liveness probe also restarts the container when its signature updater (freshclam) is not running, not only when clamd itself stops responding. API and validator must agree on policy version, policy-definition digest and protocol, so both images are built from the same commit. |
| D6 | Versions are immutable. A new upload creates a new version; making it live is an explicit action. | Overwriting files in place: viewers would see half-written bundles and there would be no rollback. | Storage holds several versions per app (the 10 newest accepted versions are retained by default). |
| D7 | The validator pod captures one picture per version in a sandboxed renderer. After a version passes validation, a renderer child process of the validator loads the start page in pinned headless Chromium and stores one JPEG at `<attempt prefix>/preview.jpg`. Three nullable columns on the version row (`preview_key`, `preview_size`, `preview_sha256`) point to it. The worker sets them in the same transaction as `manifest_digest`. The manifest does not carry the pointer, and a reader of the manifest ignores any key it does not know. The verdict never depends on the picture. | Capture in the uploader's browser: the picture comes from a client, so the server cannot trust it, and the capture would not cover the other upload paths. A separate renderer pod: one more Deployment, Service, NetworkPolicy and image to run, and the version's files would have to cross the pod network a second time. | Chromium runs in the pod that holds the validated files, so the pod needs a stronger sandbox than the parser: no IP sockets (seccomp), reads limited by Landlock, an empty environment and rlimits. The validator hides its own `/proc` files from the renderer. Landlock also allows reads of `/usr/lib`, `/usr/share/fonts`, all of `/proc` and `/dev/null`, and execution of the crashpad handler and the musl loader: Chromium 156 does not start without them, and a `/proc/self` rule is not enough. `PR_SET_DUMPABLE` on the validator compensates for the `/proc` reads. On kernels below Landlock ABI 6 (Linux 6.12) the renderer could signal the validator, so capture stays off there unless `VALIDATOR_PREVIEW_CAPTURE_UNSCOPED=true` accepts the risk; `/health` reports the node's ABI. At the end of each capture the validator stops and then kills every process in a session that it did not start, a renderer process that left the renderer's session included; a complete guarantee would need a cgroup for the renderer (`cgroup.kill`), which this design does not have, so a process that keeps forking faster than the sweep is out of scope. The sweep needs a `/proc` that lists the validator's container alone, so capture stays off when the validator is not PID 1. The image grows (about 723 MiB) and the validator memory limit rises from 2Gi to 3Gi. Chromium needs a security update at least every 4 weeks. A capture adds up to 84 s to a validation pass (at most 60 s waiting for the renderer, then the 20 s hard limit, then 4 s for the request, the cleanup and the pull of the picture). The API sets the wait from the spare time of the job (at least 3 s) and starts a capture only when the job budget also covers the output writes after it. A retried job does not capture, so a capture that crashed the validator cannot repeat. A version accepted on a retry therefore gets no automatic cover; this is a decision. A picture that is missed stays missed until the next upload. The platform does not add automatic covers to existing cards. Renderer memory: the renderer has no aggregate memory limit (no `RLIMIT_AS`, because Chromium reserves a large address space), and the V8 heap flag does not cover ArrayBuffers, decoded images or canvas. One capture can use all the memory of the validator container (3Gi limit). An OOM kill restarts the validator and fails the jobs in flight, which the worker then retries. |

## System context

```mermaid
flowchart LR
    subgraph Browser["Viewer's browser"]
        UI["CodeMie UI<br/>https://codemie.example.com"]
        Frame["Uploaded app<br/>https://v-&lt;version&gt;.codemie-apps.example"]
        UI -- "iframe (cross-origin)" --> Frame
    end

    subgraph Pod["CodeMie API pod (every replica)"]
        Dispatch["Host dispatcher"]
        Mgmt["Management API<br/>/v1/hosted-applications/*"]
        Gateway["Content gateway<br/>/_platform/launch, assets"]
        Workers["Validation worker +<br/>maintenance loop"]
        Dispatch --> Mgmt
        Dispatch --> Gateway
    end
    subgraph VPod["Validator pod (one replica)"]
        Validator["validator<br/>(sandboxed parser)"]
        Clamd["clamd"]
        Validator --> Clamd
    end
    Workers -- "HTTP + service key" --> Validator

    UI -- "REST + session cookie" --> Dispatch
    Frame -- "assets + content session cookie" --> Dispatch
    Mgmt --> PG[("PostgreSQL<br/>schema codemie")]
    Gateway --> PG
    Workers --> PG
    Mgmt --> Vol[("Private object bucket<br/>S3 or GCS")]
    Gateway --> Vol
    Workers --> Vol
    Mgmt --> IdP["Identity directory<br/>users table"]
```

The management API and the content gateway run in the same process. The host dispatcher picks
one of them from the `Host` header before any management middleware runs:

- a host inside the content namespace (the content domain or any subdomain of it) goes to the
  closed content application, and never reaches management routes, docs or metrics;
- any other host, including Kubernetes probes that send the pod IP, goes to the management API
  exactly as it does without the feature.

## Backend components

```mermaid
flowchart TB
    Router["routers/hosted_applications.py<br/>REST endpoints"] --> Identity["security/hosted_applications.py<br/>hosted_actor (platform user + recorded identity) + mutation guard (browser, Bearer, CodeMie Code SSO)"]
    Router --> Catalog["service/.../catalog.py<br/>apps, lists, versions (mixins)"]
    Catalog --> Publication["publication.py<br/>select, activate, marketplace"]
    Catalog --> Access["core/.../access.py<br/>predicates + readable / manageable SQL"]
    Launch --> Access
    Catalog --> Uploads["uploads.py / receiving.py"]
    Catalog --> Versions["versions.py"]
    Catalog --> Covers["covers.py<br/>manager card covers"]
    Router --> Launch["launch.py<br/>tickets, view sessions, authorize"]
    Router --> Thumbs["thumbnails.py"]
    Router --> Admin["administration.py<br/>admin suspend and reinstate"]
    Gateway["hosted_apps_gateway/content.py"] --> Launch
    Gateway --> Cache["cache.py<br/>manifest + digest cache"]
    Catalog --> Repo["repository/.../repository.py<br/>transactions, quota lock, managed_app"]
    Launch --> Repo
    Catalog --> Directory["directory.py<br/>users table"]
    Launch --> Directory
    Worker["worker.py"] --> ValidatorClient["validator_client.py"] --> ValidatorSvc["hosted_apps_validator/server.py"]
    Worker --> Storage["repository/hosted_applications<br/>bucket-bound private storage"]
    Gateway --> Storage
    Maintenance["maintenance.py / retention.py / retry.py"] --> Storage
    Repo --> PG[("PostgreSQL")]
    Runtime["runtime.py<br/>wires everything, owns background tasks"] -.-> Catalog
    Runtime -.-> Worker
    Runtime -.-> Maintenance
```

| Package | Responsibility |
|---|---|
| `core/hosted_applications` | Pure logic shared with the validator: settings and origin policy, archive validation, manifest format, binary image checks, policy registry, path decoding, identity context, and the access module (`access.py`: the access predicates and the SQL `readable` / `manageable` conditions; it never imports the model). |
| `rest_api/routers/hosted_applications.py` | HTTP surface. Every route depends on `hosted_actor` (the platform `authenticate` dependency, a verified token context and a refusal of external users; it yields a `HostedActor` with the platform user and the recorded hosted identity) and, for mutations, on the mutation guard (`guard_mutation`: duplicate headers, exact content type, and one of three request shapes; see *Mutation guard and the CodeMie Code write path* under *Security boundaries*). Sign-out revocation uses `hosted_identity` alone. |
| `service/hosted_applications` | Catalog and lists, publication and activation, uploads, versions, launch and authorization, admin suspend and reinstate, directory adapters, background workers and the `HostedApplicationsRuntime` that the FastAPI lifespan starts and stops. |
| `repository/hosted_applications` | Management transaction (keyed by the platform user; quota-holder row lock, `managed_app` lookup, idempotency, policy share lock) and the private file storage. |
| `hosted_apps_gateway` | Host dispatcher, the closed content application and the management body-size boundary. |
| `hosted_apps_validator` | The validator service: sandboxed parser subprocess and ClamAV client. It has no database or platform credentials. |

## Data model

Eight tables in the core `codemie` schema, created by Alembic revision `e3b7c1a95d42`. Users are not
duplicated: `created_by` (the platform `CreatedByUser` object, as on assistants and datasources) and
`principal_id` hold the existing CodeMie user id. Access comes from the application's `project`, which names an
existing CodeMie project, and from `users` and `user_projects`. No hosted table or identity field carries an
organization or token issuer, so changing `JWT_ISSUER` keeps every user and what they created.

```mermaid
erDiagram
    hosted_application_user_state ||--o{ hosted_application_storage_attempts : "quota holder of"
    hosted_applications ||--o{ hosted_application_versions : versions
    hosted_applications ||--o{ hosted_application_storage_attempts : "files of"
    hosted_applications ||--o{ hosted_application_jobs : "processed by"
    hosted_application_versions ||--o{ hosted_application_storage_attempts : "written by"
    hosted_application_versions ||--o{ hosted_application_jobs : "validated by"
    hosted_applications ||--o{ hosted_application_view_sessions : "opened through"
    hosted_applications ||--o{ hosted_application_operations : "audited in"
    hosted_applications ||--o| hosted_application_covers : "card cover"

    hosted_application_user_state {
        text principal_id PK
        bigint byte_limit
        bigint stored_bytes
        bigint reserved_bytes
        timestamptz auth_revoked_before
    }
    hosted_applications {
        uuid id PK
        text project
        jsonb created_by
        text name
        uuid selected_version_id
        uuid active_version_id
        bool shared
        bool is_global
        jsonb categories
        text lifecycle_state
        text security_state
        bigint access_revision
    }
    hosted_application_versions {
        uuid id PK
        uuid app_id
        int sequence
        text artifact_kind
        text validation_state
        text manifest_key
        bytea manifest_digest
        text preview_key
        int preview_size
        bytea preview_sha256
        text entrypoint_path
        text routing_mode
    }
    hosted_application_view_sessions {
        uuid id PK
        text kind
        bytea token_digest
        uuid app_id
        uuid version_id
        text purpose
        timestamptz expires_at
        timestamptz consumed_at
        timestamptz revoked_at
    }
    hosted_application_covers {
        uuid app_id PK
        text media_type
        bytea sha256
        int byte_size
        int width
        int height
        bytea data
    }
```

| Table | What it holds |
|---|---|
| `hosted_application_user_state` | One row per user who used the feature: quota limit and usage (`stored_bytes`, `reserved_bytes`) and the durable logout cutoff. The row of an application's creator is the quota holder for everything stored under it, whoever uploads. A mutation locks that row first (see Lock order), which serializes the mutations of one creator's applications. |
| `hosted_applications` | Metadata, `project` (indexed), `created_by` (NOT NULL; an expression index on `created_by->>'id'` with `updated_at DESC, id DESC` serves "mine"), the version selected for the managers' preview, the live version, `shared` (project members may open it), `is_global` (listed in the marketplace for every eligible internal user), `categories` (0–3 shared-platform category ids, same ids as assistants/workflows; JSONB NOT NULL, default `[]`, GIN index `ix_hosted_applications_categories`; existing rows were not backfilled and a stale id is never stripped from a stored row), lifecycle (`active`, `purging`, `purged`) and `security_state` (`clear` or `suspended`). `access_revision` changes only when the application is deleted or purged and invalidates open viewing sessions; every other change in access (sharing, unpublishing, suspension, membership) is read from the database on the next content request. |
| `hosted_application_versions` | One row per uploaded version: upload state, validation state, accepted manifest (key and SHA-256), entry page and routing mode. Accepted versions never change. |
| `hosted_application_storage_attempts` | A ledger entry for every storage prefix written, with the byte reservations, `quota_principal_id` (the quota holder, always the application's creator), writer fencing tokens and deletion proof. Quota is released only after the files are proven gone. |
| `hosted_application_jobs` | Durable queue for validation, cleanup, retention and purge, with leases and deadlines. |
| `hosted_application_operations` | Idempotency keys (replayed for 24 hours) and the audit trail of successful mutations and every launch (Open and manager Preview). Every record is deleted after 180 days. |
| `hosted_application_view_sessions` | Revocable content-access state: the binding to the existing CodeMie login (`auth_context`), one-use launch tickets (up to 30 seconds) and scoped viewing sessions (up to 15 minutes). Stores HMAC token/binding digests, identity/scope and expiry/revocation metadata; no raw CodeMie JWT, refresh token, password or content cookie. See the design questions below. |
| `hosted_application_user_interactions` | One row per application and user (`app_id`, `user_id`, `last_opened_at`), written by an Open (`published_view`) in a savepoint, so a failed write never costs the launch: the first open creates the row, every later one moves `last_opened_at` forward. The row stays lean on purpose (no counter, no reactions, no first-open date, no project), unlike the skill and assistant interaction tables, because hosted opens are one event per launch and the period figures live in Elasticsearch. Foreign key to `hosted_applications` with `ON DELETE CASCADE`: a purge deletes the rows, retiring a version keeps them. Usage is counted from the release: there is no seed or audit backfill, so an app opened before the release shows only post-release users. Source of the all-time unique users (`unique_users_count` on cards and details, `all_time_unique_users` in the usage endpoints). |
| `hosted_application_covers` | An optional card cover set by a manager, at most one per application: a PNG, JPEG or WebP of at most 1 MiB and 2048 px per side, with its SHA-256 and dimensions. Only the thumbnail endpoint reads the image bytes; catalog queries read keys only. Its bytes count as the quota holder's stored bytes under the storage quota; removing it or deleting the application refunds them. |

Two platform tables, shared with other resource types, hold who an application is shared with:

| Table | What it holds for hosted applications |
|---|---|
| `permissions` | Named and link grants: `resource_type='HOSTED_APPLICATION'`, `principal_type=USER`, `principal_id=<users.id>`, `permission_level=READ`, `grant_source` (`name` or `link`) and, for a link grant, `source_link_id`. `can_download` (`boolean NOT NULL DEFAULT false`) marks a person a manager allowed to download the live original; it is read and written by hosted-only code and is false on every assistant, link and older row. `created_by` is the owner who granted (for a link grant, the link's owner, never the opener). The same table holds assistant grants (`resource_type='ASSISTANT'`). |
| `share_links` | Revocable share links of any link-sharing resource type (only hosted applications today): `resource_type`, `resource_id`, the token (plaintext, so every sharing manager can re-read it) and its SHA-256 (the only lookup key), creator, creation and revocation. At most one live link per resource (`uq_share_links_live` on `(resource_type, resource_id) WHERE revoked_at IS NULL`); a revoked row stays as a tombstone. No foreign key to the resource, as on `permissions`; `permissions.source_link_id` references `share_links.id` `ON DELETE RESTRICT`, so a link row never takes its grants with it. |

The security policy registry is a code constant, `PERMITTED_POLICIES` in
`codemie.core.hosted_applications.policy`, not database state. It lists the validation policy versions under
which accepted versions may be served, each with its exact definition digest; a deploy that removes an entry
withdraws the versions validated under it.

Files live in a dedicated object-storage bucket (`HOSTED_APPS_STORAGE_BUCKET`), outside the
generic user-file area. `FILES_STORAGE_TYPE` selects the backend: `aws` uses S3, `gcp` uses GCS.
`filesystem` uses the `HOSTED_APPS_STORAGE_DIR` directory and is for local development and tests
only. Outside `ENV=local` or `ENV=test` it is refused at startup and the feature stays off with "Hosted applications need object storage". `azure` keeps hosted applications
unavailable (`Hosted applications do not support Azure storage yet`).

Each write goes to a fresh prefix (`a-<app hex>/<app hex>/<version>/<attempt>/...`) and is never rewritten.
The prefix is keyed by the application id: nothing reads an owner back from a key, so a change of creator or
project moves no files. Only the random attempt id makes a prefix unique, and every read, cleanup and sweep uses
the prefix stored on the attempt row; the sweep recognizes only this shape.
The adapter never shares the files bucket (`AWS_S3_BUCKET_NAME` or the per-owner GCS buckets) and
never creates a bucket. It reuses only the client setup (credentials and region) of the files
storage. A `.hosted/storage-id` object in the bucket binds ledger rows to that bucket: namespaces
become `:bucket:<id>`, so a replica that sees a different bucket cannot "prove" a deletion. The
keys `.hosted/`, `.fences/` and `.staging/` are reserved.

- **S3.** Every object is a multipart upload. The adapter presigns the Create and Complete
  requests with an expiry bound to the database writer lease, minus the monotonic time since the
  last heartbeat. Complete carries `If-None-Match: *`. Cleanup waits for the lease end plus
  `HOSTED_APPS_STORAGE_S3_GRACE_SECONDS` (default 30). Startup refuses S3 when the clock skew
  between S3, the database and the pod exceeds that grace (log code `STORAGE_CLOCK_SKEW`).
- **GCS.** A fence object, a staging resumable upload and a compose call with generation
  preconditions commit each object. There are no signed URLs, no `signBlob` and no Token Creator
  role.
- **Cleanup.** Cleanup runs in bounded, resumable steps. A deletion proof exists only after a
  verifying pass.
- **Sweep.** The runtime task `hosted-storage-sweep` runs every `HOSTED_APPS_STORAGE_SWEEP_SECONDS`
  (default 3600), within `HOSTED_APPS_STORAGE_SWEEP_BUDGET_SECONDS` (default 20), on one replica only: each
  iteration runs under the platform's advisory leader lock (`async_leader_lock`,
  `HOSTED_STORAGE_SWEEP_LOCK_ID`), and the other replicas skip that period. The leader holds one connection of
  the core sync pool for the length of the walk (at most the budget). The resume token is per process, so a new
  leader starts its walk from the beginning of the bucket. It deletes
  objects older than 1 day under the prefix of a `deleted` attempt or with no attempt row. It
  skips the reserved keys and logs an ERROR `hosted_storage_orphans_deleted` with the key count.
- **Executor.** The object backends use their own executor, sized to the gateway concurrency (64)
  plus 16. The filesystem adapter keeps `STORAGE_EXECUTOR`.

The bucket is private and backend-only. Versioning is off, Object Lock is off and public access is
blocked. Lifecycle rules: on S3, abort incomplete multipart uploads after 1 day; on GCS, delete
`.staging/` and `.fences/` objects after 1 day. The API identity needs the bucket object role (S3:
`s3:GetObject`, `s3:PutObject`, `s3:DeleteObject`, `s3:ListBucket`, `s3:ListBucketMultipartUploads`,
`s3:AbortMultipartUpload`, `s3:ListMultipartUploadParts`; GCS: `roles/storage.objectUser`). Use one
bucket per deployment: see the Trade-offs below. The content gateway authorizes each request and
streams bytes from the bucket.

## Flows

### Create, upload and validate

```mermaid
sequenceDiagram
    autonumber
    actor Manager
    participant UI as CodeMie UI
    participant API as Management API
    participant DB as PostgreSQL
    participant FS as Private bucket
    participant W as Validation worker
    participant V as Validator pod
    participant AV as clamd

    Manager->>UI: Create application (name, description, project, file)
    UI->>API: POST /hosted-applications (Idempotency-Key)
    API->>DB: insert app (project, created_by; not shared, not global)
    UI->>API: POST /{id}/versions (size, kind, routing)
    API->>API: validate identity, manage access, filename, kind, declared size
    API->>DB: reserve quota on the creator's row, create version + upload attempt
    UI->>API: PUT /{id}/versions/{vid}/artifact (streamed bytes)
    API->>FS: write source into the attempt prefix (size and SHA-256 checked)
    UI->>API: POST /{id}/versions/{vid}/complete
    API->>DB: queue validate job
    W->>DB: claim job (SKIP LOCKED, lease 30 s, heartbeat)
    W->>V: stream source, ask for inspection
    V->>V: enforce actual input size and verify source SHA-256
    V->>AV: scan original artifact
    V->>V: parse in sandboxed subprocess (paths, sizes, types, ratios)
    V->>AV: scan every extracted file
    V-->>W: candidate manifest + findings + scanner version
    W->>V: fetch each accepted file
    W->>FS: write files and manifest into a new fenced prefix
    W->>DB: version accepted, quota moved from reserved to stored
    UI->>API: poll version state
    API-->>UI: Ready
```

When a ZIP contains several possible site roots or entry pages, the version stops in
`awaiting_configuration` and a manager picks them in the security-checks dialog. A worker that
loses its lease is fenced out: its writes are rejected and the prefix is cleaned up.

#### Send from a chat workspace

A chat workspace is a second source of version bytes. `POST /v1/hosted-applications/workspace-sends`
takes a conversation id, one `.html`/`.htm` file or a folder (or the workspace root) with explicit
file paths, and either `app_id` (a new version) or `new_app` (an application plus its first
version). The route sits in the hosted router, so the feature switch, external-account refusal,
verified sign-in, CSRF and content-type checks are the ones every hosted mutation uses. The bytes
are produced by the server instead of the browser; the version then goes through the same begin,
transfer, complete and validation steps. The send never selects or publishes the version, so the
live version of an existing application does not change.

- **Send key.** The caller's `Idempotency-Key`. Each hosted step gets a derived key,
  `ws:<sha256(key:step)[:48]>`. The `app` step depends on the send key alone; the version steps also
  carry what they act on: `begin` the SHA-256 of the bytes and the try number, `complete` and `cancel`
  the version id. A replay of the same bytes re-enters every step and receives the recorded results (one
  app, one version). The same key with a different application body is hosted's `IDEMPOTENCY_CONFLICT`.
  A retry of a send that already got its bytes in (its version is `queued`, `validating`,
  `awaiting_configuration` or `accepted`) returns that version whatever the workspace holds now, so one send
  never yields two versions; when the bytes have changed the response carries `content_changed: true`,
  because the new bytes were not sent. A send whose version was `rejected` or `failed`, or was cancelled,
  is retried with the current bytes as a new version.
- **Send tag.** `begin_version` takes an optional `send_ref` (a hash of the send key). It is written to the
  version's hosted operation record next to the bytes' SHA-256 and takes no part in the request digest, so
  a browser upload replays as before. `send_versions` lists the versions a send began on an application,
  newest first, from those records.
- **Cleanup.** After `begin`, a failure cancels the version. When the send created the application it
  is deleted, and if that fails the error (`SEND_CLEANUP_FAILED`) names the application id. A retry
  first cancels, by the recorded id, every unfinished version of this send whose bytes differ from the
  ones being sent, so a version left by an interrupted attempt stops holding an upload slot even after
  the file was edited. For the same bytes it replays the earlier `begin`: a version that finished is
  returned, one still uploadable continues, and one that was interrupted or cancelled is cancelled and
  the next try begins under its own key (up to five tries, then `SEND_RECOVERY_EXHAUSTED`), so a key never
  sticks. A request that loses the upload to another request of the same send (`UPLOAD_IN_PROGRESS`,
  `UPLOAD_IMMUTABLE`) runs no cleanup: it returns the winner's result, or `SEND_IN_PROGRESS` while that
  upload is still running. A retry whose upload another request is still writing can still cancel it,
  because hosted does not show the upload's lease to the send.
- **Snapshot.** All bytes are read once into memory before `begin`; the SHA-256 and the stream sent to
  `transfer` come from that buffer, so a file overwritten after the send started cannot change the
  version. For a folder, each file is read, checked and added to the ZIP before the next is read, and the
  send stops once the archive passes 100 MiB, so the peak is the archive plus one file (at most 50 MiB).
  The storage backends return a whole blob per read; a single file is checked only after that read.
- **Packing.** Entries are named relative to the chosen folder and sit at the ZIP root with no wrapper
  folder. Left out and reported in the response: reserved workspace paths, `__MACOSX/`, `.DS_Store`,
  any dotfile path segment and `*.map`. Empty folders are not represented, names that differ only by
  letter case are refused, a selected `.zip` is refused, and the output is deterministic (sorted names,
  fixed timestamps, deflate; an entry that would pack beyond 20:1 is stored, so the archive stays under hosted's
  100:1 ratio).
  A path outside the folder (`docs2/x` for `docs`), a deleted file or an unknown path is refused.
  This is separate from the workspace download-all archive and does not change its rules.
- **Limits.** Row metadata (file size, file count, total size) is checked before any blob is read. Files
  uploaded to the chat have no recorded size, so they are checked on their real size, and the running
  total, before anything is created. A preflight then reads the creator's quota, open uploads, (for an existing app) the app's retained
  versions and (for a new application) the application count, and refuses a send that is certain to fail,
  before any file is read. The quota check uses the smallest size the artifact can have: a single HTML file's
  recorded size, doubled by its expansion bound, or a ZIP's mandatory records (headers, central directory
  and end record), which always reserve at least its 500 MiB expansion headroom, plus the report headroom.
  It takes no lock and reserves nothing; hosted's `begin` and `create` still enforce every limit under the
  creator's quota lock before any bytes are transferred. A ZIP's final size is known only after packing, and
  a chat upload's only after it is read, so a folder or chat upload that fits the lower bound can still be
  refused there.
- **Concurrency.** One API process packs and sends at most `HOSTED_APPS_WORKSPACE_SEND_MAX_CONCURRENT`
  sends at once (2 by default), from reading the files to the end of the send, since the bytes stay in
  memory until then. A further send waits up to `HOSTED_APPS_WORKSPACE_SEND_QUEUE_SECONDS` (30), then is
  refused with `SEND_BUSY` (429). The limit is per process, not across replicas.
- **Deleted files.** The selection sees soft-deleted rows, so a file deleted from the workspace is refused
  even when a chat upload has the same path; the workspace browser's own listing is unchanged.

### Open an application

```mermaid
sequenceDiagram
    autonumber
    actor Viewer
    participant UI as CodeMie UI (/apps/{id})
    participant API as Management API
    participant S as Trusted scaffold (srcdoc iframe)
    participant C as Content gateway (v- version origin)
    participant DB as PostgreSQL

    Viewer->>UI: open /apps/{id}
    UI->>API: POST /hosted-applications/{id}/launch {purpose, version_id, path}
    API->>DB: check readable or manageable, create one-use ticket (30 s) for path (default /)
    API-->>UI: ticket + content origin
    UI->>S: render fixed scaffold (nonce CSP, frame-src = version origin only)
    UI->>C: form POST /_platform/launch into the scaffold's child frame (ticket in body)
    C->>DB: consume ticket (row lock, consumed_at), create view session (15 min)
    C-->>S: 303 /_platform/view + Set-Cookie __Host-codemie-app-embedded (Secure, HttpOnly, SameSite=None, Partitioned)
    S->>C: GET /_platform/view
    C->>DB: authorize session (access rule re-evaluated)
    C-->>S: readiness page posts "ready" to the CodeMie origin, then loads the launched path
    loop every file
        S->>C: GET /assets/... (cookie)
        C->>DB: authorize session, app state, access rule, policy, version
        C-->>S: bytes (CSP, nosniff, no-cache + ETag)
    end
```

The ticket travels only in a POST body and is never placed in a URL, storage or the uploaded
document. The scaffold is generated by CodeMie, contains no uploaded markup, and only forwards a
constant "ready"/"unavailable" hint after checking the message's source window and origin. The
hint changes the loading indicator; it never grants access.

**Own-tab mode (`w-`).** The UI has had no "Open in new tab" entry since EPMCDME-17135; this mode is
reached only by a top-level redemption or navigation to a version origin, for example an old
`w-` link. It gets no new features (the window broker is not offered there), but it follows
shared changes such as the launch `path` below; whether to retire it is EPMCDME-17184, and the
shared embedded-cookie race is EPMCDME-17183. The content response sends `Cross-Origin-Opener-Policy: same-origin`, which severs any
link back to CodeMie. Ticket redemption redirects to `w-<version-id-hex>.<content-domain>`, a trusted,
full-window wrapper that frames only the matching `v-` version origin. Its single fixed script is
authorized by its CSP SHA-256 hash. The uploaded
child cannot alter this different-origin wrapper or its explicit camera, microphone, geolocation,
payment and USB denials. The wrapper delegates fullscreen to the framed `v-` origin only (iframe
`allow` plus `Permissions-Policy: fullscreen=(self "<v- origin>")`) and adds `allow-popups` to the
iframe sandbox, so a deck's own fullscreen control works in the own tab too. Its presenter or
other own-page windows do not: the window broker is not offered there, and a sandboxed pop-up has
no viewing session. Direct top-level navigations to an authorized `v-` document
redirect through the wrapper too. This addresses WebKit's missing top-level Permissions-Policy
header enforcement while keeping a separate `SameSite=Lax` cookie on the `v-` host; `v-` and `w-`
share a site on the supported HTTPS deployment domain. That deployment remains to be qualified
in Safari; local HTTP `.localhost` testing currently refuses the child cookie in Safari/WebKit.
The wrapper contains no application metadata, uploaded markup, launch ticket or viewing credential.
It is served by the existing gateway under the same wildcard DNS/TLS configuration.

The browser scripts live next to `hosted_apps_gateway/navigation.py` (`content_hook.js`, `content_broker.js`,
`viewer_wrapper.js`) and are inlined exactly as written; the wrapper's CSP hash is computed from its file bytes.
Interactive HTML navigation responses carry a fixed route-reporting hook without changing stored
version bytes. The gateway inserts it before the page's first script, so it is in place while the
page boots: right after `<meta charset>` (a declaration in the first 1024 bytes stays there), else
right after `<head ...>`, else after the doctype, else at the very start. It searches the first
16 KiB of the document, skips markup inside comments, and a UTF-16 document keeps the hook at its
end. The hook needs no parsed DOM. The wrapper accepts route hints only from its exact child window and origin, and
copies only bounded paths within its own origin. This preserves history and hash routes on refresh;
the hints never authorize content or carry credentials. The navigation representation has its own
ETag, length and streamed range handling. Ordinary asset fetches retain the original bytes. The parent frame's permissions remain the security boundary even if an app tampers
with its own route hook. The hook posts only to the frame's actual parent: `location.ancestorOrigins[0]`
when the browser provides it (Chromium, WebKit) and it is the viewer or a CodeMie origin; otherwise
(no `ancestorOrigins`, or an opaque `"null"` entry as Firefox reports) the CodeMie origins for an
embedded launch and the viewer for the own tab.

#### Windows the content opens itself (window broker, EPMCDME-17157)

Decks and similar apps open their own pages in a new window: a presenter view
(`window.open('?presenter=1')`), a print view, a detail tab, a cmd-click on a link. From the
embedded frame such a pop-up cannot work. It inherits the sandbox, COOP blocks it, and as a
top-level window it has no viewing session, because the embedded cookie is partitioned. So the
hook of an embedded launch (the request was authorized by the embedded cookie) also brokers these
windows:

- `window.open(url, name, features)` with a URL on the content's own origin, other than empty or
  `about:blank`, and a name other than `_self`, `_parent`, `_top` or the name of an `<iframe>`
  or `<frame>` in the page, posts
  `{type: 'codemie-hosted-open', target: pathname + search + hash, name, channel, features}` to the
  CodeMie parent. `name` is the window name the content gave, or `''` (a new window every time)
  when it gave none or a name starting with `_` such as `_blank`. The broker then returns a
  stand-in window (`closed`, `close()`, `focus()`, `blur()`, `postMessage()`, see the relay below),
  or `null` when the features ask for `noopener` or `noreferrer`, as the browser would. Every other
  call reaches the browser's own `window.open` unchanged.
- `channel` is a fresh id (`crypto.randomUUID()`) for each stand-in, the relay channel of that
  window. A name used again returns the same stand-in with the same channel. It is `null` for
  `noopener`/`noreferrer` and for links, which return no window.
- `features` is what CodeMie may honour of the third argument: `null`, or
  `{popup?: true, width?, height?, left?, top?}`. The string is tokenized as the HTML standard
  does (names and values split by whitespace, `=` and `,`, case-insensitive; `innerWidth`,
  `innerHeight`, `screenX`, `screenY` are aliases). `popup` follows the standard's "popup window
  is requested" check, so `width=1180,height=720` alone asks for a popup. The four numbers must be
  integers (`12.7`, `1e3`, `400px` are dropped); width and height are clamped to 100..10000, left
  and top to 0..10000. Everything else is dropped.
- `focus()` on a named stand-in posts the same request again, so CodeMie focuses that window, or
  opens it again after the user closed it. `close()` posts
  `{type: 'codemie-hosted-close', channel}`, asking CodeMie to close the window it opened for that
  channel, and makes `closed` true. `blur()` does nothing.
- `window.close()` of the content itself (a picker that posts its result to its opener and closes)
  would do nothing, because the content is a frame. The broker replaces it, on every embedded
  page: it posts `{type: 'codemie-hosted-close-self'}` (no other fields) to the CodeMie parent,
  with the same targeting as the open message, and never calls the browser's own `close()`. The
  UI closes only a window CodeMie itself opened for a brokered request and ignores the message in
  a tab the user opened. A page opened for a channel also relays `state: 'closed'` at once, so the
  opener's `w.closed` is `true` right away; if CodeMie ignores the request, it turns `false`
  again only on that page's next `pageshow`.
- A `click`/`auxclick` listener on `window`, in the bubble phase, brokers a same-origin `<a href>`
  without `download` when Meta, Ctrl or Shift is held or it is a middle click (name `''`), when
  the link's target starts with `_` and is not `_self`, `_parent` or `_top` (`_blank`, `_new`:
  name `''`), or when the link has a named target such as `target="preview"` (that name, as for
  `window.open`). It cancels the browser's default. The page's own handlers run first, and a
  click whose default they cancelled is left alone. Forms with a `target` and a blank window that
  the app navigates later are not brokered.
- A name that an `<iframe>` or `<frame>` of the page carries targets that frame, so such links and
  `window.open` calls stay in the page and are not brokered (a menu that loads a content pane).
- A `_blank` link whose click the page stops from propagating (`stopPropagation()` in its own
  handler) never reaches the bubble-phase listener. The browser then opens its own pop-up, which
  fails as described above.
- The broker is active only when the parent is a CodeMie origin. The own-tab `w-` wrapper never
  gets it, so `window.open` there keeps the browser's behaviour.

The CodeMie page opens `/apps/{id}/view?path=<target>`, with `version=<version id>` pinning the
version that asked, in a new CodeMie window, which is a normal launch with that `path`. If the
pinned version is no longer the active one when the window loads or is reloaded, the window does
not launch; it shows "version no longer available" with an action that opens the current version
instead (it never switches versions silently). The query and fragment of `?path=` are untrusted
input: any link can open a hosted app at any page, query and fragment the backend accepts, so
apps must treat them like any other URL input.

CodeMie opens a brokered window only while the CodeMie page has user activation (the click or
key press that led to the request), and limits how many windows one viewer may open in a short
time; the current numbers are in the UI (`codemie-ui` MR !2301). A request beyond the limit, or
without activation, opens nothing. The content has already cancelled the browser's own action
by then, so such a click does nothing.

`LaunchRequest.path` is a page of the version as the content names it:
path, query and fragment together. The backend alone decides whether it can be opened: at most
4096 characters for path, query and fragment together, printable ASCII without spaces or
backslashes, starting with one `/`, and its path and query must pass `local_target`
(`core/hosted_applications/paths.py`), the same rule the content gateway applies to every request
(path decoded once with no `.`, `..` or empty segments, no encoded slash, backslash or NUL, never
under `_platform`). The fragment never reaches the gateway. Anything else is
`422 INVALID_LAUNCH`. The ticket and its viewing session store the path as `target_path`, the
readiness page loads it (written as a script-safe JSON string), and the own-tab redemption
redirects to the viewer at that path. The broker adds no sandbox flag and no permission: the new
window is a separate launch with its own ticket and audit record, and the access rule is checked
again. Its viewing session is not separate in the browser, though: all CodeMie windows of one
version share one embedded-cookie slot on that version's origin, and the latest launch's cookie
is the one every window sends.
Two CodeMie windows that show the same version share that origin's storage (BroadcastChannel,
localStorage, IndexedDB), which is how a deck's presenter view finds its main window.

##### The relay between brokered windows

The opened page and the page that opened it talk through a `BroadcastChannel` named
`codemie-hosted-windows` on the version's content origin. Both are CodeMie windows of the same
version under the same top-level CodeMie site, so they share it. CodeMie does not see these
messages.

- The CodeMie window opened for a channel carries `opener=<channel>` in its address. The backend
  never receives or stores the channel: the CodeMie page names the content frame
  `codemie-hosted-<32 hex>` for a normal launch and `codemie-hosted-<32 hex>-opener-<channel>`
  (`[A-Za-z0-9-]{8,64}`) for a window opened for a channel. It grants nothing: it only names a
  relay channel.
- On every page load of an embedded launch the broker copies that name into the tab's
  `sessionStorage` (`codemie-hosted-opener`): the opener form stores the channel, the plain form
  removes it, and any other name (the app renamed its window) keeps what an earlier page stored.
  `sessionStorage` belongs to one top-level window, so the main window never takes the channel of
  a window it opened, although all CodeMie windows of a version share one embedded cookie.
- The broker then defines `window.opener` as a stand-in for the opener, only when the browser's
  own `opener` is `null` (it always is inside the CodeMie frame). Because the hook runs before the
  page's first script, the stand-in `window.opener` and the `window.open` wrapper already exist
  while the page boots.
- `postMessage(data, targetOrigin)` on either stand-in (also the `{targetOrigin, transfer}` form)
  relays `{channel, from: 'opener' | 'child', data}`. `targetOrigin` must be `*`, `/` or the
  content's own origin; any other is dropped silently, as the browser drops a message for another
  origin. A transfer list cannot cross a `BroadcastChannel`: it is dropped with one console
  warning per page, and the data is still sent (cloned, not transferred).
- The other side dispatches a `message` event on its `window` with that `data`,
  `origin` set to the content's own origin, and `source` set to its stand-in for the sender (the
  object `window.open` returned, or `window.opener`), so `event.source === w` checks hold.
- `closed`: each page posts `{channel, from, state: 'open'}` on `pageshow` and
  `{state: 'closed'}` on `pagehide`. The other side's stand-in follows it. Before the first
  `'open'` it is `false` (the window is still loading). The opened page's `window.opener.closed`
  follows the opener's page the same way. `close()` on `window.opener` does nothing, as a script
  cannot close its opener.
- Unsupported: the stand-ins have no `location`, `document`, `print()`, `name` or frames, so
  direct DOM access or navigation of the other window does not work; `MessagePort` and other
  transferables do not reach the other side; a message posted before the other page has loaded
  is lost (as it is with real windows, so apps wait for a "ready" message). When the opener page
  is replaced (a navigation or reload of the main window), the new page does not know its old
  stand-ins: the opened window's `window.opener.closed` turns `true` and its messages go
  nowhere.

Known limitation: when two windows of one version launch at the same moment, the later
redemption replaces the shared cookie before the earlier window reads `/_platform/view`, so the
earlier window can open the other one's page. Reloading it fixes this. The race was not
reproduced.

Known limitation: a named window (a presenter view) that the user moved to an external site
through its address bar is no longer a CodeMie window of that app. The next request for that name
does not reuse it: Chrome leaves that window on the external site, WebKit opens a second window.

### Authorization on every content request

A content request is served only when all of these hold at that moment:

1. The session cookie matches a stored, unexpired, unrevoked view session for this version host.
2. Its login binding is still valid and was issued after the user's last logout cutoff.
3. The application is active and its `access_revision` matches the session.
4. The access rule holds for the session's user, evaluated in the same statement that loads the session.
   A manager preview needs `manageable`; a published view needs `readable`. Managers read the working
   version and, when the application is suspended, are the only ones who can still open it. A viewer needs
   the live version.
5. The viewer is an eligible user (active, not deleted, not external) in `users`; membership comes from
   `user_projects` in that same statement, so no membership cache is involved.
6. The version's validation policy is still permitted by the policy registry.
7. The stored files match the accepted manifest digest.

At most two queries run per content request. No token claims are consulted for access; the credential's
principal id is the only identity input. HEAD, range, conditional (304) and error responses all pass through
the same checks and carry the same security headers.

### Access model

An application belongs to one `project` and records its creator in `created_by`. Who can do what is decided by
`core/hosted_applications/access.py`, which the model, the lists, the management transaction and the gateway
all use. The module never imports the model: the model implements the platform `Owned` interface by delegating
to it, and `Ability.PERMISSIONS["HostedApplications"]` maps roles to actions.

| Role | Who | Can |
|---|---|---|
| Creator (owner) | `created_by.id` equals the user | Everything a manager can. Sharing is not extra: the creator is one of the sharing managers below. |
| Manager | The creator, an admin of the application's project, or a platform administrator (maintainers included) | Open the working version, upload and select versions, activate, edit metadata and covers, delete, publish to or unpublish from the marketplace. |
| Sharing manager | The creator, an admin of the application's project, a platform administrator or a maintainer (`access.sharing_manager` in SQL, `access.is_sharing_manager` in Python) | Share with named people and by link, unshare, see who has access, search people to share with, get and revoke the share link (`can_share`). An edit (WRITE) grant does not make a person a sharing manager. |
| Viewer | `shared` and a member of the project, `is_global`, or a live grant (by name or by link); never while suspended | Launch the live version. |
| Download grantee | A person whose own by-name grant carries `can_download` (`access.download_grantee` in SQL); never while suspended | Download the live original only (`/original`). Not a manager, not a sharing manager, no named-version download. |
| Nobody | External users; users who are inactive or deleted | Not found, including every list. |

Two SQL conditions encode this, `manageable` and `readable` (`readable` includes `manageable`), joined to
`users` and `user_projects`; `manageable` takes the action (WRITE to change the app, DELETE on the delete path) so a
later per-person edit grant can never imply delete. The same rule has Python predicates for loaded objects
(`is_owned_by`, `is_managed_by`, `is_sharing_manager`, `is_shared_with`, and `is_granted` behind the action-aware `Role.GRANTED` of
`Ability`, registered under READ only). Both read the roles from the same rows: the predicates, the response
abilities, the list scopes and the administrator check of suspend and reinstate take the caller's
platform-admin, project-admin and membership flags from `users` and `user_projects` (`platform_user`), never
from the request's IdP roles or `ENV=local`. An application the caller may not read is answered `404`, as if it
did not exist.

| Setting | Changed by | Effect |
|---|---|---|
| `shared` | `PATCH` by any manager | Project members may open the live version. Needs a project the caller may use. |
| `is_global` | `POST /marketplace/publish` and `POST /marketplace/unpublish` by a manager | Listed in the marketplace; every eligible internal user may open it. Publishing needs no active version; opening does (`NO_ACTIVE_VERSION`, 409). |
| `categories` | 0–3 shared-platform category ids on `POST`/`PATCH`; replaced wholesale (1–3 ids) by `POST /marketplace/publish`; left untouched by unpublish | An unknown id, on any of the three, answers 422 `INVALID_CATEGORIES`. A `PATCH` of a published app that would leave it with no existing category — including one that never names `categories` while every stored id has since vanished — answers 422 `INVALID_CATEGORIES` "A published application needs at least one category". Publish's idempotency digest covers the categories as sent, so the same key with a different list or order is `IDEMPOTENCY_CONFLICT` (409). Every reply (including an app created without categories) carries `categories` as `[{"id","name"}]` in stored order; an id that no longer resolves is skipped, not an error. |
| `security_state` | Platform administrators only | `suspended` removes the viewer term. Managers keep access. |

Deleting a platform category (`CategoryService.delete_category`, `service/assistant/category_service.py`) is
refused 409 "Cannot delete category" while a live (non-deleted) hosted application still carries it, the same
guard already applied to assistants and workflows; a soft-deleted hosted application does not count. The check
takes no row lock.

`POST /{id}/activate` makes an accepted version live (`activate(tx, app, version)` in `publication.py`, which
also moves the working version). A suspended application refuses `activate`, `publish`, turning `shared` on and
moving to another project with `APP_SUSPENDED` (409); unpublishing, turning `shared` off and deleting stay
allowed. The list lives once, `SUSPEND_GATED_ACTIONS` in the access module, and every application response carries
it as `suspension_refuses` (the refused actions while suspended, else empty).

Lists take a `scope`: `mine` (created by the caller), `project` (applications of the caller's projects; for a
platform administrator or maintainer, every project's applications, private ones included, as for skills),
`marketplace` (`is_global`) and `shared` (applications the caller holds a live grant on and did not create). Each
is filtered by `readable`, so a scope can never return more than the access rule allows. Every scope also takes a
repeatable `category` filter (any-of, up to 50 ids, each at most 256 characters), combined with `project`; an
uncategorized application is excluded once any category is selected, and an unknown id answers 422
`INVALID_FILTER`. The selection joins the page cursor's scope only when non-empty, so a cursor minted before the
filter existed still works; a cursor from one category selection is refused `INVALID_CURSOR` under another.
Opening by id uses
`manageable` for managers and `readable` for everyone else. There is no moderation list: platform administrators
suspend, reinstate and revoke a share link from the application's own actions, and find any application in the
Project tab or open it by its URL.

Unpublishing, unsharing, deleting, suspension, losing project membership and policy revocation take effect on the
next request of every open viewing session, because the per-request check reads all of them from the database.
Signing out of CodeMie writes a durable cutoff that ends every viewing session of that user, on every device.

Admin suspend and reinstate (`POST /admin/hosted-applications/{id}/security/{suspend|reinstate}`, platform
administrator, a reason required; Suspend and Reinstate dialogs in the UI) sets only `security_state`: sharing and the marketplace flag are left as
they were, so a reinstated application is exactly as it was. Reinstating is refused for the creator
(`INDEPENDENT_REVIEW_REQUIRED`). A reinstate may name a version (`version_id`, default the current live one) to
make active, and may delete the previous live version (`delete_previous`, through `retire_version`). The
idempotency digest covers `{reason, if_match, version_id, delete_previous}`, and the audit record names the
administrator and the version made active.

The access rule is not a tenant boundary beyond the project: `is_global` means every eligible internal user in
the `users` table (active, not deleted, not external; service accounts included), so tenants that share one CodeMie deployment share the marketplace. The principal is the CodeMie
user id; hosted data does not depend on the token issuer.

Known gap: a user who is disabled or deleted only in the sign-in provider stays active in `users`
until a CodeMie admin deactivates them. That user cannot sign in again, so cannot start a new viewing
session. Existing access ends with the current viewing session or at sign-out.

### Named grants and share links

Sharing with named people and by link uses the platform's shared modules, not hosted code of its own; assistants
share by name through the same modules.

- Named grants: `service/permission/named_grant_service.py` with the `NAMED_GRANT_TYPES` descriptor registry
  (`named_grant_types.py`; hosted descriptor `service/hosted_applications/grant_descriptor.py`). Hosted sharing is
  for sharing managers (the creator, project admins, platform admins and maintainers; assistants stay owner only).
  A reader who is not a sharing manager gets 403 "Only the app's managers (its creator, admins of its project,
  platform admins and maintainers) can share it or manage its access"; a caller who cannot read the app gets 404.
  People search never returns the creator, and a manager other than the creator who names the creator gets 400
  `CREATOR_ALREADY_HAS_ACCESS`. A grantee must be an active, not deleted, internal user. `live_grants` (in `rest_api/models/permission.py`) is the
  one statement of a live grant: it counts only for an eligible internal user. The SQL viewer term, `scope=shared` and the Python grant term are built on it. Hosted code reads the
  caller's grants once per transaction on its own pool (`named_grant_service.apreload`) and passes them as
  `Ability(user, grants=...)`; any other `Ability` check loads the user's grants of a class itself, once per
  `Ability` object (`named_grant_service.load_class_grants`).
- Per-person download: `POST` and `DELETE /{id}/download-access` (sharing managers, body `{"user_ids": [...]}`, answer
  is the shared-with list) allow and stop a person's download of the live original
  (`service/hosted_applications/download_grants.py`, `catalog.allow_download` / `stop_download`). The flag is the
  `permissions.can_download` column on the person's own READ grant, not a new level: `Action`, the PG enum
  `codemie.action` and the level order are untouched, WRITE is never used, and none of the shared statements of
  `named_grant_service` names the column (their inserts omit it, so it defaults to false, and the upsert's
  `set_` does not name it, so a re-share or a link-to-name upgrade keeps it). Allowing someone with no grant shares
  with them by name first through `agrant` (so validation, the creator rule and the `grant.added` event come
  with it). Allow is refused while the app is suspended (409 `APP_SUSPENDED`, the `share_on` gate); stop and
  `DELETE /share` always work. Removing the person deletes the row and ends the download. Each change writes
  `hosted_application.download.allowed` or `.stopped` (actor, person, project, `before` / `after`, time); a repeat
  writes nothing. `GET /{id}/shared-with` shows `can_download` beside each person. A grantee or viewer calling these routes gets 403, as on `/share`.
- Share links: `service/permission/share_link_service.py` with the `SHARE_LINK_TYPES` registry
  (`share_link_types.py`). A link type is also a named-grant type: the sharing rule, the suspend refusal
  (`before_grant`), the audit attributes and the recipient rule come from the grant descriptor, and the hosted link
  descriptor (`service/hosted_applications/share_link_descriptor.py`) adds only the link events, the readability
  check, `tx.lock_app`, the link answers. A sharing manager gets or creates the
  live link (`POST /{id}/share-link`, refused while suspended) and reads it (`GET /{id}/share-link`).
  `DELETE /{id}/share-link` (any sharing manager, under the same rule and message as the other sharing routes, so a
  leaked link is stopped without suspending the app) calls `arevoke`, the one revoke step: it tombstones the link and
  removes every grant the link made, each audited with the revoker as actor. Opening (`POST /share-links/open`, token in the body) by an eligible internal user
  who cannot read the app yet locks the app row, re-reads the link and writes one link grant
  (`ON CONFLICT DO NOTHING`, so a by-name grant wins); the grant row's creator is the link's owner, the opener is
  its principal and the audit actor. Unknown, revoked, deleted or suspended all answer the same 404
  `SHARE_LINK_NOT_AVAILABLE`.
- A by-name grant replaces a link grant for the same person, so it survives a link revoke. Removing a link
  recipient by name ends their access, but they can come back through the live link until it is revoked.
- Generic permissions API: `POST /v1/permissions` refuses hosted (and assistant) grants; `DELETE
  /v1/permissions/{id}` removes one, audited, for a sharing manager of the app; for an orphan grant (no app row) only a platform admin or
  maintainer. A refusal stays 401 "Access denied".

### Lock order

Every management mutation takes locks in one order, which is also the order the retention, purge and admin
paths use: the quota-holder row (the creator's `hosted_application_user_state` row, `FOR UPDATE`, which also syncs the
quota), then the application row (`FOR NO KEY UPDATE`), then access is checked again on the locked row
(`managed_app(app_id, user, lock=True)`). The quota holder is the creator, not the caller: a project admin or
platform administrator who edits someone else's application never locks their own row, and uploads are charged
to the creator's quota. A write by a user with no recorded hosted identity is refused with `401`. `retire_version`
(`retention.py`) takes no locks of its own, so the caller holds them; it refuses a version that is live,
selected or has a ready or running job (`VERSION_IN_USE`, 409), and both retention (as the system actor) and
reinstate (as the administrator) call it.

### Card covers

The card image is chosen in this order:

1. a cover image a manager uploaded for the application;
2. a validated raster bundled in the upload (`preview.png`, `thumbnail.*`, `cover.*`, … up to 1 MiB, 2048 px);
3. the automatic cover captured for the version during validation (the same integrity check, and the
   cover bounds: a JPEG up to 1 MiB and 2048 px per side, with no area limit; managers see the
   selected version's, viewers the active version's);
4. the application's initials.

Cards still never launch the application: the automatic cover is a picture stored at validation time, and
the gateway has no static-preview mode. A launch costs a ticket redemption and live authorization of every
file it loads on the hosted database pool, which a card grid must not multiply. Only an explicit Open or a manager's Preview launches an application, and every launch is
audited.

A manager sets the cover with `PUT /v1/hosted-applications/{id}/cover` and
`DELETE /v1/hosted-applications/{id}/cover`. Both need `If-Match` (the application ETag) and an
`Idempotency-Key`, work only on active, non-suspended applications, change the application's revision
and are audited as `app.cover.update` / `app.cover.delete` without the image. The upload is the raw
image body with `Content-Type` exactly `image/png`, `image/jpeg` or `image/webp`; the file signature
must match that type and the structure and header dimensions are checked without decoding the image
(`415 UNSUPPORTED_MEDIA_TYPE`, `422 INVALID_COVER`, `413 COVER_TOO_LARGE` above 1 MiB, `409 QUOTA_EXCEEDED` past the quota holder's storage quota). Both return
the application with `has_cover`; removing a missing cover is a no-op. `GET .../thumbnail` serves the
uploaded cover before any bundled raster and the automatic cover, to managers while the application is active and to viewers
under the same visibility rule as bundled rasters.

### Original download

A manager can download the file that was uploaded, not the processed output:

- `GET /v1/hosted-applications/{id}/original` serves the live version.
- `GET /v1/hosted-applications/{id}/versions/{version_id}/original` serves a named version.

Only the application's managers may call them, and a person allowed to download it (`can_download`, see Named grants) may call the live route only; anyone else gets the usual bare `404 NOT_FOUND`. A grantee gets the same bare 404 for a named version (the live version's id too) and while the application is suspended; every later refusal (`NO_LIVE_VERSION`, `VERSION_NOT_DOWNLOADABLE`, `STORAGE_UNAVAILABLE`, `DOWNLOADS_BUSY`) is the one a manager gets. A manager is resolved first, so manager downloads (named versions and suspended apps included) are unchanged. A 200 is
`text/html` or `application/zip` (taken from the version's `artifact_kind`, never from the file name) with an
`attachment` `Content-Disposition`. The first storage window is read before the response starts, so a storage
failure on the first read is a JSON 503 and not a short 200.

The application response carries two flags so clients need not repeat the rule: `can_download` on a version and
`can_download_live` on the application (sent to managers, and to a download grantee while the app is not suspended; absent for everyone else). Both come from the same predicate the routes use: a validated, clear,
completed upload whose stored source matches the recorded digest and size, held by the current storage volume.

Every refusal has a `details.code`. `Retry-After: 5` is sent only where retrying can help.

| Status | `details.code` | Meaning | Retry |
|---|---|---|---|
| 404 | `NO_LIVE_VERSION` | The application has no live version | No |
| 404 | `VERSION_NOT_DOWNLOADABLE` | The version has no stored original (not accepted, not clear, not completed, or no matching upload) | No |
| 503 | `STORAGE_UNAVAILABLE` | The version belongs to another private storage volume | No |
| 503 | `CONTENT_UNAVAILABLE` | The stored original's size differs from the record, or storage failed | Size mismatch: no. Read failure: yes |
| 503 | `ORIGINAL_MISSING` | The original object is missing from storage | No |
| 503 | `DOWNLOADS_BUSY` | Download capacity is full | Yes, after `Retry-After` |

Downloads use their own `ContentCapacity` (`ContentLimits.download_*`: 8 in total per process, 2 per user, 5 s queue)
and each stream has a 300 s deadline. The readers are counted in the object-storage executor size. A refusal for
`DOWNLOADS_BUSY` is logged at WARNING without a traceback.

## Lifecycle

```mermaid
stateDiagram-v2
    [*] --> uploading
    uploading --> queued: upload complete
    uploading --> canceled: canceled or upload expired
    queued --> validating: worker claims job
    validating --> accepted: checks pass
    validating --> awaiting_configuration: several roots or entry pages
    awaiting_configuration --> queued: manager picks root and entry
    validating --> rejected: artifact problem
    validating --> failed: infrastructure problem
    failed --> queued: retry
    accepted --> [*]
    rejected --> [*]
```

```mermaid
stateDiagram-v2
    direction LR
    state active {
        clear --> suspended: Admin suspend
        suspended --> clear: Admin reinstate
    }
    [*] --> active
    active --> purging: Delete
    purging --> purged: files proven deleted
```

Delete (`DELETE /v1/hosted-applications/{app_id}`, answered `202`) is irreversible: it moves an
active application, shared or not, straight to `purging`. In the same transaction it clears the version
pointers, bumps `access_revision`, revokes the live share link (with the grants it made), removes every other
grant (each audited), cancels jobs and
fences upload attempts. The application is at once absent from every list and every lookup by id
(`404`), and open viewing sessions are denied on their next content request. The background purge then
removes files and versions, refunds the bytes to the creator's quota and reaches `purged`;
`GET /{app_id}/deletion-status` reports progress. A purged row keeps only its id, its project,
the creator's id (the creator's username and name are cleared, enforced by a CHECK constraint), its sharing flags
and timestamps while audit records refer to it; it is deleted 180 days after the purge, with them and with its
`share_links` rows (deleted explicitly before the application row, since `share_links` has no foreign key to it).

## Security boundaries

```mermaid
flowchart LR
    subgraph Trusted["Trusted: CodeMie origin"]
        UIApp["CodeMie UI"]
        Scaffold["Scaffold srcdoc<br/>(generated, nonce CSP)"]
    end
    subgraph Untrusted["Untrusted: per-version content origin"]
        App["Uploaded HTML/JS"]
    end
    subgraph Server["Server side"]
        API["Management API<br/>CodeMie session + mutation guard"]
        GW["Content gateway<br/>view-session cookie only"]
        Val["Validator sandbox<br/>no credentials"]
    end
    UIApp --> Scaffold --> App
    UIApp --> API
    Client["CodeMie Code and SDK clients<br/>Bearer, or cookie + marker without Origin"] --> API
    App --> GW
    API --> Val
```

| Control | Where |
|---|---|
| Separate registrable content domain, checked at startup against the public suffix list, `FRONTEND_URL`, the identity provider and the other first-party URLs | `core/hosted_applications/settings.py` |
| One origin per version; host-only `__Host-` cookies; the session is bound to the version host | `content.py`, `launch.py` |
| CSP on every content response: `default-src 'none'`, `script-src 'self' 'unsafe-inline'` (no `unsafe-eval`), `connect-src 'self'`, `frame-ancestors` = CodeMie origins, `worker-src 'none'`, `form-action 'none'`, `sandbox allow-scripts allow-same-origin allow-popups`; plus `nosniff`, `no-referrer`, COOP/CORP same-origin, `X-DNS-Prefetch-Control: off`, and a `Permissions-Policy` requesting denial of camera, microphone, geolocation, payment and USB and allowing fullscreen for the content's own origin only (`fullscreen=(self)`); enforcement depends on browser support. See *Presentation controls* below | `content.py` |
| Iframe sandbox without top navigation or forms; pop-ups allowed but kept inside the sandbox (no `allow-popups-to-escape-sandbox`); explicit iframe permission denials for camera, microphone, geolocation, payment and USB, with fullscreen delegated to the content origin only; postMessage source and origin checks | `utils/hostedApplicationFrame.ts`, `HostedStaticCover.tsx`, `HostedApplicationViewer.tsx` |
| Mutation guard on every mutation: no duplicated critical header, an exact content type (JSON, or the raw artifact or cover image type), and one of three request shapes: a browser request with the exact UI `Origin` and Sec-Fetch headers, a Bearer token without a cookie, or CodeMie Code's SSO shape (see below). `If-Match` + `Idempotency-Key` on writes | `rest_api/security/hosted_applications.py`, routers |
| Every query filtered by the access module's `readable` / `manageable` conditions; an unreadable application is `404`; external users are refused at the `hosted_actor` dependency | `access.py`, `catalog.py`, `repository.py` |
| Upload limits enforced on decompressed bytes: 20 MiB HTML, 100 MiB ZIP, 500 MiB expanded, 50 MiB per file, 5000 files, ratio 100; no symlinks, devices, absolute or backslash paths, encrypted entries, nested archives or case collisions | `core/hosted_applications/validation.py` |
| Malware and secret scanning are mandatory and fail closed when the scanner is unhealthy or its signatures are older than 48 hours | `hosted_apps_validator/scanner.py` |
| Per-process content capacity: 64 requests in flight, at most 16 of them for one viewer, a 5-second queue and a 120-second request limit. No per-request counters in Redis or the database: floods from outside are the edge's job, as for every CodeMie route | `admission.py`, `content.py` |
| Per-person limits that bound stored rows and validator work: 500 applications per creator, two validations at a time, plus the storage quota of the creator | `catalog.py`, `uploads.py` |

**Mutation guard and the CodeMie Code write path (EPMCDME-17230):** `guard_mutation` first refuses a
duplicated critical header (`Origin`, `Content-Type`, `Authorization`, `Cookie`, `Sec-Fetch-Site`,
`Sec-Fetch-Mode`, `X-CodeMie-Client`) and an inexact content type, then judges the request by its shape:

| Shape | Rule | Used by |
|---|---|---|
| No cookie, and no `Origin` or an empty one | `Authorization: Bearer` is required | CodeMie Code after a token login; SDK token clients such as the Python SDK's hosted-apps service (`codemie-sdk/sdk/codemie-python/src/codemie_sdk/services/hosted_application.py`) |
| A non-empty cookie and no `Origin` header | No `Sec-Fetch-Site` header, and exactly one `X-CodeMie-Client: codemie-cli` (`CODEMIE_CLI_CLIENT_VALUE`, `core/constants.py`) | CodeMie Code after an SSO login, with any cookie name (`codemie_access_token` locally, `_oauth2_proxy*` behind oauth2-proxy) |
| Anything else | `Origin` is exactly a UI origin (`FRONTEND_URL`), `Sec-Fetch-Site` is `same-origin`, `same-site` or `cross-site`, and `Sec-Fetch-Mode` is `cors` or `same-origin` | The CodeMie UI |

Neither non-browser shape is "the" CLI path: CodeMie Code takes the Bearer shape after a token login
and the SSO shape after an SSO login. On the SSO shape, `Origin` and `Sec-Fetch-Site` count when the
header is present, even when it is empty or `null`. The marker must match exactly, case included:
`codemie_cli`, `Codemie-CLI` and an empty value are refused. An `Authorization` header that an ingress
adds next to the cookie does not change the outcome; the identity layer resolves it. A request that
carries `Origin` gets the browser rule whether or not it carries the marker.

No browser can send the SSO shape:

- Browsers attach `Origin` to every request whose method is not GET or HEAD: same-origin and
  cross-origin requests and form posts, with `null` from sandboxed and opaque contexts. `Origin` is a
  forbidden header, so page script can neither set nor remove it, and every browser write reaches the
  browser rule.
- `Sec-Fetch-Site` is a forbidden header too, set on every request to HTTPS or localhost. It is the
  second signal, not the first: over plain HTTP, browsers send no Sec-Fetch-* headers.
- Neither the marker nor the exact content types are CORS-safelisted. A cross-origin request that
  carries them needs a preflight, which only `WEBAPP_CORS` origins pass (`rest_api/main.py`), and HTML
  forms and no-cors fetches cannot send them. The origins CORS does allow still send `Origin`.
- Hosted-app pages run on their own `v-` origin on the content domain, which is not a UI origin.

Clients send the marker only on `/v1/hosted-applications` management writes, never as a default
header on every request, so the analytics labels of other requests do not change. The value
`codemie-cli` is frozen: if CodeMie Code's client label is renamed, this value stays, because
changing it would refuse hosted writes from released clients.

Refusals stay 403 `CSRF_REJECTED` ("The request could not be verified") and 415
`UNSUPPORTED_MEDIA_TYPE`. Each one logs a single info line, `Hosted mutation refused: rule=<bearer|cli|browser>
reason=<reason>`, with a fixed reason and never a header value. A request that carries the marker
with an `Origin` outside the UI origins logs `rule=cli reason=origin_present`.

Deployment preconditions:

- Every hop between a browser and the API forwards `Origin` and `Sec-Fetch-Site` unchanged, for every
  origin, and lets CORS preflights reach the API.
- `Origin`, not SameSite, refuses hosted-app pages and other sites. The `_oauth2_proxy*` cookies use
  oauth2-proxy's own SameSite setting, not CodeMie's.
- Sign-out on Keycloak, OIDC or Entra ID without JWKS (D2): the login handoff copies the browser's
  `_oauth2_proxy*` cookies to CodeMie Code (`rest_api/routers/auth.py`). Their `platform_jwt` identity
  has no `sid` and takes `issued_at` from each accepted request, so the per-principal cutoff that a
  sign-out sets (now + 5 s, `service/hosted_applications/launch.py`) refuses CodeMie Code's writes for
  those five seconds only. A UI sign-out ends them only when oauth2-proxy ends the session on the server,
  through a server-side session store or a refresh that fails after the IdP's end-session. Otherwise
  the copied cookie keeps working, as it already does for every other CodeMie API call. `jwks` tokens
  without a `sid` behave the same once the ingress refreshes them; tokens with a `sid` stay refused.
  Whether each supported oauth2-proxy setup ends the session is unverified: sign out in the UI, wait
  10 s, then run one CodeMie Code hosted write.
- In local mode, the login handoff gives CodeMie Code the browser's own token. A UI sign-out tombstones
  that token's `sid` binding (`service/hosted_applications/launch.py`), so CodeMie Code's next hosted
  write gets 401 `AUTHENTICATION_REQUIRED` until it signs in again.

**Presentation controls (EPMCDME-17157):** hosted decks need their own "full screen" button
(`document.documentElement.requestFullscreen()`) and a presenter pop-up (`window.open`). Content
responses therefore send `Permissions-Policy: camera=(), microphone=(), geolocation=(), payment=(),
usb=(), fullscreen=(self)` and end their CSP with `sandbox allow-scripts allow-same-origin
allow-popups`; the `w-` wrapper sends the same sandbox and delegates fullscreen only to its framed
`v-` origin. Rationale: fullscreen is limited to the content's own origin and only follows a user
gesture, and the browser always shows its exit hint, so it grants no data access. Pop-ups inherit
the opener's sandbox flags because `allow-popups-to-escape-sandbox` is never granted, and any
content they load gets the same headers, so a pop-up gains nothing the frame did not already have. Camera, microphone, geolocation, payment and USB stay denied. Top navigation and
forms stay blocked. Windows of the content's own pages are opened by CodeMie instead of the sandbox;
see *Windows the content opens itself* under *Open an application*.

**Browser qualification:** The own-tab implementation uses a trusted, cross-origin `w-` wrapper with explicit
iframe permission denials and a hash-authorized route script. Isolation probes pass in current
Chrome and Firefox. Local HTTP Safari/WebKit child authentication
fails; supported HTTPS qualification remains open. WebKit's
[current PermissionsPolicy implementation](https://raw.githubusercontent.com/WebKit/WebKit/main/Source/WebCore/html/PermissionsPolicy.cpp)
does not implement the declared response policy for ownerless documents. Native Safari still
requires its own qualification. Uploaded JavaScript must never enforce this boundary itself.

The isolation boundary is the scaffold's child frame, not the scaffold. The scaffold is an
`about:srcdoc` document on the CodeMie origin: the UI reads it to confirm its child frame before
posting a ticket, and it relays the app's ready signal to the exact UI origin. Its
`sandbox="allow-scripts allow-same-origin"` therefore does not isolate it, and Chrome logs "An iframe
which has both allow-scripts and allow-same-origin for its sandbox attribute can escape its
sandboxing" for it. That is expected: the scaffold runs only code CodeMie generated, under its own
nonce CSP. Uploaded code runs one level down, on its own version origin, under its own sandbox.

Residual risks:

- An app can still leak data it was given through channels CSP does not cover: WebRTC (the CSP
  `webrtc` directive is not implemented by Chromium or Firefox, so the gateway does not send it) and
  DNS lookups. It can also draw a convincing fake dialog inside the CodeMie page. The viewer header always names the creator and states that
  the content is provided by them.
- Rotating `HOSTED_APPS_CREDENTIAL_SECRET` invalidates sessions and idempotency replays; see the
  runbook for the procedure.

## Frontend

The route table, tabs, access predicates and sharing components are kept in the design spec, section 10.1
(`docs/superpowers/specs/2026-11-06-EPMCDME-15659-hosted-apps-design.md`). In short:

| Route | Component | Purpose |
|---|---|---|
| `/apps`, `/apps/project`, `/apps/marketplace`, `/apps/shared`, `/apps/platform` | `HostedApplicationsPage` | My apps, Project, Marketplace, Shared with me (API scopes `mine`, `project`, `marketplace`, `shared`) and Platform apps |
| `/apps/new` | `HostedApplicationsPage` + `HostedMetadataDialog` | Create dialog (deep-linkable) |
| `/apps/share/:token` | `HostedSharePage` | Share-link redemption |
| `/apps/:id` | `HostedApplicationViewer` | Embedded viewer inside CodeMie navigation |
| `/apps/:id/preview/:versionId` | `HostedApplicationViewer` | Manager preview of one version |
| `/apps/:id/manage` | `HostedApplicationDetails` | Details, versions, sharing and marketplace, lifecycle, admin actions |
| `/applications` | redirect | Old entry point, redirects to `/apps` |

```mermaid
flowchart TB
    Page["HostedApplicationsPage"] --> Sidebar["HostedApplicationsSidebar<br/>SidebarNavigation + Filters"]
    Page --> Results["HostedCatalogResults"] --> Card["HostedApplicationCard (shared Card)"] --> Cover["HostedApplicationCover"]
    Page --> CardActions["useHostedCardActions<br/>share, publish, delete"]
    Details["HostedApplicationDetails"] --> Overview["HostedApplicationOverview (DetailsSidebar)"]
    Details --> Versions["HostedVersionList (StatusBadge)"]
    Viewer["HostedApplicationViewer"] --> Frame["hostedApplicationFrame.ts<br/>scaffold"]
    Viewer --> Launch["hostedApplicationLaunch.ts<br/>validate + submit ticket"]
    Page & Details & Viewer --> Store["store/hostedApplications.ts (Valtio)"] --> Api["utils/api.ts"]
```

The store owns server state that several screens share (capabilities, catalog page; abilities, `can_share`, `can_moderate`, `suspended` and `has_active_version` come with each application) and fences every response with an authentication epoch, so a response that arrives
after a sign-out or user switch is dropped. While `features:hostedApplications` is off, the store
never calls the hosted API: the Applications page shows only Platform apps, and the viewer and
details routes send people there.

## Background processing

`HostedApplicationsRuntime` starts two validation loops and one maintenance loop per API replica. All of them coordinate through the database (`SKIP LOCKED`,
leases, fencing tokens), so any number of replicas can run them. On object storage it also starts the storage
sweep, which runs on the leader replica only (see Storage).

| Loop | Does |
|---|---|
| Validation | Claims queued jobs, drives the validator, writes accepted files, finishes or fails versions. |
| Expiry | Fails jobs whose lease expired and cancels uploads past their deadline. |
| Cleanup | Deletes storage prefixes marked for deletion after proving no writer holds them, then releases quota. |
| Purge | Finishes deletion once every prefix of an app is gone. |
| Retention | Schedules removal of old accepted versions (keeps the newest 10), and rejected versions after 30 days. |
| Retry | Re-queues failed validations with backoff (up to 3 times). |
| GC | Removes expired tickets and sessions, scrubs idempotency replay bodies after 24 hours, deletes audit records older than 180 days and removes purged applications' rows after the same period. |

Each maintenance step runs in its own error boundary, so one failing step does not stop the
others.

## Configuration and deployment

The runbook, [`hosted-applications/README.md`](../../hosted-applications/README.md),
is the operational reference: every setting with its range, ingress rules, identity prerequisites,
storage qualification, secret rotation, rollout and monitoring. This section shows how the parts
fit together.

```mermaid
flowchart TB
    subgraph Edge["Ingress"]
        MI["Existing API ingress<br/>codemie.example.com"]
        CI["Wildcard content ingress<br/>*.apps-content.example.net"]
    end
    subgraph Pod["API pod (every replica)"]
        API["api container :8080<br/>HostDispatcher: management API or content gateway"]
    end
    subgraph VPod["Validator pod (one replica, no credentials)"]
        VAL["validator :8091"]
        AV["clamd 127.0.0.1:3310"]
    end
    PG[("PostgreSQL<br/>core codemie schema")]
    VOL[("Private object bucket<br/>S3 or GCS")]
    IDP["Identity provider<br/>JWKS keys (optional)"]
    MI --> API
    CI -->|Host preserved| API
    API -->|"Service codemie-hosted-validator"| VAL --> AV
    API --> PG
    API --> VOL
    API --> IDP
```

`hosted-applications/kubernetes.yaml` holds the objects next to the API release: the
validator Deployment (validator and clamd containers, one replica, no service-account token), its
ClusterIP Service and NetworkPolicy, and the wildcard content Ingress. The API
container gets its settings, including the bucket, through the chart's `extraEnv`. Build the validator and API images from the same commit. Both compute a digest
of the shared policy definition; validation rejects a policy version/digest mismatch. That digest is
not a hash of the whole implementation or image.

The feature adds six settings. Everything else comes from settings the platform already has, or is a
constant in the code (the runbook lists the constants):

| Concern | Source | What it decides |
|---|---|---|
| Switch | Customer config `features:hostedApplications` (`FEATURE_HOSTED_APPLICATIONS` overrides it) | Off by default, for the UI and the API together. When on, startup checks everything below; a configuration that cannot run safely keeps the feature off and logs which check failed. |
| Content origin and routing | `HOSTED_APPS_CONTENT_DOMAIN` | The separate content domain (D3). |
| UI origin | `FRONTEND_URL` (platform) | The only origin allowed to frame content and the only browser origin that may send mutations, the same origin the API trusts for CORS. Clients that send no `Origin` (a Bearer token, or CodeMie Code's SSO shape) take the non-browser rules; see *Mutation guard and the CodeMie Code write path* under *Security boundaries*. |
| Identity | `IDP_PROVIDER`, optional `JWKS_*` (platform) | Every `IDP_PROVIDER` works, with JWKS validation on or off. `JWT_ISSUER` is not read by hosted code. The `users` and `user_projects` tables serve the access rule and publisher names. Service accounts can launch applications they can read. The hosted identity comes from the token the platform accepted: the validated local JWT (`local`), `x-auth-request-access-token` (`keycloak`), `Authorization: Bearer` (`oidc`, `entraid-oidc`), or the token `JwksValidatingIdp` verified (any provider with JWKS on). Hosted applications check the token's `exp` only when the platform does (local JWT, JWKS); for a token the platform accepts without checking `exp`, the sign-in follows the platform session instead, renewed for 24 hours by each accepted request. Without a `sid` in a checked token, a viewing session lasts one token lifetime. Without JWKS validation, the API must be reachable only through the ingress. The content domain must not share a registrable domain with the identity provider. |
| Secrets | `HOSTED_APPS_CREDENTIAL_SECRET`, `HOSTED_APPS_VALIDATOR_KEY` | HMAC key for sessions, tickets and idempotency, and the key shared with the validator. Both come from the secret manager. |
| Storage and quota | `FILES_STORAGE_TYPE`, `HOSTED_APPS_STORAGE_BUCKET`, `HOSTED_APPS_QUOTA_BYTES` | The backend, the dedicated bucket for version files, and the per-creator quota (2 GiB by default) that version files and card covers share. |
| Workspace sends | `HOSTED_APPS_WORKSPACE_SEND_MAX_CONCURRENT`, `HOSTED_APPS_WORKSPACE_SEND_QUEUE_SECONDS` | Sends from a chat workspace one process runs at once (2) and how long another waits for a slot (30 s) before `SEND_BUSY`. |
| Validation | `HOSTED_APPS_VALIDATOR_URL` | The private validator Service, for example `http://codemie-hosted-validator:8091` (loopback in local development). Plain HTTP inside the cluster, like the platform's other internal services: the NetworkPolicy admits only API pods and the service key authenticates the API; a service mesh adds mTLS where one exists. |

The hosted database pool (10 connections, 2 s wait) is separate from the core pool on the same
database, so a saturated feature answers `503 SERVICE_BUSY` instead of taking core connections.

Database changes ship as three Alembic revisions in the core chain and run in the normal migration step:
`e3b7c1a95d42` creates the eight feature tables with their constraints and indexes (and the `pg_trgm` extension for
the search index), with the `filesystem`, `aws` and `gcp` storage providers; `f8d24a6c0b17` changes the tables
other entities share: it adds `HOSTED_APPLICATION` to `codemie.resourcetype`, creates the common `share_links`
table, adds `grant_source` / `source_link_id` with their CHECK and the `share_links` foreign key to the platform
`permissions` table, and sets `grant_source='name'` on existing assistant grants. `6158f5209f50` adds three nullable columns to `hosted_application_versions` (`preview_key`, `preview_size`, `preview_sha256`) with an all-or-none CHECK, and no backfill. The design spec, section 4, lists the first two. `a7d3c5e19b24` adds `permissions.can_download boolean NOT NULL DEFAULT false` under the `to_regclass('permissions')` guard (a constant default is metadata-only on PostgreSQL 11+: no rewrite, a short `ACCESS EXCLUSIVE` lock); its downgrade drops the column.

## Trade-offs of object storage

- No ReadWriteMany volume is needed. The cost is object-store latency for each Range window (8 MiB).
- Every S3 object is a multipart upload. This adds requests, but it gives a fenced commit.
- S3 relies on clock bounds (the grace period and the startup skew check). GCS uses fences instead.
- One replica walks the bucket per sweep period (the advisory leader lock); the others skip it.
- Use one bucket per deployment. Two deployments on one bucket read the same `.hosted/storage-id`,
  bind the same namespace, and each sweep deletes the objects of the other. A database restored to
  an older point turns newer attempts into orphans, and the sweep removes them after 1 day.
- The filesystem adapter is kept for development only. It is not supported in production.
- Azure is not supported yet. Hosted applications stay unavailable with `FILES_STORAGE_TYPE=azure`.

## Design questions and rationale

These answers describe the current code.

### Why a validator pod with two containers?

The validator checks static-bundle structure, paths, file types, expansion limits and manifests in
a sandboxed parser. The resident ClamAV daemon supplies malware scanning and updated signatures.
Neither check replaces the other. Both run in one private pod, once per deployment, not per API
replica and not per hosted application:

- **Not sidecars of the API pod.** A pod is ready only when all its containers are. ClamAV loads
  its signatures for minutes after every start, and a blocked signature download would keep the
  API pods out of service. A scanner compromise would also share the API pod's network and
  service-account token. In its own pod the validator has neither.
- **Two containers, not one.** clamd comes from the upstream ClamAV image, which ships its own
  updater and security fixes. A combined image would make CodeMie own ClamAV's patching and a
  process supervisor; the memory cost is the same either way. The clamd container's liveness
  probe checks both that clamd responds and that a live, non-zombie freshclam process exists; a
  stopped updater is treated as a container failure and restarts the container (both processes
  together) — the deliberately accepted minimal option over giving freshclam its own container.
  See the runbook ([`hosted-applications/README.md`](../../hosted-applications/README.md)
  §12, "Signature updater failure") for the operational signal and recovery steps.
- **One replica.** A validation result lives in the pod that produced it, so the follow-up file
  requests must reach the same pod. Queued uploads wait while the pod restarts.

Matching policy definitions and protocol are required; matching Git commits are a release
convention, not a runtime authentication check.

### Are sizes and other checks enforced first?

Yes. Before accepting artifact bytes, the authenticated version request checks manage access, canonical
filename, HTML/ZIP kind and suffix, declared size, optional SHA-256 syntax and quota reservation.
The limits are 20 MiB for HTML and 100 MiB for a compressed ZIP. Streaming receive counts actual
bytes and checks integrity; the validator repeats the input checks before scanning and running the
custom parser. ZIP extraction is bounded to 500 MiB total, 50 MiB per file, 5,000 hosted files and
a cumulative 100:1 expansion ratio. Path, collision, link/device/encryption, type and static-site
checks follow inside the sandbox. ClamAV itself also parses untrusted inputs, so its isolation and
resource limits matter. Uploaded bytes remain private until validation succeeds.

A send from a chat workspace follows the same order: the workspace selection is checked against the
limits from file metadata, chat uploads on their real bytes, and only then do `create` and `begin`
apply the application count, open-upload and quota checks.

### Usage analytics

An Open (`published_view` launch) feeds two stores. Postgres keeps all-time unique users and the last open in `hosted_application_user_interactions` (one row per app and user, `last_opened_at` only, no counter) (the audit trail is deleted after 180 days, so it cannot answer that). Elasticsearch answers the period figures (opens and unique users within the Analytics filters for the Insights list, and per day or week for the app's Usage tab) from the log-only metric `hosted_application_open_total`, emitted after the launch commits (`usage_events.py`). It has no OTel instrument, so no label can carry an identity. Attributes: `hosted_app_id`, `hosted_app_project`, `hosted_app_version_id`, `hosted_app_purpose`, plus the user fields; `project` is the project the open is attributed to by the budget attribution rule (`usage_events.attributed_project`): the app's project when the viewer is a member of it and the app is not global, otherwise the viewer's default project (omitted if neither exists), so the standard Insights filters and the role-based scope treat the open like any other event. Manager Preview launches are not counted. Usage is counted from the release across both stores.

Endpoints (aggregates and the owner's display name only, never a user name, email or id; `Cache-Control: no-store`):

- `GET /v1/analytics/hosted-applications/usage` (Insights, people-centric): a `TabularResponse` like the other Insights tables, grouped by `hosted_app_id` through `SecureQueryBuilder` (`AnalyticsQueryPipeline.secure_query`). The analytics role decides visibility (platform admin and auditor every open, a project admin the opens by users of their projects, a plain user their own) and `time_period`/`start_date`/`end_date` (default last 30 days), `projects` and `users` all apply; plus `sort` (`opens` or `unique_users`) and zero-indexed paging (`per_page` 1 to 1000). Elasticsearch ranks and the page is cut from the ranking (ties by app id); one PostgreSQL read per page adds the name, project, owner display name and `manageable` (name, project and owner are null for an app the viewer may neither read nor manage, unless they are a platform admin or auditor; the row and its figures stay) (the caller manages the app, so the UI links to its details page). Columns: `app_id`, `name`, `project`, `owner`, `opens`, `unique_users`, `manageable`. There are no all-time columns (the interactions table has no project or user) and apps without opens are not listed. `usage_scope` is not used.
- `GET /v1/analytics/hosted-applications/{app_id}/usage?view=daily_30d|weekly_6m` (the app's Usage tab, app-centric): one app, for the last 30 days by day (default) or the last 6 months by ISO week, UTC, with no custom range. One Elasticsearch query returns opens and unique users per bucket (bucket uniques do not add up to the window's unique users), the window's opens and unique users, plus all-time unique users and the last open; buckets are zero-filled, so before the release a bucket simply carries zeros. Every user who opened the app is counted, with no role-based filter. An app outside the scope answers 404 like a missing one.

Scope of the one-app view (`core/hosted_applications/usage_scope.py`): platform admins, maintainers and auditors see every active application, everyone else the active applications they manage: the creator or a project admin of the app's project, in any project (`access.manageable`).

Note for the Elasticsearch owner: no index template lives in this repository. Verify the mapping of the new attribute fields before the first emit.

### Why no request rate limits?

Earlier versions counted requests, launches, searches, uploads and served bytes per user in Redis.
That made every asset request depend on Redis and set allowances that no product requirement
asked for, and no other CodeMie entity has them. What bounds the work now:

- per process: 64 content requests in flight, at most 16 for one viewer, and a separate
  10-connection database pool, so a busy feature answers `503` instead of taking core capacity;
- per person: 500 applications, two validations at a time and the storage quota,
  checked under the creator's quota row lock;
- per upload: the size, file-count and expansion limits.

Floods from outside the platform are the edge's job, as for every other CodeMie route; the
runbook lists ingress settings for the content and management hosts.

### Why hosted_application_view_sessions if users already sign in?

`/apps/{id}` is the trusted CodeMie viewer page. Uploaded JavaScript executes in an iframe on a
separate version-specific content domain; a URL subpath does not create browser-origin isolation.
The existing login authorizes a one-use launch ticket, exchanged for a short-lived, host-only
viewing cookie scoped to the user, app, version and purpose. No second sign-in is required and the
CodeMie login credential is not forwarded to uploaded code. The table stores digests and revocation
state for these derived credentials and their login binding. It enables atomic ticket consumption
and authorization/revocation across replicas; it is not a second user/password database.

### Does the private storage use our cloud buckets?

It uses a cloud bucket, but never the platform's files bucket. `FILES_STORAGE_TYPE` selects the
backend: `aws` (S3) or `gcp` (GCS). Hosted versions use their own bucket,
`HOSTED_APPS_STORAGE_BUCKET`, with a hosted adapter that provides immutable publication, writer
fencing, bounded transfers, deletion proof and quota accounting. `azure` is not supported yet. The
filesystem adapter stays for local development and tests, and is not supported in production. The
backend still authorizes and proxies private content.


### Validation capacity

Policy `static-v4` bounds each ClamAV scan at 300 seconds, sized so a near-500 MiB expanded archive completes. The client allows ten seconds beyond the engine deadline. Whole-job budgeting counts both archive inspection and extracted-file scans and is capped at fifteen minutes (100 MiB ZIP: 820 seconds; 20 MiB HTML: 150.03 seconds). At most two validation jobs run at a time. Only `static-v4` versions are served (`PERMITTED_POLICIES`). API and validator must be built from the same commit.
