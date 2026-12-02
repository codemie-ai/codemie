# Technical Research

**Task**: analytics llm-distribution workflow metrics (EPMCDME-10576)
**Generated**: 2026-11-30
**Research path**: filesystem

---

## 1. Original Context

Repository: codemie (branch EPMCDME-10576_llm-distribution-undercount, from origin/main).

Summary: LLM Distribution chart on Analytic page shows inaccurate usage for Claude Sonnet 4.5 used by "TA Desk Code Review" workflow.
Description: The LLM Model Distribution statistics on the Analytic page incorrectly display Claude Sonnet 4.5 as one of the least used LLMs. In reality it is heavily used as it powers the high-traffic "TA Desk Code Review" workflow, which runs more frequently than most other workflows.
Preconditions: at least one completed run of "TA Desk Code Review" workflow; Claude Sonnet 4.5 configured as LLM for this workflow; Analytics page and LLM Distribution chart accessible.
Steps: trigger/wait for multiple TA Desk Code Review workflow sessions to complete; open Analytics page; go to LLM Distribution chart; observe Sonnet 4.5 among least used despite heavy usage.
Expected: Claude Sonnet 4.5 accurately represented, reflecting high usage from the workflow.
Affected areas: Analytics page LLM Model Distribution chart; data aggregation and reporting pipeline for workflow/model usage.
Acceptance Criteria: (1) usage stats for Sonnet 4.5 reflect actual workflow counts and sessions; (2) no significant discrepancy between real usage (workflow executions) and distribution on the Analytics page; (3) root cause of underreporting identified, documented, fixed; (4) unit/integration tests verify popular workflows' LLM usage is always reflected accurately in analytics reports.
Ticket screenshot: Workflows Performance table shows TA Desk Code Review 538 runs; LLM Model Distribution legend visible shows only gpt-4.1 with 8 requests.

Extra asks: (a) trace endpoint end to end and how workflows record LLM usage; (b) migrations; (c) local reproduction; (d) git history.

---

## 2. Codebase Findings

### Existing Implementations

Purpose: show per-model LLM usage on the Analytics page.
- Endpoint `GET /llms-usage`: `src/codemie/rest_api/routers/analytics/activity.py:76-99` -> `AnalyticsService.get_llms_usage` (`service/analytics/analytics_service.py`) -> `LLMHandler.get_llms_usage` (`service/analytics/handlers/llm_handler.py:102`).
- Data source: Elasticsearch metrics index (`codemie_metrics_logs*`, via `MetricsElasticRepository`, `AnalyticsQueryPipeline.execute_tabular_query` in `query_pipeline.py:237`). Not Postgres, not the spend ledger.
- Query: terms agg on `attributes.llm_model.keyword`, order `_count desc`, row value = `doc_count` (`llm_handler.py:145-176`). So "requests" = number of ES metric documents carrying that model.
- Metric filter (the rule that decides which docs count), `llm_handler.py:123-128`, only four metric names: `conversation_assistant_usage`, `codemie_cli_tool_usage_total`, `cli_agent_usage_total`, `llm_proxy_requests_total`. **`workflow_execution_total` (`MetricName.WORKFLOW_EXECUTION_TOTAL`, `metric_names.py:36`) is not in the list.**
- Error filter `build_error_filtering_query` (`handlers/query_filters.py:22`): drops docs with `had_errors=true` (non-proxy) and proxy docs with `response_status>=400`. Workflow docs have neither attribute, so they would pass it.
- Name merge: `MODEL_NAME_MAPPING` + `_combine_model_names` (`llm_handler.py:32-92`). Only two canonical groups: `claude-4-5-sonnet` <- {`claude-4-5-sonnet`, `claude-sonnet-4-5-20250929`}; `claude-4-5-haiku-20251001` <- bedrock/converse variants. Merge is per page only (docstring, line 56), after fetch-and-slice pagination.
- Frontend: `codemie-ui/src/types/analytics.ts:201` (`LLMS_USAGE = 'llms-usage'`), `codemie-ui/src/store/analytics.ts:268`.

Purpose: record LLM usage of workflow runs.
- `WorkflowExecutionService._flush_llm_usage_metric` (`service/workflow_execution/workflow_execution_service.py:639`; called at lines 117, 180, 415) -> `WorkflowMonitoringService.send_workflow_execution_metric` (`service/monitoring/workflow_monitoring_service.py:34`).
- `_send_per_run_metrics` (`workflow_monitoring_service.py:123-167`): one metric doc per `summary.llm_runs` entry (per LLM call, not per workflow run), metric name `workflow_execution_total` (`WORKFLOW_EXECUTION_BASE_METRIC = "workflow_execution"` + `_total`, line 31), attributes include `LLM_MODEL = llm_run.llm_model` (`metrics_constants.py:141` = `"llm_model"`), tokens, money, execution_id, workflow_name/id, status.
- Fallback `_send_aggregated_metric` (line 170): one doc per execution with **no** `llm_model` attribute; used when the in-memory summary has no `llm_runs`.
- `llm_runs` filled by `request_summary_manager.update_llm_run` (`service/request_summary_manager.py:129`), called from `agents/callbacks/tokens_callback.py:249,438,520` and search/rerank (`kb.py:371`, `code.py:151`). `LLMRun.llm_model` is a plain string (`request_summary_manager.py:40`), whatever the callback saw: alias, deployment name or provider id are not normalized.
- Consumers of `workflow_execution_total`: `handlers/workflow_handler.py:127,218,450` (Workflows Performance table, executions), plus `aggregation_builder.py`, `project_handler.py`, `user_handler.py`, `summary_handler.py`, `attributes_handler.py` (22 hits in 7 files under `service/analytics`).
- Sibling mechanisms for model usage: `routing_handler.get_routed_model_distribution` / `get_requested_model_distribution` (`handlers/routing_handler.py:572,596`; `routers/analytics/routing.py:191,217`), metric `routing_call_usage`; spend ledger `service/spend/default_ledger.py` (LiteLLM spend logs, Postgres).

Other touched code: none beyond the above.

### Decisions Already in the Code
- LLM usage chart is built from an explicit allow-list of metric names (`llm_handler.py:123`); no recorded reason found. Workflow docs are the only per-LLM-call model docs not in it (chat = `conversation_assistant_usage`, CLI = tool/agent usage + proxy).
- Count unit differs by source: chat/CLI docs are per request; workflow docs are per LLM call (`_send_per_run_metrics`). Alternative: count distinct `execution_id` or `request_id`. None recorded.
- Name canonicalization is a hand-maintained static dict, per page (`llm_handler.py:32`). A task `docs/superpowers/tasks/2026-10-12-normalize-model-name-regional-prefixes/technical-analysis.md` exists in-repo for a related name-normalization effort (not read in depth).
- Convention: handlers use `AnalyticsQueryPipeline` + `AnalyticsQueryFilters`; metric names come from `MetricName` enum.

### Task Statements Checked Against the Code
- "Sonnet 4.5 shows as least used despite heavy workflow usage": consistent with the code: workflow docs excluded by the metric filter (`llm_handler.py:123-128`). Not confirmed against live data (no ES data here).
- "Legend shows only gpt-4.1 with 8 requests, workflows 538 runs": consistent with the same exclusion (the 8 would come from chat/CLI/proxy docs); screenshot not available, unverified.
- "Aggregation pipeline for workflow/model usage underreports": holds for the missing metric; whether `llm_model` is populated on real workflow docs (vs. aggregated fallback doc without it) is unverified, needs an ES sample.
- "Model name variants (claude-sonnet-4-5 vs aliases)": partially covered by `MODEL_NAME_MAPPING`; `claude-sonnet-4-5` (without `-20250929`) and bedrock ids (`converse/*.anthropic.claude-sonnet-4-5-*`) are not in the mapping: would show as separate rows.
- Keeps mechanism in place: nothing in the task text keeps another mechanism.

### Consumers of Changed Contracts
- `LLMHandler.get_llms_usage` / `_combine_model_names` / `MODEL_NAME_MAPPING`: called only by `AnalyticsService.get_llms_usage` (`analytics_service.py`) and the route `activity.py:82`; tests reference it in `tests/codemie/rest_api/routers/test_analytics.py` and `test_analytics_capability_guards.py` (4 hits, router-level mocks).
- `build_error_filtering_query` (`query_filters.py:22`): shared; grep not run for all callers (llm_handler uses it at line 159).
- `workflow_execution_total` docs: read by the 7 files above; adding it to the LLM chart changes nothing for them, but any change to the emitted doc shape would.
- UI consumes `rows[].model_name` and `total_requests` (`columns` at `llm_handler.py:178`).

### Architecture and Layers Affected
Router (`routers/analytics/activity.py`) -> `AnalyticsService` -> `LLMHandler` -> `AnalyticsQueryPipeline` -> `MetricsElasticRepository` (ES). Emission side: workflow executor -> `RequestSummaryManager` -> `WorkflowMonitoringService` -> metrics log/ES.

### Integration Points
ES metrics index; in-memory `request_summary_manager`; LiteLLM-reported model names via `tokens_callback`.

### Patterns and Conventions
Handler classes per domain in `service/analytics/handlers/`; `MetricName` enum; tabular response via pipeline; fetch-and-slice pagination (`fetch_size=(page+1)*per_page`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
No `.ai-run/guides/` checked beyond repo docs; `README.md:120-139` covers local run and alembic; `src/external/alembic/README.MD` covers migration workflow. `CLAUDE.md`/`AGENTS.md` exist at root.

### Architectural Decisions
None found for the LLM-usage metric allow-list. UI release notes mention earlier fixes of the same chart (`codemie-ui/src/configs/releaseNotes.json:6836` UNKNOWN model displayed, `:7425` embeddings not included).

### Derived Conventions
Past fixes to this chart added metric names or name mappings in `llm_handler.py` rather than changing the pipeline.

---

## 4. Testing Landscape

### Existing Coverage
- No `tests/codemie/service/analytics/handlers/test_llm_handler.py` source file exists (only stale `.pyc` files for one). `_combine_model_names` and `_build_llms_usage_aggregation` have no direct unit tests found.
- Router-level: `tests/codemie/rest_api/routers/test_analytics.py`, `test_analytics_capability_guards.py`.
- Sibling handler tests: `tests/codemie/service/analytics/handlers/test_workflow_handler.py`, `test_workflow_handler_executions.py`, `test_workflow_executions_live.py`.
- Emission side tests for `WorkflowMonitoringService` not searched.

### Testing Framework and Patterns
pytest (`pytest.ini`, `make test` = `poetry run pytest tests/`), pytest 8.x; handler tests mock the ES repository.

### Coverage Gaps
LLM handler (metric filter, name merge, workflow docs); no test asserting workflow per-run docs reach the LLM chart.

---

## 5. Configuration and Environment

### Environment Variables
`.env.example` keys (names only): ENV, MODELS_ENV, WORKFLOW_CONTRACT_LINKING_ENABLED, AZURE_OPENAI_API_KEY/URL, OPENAI_API_VERSION, GOOGLE_PROJECT_ID/REGION/VERTEXAI_REGION/CLAUDE_VERTEXAI_REGION, AZURE_SPEECH_REGION, GITLAB_IDENTIFIERS, CODEMIE_PREPUSH_ENABLED, LITELLM_PREMIUM_MODELS_ALIASES, ENABLE_USER_MANAGEMENT, IDP_PROVIDER, SUPERADMIN_EMAIL/PASSWORD, EMAIL_VERIFICATION_ENABLED, PASSWORD_MIN_LENGTH, RATE_LIMIT_LOGIN. A local `.env` exists but the secret-guard blocked reading it, so which keys it holds is unknown (not compared). Compose sets `ELASTIC_URL=http://elasticsearch:9200`, `PG_URL=postgresql://postgres:password@postgres:5432/postgres` for the app container.

### Configuration Files
`docker-compose.yml` services: mermaid-server, codemie (profiles app/full), k3s, postgres, elasticsearch, jaeger, kibana, litellm, headroom, pyroscope, prometheus, codemie-grafana. `litellm_config.yaml`, `config/`.

### Feature Flags and Deployment Concerns
Analytics capability guards (`test_analytics_capability_guards.py`; EPMCDME-14652 "backend ES capability hiding" plan under `docs/superpowers/tasks/`), so the endpoint can be hidden when ES is unavailable (not verified in detail).

### Migrations (ask b)
Alembic at `src/external/alembic` (`alembic.ini`, `versions/`). Run `cd src/external/alembic && poetry run alembic upgrade head` against Postgres (`docker compose up postgres elasticsearch`) per `README.md:128-131`; `make check-alembic` checks single head. The affected endpoint reads ES only; no Postgres schema is involved in the current path. Whether a fix needs a migration is design (see Risks).

### Local reproduction (ask c)
- Needed: `docker compose up postgres elasticsearch` (+ keycloak not in compose; auth via `ENABLE_USER_MANAGEMENT`/`IDP_PROVIDER` local user management with SUPERADMIN_EMAIL/PASSWORD, per `.env.example`), `poetry install`, alembic upgrade, run `make run` (uvicorn :8080). A real workflow run needs an LLM: Azure OpenAI/Vertex/Bedrock creds or the `litellm` compose service with provider keys; none verifiable here.
- Seed/test data: no analytics seed script found (`scripts/` has `cli_analytics_bench`, `usage_attribution_bench`, `memory_analysis`; CLI-oriented, Postgres). Cheapest repro is to index hand-made `workflow_execution_total` docs into ES with `attributes.llm_model` and call `/llms-usage` (Speculative).
- Tests: `make test`; no Linux/docker requirement found for unit tests (not run; Windows pre-commit `sonar-local` hook known to fail per CLAUDE.md).
- Missing/unknown: ES sample of real workflow docs; Sonnet creds; index name/mapping of `attributes.llm_model.keyword` in a local ES.

---

## 6. Risk Indicators

- Root-cause candidate (code-evidenced): `llm_handler.py:123-128` omits `workflow_execution_total`; chart cannot count workflow LLM calls at all.
- Speculative: adding the metric changes the count unit (per LLM call for workflows vs per request for chat), so a heavy workflow could swamp or inflate; unit choice is a spec decision.
- Speculative: aggregated fallback docs (`workflow_monitoring_service.py:170`) have no `llm_model`, so would form no bucket (or "missing"); depends on when `llm_runs` is empty.
- Name variants not covered by `MODEL_NAME_MAPPING` (`claude-sonnet-4-5`, bedrock converse sonnet ids) would split rows; mapping is per page only (`llm_handler.py:56`), so top-N paging can still mis-rank.
- Pagination: `terms` order by `_count` happens before merge; merged variants can reorder after slice.
- Workflow-doc shape is shared with 7 analytics files; any emission change has wide consumers.
- No existing unit tests for the handler; AC4 needs new tests (ES-mock style).
- Live data unverifiable locally; `.env` contents unknown; ES and creds needed for end-to-end.
- (d) Git history: `llm_handler.py` last touched by EPMCDME-14793 (client-source attribution, added then reverted then re-added), EPMCDME-11975 (CLI error filter, LiteLLM proxy metrics), EPMCDME-11262 (CLI insights); original commit afc61fa125. `workflow_monitoring_service.py`: EPMCDME-16484 (run attributes), EPMCDME-13429 (ledger/cost), EPMCDME-12616. No change found that removed workflow metrics from the LLM filter; git blame/pickaxe on `WORKFLOW_EXECUTION_TOTAL` in `llm_handler.py` returned nothing, so it was likely never included.

---

## 7. Summary for Complexity Assessment

The LLM Model Distribution chart is served by `GET /llms-usage` -> `LLMHandler`, which terms-aggregates `attributes.llm_model.keyword` in the ES metrics index over a four-metric allow-list. Workflow executions emit `workflow_execution_total` docs with `llm_model` per LLM call, but that metric is absent from the allow-list, which explains a 538-run workflow not showing up. Change surface appears small: one handler (plus possibly name mapping and count semantics), the layers are router/service/handler/ES only.

Novelty is low (existing handler pattern). Test posture is weak: no handler unit tests exist, router tests mock the service. Main uncertainties are count semantics (per call vs per execution), model-name variants, and whether real workflow docs carry `llm_model`; none can be settled without an ES sample. No Postgres schema or migration is involved in the read path.

---

## 8. External References

None named by the task.
