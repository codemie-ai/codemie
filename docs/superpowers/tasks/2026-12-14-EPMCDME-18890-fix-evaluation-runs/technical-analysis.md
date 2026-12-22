# Technical Research

**Task**: langfuse propagate_attributes evaluation assistant workflow dataset experiment SDK v4 optional enterprise
**Generated**: 2026-12-10
**Research path**: filesystem
**Workspace root**: /Users/Oleh_Fylypiv/codemie-dev
**Repositories**: codemie (`codemie/`, main @ 3404508534), codemie-ui, codemie-sdk, codemie-code (all read-only)

---

## 1. Original Context

Jira EPMCDME-18890 (Bug, Major): Assistant and workflow evaluation fail for every dataset item: propagate_attributes called as a Langfuse client method (SDK v4). POST /v1/assistants/<id>/evaluate and POST /v1/workflows/<id>/evaluate return 200 and queue the experiment, but every dataset item fails in the background task with "'Langfuse' object has no attribute 'propagate_attributes'". Run items in Langfuse are created with this error as output, near-zero latency and $0 cost; the assistant/workflow is never executed. Root cause (per ticket, to be verified): src/codemie/service/assistant_evaluation_service.py:147 and src/codemie/service/workflow_evaluation_service.py:140 call langfuse.propagate_attributes(...) on the client returned by require_langfuse_client() (langfuse.get_client() via codemie-enterprise LangFuseService.get_client()). In Langfuse Python SDK v4, propagate_attributes is a module-level function, not a client method. Args (session_id, metadata) are already correct; only the call target is wrong. Not caught because unit tests (tests/codemie/service/test_assistant_evaluation_service.py, test_workflow_evaluation_service*.py) mock the client with MagicMock, and codemie-test-harness only checks the synchronous /evaluate response. Proposed fix: call module-level langfuse.propagate_attributes with same args, imported following the existing optional-enterprise pattern (lazy or via enterprise loader) so a deployment without codemie-enterprise still starts; update unit tests to patch the module-level function and use a spec'd client mock; verify an evaluation run produces run items with real outputs, non-zero latency/cost linked to the experiment; backport to the same release branches as EPMCDME-18280 if confirmed. Notes: related EPMCDME-18280 (start_span in LLM proxy monitoring service, same defect class; see docs/stories/2026-12-08-llm-proxy-langfuse-start-observation), EPMCDME-14346 / EPMCDME-18274 (Langfuse upgrade; docs/stories/2026-12-02-langfuse-upgrade). Also sweep for other v3-style client calls (rg "langfuse\.(start_|propagate)" in src/).

---

## 2. Codebase Findings

### Repository impact
- `codemie`: **affected**. The two call sites and their tests are here (below).
- `codemie-ui`: **not_affected**. No `/evaluate`, `propagate_attributes`, `run_experiment` or `experiment_name` in its source (grep of ts/tsx/js/vue/py/md, excluding node_modules/tests).
- `codemie-sdk`: **not_affected** (pass-through client only). It posts to the endpoints: `codemie-sdk/sdk/codemie-python/src/codemie_sdk/services/assistant.py:677`, `.../services/workflow.py:470`, `codemie-sdk/sdk/codemie-nodejs/src/services/assistant.ts:389`, `.../workflow.ts:160`; request models carry `experiment_name`. It returns the synchronous `EvaluationResponse` and has no Langfuse code. Request and response shape are not changed by the ticket.
- `codemie-code`: **not_affected**. No match (only a Langfuse-free hit unrelated to evaluation).
- `codemie-test-harness`: **not found** in the workspace (`find -maxdepth 2 -iname "*harness*"` returned nothing). The ticket's claim that it checks only the synchronous response is unverified.

### Existing Implementations
**Purpose A: attach a per-item session and metadata to the traces of each dataset item during an evaluation run.**
- `codemie/src/codemie/service/assistant_evaluation_service.py:146` — `with langfuse.propagate_attributes(session_id=conversation_id, metadata={"assistant_id": assistant.id}):` wraps `handler.process_request(...)` (:147), inside `run_dataset_item` (:138-151) in `_run_evaluation_task` (:105-161). `langfuse` is the object from `require_langfuse_client(raw_request)` (:130). Ticket cites :147; actual line is :146 (the ticket's number is off by one).
- `codemie/src/codemie/service/workflow_evaluation_service.py:140-142` — same pattern, `metadata={"workflow_id": workflow_config.id}`, wrapping workflow-execution creation, executor creation and `executor.stream()` inside `item_task` (:135-163) in `_run_evaluation_task` (:110-172).
- Both run `dataset.run_experiment(name=..., task=...)` on a dataset from the same client (`assistant :153`, `workflow :166`, workflow adds `max_concurrency`). An exception in the task is re-raised so the SDK marks the item failed (`assistant :149-151`, `workflow :160-163`); this is why the error appears as the item output while `/evaluate` returned 200.
- Both services validate the client and dataset synchronously first (`require_langfuse_client` at assistant `:68`, workflow `:76`; `get_dataset` in try/except returning 400), then queue `_run_evaluation_task` via `BackgroundTasks`. Routers: `rest_api/routers/assistant/execution.py:335-365`, `rest_api/routers/workflow.py:884-922`. These two services are the only consumers of `require_langfuse_client`.
- **A second mechanism for the same purpose already exists:** `get_langfuse_trace_context(trace_name, user_id, session_id, tags)` at `codemie/src/codemie/enterprise/langfuse/dependencies.py:216-262`. When Langfuse is enabled it returns `service.get_propagate_attributes_context(...)` from the closed `codemie_enterprise` `LangFuseService` (:257); otherwise `contextlib.nullcontext()`. Wrapped by `enterprise/observability/langfuse_provider.py` `get_trace_context` (:~201-218); used by `agents/utils.py:~453`. It takes no `metadata` argument. Gate: `is_langfuse_enabled()`. Distance from the purpose: delivers session id, not the `assistant_id` / `workflow_id` metadata.
- Also near the purpose: `LangfuseObservabilityProvider._set_trace_tags_metadata_via_otel` (`langfuse_provider.py:~323-360`) writes name/tags/metadata/user/session as OTel attributes "matching `propagate_attributes`". Not used by the evaluation services.

**Purpose B: obtain a Langfuse client / SDK symbols without breaking deployments lacking `codemie-enterprise`.**
- `enterprise/loader.py:29-65` — `try: from codemie_enterprise.langfuse import ...  except ImportError:` sets names to `None`, `HAS_LANGFUSE=False`. Exports `LangFuseService`, `observe` etc.; it does **not** export or import `langfuse` (the SDK) itself or `propagate_attributes`.
- `enterprise/langfuse/dependencies.py:265-306` `require_langfuse_client` (503 when no service/client), `:309-329` `get_langfuse_client_or_none`; service returned by `get_langfuse_service` (:156-185, `None` if `not HAS_LANGFUSE`).
- `langfuse` is **not a direct dependency**: `pyproject.toml:57` has only `codemie-enterprise = {version="2.3.50", optional=true}` (extra `enterprise`, :204); `poetry.lock` has `langfuse 4.15.2` as a transitive package. Release branches 2.49, 2.64, 2.67, 2.70 all lock 4.15.2.
- Direct SDK imports in `src/` are confined to: `workflow_evaluation_service.py:24-25` (`from langfuse.experiment import ExperimentItem`, under `TYPE_CHECKING` only) and `langfuse_provider.py:89` (lazy `from langfuse.langchain.CallbackHandler import ...`, inside a function). There is no top-level `import langfuse` anywhere in `src/`.

### Decisions Already in the Code
- Convention for optional SDK/enterprise symbols: lazy import inside the function (`# noqa: PLC0415`) or `TYPE_CHECKING` guard — `llm_proxy_monitoring_service.py:279`, `workflow_evaluation_service.py:24-25`, `langfuse_provider.py:89`. Reason recorded in `llm_proxy_monitoring_service.py:277-278` (circular import) and `tests/codemie/service/test_workflow_evaluation_service_import.py` (the module "must be importable without langfuse installed"; langfuse "is a transitive dep of codemie-enterprise").
- Convention for the loader: enterprise-only names live in `enterprise/loader.py` behind `HAS_LANGFUSE`; consumers import from `codemie.enterprise.langfuse` helpers (`__init__.py:20-48`).
- Failures in the evaluation task are re-raised, not swallowed (see above); the only visible effect of the defect is per-item error output.
- Eager validation before queuing: the defect cannot surface at request time because `propagate_attributes` is first reached inside the background task, after `get_dataset` succeeds.
- Client-method vs module-function: the repo uses client v4 methods through `getattr(client, ...)` guard (`agents/utils.py:73-80`) and unguarded (`langfuse_provider.py:~244,276,310`); no recorded reason for either.

### Task Statements Checked Against the Code
- "assistant_evaluation_service.py:147 … workflow_evaluation_service.py:140 call langfuse.propagate_attributes(...) on the client": **holds** for the call target; assistant line is :146, workflow :140.
- "client returned by require_langfuse_client() (langfuse.get_client() via LangFuseService.get_client())": **holds** in this repo up to `service.get_client()` (`dependencies.py:297`); what `get_client()` returns is **unverified** (closed package, not installed in any venv found: `~/Library/Caches/pypoetry/virtualenvs/codemie-JACvGNTK-py3.12/.13` contain litellm only; would be settled by reading installed `langfuse` 4.15.2 `Langfuse` class and `codemie_enterprise.langfuse.LangFuseService`).
- "In SDK v4 propagate_attributes is a module-level function, not a client method": **unverified** (SDK not available). Indirect support: `LangFuseService.get_propagate_attributes_context` (name, `dependencies.py:257`) and the 2026-12-08 story's finding record the same; no code here contradicts it.
- "Args (session_id, metadata) are already correct": **holds** at the call sites (`session_id` = the per-item UUID also sent as `conversation_id` / `session_id`; tests assert this at `test_assistant_evaluation_service.py:92-128`, `test_workflow_evaluation_service.py:~251-253`). Accepted argument names of the module function are unverified.
- "unit tests mock the client with MagicMock": **holds** — `mock_langfuse = MagicMock()` (`test_assistant_evaluation_service.py:45,111`; `test_workflow_evaluation_service.py:~224`), and assertions read `mock_langfuse.propagate_attributes.call_args` (`:126`, `:252`). A plain MagicMock yields any attribute, so the test cannot fail on a missing method. Keeps in place: these two assertions are coupled to the client-method call form.
- "test_workflow_evaluation_service*.py": **holds**: `test_workflow_evaluation_service.py` and `test_workflow_evaluation_service_import.py` exist.
- "codemie-test-harness only checks the synchronous /evaluate response": **unverified** (repo not in workspace).
- "same release branches as EPMCDME-18280": EPMCDME-18280 lists release/2.49, 2.64, 2.67, 2.70 (story 2026-12-08, D3). **Holds that the defect is on them**: `git show origin/release/{2.49,2.64,2.67,2.70}` shows `langfuse.propagate_attributes` at assistant `:146` and workflow `:140` on all four, each with langfuse 4.15.2 locked. Which branches are supported: none found in repo.
- "Sweep rg `langfuse\.(start_|propagate)` in src/": result below under Consumers.

### Consumers of Changed Contracts
Contract: the call form of `propagate_attributes` in the evaluation task, and (if changed) the import path of the SDK symbol.
- `assistant_evaluation_service.py:146`, `workflow_evaluation_service.py:140` — the two defective calls. No other `propagate_attributes` call on a client object exists in `src/`.
- Sweep for v3-style Langfuse client calls in `src/` (grep `\.(propagate_attributes|start_span|start_observation|start_generation|start_as_current*)` plus client `trace/generation/span/event/score` calls): the only other Langfuse hit is `service/monitoring/llm_proxy_monitoring_service.py:312` `langfuse.start_span(...)` followed by `span.update/.end` (:337-344), still unfixed on main (EPMCDME-18280, separate story). Other `start_as_current_span`/`start_span` hits (`core/otel_tracing.py:83,95,121,153`, `configs/otel_config.py:161`) are OpenTelemetry. Remaining client calls are `get_dataset` (assistant `:73,:133`, workflow `:81,:133`, `dependencies.py:284` docstring) and v4 methods in `langfuse_provider.py` / `agents/utils.py`. Existence of `get_dataset` and `Dataset.run_experiment` on the v4 client is unverified.
- Tests that depend on the client-method form: `test_assistant_evaluation_service.py:92-128` (`mock_langfuse.propagate_attributes.call_args`), `test_workflow_evaluation_service.py:~251-253`. The remaining tests in those files build `MagicMock()` clients (`_make_context`, `_run`) and need no change for the call-target move.
- Tests of the import contract: `test_workflow_evaluation_service_import.py` (module imports with `langfuse` popped from `sys.modules`).
- `get_langfuse_trace_context` consumers (not changed unless the spec picks it): `agents/utils.py:~453`, `langfuse_provider.py` `get_trace_context`; tests `tests/enterprise/langfuse/test_dependencies.py`, `tests/enterprise/observability/test_langfuse_provider.py`.
- Docs naming the evaluation flow: no guide in `codemie/.ai-run/guides/` mentions `propagate_attributes` or evaluation (only `integration/llm-providers.md` mentions Langfuse for STT).

### Architecture and Layers Affected
- Router (`rest_api/routers/assistant/execution.py`, `workflow.py`) — unchanged, only the 200 response.
- Service (`service/assistant_evaluation_service.py`, `service/workflow_evaluation_service.py`) — where the call sits.
- Enterprise integration layer (`enterprise/loader.py`, `enterprise/langfuse/dependencies.py`) — source of the client and the optional-dependency pattern.
- External: closed `codemie_enterprise.langfuse.LangFuseService`, `langfuse` SDK 4.15.2 (transitive).

### Integration Points
- `service` → `enterprise.langfuse.require_langfuse_client` → `get_langfuse_service` → global `LangFuseService` → `get_client()` → `langfuse` client; evaluation services → `dataset.run_experiment` (SDK) → task callback → `get_request_handler(...).process_request` / `WorkflowExecutor.create_executor().stream()`.
- Langfuse server receives run items linked to the experiment by the SDK; trace session/metadata come from `propagate_attributes` context.

### Patterns and Conventions
- Classmethod services, `BackgroundTasks` two-phase (validate, then queue); lazy optional imports; `ExtendedHTTPException(503)` when Langfuse missing.
- Copyright header (Apache, EPAM) on every file; Ruff gates (`.ai-run/guides/quality-gates.md`).

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `codemie/.ai-run/guides/` exists; none covers Langfuse evaluation. `integration/llm-providers.md` mentions Langfuse only for STT traces; `testing/testing-service-patterns.md` and `testing/testing-patterns.md` cover test conventions (not read in depth).
- `docs/stories/2026-12-08-llm-proxy-langfuse-start-observation/{story.md,technical-analysis.md}` (workspace root): same defect class; records that existing MagicMock tests cannot detect a missing client method, that `langfuse` is not installed in the sandbox, and that its AC5 requires a CI test against the real SDK that fails (not skips) when the SDK is missing.
- `docs/stories/2026-12-02-langfuse-upgrade/story.md`: Langfuse 4.x client already delivered via enterprise package; no criterion for evaluation runs.

### Architectural Decisions
- 2026-12-08 story D2/D3: use the platform trace-context mechanism over metadata keys; fix on main then backport to existing release branches containing the call (2.49, 2.64, 2.67, 2.70). No decision recorded for evaluation.

### Derived Conventions
- See "Decisions Already in the Code".

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/test_assistant_evaluation_service.py` — `_run_evaluation_task`: system_prompt forwarding, unique conversation_id, propagate_attributes session_id (class `TestRunEvaluationTask`). Does not cover `evaluate_assistant` (the 503/400 paths).
- `tests/codemie/service/test_workflow_evaluation_service.py` — `_run_evaluation_task` item_task: re-raise, per-item UUID session id, propagate_attributes session_id.
- `tests/codemie/service/test_workflow_evaluation_service_import.py` — import without langfuse.
- `tests/codemie/rest_api/routers/test_workflow.py` — router tests for the workflow evaluate endpoint (only referenced via grep).
- `tests/enterprise/conftest.py` fakes `LangFuseConfig`/`LangFuseService` when the enterprise package is absent (`mock_enterprise_installed` fixture, :30-55).

### Testing Framework and Patterns
- pytest (`pytest.ini`), `unittest.mock.MagicMock` / `patch` on module-level names such as `codemie.service.assistant_evaluation_service.require_langfuse_client`; fake `run_experiment` that calls the task synchronously per item.

### Coverage Gaps
- No test exercises the real `langfuse` SDK anywhere in the evaluation path; no spec'd/`autospec` client mock in these files. `langfuse` is not installed in the local poetry venvs found, so a real-SDK test depends on the enterprise extra being present where tests run (same as the 2026-12-08 story).
- No test of `evaluate_assistant` / `evaluate_workflow` phase 1 (found by grep of test file names; not exhaustively checked).

---

## 5. Configuration and Environment

### Environment Variables
- `LANGFUSE_TRACES` (`configs/config.py:741`, default False) — gates `is_langfuse_enabled()` and `get_langfuse_trace_context`; `require_langfuse_client` itself does not check it. `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` are named in the 503 message (`dependencies.py:302`). `LLM_PROXY_LANGFUSE_TRACES` (:838) is unrelated.

### Configuration Files
- `pyproject.toml:57,204` optional enterprise extra; `poetry.lock` langfuse 4.15.2 (optional). No Langfuse entry in deployment manifests was checked beyond this.

### Feature Flags and Deployment Concerns
- Release branches 2.49/2.64/2.67/2.70 contain the same code and lock (verified via `git show`); `origin/release/2.70` == main per the 2026-12-08 analysis.

---

## 6. Risk Indicators

- The Langfuse SDK and `codemie-enterprise` are not installed or readable here: v4 `propagate_attributes` location and signature, `get_client()` type, and `Dataset.run_experiment` behaviour are unverified.
- Existing mechanism for the same purpose kept in place by the ticket's approach: client-method call replaced by a module-level call while `get_langfuse_trace_context`/`get_propagate_attributes_context` (Purpose A) stays unused here; the latter has no `metadata` parameter (see Existing Implementations).
- Mock-based tests cannot detect a wrong call target (`MagicMock()` clients; assertions on `mock_langfuse.propagate_attributes`); two assertions are tied to the old form.
- `langfuse` is not a direct dependency and `test_workflow_evaluation_service_import.py` forbids a top-level import; a module-level import in the services would conflict with it.
- Same defect class remains at `llm_proxy_monitoring_service.py:312` (`start_span`), outside this ticket's stated scope.
- Backport touches four release branches with identical line numbers (:146 / :140) and identical lock version, but supported-branch policy is not recorded.
- Speculative: the failure is silent at the API (200), so only a real run against Langfuse shows the fix works; acceptance in the ticket (non-zero latency/cost run items) cannot be checked by unit tests.

---

## 7. Summary for Complexity Assessment

The defect sits in two near-identical call sites in the service layer (`assistant_evaluation_service.py:146`, `workflow_evaluation_service.py:140`) where `propagate_attributes` is invoked on the client object returned through the enterprise integration layer. Routers, the SDK repo clients and the UI are unaffected; the surface is two services and the two tests that assert on the old call form. The same lines exist unchanged on release/2.49, 2.64, 2.67 and 2.70.

Technical novelty is low in this repo, but the SDK v4 API and the closed `LangFuseService` could not be inspected (not installed, not in the workspace), so the module-level function location and signature are unverified. The repo has an optional-dependency convention (lazy imports, `TYPE_CHECKING`, an import-without-langfuse test) that constrains how the SDK symbol can be reached. A second, related mechanism (`get_langfuse_trace_context`) exists with a different argument set.

Test posture: both services have unit tests, all against `MagicMock` clients, none against the real SDK; the existing style cannot catch this class of break. The sibling defect (`start_span`, EPMCDME-18280) is unfixed on main and shares the testing gap.

---

## 8. External References

None named by the task as a readable source of truth. Referenced and resolved: `docs/stories/2026-12-08-llm-proxy-langfuse-start-observation` (story.md, technical-analysis.md) and `docs/stories/2026-12-02-langfuse-upgrade/story.md` under the workspace root (facts cited above). Unresolved / not readable: Jira EPMCDME-18890, -18280, -14346, -18274 (not fetched); `codemie-test-harness` (not in workspace); `codemie-enterprise` package source and the installed `langfuse` SDK (not installed in any local venv).
