---
schema_version: 1
id: 2026-12-08-llm-proxy-langfuse-start-observation
mode: single
repository: codemie
---
# LLM proxy (CLI) traces exported to Langfuse again — Story

**Date**: 2026-12-08
**Status**: Approved
**Architecture review**: intent, 2026-12-08, d51e05908f58
**Ticket**: EPMCDME-18280

---

## Context

- Requests that go through the platform's LLM proxy (the CLI and the `/v1/chat/completions`, `/v1/messages` and `/v1/responses` endpoints) are meant to produce one Langfuse trace each, with the user, session and tags. Today none arrives: every proxied call logs "Error sending LangFuse trace: 'Langfuse' object has no attribute 'start_span'" and nothing reaches Langfuse. The ticket reports this on a customer production deployment running 2.68.0.
- The cause is a single method in the proxy monitoring service (`_track_observability_trace` in `llm_proxy_monitoring_service.py`). It opens the trace with the Langfuse SDK v3 call `start_span`, which the v4 client no longer has. Two nested catch-alls turn the error into a log warning, so callers never see it. It has a single caller (`track_proxy_metrics`), which runs as a background task from the LiteLLM proxy router.
- The same trace builder passes user, session and tags only as metadata keys (`langfuse_session_id`, `langfuse_user_id`, `langfuse_tags`). The ticket states that in SDK v4 these do not create a Langfuse session. The rest of the platform already attaches user, session, tags and trace name through a trace-context helper (`get_langfuse_trace_context`), which is empty when Langfuse is off.
- Per the code check of 2026-12-08, no other Langfuse v3-only call exists in the `codemie` repository (the other `start_span` hits are OpenTelemetry). `codemie-ui` and `codemie-sdk` do not use the Langfuse client and are not affected.
- The method has no test. The existing proxy monitoring tests use mock clients, which never fail on a missing method, so this break could not be caught. `langfuse` is not a direct dependency: it comes with the optional enterprise package, so a test against the real SDK needs that package present where tests run.
- Proxy tracing is opt-in: `LLM_PROXY_LANGFUSE_TRACES` defaults to off and, per the ticket, is not set in the helm charts. Requests without a session id are skipped today. The ticket says the defect is present on releases 2.31.0 to 2.72.0 and main; origin has release branches 2.49, 2.64, 2.67 and 2.70 (2.70 equals main), and the call was confirmed on 2.64 and 2.70.

---

## Complexity

**Size**: S (13/36) · **Recommended flow**: sdlc-light

One change-owning repository (`codemie`), one method and one new test. The only dimension above small is technical risk: the Langfuse v4 SDK and the closed enterprise package could not be checked here, and the backports to up to four release branches apply the same small patch at different call-site lines.

---

## Story

**As a** CodeMie platform operator who relies on Langfuse to watch CLI and proxy LLM usage, **I want** every proxied LLM request that carries a session id to be exported to Langfuse as a trace with its user, session and tags **so that** CLI usage can be analysed and grouped in Langfuse, and a Langfuse SDK change that breaks the export is caught by the test suite before release.

---

## Background

Operators who turn on proxy tracing see no CLI or proxy traces in Langfuse and no sign of the cause apart from a warning in the API log. The problem hits every deployment that runs a platform release with Langfuse SDK v4 (2.31.0 onward) and has proxy tracing enabled, including the customer production deployment named in the ticket. The Langfuse upgrade work (EPMCDME-14346) has no criterion for proxy traces, which is how this went unnoticed.

---

## Acceptance Criteria

- [ ] AC1: Given proxy tracing and Langfuse are enabled and a CLI request with a session id goes through the platform proxy, when the request finishes, then a trace for it appears in Langfuse carrying the request's user, session and tags.
- [ ] AC2: Given the same setup and a request on each of the three proxy endpoints (`/v1/chat/completions`, `/v1/messages`, `/v1/responses`), when the request finishes, then each produces its own trace and the API log contains no "Error sending LangFuse trace" line for it.
- [ ] AC3: Given traces from the same session, when they are viewed in Langfuse, then they are grouped under that session and filterable by user and by tag.
- [ ] AC4: Given the trace for a request, when it is viewed in Langfuse, then it still shows what it showed before the break: the trace name for the endpoint, the request as input, the status and duration as output, the model, endpoint, client type, status, duration and request id, and a failed or error response is marked as an error with its status message.
- [ ] AC5: Given a unit test of the trace export that runs in CI against the real Langfuse SDK, when the SDK client no longer offers a method the export calls, or the exported span does not carry the trace name, user, session and tags, then the test fails. It does not pass on a mock that accepts any call, and it fails instead of being skipped when the SDK is missing.
- [ ] AC6: Given proxy tracing is disabled, or Langfuse is not configured, or proxy tracing is on while Langfuse tracing (`LANGFUSE_TRACES`) is off, when a proxied request finishes, then no trace is created and no error or warning about Langfuse is logged.
- [ ] AC7: Given a request that carries no session id, when it finishes, then it is handled as before this change (no trace is sent) and nothing is logged as an error.
- [ ] AC8: Given Langfuse is unreachable or rejects the trace, when a proxied request finishes, then the user's response is unaffected and the failure is logged as a warning.

---

## Out of Scope

- NG1: Changing which requests are traced, the fields a trace records (the response body is not added to the trace), or the `LLM_PROXY_LANGFUSE_TRACES` default and its helm configuration.
- NG2: Tracing requests that have no session id.
- NG3: Moving the agent and workflow trace path (it uses the same metadata keys through the LangChain callback) to the new approach.
- NG4: Adding a proxy-trace criterion to the Langfuse upgrade story (EPMCDME-14346) or its release checklist.
- NG5: Detecting a future SDK break at run time (for example by logging it above warning level). Failures stay warnings (AC8); the guard is the CI test in AC5.
- NG6: Defining which release branches are supported. The backport (D3) covers only branches that exist and contain the defect.
- NG7: Changes in `codemie-ui`, `codemie-sdk` and `codemie-helm-charts`.

---

## Decisions

- D1: Should requests without a session id start being traced? → No, they stay skipped (NG2) — proposed by PO: the ticket's acceptance names a request with a session, and the current skip is deliberate behaviour not named as part of the defect (technical-analysis.md, Decisions Already in the Code).
- D2: Should user, session and tags be set through the platform's existing trace-context mechanism instead of metadata keys? → Yes, as the ticket proposes; the trace name, user, session and tags are set on the trace so Langfuse groups it (AC1, AC3) — proposed by PO: the ticket's proposed fix, matching how agent traces already work (technical-analysis.md, Purpose B).
- D3: Where is it delivered? → Fix on main, then backport to each existing release branch that contains the defective call (the ticket lists 2.31.0 to 2.72.0; origin has release/2.49, 2.64, 2.67 and 2.70) — proposed by PO: the ticket asks for a backport to the supported release branches and the repository has no policy naming them.
- D4: Is the existing metadata (model, endpoint, status, duration, request id, client type, user agent) kept? → Yes, unchanged (AC4, NG1); the old `langfuse_session_id`, `langfuse_user_id` and `langfuse_tags` keys are dropped from the trace because they no longer do anything, and the method's description is updated to say how the trace is built — proposed by PO: the ticket asks to keep the span update and end as they are; architecture review.
- D5: Does the story promise that a future SDK break is detected at run time? → No. It promises a CI test that fails on such a break (AC5); run-time detection is out of scope (NG5) — proposed by PO: architecture review (AR-2); the nested catch-alls are kept by AC8.
- D6: Which release carries the fix to the customer on 2.68.0, given origin has no `release/2.68`? → The fix lands on main and on the existing release branches that contain the call (D3); choosing the customer's release is a delivery decision for the release owner — proposed by PO: only the release owner can name it, and it does not change the code change.

---

## Open Questions

- None

---

## Constraints

- Single change-owning repository: `codemie`. No catalogue (`AGENTS.md` / `CLAUDE.md`) exists at the workspace root, so no landing order or owner approvals were found.
- Facts the ticket states about the Langfuse v4 SDK (no `start_span`, only `start_observation`, where trace attributes are set, session grouping) and about the closed enterprise package could not be verified in this workspace (the SDK is not installed and the package is closed source). The implementation must check them against the installed SDK; AC5 enforces this.
- The ticket cites `llm_proxy_monitoring_service.py:309` and `:352-354`; in the current main they are at `:312` and `:355-357`, and on release/2.64 the call is at `:308`.
- Per-branch pins of `langfuse` differ from the ticket's account (release/2.49 pins 4.15.2, the ticket says 4.7.0 before 2.51.0); each backport is checked against its own branch.
