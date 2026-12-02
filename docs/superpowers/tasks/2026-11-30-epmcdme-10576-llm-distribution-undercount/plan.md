# EPMCDME-10576 LLM Distribution undercount - Implementation Plan

**Goal:** `GET /llms-usage` counts workflow LLM calls (`workflow_execution_total`) and merges Sonnet 4.5 name variants.
**Scope:** handler-only (`src/codemie/service/analytics/handlers/llm_handler.py`). Emitter and the 7 other `workflow_execution_total` readers are NOT touched.
**Conventions:** Commit per task using the repository's existing convention (subject starts `EPMCDME-10576: `; `--no-verify` allowed because `sonar-local` fails on Windows, then run `ruff check` and `ruff format --check` yourself). Run tests with `poetry run pytest tests/codemie/service/analytics -q`.
**Decisions (fixed by the user):** count per LLM call (plain `_count`, one workflow doc = one call); failed executions included (no `execution_status` filter); client_source filter excludes workflow docs (they carry no `client_source`) - intended, documented in a test.
**Negative-constraints:** emitter untouched (Tasks 1-3 edit only `llm_handler.py`); no canonical rename (Task 2 only appends one variant, `claude-4-5-sonnet` stays canonical, matching `config/llms/llm-aws-config.yaml:16`); no execution_status filter (Task 1 adds no filter; Task 4 asserts failed docs are not excluded by the query); no distinct-execution counting (aggregation stays terms `_count`).
**Why only these aliases:** both writers store the config `base_name`, not a provider id. Chat: `conversation_monitoring_service.send_conversation_metric` sets `llm_model = routed_model or` the requested base_name. Workflows: `tokens_callback.py:435` `LLMRun(llm_model=self.llm_model)` is the configured base_name (the provider-served `billed_model` is used only for cost). For Sonnet 4.5 that is `claude-4-5-sonnet` in both `llm-aws-config.yaml` and `llm-dial-config.yaml`, already canonical. So existing mapping entries stay untouched and only `claude-sonnet-4-5` (plausible old base_name, harmless if unused) is added. No `us.anthropic...` / `converse/*` Sonnet entries (no path writes them) and no aliases for other models (each has a single base_name). Proxy/CLI-side raw provider ids are a separate follow-up.
**CHANGELOG:** `CHANGELOG.md` is a stale list of MDTUGPT-era entries under `[Unreleased]`, not maintained per ticket; no docs note is added.

Test file for Tasks 1-4: `tests/codemie/service/analytics/handlers/test_llm_handler.py` (sibling style: `test_tools_handler.py:19-49` fixtures `mock_user` / `mock_repository` / `handler`; Apache header as in siblings).

## Task 1: Add workflow metric to the allow-list

**Files:** modify `llm_handler.py:123-128`; create the test file.
**Test-first:** yes - `test_metric_filters_exact_set` fails today (4 metrics, no `workflow_execution_total`).

- [ ] Add `MetricName.WORKFLOW_EXECUTION_TOTAL.value` to `metric_filters`.
- [ ] Test: patch `handler._pipeline.execute_tabular_query` with `AsyncMock` returning `{"data": {"rows": []}}`, call `get_llms_usage()`, read `filters` kwarg; assert `set(filters.metric_filters) == {conversation_assistant_usage, codemie_cli_tool_usage_total, cli_agent_usage_total, llm_proxy_requests_total, workflow_execution_total}` and `len == 5` (no duplicates; removing any metric fails).

## Task 2: Sonnet 4.5 alias in `MODEL_NAME_MAPPING`

**Files:** modify `llm_handler.py:32-44`.
**Test-first:** yes - parametrized `test_alias_maps_to_canonical` fails for `claude-sonnet-4-5` (stays a separate row today).

- [ ] Append `claude-sonnet-4-5` to the `claude-4-5-sonnet` list only (keep the two existing entries and order, including the existing `claude-sonnet-4-5-20250929`). Add nothing else.
- [ ] Tests (call `_combine_model_names` directly):
  - parametrized alias -> canonical for `claude-sonnet-4-5` and the already-existing `claude-sonnet-4-5-20250929`, each alone becomes `claude-4-5-sonnet` with its count;
  - canonical alone is unchanged and not duplicated;
  - alias + canonical in one input -> one row, counts summed (e.g. 92 + 60 = 152);
  - both aliases together with canonical -> one row with the full sum;
  - `us.anthropic.claude-sonnet-4-5-20250929-v1:0` is NOT merged (stays its own row; documents the deliberate scope, see "Why only these aliases");
  - unknown model (`gpt-4.1`) untouched, including near-miss `claude-sonnet-4-5-20250929-v1` (no fuzzy matching);
  - Haiku mapping still merges (regression);
  - guard: every variant in `MODEL_NAME_MAPPING` belongs to exactly one canonical (no variant listed under two canonicals).

## Task 3: Parser and merge edge cases

**Files:** modify `llm_handler.py:171-176` (parser), possibly `_combine_model_names`.
**Test-first:** yes - `test_parse_skips_empty_key_bucket` fails today (parser emits a row for `key=""`/`None`).

- [ ] Parser: skip buckets whose `key` is `None` or empty string (defensive; aggregated fallback docs from `workflow_monitoring_service.py:170` have no `llm_model`, so ES normally returns no bucket for them). Keep row shape `{"model_name", "total_requests"}`.
- [ ] Tests (parser, `handler._parse_llms_usage_result`):
  - workflow-fallback case: result with no `aggregations` / no `paginated_results` / empty `buckets` -> `[]`, no exception;
  - bucket with `key=None` or `""` -> no row;
  - normal buckets -> rows keep `doc_count` as `total_requests`.
- [ ] Tests (`_combine_model_names`):
  - empty list -> `[]`;
  - sorted by `total_requests` descending after merge (alias merge lifts Sonnet above a larger single model);
  - ties are stable: equal counts keep input order (Python stable sort; assert order);
  - input list and its dicts are not mutated (deep-copy compare before/after);
  - zero-count rows preserved and summed.

## Task 4: Query structure and filter forwarding (regression guards)

**Files:** tests only, same file. **Test-first:** no - guards for behavior that already holds; single step, no production change.

- [ ] `_build_llms_usage_aggregation(query, fetch_size)`: assert terms agg field `attributes.llm_model.keyword`, `size == fetch_size`, order `{"_count": "desc"}`, `size: 0`, and that the wrapped query equals `build_error_filtering_query(query)`.
- [ ] Error-filter semantics asserted on the built structure (`query_filters.py:37-70`), reading the `should` clauses:
  - clause 1: non-proxy docs need `had_errors == False` OR `had_errors` absent -> workflow docs (no `had_errors`) and CLI `had_errors=false` pass; CLI `had_errors=true` is excluded (no clause matches it);
  - clause 2: proxy metric requires `attributes.response_status < 400`; proxy 4xx/5xx excluded;
  - no clause references `execution_status` (failed workflow docs are counted by design).
- [ ] Forwarding (patched pipeline): `users`, `projects`, `time_period`, `start_date`, `end_date`, `page`, `per_page`, `client_source` arrive unchanged in `AnalyticsQueryFilters`; defaults are `page=0`, `per_page=20`, `client_source=None`. Comment in test: workflow docs carry no `client_source`, so a `client_source` filter excludes them (intended).
- [ ] Response shape: `get_llms_usage` returns pipeline response with merged rows; `columns` ids are exactly `["model_name", "total_requests"]`; `rows` run through `_combine_model_names` (pipeline returns alias + canonical rows -> merged row in output).
- [ ] Pagination note (document in test docstring, no behavior change): merge is per page; an alias on another page is not merged (existing documented limit).

## Task 5: Lint and scoped run

**Test-first:** no - verification of Tasks 1-4, single step.

- [ ] `ruff check` and `ruff format --check` on `llm_handler.py` and the new test file; run `poetry run pytest tests/codemie/service/analytics tests/codemie/rest_api/routers/test_analytics.py -q`.

## Task 6: Local ES verification (required, nothing committed)

**Test-first:** no - verification against the running local app and ES; nothing committed. The app container mounts `codemie/src`, so it serves the checked-out branch.
**Limits:** the local app cannot run Claude (Bedrock needs AWS region/creds) and has no log shipper into ES, so real chat/workflow runs produce no ES docs. Seeding is the verification route.

- [ ] Seed: index `workflow_execution_total` docs into local ES index `codemie_metrics_logs` with `attributes.llm_model` = `claude-4-5-sonnet`, `claude-sonnet-4-5` and `gpt-4.1`, each with `execution_id`, `user_id`, `project`, and `attributes._seed_tag=seed_10576` (no `had_errors`, no `client_source`). 60 Sonnet docs are already seeded from earlier research; make seeding idempotent by running `POST codemie_metrics_logs/_delete_by_query` on `attributes._seed_tag.keyword=seed_10576` first.
- [ ] Baseline BEFORE the fix: on `origin/main` code (before editing, or `git stash`), log in with `POST /v1/local-auth/login` using the local superadmin from `.env` (never print credentials) and call `GET /v1/analytics/llms-usage` (router prefix `/v1/analytics`, route `/llms-usage`, `routers/analytics/activity.py:76`). Record the rows: seeded workflow models are absent and `claude-sonnet-4-5` is not merged.
- [ ] AFTER the fix (branch code, same seed, same call): assert `gpt-4.1` and the Sonnet workflow docs now appear, and `claude-sonnet-4-5` + `claude-4-5-sonnet` merge into one row `claude-4-5-sonnet` whose count is the sum of both.
- [ ] Cleanup: `POST codemie_metrics_logs/_delete_by_query` with `{"query": {"term": {"attributes._seed_tag.keyword": "seed_10576"}}}`; delete the temp assistant `seed10576-assistant` (id `41e59a22-8db7-4ace-ba40-c4b97dede18c`); re-run the call and confirm counts return to baseline.
