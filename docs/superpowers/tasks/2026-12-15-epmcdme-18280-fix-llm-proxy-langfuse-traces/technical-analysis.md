# Technical Research

**Task**: langfuse llm-proxy observability tracing start_span start_observation propagate_attributes llm_proxy_monitoring_service
**Generated**: 2026-12-08
**Research path**: filesystem
**Workspace root**: /Users/Oleh_Fylypiv/codemie-dev
**Repositories**: codemie (`codemie/`, HEAD 3404508534 on main), codemie-ui (`codemie-ui/`), codemie-sdk (`codemie-sdk/`)

---

## 1. Original Context

LLM proxy (CLI) traces never exported to Langfuse: _track_observability_trace calls langfuse.start_span(), removed in Langfuse SDK v4. Symptom: CLI and other LLM proxy calls (/v1/chat/completions, /v1/messages, /v1/responses) never appear in Langfuse even with LANGFUSE_TRACES=true, LLM_PROXY_LANGFUSE_TRACES=true, LLM_PROXY_ENABLED=true; API logs show on every call: "Error sending LangFuse trace: 'Langfuse' object has no attribute 'start_span'". Affected: platform 2.31.0 to 2.72.0 and main (langfuse pinned 4.7.0 from 2.31.0, 4.15.2 from 2.51.0; codemie-enterprise 2.3.49 on 2.68.0 and 2.72.0); 2.10.0-2.30.1 pin langfuse 3.12.0 where start_span exists. Root cause: src/codemie/service/monitoring/llm_proxy_monitoring_service.py:309 calls langfuse.start_span(...) (SDK v3 API); SDK v4 public client has only start_observation. AttributeError caught at lines 352-354 and logged as warning, so no span created/exported. get_langfuse_client_or_none() returns plain langfuse.get_client() (codemie-enterprise LangFuseService.get_client()). LLM_PROXY_LANGFUSE_TRACES defaults to False (config.py:845), not set in codemie-helm-charts. Proposed fix: in _track_observability_trace replace start_span with start_observation(as_type="span", ...) created inside propagate_attributes(trace_name=..., user_id=..., session_id=..., tags=...) so the trace is exported and grouped by session, user and tags (metadata keys like langfuse_session_id do not create a Langfuse session in SDK v4). Keep span.update(...) and span.end(). Backport to supported release branches (defect present from 2.31.0). Acceptance: (1) A CLI request through the platform proxy produces a trace in Langfuse with the expected user, session and tags. (2) The log no longer contains "Error sending LangFuse trace" for proxy requests. (3) A unit test covers _track_observability_trace against the installed SDK (fails if the client method does not exist). Related: EPMCDME-14346 (Langfuse upgrade, criterion for LLM proxy traces is missing), EPMCDME-18253. Also see existing story docs/stories/2026-12-02-langfuse-upgrade.

---

## 2. Codebase Findings

### Repository impact
- `codemie`: **affected**. Defect and all Langfuse call sites live here.
- `codemie-ui`: **not_affected**. Only `codemie-ui/src/configs/releaseNotes.json` mentions Langfuse (release-note text); no code or config.
- `codemie-sdk`: **not_affected**. Hits are docstrings/params in `codemie-sdk/sdk/codemie-python/src/codemie_sdk/{services/workflow.py:438-441, services/workflow_execution.py, models/workflow_execution_payload.py}` (session_id/tags forwarded as workflow params); no Langfuse client use.
- Stated locations outside the workspace (codemie-helm-charts, enterprise package source): unverified, not readable here.

### Existing Implementations
Purpose A: a proxied LLM request (CLI, /v1/chat/completions, /v1/messages, /v1/responses) yields a Langfuse trace with user, session, tags.
- `codemie:src/codemie/service/monitoring/llm_proxy_monitoring_service.py:237-357` `_track_observability_trace`: gated by `config.LLM_PROXY_LANGFUSE_TRACES` (:274); client from `get_langfuse_client_or_none()` (:282, lazy import to avoid a circular import); **skips silently if `request_info[SESSION_ID]` is empty** (:287-290); builds tags `llm_model:/endpoint:/client_type:/status:` (:300-305); trace name `llm_proxy` + endpoint with `/v1/` -> `_` and `/` -> `_` (:308); calls `langfuse.start_span(name, input=request_body, metadata={langfuse_session_id, langfuse_user_id, langfuse_tags, run_name, llm_model, endpoint, response_status, duration_ms, request_id, client_type, user_agent, start_time, end_time, user_id, session_id})` (:312-334); then `span.update(output, level, status_message)` (:337-341) and `span.end()` (:344); any exception -> `logger.warning("Error sending LangFuse trace: ...")` (:355-357). Docstring (:257-260) claims "exact same structure as agents" via metadata keys and session grouping via session_id.
- Called from `track_proxy_metrics` (:56-133, :113), which wraps everything in a catch-all warning. Callers: `codemie:src/codemie/enterprise/litellm/proxy_router.py:2090` and `:2111` (background tasks, see comment :1556).
- Client source: `codemie:src/codemie/enterprise/langfuse/dependencies.py:309-329` `get_langfuse_client_or_none()` -> `get_global_langfuse_service().get_client()`; it does NOT check `is_langfuse_enabled()` / `LANGFUSE_TRACES` (only whether the service object exists). `LangFuseService` itself is in closed-source `codemie-enterprise` (not in the repo).

Purpose B: session/user/tags/name attached to a Langfuse trace in the v4 SDK (the way the rest of the platform already does it).
- `codemie:src/codemie/enterprise/langfuse/dependencies.py:216-262` `get_langfuse_trace_context(trace_name, user_id, session_id, tags)`: returns `service.get_propagate_attributes_context(...)` when `is_langfuse_enabled()`, else `contextlib.nullcontext()`. Exported in `enterprise/langfuse/__init__.py:25,46`. Wrapped by `LangfuseObservabilityProvider.get_trace_context` (`enterprise/observability/langfuse_provider.py:~205-220`); used by `agents/utils.py:453`.
- `codemie:src/codemie/service/workflow_evaluation_service.py:140` and `assistant_evaluation_service.py:146` call `langfuse.propagate_attributes(session_id=..., metadata=...)` as a method on the client object (not verified against SDK v4: SDK not installed here).
- `codemie:src/codemie/enterprise/observability/langfuse_provider.py:244,276,~310` use v4-only client methods `update_current_span`, `update_current_generation`, `set_current_trace_io`; user/session/tags written as raw OTel attributes by `_set_trace_tags_metadata_via_otel` (:~325-360).
- `codemie:src/codemie/agents/utils.py:77-92` uses `getattr(client, "update_current_generation"/"set_current_trace_io"/"update_current_trace")` with a v3 fallback (the only version-tolerant call site).
- Agent/workflow path uses the callback handler + metadata keys `langfuse_session_id|user_id|tags` (`enterprise/langfuse/workflows.py:176-237`); that is the metadata convention the proxy docstring mirrors.

Other touched code: none beyond the above. Phoenix has no proxy-trace path (docstring :253).

### Decisions Already in the Code
- Proxy tracing is opt-in: `LLM_PROXY_LANGFUSE_TRACES: bool = False` (`config.py:838`; ticket cites :845); docstring of `track_proxy_metrics` (:75) says it also needs `LANGFUSE_TRACES`, but `_track_observability_trace` does not read `LANGFUSE_TRACES` itself (enablement is only implicit in whether the global service exists). Reason: none found.
- No `flush()` per request; relies on SDK batching (:346-347). Reason recorded inline (performance).
- Failures never propagate: two nested catch-alls (:355, :132) -> warning only. This is why the defect was silent.
- Convention for v4 attributes: `propagate_attributes` context (via `get_langfuse_trace_context`) rather than metadata keys; metadata keys remain only for the LangChain callback path.
- Session-less requests are not traced (:287). Alternative (fallback id) not taken; reason none found.
- Version-tolerant `getattr` probing exists only in `agents/utils.py:77-92`; everything else assumes v4.

### Task Statements Checked Against the Code
- "start_span called at llm_proxy_monitoring_service.py:309; caught at 352-354": **contradicted on line numbers** (call at :312, handler at :355-357, comment :311); behaviour as described holds.
- "get_langfuse_client_or_none returns plain get_client()": holds (`dependencies.py:326-329`: `service.get_client()`); what `get_client()` returns is unverified (closed package).
- "SDK v4 public client has only start_observation / start_span removed": unverified (langfuse not installed in this sandbox; no site-packages). Indirect support: repo already calls v4-only methods (`set_current_trace_io`, `update_current_span`, `langfuse_provider.py`). `poetry.lock` pins `langfuse` 4.15.2 (optional, transitive via `codemie-enterprise` 2.3.50, `pyproject.toml:57`). Settle by: reading installed SDK `Langfuse` class.
- "langfuse 4.7.0 from 2.31.0, 4.15.2 from 2.51.0; enterprise 2.3.49 on 2.68.0/2.72.0": unverified for old tags; confirmed 4.15.2 in `poetry.lock` of origin/release/2.49, 2.64, 2.67, 2.70 and main (2.49 is older than the 2.51.0 claim - differs).
- "LLM_PROXY_LANGFUSE_TRACES default False": holds (`config.py:838`). "not set in codemie-helm-charts": unverified (repo not in workspace; `deploy-templates` has no Langfuse hits).
- "Keep span.update(...) and span.end()": keeps existing mechanism in place: `span.update`/`span.end` at :337-344, consumed only by this method.
- "Backport to supported release branches": origin has `release/2.49, 2.64, 2.67, 2.70` (2.70 head == main head 3404508534); `release/2.70` and `release/2.64` verified to contain the `start_span` call (lines 312 and 308). 2.49 / 2.67 call site not verified. Which branches are "supported": none found in repo (git-workflow guide has no backport/release policy).
- "metadata keys like langfuse_session_id do not create a Langfuse session in SDK v4": unverified (same SDK gap). The same metadata keys are the only mechanism on the `workflows.py:232-236` fallback.

### Consumers of Changed Contracts
Contract: `LLMProxyMonitoringService._track_observability_trace` signature and trace shape (name, metadata, tags).
- Only caller: `track_proxy_metrics` (:113). No test references `_track_observability_trace` or `LLM_PROXY_LANGFUSE_TRACES` (searched `src/` and `tests/`).
- Trace shape consumers inside the repo: none found (no code reads these traces back; Langfuse evaluation services use their own datasets). Dashboards/saved views outside the repo: unverified.
- `get_langfuse_client_or_none` consumers: `agents/utils.py:73`, `enterprise/observability/langfuse_provider.py:47-49`, and the proxy service. All other `start_span` hits in `src/` are OpenTelemetry (`core/otel_tracing.py`, `configs/otel_config.py:161`), not Langfuse. No other call sites of `start_generation`, `start_as_current_*`, `trace()`, `generation()` found for Langfuse.

### Architecture and Layers Affected
Service layer (`service/monitoring`), consuming the enterprise integration layer (`enterprise/langfuse` helpers) and called from the LiteLLM proxy router (`enterprise/litellm/proxy_router.py`) as background tasks.

### Integration Points
- `service/monitoring/llm_proxy_monitoring_service.py` -> `enterprise.langfuse` (lazy import; cycle: monitoring -> enterprise -> `litellm.proxy_router` -> monitoring) -> closed `codemie_enterprise.LangFuseService` -> `langfuse` SDK.
- `User.username` used as trace user; `request_info` keys from `codemie.core.constants` (SESSION_ID, LLM_MODEL, CLIENT_TYPE, REQUEST_ID, USER_AGENT).

### Patterns and Conventions
- Classmethods on `BaseMonitoringService` subclasses; never raise from tracking; lazy import of enterprise helpers with `# noqa: PLC0415`.
- Trace attributes via `get_langfuse_trace_context` / `provider.get_trace_context` (null-safe when disabled).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`codemie/.ai-run/guides/` exists; none covers Langfuse tracing for the proxy (only `integration/llm-providers.md:61-65` mentions STT traces through `ObservabilityProvider`). `AGENTS.md`: unit tests only on request; MRs touching dependencies/security ask for `/sanity`.

### Architectural Decisions
Story `docs/stories/2026-12-02-langfuse-upgrade/story.md` (EPMCDME-14346): states the proxy monitoring service as a Langfuse touchpoint; AC10 covers agent/workflow traces only (no proxy-trace criterion); NG3 excludes changes to what a trace records; D5 "platform tracing changes only where the new release requires". No ADR for Langfuse client API.

### Derived Conventions
See Patterns above. CHANGELOG.md has no Langfuse entries.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/monitoring/test_llm_proxy_monitoring_service.py`: covers CLI usage metrics (`LLM_PROXY_USAGE`); no Langfuse/trace assertions (searched `langfuse|trace`).
- Langfuse tests: `tests/enterprise/langfuse/test_dependencies.py`, `tests/enterprise/observability/test_langfuse_provider.py`, `test_update_current_generation.py`, `tests/codemie/agents/test_agents_utils.py`, evaluation service tests.

### Testing Framework and Patterns
pytest (`pytest.ini`), `MagicMock`/`patch`, class-level fixtures (`mock_user`, `*_request_info`). `tests/enterprise/conftest.py` fakes `LangFuseConfig/LangFuseService` when the enterprise package is absent. A plain `MagicMock` client never raises on a missing attribute, so existing mock patterns would not have caught this defect.

### Coverage Gaps
`_track_observability_trace` has no test at all. `langfuse` is not a direct dependency (`pyproject.toml` has no entry; `poetry.lock` marks it `optional = true`, transitive via `codemie-enterprise`), and it is not installed in this sandbox, so "against the installed SDK" depends on the enterprise extra being present where tests run.

---

## 5. Configuration and Environment

### Environment Variables
`LANGFUSE_TRACES` (`config.py:741`), `LLM_PROXY_LANGFUSE_TRACES` (:838), `LLM_PROXY_ENABLED` (:825), `OBSERVABILITY_PROVIDER` (:750, default "none"; LANGFUSE_TRACES=True auto-selects Langfuse), `LANGFUSE_BLOCKED_INSTRUMENTATION_SCOPES` (:742). Langfuse keys (`LANGFUSE_PUBLIC_KEY/SECRET_KEY`) are read by the closed package; names only, no values read.

### Configuration Files
`config.py` only; no Langfuse entries in `deploy-templates`, `config/`, `docker-compose.yml` of this repo (the Langfuse server image is in the workspace-root `docker-compose.yaml` per the langfuse-upgrade story).

### Feature Flags and Deployment Concerns
Both `LANGFUSE_TRACES` and `LLM_PROXY_LANGFUSE_TRACES` default False; helm values live outside the workspace (unverified).

---

## 6. Risk Indicators

- Silent failure class: two catch-alls turn any SDK API drift into a warning; existing tests use MagicMock and cannot detect it (`test_llm_proxy_monitoring_service.py`).
- The SDK and `LangFuseService` are not in this workspace/sandbox; v4 method names, `propagate_attributes` location (module function vs client method; repo uses both `service.get_propagate_attributes_context` and `langfuse.propagate_attributes`) and `get_client()` return type are unverified.
- `get_langfuse_client_or_none` ignores `is_langfuse_enabled()`; docstring says both flags are needed, code checks only `LLM_PROXY_LANGFUSE_TRACES`. Same-purpose helper `get_langfuse_trace_context` already exists and is null-safe (Existing Implementations, Purpose B).
- Proxy path keeps the metadata-key convention (`langfuse_*`) that the ticket says does not group by session in v4; the same keys remain on the callback/agent path (`workflows.py:232-236`), so an unrelated change there is out of this ticket.
- Session-less requests are skipped (:287); acceptance 1 holds only for requests carrying a session id.
- Speculative: the unit test for acceptance 3 needs the real SDK (optional extra) or a spec'd double; if CI lacks the extra, a test skipped on import could pass vacuously.
- Speculative: backports touch up to four release branches (2.49, 2.64, 2.67, 2.70) whose enterprise/langfuse pins may differ (ticket cites 4.7.0 vs 4.15.2); the call-site text differs by line number (312 vs 308), so patches are not identical.
- Story 2026-12-02-langfuse-upgrade has no proxy-trace acceptance criterion (ticket EPMCDME-14346 gap); not changed by this ticket.

---

## 7. Summary for Complexity Assessment

The defect is isolated to one method (`_track_observability_trace`, `llm_proxy_monitoring_service.py:237-357`) on the service layer, with one caller (`track_proxy_metrics`) and two background-task call sites in `proxy_router.py`. No other Langfuse v3-only calls exist in `codemie` (all other `start_span` hits are OpenTelemetry). The repo already has v4 conventions for attaching user/session/tags/name (`get_langfuse_trace_context`, `propagate_attributes`), so the surface is one file plus one new test file section. codemie-ui and codemie-sdk are not affected.

Technical novelty is low in this repo but the SDK v4 API and the closed `LangFuseService` are unverifiable here (langfuse not installed, enterprise package closed), which is the main uncertainty. Test coverage for the method is zero, and the existing mock style cannot detect a missing client method; the optional-extra status of `langfuse` complicates a test "against the installed SDK".

Main risk factors: silent catch-alls, unverified SDK facts, and backports to up to four release branches (`release/2.49|2.64|2.67|2.70`, no documented backport policy; 2.70 head equals main head).

---

## 8. External References

None named by the task as a readable source of truth. Referenced but not readable/located: Jira EPMCDME-18280/14346/18253 (not fetched); `codemie-helm-charts` and `codemie-enterprise` source (not in workspace: unresolved); `docs/stories/2026-12-02-langfuse-upgrade` resolved and read (facts cited in Section 3). Workspace has no root AGENTS.md/CLAUDE.md; `codemie/AGENTS.md` read.
