---
schema: sdlc-factory/code-review@1
decision: approve
reviewed_head: fe213c426b8a990b326920595400b39527b35144
---

# Code review — EPMCDME-18442

**Decision:** approve
**Reviewed head:** `fe213c4` · **Scope:** `scripts/check_ruff_changed.py`, `scripts/git-hooks/pre_commit.sh` and their tests

**Closed:** 3 autoreview findings fixed in a1da72a5f (whole-file skip removed; only the reverted commit's parent is a
baseline; tests use a real `git revert` and a GitLab-style revert), 1 strict-ruff finding fixed in 40b6eee1c
(PLW2901, loop variable reused in `reverted_commits`).

## Open — 0

## Coverage

| Acceptance criterion | Status | Notes |
|---|---|---|
| Code a revert restores does not count as new in the strict ruff check | pass | Files as they were before the reverted commit are a second baseline; per key the larger count of the two baselines. |
| Reverts are found for `git revert` and for GitLab reverts | pass | `This reverts commit <sha>` trailer, or `Revert "<title>"` matched by subject on the target branch (last 500 commits). |
| Restored issues stay old after further edits; issues no baseline has stay new | pass | `test_a_git_revert_edited_further_keeps_restored_issues_old_and_new_ones_new`. |
| An older version that is not the reverted commit's parent is not a baseline | pass | `test_an_older_version_that_is_not_the_reverted_one_does_not_count`. |
| Pre-commit hook runs the same check; new issues fail the commit; a check that cannot run only warns | pass | Exit 1 fails with the `make ruff-changed` tip, any other non-zero exit warns. Two new hook tests. |
| Tests pass in CI | pass | Review pipeline `review-codemie-main-jkvls` on `fe213c4` passed; its build step runs `pytest tests/`, which includes `tests/scripts/`. |

## Notes

- The revert search reads the last 500 target-branch commits; a revert of an older commit falls back to the merge
  base only, which is the behaviour before this change.
- `tests/scripts/test_pre_commit_fast_hook.py` cannot run on Windows (Python starts WSL bash with a Windows path);
  the same three tests fail there without this change. They run on Linux in CI.

Standards: commit format pass · code quality pass (strict ruff: no new issue) · security pass (no secrets, no new
network or shell input beyond git output)
