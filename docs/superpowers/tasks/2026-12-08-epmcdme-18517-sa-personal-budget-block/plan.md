# Service-account personal-budget block: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: use superpowers:subagent-driven-development or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Reject (403/503, message only) any LLM request that would charge the personal budget of a service account that belongs to a project with an active budget.

**Architecture:** One new guard module owns the whole rule: gate, blocked lookup, cache, project-category lookup, message choice, log line and the raise. Each charge point makes one thin call: web in `_configure_direct_runtime_overrides`, CLI in `_resolve_budget_attribution_stream`. It passes its message project, whether that project was named, and a closure over its own categorizer.

**Tech stack:** Python, SQLAlchemy `text()` on PostgreSQL, `cachetools.TTLCache`, pytest + `unittest.mock`.

**Spec:** `docs/superpowers/tasks/2026-12-08-epmcdme-18517-sa-personal-budget-block/spec.md`

## Global constraints

- Commit per task using the repository's existing convention (`EPMCDME-18517: <summary>`, `.ai-run/guides/standards/git-workflow.md`).
- Tests run from the repo root: `PYTHONPATH=src ../../repos/codemie/.venv/Scripts/python -m pytest <paths> -v`. Lint changed files with `../../repos/codemie/.venv/Scripts/python -m ruff check <paths>` and `... -m ruff format --check <paths>`.
- Exact messages and labels: copy them verbatim from spec "Errors". `ExtendedHTTPException(code, message)` only: no `details`, no `help`, and `_budget_check_unavailable` is not reused.
- Use the stored `users.user_type = 'service_account'`, bound from `SERVICE_ACCOUNT_USER_TYPE` (`rest_api/security/user_type_validator.py:35`). Never call `is_service_account()`.
- The guard imports nothing from `codemie.enterprise` or litellm. Import `is_budget_enforcement_active` inside the function, as `budget_service.py:1136` does.
- No comments that narrate the change or name the ticket. Comment only where a maintainer would be stuck.
- Tests are sociable. Drive the real entry points and patch only storage loaders, the LiteLLM call (`check_user_budget`) and the enforcement gate. Assert exact literals.

## Review focus

1. Web context with `budget_candidates=None` whose `current_project` is the user's own email: the generic 403, never the email. Test in Task 2.
2. A failed blocked lookup is not cached, so the next call queries again. Test in Task 1.
3. A premium model in a platform-only project with no platform allocation gets "no allocation in the platform-models budget", not a premium label. Test in Task 2.
4. `resolve_category` raises (for example, the budget-ids read fails): the generic 403, not a 500. Test in Task 1.
5. A category missing from the label map: its raw value is the label. Test in Task 1.

---

### Task 1: Guard module and SQL

**Files:**
- Modify: `src/codemie/repository/project_budget_repository.py`. Add two constants after `PROJECT_BUDGET_FUNDED_SQL` (:34-54).
- Create: `src/codemie/service/budget/service_account_budget_guard.py`
- Test: `tests/codemie/service/budget/test_service_account_budget_guard.py`

**Interfaces (produces):**

```python
# project_budget_repository.py
SERVICE_ACCOUNT_IN_BUDGETED_PROJECT_SQL = """
    SELECT EXISTS (
        SELECT 1
        FROM   users u
        JOIN   user_projects up ON up.user_id = u.id
        JOIN   project_budget_assignments pba ON pba.project_name = up.project_name AND pba.deleted_at IS NULL
        JOIN   budgets b ON b.budget_id = pba.budget_id
        WHERE  u.id = :user_id AND u.user_type = :service_account_type AND b.is_active = TRUE
    )
"""
PROJECT_ACTIVE_BUDGET_CATEGORIES_SQL = """
    SELECT DISTINCT pba.budget_category
    FROM   project_budget_assignments pba
    JOIN   budgets b ON b.budget_id = pba.budget_id
    WHERE  pba.project_name = :project_name AND pba.deleted_at IS NULL AND b.is_active = TRUE
"""

# service_account_budget_guard.py
CategoryResolver = Callable[[set[BudgetCategory]], BudgetCategory]

def guard_personal_charge_sync(
    *, user_id: str | None, project: str | None, project_named: bool,
    resolve_category: CategoryResolver, component: str,
) -> None: ...
async def guard_personal_charge(...same keywords...) -> None: ...
def clear_service_account_guard_cache() -> None: ...
```

Private storage loaders (the patch points for tests): `_load_blocked_sync(user_id) -> bool` and `async _load_blocked(user_id) -> bool`, `_load_project_categories_sync(project) -> set[BudgetCategory]` and `async _load_project_categories(project)`. They mirror `_load_project_budget_rows_sync` and `_load_project_budget_rows` (`budget_resolution_service.py:81-112`): sync uses `Session(PostgresClient.get_engine())`, async uses `get_async_session()`, and both run `text(...)`.

**Test-first: yes.** Failing test: `guard_personal_charge_sync` for a blocked user, a named project `team-a`, and project categories `{PREMIUM_MODELS}` with resolver → `PLATFORM` raises 403 `Request blocked: project 'team-a' has no platform-models budget.` It fails today because the module does not exist.

- [ ] **Step 1: Write the failing tests.** Use an autouse fixture that calls `clear_service_account_guard_cache()` and patches `codemie.service.budget.feature_gate.is_budget_enforcement_active` to return True. Cases:
  - `test_gate_off_never_queries` and `test_no_user_id_never_queries`: return None, loaders not called (AC5).
  - `test_not_blocked_is_cached_across_sync_and_async`: sync call then `await guard_personal_charge(...)`. `_load_blocked_sync` is called once and `_load_blocked` never (AC8).
  - Message variants, parametrized over (named, categories, resolved category, message). Assert `exc.code == 403`, `exc.message == <literal>`, `exc.details is None`, `exc.help is None` (AC7):
    - project with no budget in the category;
    - default project with no budget in the category;
    - no allocation in `team-a`: `Request blocked: no allocation in the platform-models budget of project 'team-a'.`;
    - no allocation in the default project: `Request blocked: no allocation in the CLI budget of default project 'team-d'.`;
    - a `premium-models` label case.
  - `test_no_project_gives_generic_and_skips_categories`: `project=None` → `Request blocked: no project budget covers this request.`, categories loader not called.
  - `test_categories_lookup_failure_gives_generic` and `test_resolver_failure_gives_generic` (Review focus 4).
  - `test_blocked_lookup_failure_is_503_and_not_cached`: loader raises `RuntimeError`, giving 503 `Request blocked: project budgets could not be verified. Try again later.`. A second call queries again (AC6, Review focus 2).
  - `test_unknown_label_falls_back_to_raw_value`: `patch.dict` the label map empty → `... has no platform budget.` (Review focus 5).
  - One async rejection test, `await guard_personal_charge`, for the "no allocation" message.
  - `test_rejection_is_logged`: patch the module `logger`. One info call contains `budget_event=service_account_personal_charge_rejected`, `component=proxy_router` and `reason=no_allocation`. The 503 path logs at warning with `reason=lookup_failed`.
- [ ] **Step 2: Run** `PYTHONPATH=src ../../repos/codemie/.venv/Scripts/python -m pytest tests/codemie/service/budget/test_service_account_budget_guard.py -v`. Expected: ImportError, so collection fails.
- [ ] **Step 3: Implement.**
  - Return early when there is no `user_id` or when the gate is off.
  - Cache: a module `TTLCache(maxsize=config.BUDGET_RESOLUTION_CACHE_MAX_SIZE, ttl=config.BUDGET_RESOLUTION_CACHE_TTL)` keyed by `user_id`. Read it with a `_CACHE_MISS` sentinel. Only the loader call sits inside `try/except Exception`, which maps to the 503. Cache reads and writes stay outside the `try`. Cache both True and False results.
  - Not blocked: return.
  - Blocked: when `project` is set, load the categories and call `resolve_category(categories)` inside one `try`. Any exception there gives the generic message.
  - Reasons: category in categories → `no_allocation`; category not in categories → `no_budget`; no project or a failure → `no_project`. The wording is `default project '<p>'` when `project_named` is False.
  - Label map: `{PLATFORM: "platform-models", PREMIUM_MODELS: "premium-models", CLI: "CLI"}`, read with `.get(category, category.value)`.
  - The sync and async entry points share one private message and log builder. Only the two loader calls differ.
  - Bind `service_account_type` from `SERVICE_ACCOUNT_USER_TYPE`.
- [ ] **Step 4: Run** the Step 2 command. Expected: all pass. Run `PYTHONPATH=src ../../repos/codemie/.venv/Scripts/python -I -c "import codemie.service.budget.service_account_budget_guard"`. Expected: no error (import-cycle check). Run ruff on both files.
- [ ] **Step 5: Commit.**

### Task 2: Web charge point

**Files:**
- Modify: `src/codemie/enterprise/litellm/llm_factory.py`. Insert after the loop (:816-866), before `_try_apply_premium_budget` (:870). Extract the personal-project test from :863-864.
- Test: `tests/enterprise/litellm/test_llm_factory.py`. Add a new class next to `TestModelConstructionWalksTheAttributionSteps` (:1045).

**Interfaces:**
- Consumes: `guard_personal_charge_sync` and `clear_service_account_guard_cache` (Task 1), imported lazily as `llm_factory.py:916` does.
- Produces (private): `_is_personal_project(project: str | None, context: LiteLLMContext | None, username: str | None) -> bool`. It is the `same_project_name(..., username) or same_project_name(..., context.personal_project)` pair, and the loop's `has_real_project_context` now uses it. Also `_rejection_project(context, candidates, username) -> str | None`: `candidates[0]` unless `candidates` is empty, its first entry is None, or the entry is personal.

**Test-first: yes.** Failing test: `_configure_direct_runtime_overrides` with a blocked user, `budget_candidates=["team-a", "team-d"]`, `named_project="team-a"` and nothing funded raises 403 `Request blocked: project 'team-a' has no platform-models budget.` and `check_user_budget` is not called. It fails today because personal is charged.

- [ ] **Step 1: Write the failing tests.**
  - Fixture: clear both caches (`clear_budget_resolution_cache`, `clear_service_account_guard_cache`). Patch the gate to True. Patch the guard loaders. Patch `codemie.service.budget.budget_resolution_service._load_project_budget_rows_sync` to `{}`, so the real walk finds nothing funded. Patch `budget_service.get_all_category_budget_ids_for_request_sync` to `{}`, `llm_factory._get_direct_request_category_budget_id` to None, `codemie.enterprise.litellm.dependencies.check_user_budget`, and `llm_factory._mirror_budget_assignment`.
  - Call with `username="u"`, `user_id="uid-1"`, `MagicMock(base_name="gpt-4.1")`.
  - Rejections (AC1): named target with no budget; `named_project=None`, `budget_candidates=["team-d"]`, categories `{PLATFORM}` → `Request blocked: no allocation in the platform-models budget of default project 'team-d'.`; `budget_candidates=[]` → generic; `budget_candidates=None` with `current_project="u@example.com"` (the personal project) → generic, categories loader not called (Review focus 1).
  - Premium model in a platform-only project, categories `{PLATFORM}`, gives the no-allocation platform-models message. Set the model up as premium the way `tests/enterprise/litellm/test_premium_models_budget.py` does (Review focus 3).
  - Not blocked → `check_user_budget` called once with `username="u"` (AC4). No `user_id` → blocked loader not called, personal charged (AC5). Blocked loader raises → 503 and `check_user_budget` not called (AC6). `creds` set → blocked loader not called (AC9). A project pays, through the existing `_configure` helper → blocked loader not called (AC3).
- [ ] **Step 2: Run** `PYTHONPATH=src ../../repos/codemie/.venv/Scripts/python -m pytest tests/enterprise/litellm/test_llm_factory.py -v -k ServiceAccount`. Expected: the rejection tests fail because no exception is raised.
- [ ] **Step 3: Implement.** One `guard_personal_charge_sync(...)` call after the loop:
  - `project=_rejection_project(litellm_context, candidates, username)`;
  - `project_named=bool(litellm_context and litellm_context.named_project)`;
  - `component="litellm_llm_factory"`;
  - `resolve_category` is a local closure: `_resolve_direct_budget_category(username=username or "", llm_model=llm_model_details.base_name, availability=DirectBudgetAvailability(user_budget_ids=budget_service.get_all_category_budget_ids_for_request_sync(user_id), project_scopes=categories))`.
  - Do not touch `get_litellm_chat_model` logging (NG8).
- [ ] **Step 4: Run** `PYTHONPATH=src ../../repos/codemie/.venv/Scripts/python -m pytest tests/enterprise/litellm/test_llm_factory.py tests/enterprise/litellm/test_premium_models_budget.py -v`. Expected: all pass, existing tests included. Run ruff on the changed files.
- [ ] **Step 5: Commit.**

### Task 3: CLI charge point and guide

**Files:**
- Modify: `src/codemie/enterprise/litellm/proxy_router.py`. Insert after the step loop (:1186-1217), before `if steps: _record_personal_fallback_origin` (:1219).
- Modify: `.ai-run/guides/integration/budget-attribution.md`. Add a "Service accounts in budgeted projects" subsection under "Rule" (:5), and a guard row in "Where it lives" (:29).
- Test: `tests/enterprise/litellm/test_cli_attribution_chain.py`, new class.

**Interfaces:**
- Consumes: `guard_personal_charge` and `clear_service_account_guard_cache` (Task 1), imported at module level. The guard pulls in no enterprise code.

**Test-first: yes.** Failing test: `_resolve_budget_attribution_stream` for a blocked service account with `project_names=["team-a"]`, `default_project="team-d"`, no target and nothing funded raises 403 `Request blocked: default project 'team-d' has no CLI budget.` (CLI request, categories `{}`, user CLI budget id `cli-b`). `check_user_budget` is not called. It fails today because the request streams to personal.

- [ ] **Step 1: Write the failing tests.**
  - Fixture: clear both caches. Pin `ENV` with `monkeypatch` as `_admin_flag_comes_from_the_database` (:80) does ("Config-Derived User Flags"). Patch the gate to True and the guard loaders. Patch `codemie.service.budget.budget_resolution_service._load_project_budget_rows` to `{}`, `budget_service.get_all_category_budget_ids_for_request` (proxy_router path), `{PROXY_ROUTER}.check_user_budget`, and any storage write the global stream reaches.
  - Cases:
    - default-project no-budget message (above);
    - named target with categories `{PLATFORM}` → `Request blocked: no allocation in the platform-models budget of project 'team-a'.` for a non-CLI request (AC2);
    - user with no target and no default → generic;
    - rejection leaves `request_info` without the personal-fallback origin key that `_record_personal_fallback_origin` sets;
    - not blocked → `check_user_budget` called (AC4);
    - blocked loader raises → 503 (AC6);
    - personal `user_credentials` → blocked loader not called (AC9);
    - project runtime pays (patch `_resolve_project_budget_runtime` and `_create_project_runtime_body_stream` as the existing tests at :295-303 do) → blocked loader not called (AC3).
- [ ] **Step 2: Run** `PYTHONPATH=src ../../repos/codemie/.venv/Scripts/python -m pytest tests/enterprise/litellm/test_cli_attribution_chain.py -v -k ServiceAccount`. Expected: the rejection tests fail.
- [ ] **Step 3: Implement.** `await guard_personal_charge(...)` with:
  - `user_id=user.id`;
  - `project=decision.candidates[0] if decision.candidates else None`;
  - `project_named=decision.named_project is not None`;
  - `component="proxy_router"`;
  - `resolve_category=lambda categories: _resolve_tracking_identity(user=user, request_info=request_info, availability=BudgetAvailability(user_budget_ids=user_budget_ids, project_scopes=categories))[0]`.

  Guide: state the rule as spec "Rule" (exact stored type, any active budget, no allocation needed, enforcement gate). Name the two enforcement points, copy the error table and labels, give the 60 s cache, and give the admin fix: set a budgeted default project (AC10).
- [ ] **Step 4: Run** `PYTHONPATH=src ../../repos/codemie/.venv/Scripts/python -m pytest tests/enterprise/litellm/test_cli_attribution_chain.py tests/codemie/service/budget -v`. Expected: all pass. Run ruff on `proxy_router.py` and the test file.
- [ ] **Step 5: Commit.**

## Negative constraints check

- NG1 provisioning, NG2 personal projects, NG7 schema, UI and chargeback: no task touches them.
- NG3: `set_llm_context`, the attribution resolver and `_runtime_steps` are unchanged. Tasks 2 and 3 only add a call after the runtime loops. `_is_personal_project` is an extraction inside `llm_factory.py`, so behaviour stays the same.
- NG4: the guard only names a project for the message and never tries another one.
- NG5: the exact stored type in SQL, with no `is_service_account()`. The guard runs only on the personal fall-through.
- NG6: own-key and integration-header paths return before both call sites (tests in Tasks 2 and 3). Hard limits are untouched.
- NG8: no rendering changes, and `get_litellm_chat_model` is untouched.
- Spec "not" clauses: no `details`/`help`, no `_budget_check_unavailable`, categories uncached, failures not cached, no enterprise imports in the guard. All are in Task 1.
