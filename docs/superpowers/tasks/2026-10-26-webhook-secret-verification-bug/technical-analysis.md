# Technical Research

**Task**: webhook security gitlab github
**Generated**: 2026-10-26T00:00:00Z
**Research path**: filesystem

---

## 1. Original Context

Webhook secret verification (GitLab token / GitHub signature) bypassed when provider headers are omitted.

Summary: Found while answering a customer (CodeMie 2.58, gitlab.com webhooks exposed publicly). The webhook endpoint POST <API_ROOT_PATH>/v1/webhooks/<webhook_id> is unauthenticated and protected only by per-webhook secrets. If provider-specific headers are omitted by the caller, secret verification is bypassed entirely and the request is dispatched.

Description: WebhookService.verify_security_header (src/codemie/triggers/bindings/webhook.py, lines ~262-280) applies GitLab token verification only when gitlab_webhook_token is configured AND GitLabWebhookSecurity.is_gitlab_webhook(request) is true; the same logic applies for GitHub signature verification (github_webhook_secret AND GitHubWebhookSecurity.is_github_webhook). Detection of the provider is based purely on caller-controlled request headers (X-Gitlab-Event / X-Gitlab-Token / User-Agent 'GitLab'; X-Hub-Signature(-256) / X-GitHub-Event / User-Agent 'GitHub-Hookshot'). If a caller omits these headers, the check falls through to legacy header auth, and if that is not configured, falls through to _handle_no_security which returns True (dispatches the request). This affects all versions since 2.41.0 (when GitLab token verification was added); the issue is still present on main and in 2.62.0-RC.2.

Preconditions: A webhook is created in CodeMie with a provider secret configured (GitLab Secret token or GitHub webhook secret). No legacy security header is configured on the webhook. The webhook endpoint URL (including webhook_id) is known to the caller.

Steps to Reproduce:
1. Create a webhook in CodeMie with GitLab Secret token configured (no legacy security header).
2. Send POST /v1/webhooks/<webhook_id> with an arbitrary JSON body, without X-Gitlab-Token / X-Gitlab-Event headers and with a non-GitLab User-Agent.
3. Repeat the same scenario for a webhook with github_webhook_secret configured, omitting the GitHub signature headers.

Expected Result: 401 — request is rejected because the configured token/secret is missing, regardless of other headers.

Actual Result (confirmed by live test on current main, 2026-10-26): Webhook with only GitLab Secret Token configured: POST without GitLab headers and without token -> HTTP 200 'Webhook invoked successfully' (BYPASS). GitLab header + wrong token -> HTTP 401. GitLab header + correct token -> HTTP 200. Webhook with only GitHub Webhook Secret configured: POST without GitHub headers -> HTTP 200 (BYPASS). X-GitHub-Event + invalid X-Hub-Signature-256 -> HTTP 401. Workaround verified: GitLab Secret Token + Secure Header Name/Value (legacy header) configured together closes the bypass.

Impact: Anyone who knows the webhook URL (webhook_id) can trigger assistants/workflows/datasource reindex despite a configured secret.

Suggested Fix: If any provider secret is configured on the webhook, require it regardless of header detection (missing header => 401). Fall through to 'no security' only when no secret of any kind is configured.

Affected Areas: src/codemie/triggers/bindings/webhook.py — WebhookService.verify_security_header; GitLab/GitHub webhook security verification logic.

Acceptance Criteria:
1. Webhook with configured GitLab token rejects requests lacking a valid X-Gitlab-Token (401), regardless of other headers.
2. Webhook with configured GitHub secret rejects requests lacking a valid signature (401).
3. Webhooks with no security configured keep current behavior.
4. Unit tests cover the bypass cases (no such tests exist now in tests/codemie/triggers/bindings/test_webhook_gitlab_integration.py).

---

## 2. Codebase Findings

### Existing Implementations
- `src/codemie/triggers/bindings/webhook.py` — `WebhookService`. `invoke_webhook_logic` (lines 90-201) is the single dispatch entry for all resource types (assistant/workflow/datasource). It calls `verify_security_header` (lines 236-280) once, before branching on `resource_type`.
- `verify_security_header` (lines 236-280): decides dispatch by checking, in order: (1) `github_secret and is_github_webhook` → `_verify_github_signature`; (1.5) `gitlab_token and is_gitlab_webhook` → `_verify_gitlab_token`; (2) legacy `security_header_name`/`security_header_value` → `_verify_legacy_header`; (3) else → `_handle_no_security` (returns `True`, logs a warning, dispatches).
- `is_github_webhook` is defined in `src/codemie/triggers/bindings/github_webhook_security.py` lines 46-64: `True` if `X-Hub-Signature-256`/`X-Hub-Signature` present, OR `X-GitHub-Event` present, OR `User-Agent` contains `"GitHub-Hookshot"`. All three signals are attacker-supplied request headers with no server-side enforcement that they be present.
- `is_gitlab_webhook` is defined in `src/codemie/triggers/bindings/gitlab_webhook_security.py` lines 44-50: `True` if `X-Gitlab-Event`/`X-Gitlab-Token` present, OR `User-Agent` starts with `"GitLab/"`. Same attacker-controlled-header pattern.
- `_verify_gitlab_token` (lines 347-430) delegates to `GitLabWebhookSecurity.verify_and_filter`, which does `hmac.compare_digest` token check (`verify_token`, lines 52-60) and then the MR-action filter. This path is only reached when `is_gitlab_webhook` is already `True`.
- `_verify_github_signature` (lines 282-345) delegates to `GitHubWebhookSecurity.verify_signature` (HMAC-SHA256/SHA1, constant-time compare). Also only reached when `is_github_webhook` is already `True`.
- `_handle_no_security` (lines 468-489) unconditionally returns `True` — this is the fallback actually hit when a caller omits all provider/legacy headers, even if `github_webhook_secret` or `gitlab_webhook_token` is configured on the webhook.
- `src/codemie/rest_api/routers/webhook.py` — `POST /v1/webhooks/{webhook_id}` (lines 61-88): no `Depends(authenticate)` or similar; only a rate-limit dependency (`_check_rate_limit`, fail-open on Redis errors) gates the route before `WebhookService.invoke_webhook_logic` runs. This matches the report's "unauthenticated, protected only by per-webhook secrets."

### Architecture and Layers Affected
- **Binding/service layer**: `WebhookService.verify_security_header` and its three provider-specific helpers (`_verify_github_signature`, `_verify_gitlab_token`, `_verify_legacy_header`, `_handle_no_security`) in `src/codemie/triggers/bindings/webhook.py`.
- **Security helper layer**: `GitHubWebhookSecurity.is_github_webhook` / `GitLabWebhookSecurity.is_gitlab_webhook` (provider detection) in the two `*_webhook_security.py` modules — these are the functions whose boolean result currently gates whether a configured secret is checked at all.
- **API/router layer**: `src/codemie/rest_api/routers/webhook.py` — unauthenticated route; not implicated in the fix itself but is the layer that makes the bypass externally reachable.
- Settings/credential storage (`src/codemie/rest_api/models/settings.py`, `SettingsService`) is read-only in this flow (`setting.credential(...)`) and not implicated.

### Integration Points
- `WebhookMonitoringService.send_webhook_invocation_metric` (via `_send_verification_metric`, lines 203-234) is called from every verification branch including `_handle_no_security` — any new "secret configured but header missing" branch should emit a metric the same way (existing `verification_method`/`error_cause` attribute pattern).
- `GitHubWebhookSecurity` and `GitLabWebhookSecurity` are independent, imported into `webhook.py`; no other module calls `is_github_webhook`/`is_gitlab_webhook` directly (checked — only `webhook.py` imports them for this purpose; their own test files call them directly for unit coverage).

### Patterns and Conventions
- Each provider's verification is implemented as a `classmethod` on `WebhookService`, with a corresponding `_send_verification_metric(..., verification_method=...)` call per branch (`"github_signature"`, `"gitlab_token"`, `"legacy_header"`, `"none"`). A new branch (secret configured, header missing) would plausibly follow the same `verification_method` + `error_cause` metric shape used by the existing failure paths (e.g. `"github_signature_verification_failed"`, `"gitlab_token_invalid"`, `"invalid_security_header"`).
- Provider detection (`is_github_webhook`/`is_gitlab_webhook`) and secret verification (`verify_signature`/`verify_token`) are deliberately separate methods on the security classes — the bug is in how `webhook.py` combines them (`secret_configured AND provider_detected`) rather than in either method individually.
- `verify_security_header`'s docstring (lines 238-257) already documents the three security modes and their priority order; it does not currently document a "secret configured but request doesn't look like that provider" case.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- No guide in `.ai-run/guides/` is dedicated to webhooks specifically (checked `.ai-run/guides/integration/*` — none named `webhook`). The closest relevant guide is `.ai-run/guides/development/security-patterns.md`, which has an "Untrusted Input Handling" section whose evidence line cites `gitlab_webhook_security.py:68` and states the principle: "Parse external input exactly as received; reject what cannot be parsed... fail closed on malformed input." The current `verify_security_header` logic fails *open* when provider headers are absent, which directly contradicts this stated convention.
- `docs/superpowers/tasks/2026-07-13-gitlab-mr-webhook-filters/technical-analysis.md` is a prior-task analysis (not authoritative docs) covering the same file when GitLab token verification was first added. Its "Open Questions" section recorded the decision: "How to detect provider at webhook time? ... Decision: Header-based detection is sufficient" — this is the design decision that produced the current bypass.

### Architectural Decisions
- The header-based provider detection (`is_github_webhook`/`is_gitlab_webhook`) was a deliberate choice recorded in the 2026-07-13 prior task doc, made without considering the case where a secret is configured but the caller sends no identifying headers at all.
- No inline `NOTE:`/`HACK:`/`ADR:`/`DECISION:` markers found in `webhook.py`, `github_webhook_security.py`, or `gitlab_webhook_security.py` (grepped, no matches) flagging this as a known gap.

### Derived Conventions
- Verification helpers raise `HTTPException(401, ...)` on a mismatch and return `True`/`False` on success/filtered — a fix should preserve this raise-vs-return contract so `invoke_webhook_logic`'s `should_dispatch is False` short-circuit (webhook event filtering) keeps working unchanged.
- Each new rejection path has historically paired with a `cls._send_verification_metric(..., success=False, error_cause=...)` call before raising, mirroring existing branches.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/triggers/bindings/test_webhook_gitlab_integration.py` — covers: allowed/filtered MR actions, non-MR passthrough, invalid token → 401, empty filter, and (`test_gitlab_without_configured_token_falls_through_to_legacy`) the *inverse* case — no `gitlab_webhook_token` configured, GitLab-looking request falls through to legacy header. It does **not** cover: `gitlab_webhook_token` configured + GitLab headers absent (the reported bypass).
- `tests/codemie/triggers/bindings/test_webhook_github_integration.py` — covers: valid signature success, tampered signature → 401, tampered payload → 401, event filtering, missing-secret fallback (`test_github_webhook_missing_secret_config`, where `GITHUB_WEBHOOK_SECRET` is `None` — a different scenario from the bug), and legacy-header/no-security backward-compat tests. It does **not** cover: `github_webhook_secret` configured + GitHub headers absent (the reported bypass).
- `tests/codemie/triggers/bindings/test_webhook.py` — general `invoke_webhook_logic` tests (not-found, legacy-header invalid, assistant-not-found, etc.); no GitHub/GitLab-secret-configured-but-headers-absent case either.
- `tests/codemie/triggers/bindings/test_webhook_project_guard.py` — present but not read in depth; by name, covers project-ownership checks in `handle_assistant`/`handle_workflow`/`handle_datasource`, orthogonal to this bug.
- `tests/codemie/triggers/bindings/test_github_webhook_security.py` and `test_gitlab_webhook_security.py` — unit tests for the security classes themselves (signature/token math, detection heuristics), not for `WebhookService.verify_security_header`'s combination logic.

### Testing Framework and Patterns
- `pytest` with `pytest.mark.asyncio` for async test functions (though `verify_security_header`/`invoke_webhook_logic` are synchronous classmethods called via `asyncio.to_thread` from the router).
- Mocking: `unittest.mock.Mock`/`MagicMock` with `.credential.side_effect = lambda key: {...}.get(key)` to stand in for `Settings`; a lightweight `_FakeSetting` class is used in the GitLab integration test file as an alternative to `MagicMock`.
- `_silence_metrics` autouse fixture in the GitLab test file patches `WebhookMonitoringService.send_webhook_invocation_metric` so tests don't depend on metric infra.
- GitLab MR payload fixtures (`gitlab_mr_open_payload`, etc.) live in `tests/codemie/triggers/bindings/conftest.py` (not read in full; referenced via `request.getfixturevalue`).

### Coverage Gaps
- No test exercises "secret configured (GitHub or GitLab) + request headers that don't identify the provider" — exactly the acceptance-criteria gap named in the ticket. This is the primary gap the fix's tests must close, for both providers.
- No test exercises "both a provider secret AND the legacy header configured" (the documented workaround) to pin down the fixed priority/AND-vs-OR behavior going forward.

---

## 5. Configuration and Environment

### Environment Variables
- No environment variable governs webhook secret verification; `github_webhook_secret`, `gitlab_webhook_token`, `secure_header_name`, `secure_header_value` are per-webhook credentials stored in the `Settings` model's `credential_values` (JSONB key-value pairs), retrieved via `setting.credential(key)` — not global config.
- `config.WEBHOOK_RATE_LIMIT_ENABLED`, `WEBHOOK_RATE_LIMIT_MAX_REQUESTS`, `WEBHOOK_RATE_LIMIT_WINDOW_SECONDS` (`src/codemie/configs/config.py`) govern only the rate limiter in `src/codemie/rest_api/routers/webhook.py`, unrelated to secret verification.

### Configuration Files
- No dedicated webhook-security config file; behavior is entirely data-driven from the `Settings` row located by `webhook_id` (query in `invoke_webhook_logic`, lines 96-97).

### Feature Flags and Deployment Concerns
- None found specific to webhook secret verification. The route itself has no auth dependency (`dependencies=[]` on the router, only rate-limiting on the single route) — any fix must not assume an upstream auth layer exists.

---

## 6. Risk Indicators

- The root cause is structural: both `_verify_github_signature` and `_verify_gitlab_token` are only reached when `secret_configured AND is_<provider>_webhook(request)`; `is_<provider>_webhook` is derived solely from caller-supplied headers (`X-Gitlab-Event`/`X-Gitlab-Token`/User-Agent; `X-Hub-Signature(-256)`/`X-GitHub-Event`/User-Agent). Omitting those headers defeats detection and falls through to `_handle_no_security`, which always returns `True`. A fix touching only one provider's branch (as the ticket's reproduction steps test both independently) risks leaving the other provider's identical pattern unfixed if the two branches are patched separately instead of via one shared guard ahead of both.
- Speculative: a minimal fix likely needs a single guard early in `verify_security_header` — "if github_secret or gitlab_token is configured, require the matching verification to succeed instead of falling through to legacy/no-security" — but the exact mechanism (reordering, an explicit `any secret configured` check before the no-security fallback, or making `_handle_no_security` itself secret-aware) is a design decision, not something this research determines.
- `_handle_no_security` currently has no visibility into *which* secret, if any, was configured but unmatched — any fix needs to pass that information through (or restructure the call sequence) so the "no security" path is only reached when truly no secret of any kind exists on the webhook.
- No existing test pins the current (buggy) fallthrough behavior as intentional, so a fix is unlikely to break an existing assertion — but `test_gitlab_without_configured_token_falls_through_to_legacy` specifically asserts the *absence* of a token must fall through, which is the correct behavior to preserve and must not be conflated with "token configured but headers absent."
- The endpoint is fully unauthenticated at the router layer (`dependencies=[]`), so the webhook-security-credential check in `WebhookService` is the *only* gate — raises the severity of any gap in it to a full auth bypass, consistent with the ticket's live-tested impact.

---

## 7. Summary for Complexity Assessment

This is a narrowly scoped security fix confined almost entirely to one function, `WebhookService.verify_security_header` (and its three branch helpers) in `src/codemie/triggers/bindings/webhook.py`, with the root cause traceable to `is_github_webhook`/`is_gitlab_webhook` in the two sibling `*_webhook_security.py` modules being used as a gate on whether a configured secret is even checked. No database schema, migration, router, or UI change is implicated — the router (`src/codemie/rest_api/routers/webhook.py`) and Settings storage model are read-only in this flow and need no change. The fix is logic-only: close the fallthrough so a configured `github_webhook_secret` or `gitlab_webhook_token` is enforced whenever present, regardless of which headers the caller sent, while preserving the existing GitLab MR-action filter return-value contract (`True`/`False`/raise) that `invoke_webhook_logic` depends on.

Test coverage for the surrounding verification logic is otherwise good (both `test_webhook_gitlab_integration.py` and `test_webhook_github_integration.py` cover signature/token math, event filtering, and several backward-compatibility fallbacks) but has a precise, acknowledged gap: neither file tests "secret configured, provider headers absent" for either provider, which is exactly the acceptance criteria's requirement. The main technical risk is not complexity of the fix itself but ensuring a single shared guard covers both providers symmetrically (and the legacy-header + secret combination that is the documented workaround) rather than two independently-patched, possibly-inconsistent branches — plus confirming the fix doesn't regress the explicitly-tested "no secret configured → fall through to legacy/no-security" backward-compatibility paths.

---

## 8. External References

None named by the task. The task names specific in-repository files and line ranges (`src/codemie/triggers/bindings/webhook.py` lines ~262-280, `tests/codemie/triggers/bindings/test_webhook_gitlab_integration.py`) as the affected areas, not external sources of truth outside this repository; these were read directly as part of normal Section 2/4 research and are cited above.
