# Webhook Secret Verification Bypass — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the webhook auth bypass — a configured `github_webhook_secret` or `gitlab_webhook_token` must be enforced even when the caller omits the provider-identifying headers that currently gate whether it's checked at all.

**Architecture:** Add one shared guard in `WebhookService.verify_security_header`, evaluated once, ahead of the existing `_handle_no_security` fallback: `_handle_no_security` may only run when none of `github_webhook_secret`, `gitlab_webhook_token`, or the legacy header pair are configured. If a provider secret is configured but neither the provider check nor the legacy-header check matched, reject with 401 via a new `_reject_unmatched_secret` helper. No change to provider detection (`is_github_webhook`/`is_gitlab_webhook`), signature/token math, the GitLab MR-filter contract, or the router's auth model.

**Tech Stack:** Python, pytest (`pytest.mark.asyncio` where present), `unittest.mock`.

**Spec:** `docs/superpowers/tasks/2026-10-26-webhook-secret-verification-bug/spec.md`

**Negative-constraint pass:** Spec's two rejected alternatives (patch GitHub/GitLab branches independently; make `is_*_webhook` fail closed) are both avoided — the fix is one guard shared by both providers, and `is_github_webhook`/`is_gitlab_webhook` are untouched. Non-goals confirmed untouched by this plan: router auth model (`src/codemie/rest_api/routers/webhook.py`), `GitHubWebhookSecurity`/`GitLabWebhookSecurity` detection/signature/token methods, the GitLab MR-filter `True`/`False`/raise contract, rate limiting, Settings/credential storage, and dual-secret (GitHub+GitLab on one webhook) special-casing — the single guard applies the same rule regardless, with no branch for that combination.

Commit per task using the repository's existing convention.

## Global Constraints

- Preserve the existing `True`/`False`/raise return contract of `verify_security_header` and its branch helpers (spec's Approach section).
- The legacy-header check must still run, and still be able to satisfy a request, before the new guard's reject path — this is what keeps the documented workaround (provider secret + legacy header both configured) working.
- `_handle_no_security` is reached only when zero security mechanisms are configured.

---

### Task 1: Shared guard against the configured-secret bypass

**Files:**
- Modify: `src/codemie/triggers/bindings/webhook.py:84` (new constant), `:276-280` (new guard call), and a new classmethod after `_verify_legacy_header` (currently ending at line 466)
- Test: `tests/codemie/triggers/bindings/test_webhook_gitlab_integration.py`
- Test: `tests/codemie/triggers/bindings/test_webhook_github_integration.py`

**Interfaces:**
- Consumes: `WebhookService._send_verification_metric(webhook_id, setting, success, verification_method, additional_attributes=None)` (existing, unchanged) and `WebhookService.{GITHUB_WEBHOOK_SECRET, GITLAB_WEBHOOK_TOKEN, SECURE_HEADER_NAME, SECURE_HEADER_VALUE}` (existing constants).
- Produces: `WebhookService.SECRET_CONFIGURED_HEADERS_MISMATCH` (new str constant) and `WebhookService._reject_unmatched_secret(webhook_id, setting, github_secret, gitlab_token) -> None` (new classmethod, always raises `HTTPException(401)`).

Test-first: yes — `test_gitlab_token_configured_without_gitlab_headers_rejected` and `test_github_secret_configured_without_github_headers_rejected` fail against current code (request dispatches/200 instead of raising 401); the two workaround-pinning tests already pass today and must keep passing unchanged after the fix.

- [ ] **Step 1: Add the four tests (two new-failure cases, two already-passing pinning cases)**

In `test_webhook_gitlab_integration.py`, after `test_gitlab_without_configured_token_falls_through_to_legacy`:

```python
def test_gitlab_token_configured_without_gitlab_headers_rejected():
    """Bypass regression: gitlab_webhook_token configured but the request has
    no GitLab-identifying headers at all must still be rejected (401), not
    fall through to no-security dispatch."""
    setting = _FakeSetting({"webhook_id": "w1", "gitlab_webhook_token": "tok"})
    request = Mock()
    request.headers = {"User-Agent": "curl/8.0"}
    with pytest.raises(HTTPException) as exc:
        WebhookService.verify_security_header(request, setting, b"{}")
    assert exc.value.status_code == 401


def test_gitlab_token_configured_with_legacy_header_workaround_dispatches():
    """Documented workaround: gitlab_webhook_token + legacy header both
    configured, GitLab headers absent, legacy header valid -> still
    dispatches."""
    setting = _FakeSetting(
        {
            "webhook_id": "w1",
            "gitlab_webhook_token": "tok",
            "secure_header_name": "X-Secure",
            "secure_header_value": "expected",
        }
    )
    request = Mock()
    request.headers = {"User-Agent": "curl/8.0", "X-Secure": "expected"}
    assert WebhookService.verify_security_header(request, setting, b"{}") is True
```

In `test_webhook_github_integration.py`, inside `TestGitHubWebhookIntegration` after `test_github_webhook_with_secret_requires_valid_signature` (indent as a method, `self` first arg):

```python
    def test_github_secret_configured_without_github_headers_rejected(self, github_webhook_setting):
        """Bypass regression: github_webhook_secret configured but the request
        has no GitHub-identifying headers at all must still be rejected (401)."""
        request = MagicMock(spec=Request)
        request.headers = {"User-Agent": "curl/8.0"}
        with pytest.raises(HTTPException) as exc_info:
            WebhookService.verify_security_header(request, github_webhook_setting, b"{}")
        assert exc_info.value.status_code == 401

    def test_github_secret_configured_with_legacy_header_workaround_dispatches(self, github_webhook_secret):
        """Documented workaround: github_webhook_secret + legacy header both
        configured, GitHub headers absent, legacy header valid -> still
        dispatches."""
        setting = MagicMock()
        setting.credential.side_effect = lambda key: {
            "webhook_id": "github-pr-webhook-123",
            WebhookService.GITHUB_WEBHOOK_SECRET: github_webhook_secret,
            WebhookService.SECURE_HEADER_NAME: "X-Secure",
            WebhookService.SECURE_HEADER_VALUE: "expected",
        }.get(key)
        setting.project_name = "test-project"
        setting.user_id = "user-123"
        setting.alias = "Test Webhook"

        request = MagicMock(spec=Request)
        request.headers = {"User-Agent": "curl/8.0", "X-Secure": "expected"}
        assert WebhookService.verify_security_header(request, setting, b"{}") is True
```

- [ ] **Step 2: Run both files, confirm the two bypass tests fail and the two workaround tests already pass**

Run: `poetry run pytest tests/codemie/triggers/bindings/test_webhook_gitlab_integration.py tests/codemie/triggers/bindings/test_webhook_github_integration.py -v`
Expected: `test_gitlab_token_configured_without_gitlab_headers_rejected` and `test_github_secret_configured_without_github_headers_rejected` FAIL (no exception raised / wrong status); the two `*_workaround_dispatches` tests and all pre-existing tests PASS.

- [ ] **Step 3: Add the rejection constant and helper, wire the guard**

Add after line 84 (`INVALID_SECURITY_HEADER = "Invalid security header"`):

```python
    SECRET_CONFIGURED_HEADERS_MISMATCH = "Webhook secret configured but request could not be verified"
```

Add a new classmethod after `_verify_legacy_header` (after its `return True` at line 466):

```python
    @classmethod
    def _reject_unmatched_secret(cls, webhook_id: str, setting, github_secret, gitlab_token) -> None:
        """Reject when a provider secret is configured but neither the
        provider check nor the legacy header matched.

        Raises:
            HTTPException: Always — 401. Closes the bypass where omitting
            provider-identifying headers fell through to `_handle_no_security`.
        """
        verification_method = "github_signature" if github_secret else "gitlab_token"
        logger.error(
            f"Webhook '{webhook_id}' has a configured secret but the request did not "
            f"match it. Project: '{setting.project_name}', UserID: '{setting.user_id}'"
        )
        cls._send_verification_metric(
            webhook_id,
            setting,
            success=False,
            verification_method=verification_method,
            additional_attributes={"error_cause": "secret_configured_header_mismatch"},
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=cls.SECRET_CONFIGURED_HEADERS_MISMATCH)
```

Replace lines 279-280 (`# Priority 3: No security configured (fallback for backward compatibility)` / `return cls._handle_no_security(webhook_id, setting)`) with:

```python
        # Priority 3: reject when a secret is configured but unmatched; only
        # fall through to "no security" when nothing at all is configured.
        if github_secret or gitlab_token:
            cls._reject_unmatched_secret(webhook_id, setting, github_secret, gitlab_token)

        return cls._handle_no_security(webhook_id, setting)
```

- [ ] **Step 4: Run both test files again, confirm all tests pass**

Run: `poetry run pytest tests/codemie/triggers/bindings/test_webhook_gitlab_integration.py tests/codemie/triggers/bindings/test_webhook_github_integration.py -v`
Expected: PASS — all tests in both files, including every pre-existing test (`test_gitlab_without_configured_token_falls_through_to_legacy`, `test_github_webhook_missing_secret_config`, `test_no_security_logs_warning`, etc.) unmodified and passing.

- [ ] **Step 5: Commit**
