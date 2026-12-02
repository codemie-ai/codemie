# Hosted usage: reviewer-driven simplification (MR 4880 follow-up)

## Intent

Implement Yana's review direction on MR 4880 — collapse the hosted-app usage backend down to a single rule,
"usage is counted from the release" — by removing three mechanisms that describe cases we no longer believe exist,
and revert an unrelated IdP-sync regression that was bundled into the branch.

## Decisions (confirmed with the author)

1. **Drop `first_data_date`** and the null buckets: buckets before the release show `0`, not empty.
2. **Proceed on the retention assumption** ("the metrics index keeps events indefinitely") and flag it in the MR;
   the thread stays open until ops confirms in writing. If it turns out false, the guard is a small re-add.

## Changes

### 1. Remove the retention clamp (note 2572123)

- `HOSTED_USAGE_RETENTION_DAYS` in `config.py` and `test_config_hosted_usage.py`.
- `ViewWindow.retention_limited` and the `kept` / `_next_boundary` clamp in `usage_view.view_window`;
  the window is always the nominal one (30 daily / 27 weekly buckets).
- `retention_limited` in `HostedUsageAppResponse`, in `usage_service.app_usage`, in the route description,
  and in the OpenAPI baseline.
- The retention cases in `test_usage_view.py` and `test_usage_service.py`.

### 2. Remove the seed + catch-up backfill (note 2572212; this dissolves 2569099's boundary gap)

- The migration seed: `SEED_SQL`, the `hosted_application_usage_seed` table and the `HostedApplicationUsageSeed`
  model. The migration keeps only the `create_table` of `hosted_application_user_interactions`.
- `reconcile_from_audit`, `RECONCILE_SQL`, `RECONCILE_WINDOW`, `RECONCILE_STATEMENT_TIMEOUT_MS`,
  `retention.reconcile_usage`, and the `usage_reconcile` step in `runtime.py`.
- `test_usage_seed.py`, and the seed assertions in `test_schema_parity.py` and `test_usage_repository.py`.

### 3. Remove `first_data_date` and the null buckets (note 2572621)

- `first_data_date` in `HostedUsageAppResponse` and in the `app_usage` response.
- `usage_repository.first_data_date()` and the `first_data` argument of `_buckets`; `opens` / `unique_users`
  in a bucket become non-nullable.
- The null-bucket and `first_data_date` cases in `test_usage_service.py` and `test_hosted_usage_routes.py`;
  regenerate the OpenAPI baseline.

### 4. Revert the IdP-sync regression (note 2572493)

- `idp_sync_access.py`: restore `return bool(username) and user.username == username` (drop the
  `is_service_account` requirement and its import; restore the docstring).
- Revert `test_idp_sync_guard.py` to the username-only assertions.

### 5. Docs

- `architecture.md` (and the story/spec/release notes where they exist): state once that usage is counted
  from the release, covering the Elasticsearch period figures and the all-time unique users alike.

## Non-goals

- No change to the Elasticsearch period-figure ranking/scoping, or to `usage_scope` authorization.
- Keep the `agent_workspace_service.py` ("file open") change and the other files from commit `42e00742ef`
  that the review did not flag.
- UI is out of scope (mirrored separately in `codemie-ui !2325`).
