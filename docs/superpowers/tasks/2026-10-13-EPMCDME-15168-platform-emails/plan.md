# Platform emails, backend slice Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** All five email send paths take sender, subject, copy, palette and logo from a validated `brand.yaml` over neutral packaged defaults.

**Architecture:** New package `service/email_brand/` (models, strict loader, cached getter, Jinja2 renderer). Templates and `defaults.yaml` ship in `src/codemie/templates/email/`. `EmailService` renders through it; budget services call new `EmailService` methods. `lifespan` loads the brand first and aborts on `BrandConfigError`.

**Tech Stack:** Python, Jinja2 (`autoescape=True`, `StrictUndefined`), PyYAML, pytest, aiosmtplib.

**Spec:** `/Users/Anton_Katsapau/codemie/jbb/codemie/docs/superpowers/tasks/2026-10-13-EPMCDME-15168-platform-emails/spec.md` (read sections 2-4 first).

Commit per task using the repository's existing convention; subject format `EPMCDME-15168: Capital sentence`.

## Global Constraints

- Env read only via `os.getenv`: `BRAND_CONFIG_PATH` (default `/etc/codemie/brand.yaml`), `BRAND_ASSETS_DIR` (default `/etc/codemie/brand-assets`).
- Palette roles: `primary`, `primaryText`, `text`, `background`, `surface`; `#RRGGBB` only, stored upper-case.
- Image: `email.images.logo`, file name only (no `/`, `..`), png/jpg/jpeg/gif, magic bytes match, at most 256 KiB.
- Tokens: `{productName}` everywhere; `{projectName}` in `budget_stopped`/`budget_restored` subject and intro; `{costCenterName}` in `budget_stopped`. Regex substitution, not `str.format`, not Jinja.
- Only `identity` and `email` validated, unknown keys inside them are errors; other top-level keys ignored. Do not touch `_load_brand_links`.
- Defaults: product `Platform`, sender `Platform Notifications`, signature `The {productName} Team`. No "CodeMie", "EPAM", "AI/Run", external image URLs or background image anywhere in email code.
- Sender: `email.senderName` > non-empty `EMAIL_FROM_NAME` > default. `config.EMAIL_FROM_NAME` default becomes `""`.
- Public signatures of `send_verification_email`, `send_password_reset_email`, `send_budget_soft_limit_notification` unchanged. Keep module-level `config` patchable in `email_service.py`.

## Review Focus

- Empty brand file and missing file: valid, defaults only (Task 1 tests).
- Brand value `<script>` or `\r\nBcc:` in sender, subject, or copy: no markup or header injection (Tasks 2, 3).
- Project or cost-center name containing HTML or CR/LF (Tasks 3, 4).
- Token valid in one field but used in another (for example `{costCenterName}` in `verification`): load error naming the path (Task 1).
- Wheel/image missing `.j2` or `defaults.yaml` (Task 2 packaging test).

## Template variables of the three budget emails (derived from the services)

Current bodies: stop (project service, line 99): subject `Project budget stopped: {project}`; text "budget for project X has been stopped because the project is marked as inactive" + "All resource spend will now be redirected to personal budgets until the project is reactivated." Stop (cost-center service, line 105): same subject, cause "its cost center is marked as inactive", "...until the cost center is reactivated." Restore (line 133): subject `Project budget restored: {project}`; cause is "the project is now marked as active" or, when `cost_center_name` is given, "its cost center <name> is now marked as active"; then "Resource spend will resume against the project budget."

So the renderer data per id is:
- `budget_stopped`: `projectName: str`, `cause: "project" | "cost_center"`, `costCenterName: str | None`.
- `budget_restored`: `projectName: str`, `costCenterName: str | None` (cause is cost center when set).

Brand `intro` carries the first sentence only (default `The budget for project {projectName} has been stopped.` / `... has been restored.`). The cause sentence and the "spend redirected/resume" sentence are fixed neutral English in the child template, keyed on `cause`, with names autoescaped. A token with no supplied value (for example `{costCenterName}` on a project-cause stop) renders as empty string. Note: the cost-center stop service's `_notify_project_admins` currently receives only `project_name`; `cost_center_name` is in scope at the call site (loop at line 78) and must be threaded through.

---

### Task 1: Brand models and strict loader

Test-first: yes — `load_email_brand()` raises `BrandConfigError("email.palette.primary: ...")` for `primary: red`, and returns defaults for a missing and an empty file.

**Files:**
- Create: `src/codemie/service/email_brand/__init__.py`, `models.py`, `loader.py`; `src/codemie/templates/email/defaults.yaml`
- Test: `tests/codemie/service/email_brand/test_loader.py`

**Interfaces:**
- Produces: `class BrandConfigError(Exception)`; frozen dataclass `EmailBrand(product_name, sender_name, signature, palette: dict[str,str], logo: LogoImage | None, messages: dict[str, dict[str,str]])`; `LogoImage(file_name, mime, data: bytes)`; `load_email_brand() -> EmailBrand`; `get_email_brand() -> EmailBrand` (cached); `reset_email_brand_cache() -> None`.

- [ ] Step 1: Write failing tests (use `tmp_path` and `monkeypatch.setenv` for both env vars) for: missing file -> defaults; empty file; partial file deep-merges per leaf; `links:` key ignored; each error with dotted path (bad YAML, non-mapping root, non-string type, bad hex, unknown key under `email`, unknown token, token not allowed for that id/field, logo missing, logo with `/` or `..`, bad extension, magic-bytes mismatch, 256 KiB + 1 bytes); hex stored upper-case; `get_email_brand` caches until reset.
- [ ] Step 2: Run `pytest tests/codemie/service/email_brand/test_loader.py -v`; expect FAIL (import error).
- [ ] Step 3: Create `defaults.yaml` as the authoritative field list. Message ids and their fields: `verification`, `password_reset`, `budget_soft_limit` (subject, heading, intro, buttonLabel, footer as applicable), `budget_stopped` and `budget_restored` (subject, heading, intro only). Subjects for the budget ids default to `Project budget stopped: {projectName}` / `Project budget restored: {projectName}`. Implement models and loader: load packaged defaults via `importlib.resources`/path relative to `codemie`, read brand with `yaml.safe_load`, validate against a per-id allowed-fields and allowed-tokens table derived from the defaults file, deep merge, then read the logo.
- [ ] Step 4: Run tests; expect PASS.
- [ ] Step 5: Commit.

### Task 2: Templates, renderer, packaging

Test-first: yes — rendering `verification` with defaults contains `Platform` and the verify URL and none of "CodeMie"/"EPAM"/"AI/Run"; a branded render contains the brand primary hex inline and `cid:brand-logo`.

**Files:**
- Create: `service/email_brand/renderer.py`; `src/codemie/templates/email/base.html.j2` and `verification.html.j2`, `password_reset.html.j2`, `budget_soft_limit.html.j2`, `budget_stopped.html.j2`, `budget_restored.html.j2`
- Modify: `pyproject.toml` `include` (add `templates/email/**/*`, next to the existing `llm-templates/**/*` entry)
- Test: `tests/codemie/service/email_brand/test_renderer.py`

**Interfaces:**
- Consumes: `get_email_brand()`.
- Produces: `render(message_id: str, data: dict) -> RenderedEmail`; `RenderedEmail(subject: str, html: str, inline_images: list[InlineImage])`; `InlineImage(cid: str, mime: str, data: bytes)`. Data keys per id: verification `verifyUrl`, `userName`; password_reset `resetUrl`, `userName`; budget_soft_limit: the arguments and category/project row data that `send_budget_soft_limit_notification` and `_build_category_row_html` / `_build_project_section_html` use today (move those row builders into Jinja loops); budget_stopped and budget_restored as in the section above.

- [ ] Step 1: Write failing tests for all five ids, default and branded: palette hex appears inline, brand copy replaces defaults, no `<img>` without logo, `cid:brand-logo` and one `InlineImage` with logo, no `http` image URL, autoescape of data values (`<b>` in project name becomes `&lt;b&gt;`), CR/LF stripped from the subject (reuse the rules of `_build_subject_and_safe_names`, `email_service.py`), brand copy containing `<script>` is escaped, no vendor strings in default output. Add a packaging test: every `*.j2` and `defaults.yaml` is found under the package directory, and `pyproject.toml` `include` lists `templates/email/**/*`.
- [ ] Step 2: Run; expect FAIL.
- [ ] Step 3: Implement. Environment: `jinja2.Environment(loader=FileSystemLoader(...), autoescape=True, undefined=StrictUndefined)`. Token substitution by `re.sub(r"\{(\w+)\}", ...)` over brand strings before they reach the template as plain values. Port layout from the old soft-limit and verification markup, replacing hex colours with the five palette roles (fixed dark theme dropped; background image dropped). Check the Dockerfile `COPY ./src /app/src` carries the new directory (no change expected; note the result in the commit body if it differs).
- [ ] Step 4: Run tests; expect PASS.
- [ ] Step 5: Commit.

### Task 3: EmailService uses the renderer; sender precedence

Test-first: yes — with brand `senderName` set and `EMAIL_FROM_NAME="Env"` the From header is the brand name; with only env set it is `Env`; with neither it is `Platform Notifications`.

**Files:**
- Modify: `src/codemie/service/email_service.py` (the three `send_*` methods, `send_email`, helpers `_build_category_row_html`, `_build_project_section_html`; keep `_build_subject_and_safe_names`), `src/codemie/configs/config.py:303` (`EMAIL_FROM_NAME: str = ""`)
- Modify: `tests/codemie/service/user/test_email_service.py` (replace vendor-string asserts)

**Interfaces:**
- Consumes: `render`, `get_email_brand`.
- Produces: `send_email(to, subject, html_body, inline_images=None)`; new `send_budget_stopped_email(to: str, project_name: str, cause: Literal["project","cost_center"], cost_center_name: str | None = None)` and `send_budget_restored_email(to: str, project_name: str, cost_center_name: str | None = None)`. Both propagate send errors (the budget services keep their own try/except warning).

- [ ] Step 1: Update and add failing tests: sender precedence (AC5), From CR/LF stripped, `send_email` without images stays single-part, with images is `multipart/related` and the HTML CID matches an attached part's Content-ID, caller signatures unchanged (inspect), new methods deliver the branded subject, `password_reset` still swallows errors. Existing `patch("codemie.service.email_service.config")` must keep working.
- [ ] Step 2: Run `pytest tests/codemie/service/user/test_email_service.py -v`; expect FAIL.
- [ ] Step 3: Implement. Remove all vendor strings, hex colours and `github.com` URLs from the module. Resolve sender per D4 in a small `_resolve_sender_name()`.
- [ ] Step 4: Run the file plus the caller-side suites (`test_password_management_service.py`, `test_registration_service.py`, `test_user_profile_service.py`, `budget/test_budget_notification_service.py`); expect PASS.
- [ ] Step 5: Commit.

### Task 4: Budget stop and restore services use the new methods

Test-first: yes — each service calls the matching `EmailService` method with the right arguments and contains no HTML (AC8).

**Files:**
- Modify: `budget/inactive_project_budget_stop_service.py:98-112`, `budget/inactive_cost_center_budget_stop_service.py:104-118` (and the call at line 79 plus the `_notify_project_admins` signature, to carry `cost_center_name`), `budget/active_project_budget_restore_service.py:127-145`
- Test: `tests/codemie/service/budget/test_inactive_project_budget_stop_service.py`, the matching cost-center stop and restore tests (add if absent)

**Interfaces:**
- Consumes: `send_budget_stopped_email`, `send_budget_restored_email`.

- [ ] Step 1: Write failing tests: patched `email_service.send_budget_stopped_email` is awaited once per admin with `cause="project"` (project service) or `cause="cost_center"` and the cost-center name (cost-center service); restore passes `cost_center_name` or None; a raised send error is logged and the loop continues; no `<p>` or `<strong>` left in the three modules (grep-style test on source).
- [ ] Step 2: Run; expect FAIL.
- [ ] Step 3: Replace subject/HTML building with the method calls; delete the `reason` string building in the restore service. Keep try/except and log lines unchanged.
- [ ] Step 4: Run the budget test directory; expect PASS.
- [ ] Step 5: Commit.

### Task 5: Fail-fast startup in lifespan

Test-first: yes — with `BRAND_CONFIG_PATH` pointing to a file with `email.palette.primary: red`, entering `lifespan` raises `BrandConfigError` naming `email.palette.primary`, and `_initialize_database_and_defaults` is not called.

**Files:**
- Modify: `src/codemie/rest_api/main.py` `lifespan` (line ~779): call `get_email_brand()` first, before `_initialize_database_and_defaults()`; on `BrandConfigError` log the field path with the repo logger and re-raise.
- Test: `tests/codemie/rest_api/test_main_brand_startup.py` (follow how existing tests enter `lifespan`, patching its other startup work)

- [ ] Step 1: Write the failing test, plus a passing case (valid or absent file) asserting startup proceeds and the brand is cached (`reset_email_brand_cache` in a fixture teardown).
- [ ] Step 2: Run; expect FAIL.
- [ ] Step 3: Implement.
- [ ] Step 4: Run; expect PASS.
- [ ] Step 5: Commit.

## Self-review

- Spec coverage: AC1-AC2 Tasks 2-3; AC3 Global Constraints (no new env); AC4 Tasks 2-3 default tests; AC5 Task 3; AC6 Tasks 1, 5; AC7 Tasks 2-3; AC8 Tasks 3-4. D1-D11 map to Tasks 1-5.
- negative-constraints: honoured. No sandbox env (D9, Task 2); no `str.format`/Jinja for brand strings (D10, Task 1-2); no `_load_brand_links` edit (D11, no task touches it); no background image or remote URL (Task 2 test); no hot reload (Task 5 uses a cached getter only); no kit, chart, SDK, UI work (no task); no `GET /v1/config` exposure (no task).
