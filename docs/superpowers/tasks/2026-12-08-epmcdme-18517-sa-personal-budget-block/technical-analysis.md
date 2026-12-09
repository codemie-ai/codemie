# Technical Research

**Task**: budget attribution service-account personal-budget chargeback
**Generated**: 2026-12-08
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-18517 — Service accounts that belong to a project with a budget must never be charged to a personal budget.

Goal: chargeback. Spend billed to a personal budget is never chargeable to a project (codemie-chargeback marks it non-chargeable), so service-account spend for projects that have budgets must always land on a project budget.

Rule (agreed with the product owner; the conversation is the source of truth, not the Jira ticket):
- Applies only to users with user_type = "service_account" (not the ServiceNow account or provisioning-API clients, which are stored as "regular").
- Judged at request time by CURRENT state: the account is a member or project admin of at least one project that has an active, not deleted project budget (budgets.is_active = TRUE, project_budget_assignments.deleted_at IS NULL), in ANY category, regardless of whether the account has an allocation in it.
- Such an account is never charged to its personal budget. Any LLM request whose charge would fall through to the personal budget (target project -> default project -> personal walk, see .ai-run/guides/integration/budget-attribution.md) is REJECTED instead, whether or not a personal budget exists.
- Service accounts with no budgeted project (no projects, or only projects without budgets) keep today's behaviour: they pay from the personal budget, which is created on demand at the first call as today.
- Regular/external users: no change.

Cases this covers (all rejected for a blocked account):
- project asset (assistant/workflow/datasource) in a project without a budget for the request's category (note: a premium model in a project that has only a platform budget is already charged to the project platform budget, not personal — that keeps working);
- the account has no allocation in the project budget (rare data inconsistency; allocations are created for all members regardless of the "enforce member spend limits" setting);
- requests not tied to a project asset (generation, refine workflow, marketplace assistants, assets shared from projects it is not in, skills ops, STT, CLI without a project) that go to the account's default project when that default has no budget. Other budgeted projects are NOT tried (an admin fixes it by setting a budgeted default project).

Unaffected: own LiteLLM key / integration header paths; deployments without budget enforcement (is_budget_enforcement_active() false: LLM_PROXY_BUDGET_CHECK_ENABLED off or noop provider); project budget hard limits (LiteLLM blocks as today, never rerouted); stand-in trigger owners.

Errors (message only, no details/help):
- 403 "Request blocked: project '<p>' has no <label> budget."
- 403 "Request blocked: default project '<p>' has no <label> budget." (request not tied to a project asset, i.e. the target is the account's default project)
- 403 "Request blocked: no allocation in the <label> budget of project '<p>'." (project has a budget in that category but no allocation for the account; "default project '<p>'" wording when the target is the default)
- 403 "Request blocked: no project budget covers this request." (fallback when no project is known)
- 503 "Request blocked: project budgets could not be verified. Try again later." (the budget/membership lookup failed — never fall back to the personal budget)
Labels: platform -> "platform-models", premium_models -> "premium-models", cli -> "CLI".

Explicit decisions:
- NO change to personal-budget provisioning at account creation (schedule_default_budget_provisioning stays as is). The call-time block alone guarantees no personal charge; an unused personal budget is harmless.
- The "is this account blocked" lookup is cached briefly per user, like the existing funded probe (BUDGET_RESOLUTION_CACHE_TTL, 60 s); budget changes take effect within about a minute.
- Personal projects stay off for service accounts (no change).

Design findings from the investigation (verify them):
- On the web, set_llm_context (src/codemie/service/llm_service/utils.py) catches every exception and falls back to the platform/personal budget, so a rejection raised in the attribution decision would be swallowed. The enforcement must sit where the personal budget is actually charged:
  - web: _configure_direct_runtime_overrides in src/codemie/enterprise/litellm/llm_factory.py, after the project-candidates loop and before _try_apply_premium_budget/_apply_platform_budget (this function also serves embeddings and STT, stt_client.py);
  - CLI/IDE proxy: _resolve_budget_attribution_stream in src/codemie/enterprise/litellm/proxy_router.py, before _create_global_budget_body_stream (the only caller; check_user_budget is called inside it).
- The message's project is the first attribution step (web: LiteLLMContext.budget_candidates[0], else current_project; CLI: _runtime_steps(decision)[0]); "default project" wording when named_project is None. The category for the message is computed the way the runtime categorizes the request against the project's existing active budget categories (web _resolve_direct_budget_category, CLI _resolve_tracking_identity), and "no allocation" is chosen when that category has an active project budget.
- SQL candidates (validated against local Postgres; tables are unqualified, search_path is codemie,public):
  SELECT EXISTS (SELECT 1 FROM users u JOIN user_projects up ON up.user_id = u.id JOIN project_budget_assignments pba ON pba.project_name = up.project_name AND pba.deleted_at IS NULL JOIN budgets b ON b.budget_id = pba.budget_id WHERE u.id = :user_id AND u.user_type = 'service_account' AND b.is_active = TRUE)
  and SELECT DISTINCT pba.budget_category FROM project_budget_assignments pba JOIN budgets b ON b.budget_id = pba.budget_id WHERE pba.project_name = :project_name AND pba.deleted_at IS NULL AND b.is_active = TRUE
  Existing patterns to mirror: PROJECT_BUDGET_FUNDED_SQL in src/codemie/repository/project_budget_repository.py and the sync/async probes + TTLCache in src/codemie/service/budget/budget_resolution_service.py.
- Existing tests to extend/mirror: tests/enterprise/litellm/test_llm_factory.py (TestModelConstructionWalksTheAttributionSteps), tests/enterprise/litellm/test_cli_attribution_chain.py, tests/codemie/service/budget/.

---

## 2. Codebase Findings

All paths relative to `src/codemie/` unless noted.

### Existing Implementations

**Purpose A — decide which budget pays (target -> default -> personal).**
- `service/budget/attribution_resolver.py:52` `AttributionDecision` (`charged_project` None = personal, `candidates`, `named_project` :63, `funding_unknown`); `select_target` :131, `_candidates` :148 (target then `default_project`, exact names). Consumers: `service/llm_service/utils.py:300` (web), `enterprise/litellm/proxy_router.py:887` `_apply_budget_attribution` (CLI).
- Web decision: `service/llm_service/utils.py:270` `set_llm_context` -> `_context_from_decision` :195 fills `LiteLLMContext` (`rest_api/models/settings.py:203`: `budget_candidates` :218, `named_project` :220, `current_project`, `personal_project`). Whole body in `try/except Exception` that logs "LLM calls will fall back to platform budget" (utils.py end of function).

**Purpose B — where the personal budget is actually charged (all three `check_user_budget` call sites).**
- Web `_try_apply_premium_budget` `enterprise/litellm/llm_factory.py:551` (charges at :592; returns False whenever `has_project_context` :569) and `_apply_platform_budget` :598 (charges at :619, unconditional).
- Both reached only from `_configure_direct_runtime_overrides` :770, after the `for project in candidates` loop :816-866; `project = candidates[0] if candidates else context_project` :869. Callers: `create_litellm_chat_model` (:351), `create_litellm_embedding_model` (:1123), `get_litellm_stt_client` (`enterprise/litellm/stt_client.py:63`). Upstream: `core/dependecies.py:407` (chat), `:75` (embeddings), `service/stt_service.py:242` (STT). `get_litellm_chat_model`/`get_litellm_embedding_model` (llm_factory.py ~:1356/:1413) log and re-raise any exception.
- CLI `_create_global_budget_body_stream` `proxy_router.py:1279` (charges at :1308); sole caller `_resolve_budget_attribution_stream` :1224, after the `for step in steps or [None]` loop :1186-1217. Sole caller of the stream function: `proxy_router.py:2248`.
- `check_user_budget` `enterprise/litellm/dependencies.py:440` creates the LiteLLM customer on demand; returns None when LiteLLM service is unavailable.

**Purpose C — "is this project funded for this user" probe with 60 s cache (the pattern the task mirrors).**
- `service/budget/budget_resolution_service.py:172` `probe_project_budget_scopes_sync`, :185 async twin; shared `_resolution_cache` TTLCache :37 (`config.BUDGET_RESOLUTION_CACHE_TTL`=60, `configs/config.py:407`), negative results cached as `None` :150, `clear_budget_resolution_cache` :43. Sync loader opens `Session(PostgresClient.get_engine())` + `text(PROJECT_BUDGET_FUNDED_SQL)` :81-99; async loader via `project_budget_assignment_repository.get_project_budget_categories_batch` (`repository/project_budget_repository.py:490`).
- `PROJECT_BUDGET_FUNDED_SQL` `repository/project_budget_repository.py:34`: INNER JOIN on `project_member_budget_assignments` for `:user_id` -> **returns only categories where the user has an allocation**. A category with a budget but no allocation is indistinguishable from no budget through this probe. Consumers: llm_factory.py:914, proxy_router.py:769, utils.py `_unfunded_project`.
- Project categories regardless of allocation: `get_active_for_project` project_budget_repository.py:165 (async, filters `deleted_at` only, not `budgets.is_active`). Nothing sync, nothing cached.

**Purpose D — "this user is a service account" / "blocked" check.**
- `rest_api/security/user_type_validator.py:35` `SERVICE_ACCOUNT_USER_TYPE`; `is_service_account` :55 returns True **also for provisioning clients** (`_is_provisioning_client`). Consumers: `service/provisioning_service.py:69,189`, `repository/user_repository.py:818`, `rest_api/security/teams_authentication_resolver.py:41`.
- Membership: `user_projects` (`rest_api/models/user_management.py:75`) holds members and admins (`is_project_admin` :80, `is_default` :81).
- "Blocked" (SA with a budgeted project): none found. Searched `service_account`, `user_type` across `service/budget`, `enterprise/litellm`, `service/llm_service`.

**Purpose E — budget enforcement on/off.**
- `service/budget/feature_gate.py:38` `is_budget_enforcement_active()` = `LLM_PROXY_BUDGET_CHECK_ENABLED and provider != "noop"`. Not referenced anywhere in llm_factory.py or proxy_router.py; consumers: `rest_api/routers/projects/crud.py:129,304`, `service/budget/budget_service.py:1136`.

**Other touched code**
- Category resolution: web `_resolve_direct_budget_category` llm_factory.py:930 (input `DirectBudgetAvailability(user_budget_ids, project_scopes)` :909); CLI `_resolve_tracking_identity` proxy_router.py:944 + `_resolve_cli_tracking_identity` :1009 + `_resolve_non_premium_tracking_identity` :1044 (input `BudgetAvailability` :764).
- CLI runtime walk `_runtime_steps` proxy_router.py:928; existing 503 helper `_budget_check_unavailable` :838 (message + details + help).
- `core/exceptions.py:44` `ExtendedHTTPException(code, message, details=None, help=None, expected=...)`.

### Decisions Already in the Code
- Personal budget is the silent last resort on both paths; there is no reject branch today (llm_factory.py:868-889, proxy_router.py:1219-1233).
- Rules for category: when project scopes are empty, web picks PREMIUM_MODELS only if the model is premium and a personal or configured premium budget id exists (llm_factory.py:953-966), else PLATFORM; CLI picks PREMIUM if premium + budget id (proxy_router.py:962-972), else CLI if the request is CLI and a CLI budget id exists (:1018-1026), else PLATFORM. So the category depends on the user's/configured personal budget ids, not just the model.
- When scopes are non-empty, a premium model in a project without premium scope resolves to PLATFORM (llm_factory.py:956-959; proxy_router.py:965) and the personal premium path is skipped (llm_factory.py:569).
- The funded definition requires an allocation (D6 note at budget_resolution_service.py:84). Reason recorded: EPMCDME-16625 D6.
- Web model construction has no `User`: only `user_id` (from `logging_user_id` contextvar, `core/dependecies.py:394`) and `username`; `LiteLLMContext` has no `user_type`. The CLI has the full `User` (`rest_api/security/user.py:118`, `user_type` default `'regular'`).
- A failed probe at runtime fails the request (guide: "A check that fails again at runtime fails the request"); CLI pool timeout -> 503 via `FundingCheckAborted` (proxy_router.py:866-884, :903).
- Convention: sync + async twins sharing one TTLCache keyed by tuple, negative results cached (budget_resolution_service.py).

### Task Statements Checked Against the Code
- "set_llm_context catches every exception and falls back" — holds (utils.py `set_llm_context` `except Exception` -> warning).
- "_configure_direct_runtime_overrides also serves embeddings and STT" — holds (llm_factory.py:1123, stt_client.py:63).
- "_create_global_budget_body_stream: the only caller; check_user_budget inside it" — holds (proxy_router.py:1224, :1308).
- "web project = budget_candidates[0], else current_project" — holds for existing variable `project` at llm_factory.py:869; note `_runtime_candidates` :640 returns `[_runtime_project(ctx)]` when `budget_candidates is None`, and `[]` when attribution ran with no steps.
- "CLI project = _runtime_steps(decision)[0]" — holds; `steps` empty -> loop runs once with `None` (:1186).
- "premium model in a platform-only project is charged to project platform" — holds (see Decisions).
- "provisioning-API clients stored as regular" — holds per `is_personal_project_excluded_account` docstring (user_type_validator.py:44-50); reusing `is_service_account` would include them (:55).
- "own LiteLLM key / integration header unaffected" — holds for personal credentials: web returns at llm_factory.py:793-810, CLI at proxy_router.py:1157-1170 (`integration_credentials or ...` :2242). Non-personal `user_credentials` continue into budget resolution (:1172).
- "is_budget_enforcement_active false -> unaffected" — keeps Purpose E in place; neither charge path consults it today, so the paths run with enforcement off.
- "stand-in trigger owners unaffected" — holds when keyed on the users row: stand-in is built only for an owner with no user row (`triggers/bindings/utils.py:24-37`), with `user_type` default `'regular'` (`rest_api/security/user.py:196`).
- "schedule_default_budget_provisioning stays" — keeps it in place; callers `rest_api/routers/idp_sync.py:104`, `service/user/authentication_service.py:595,727`, `service/user/registration_service.py:261`.
- "codemie-chargeback marks personal spend non-chargeable" — partially holds: `repos/codemie-chargeback/src/codemie_chargeback/service/chargeback_service.py:109-110` marks a group chargeable only when `entry.budget_id is not None`; `codemie_spend_tracking/service/spend_service.py:73` treats member_budget rows as chargeable. Personal-row classification not traced further.
- SQL candidates — unverified here (not executed); table/column names match models (`user_projects`, `project_budget_assignments.deleted_at`, `budgets.is_active`, `users.user_type` at user_management.py:50).

### Consumers of Changed Contracts
- `_configure_direct_runtime_overrides`: 3 callers above + tests `tests/enterprise/litellm/test_llm_factory.py:1045+` (patches `_try_apply_premium_budget`/`_apply_platform_budget`; `user_id="uid-1"`). Any new DB lookup inside it reaches those tests unless patched.
- `_resolve_budget_attribution_stream`: caller proxy_router.py:2248; tests `tests/enterprise/litellm/test_cli_attribution_chain.py:269+` (patch `_probe_project_budget_scopes`, `budget_service.get_all_category_budget_ids_for_request`, `_resolve_project_budget_runtime`).
- `_resolution_cache` / `clear_budget_resolution_cache`: shared with resolve paths; tests in `tests/codemie/service/budget/test_budget_resolution_service.py:137-212`.

### Architecture and Layers Affected
- Enterprise LiteLLM integration layer: `llm_factory.py`, `proxy_router.py` (and `stt_client.py` indirectly).
- Service layer: `service/budget/budget_resolution_service.py` (probe/cache pattern).
- Repository layer: `repository/project_budget_repository.py` (raw SQL constants + repository methods).
- REST/proxy surface: error responses through `ExtendedHTTPException`.

### Integration Points
- LiteLLM (customer creation in `check_user_budget`); PostgreSQL via `PostgresClient.get_engine()` (sync) and `get_async_session` (async).
- Downstream: codemie-chargeback reads spend rows (outside this repo).

### Patterns and Conventions
- Lazy in-function imports across `codemie.service.budget` <-> `codemie.enterprise.litellm` (llm_factory.py:561-563, :916; proxy_router.py:771).
- `budget_event=... component=...` structured log lines at every budget decision.
- Raw SQL as module constants in the repository, run with `text(...)`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/integration/budget-attribution.md` — authoritative rule, "Where it lives" table, Avoid/Prefer table (e.g. "A fall-through that goes from a project straight to the personal budget"). Has no service-account rule.
- Repo guides for testing/errors listed in `AGENTS.md` (not re-read).

### Architectural Decisions
- EPMCDME-16625 D5/D6/AR-1/AR-2/AR-3/AR-6 referenced inline (llm_factory.py:643-646, budget_resolution_service.py:84, proxy_router.py:871-873).
- Prior SA budget task: `docs/superpowers/tasks/2026-07-21-epmcdme-13582-keycloak-service-account-budget/` (budget records for SA on first Keycloak login).

### Derived Conventions
- Web and CLI share one definition through `budget_resolution_service` and are kept in lockstep (docstrings at llm_factory.py:915, proxy_router.py:770).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/enterprise/litellm/test_llm_factory.py` — `TestModelConstructionWalksTheAttributionSteps` :1045 (`_configure` helper patches resolver/premium/platform).
- `tests/enterprise/litellm/test_cli_attribution_chain.py` — stream walk, header authorization, personal-pay row naming (:43-269+).
- `tests/codemie/service/budget/test_budget_resolution_service.py` — probe/cache incl. negative cache, sync/async sharing, mid-read expiry (:137-212).
- Also: `test_attribution_resolver.py`, `test_attribution_matrix_end_to_end.py`, `test_feature_gate.py`, `tests/enterprise/litellm/test_premium_models_budget.py`.

### Testing Framework and Patterns
- pytest + `pytest.mark.asyncio`; `unittest.mock.patch` by dotted path, `AsyncMock`, `SimpleNamespace` runtimes; security `User(...)` built inline with `project_names`/`default_project`.

### Coverage Gaps
- No test in `tests/enterprise/litellm`, `tests/codemie/service/budget`, `tests/codemie/service/llm_service` mentions `service_account`.
- No test asserts behaviour of the charge paths against `is_budget_enforcement_active`.

---

## 5. Configuration and Environment

### Environment Variables
- `LLM_PROXY_BUDGET_CHECK_ENABLED` (config.py:826, default False); `BUDGET_RESOLUTION_CACHE_TTL` (=60) / `BUDGET_RESOLUTION_CACHE_MAX_SIZE` (=50000) config.py:407-408; `LLM_PROXY_MODE` (`lite_llm` gate in utils.py:124, stt_client.py:53).

### Configuration Files
- `configs/config.py`; provisioning clients registry `configs/provisioning_clients_config.py` (drives `_is_provisioning_client`).

### Feature Flags and Deployment Concerns
- Budget provider registry (`service/budget/provider_registry.py`) decides `noop` vs real provider for the enforcement gate. No deployment manifest changes observed for this area.

---

## 6. Risk Indicators

- Web charge path has no `User`/`user_type`; only `user_id` from a contextvar (may be None). The blocked check must work from `user_id` alone (see Decisions).
- `PROJECT_BUDGET_FUNDED_SQL` hides "budget without allocation"; distinguishing the "no allocation" message needs project categories independent of allocation, which no existing sync/cached reader provides (`get_active_for_project` is async and ignores `budgets.is_active`).
- Category used for the label depends on personal/configured budget ids when the project has no scopes (llm_factory.py:953-966, proxy_router.py:962-1026), so the label may differ by deployment config.
- Neither charge path checks `is_budget_enforcement_active()` today; the "unaffected when enforcement off" rule is not enforced by existing structure.
- Reusing `is_service_account()` would also block provisioning clients (user_type_validator.py:55) — contradicts the rule.
- Speculative: a web 403/503 raised during model construction surfaces through `get_litellm_chat_model` re-raise into agent/workflow/STT/embedding/indexing callers; how each renders an `ExtendedHTTPException` (streaming chat, background indexing, triggers) was not traced.
- Speculative: a DB lookup added inside `_configure_direct_runtime_overrides` runs on every model build (agents rebuild per request, routed chats build several candidates) — cache sharing matters; existing tests that do not patch it will hit Postgres.
- `set_llm_context` swallow (Purpose A) stays in place: a failure there yields `litellm_context` None -> `_runtime_candidates` `[None]`, i.e. the "no project known" fallback message.
- Existing 503 helper `_budget_check_unavailable` includes details/help; task requires message only.

---

## 7. Summary for Complexity Assessment

The change touches the enterprise LiteLLM integration layer at exactly two charge points — the post-loop fall-through in `_configure_direct_runtime_overrides` (llm_factory.py:868-889, shared by chat, embeddings and STT) and the post-loop fall-through in `_resolve_budget_attribution_stream` (proxy_router.py:1219-1233) — plus the budget service/repository layer where the existing funded probe, its SQL constant and its 60 s TTLCache live. Nothing in the code today identifies a "blocked" service account or rejects a personal-budget charge; the closest existing mechanism is the funded probe, which requires an allocation and so cannot by itself tell "no budget" from "no allocation".

Technical novelty is moderate: the pattern (raw SQL constant, sync + async probe, shared TTLCache, `ExtendedHTTPException`) exists and is used on both paths, but the web charge point has only `user_id` and no `User`, category/label selection depends on deployment budget ids, and the enforcement gate (`is_budget_enforcement_active`) is not consulted by either path today. The web path's failure surface (exceptions during model construction reaching streaming chat, indexing, STT and triggers) is not traced.

Test posture is good around attribution walks (`TestModelConstructionWalksTheAttributionSteps`, `test_cli_attribution_chain.py`, probe/cache tests) with clear patch-by-path patterns, but there is zero service-account coverage in budget tests. Key risks: misidentifying service accounts (provisioning clients via `is_service_account`), label/category drift between web and CLI, per-build DB cost, and the shared probe cache.

---

## 8. External References

- `.ai-run/guides/integration/budget-attribution.md` (in repo, resolved): walk "target -> default project (D) -> personal budget (P)"; "P is the last resort and is never checked"; "Funded = an active project budget plus an allocation for this user, in the category the request uses"; "A check that fails again at runtime fails the request"; own key and integration header bypass attribution; stand-in owners "no memberships, so the personal budget pays".
- `repos/codemie-chargeback` (sibling repo, resolved; not named as a path by the task but cited as reason): `src/codemie_chargeback/service/chargeback_service.py:109-110` — group chargeable only if `entry.budget_id is not None`.
