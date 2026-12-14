# Review notes — addendum to code-review-final.json

Written by the orchestrating session after rechecking the first standalone run. This file is **not**
triage output; `code-review-final.json` and `code-review-brief.md` are unchanged and remain the
machine verdict and the display brief for this run.

## Scope of this run

- Branch `EPMCDME-14362-disallow-mp4-extension`, head `6dec7b7ab`.
- Base `origin/main` = `d316d85ba` (the real merge-base). Local `main` was stale at `14f79e1d7`.
- Diff: 2 files, +127 (`src/codemie/rest_api/models/index.py` +45,
  `tests/codemie/rest_api/models/test_index_models.py` +82), sha256 `66f4ba2b…8eabbbcf`.
- Profile `balanced`; edge-case, acceptance and standards lenses ran. Spec: story contract C1–C8.

## Verdict (unchanged)

`request-changes`, confidence high, 1 finding.

- **CR-001 (major)** — `index.py:1625`: new enum and `validate_files_not_disallowed` appended to a
  ~1,980-line module, against "Module Cohesion" in `.ai-run/guides/standards/code-quality.md`.
  Suggested fix: new module for the enum and validator, imported by `index.py`, tests moved alongside.
  Not fixed. Fix pack: `code-review-fix-pack.local.md`.

## Findings from the recheck, outside the verdict

1. **First standalone run is unreliable.** `../2026-10-14-disallow-mp4-standalone/` used the stale
   local-main base (635 files) so its 5 standards blockers and CR-006 (`kb_sharepoint.py`, never
   touched by this branch) do not apply to this change.
2. **Filename edge cases accepted by design (contract C2, literal `os.path.splitext`):**
   `clip.mp4 ` (trailing space → ext `mp4 `) and `clip.mp4.` (trailing dot → ext empty) are not
   rejected. Trailing space was a conscious decision ("no stripping at all"); trailing dot is the same
   class and was not separately decided. Mention both in the MR; the UI mirror must match C2.
3. **Branch history is left as is (owner decision).** The branch history is not rewritten; the MR is
   squash-merged to `main`, so the intermediate commits do not reach it.
4. **Local `main` is stale** (`14f79e1d7` vs `origin/main` `d316d85ba`). Any review without an explicit
   `--base origin/main` will pull in unrelated files.

## Not changed

- `docs/superpowers/tasks/2026-10-09-disallow-mp4-file-datasource/code-review-final.json` (older,
  low-confidence verdict of the closed sdlc-light run) — matches the gate ledger, left as is.
- Source code, tests, gate ledger and Jira ticket.
