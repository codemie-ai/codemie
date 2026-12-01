# MCP rows migration rehearsal

Manual rehearsal of the Alembic revisions behind EPMCDME-15629 on a synthetic copy of production size:

- `c3a9f1e5b7d2` adds and backfills `workflow_mcp_servers` (EPMCDME-16640). It runs first.
- `e4c1a7b9d2f6` moves assistant and skill `mcp_servers` JSON into `assistant_mcp_servers` / `skill_mcp_servers`
  and drops the three old columns (EPMCDME-16490). It runs last, so its `ACCESS EXCLUSIVE` locks are held only
  for the commit and not through the workflow backfill. The order is fixed once released.

It is a plain script, not a test: pytest never collects it, `make` and CI never run it. Run it when a migration
changes, before a release, or to refresh the evidence in the MR.

## Run

Any scratch Postgres works (the script creates and drops its own schema). With the WSL scratch container:

```sh
wsl docker run -d --name pgmcdme -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=t -p 55432:5432 postgres:17
PYTHONPATH=src poetry run python scripts/mcp_rows_migration_rehearsal/run.py \
    --pg-url postgresql://postgres:pw@localhost:55432/t --report rehearsal.md
```

Options: `--assistant-entries` (12600), `--skill-entries` (421), `--workflows` (129), `--configs` (150), `--seed` (1),
`--keep-schema` (leave the schema for inspection). `--pg-url` defaults to `TEST_LOCAL_PG_URL`, then `PG_URL`.
The exit code is 1 when a check fails. Most of the wall time is importing `codemie` (the workflow revision imports
`rebuild_workflow_rows`); the migration steps themselves take seconds.

## What it does

1. Seeds the pre-migration state: catalogue, assistants, skills, version snapshots (`assistant_configurations`) and
   workflows, with clean entries and the dirty cases the revisions must handle: links, disabled and custom entries,
   ids of deleted configs, flag forms (`"false"`, `0`, `"yes"`), entries without a name, non-object entries,
   duplicates, non-array columns, malformed workflows.
2. Computes the expected result in Python from the seed. No migration code is used for the expectation.
3. Runs upgrade, downgrade, upgrade, with all revisions of a step in ONE transaction: `env.py` has no
   `transaction_per_migration`, so Alembic does the same, and the locks of the first revision are held to the end.
4. Checks: the logged backfill counts (`entries= inserted= dropped= id_cleared=`), every stored row, usage counts
   per config for assistants, skills and workflows (custom copies included), the rebuilt JSON and `usage_count`
   (assistants only) after the downgrade, the second upgrade (clean, same entries in the same order), and that `assistant_configurations` is byte-identical.
5. Prints a Markdown report to paste into the MR.

## What the numbers mean

The data is synthetic. The counts are exact and prove the backfill is lossless against an independent calculation.
The timings are indicative of a Postgres of this size, not of production hardware. The usage counts are not
comparable with the production audit (assistants 2,060, skills 288): that comparison needs the real data and the
story owner's review, see EPMCDME-16490.
