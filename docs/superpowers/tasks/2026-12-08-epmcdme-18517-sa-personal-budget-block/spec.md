# EPMCDME-18517 — No personal-budget charge for service accounts in budgeted projects

## Intent

Chargeback can bill a project only for spend that lands on a project budget. Personal-budget spend can never be charged back. A service account that belongs to a project with a budget must therefore always be charged to a project budget. Any LLM request that would fall through to its personal budget is rejected.

## Rule

A user is **blocked** when all of these hold at request time:
- budget enforcement is active (`is_budget_enforcement_active()`, `service/budget/feature_gate.py:38`);
- a user id is known;
- the stored `users.user_type` is exactly `'service_account'`. `is_service_account()` is not used, because it also matches provisioning clients (`rest_api/security/user_type_validator.py:55`);
- the user is a member or project admin (`user_projects`) of at least one project that has an active project budget (`budgets.is_active = TRUE`, `project_budget_assignments.deleted_at IS NULL`) in any category, whether or not the user has an allocation in it.

A blocked user's request is rejected exactly where the personal budget would be charged. It does not matter whether a personal budget exists. Project charging, own-key and integration-header paths, and project hard limits are untouched.

## Where

- **Web**: `_configure_direct_runtime_overrides` (`enterprise/litellm/llm_factory.py:770-889`), after the project loop (:816-866) and before `_try_apply_premium_budget` (:870). This one point covers chat, embeddings and STT.
- **CLI/IDE proxy**: `_resolve_budget_attribution_stream` (`enterprise/litellm/proxy_router.py:1134-1233`), after the step loop (:1186-1217) and before the personal-fallback bookkeeping (:1219) and `_create_global_budget_body_stream`.
- **Guard**: new `src/codemie/service/budget/service_account_budget_guard.py`. It has sync (web) and async (CLI) "is blocked" checks that share one `TTLCache` keyed by user id (`BUDGET_RESOLUTION_CACHE_TTL` / `BUDGET_RESOLUTION_CACHE_MAX_SIZE`, 60 s), a cache-clear function, and the message builders. It imports nothing from `codemie.enterprise` or litellm.
- **SQL**: two constants next to `PROJECT_BUDGET_FUNDED_SQL` (`repository/project_budget_repository.py:34`). The "blocked" EXISTS query and the "active categories of a project" query are the ones in the task description (validated on local Postgres).

## Errors

All are `ExtendedHTTPException` with a message only (no `details`, no `help`; `_budget_check_unavailable` is not reused).

| Case | Code | Message |
|---|---|---|
| project has no budget in the request's category | 403 | `Request blocked: project '<p>' has no <label> budget.` |
| same, target is the default project | 403 | `Request blocked: default project '<p>' has no <label> budget.` |
| category has an active budget, no allocation | 403 | `Request blocked: no allocation in the <label> budget of project '<p>'.` (`default project '<p>'` when the target is the default) |
| no project known, or the categories lookup failed | 403 | `Request blocked: no project budget covers this request.` |
| the blocked lookup failed | 503 | `Request blocked: project budgets could not be verified. Try again later.` |

Labels: `platform` -> `platform-models`, `premium_models` -> `premium-models`, `cli` -> `CLI`.

- **`<p>`** is the first attribution step. Web: `LiteLLMContext.budget_candidates[0]`, else `current_project`. CLI: `decision.candidates[0]`. A personal project, or no project at all, gives the "no project known" message. The wording is "default project" when `named_project` is None.
- **`<label>`** is the category the runtime would assign against that project's active budget categories, using the user budget ids the runtime reads. Web: `_resolve_direct_budget_category` (llm_factory.py:930) with `project_scopes` set to those categories. CLI: `_resolve_tracking_identity` (proxy_router.py:944) with `BudgetAvailability(project_scopes=those categories)`. The "no allocation" wording applies when the project has an active budget in that category.
- The categories lookup runs only on the rejection path and is not cached.

## Acceptance criteria

1. AC1: a blocked service account whose request falls through to personal on web gets the matching 403, and neither `_try_apply_premium_budget` nor `_apply_platform_budget` runs.
2. AC2: the same holds on the CLI proxy, and `_create_global_budget_body_stream` (and so `check_user_budget`) does not run.
3. AC3: a blocked account whose project budget pays is not rejected on either path. This includes a premium model in a project that has only a platform budget.
4. AC4: a service account with no budgeted project, a regular user, a provisioning client, or a user without a row (stand-in trigger owner) is charged to personal as today.
5. AC5: with enforcement off, or without a user id (web), the guard does not query and nothing is blocked.
6. AC6: a failed blocked lookup returns the 503 and never charges personal. The failure is not cached.
7. AC7: the message variants are exact: project, default project, no allocation (both wordings), no project known, and categories lookup failure falling back to the generic 403.
8. AC8: the sync and async checks share one cache. A second check within the TTL does not query.
9. AC9: the own-key and integration-header paths are unchanged (they return before either charge point).
10. AC10: `.ai-run/guides/integration/budget-attribution.md` states the service-account rule, its two enforcement points and the error table.

## Non-goals

- NG1: no change to personal-budget provisioning at account creation (`schedule_default_budget_provisioning`), or to on-demand creation for unblocked accounts.
- NG2: no change to personal projects (they stay off for service accounts).
- NG3: no change to the attribution decision, `set_llm_context`, or `_runtime_steps`.
- NG4: no trying other budgeted projects when the target and default project are unfunded.
- NG5: no change for regular or external users, or for provisioning clients.
- NG6: no change to project hard limits (LiteLLM blocks as today), and no change to own-key or integration-header paths.
- NG7: no schema migration, no UI change, no change in codemie-chargeback.
- NG8: no special rendering of the new errors in chat, workflows, indexing or STT beyond what `ExtendedHTTPException` already gets.

## Approaches

- **Chosen: reject at the two personal charge points.** The lookup runs only on the personal fall-through.
- **Rejected: reject in the attribution decision.** `set_llm_context` swallows every exception and falls back to personal (`service/llm_service/utils.py`), so the rejection would become a personal charge.
- **Rejected: stop personal-budget provisioning.** It does not stop on-demand creation, and the user excluded it.

## Decisions

- Enforce at the personal charge points over the attribution decision, because the decision's exceptions are swallowed — user
- Exact stored `user_type = 'service_account'` over `is_service_account()` — user
- Blocked by membership in any project with an active budget in any category, over requiring an allocation — user
- Reject over charging personal, even when no personal budget exists — user
- Never try other budgeted projects beyond target and default — user
- The guard checks `is_budget_enforcement_active()` itself, over relying on the charge points — user
- Look up by user id joining `users`, over passing a `User` to the web charge point — user
- One 60 s `TTLCache` shared by the sync and async checks, over no cache — user
- SQL constants in `project_budget_repository.py`, over inline SQL in the guard — user
- Message-only errors, over reusing `_budget_check_unavailable` — user
- Label category from each runtime's own categorizer, over a shared mapping — user
- A failed categories lookup falls back to the generic 403, over a 503 — user
- No change to provisioning, personal projects or the attribution decision — user
- CLI message project from `decision.candidates[0]`, over `_runtime_steps(decision)[0]`, because `_runtime_steps` is empty when attribution already chose personal (proxy_router.py:936-938). The literal choice would turn most CLI rejections into the generic message and give the wrong wording when the decision charged the default project.
- A personal project, or an empty walk, as the message project gives the generic 403, over naming the personal project.
- The CLI guard runs before the personal-fallback bookkeeping (proxy_router.py:1219-1223), over just before `_create_global_budget_body_stream`, so a rejected request records no personal fallback.
- Lookup failures are not cached; both blocked and not-blocked results are, mirroring the funded probe (`service/budget/budget_resolution_service.py:150`).
- The guard has its own cache-clear function, over hooking `clear_budget_resolution_cache`.
- The categories lookup is uncached, over caching it, because it runs only on rejection.

## Assumptions and risks

- How a 403/503 raised during web model construction renders in streaming chat, workflows, indexing and STT is untraced. `get_litellm_chat_model` re-raises (llm_factory.py ~:1356). Stage 7 confirms this.
- Budget or membership changes take effect within the 60 s TTL.
- The label depends on configured premium and CLI budget ids when the project has no budget (llm_factory.py:953-966, proxy_router.py:962-1026).
- When `set_llm_context` fails, the web context is None and the request gets the generic 403.
- Existing tests stay off Postgres because `LLM_PROXY_BUDGET_CHECK_ENABLED` defaults to False (`configs/config.py:826`) and the guard checks the gate first. New tests patch the guard's loaders and the gate.

## Tests

- Seam tests at both charge points: blocked gives the exact 403 and the personal step is not called; not blocked calls the personal step; project pays gives no rejection.
- Guard tests: gate off, no user id, cache reuse across sync and async, lookup failure gives 503, every message variant.
- Extend `tests/enterprise/litellm/test_llm_factory.py`, `tests/enterprise/litellm/test_cli_attribution_chain.py`, and add `tests/codemie/service/budget/test_service_account_budget_guard.py`.
