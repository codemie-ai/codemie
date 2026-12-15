# Technical Research

**Task**: webhook github filtering jsonpath
**Generated**: 2026-09-14T00:00:00Z
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-13797
Implement advanced filtering for GitHub webhook integration

Summary
Implement advanced filtering for GitHub webhook integration

Description
Create advanced filtering capabilities for GitHub webhook events so that workflows are executed only when webhook payloads match configured filtering conditions.

The filtering should support JSON path evaluation against the webhook body. This will allow users to handle GitHub webhook actions more granularly and reduce noisy workflow executions, especially for large monorepos with multiple developers.

This capability is critical for database management because the workflow execution table is currently approximately 8GB and receives 500+ daily executions. Reducing unnecessary workflow runs will help control database growth, improve operational efficiency, and make webhook-triggered workflow automation more scalable.

Preconditions
GitHub webhook integration is available in the platform.
At least one workflow can be triggered by GitHub webhook events.
Webhook payloads are received and processed by the platform.
Users can configure webhook integration settings for a workflow or project.
Workflow execution records are stored in the workflow execution table.

Scenarios of Use
A user configures a GitHub webhook integration for a workflow.
The user defines one or more filtering conditions based on JSON paths in the GitHub webhook body.
A GitHub webhook event is received by the platform.
The platform evaluates the configured JSON path filters against the webhook payload.
If the webhook payload matches the configured filters, the workflow is triggered.
If the webhook payload does not match the configured filters, the workflow is not triggered.
The skipped event does not create unnecessary workflow execution records.
Users working with large monorepos can reduce noisy executions caused by frequent webhook activity from multiple developers.

Affected Areas
GitHub webhook integration configuration
Webhook event processing logic
Workflow trigger evaluation logic
Workflow execution creation logic
Workflow execution table/database storage
Webhook integration logs and diagnostics
Documentation for webhook filtering configuration

Acceptance Criteria
Users can configure filtering rules for GitHub webhook integrations based on JSON paths in the webhook body.
The platform evaluates configured JSON path filters before creating a workflow execution.
A workflow is triggered only when the received GitHub webhook payload matches the configured filtering conditions.
A workflow is not triggered when the received GitHub webhook payload does not match the configured filtering conditions.
Filtered-out webhook events do not create unnecessary workflow execution records.
Filtering supports granular handling of GitHub webhook actions and payload fields.
Filtering configuration is visible and understandable in the webhook integration settings.
Invalid JSON path expressions are validated and reported to the user before saving the configuration.
Existing GitHub webhook integrations continue to work without regression.
If no advanced filters are configured, existing webhook behavior remains unchanged.
Webhook filtering behavior is covered by automated tests for matching, non-matching, invalid filter, and backward compatibility scenarios.
Documentation is updated to describe how to configure GitHub webhook JSON path filtering.
The implementation supports the operational goal of reducing noisy executions in large monorepos and helping control workflow execution table growth.

Design constraints:
- Prefer a reusable/provider-agnostic filtering mechanism rather than hardcoded GitHub-specific checks.
- Design should remain extensible to support different payload structures and future webhook providers.

Reference: EPMCDME-8384 — review the corresponding repository implementation and associated .md documentation as the primary technical reference. Search the repo (code, docs, .ai-run/guides, changelogs, git log) for anything related to EPMCDME-8384 or a prior webhook/filtering implementation and inspect it closely as the primary technical reference.

Environment note: Use Podman for all container operations, not Docker.
Testing notes: Use `poetry run pytest`. Focus on webhook-related tests.

---

## 2. Codebase Findings

### Existing Implementations

**Webhook dispatch core**
- `src/codemie/rest_api/routers/webhook.py` — `POST /v1/webhooks/{webhook_id}` entry point. Reads raw body, applies a Redis-backed rate limiter (`_check_rate_limit`, gated by `config.WEBHOOK_RATE_LIMIT_ENABLED`), then calls `WebhookService.invoke_webhook_logic` in a thread.
- `src/codemie/triggers/bindings/webhook.py` — `WebhookService` (synchronous `@classmethod`s):
  - `invoke_webhook_logic(request, webhook_id, background_tasks, raw_payload)` — looks up the `Settings` row for the webhook via `SettingsService.retrieve_setting(...)`, checks `is_enabled`, calls `verify_security_header`, and only then dispatches to `handle_assistant` / `handle_workflow` / `handle_datasource`. `handle_workflow` (line 509) schedules `invoke_workflow` as a background task, which itself calls `POST /v1/workflows/{workflow_id}/executions` (the workflow-execution-creating call) — this is the point in the pipeline that a JSON-path filter must sit before, to satisfy AC "no unnecessary workflow execution records".
  - `verify_security_header(request, setting, raw_payload) -> bool` (line 235) — the single dispatch decision point. Returns `True` to dispatch, `False` to ACK 200 without dispatching (used today for GitLab's MR-action filter), or raises `HTTPException` (401 auth failure, 400/500 for GitHub). Priority-ordered branches: GitHub signature → GitLab token → legacy header → no-security fallback.
  - `_verify_github_signature` (line 281) — verifies signature then applies `GITHUB_EVENT_FILTER` (`github_event_filter`, comma-separated event-type allowlist) via `GitHubWebhookSecurity.validate_event_type`, which **raises `HTTPException(400)`** rather than returning `False`/ACK-200 — this is a behavioral asymmetry vs. the GitLab path (see Risk Indicators).
  - `_verify_gitlab_token` (line 346) — delegates to `GitLabWebhookSecurity.verify_and_filter`, which returns `(dispatch: bool, filtered_action: str|None)`; a filtered MR action returns `(False, action)` and the caller ACKs 200 (`WEBHOOK_EVENT_FILTERED = "Webhook received, event filtered out"`).
- `src/codemie/triggers/bindings/github_webhook_security.py` — `GitHubWebhookSecurity`: `is_github_webhook`, `verify_signature` (HMAC SHA-256/SHA-1), `validate_event_type(request, allowed_events)` (checks the `X-GitHub-Event` **header**, not the body), `extract_github_metadata`. No body/JSON-path awareness at all today — filtering is header-based event-type only.
- `src/codemie/triggers/bindings/gitlab_webhook_security.py` — `GitLabWebhookSecurity`: the most recent (EPMCDME-8384) provider module, and the one the ticket names as the primary reference. Key methods: `_parse_body` (best-effort dict/str/bytes → dict, returns `{}` on any parse failure, never raises), `is_mr_event`, `extract_mr_action` (reads `object_attributes.action`, falls back to top-level `action`), `validate_mr_event_type`, `apply_mr_action_filter(raw_payload, event_filter) -> (dispatch, filtered_action)`, `verify_and_filter` (auth + filter combined). This module demonstrates the codebase's current best-practice shape for "authenticate, then evaluate a body-driven filter, then decide dispatch-vs-ACK" — but the filter itself is a **hardcoded closed-set MR-action allowlist**, not a generic path evaluator.
- `src/codemie/service/settings/settings.py` — `SettingsService.create_setting`/`update_settings` persist webhook config as JSONB `credential_values` key/value pairs (`Settings.credential(key)` reads them back). `check_webhook_unique` (line 1985) is the only webhook-specific validation currently run at save time, and only checks `webhook_id` uniqueness — there is no per-field syntax validation hook (e.g., for a JSON path string) in this save path today.
- `src/codemie/service/monitoring/webhook_monitoring_service.py` — `WebhookMonitoringService.send_webhook_invocation_metric` / the `_send_verification_metric` helper in `WebhookService` — every verification path emits a metric tagged with `verification_method` and an `additional_attributes` dict; GitLab's filtered-out path tags `error_cause`/`filtered_action` distinctly from auth failures (see Guides below).

**Existing "JSON path" precedent (workflow layer, not webhooks)**
- `src/codemie/workflows/utils/transform_node_utils.py::extract_field(source_data, source_path, default)` (line 140) — used by `TransformNode` (`src/codemie/workflows/nodes/transform_node.py`) and documented in its docstring as "JSONPath/dot notation", but the implementation is **plain dot-notation only**: it splits `source_path` on `.` and walks nested dicts with `.get()`; no bracket/array indexing, no wildcards, no filter expressions (`[?(@.x==y)]`), no root `$` anchor. This is the closest in-repo prior art for "path into a JSON payload" but is not a real JSONPath engine and cannot be reused as-is for arbitrary JSON path filter expressions against arrays (e.g., `commits[*].message` or `pull_request.labels[?(@.name=='bug')]`).
- No JSONPath library (`jsonpath-ng`, `jsonpath-python`, `jmespath`) is a **direct** dependency. `jsonpath-python>=1.0.6` and `jmespath` appear only as *transitive* dependencies (of `unstructured-client` / `boto3`-family packages per `poetry.lock`) and are not imported anywhere in `src/codemie` — grepping `jsonpath|JSONPath|json_path` across `*.py` returns only the `transform_node` dot-notation code and unrelated AWS Bedrock AgentCore files. Any JSON-path filter for this ticket needs either a new direct dependency or a new bespoke evaluator.

### Architecture and Layers Affected

- **Router layer**: `src/codemie/rest_api/routers/webhook.py` — no changes expected beyond what already flows through `WebhookService`.
- **Security/filter layer**: `src/codemie/triggers/bindings/*_webhook_security.py` + `webhook.py`'s `verify_security_header` composition — this is where the new GitHub JSON-path filter would be evaluated, per the established per-provider-class pattern.
- **Settings/config layer**: `src/codemie/service/settings/settings.py` (`SettingsService.create_setting`/`update_settings`) — where a "validate before saving" hook for JSON path syntax would need to live if enforced server-side; `src/codemie/rest_api/models/settings.py` (`Settings.credential`) is the read-back accessor.
- **Workflow execution layer**: `src/codemie/triggers/actors/workflow.py::invoke_workflow` and `src/codemie/service/workflow_service.py` / `src/codemie/core/workflow_models/workflow_execution.py` — the execution record is created downstream, at `POST /v1/workflows/{workflow_id}/executions`; the ticket's DB-growth motivation is satisfied purely by never reaching this call for filtered-out webhook events (no changes to this layer's schema are evidenced as necessary).
- **UI layer**: the settings UI (`codemie-ui`, e.g. `settingsUIConfig.ts`, `CredentialFields.tsx`) referenced extensively in the EPMCDME-8384 plan is **not present in this repository checkout** — it lives in a separate `codemie-ui` repo, out of scope for filesystem research here but relevant to full delivery (frontend field for entering JSON path filters, and any client-side syntax validation).

### Integration Points

- `WebhookService.verify_security_header` is the sole internal integration point between provider-specific security classes and the dispatch decision; `invoke_webhook_logic` is the only caller.
- `GitHubWebhookSecurity` currently has one caller (`WebhookService._verify_github_signature`) and one production dependency direction: `webhook.py` → `github_webhook_security.py` (no reverse dependency).
- Downstream of a successful dispatch: `handle_workflow` → `background_tasks.add_task(invoke_workflow, ...)` → HTTP POST to `/v1/workflows/{workflow_id}/executions` (internal, signed via `sign_internal_request`). No external service calls are involved in filtering itself — GitHub payload arrives already as `raw_payload: bytes` on the inbound request.
- `WebhookMonitoringService` is the external-facing integration point for observability (metrics), consumed by `webhook.py`'s `_send_verification_metric`.

### Patterns and Conventions

- **Per-provider security class** under `triggers/bindings/*_webhook_security.py`, each exposing `@classmethod`s only, composed by `WebhookService.verify_security_header` in a fixed priority chain (`webhook.py:235`). This is the pattern the design constraint ("provider-agnostic ... extensible to future webhook providers") pushes against for the filter itself, while still being consistent with the auth-detection composition.
- **Dispatch signal contract**: every terminal path of `verify_security_header` (and the provider helpers it delegates to) returns `bool` — `True` dispatch, `False` ACK-200-without-dispatch. This is explicitly documented as a rule (see `.ai-run/guides/integration/external-services.md` below) — "`None` returns are a bug."
- **Body-parsing-never-raises**: `GitLabWebhookSecurity._parse_body` treats any decode/parse failure as "not a known event" and returns `{}`, never raising from a parse error — documented convention (see Guides).
- **Filter-vs-auth metric separation**: `_send_verification_metric` tags `error_cause` distinctly for auth failures (`gitlab_token_invalid`, `github_signature_verification_failed`) vs. benign filtering, so dashboards don't conflate the two.
- **No schema/DB migration for provider settings** — all new provider config (`gitlab_webhook_token`, `gitlab_event_filter`, `github_event_filter`) is stored as JSONB key/value pairs in the existing `credential_values` column via `setting.credential(key)`; no Alembic migration was needed for EPMCDME-8384 and none is evidenced as necessary for this ticket either.
- **Empty-filter-allows-all** default-on convention, preserved across both GitHub (`github_event_filter`) and GitLab (`gitlab_event_filter`) to guarantee "no filter configured → unchanged behavior" (directly matches this ticket's AC).

---

## 3. Documentation Findings

### Guides and Architecture Docs

- `.ai-run/guides/integration/external-services.md` (section "Inbound webhook providers", added by the EPMCDME-8384 work) is the single most relevant guide and reads as a distilled spec of the intended pattern:
  - "Response codes for benign filtering: `2xx` for 'received, filtered out'; `4xx` for auth failures only. Providers auto-deactivate endpoints after repeated non-2xx." — directly applicable to how a GitHub JSON-path filter should respond (today GitHub's event-type filter instead raises `400`, which conflicts with this rule — see Risk Indicators).
  - "Mixed event types on one URL: A single webhook URL can receive multiple event types. A filter for one event type must not reject the others — pass unknown/off-topic events through."
  - "Verification code location: Provider-specific verification (signature/token, event filter, metadata extraction) lives in a per-provider class under `triggers/bindings/*_webhook_security.py`. `webhook.py` composes them and owns logging/metrics tied to `Settings`."
  - "Dispatch signal: Every path of `WebhookService.verify_security_header` returns `bool` ... `None` returns are a bug."
  - "Body parsing: Parse the raw payload once inside the security class. Treat parse failures as 'not a known event' and pass through; do not raise from a parse error."
  - "Error causes on metrics: Distinguish auth failure ... from routine filter rejections ... so dashboards don't merge attacks with benign filters."
- `.ai-run/guides/development/security-patterns.md` references the strict UTF-8 decode / explicit-rejection pattern at `gitlab_webhook_security.py:68` as the standard for handling malformed payloads.
- `.ai-run/guides/development/error-handling.md` references the logged-fallback pattern at `webhook.py:352` (the `_verify_gitlab_token` filtered-branch logging) as the standard for "silently substituting a default" being unacceptable without a logged, identifiable cause.
- `.ai-run/guides/development/logging-patterns.md` references the per-class metric error-cause separation at `webhook.py:398` as the standard for not conflating security failures with routine filtering on dashboards.
- `docs/webhook-configuration.md` is the user-facing doc EPMCDME-8384 created/extended; it documents GitHub's `github_event_filter` (comma-separated event types) and GitLab's `gitlab_event_filter` (comma-separated MR actions), including a Troubleshooting section. This is the doc this ticket's AC ("Documentation is updated...") should extend with the GitHub JSON-path filter.

### Architectural Decisions

- EPMCDME-8384's two prior task runs are recorded under `docs/superpowers/tasks/2026-07-13-gitlab-mr-webhook-filters/` (initial feature) and `docs/superpowers/tasks/2026-07-30-gitlab-mr-action-from-object-attributes/` (a follow-up bug fix). The follow-up's `technical-analysis.md` documents a real defect: the initial implementation read the MR action from the wrong payload level (top-level `action` instead of `object_attributes.action`), discovered only via a live GitLab webhook replay — not by code reading, and not caught by 111 passing unit tests, because the test fixtures encoded the same wrong assumption as the implementation. This is a directly applicable cautionary precedent: **synthetic test fixtures for a new GitHub JSON-path filter must be built from real/verified GitHub payload shapes**, not just structurally-plausible approximations, or an analogous silent-filter-always-drops-everything defect can recur undetected.
- The 2026-07-13 plan's Task 4 revision note records a rejected design (free-text comma-separated filter field reused for GitLab, mirroring GitHub's) as insufficiently validated/discrete for the discrete-action use case, replaced with a checkbox-group UI component — evidence that "validate before saving" and "visible and understandable" ACs have previously driven UI rework in this exact feature area.

### Derived Conventions

- No dedicated "webhook filtering" guide beyond the `external-services.md` section above; conventions are otherwise derived directly from the two existing provider security modules described in Section 2.

---

## 4. Testing Landscape

### Existing Coverage

- `tests/codemie/triggers/bindings/test_webhook.py` — unit tests directly against `WebhookService` methods (`invoke_webhook_logic`, `verify_security_header`) using `MagicMock`/`_FakeSetting` stand-ins for `Settings`.
- `tests/codemie/triggers/bindings/test_webhook_github_integration.py` (`TestGitHubWebhookIntegration`, `TestBackwardCompatibility`, `TestSecurityRequirements`) — covers signature success/failure, event filtering (header-based), missing-secret config, legacy-header fallback, no-security warning path.
- `tests/codemie/triggers/bindings/test_github_webhook_security.py` (194 lines) — unit tests for `GitHubWebhookSecurity` in isolation.
- `tests/codemie/triggers/bindings/test_webhook_gitlab_integration.py` (165 lines) and the GitLab-focused portion of `test_webhook.py`/`test_gitlab_webhook_security.py` — token verification, MR-action filter allow/deny/empty-filter, fall-through-when-unconfigured (backward compatibility).
- `tests/codemie/triggers/bindings/conftest.py` (116 lines) — shared fixtures, including a `_mr_payload` factory for GitLab MR payloads across all seven MR actions plus a non-MR `push` negative case; this is the fixture file the EPMCDME-8384 follow-up fix found to encode a payload-shape defect (see Architectural Decisions above).
- `tests/codemie/rest_api/routers/test_webhook_router.py`, `test_webhook_project_guard.py`, `test_webhook_rate_limiter_import.py` — router-level and cross-cutting concern tests (rate limiting, project ownership guard) that any new filter code must not regress.
- `tests/codemie/service/monitoring/test_webhook_monitoring_service.py` — covers the metrics side.

### Testing Framework and Patterns

- `pytest = "^8.3.1"`, `pytest-asyncio = "^0.23.7"`, `pytest-mock = "^3.14.0"`, `pytest-httpx = "^0.35.0"`, `pytest-cov`, `pytest-env` (from `pyproject.toml`). `Makefile` target `test` runs `poetry run pytest tests/`; `make test-harness` (line 73) runs a broader integration/e2e gate.
- Mocking pattern: `unittest.mock.Mock`/`MagicMock` for FastAPI `Request` objects (headers set as plain dicts), `_FakeSetting` lightweight stand-ins exposing `.credential(key)`, `.project_name`, `.user_id`, `.alias` rather than a full ORM `Settings` instance — the established convention for unit-testing `verify_security_header` and its helpers without a DB.
- `@pytest.fixture(autouse=True)` silencing of `WebhookMonitoringService.send_webhook_invocation_metric` via `patch.object` is standard across the GitLab test modules to avoid metric-emission side effects/noise in unit tests.
- Fixture-sharing via `conftest.py` for realistic provider payloads (per-event-type factory functions) is the established pattern for a new payload-shape family — the same approach a GitHub JSON-path filter's test payloads should follow, ideally validated against real captured GitHub deliveries per the EPMCDME-8384 follow-up lesson.

### Coverage Gaps

- No existing test exercises a **body-content-based** filter for GitHub — `test_github_webhook_security.py`'s event filtering is header-only (`X-GitHub-Event`). A JSON-path filter against the webhook body is an entirely new test surface.
- No existing test covers "invalid filter expression validated/reported before saving" for any provider — `SettingsService.create_setting`/`update_settings` have no filter-syntax validation tests today because no such validation exists yet.
- No existing test verifies that a filtered-out event **does not** create a workflow execution record end-to-end (existing GitLab/GitHub filter tests assert on `verify_security_header`'s return value and status codes, not on `invoke_workflow`/execution-creation being skipped) — the ticket's core DB-growth AC has no direct existing regression test to extend.

---

## 5. Configuration and Environment

### Environment Variables

- No dedicated webhook-filter environment variables exist today. Adjacent webhook config lives in `src/codemie/configs/config.py`: `WEBHOOK_RATE_LIMIT_ENABLED` (default `True`), `WEBHOOK_RATE_LIMIT_MAX_REQUESTS` (10), `WEBHOOK_RATE_LIMIT_WINDOW_SECONDS` (60), `WEBHOOK_RATE_LIMIT_REDIS_KEY_NAMESPACE` — these are process-wide settings via the Redis-backed rate limiter (`webhook_rate_limiter.py`), unrelated to per-webhook filter configuration (which is stored per-`Settings` row, not as env vars).

### Configuration Files

- Per-webhook filter/security configuration (`github_webhook_secret`, `github_event_filter`, `github_require_sha256`, `gitlab_webhook_token`, `gitlab_event_filter`, `secure_header_name/value`, `resource_type`, `resource_id`, `is_enabled`, `webhook_id`) is stored as JSONB `credential_values` on the `Settings` row (`src/codemie/rest_api/models/settings.py`), not in a static config file — any new GitHub JSON-path filter field would follow this same storage convention (new `credential_values` key(s), no schema migration).
- `docs/webhook-configuration.md` is the canonical user-facing configuration reference for both providers today.

### Feature Flags and Deployment Concerns

- No feature flag currently gates webhook filtering (GitHub or GitLab); both are unconditionally available once the corresponding credential fields are populated. `WEBHOOK_RATE_LIMIT_ENABLED` is the only related boolean toggle in the domain, and it governs rate limiting, not filtering.
- No Dockerfile/CI/CD reference to webhook filtering was found; the task's own "use Podman for container operations" note appears to be a general environment instruction rather than something referencing existing filtering-specific container config.

---

## 6. Risk Indicators

- **No real JSONPath engine in the codebase or as a direct dependency.** The only in-repo precedent (`transform_node_utils.extract_field`) is plain dot-notation despite being described as "JSONPath" in its docstring — it cannot evaluate array predicates, wildcards, or bracket indexing. `jsonpath-python` and `jmespath` exist only as *transitive* dependencies of unrelated packages (`unstructured-client`, boto3-family), not vetted or imported for this purpose. Speculative: delivering true JSON-path semantics (as opposed to dot-notation) will likely require adding a new direct dependency (e.g., `jsonpath-ng`) and a Poetry/lock update, which is itself a supply-chain/license/CVE-review surface, not just an implementation task.
- **Existing GitHub filter behavior conflicts with the documented "benign filtering must ACK 2xx" convention.** `_verify_github_signature`'s call to `GitHubWebhookSecurity.validate_event_type` raises `HTTPException(400)` on a filtered-out event type, whereas the GitLab path (and the `.ai-run/guides/integration/external-services.md` rule it codified) treats benign filtering as a `(False, ...)`/200-ACK case specifically because "providers auto-deactivate endpoints after repeated non-2xx." Speculative: extending GitHub filtering to JSON-path predicates raises the question of whether the *existing* header-based `github_event_filter` 400-response behavor is also brought in line with this convention, which is a backward-compatibility-sensitive decision the plan will need to make explicit.
- **Prior EPMCDME-8384 defect class**: the follow-up fix (`2026-07-30-gitlab-mr-action-from-object-attributes`) shows that a filter reading the wrong payload level silently drops *all* matching events while still returning 200 — invisible in metrics/logs unless specifically watched for. A GitHub JSON-path filter is exactly this kind of body-shape-sensitive logic, and GitHub's actual payload nesting (e.g., `pull_request.action` vs. top-level `action`, `repository.full_name`, `commits[].modified`) must be verified against real captured deliveries, not assumed, echoing the explicit lesson recorded in that ticket's technical-analysis.md.
- **No settings-save-time validation hook exists today.** `SettingsService.create_setting`/`update_settings` only validates webhook-ID uniqueness (`check_webhook_unique`); there is no generic per-field syntax-validation mechanism to hang a "reject invalid JSON path before saving" AC on. This is new plumbing, not an extension of an existing validated-input pattern.
- **UI is out of this repository.** `codemie-ui` (where `settingsUIConfig.ts`/`CredentialFields.tsx` and any client-side JSON-path validation/UI affordances would live, per the EPMCDME-8384 plan's Task 4) is not present in this checkout — full delivery of "filtering configuration is visible and understandable" and "invalid ... reported to the user before saving" likely spans a second repository not visible to this research pass.
- **Design-constraint tension**: the ticket explicitly asks for a "reusable/provider-agnostic filtering mechanism," but the only existing pattern for webhook filtering (`gitlab_webhook_security.py`'s MR-action allowlist, composed via `webhook.py`'s per-provider priority chain) is intentionally provider-specific in both code location and stored-credential-key naming (`gitlab_event_filter` vs. `github_event_filter`). Meeting the provider-agnostic constraint plausibly requires a shared/generic filter-evaluation utility invoked from each provider's security class rather than a third parallel hardcoded implementation — this is a design decision for the planning stage, not something this research resolves.

---

## 7. Summary for Complexity Assessment

This task touches three layers: the webhook security/dispatch layer (`src/codemie/triggers/bindings/webhook.py` and `github_webhook_security.py`, following the `gitlab_webhook_security.py` pattern as the ticket's named reference), the settings persistence layer (`SettingsService.create_setting`/`update_settings` in `src/codemie/service/settings/settings.py`, JSONB `credential_values` — no DB migration expected), and documentation (`docs/webhook-configuration.md`). A companion `codemie-ui` repository (not present in this checkout) is very likely also in scope for the "visible and understandable" / "validated before saving" UI-facing ACs, meaning full delivery spans two repositories even though this research covers only the backend one.

Technical novelty is real: the codebase has no working JSONPath engine today — the only "JSONPath" reference in-repo (`transform_node_utils.extract_field`) is plain dot-notation and cannot express the array/predicate filtering a "JSON path evaluation against the webhook body" AC implies, and no JSONPath library is a direct dependency (only transitive, via unrelated packages). The existing GitHub/GitLab filter precedents are both flat allowlist comparisons (header event-type, or a closed-set MR-action string), not general-purpose path evaluators, so this ticket introduces a new capability rather than extending an existing one. The prior EPMCDME-8384 feature also produced a real, silently-passing-tests defect (wrong payload-level read) discovered only via live webhook replay — a directly relevant precedent for how easily a body-shape assumption can be wrong and go undetected by synthetic fixtures.

Test coverage in the affected area is otherwise strong and the patterns to extend are clear (`conftest.py` fixture factories, `_FakeSetting`/mocked `Request` unit tests, `verify_security_header`-level integration tests, autouse metric-silencing), but there is a specific, named coverage gap for anything AC-critical here: no test today verifies that a filtered-out webhook skips workflow-execution creation end-to-end, and no test exists for settings-save-time filter-syntax validation, because neither capability exists yet. Combined with the unresolved design tension between the ticket's "provider-agnostic" constraint and the codebase's currently provider-specific filter pattern, and the missing UI-repo visibility, this is a moderate-to-large-complexity feature addition rather than a small bugfix-shaped change.

---

## 8. External References

- **EPMCDME-8384** (named explicitly by the task as "the primary technical reference"). Resolved entirely within this repository via `git log --all --grep`, ticket-ID grep across `docs/`, and direct reads — no external/out-of-repo path was implicated.
  - Commits: `a974ab85b6` ("Add GitLab MR action coverage tests and webhook configuration docs", 2026-07-23) and `8721082f44` ("Read GitLab MR action from object_attributes (MR-action filter dropped every event)", 2026-08-04).
  - Prior task docs: `docs/superpowers/tasks/2026-07-13-gitlab-mr-webhook-filters/plan.md` (955-line implementation plan for the original GitLab MR-action filter feature) and `docs/superpowers/tasks/2026-07-30-gitlab-mr-action-from-object-attributes/technical-analysis.md` (the follow-up defect analysis).
  - Key facts a spec for this ticket needs from these:
    1. The **shape of the filter mechanism to mirror**: a per-provider `*_webhook_security.py` class (here, `GitLabWebhookSecurity`) that exposes an `apply_*_filter(raw_payload, filter_config) -> (dispatch: bool, filtered_value)` tuple, composed by `WebhookService.verify_security_header`'s priority chain, returning `False`/200-ACK (not raising) for benign filtering.
    2. The **payload-shape defect lesson**: "Real GitLab payload shape (verified, GitLab 17.11.7) ... No top-level `action`. The action is `object_attributes.action`" and "All 111 binding tests passed against a broken implementation" because the test fixture (`conftest.py::_mr_payload`) encoded the same wrong assumption as the code — meaning GitHub JSON-path filter test fixtures must be built/verified against real captured GitHub payloads, not assumed structure.
    3. The **documented convention this feature codified**, now living in `.ai-run/guides/integration/external-services.md` under "Inbound webhook providers": 2xx-for-benign-filtering / 4xx-for-auth-only, one-URL-multiple-event-types must not cross-reject, provider logic lives in `triggers/bindings/*_webhook_security.py`, `verify_security_header` must always return `bool` (never `None`), body parsing happens once inside the security class and never raises on parse failure, and filter-rejection metrics must carry a distinct `error_cause` from auth-failure metrics.
    4. The **rejected UI design lesson** from the 2026-07-13 plan's Task 4 revision note: a free-text comma-separated filter field was found insufficient for discrete/validated selection and was replaced with a dedicated checkbox-group component — evidence that this ticket's "validated before saving" / "visible and understandable" ACs have previously required UI-layer rework beyond a plain text input, in a sibling `codemie-ui` repository not visible to this filesystem research pass.
