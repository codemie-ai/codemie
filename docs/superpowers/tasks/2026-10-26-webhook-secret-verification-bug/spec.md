# Spec: Webhook Secret Verification Bypass (EPMCDME-16407)

## Problem

`WebhookService.verify_security_header` (`src/codemie/triggers/bindings/webhook.py:236-280`)
only runs GitHub/GitLab secret verification when the request's headers make the caller
*look like* that provider (`GitHubWebhookSecurity.is_github_webhook` /
`GitLabWebhookSecurity.is_gitlab_webhook`). Those header checks are entirely
caller-controlled. A caller that omits provider headers skips straight past a configured
`github_webhook_secret` or `gitlab_webhook_token` to the legacy-header check, and if that
isn't configured either, to `_handle_no_security`, which unconditionally dispatches. The
webhook route (`src/codemie/rest_api/routers/webhook.py:61-88`) has no auth dependency, so
this fallthrough is the only gate — anyone who knows a `webhook_id` can bypass a configured
secret entirely. Confirmed live on main for both GitLab and GitHub.

## Approach

Replace the per-provider "secret configured AND provider detected" gate with a single
guard, evaluated once, ahead of the existing branch order: before falling through to
`_handle_no_security`, check whether *any* security mechanism is configured on the webhook
at all — `github_webhook_secret`, `gitlab_webhook_token`, or the legacy
`security_header_name`/`security_header_value` pair. `_handle_no_security` may only run when
none of the three are configured. If one or more are configured but the request didn't
satisfy any of them (wrong/missing provider headers, no matching legacy header, or a
provider check that ran and failed), the request is rejected with 401.

This preserves the existing per-branch logic and return/raise contract untouched —
`_verify_github_signature`, `_verify_gitlab_token`, and `_verify_legacy_header` keep
deciding dispatch exactly as they do today when their own condition is met. Only the final
fallback changes: it stops being "default to dispatch" and becomes "default to reject when
anything was configured." This is a single shared guard rather than two independently
patched provider branches, per the technical analysis's risk note that patching GitHub and
GitLab separately risks leaving one path fixed and the other not.

The documented workaround (provider secret + legacy header both configured) keeps working
unchanged: the legacy-header check still runs and can satisfy the request on its own when
the provider headers don't match, because it is still consulted before the new guard's
reject path is reached.

Each new rejection path emits a `_send_verification_metric` call following the existing
`verification_method`/`error_cause` shape used by current failure branches (exact string
values are an implementation detail, not pinned by this spec).

## Alternatives considered

- **Patch each provider branch independently** (e.g., add a `github_webhook_secret and not
  is_github_webhook` reject inside the GitHub branch, same for GitLab) — rejected: the
  technical analysis flags this as the way to end up with asymmetric fixes if one branch is
  updated and the other isn't; a single shared guard covers both by construction.
- **Make `is_github_webhook`/`is_gitlab_webhook` fail closed on their own** — rejected: those
  functions are provider *detection* heuristics, legitimately used elsewhere by their own
  test suites; changing their semantics couples detection to authorization and is a larger,
  riskier change than gating the one caller (`webhook.py`) that conflates the two.

## Acceptance Criteria

1. Webhook with `gitlab_webhook_token` configured rejects (401) a request lacking a valid
   `X-Gitlab-Token`, regardless of what other headers are present or absent.
2. Webhook with `github_webhook_secret` configured rejects (401) a request lacking a valid
   signature, regardless of what other headers are present or absent.
3. Webhook with no `github_webhook_secret`, no `gitlab_webhook_token`, and no legacy
   `security_header_name`/`value` configured keeps today's behavior (dispatches via
   `_handle_no_security`).
4. Webhook with a provider secret configured AND a legacy header configured still dispatches
   when the legacy header matches, even if provider headers are absent (preserves the
   documented workaround).
5. Webhook with only `gitlab_webhook_token` configured still falls through to legacy-header
   behavior when `gitlab_webhook_token` is *not* configured (existing
   `test_gitlab_without_configured_token_falls_through_to_legacy` keeps passing unchanged).
6. New unit tests in `test_webhook_gitlab_integration.py` and `test_webhook_github_integration.py`
   cover the bypass case (secret configured, provider headers absent -> 401) for each
   provider, and the combined-with-legacy-header workaround case.

## Non-goals

- No change to the webhook route's auth model (`src/codemie/rest_api/routers/webhook.py`) —
  it stays unauthenticated at the route level; the fix is entirely inside
  `WebhookService.verify_security_header`.
- No change to `GitHubWebhookSecurity`/`GitLabWebhookSecurity` detection or signature/token
  verification math (`is_github_webhook`, `is_gitlab_webhook`, `verify_signature`,
  `verify_token`) — those are correct today; only their caller's combination logic is wrong.
- No change to the GitLab MR-action filter behavior or its `True`/`False`/raise contract.
- No change to rate limiting, Settings/credential storage, or metrics infrastructure beyond
  adding calls that follow the existing `_send_verification_metric` pattern.
- No retroactive handling for webhooks that configure both a GitHub secret and a GitLab
  token simultaneously beyond the general rule above — this is not a scenario the ticket or
  existing tests exercise, and no special-cased behavior is specified for it.

## Testing

Extend the two existing integration test files rather than adding new ones, per their
existing `_FakeSetting`/`Mock` + `_silence_metrics` patterns:
- `test_webhook_gitlab_integration.py`: add a case with `gitlab_webhook_token` configured
  and no GitLab-identifying headers/body -> expect 401; add a case with both
  `gitlab_webhook_token` and a legacy header configured, GitLab headers absent, legacy
  header valid -> expect dispatch.
- `test_webhook_github_integration.py`: mirror both cases for `github_webhook_secret`.
- Confirm `test_gitlab_without_configured_token_falls_through_to_legacy` and the GitHub
  equivalent backward-compatibility tests still pass unmodified.
