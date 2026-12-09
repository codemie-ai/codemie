# Budget Attribution

Which budget pays for an LLM request (EPMCDME-16625). One rule for web and CLI/IDE traffic.

## Rule

Pick a **target**, then walk **target → default project (D) → personal budget (P)** and charge the first step that is **funded**. Repeated steps (exact name; projects differing only in case are different budgets) are skipped; P is the last resort and is never checked.

The walk is decided once per request and walked **again** where the model is built, because the funded check probes one model's category and the model actually built (routed, premium, a sub-model) can be in another. Both re-walks take the same steps and reach D before P: web model construction walks `LiteLLMContext.budget_candidates`, and the CLI stream tries the decision's later project steps when the charged project has no runtime for the request.

| What started the request | Target |
|---|---|
| Marketplace (`is_global`) assistant or workflow | D |
| Project assistant / workflow / datasource, user is a member | The asset's project |
| Same, user is not a member (shared with them) | D |
| Asset in the user's own personal project | D |
| No asset: skill run, workflow execution, generation | D |
| CLI with no project / member project | D / that project |
| IDE or inline virtual assistant without a named project | D (billed as asset-less; its project, `user.current_project`, still selects credentials) |
| CLI naming a project the user cannot use | Rejected with 403 before attribution (`_authorize_project_header`, EPMCDME-16276). An admin or maintainer who may use the project but is not a member of it: D, with the header logged as ignored. The header project is also kept out of the credentials lookup, so the call never runs on that project's key |
| Workflow node or sub-assistant using a saved assistant | The rows above, applied to that assistant for the user who started the run |

- **Funded** = an active project budget plus an allocation for this user, in the category the request uses. Spend is never considered: an exhausted budget stays the charge and LiteLLM blocks (hard limit) or warns (soft limit). It is never rerouted.
- **Funding unknown** (the check failed, e.g. a database error) counts as unfunded at decision time: the walk moves on and the decision says so (`funding_unknown`, also in the fallback log line). The runtime then checks every project step again from the target, on web and CLI alike (`_runtime_candidates`, `_runtime_steps`), so a passing error does not move spend to P. A check that fails again at runtime fails the request. On the CLI a connection-pool checkout timeout raises `FundingCheckAborted` instead and the request fails at once with HTTP 503, since every later step would wait for the same pool; the user's budget ids are read once per request.
- **D** = the admin-assigned default, else the user's personal project, else the first of their projects by name (`resolve_default_project`). The UI's default (`/v1/user`), CLI analytics and the billing of a virtual assistant without a project use the same derivation through `User.effective_default_project()`.
- **Own key** (personal LiteLLM credentials) pays by itself; attribution does not apply.
- **Integration header** (`X-CodeMie-Integration`) runs the request on the requester's own USER LiteLLM integration, global or in the project the request names (no project named: any of their own), or the request fails; it never falls back to another key or budget (`_resolve_integration_credentials`). Missing, someone else's or project-level: 403, one answer for all and no admin or maintainer exception. Own integration of another project: 403 naming both projects. Own integration with a missing or unreadable key: 400. Integration lookup failing on the database: 503. CodeMie drops the client's `x-litellm-end-user-id` header on every request. On the own-key path it also strips the end-user fields from a JSON body (`strip_end_user_fields`) and rejects a form body with 400, so LiteLLM records no end user.

### Service accounts in budgeted projects

A personal-budget charge cannot be billed back to a project, so a service account in a budgeted project is never charged to P. The account is **blocked** when budget enforcement is on (`is_budget_enforcement_active()`), its stored `users.user_type` is exactly `'service_account'` (not `is_service_account()`, which also matches provisioning clients), and it is a member or project admin of at least one project with an active budget in any category, with or without an allocation. A blocked account's request is rejected exactly where P would be charged, whether or not a personal budget exists. Project charging, own-key and integration-header paths and project hard limits are unchanged.

Two enforcement points, both after the project steps and before the personal charge: web in `_configure_direct_runtime_overrides` (covers chat, embeddings and STT), CLI/IDE in `_resolve_budget_attribution_stream` (before the personal-fallback bookkeeping, so a rejected request records no fallback). The CLI skips the guard for model listing, health checks and token counting (`_charges_budget`): no budget is charged for them. The blocked check is cached per user id for 60 s (`BUDGET_RESOLUTION_CACHE_TTL`), shared by both points; a failed check is not cached. The 403 is raised as `ServiceAccountPersonalChargeRejected` and the 503 as `ServiceAccountBudgetCheckUnavailable`: a routed chat (`build_chat_model_for`) drops each candidate whose build raises either, makes the first remaining candidate the default (its payer restored), and sends a decision for a dropped model to that default. When every candidate is dropped it raises the first 503 if a check failed, else the first 403; any other build error still fails the build. Both share the base `ServiceAccountBudgetError`, which flows that wrap LLM failures in a generic 500 re-raise unchanged (assistant and prompt generation, skill instructions, workflow output change requests).

| Case | Code | Message / details |
|---|---|---|
| Project has no budget in the request's category | 403 | `Request blocked: project '<p>' has no <label> budget.` |
| Same, the target is the default project | 403 | `Request blocked: default project '<p>' has no <label> budget.` |
| The category has an active budget, no allocation | 403 | `Request blocked: no allocation in the <label> budget of project '<p>'.` (`default project '<p>'` for the default) |
| The request fell to the account's personal default project | 403 | `Request blocked: this service account can't use its personal budget.` / details `Its default project '<personal>' is personal. Set a default project with a budget.` |
| No project known | 403 | Same message / details `Set a default project with a budget.` |
| The categories lookup failed for a project | 403 | Same message, no details |
| The blocked check failed | 503 | `Request blocked: project budgets could not be verified. Try again later.` Applies to any user about to be charged to P, not only service accounts: the account type is read by the same query, so a failed check fails closed (log `budget_event=service_account_guard_lookup_failed`) |

`<p>` is the first project step (web `budget_candidates[0]`, CLI `decision.candidates[0]`). With no project step, the project the request fell to is the personal default project (web `current_project`, CLI `decision.targeted_project`). `<label>` is the category each runtime's own categorizer picks against the project's active budget categories: `platform-models`, `premium-models` or `CLI`. To unblock such an account, an admin sets it a default project whose budget covers it, or gives it an allocation in the target project's budget.

## Where it lives

| Concern | Code |
|---|---|
| Decision (pure, sync + async) | `service/budget/attribution_resolver.py`: `attribution_input_for_user`, `resolve_attribution`, `aresolve_attribution` |
| Funded check (one SQL, 60 s cache incl. "no budget") | `service/budget/budget_resolution_service.py`: `probe_project_budget_scopes(_sync)`; SQL `PROJECT_BUDGET_FUNDED_SQL` |
| Service-account guard (blocked check, 60 s cache; messages) | `service/budget/service_account_budget_guard.py`: `guard_personal_charge(_sync)`; reads through `ProjectBudgetAssignmentRepository.is_member_of_budgeted_project(_sync)` and `get_active_budget_categories(_sync)` |
| Web / in-app | `service/llm_service/utils.py:set_llm_context` → `LiteLLMContext` (with `budget_candidates`); model construction walks them again in `enterprise/litellm/llm_factory.py:_configure_direct_runtime_overrides` (`_runtime_candidates`) |
| CLI / IDE proxy | `enterprise/litellm/proxy_router.py:_apply_budget_attribution` (category-aware via `_project_funds_request`), then `_resolve_budget_attribution_stream` (`_runtime_steps`). `_authorize_project_header` writes the header project into the request only for members |
| Nested assets | `core/dependecies.py:scoped_llm_context`, used by sub-assistant prebuilds, workflow member builds and `BaseNode.__call__` |
| Trigger owners | `triggers/bindings/utils.py:resolve_trigger_user` and `LocalIdp` load the owner through one loader, `service/user/user_by_id_loader.py`. Scheduled jobs resolve the owner when they fire (`triggers/bindings/cron.py`), never from the user frozen into the job at scheduling time. An owner who cannot be loaded at all runs as `stand_in_user`: no memberships, so the personal budget pays under the id-named customer and is reported under that name; each run logs `budget_event=stand_in_owner` once (`is_trigger_owner_active` only checks) |
| Indexing | Attributed like any project asset, also when `LLM_PROXY_EMBEDDINGS_DISABLED` sends embeddings to native providers: its summary and document chat models still go through LiteLLM. With native embeddings the funded check reads the default chat model |

## Identity and analytics

- The personal LiteLLM customer id is the **username** on web and CLI: `budget_service` provisions personal budgets on `db_user.username`. Personal *project* names stay email-based; they are a different thing.
- Metrics: `project` is the project that was charged or, when P paid, the project a member named (`LiteLLMContext.reported_project` on web, `LLMProxyMonitoringService.reported_project` on the CLI). When P paid and none was named it is the email-named personal project on web and CLI alike (the username if the user has no email). The LiteLLM customer stays the username. On a fallback, `budget_fallback_from` holds the originally targeted project and `budget_fallback_kind` is `default_project` or `personal`. The targeted project is the asset's (or header's) project only for its members; otherwise it is D. So a non-member's run of another project's shared asset is reported under their own D, not under that project.
- Spend ledger: `attr_project` (from `codemie_project`) is the project that paid or, when P paid, the project a member named (`AttributionDecision.named_project`); a call that named none, or not as a member, carries none. `end_user` says who paid: a `codemie:project:` customer is a project budget. Budget figures and the Usage Attribution Overview CLI widget go by `end_user`; project filters and grouping go by `attr_project`. In analytics a caller also sees their own calls their personal budget paid for in any project: by `end_user` in the ledger, by `budget_fallback_kind = personal` in Elasticsearch. Own-key calls name their project but are no project's charge.
- `budget_funding_unknown=true` marks a fallback decided while a funded check failed; a request the target paid after all is not marked (`LiteLLMContext.budget_funding_unknown` on web, `request_info` on the CLI), so such rows can be filtered.
- An agent builds its model once and sets the context again before every call. A re-decision that cannot read funding keeps the payer model construction recorded (`budget_outcome_built`). A routed chat (`core/router_chat_model.py`) builds each candidate in its own copy of the context (`core/dependecies.py:build_with_payer`) and keeps the payer each build recorded; every call restores the selected candidate's payer (`restore_built_payer`), so metrics name the budget the model that ran charged, even when candidates fall in different budget categories. A payer is restored only for the same request (principal, routing project, walk steps).
- Deployment tags (`x-litellm-tags`) follow `LiteLLMContext.routing_project`, the project the request runs for, not the charged `current_project`: attribution moves the charge, never the request to another project's deployments. The `X-CodeMie-Project` header to providers names the charged project (`get_billing_project`).
- Usage attribution counts a record as paid personally only when its kind is not `default_project`; records written before the kind existed count as personal.

| Avoid | Prefer |
|---|---|
| Deciding a project or fallback at a call site | Pass the asset to `set_llm_context` (or `None` for asset-less flows) and let the resolver decide |
| Building a nested assistant without restoring the caller's context | Wrap it in `scoped_llm_context()`: model headers are fixed when the model is built |
| Reading `budget_fallback_from` alone as "paid personally" | Check `budget_fallback_kind` too (`usage_attribution.queries.has_fb`) |
| A fall-through that goes from a project straight to the personal budget | Walk the decision's project steps first (`budget_candidates`, `_runtime_steps`) |
| Comparing fallback kinds with string literals | `FallbackKind` from `service/budget/budget_enums.py` |
| Naming an outcome (fallback from/kind) at a call site | `charge_outcome(steps, paying_step)` from the resolver |
| Reading a ledger row's `attr_project` as "this project paid" | `_project_customer_paid` in `repository/spend_logs_repository.py` |
| Keying a personal LiteLLM customer on the email | Use the username, as provisioning does |
