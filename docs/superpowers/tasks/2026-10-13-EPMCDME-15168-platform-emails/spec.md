# Spec: Platform emails, backend slice (EPMCDME-15168, story 2, slice 1 of 2)

Repo: `codemie` (backend). Slice 2 (docs kit: schema, package template, apply-theme, bats, guide) depends on this slice and must satisfy the contract in section 3. No chart change.

## 1. Goal

All five platform send paths take sender name, subject, copy, palette and logo from a validated `brand.yaml`, over a complete vendor-neutral default. An invalid brand file stops the backend at startup. No vendor name, colour or external image URL remains in the email code.

Send paths: `send_verification_email`, `send_password_reset_email`, `send_budget_soft_limit_notification` (all in `service/email_service.py`), plus the raw `send_email` callers `budget/inactive_project_budget_stop_service.py:99`, `budget/inactive_cost_center_budget_stop_service.py:105`, `budget/active_project_budget_restore_service.py:133`. Public signatures of the first three and their four callers stay unchanged.

## 2. Decisions

- D1 Scope: five message ids: `verification`, `password_reset`, `budget_soft_limit`, `budget_stopped` (project and cost-center services), `budget_restored`. The budget services move to new renderer-backed `EmailService` methods; they stop building HTML.
- D2 File: separate `brand.yaml` at `BRAND_CONFIG_PATH` (default `/etc/codemie/brand.yaml`, single-file subPath mount of ConfigMap `codemie-brand`, as built in story 1). Not customer-config components (they are served by unauthenticated `GET /v1/config`). `/app/config/brand/` and `BRAND_CONFIG_DIR` from older notes are not used.
- D3 Fallback: unset field falls back to a packaged neutral default (`defaults.yaml`), never to vendor text. Default product name `Platform`, sender `Platform Notifications`, signature `The {productName} Team`, neutral palette, no logo.
- D4 Sender precedence: `email.senderName` (brand) > `EMAIL_FROM_NAME` (only if explicitly set and non-empty) > default. `config.EMAIL_FROM_NAME` default changes from `"CodeMie"` to `""`. Deployments that set the env keep their sender.
- D5 Palette: backend accepts only `#RRGGBB` hex (case-insensitive, stored upper-case) in five roles: `primary`, `primaryText`, `text`, `background`, `surface`. Mapping from UI tokens is done by apply-theme (slice 2), not by the backend. The soft-limit email loses its fixed dark look and uses these roles.
- D6 Images: inline CID attachments (`multipart/related`), no network path needed from the mail client. Only one image: `email.images.logo`. The soft-limit background image is dropped. The three `github.com/...` URLs are removed.
- D7 Image source: files from a directory, `BRAND_ASSETS_DIR` (default `/etc/codemie/brand-assets`), read via `os.getenv` like `BRAND_CONFIG_PATH`. The single-file mount cannot carry images, so slice 2 mounts the same ConfigMap (`binaryData`) as a directory there using existing `extraVolumes`/`extraVolumeMounts`.
- D8 Image limits: file name only (no `/`, `..`), extension png/jpg/jpeg/gif, magic bytes match, at most 256 KiB.
- D9 Templates: vendor-owned Jinja2 files, standard `Environment` with `autoescape=True` and `StrictUndefined`. The sandbox in `core/template_security.py` is for user-written templates and is not used: brand values are data, never template source.
- D10 Placeholders: brand strings use `{name}` tokens, replaced by a regex substitution (not `str.format`, not Jinja). Allowed tokens are a fixed set per field (section 4). An unknown token is a load error.
- D11 Strictness: only `identity` and `email` are validated; unknown keys inside them are errors (catches typos); other top-level keys (`links`) are ignored. `_load_brand_links` is not changed: it stays fail-open, but cannot be reached with an invalid file because startup already failed.

## 3. brand.yaml email contract (what slice 2 must produce)

```yaml
identity:  { productName: str }
email:
  senderName: str
  signature: str                       # tokens: {productName}
  palette:   { primary, primaryText, text, background, surface }   # #RRGGBB
  images:    { logo: <file name in BRAND_ASSETS_DIR> }
  messages:                            # key = message id from D1
    <id>: { subject, heading, intro, buttonLabel, footer }          # subset per id, see defaults.yaml
```

- Every key optional; deep merge per leaf over defaults. A missing file means defaults only. An empty file is valid.
- Allowed tokens: `{productName}` everywhere; `{projectName}` in `budget_stopped`/`budget_restored` subject and intro; `{costCenterName}` in `budget_stopped`. Data values are substituted at send time, with CR/LF stripped (existing `_build_subject_and_safe_names` rules), and HTML-escaped by autoescape in bodies.
- `defaults.yaml` is the authoritative list of message fields. It ships with the code and is the documented default (slice 2 documents it).
- Dynamic parts (reset/verify URL built from `FRONTEND_URL`, budget figures and category rows) stay in code and templates, never in the brand.

## 4. Behaviour

1. New module `service/email_brand/` with: models and loader (`load_email_brand() -> EmailBrand`, frozen, with image bytes), `get_email_brand()` (cached), `reset_email_brand_cache()` for tests, and a renderer (`render(message_id, data) -> RenderedEmail(subject, html, inline_images)`).
2. Loader errors raise `BrandConfigError` with the dotted field path (for example `email.palette.primary: not a #RRGGBB colour`). Causes: unreadable file, bad YAML, non-mapping root, type or hex errors, unknown key or token, missing, oversized or mistyped image.
3. `rest_api/main.py` `lifespan` calls `get_email_brand()` first, before `_initialize_database_and_defaults()`. `BrandConfigError` aborts startup and is logged with the field path. No hot reload.
4. Templates live in `src/codemie/templates/email/`: `base.html.j2` (layout, palette inline styles, optional logo `<img src="cid:brand-logo">`, signature) and one child per message id, plus `defaults.yaml`. `pyproject.toml` `include` gains `templates/email/**/*`; the image must contain them (verify).
5. `send_email(to, subject, html_body, inline_images=None)`: without images, behaviour is as today; with images, adds related parts. From is `"{senderName} <EMAIL_FROM_ADDRESS>"` with the resolved sender (D4), CR/LF stripped.
6. Existing `config` patch points in `email_service.py` stay patchable.
7. `password_reset` keeps its swallow-errors behaviour; a brand or render failure there is not swallowed silently at startup, since startup already validated.

## 5. Acceptance criteria

Backend (this slice):
- AC1 With a brand file setting sender, subjects, copy, palette and logo, each of the five emails carries them (From, Subject, body text, inline hex colours, CID logo) and contains no default product text for the overridden fields.
- AC2 No email includes an external image URL; with a logo set, the message is `multipart/related` and the CID in HTML matches an attached part; with none set, there is no `<img>`.
- AC3 Backend needs no chart change: it reads only `BRAND_CONFIG_PATH`, `BRAND_ASSETS_DIR`, and existing `EMAIL_*` env.
- AC4 Fallback: with no file, a partial file, or `EMAIL_FROM_NAME` unset, every email uses packaged neutral defaults; none contains "CodeMie", "EPAM" or "AI/Run".
- AC5 Sender: brand `senderName` wins over `EMAIL_FROM_NAME`; the env wins over the default.
- AC6 Invalid brand file (cases in 4.2) makes `lifespan` raise `BrandConfigError` naming the field; no email is sent.
- AC7 Injection: brand or data values with HTML or CR/LF cannot add markup or headers.
- AC8 Caller signatures of the three methods are unchanged; the three budget services no longer contain HTML.

Slice 2 (kit, not specified here): example package produces a contract-valid `brand.yaml` and image files; `apply-theme` rejects bad email fields naming the field; pod restart in apply mode; checksum roll in `--render-only` including email images; guide documents defaults and mapping.

## 6. Tests

Update `tests/codemie/service/user/test_email_service.py` (vendor string asserts replaced) and the budget stop/restore tests. Add loader tests (merge, each error case, precedence, image limits), renderer tests for all five ids (default and branded, escaping, MIME structure), a lifespan startup-failure test, and a packaging check that the template files are present.

## 7. Non-goals

- No kit, schema, apply-theme, bats, guide or chart work.
- No Keycloak emails, new emails, new triggers, or changes to SMTP transport settings.
- No hot reload, admin-UI editing, or exposure through `GET /v1/config`.
- No change to `_load_brand_links` or the link overlay.
- No background image, no remote or hosted image URLs, no per-customer template files.
- No SDK, UI or test-harness change (no platform catalog changes).

## Amendments from review of MR !4474

- A: If `BRAND_CONFIG_PATH` is set and the file is missing or is not a file, the loader raises `BrandConfigError` that names the path. Startup stops. If the variable is not set, a missing default file (`/etc/codemie/brand.yaml`) still gives neutral defaults. The loader logs at INFO which brand file it used, or that it found none. Invalid content still fails fast.
- B: The loader checks the root keys. Allowed root keys are `identity`, `email` and `links`. Any other root key (for example the typo `emial`) raises `BrandConfigError` that names the key. The loader ignores the content of `links`: `customer_config_service` reads it.
- C: At startup, in the same check as the brand validation, all five messages (verification, password_reset, budget_soft_limit, budget_stopped, budget_restored) are rendered once with sample data (`validate_templates` in the renderer). A template error, or a field that a template needs and the brand lacks, stops startup. The error names the message id. The render sends no mail and uses no network.
- D: `_load_brand_links` caches the parsed links overlay. The cache key is (resolved path, mtime_ns, size). The file is parsed again only when the key changes. A missing file gives `{}`. An unreadable or invalid file is not cached, so the next call checks it again. Fail-open behaviour and warning logs are unchanged. This replaces the non-goal "No change to `_load_brand_links`".
