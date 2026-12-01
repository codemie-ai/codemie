# Workflow MCP rows: post-deploy re-sync (EPMCDME-16640)

For the person who runs the release. You need an admin account of the platform and a token for it. No cluster or
database access is needed.

## What it is and why

The Alembic migration `c3a9f1e5b7d2` creates the table `workflow_mcp_servers` and fills it from the stored
workflows. The new application code keeps it current on every workflow save.

During a rolling deploy, old pods keep running for a while. They save workflows without writing the table, so a
workflow saved by an old pod can be missing its rows. Until its rows are rebuilt, deleting an MCP server that this
workflow uses is not blocked. Alembic does not run again, so a second pass is needed once the old pods are gone.

## When to run it

Once, after the deploy has finished and **no pod of the old version is left** (check the rollout status). Running
it earlier is harmless but does not close the gap. Running it twice is harmless: it only rewrites workflows whose
rows differ from the stored YAML-derived data.

## How to run it

The endpoint is `POST /v1/admin/workflows/resync-mcp-rows` (admin only). It has no body.

1. **Dry run first.** It writes nothing and tells you what a real run would change:

   ```sh
   curl -sS -X POST "<api-base-url>/v1/admin/workflows/resync-mcp-rows?dry_run=true" \
     -H "Authorization: Bearer <admin-token>"
   ```

   (`<api-base-url>` is the same base URL you use for other API calls; the Swagger UI under "Admin" works too.)

2. **Real run:**

   ```sh
   curl -sS -X POST "<api-base-url>/v1/admin/workflows/resync-mcp-rows" \
     -H "Authorization: Bearer <admin-token>"
   ```

   The call returns when the run is finished (it reads every workflow once and locks one workflow at a time; expect
   seconds to a couple of minutes, not measured on production). If your gateway cuts long calls, repeat the call:
   it is safe, and work already done is not repeated.

## The response

```json
{
  "dry_run": false,
  "rewritten": 3,
  "unchanged": 830,
  "skipped": 0,
  "audit_pairs": 129,
  "audit_workflows": 102,
  "audit_mismatches": [],
  "ok": true
}
```

| Field | Meaning |
|---|---|
| `rewritten` | Workflows whose rows were rebuilt (with `dry_run=true`: that would be rebuilt). Expected to be above 0 after a rolling deploy. |
| `unchanged` | Workflows whose rows already matched. |
| `skipped` | Workflows that could not be rebuilt (the error is in the application log with the workflow id). |
| `audit_pairs`, `audit_workflows` | Distinct (workflow, config) pairs and workflows with at least one link in the table. The audit of 2026-10-30 gave 129 and 102. Production changes over time, so a small difference is normal. |
| `audit_mismatches` | Per config, the number of workflows that link it in the stored data (`json_count`) against the table (`table_count`). Must be empty after a real run. |
| `ok` | `true` when `skipped` is 0 and `audit_mismatches` is empty. |

## How to read the result

| Result | Action |
|---|---|
| `ok: true` after the real run | Done. Copy the response into the MR / release record. |
| `skipped` above 0 | Call again. If it persists, send the application log lines ("Workflow MCP re-sync skipped workflow") to the development team. |
| `audit_mismatches` not empty after the real run | Send the response to the development team. Do not rely on the delete guard for those configs until resolved. |
| HTTP `409` | Another re-sync is running. Wait for it to finish and call again. |
| HTTP `401` / `403` | The token is missing, expired or not an admin. |

## What to record in the MR

- The response of the real run (and of the dry run if you did one), the date, the environment and the application
  version.
- The backfill line from the migration log at pod start (the pod that ran the migration):
  `workflow_mcp_servers backfill: workflows=<n> rows_inserted=<n> malformed_skipped=<n>`, and the time between the
  Alembic start and end lines for the duration.
