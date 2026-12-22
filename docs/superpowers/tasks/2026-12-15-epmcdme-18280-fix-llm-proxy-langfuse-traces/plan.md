# LLM proxy Langfuse trace export (EPMCDME-18280) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Proxied LLM requests with a session id are exported to Langfuse again, with trace name, user, session and tags.

**Architecture:** In `_track_observability_trace`, replace the v3-only `langfuse.start_span` with `langfuse.start_observation(as_type="span", ...)` created inside the repo's `get_langfuse_trace_context(...)` (wraps `propagate_attributes`). Tests run the real langfuse 4.15.2 client against an in-memory OTel exporter.

**Tech Stack:** Python 3.12, langfuse 4.15.2 (installed), pytest, opentelemetry-sdk `InMemorySpanExporter`.

**Spec:** `docs/superpowers/tasks/2026-12-15-epmcdme-18280-fix-llm-proxy-langfuse-traces/story.md` (analysis: `technical-analysis.md` in the same dir)

## Acceptance criteria

- AC1/AC3: a proxied request with a session id yields a span carrying trace name, user, session and tags (grouped by session, filterable by user and tag).
- AC2: each of `/v1/chat/completions`, `/v1/messages`, `/v1/responses` yields its own trace; no "Error sending LangFuse trace" warning.
- AC4: the trace keeps name, input = request body, output = status and duration, model/endpoint/client type/status/duration/request id metadata; status >= 400 is level ERROR with the status message.
- AC5 (accepted deviation, see Deviations / MR notes): the unit test uses the real SDK and fails if a called client method is missing or trace name/user/session/tags are absent. Original wording "fails, not skips, if the SDK is missing" is NOT met: without langfuse the new tests are skipped.
- AC6: no trace and no Langfuse warning when `LLM_PROXY_LANGFUSE_TRACES` is off, Langfuse is not configured, or `LANGFUSE_TRACES` is off.
- AC7: no session id means no trace, no error.
- AC8: if Langfuse raises, the call returns normally and a warning is logged.

## Global Constraints

- Fix on main only; no release-branch backport tasks (listed in the MR as a D3 deviation). No push or MR.
- Commit per task using the repository's existing convention: `EPMCDME-18280: Capital sentence`.
- Test command: `<venv-python> -m pytest <paths>` (the project's Python 3.12 virtualenv interpreter; Poetry envs are broken in this worktree). `codemie-enterprise` is not installed; never rebuild or remove its Docker image.
- Do not add fields to the trace (no response body), do not change tracing selection, `LLM_PROXY_LANGFUSE_TRACES` default or helm values.
- `tests/codemie/service/monitoring/test_llm_proxy_monitoring_service.py` stays UNCHANGED.
- Guides read: testing-patterns (tests beside area under `tests/codemie/service/monitoring/`, narrowest run, seam tests per branch), error-handling/logging-patterns (failures are warnings, never raised), service-layer-patterns, external-services (lazy enterprise import with `# noqa: PLC0415` kept). Existing code already follows them; the only deviation is the v3 call.

## Review Focus

- Session id present but `LANGFUSE_TRACES` off: no trace, no warning (Task 3).
- Error response (status >= 400) with and without `error_message`: level ERROR, status message set (Task 3).
- Langfuse client raising mid-export: response unaffected, one warning (Task 3).
- Endpoint with `/v1/` prefix vs nested path: trace name stays `llm_proxy_chat_completions` style (Task 3).
- Client lacking `start_observation` (API drift): test fails, not passes on a permissive mock (Task 1).
- Real-client fixture isolation: unique public key, SDK exporter stubbed, `reset()` in teardown (Task 1).

---

### Task 1: Reproduce the failure against the real SDK (before any production change)

**Files:**
- Create: `tests/codemie/service/monitoring/test_llm_proxy_langfuse_trace.py`
- Create (local only, NOT committed): `docs/superpowers/tasks/2026-12-15-epmcdme-18280-fix-llm-proxy-langfuse-traces/reproduction.local.txt` (pasted pytest output). Git-ignored by design (`docs/superpowers/tasks/**` and `*.local.*` in `.gitignore`) and holds local Windows paths, so it never goes into any `git add`/commit. The committed reproduction artifact is the failing test itself; the MR description may quote the key lines of the local output.

**Interfaces:**
- Produces: fixture `real_langfuse` yielding `(client, exporter)`, and helper `call_track(**overrides)` that invokes `LLMProxyMonitoringService._track_observability_trace` with a `User`, `request_info` (SESSION_ID, LLM_MODEL, CLIENT_TYPE, REQUEST_ID, USER_AGENT) and body; reused by Task 3.

Test-first: yes — `test_exports_span_with_trace_attributes` fails on current code (AttributeError on `start_span` swallowed, exporter is empty).

- [ ] **Step 1: Verify the SDK facts and record them in the test module docstring.** Confirmed already on 4.15.2: `Langfuse.start_observation(*, trace_context, name, as_type="span", input, output, metadata, version, level, status_message)` at `langfuse/_client/client.py:659`; no `start_span` on the client; `propagate_attributes(*, user_id, session_id, metadata, version, tags, trace_name, ...)` is a module function in `langfuse/_client/propagation.py:114`; trace attribute keys in `langfuse/_client/attributes.py:29-32` (`langfuse.trace.name`, `user.id`, `session.id`, `langfuse.trace.tags`). Re-check `get_client()` returns `Langfuse` (`get_client.py:64`) and that `Langfuse(public_key=..., secret_key=..., tracer_provider=provider)` accepts a `TracerProvider` (`client.py:335`).
- [ ] **Step 2: Write the fixture and test.** The first line of the module is `langfuse = pytest.importorskip("langfuse")` (before other langfuse imports). Rationale: langfuse ships only with `codemie-enterprise`, CI may not have it, changing CI is out of scope; tests run where langfuse is installed (local venv) and are skipped otherwise. Fixture `real_langfuse` (SDK facts verified in `langfuse/_client/resource_manager.py` and `span_processor.py`, 4.15.2):
  - Singleton cache: `LangfuseResourceManager._instances` is keyed by `public_key` (`resource_manager.py:83`, lookup `:137-138`); a reused key returns the first client and silently ignores the new `TracerProvider`. So use a unique key per test, e.g. `public_key=f"pk-test-{uuid.uuid4().hex}"`.
  - Own processor: even with `tracer_provider=`, the SDK adds its own `LangfuseSpanProcessor` (a `BatchSpanProcessor`) to the provider (`resource_manager.py:251-265`). When `span_exporter` is None it builds an `OTLPSpanExporter` to `{base_url}/api/public/otel/v1/traces` (`span_processor.py:102-130`); `Langfuse(span_exporter=...)` is a supported parameter (`client.py:337`, passed on at `resource_manager.py:261`), and when given, no OTLP exporter is constructed (`span_processor.py:102`). So pass a recording stub `span_exporter` (a `SpanExporter` subclass counting `export` calls and returning `SUCCESS`); no network export is then possible. Also pass `base_url="http://127.0.0.1:1"` (connection refused immediately; the base URL is still used by the SDK's API/media clients, `resource_manager.py:349-370`) and a large `flush_interval` (e.g. 3600) so the batch timer never fires; default `flush_at` is 512, so nothing is exported mid-test.
  - Provider: `TracerProvider` with `SimpleSpanProcessor(InMemorySpanExporter())`, passed as `tracer_provider=`; the test reads spans from that in-memory exporter.
  - Teardown (finalizer, even on failure): `LangfuseResourceManager.reset()` (`resource_manager.py:486-491`, shuts down every instance and clears `_instances`), imported from `langfuse._client.resource_manager`.
  - Isolation check: in the fixture finalizer, before calling `reset()`, assert the stub exporter's `export` call count is 0 (the SDK's own exporter did not fire during the test), and assert the SDK processor is the only one using the stub (nothing exported to a real host). `reset()` then runs, which may flush to the stub only.
  - With `monkeypatch`: set `config.LLM_PROXY_LANGFUSE_TRACES=True`; patch `codemie.enterprise.langfuse.get_langfuse_client_or_none` to return the client; patch `codemie.enterprise.langfuse.is_langfuse_enabled` to `True`; patch `codemie.enterprise.langfuse.get_langfuse_trace_context` to `lambda **kw: langfuse.propagate_attributes(**kw)` (the real service is closed source, this stands in for `LangFuseService.get_propagate_attributes_context`). Test asserts exactly one finished span named `llm_proxy_chat_completions` whose attributes contain the user, session and tags keys above.
- [ ] **Step 3: Add `test_client_double_matches_sdk_api`.** Use `create_autospec(langfuse.Langfuse, instance=True)` as the client and assert `start_observation` is called and no attribute error is logged. Autospec fails on any method the SDK lacks.
- [ ] **Step 4: Run both tests; expect FAIL** (no spans exported; `AttributeError ... start_span` / "Error sending LangFuse trace" warning). Save the full output to `reproduction.local.txt` (local only, git-ignored). No production file changes in this task; do not commit yet (committed with Task 2 so history stays green).

### Task 2: Replace `start_span` with `start_observation` inside the trace context

**Files:**
- Modify: `src/codemie/service/monitoring/llm_proxy_monitoring_service.py:237-357`
- Test: `tests/codemie/service/monitoring/test_llm_proxy_langfuse_trace.py`

**Interfaces:**
- Consumes: `get_langfuse_trace_context(trace_name, user_id, session_id, tags)`, `is_langfuse_enabled()` and `get_langfuse_client_or_none()` from `codemie.enterprise.langfuse` (lazy import).
- Produces: unchanged `_track_observability_trace` signature.

Test-first: yes — the Task 1 tests are the failing tests; they must pass after this task.

- [ ] **Step 1: Implement.** At `:282-290` keep the config gate, client lookup and session-less skip; add an `is_langfuse_enabled()` early return (AC6, the helper checks `LANGFUSE_TRACES`) before client lookup so no warning is logged when tracing is off. At `:310-344` open `with get_langfuse_trace_context(trace_name=trace_name, user_id=user.username, session_id=session_id, tags=langfuse_tags):` and inside it call `langfuse.start_observation(name=trace_name, as_type="span", input=request_body, metadata=...)`, then the existing `span.update(...)` and `span.end()` unchanged. Drop only the `langfuse_session_id`, `langfuse_user_id`, `langfuse_tags` metadata keys (D4); keep every other metadata key. Keep the outer `except Exception` warning and no `flush()`. Update the docstring (`:257-260`) to say user, session, tags and name are set through the trace context, not metadata keys.
- [ ] **Step 2: Run** `tests/codemie/service/monitoring/test_llm_proxy_langfuse_trace.py` — expect PASS. Then run `tests/codemie/service/monitoring/test_llm_proxy_monitoring_service.py` (unchanged) — expect PASS.
- [ ] **Step 3: Commit** the test file and the source file together. Do NOT add `reproduction.local.txt` (git-ignored, local only).

### Task 3: Cover the remaining acceptance branches

**Files:**
- Test: `tests/codemie/service/monitoring/test_llm_proxy_langfuse_trace.py`

**Interfaces:**
- Consumes: `real_langfuse`, `call_track` from Task 1.

Test-first: yes — each test pins a branch; a test that passes immediately is verified by temporarily breaking the guard it covers (seam-test rule in testing-patterns) and restoring it.

- [ ] **Step 1: Write tests** (one each, real exporter, assertions on exported span or on `caplog`):
  - `test_each_endpoint_gets_own_trace` parametrized over the three endpoints; span names `llm_proxy_chat_completions`, `llm_proxy_messages`, `llm_proxy_responses`; no warning records.
  - `test_span_content_matches_previous_shape`: input equals request body; output `{"status", "duration_ms"}`; metadata has model, endpoint, client_type, response_status, duration_ms, request_id; no `langfuse_session_id` key.
  - `test_error_status_marks_span_error`: status 500 with `error_message` gives level `ERROR` and that status message; status 200 gives `DEFAULT` and `"success"`.
  - `test_no_trace_when_disabled` parametrized: `LLM_PROXY_LANGFUSE_TRACES=False`; `get_langfuse_client_or_none` returning `None`; `is_langfuse_enabled` returning `False`; each asserts empty exporter and no WARNING/ERROR records.
  - `test_no_trace_without_session_id`: empty exporter, no WARNING/ERROR records.
  - `test_langfuse_failure_is_warning_only`: client `start_observation` side-effect raises; call returns `None`; exactly one WARNING containing "Error sending LangFuse trace".
- [ ] **Step 2: Run** the whole test file; expect PASS.
- [ ] **Step 3: Commit** (`EPMCDME-18280: ...`).

---

Negative-constraints check: no backport tasks (honors fix-on-main); sessionless stays skipped (Task 2 keeps guard, Task 3 test); no response body or new fields (Task 2); `LLM_PROXY_LANGFUSE_TRACES` default and helm untouched; no run-time SDK-break detection added (failures stay warnings); no push/MR; no enterprise image changes; no CI change; raw reproduction output (local paths) never committed (Task 1, Task 2 Step 3); `test_llm_proxy_monitoring_service.py` untouched.

Open items (not tasks): the `get_langfuse_trace_context` stand-in in tests does not exercise the closed `LangFuseService.get_propagate_attributes_context`; `get_langfuse_client_or_none` ignores `is_langfuse_enabled()`, so Task 2 adds the check locally.

## Deviations / MR notes

- **AC5 (accepted deviation):** AC5 asks that the test "fails, not skips, if the SDK is missing". With `pytest.importorskip("langfuse")` the new tests are skipped when langfuse is not installed, so they guard against SDK changes only where langfuse is installed (local venv). Reason: langfuse comes only with `codemie-enterprise`, CI may not have it, and changing CI is out of scope. Suggest a separate task to install langfuse in the CI test environment so the guard runs there.
- **D3:** fix on main only; no release-branch backport (listed in the MR).
- The committed reproduction artifact is the failing test itself; the MR description may quote key lines of the local `reproduction.local.txt`, which is not committed.
