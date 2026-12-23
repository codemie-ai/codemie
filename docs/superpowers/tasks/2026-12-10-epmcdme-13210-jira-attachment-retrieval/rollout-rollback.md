# Stored Jira documents: deploy and rollback procedure

## Why a procedure is needed

A Jira attachment is stored as a workspace file under `attachments/<...>/<name>`. A release **without** this feature
does not know that such a file is a binary document: its workspace read tool returns any file the model asks for, and for
an `.xlsx` or `.pdf` it returns the bytes as base64 text. Code cannot protect against an older release, so the data is
taken out of its reach before the older release runs.

## What identifies a stored document

One row in `agent_workspace_folder_owners` per stored path: `source_kind = 'stored_file'`, `source_id =` the
normalized, lower-cased workspace path, `folder = <source_id>#sha256=<hex>` (the SHA-256 of the bytes verified on save;
a record without the suffix predates it and is not content-bound). The table and its unique constraints already exist (migration
`y1z2a3b4c5d6`); this feature adds **no migration**. The row is written before the file, so a stored document is never
unprotected, and it is removed again when the first save or its verification fails. Rows are deleted with their
workspace (foreign-key cascade).

File Analysis and the Code Executor (`stored_file_paths`) re-hash the bytes they read and refuse a stored path whose
content no longer matches the recorded digest (the file was replaced by a workspace upload); the user retrieves the
attachment again to get a fresh path.

The text tools (`read`, `write`, `edit`, `delete`, `grep` of the workspace) refuse a path because it has such a row.
A file under `attachments/` without a row (a file the user or an agent created there before) behaves like any other
workspace file.

## Roll forward

Nothing to do. Deploy the release; no data migration. Files stored by an earlier build of this branch (if any ever
reached an environment) have no row and are not protected: list them with

```sql
SELECT workspace_id, path FROM agent_workspace_files
WHERE path LIKE 'attachments/%' AND deleted_at IS NULL
  AND lower(path) NOT IN (SELECT source_id FROM agent_workspace_folder_owners WHERE source_kind = 'stored_file');
```

and review them before release; none exist in an environment that never ran an earlier build.

## Roll back to a release without this feature

Run from the **new** release, in its application environment (same database settings), **before** the older release
takes traffic:

1. Count what will change: `poetry run python -c "from codemie.service.stored_file_service import set_stored_files_quarantined as q; print(q(quarantined=True, dry_run=True))"`
2. Quarantine: the same with `dry_run=False`. It soft-deletes (`deleted_at`) every **live** file row that has a
   stored-document identity row, and records each one in a ledger (`source_kind = 'stored_file_quarantine'`, `folder`
   holds the exact `deleted_at` it was hidden with). A row that was already deleted is left alone and is not recorded.
   Blobs are not touched. Ordinary files, including ordinary files under `attachments/`, are not affected.
3. Drain the new pods, then repeat step 2 once: a request already in flight may have stored a document after the first
   run. Repeating is idempotent.
4. Deploy the older release. The documents are no longer listed or readable there.

## Roll forward again after a rollback

After a release with this feature is live again, run the same call with `quarantined=False` (first `dry_run=True` to
count, then `dry_run=False`). It clears `deleted_at` only on rows still carrying the value recorded in the ledger, then
releases the ledger entries. A document the user had deleted before the quarantine was never recorded, and one the user
deleted again after it was live is no longer at the recorded value, so neither comes back. Repeating the call changes
nothing (the ledger is empty).

Interrupted quarantine: the ledger entry is written before the row is hidden, so a crash leaves a live row with a stale
entry. A repeated quarantine replaces the entry; a restore ignores an entry whose row is live.

## Verification

- Before rollback: the dry-run count equals the number of stored Jira documents expected.
- After quarantine: `SELECT count(*) FROM agent_workspace_files f JOIN agent_workspace_folder_owners o ON o.workspace_id = f.workspace_id AND o.source_kind = 'stored_file' AND lower(f.path) = o.source_id WHERE f.deleted_at IS NULL;` returns 0.
- Covered by tests: `tests/codemie/service/test_stored_file_service.py` (identity written and released, quarantine and
  restore: dry run, repeated runs, documents the user deleted before or after the quarantine, a second rollback cycle), `tests/codemie_tools/data_management/workspace/test_read_workspace_file.py` (ordinary files unaffected).
