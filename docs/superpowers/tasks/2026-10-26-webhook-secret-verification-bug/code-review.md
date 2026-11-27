---
schema: sdlc-factory/code-review@1
decision: approve
reviewed_head: 40d4e9d573c79998a28d0c32b91997c46daa872a
---

# Code review — 2026-10-26-webhook-secret-verification-bug

**Decision:** approve (check round, confidence final high · check high)  
**Reviewed head:** `40d4e9d` · **Rounds:** final → check

**Closed:** 2 fixed · 0 moot · 0 decided

Both prior blocking findings verified resolved against current source: CR-001's _reject_unmatched_secret parameters are now annotated str | None (webhook.py:475), and CR-002's verification_method now reports "github_signature,gitlab_token" when both secrets are configured and the request matches neither shape (webhook.py:484-489), with a new regression test covering the dual-secret case.

## Open — 0

## Pre-existing (not blocking) — 1

- **Half-configured legacy header silently dispatches unauthenticated** — `src/codemie/triggers/bindings/webhook.py:274-285` — when `security_header_name` is set but `security_header_value` is missing (or vice versa) and no `github_secret`/`gitlab_token` is configured, the `if security_header_name and security_header_value:` check is false and the request falls through to `_handle_no_security`, dispatching with only a warning log. Pre-existing: these lines (273-278) are unchanged by this diff, which only adds the new guard for configured-but-unmatched provider secrets at 280-283; the half-configured-legacy-header gap predates this change and is out of its scope.

## Coverage

Graded at the final round; the check round re-verified the findings, not these rows — Open and Closed above are current.

| Acceptance criterion | Status | Notes |
|---|---|---|
| AC1: GitLab token configured rejects 401 without valid X-Gitlab-Token, regardless of other headers | pass | Guard at webhook.py:282-283 covers headers-absent case; wrong-token case handled by unchanged _verify_gitlab_token. |
| AC2: GitHub secret configured rejects 401 without a valid signature, regardless of other headers | pass | Same shared guard webhook.py:282-283; new test_github_secret_configured_without_github_headers_rejected. |
| AC3: no secret or legacy header configured keeps dispatching via _handle_no_security unchanged | pass | Guard condition is false when neither github_secret nor gitlab_token set; fallback path unmodified. |
| AC4: secret configured + legacy header matches + provider headers absent -> still dispatches (documented workaround) | pass | Legacy-header branch at webhook.py:277-278 still runs before the new guard; both provider workaround tests assert dispatch. |
| AC5: existing no-token GitLab fallback test keeps passing unchanged | pass | Test file diff does not modify this test; new guard only fires when a secret is truthy. |
| AC6: new unit tests cover bypass case and legacy-header-workaround case for both providers | pass | Both integration test files add the bypass-rejected and workaround-dispatches tests. |
| Non-goal: no change to webhook route auth model (rest_api/routers/webhook.py) | pass | Diff touches only the service file and the two test files. |
| Non-goal: no change to GitHub/GitLab signature or token verification math | pass | Only the caller's fallback branch in verify_security_header changed. |
| Non-goal: new metric calls follow the existing _send_verification_metric pattern | pass | _reject_unmatched_secret matches the shape of existing failure branches. |
| Single shared guard rather than two independently patched provider branches | pass | One _reject_unmatched_secret call site gated by a single condition, not duplicated per-branch. |

Standards: commit-format pass · code-quality partial (final round) · security pass
