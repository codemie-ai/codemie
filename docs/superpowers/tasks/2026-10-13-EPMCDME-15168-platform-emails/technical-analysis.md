# Technical Research

**Task**: email brand template jinja (Story 2, platform emails, EPMCDME-15168)
**Generated**: 2026-10-13
**Research path**: filesystem

---

## 1. Original Context

Story 2 (platform emails) of white-label feature EPMCDME-15168. Full requirements: /Users/Anton_Katsapau/codemie/jbb/jira/story-2/story-2.md (acceptance criteria, open questions); supporting detail in story.md, ARCHITECTURE.md, technical-analysis.md, implementation-notes-2.md in the same folder (previous analysis, verified against real code, not copied). Summary: every platform-sent email (the existing three) must carry the theme package's sender name, subject, body copy and palette, applied via a brand.yaml mounted into the backend pod through values the backend chart already accepts; images served from the deployment itself; unset fields fall back to a documented non-vendor default; invalid brand file fails backend startup; apply-theme (docs repo kit) validates email fields and renders them. Story 1 is already on this branch: backend overlay in src/codemie/service/customer_config_service.py (brand.yaml loader, BRAND_CONFIG_PATH, default /etc/codemie/brand.yaml), kit in /Users/Anton_Katsapau/codemie/jbb/docs/docs/admin/configuration/white-label/kit (apply-theme, theme-package.schema.json, theme-package.yaml, tests/apply-theme.bats), guide pages index.md and package-reference.md.
Repos: backend /Users/Anton_Katsapau/codemie/jbb/codemie (primary), docs kit /Users/Anton_Katsapau/codemie/jbb/docs.

---

## 2. Codebase Findings

### Existing Implementations
- `codemie/src/codemie/service/email_service.py` (530 lines) is the single SMTP sender. `EmailService.send_email(to, subject, html_body)` builds an `EmailMessage` (`set_content(html, subtype="html")`, no related parts), From = `f"{config.EMAIL_FROM_NAME} <{config.EMAIL_FROM_ADDRESS}>"`, ships via `aiosmtplib.send`. Module singleton `email_service`.
- Three dedicated methods with f-string HTML: `send_verification_email` (subject "Verify your CodeMie account", header "Welcome to CodeMie!", `#4F46E5`), `send_password_reset_email` (subject "Reset your CodeMie password"; swallows all errors by design), `send_budget_soft_limit_notification` (dark theme, hex colours inline, "EPAM AI/Run CodeMie Team", "Open Budgets in CodeMie", alt "EPAM AI/RUN CodeMie"). Helpers `_build_category_row_html`, `_build_project_section_html`, `_build_subject_and_safe_names` (CR/LF stripping, `html.escape`) hold more hex colours and English copy.
- Images: three external `github.com/epam-gen-ai-run/...?raw=true` URLs, all in the soft-limit email only (background `email_bg.png`, `email-logo-dark.png` twice). Verification and reset emails have no image.
- **Finding the previous analysis missed**: three further callers bypass the three methods and call `email_service.send_email(addr, subject, html_body)` with their own inline subject/HTML: `service/budget/inactive_project_budget_stop_service.py:99-107` ("Project budget stopped: ..."), `inactive_cost_center_budget_stop_service.py:105-113`, `active_project_budget_restore_service.py:133-140` ("Project budget restored: ..."). Whether these are "the existing three" or additional emails is an open scope question; AC "every platform-sent email" implies they need the brand (at least sender name, via `send_email`).
- Callers of the three methods (signatures must stay): `user_profile_service.py:125`, `registration_service.py:198`, `password_management_service.py:188`, `budget_notification_service.py:179`.
- Jinja2 `^3.1.6` is in `pyproject.toml:36`. No `.j2`/email template files exist. Other Jinja use: `core/template_security.py` (`RestrictedSandboxEnvironment`, for user-supplied templates) and `workflows/jinja_template_renderer.py` — not applicable to vendor-owned templates, but show the project's Jinja idiom.
- Brand loader from Story 1, `service/customer_config_service.py:155-170`: `_DEFAULT_BRAND_CONFIG_PATH = "/etc/codemie/brand.yaml"`, `_load_brand_links()` reads `BRAND_CONFIG_PATH` env, reads only `links`, called per `resolve_components()` call (no caching), and **fails open**: any exception logs a warning and returns `{}`. This contradicts the AC "invalid brand file fails backend startup"; the email loader cannot reuse this behaviour as-is.
- `config.py:303` `EMAIL_FROM_NAME: str = "CodeMie"` (vendor default literal); `EMAIL_*` settings at lines 295-305.

### Architecture and Layers Affected
Service layer (`email_service.py`, new brand/renderer module), packaged templates (new, under `src/codemie/`), config (`configs/config.py`), app startup (`rest_api/main.py` `lifespan` at line 779, where startup validation would hook), docs kit (bash script, JSON schema, package template, bats tests), docs guide pages.

### Integration Points
- Backend to SMTP (`aiosmtplib`). Brand file shared with Story 1 link overlay (same file, same path).
- Kit to backend chart: `deploy-templates/templates/extra-manifests.yaml` (`extraObjects`), `deployment.yaml:71,87` (`extraVolumeMounts`/`extraVolumes`), `podAnnotations` (`deployment.yaml:17`; values.yaml:232), also in `rollout.yaml`.
- Cross-repo coupling per workspace CLAUDE.md: docs kit and backend ship as sibling MRs; SDK/harness not touched by this change (no catalog change found).

### Patterns and Conventions
- Pydantic-settings config in `config.py`; module-level singletons; loguru-style `logger` from `codemie.configs.logger`.
- Poetry packaging: `pyproject.toml:16` `packages = [{ include = "codemie", from = "src" }]`; Dockerfile `COPY ./src /app/src`. Non-`.py` template files under `src/codemie/` need checking against Poetry include rules (only `llm-templates/**/*` is listed explicitly; `packages` normally includes package data, but unverified for `.j2`).
- `.ai-run/guides/` exists in the backend repo (agents, api, architecture, standards, testing, security, ...); not read in depth.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- Backend `.ai-run/guides/` has directories for architecture, standards, testing, security, quality-gates.md; none email-specific found.
- Docs repo `white-label/index.md` (242 lines) and `package-reference.md` (115 lines): grep for "email" returns no matches, so email fields are undocumented there.
- Story folder docs: ARCHITECTURE.md section 6.2 (platform emails) and merge-rule table (line 229: deep merge per leaf over neutral defaults, lists replaced whole, `EMAIL_FROM_NAME` only when `email.senderName` absent).

### Architectural Decisions
Recorded only in the story folder (not in-repo): separate brand.yaml (not customer-config components); neutral built-in defaults; Jinja2 templates are vendor-owned, brand only via values. Open: sender precedence, palette mapping, image size cap/route.

### Derived Conventions
Kit pattern: values built with `yq` from `strenv(...)` (never string concatenation); checksum annotation drives pod roll; bats with stubbed `helm`/`kubectl`.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/user/test_email_service.py`: class `TestEmailService` (patches `codemie.service.email_service.aiosmtplib.send` as `AsyncMock` and `codemie.service.email_service.config`), `TestEmailServiceSingleton`, `TestBudgetSoftLimitNotificationEmail`. Existing tests patch the module-level `config`; a new brand dependency must stay patchable or these break.
- Caller-side mocks: `test_password_management_service.py`, `test_registration_service.py`, `test_user_profile_service.py`, `budget/test_budget_notification_service.py`, `budget/test_inactive_project_budget_stop_service.py`.
- Brand loader tests live with `tests/codemie/service/test_customer_config_*.py` (five files).
- Kit: `kit/tests/apply-theme.bats` (328 lines, ~35 tests), fixtures `kit/tests/fixtures/` (valid package, missing-link, missing-product, assets, customer-config), stubs `kit/tests/stubs/{helm,kubectl}`. Relevant existing tests: "valid package passes", "values-codemie: mounts brand.yaml...", "merged into existing lists and stay idempotent", checksum tests, "validate: css injection...".

### Testing Framework and Patterns
pytest with `unittest.mock` patch/AsyncMock (backend); bats (kit). Example package under `kit/examples/acme/`.

### Coverage Gaps
No test asserts brand name/colour configurability; no startup-validation test for brand; no test of MIME related parts; remaining 3 budget-stop/restore emails' bodies likely loosely tested. Kit has no email fixtures.

---

## 5. Configuration and Environment

### Environment Variables
`EMAIL_VERIFICATION_ENABLED`, `BUDGET_SOFT_LIMIT_NOTIFICATION_ENABLED`, `BUDGET_SOFT_LIMIT_EMAIL_ENABLED`, `EMAIL_SMTP_HOST/PORT/USERNAME/PASSWORD`, `EMAIL_FROM_ADDRESS`, `EMAIL_FROM_NAME` (default "CodeMie"), `EMAIL_USE_TLS`, `FRONTEND_URL` (all `config.py:295-305`). `BRAND_CONFIG_PATH` is read via `os.getenv`, not through `config`.

### Configuration Files
- Kit `theme-package.schema.json` (171 lines): draft-07, top-level `required: [version, product, colors, typography, assets, links]`, `additionalProperties: false` at every level, so an `email` block is currently **rejected** as an unknown property. `ASSET_KEYS` in apply-theme is fixed to five names.
- Kit `theme-package.yaml`: no `email` section. `colors` is a map of token path to `{dark, light}` hex; there is no email palette. Palette conversion hex is already available: `_hex_to_rgb` in apply-theme.
- Kit `apply-theme` (327 lines): validation phase 1a (ajv, all errors), 1b assets (regex `ASSET_FILE_RE`, 1 MiB cap on combined base64), 1c link cross-check; render phase writes `values-codemie.brand.yaml`. Facts that differ from the previous implementation notes:
  - Mount is `BRAND_MOUNT_PATH=/etc/codemie/brand.yaml` with `subPath: brand.yaml` (a single file), not a directory at `/app/config/brand/`. Notes claim `BRAND_CONFIG_DIR` and `/app/config/brand`; that does not match Story 1.
  - ConfigMap `codemie-brand` currently has only `data.brand.yaml` = `yq '{"links": .links}'` (line 285). No `binaryData`, no email, no palette.
  - A subPath mount does not auto-refresh and exposes only one key, so email images in `binaryData` need an additional mount (or directory mount) to be readable by the pod.
  - `CHECKSUM` (lines 173-180) hashes the package YAML plus the five UI asset hashes; email image files are not part of it, so an email-image-only change would not roll the pod in `--render-only` flow. (apply mode always does `rollout restart`.) The checksum is set on `podAnnotations."checksum/brand"` for the `codemie` release already.
  - Apply mode merges existing `extraVolumes`/`extraVolumeMounts` (strings) and `extraObjects` (list) from `helm get values --all`; `_append_block` is idempotent by matching `name: codemie-brand`, so adding a second mount entry for images needs care with that idempotency check.
- Chart: `values.yaml:635-653` default `extraVolumeMounts`/`extraVolumes` string blocks (already mount `codemie-customer-config` at `/app/config/customer`), `extraObjects: []` (line 653), `podAnnotations: {}` (line 232). No chart change needed.
- ConfigMap limit 1 MiB; kit already caps combined asset size at 1 MiB base64.

### Feature Flags and Deployment Concerns
No flags. Pod restart: apply mode does helm upgrade then `kubectl rollout restart`; render-only relies on `checksum/brand`. Backend reads brand at startup only if cached; current link loader re-reads per call.

---

## 6. Risk Indicators

- Speculative: the previous implementation notes use `/app/config/brand/` and `BRAND_CONFIG_DIR`; the real Story 1 contract is `/etc/codemie/brand.yaml` via `BRAND_CONFIG_PATH`. Following the notes would break the link overlay or the mount.
- Existing loader `_load_brand_links` swallows errors (fail-open); startup-failure AC needs a different, strict path, and the two readers must agree on one file and not double-report. Decide whether the link overlay also turns strict.
- Speculative: images need a delivery mechanism the current subPath single-file mount does not provide (second mount or directory mount); CID inline versus a served URL is an open decision (story says "served from the deployment itself", notes choose CID). CID changes `send_email` from single-part to `multipart/related`.
- Scope ambiguity: five send paths exist (three methods plus three raw `send_email` callers in budget stop/restore services), not three. Raw callers bypass any template layer.
- Schema has `additionalProperties: false` everywhere and `required` lists; adding `email` forces schema, template, validation, bats fixtures, and guide updates; making `email` required would break all existing packages and fixtures (Speculative: keep optional to honour "unset falls back to default").
- Fallback AC: `EMAIL_FROM_NAME` default "CodeMie" and all current copy are vendor literals; non-vendor defaults require new copy and a changed default; existing tests assert vendor strings.
- Palette mapping: the package `colors` map is UI tokens with dark/light pairs; no email-specific mapping exists. Email clients need inline hex; the rule is undefined.
- Template safety: user-provided copy/placeholder substitution into HTML needs autoescape (current code uses `html.escape`) and header-injection stripping (existing CR/LF handling in subject).
- Packaging: `.j2`/yaml defaults under `src/codemie/` must be shipped in the wheel/image (Dockerfile copies `src`; Poetry include unverified).
- Checksum omits email images (render-only roll gap).
- Existing tests patch module `config`; refactor must keep patch points.

---

## 7. Summary for Complexity Assessment

The change spans two repos. Backend: replace f-string HTML in `email_service.py` (3 bodies, about 400 lines of markup and helpers) with a Jinja2 layer, new brand model/loader with defaults and strict validation at `lifespan` startup, MIME `related` image handling, `config.py` default change, and possibly adjusting three budget-stop/restore services that call `send_email` with their own HTML. Docs kit: extend the JSON schema (strict, `additionalProperties: false`), package template, `apply-theme` validation and rendering (email block, palette conversion, image encoding, possible second mount, checksum coverage), bats tests and fixtures, plus guide pages. No chart change.

Technical novelty is high for the backend (Jinja2 is a dependency, but no email template, palette-to-inline-hex mapping or brand-strict loader exists) and moderate for the kit (extends established yq/ajv/bats patterns). Test coverage is partial: `test_email_service.py` exists but asserts nothing about brand; kit tests are thorough and easy to extend.

Key risks: the previous notes contradict Story 1's mount path and loader; fail-open vs fail-startup; image delivery through a single-file subPath mount; scope of five send paths; several open design questions (palette mapping, fallback copy, sender precedence, image route and size).

---

## 8. External References

Named by the task: the five story-folder files under /Users/Anton_Katsapau/codemie/jbb/jira/story-2/ (all resolved: story-2.md, story.md not read in full, ARCHITECTURE.md grepped only, technical-analysis.md, implementation-notes-2.md read). Facts used:
- story-2.md: six ACs (brand in sender/subject/body/palette; images served from deployment; only existing chart values; pod restart or checksum roll; documented non-vendor fallback; apply-theme fails naming field and backend fails to start on invalid brand). Out of scope: Keycloak emails, new emails, package format. Open questions: palette mapping, fallback, separate file vs customer-config components, sender-name precedence (assumed package over `EMAIL_FROM_NAME`), email images through Helm values (1 MiB limit).
- implementation-notes-2.md: proposes `brand_settings.py`, `email_renderer.py`, `templates/email/defaults.yaml` and three `.html.j2`, CID images, `BRAND_CONFIG_DIR=/app/config/brand`. Path/dir parts verified wrong against code (see Section 5).
- ARCHITECTURE.md lines 229, 243: merge rule and `/app/config/brand/` mount claim (also differs from code).
- story.md (23 KB) was not read in full.
