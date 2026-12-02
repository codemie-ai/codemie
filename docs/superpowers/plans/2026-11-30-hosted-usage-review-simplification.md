# Hosted Usage Review Simplification — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Apply Yana's MR-4880 review: collapse the hosted usage backend to "counted from the release" (remove the retention clamp, the seed/catch-up backfill, and `first_data_date`/null-buckets) and revert the unrelated IdP-sync `is_service_account` regression.

**Architecture:** This is a deletion-heavy follow-up on the existing EPMCDME-17242 branch. Four tasks, each an independently reviewable gate: the IdP-sync revert (isolated), the retention-clamp removal, the seed/backfill/first-data removal (one logical unit — `first_data_date` reads the seed marker being removed), and the docs + OpenAPI + gate finalization.

**Tech Stack:** Python 3.12, SQLAlchemy/SQLModel, Alembic, pytest, ruff. OpenAPI baseline regenerated via `python -m tests.codemie.rest_api.router_guards.regenerate_baselines`.

**Spec:** `docs/superpowers/specs/2026-11-30-hosted-usage-review-simplification-design.md` (this plan's design); review notes 2572123, 2569099, 2572212, 2572493, 2572621 on MR 4880.

## Global Constraints

- Commit messages use `EPMCDME-17242: <Description>` (ticket-prefixed).
- Python formatting/lint per `make ruff`; no new strict-ruff issues.
- Alembic: the fork is still pre-release, so the existing migration `b8e41d7a3c59` is edited in place (no new revision); `make check-alembic` (`poetry run python scripts/check_alembic_heads.py --merge-with origin/main`) must stay green.
- `HostedUsageBucket.opens`/`unique_users` become plain `int` (nullable removed); `retention_limited` and `first_data_date` disappear from `HostedUsageAppResponse`.

## Review Focus

1. **Before-release buckets return `0`, not null** — the response contract changes (nullable → `int`); a client that renders "null = empty" must instead see a real number. → pinned by Task 3's `HostedUsageBucket`/`_buckets` change and the regenerated baseline + opened-route tests.
2. **A pre-release-only app shows `all_time_unique_users = 0` / no `last_opened_at`** — the accepted consequence of no backfill. → pinned by Task 3 edits to `test_usage_service.py` / `test_usage_repository.py`.
3. **Fresh DB applies cleanly** — the migration must create exactly one table (`hosted_application_user_interactions`) with no seed INSERT or `usage_seed` table. → pinned by `make check-alembic` + the schema-parity test after Task 3.
4. **`downgrade()` drops only the table that still exists** — no `op.drop_table("hosted_application_usage_seed")`. → part of the Task 3 migration edit.
5. **IdP-sync admits by username even for a non-service-account user** — the regression fix must match the `docs/operations/idp-managed-users.md` accounts. → pinned by Task 1 restoring origin/main's `test_idp_sync_guard.py` (the `name-only` caller is allowed).

---

## File Structure

- `src/codemie/rest_api/security/idp_sync_access.py` — IdP-sync caller predicate (Task 1, revert to username-only).
- `tests/codemie/rest_api/security/test_idp_sync_guard.py` — its tests (Task 1, revert).
- `src/codemie/configs/config.py` — `HOSTED_USAGE_RETENTION_DAYS` (Task 2, remove).
- `src/codemie/core/hosted_applications/usage_view.py` — `ViewWindow`/`view_window`/`_next_boundary` (Task 2, de-retain).
- `src/codemie/rest_api/models/analytics.py` — `HostedUsageBucket`/`HostedUsageAppResponse` (Task 2 + 3).
- `src/codemie/service/hosted_applications/usage_service.py` — `app_usage`/`_buckets`/`_first_data_date` (Task 2 + 3).
- `src/codemie/rest_api/routers/analytics/hosted_applications.py` — route description (Task 2).
- `src/external/alembic/versions/b8e41d7a3c59_add_hosted_application_user_interactions.py` — seed removal (Task 3).
- `src/codemie/rest_api/models/hosted_application.py` — `HostedApplicationUsageSeed` + `HOSTED_APP_MODELS` export (Task 3).
- `src/codemie/repository/hosted_applications/usage_repository.py` — reconcile + `first_data_date` (Task 3).
- `src/codemie/service/hosted_applications/retention.py` — `reconcile_usage` (Task 3).
- `src/codemie/service/hosted_applications/runtime.py` — `usage_reconcile` step (Task 3).
- Tests: `test_config_hosted_usage.py`, `test_usage_view.py`, `test_usage_service.py`, `test_usage_seed.py` (delete), `test_schema_parity.py`, `test_usage_repository.py`, `test_hosted_usage_routes.py` (Tasks 2–3).
- `docs/hosted-applications/architecture.md` and the story/spec (Task 4).
- `tests/codemie/rest_api/router_guards/baselines/openapi.json` (Task 4, regenerate).

---

### Task 1: Revert the IdP-sync service-account regression (note 2572493)

**Files:**
- Modify: `src/codemie/rest_api/security/idp_sync_access.py`
- Modify: `tests/codemie/rest_api/security/test_idp_sync_guard.py`

**Interfaces:**
- Produces: `is_idp_sync_account(user) -> bool` — username-only, i.e. `return bool(username) and user.username == username` (revert of `42e00742ef`; matches `origin/main` exactly).

- [ ] **Step 1: Restore the two files to their origin/main content.**

The branch's only deviation from `origin/main` on these files is the `is_service_account` requirement. Restore both:

```bash
git checkout origin/main -- src/codemie/rest_api/security/idp_sync_access.py \
                          tests/codemie/rest_api/security/test_idp_sync_guard.py
git diff origin/main -- src/codemie/rest_api/security/idp_sync_access.py \
                          tests/codemie/rest_api/security/test_idp_sync_guard.py   # must be empty
```

- [ ] **Step 2: Verify the predicate is username-only.**

`idp_sync_access.py` must read `return bool(username) and user.username == username` (no `is_service_account`, no `user_type_validator` import). The `name-only` caller (`_user("kc-sub-4444", username=SYNC_ID)`) must not exist in the test's `CALLERS` refusals.

- [ ] **Step 3: Run the guard tests.**

Run: `poetry run pytest tests/codemie/rest_api/security/test_idp_sync_guard.py tests/codemie/rest_api/security/test_idp_sync_guard_routes.py -q`
Expected: PASS

- [ ] **Step 4: Commit.**

```bash
git add src/codemie/rest_api/security/idp_sync_access.py tests/codemie/rest_api/security/test_idp_sync_guard.py
git commit -m "EPMCDME-17242: Restore username-only IdP-sync account matching"
```

---

### Task 2: Remove the retention clamp (note 2572123)

**Files:**
- Modify: `src/codemie/configs/config.py` (remove `HOSTED_USAGE_RETENTION_DAYS: int = Field(default=180, ge=7)`)
- Modify: `src/codemie/core/hosted_applications/usage_view.py`
- Modify: `src/codemie/rest_api/models/analytics.py`
- Modify: `src/codemie/service/hosted_applications/usage_service.py`
- Modify: `src/codemie/rest_api/routers/analytics/hosted_applications.py`
- Modify: `tests/codemie/configs/test_config_hosted_usage.py`
- Modify: `tests/codemie/core/hosted_applications/test_usage_view.py`
- Modify: `tests/codemie/service/hosted_applications/test_usage_service.py`

**Interfaces:**
- Produces: `view_window(view: View, now: datetime) -> ViewWindow` (drops the `retention_days: int` argument); `ViewWindow` no longer has `retention_limited: bool`.

- [ ] **Step 1: De-retain `usage_view.py`.**

Remove `_next_boundary`, drop the `retention_days` argument from `view_window`, drop the `kept = _next_boundary(...)` / `start = max(nominal, kept)` lines (keep `start = nominal`), and drop `retention_limited` from `ViewWindow`. Update the module docstring (lines 21–22) to drop the retention sentence.

- [ ] **Step 2: Remove the config knob.**

Delete `HOSTED_USAGE_RETENTION_DAYS` from `config.py` (line 477) and its assertion/reference in `tests/codemie/configs/test_config_hosted_usage.py`.

- [ ] **Step 3: Remove `retention_limited` from the response.**

In `models/analytics.py`, delete the `retention_limited` field from `HostedUsageAppResponse` and fix the `period_start` description to no longer say "after the retention limit". In `usage_service.py` `app_usage`, call `view_window(view, _now())`, drop the `"retention_limited": window.retention_limited,` response key, and drop the retention sentence from its docstring (lines 179–181). In `routers/analytics/hosted_applications.py`, remove the `retention_limited`/`HOSTED_USAGE_RETENTION_DAYS` sentence from the route description (lines 102–104).

- [ ] **Step 4: Update the affected tests.**

Delete `retention_limited` / retention-window assertions and the `kept`/`_next_boundary` cases in `test_usage_view.py` and `test_usage_service.py`.

- [ ] **Step 5: Run the tests.**

Run: `poetry run pytest tests/codemie/configs/test_config_hosted_usage.py tests/codemie/core/hosted_applications/test_usage_view.py tests/codemie/service/hosted_applications/test_usage_service.py -q`
Expected: PASS

- [ ] **Step 6: Commit.**

```bash
git add src/codemie/configs/config.py src/codemie/core/hosted_applications/usage_view.py \
        src/codemie/rest_api/models/analytics.py src/codemie/service/hosted_applications/usage_service.py \
        src/codemie/rest_api/routers/analytics/hosted_applications.py \
        tests/codemie/configs/test_config_hosted_usage.py tests/codemie/core/hosted_applications/test_usage_view.py \
        tests/codemie/service/hosted_applications/test_usage_service.py
git commit -m "EPMCDME-17242: Remove the usage retention clamp"
```

---

### Task 3: Remove seed + catch-up + first_data_date (notes 2572212, 2569099, 2572621)

**Files:**
- Modify: `src/external/alembic/versions/b8e41d7a3c59_add_hosted_application_user_interactions.py`
- Modify: `src/codemie/rest_api/models/hosted_application.py`
- Modify: `src/codemie/repository/hosted_applications/usage_repository.py`
- Modify: `src/codemie/service/hosted_applications/retention.py`
- Modify: `src/codemie/service/hosted_applications/runtime.py`
- Modify: `src/codemie/service/hosted_applications/usage_service.py`
- Modify: `src/codemie/rest_api/models/analytics.py`
- Delete: `tests/codemie/service/hosted_applications/test_usage_seed.py`
- Modify: `tests/codemie/service/hosted_applications/test_schema_parity.py`, `test_usage_repository.py`, `test_usage_service.py`
- Modify: `tests/codemie/rest_api/routers/test_hosted_usage_routes.py`

**Interfaces:**
- Produces: `app_usage(...) -> dict` without `first_data_date`; `_buckets(window, figures)` (drops `first_data`); `usage_repository` without `reconcile_from_audit` / `first_data_date`.

- [ ] **Step 1: Strip the migration to one table.**

In `b8e41d7a3c59...`, delete `SEED_SQL`, the `hosted_application_usage_seed` `create_table`, the `INSERT INTO hosted_application_usage_seed ...`, and `op.execute(SEED_SQL)`. Keep `create_table("hosted_application_user_interactions", ...)`. In `downgrade()`, remove `op.drop_table("hosted_application_usage_seed")`.

- [ ] **Step 2: Remove the seed model.**

In `models/hosted_application.py`, delete `class HostedApplicationUsageSeed` (lines 606–616) and remove `HostedApplicationUsageSeed` from `HOSTED_APP_MODELS`.

- [ ] **Step 3: Remove reconcile + first_data_date from the repository/worker.**

In `usage_repository.py`, delete `RECONCILE_WINDOW`, `RECONCILE_STATEMENT_TIMEOUT_MS`, `RECONCILE_SQL`, `reconcile_from_audit`, `first_data_date`, and their imports now unused (e.g. `HostedApplicationUsageSeed`). In `retention.py`, delete `RetentionWorker.reconcile_usage`. In `runtime.py`, delete the `usage_reconcile` `_step` call (line 253).

- [ ] **Step 4: Drop `first_data_date` / null-buckets from the service and model.**

In `usage_service.py`, delete `_first_data_date`, the `first_data = await usage_repository.first_data_date(session)` line, the `"first_data_date"` response key, and change `_buckets(window, figures, first_data)` → `_buckets(window, figures)`; in `_buckets` drop the `first_data` parameter and the `if bucket_end(...) <= first_data:` null branch (always `opens, unique = figures.buckets.get(key, (0, 0))`). In `models/analytics.py`, delete `HostedUsageAppResponse.first_data_date`, and change `HostedUsageBucket.opens`/`unique_users` from `int | None` to `int` (update descriptions). Update `app_usage` docstring to say buckets are `0`, not null.

- [ ] **Step 5: Remove/update the tests.**

Delete `tests/codemie/service/hosted_applications/test_usage_seed.py`. In `test_schema_parity.py` and `test_usage_repository.py`, drop the seed/reconcile/first-data assertions. In `test_usage_service.py` and `test_hosted_usage_routes.py`, replace the null-bucket/`first_data_date` expectations with `0`-bucket assertions and remove `first_data_date`/`retention_limited` from expected payloads.

- [ ] **Step 6: Run the tests and the Alembic check.**

Run: `poetry run pytest tests/codemie/service/hosted_applications/test_usage_repository.py tests/codemie/service/hosted_applications/test_schema_parity.py tests/codemie/service/hosted_applications/test_usage_service.py tests/codemie/rest_api/routers/test_hosted_usage_routes.py -q`
Run: `poetry run python scripts/check_alembic_heads.py --merge-with origin/main`
Expected: PASS, `... OK`

- [ ] **Step 7: Commit.**

```bash
git add -A src/external/alembic/versions/b8e41d7a3c59_add_hosted_application_user_interactions.py \
        src/codemie/rest_api/models/hosted_application.py src/codemie/repository/hosted_applications/usage_repository.py \
        src/codemie/service/hosted_applications/retention.py src/codemie/service/hosted_applications/runtime.py \
        src/codemie/service/hosted_applications/usage_service.py src/codemie/rest_api/models/analytics.py \
        tests/codemie/service/hosted_applications/
git commit -m "EPMCDME-17242: Count usage from the release (drop seed, catch-up, first_data_date)"
```

---

### Task 4: Docs, OpenAPI baseline, final gates

**Files:**
- Modify: `docs/hosted-applications/architecture.md` (and the story/spec/docs that mention seed, retention, or `first_data_date`)
- Modify: `tests/codemie/rest_api/router_guards/baselines/openapi.json` (regenerate)

- [ ] **Step 1: Update the docs.**

In `architecture.md` (and the SDLC story/spec if present), replace the retention/seed/`first_data_date` paragraphs with a single sentence: usage is counted from the release (both the Elasticsearch period figures and the all-time unique users / last open). Flag the "metrics kept indefinitely" assumption.

- [ ] **Step 2: Regenerate the OpenAPI baseline.**

Run: `poetry run python -m tests.codemie.rest_api.router_guards.regenerate_baselines`
Expected: `openapi.json` updated (removes `retention_limited` and `first_data_date`; bucket fields non-null).

- [ ] **Step 3: Run the full hosted-usage gate.**

Run: `poetry run pytest tests/codemie/rest_api/router_guards/ tests/codemie/service/hosted_applications/ tests/codemie/core/hosted_applications/ tests/codemie/rest_api/security/ tests/codemie/configs/test_config_hosted_usage.py -q`
Run: `poetry run ruff check src/ tests/` and `poetry run ruff format --check src/ tests/`
Expected: all PASS

- [ ] **Step 4: Commit.**

```bash
git add docs/hosted-applications/architecture.md tests/codemie/rest_api/router_guards/baselines/openapi.json
git commit -m "EPMCDME-17242: Document count-from-release and regenerate OpenAPI baseline"
```
