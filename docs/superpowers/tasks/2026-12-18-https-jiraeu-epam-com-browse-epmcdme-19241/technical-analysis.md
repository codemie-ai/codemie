# Technical Research

**Task**: cohort model-access allowed-models enrichment
**Generated**: 2026-12-18
**Research path**: filesystem

---

## 1. Original Context

Summary: Cohort Model Enforcement

h2. Context
* Model access is enforced today from the project allowed-models list and a per-(user, project) override; there is no platform-wide or group-level layer between them.
* Enforcement sits on every model call path (assistants, workflows, summaries) and on the model list shown in pickers, which is project-scoped only.
* "No list" and "empty list" mean different things in the existing rule (unrestricted versus deny-all).
* Predefined cohorts have live membership taken from the enrichment table, so a person's cohorts are worked out from their current enrichment values as well as from stored custom memberships.

h2. Complexity
Size: L (22/36) · Recommended flow: sdlc-standard
Touches ProjectModelPolicy, enforce_allowed_model, the user-override resolver, many workflow nodes, the llm_models router and the enterprise litellm allowed-models lookup. Predefined cohorts were added after this size was set; not re-scored.

h2. Story
As a platform admin, I want the cohort allowed-models lists applied whenever a member uses a model, so that the first 1,000 users are really limited to Haiku and Sonnet.

h2. Background
This is the part that meets the driver. The order is platform, then cohort, then project (parent D1), and a person in several cohorts gets the intersection (parent D2).

h2. Acceptance Criteria
* AC1: Given a user in one limited cohort, when they use a model outside the cohort list, then the request is refused with a message naming the allowed models.
* AC2: Given the same user, when they open a model picker, then only the cohort's models are offered.
* AC3: Given a person in several limited cohorts, predefined or custom, when they use a model, then only models allowed in every one of those cohorts are allowed.
* AC10: Given a limited predefined cohort (for example all Ukraine), when a user holds that value in Enrichment, then the list applies to them; when their value changes at the next sync, the list stops applying or a new one starts, without any action by an admin.
* AC4: Given a cohort with no models assigned, then it places no limit on its members, including in the intersection.
* AC5: Given a platform restriction, a cohort list and a project list, when a model is used, then it must pass all three, in the order platform, cohort, project.
* AC6: Given a user in no limited cohort, then behavior is unchanged from today.
* AC7: Given a deleted custom cohort, then its list stops applying to its former members from their next request; a predefined cohort cannot be deleted, and clearing its list lifts the limit.
* AC8: Given a deployment without Enrichment data, then behavior is unchanged and no error occurs.
* AC9a: Given a cohort that is Creating or Failed, then it applies no limit to anyone.
* AC9: Given a model request while the cohort lists are being read, then the request is not slowed noticeably for users who are in no cohort.

h2. Out of Scope
* NG1: Storing cohorts and the admin API (child cohorts-cohort-api); the page.
* NG2: Budgets.

h2. Decisions
* D1: Order of rules → platform, then cohort, then project (parent D1) — user
* D2: Several cohorts → intersection (parent D2) — user
* D3: A cohort with no models places no limit (parent D12) — proposed by PO
* D4: A predefined cohort's members are whoever holds the value now (parent D19) — proposed by PO

h2. Constraints
* Depends on cohorts-cohort-api for stored assignments and membership (reference only).
* Touches the authorization path of every model call; changes need tests for each rule above.
* Existing mechanism kept: project and per-user lists keep working; the cohort layer composes with them.
* Membership of a custom cohort is a snapshot taken at creation (parent D14), so users who later match a filter are not limited; membership of a predefined cohort is live and only as fresh as the last Enrichment sync (parent D19).

h2. Open Questions
* None

---

## 2. Codebase Findings

**Dependency status (EPMCDME-19240).** Cohort storage does NOT exist on this branch (`EPMCDME-19241`, HEAD `4dcf38c80` == `main`). No `cohort` symbol in `src/` here. It exists only on the unmerged branch `EPMCDME-19240_cohort-api` (local and `origin`, HEAD `b63df7286`; `git merge-base --is-ancestor` → not merged). Facts below marked *[19240 branch]* are read with `git show EPMCDME-19240_cohort-api:<path>`.

### Existing Implementations

**Purpose A: decide which model a user may run (call path)**
- `enforce_allowed_model` — `src/codemie/core/dependecies.py:342`. Override first (only when `project` is not None and `user_id` set), else `ProjectModelPolicy.for_project(project).choose(...)`. Project None → unrestricted. Called only from `get_llm_by_credentials` (`dependecies.py:396`); `user_id` comes from the `logging_user_id` contextvar. 44 call sites of `get_llm_by_credentials`; most workflow nodes, summaries, datasource processors and workflow generators call it **without `project=`** (e.g. `workflows/nodes/supervisor_node.py:96`, `summarize_conversation_node.py:168/297/328`, `datasource/code/code_summary_datasource_processor.py:62`), so for them `enforce_allowed_model` applies no rule; nodes resolve beforehand via `BaseNode`.
- `ProjectModelPolicy` — `src/codemie/service/llm/model_availability_service.py:127`. Modes `UNRESTRICTED` (`allowed_models is None`, or feature `projectModelOverride` off, or project None/global), `DENY_ALL` (empty list), `WHITELIST`. `choose()` (:186) **substitutes** a disallowed candidate with project default / first allowed (logged + `MODEL_AVAILABILITY_FALLBACKS_TOTAL_METRIC`); `check()` (:232) **rejects** with `ModelNotWhitelistedException` whose details read "Available models: …". Matching via `model_aliases` (base_name ↔ deployment_name). Consumers: `dependecies.py:363`, `agents/assistant_agent.py:348`, `service/tools/toolkit_service.py:1136`, `model_availability_service.py:315/447/517/535`, `llm_service.py:470/1291`, `rest_api/routers/assistant/catalog.py:232`.
- `ModelAvailabilityService.resolve_user_override_model` — `model_availability_service.py:270`. Feature `userModelOverride`; when an override row exists it **replaces** the project whitelist (not intersected), falls back override default → project default → platform default; skips platform-disabled models (`is_known_model` :85). Consumers: `dependecies.py:360`, `workflows/nodes/base_node.py:151` (used by `state_processor_node.py:122`, `agent_node.py:358`, `supervisor_node.py:92`, `result_finalizer_node.py:77`, `summarize_conversation_node.py:155/265`), `agents/assistant_agent.py:341`, `service/assistant_service.py:159/683/995`, `rest_api/routers/assistant/catalog.py:225`.
- `user_override_allows_model` (:381) — reject-style check; consumers `validate_model_for_asset_creation` (:394, called from `rest_api/routers/assistant/management.py:325`) and `toolkit_service.py:1115`.
- `resolve_model_for_execution` (:461) — workflow path; consumers `base_node.py:192`, `llm_service.py:841`. `resolve_assistant_model` (:527) — consumers `assistant_service.py:166/690`, `service/tools/assistant_factory.py`.
- Platform level today: `llm_service.is_disabled_for_execution` (admin-disabled models; `llm_service.py:653/736`) and `resolve_disabled_model`. No platform-wide allowed-models list found (searched `allowed_models`, `platform` in llm services).

**Purpose B: which models a picker shows**
- `LLMService.get_allowed_chat_models` — `service/llm_service/llm_service.py:1340`: `get_allowed_models(user)` → visibility filter → override filter (`_filter_models_by_user_override` :1414) **or** project filter (`_filter_models_by_project` :1280; None = all, [] = none). Router options: `get_allowed_router_options` (filter at :452/:458). Consumer: `rest_api/routers/llm_models.py:43-48`; also `llm_service.py:409`.
- `LLMService.get_allowed_models(user)` — `llm_service.py:1183`: returns full catalog unless `LLM_PROXY_ENABLED` and user is external with a LiteLLM integration, then `enterprise/litellm/models.py:299 get_user_allowed_models(user_id, user.project_names)`. Consumers `llm_service.py:409/1385/1449/1476/1484`, `enterprise/litellm/models.py:321`.

**Purpose C: a person's cohorts and their lists** *[19240 branch]*
- Tables (`src/codemie/rest_api/models/cohort.py`): `Cohort` (status `Creating|Failed|Ready`, `created_at`), `CohortMember(cohort_id, email)` (email indexed), `CohortModelAssignment(kind, key_a, key_b, models JSONB)`; custom key = (`custom`, cohort id, NULL); predefined key = (`predefined`, attribute, value). Migration `b3c5d7e9f1a2_create_cohorts` on `5b8e3a7c9d14`.
- `cohort_service.cohorts_for_user(session, email)` — `service/cohort/cohort_service.py:572`: async; loads **all** assignments, joins `CohortMember` by email (keeps only `effective_status == Ready`; Creating older than `COHORT_CREATION_TIMEOUT_MINUTES` reads Failed, :76), then the user's `UserEnrichment` row by lower(email) and emits one predefined cohort per non-blank value of `COHORT_ATTRIBUTES = ("country","job_title","primary_skill","job_title_group")`. `models` is `None` when no assignment. Used by the admin "user lookup" route.
- `set_models` (:512) stores **deployment names** (via `_catalog_entry`), rejects empty list; `clear_models` (:540) deletes the assignment; `delete_cohort` (:546) deletes cohort, members, assignment in one transaction; predefined delete rejected.
- `UserEnrichment` — `rest_api/models/user_management.py:123` (on main): PK `email`, `user_id` indexed, synced by external `codemie-epam-sync`.

### Decisions Already in the Code
- None vs empty list: None = unrestricted, `[]` = deny-all (`model_availability_service.py:168-172`, `llm_service.py:1282-1283`). Cohort side stores no row for "no list" and rejects empty (`set_models`/`_deployment_names`) *[19240]*.
- User override replaces the project list rather than intersecting (`model_availability_service.py:286-296`, reason: EPMCDME-15082 review).
- Execution paths substitute (fallback) instead of refusing; only asset creation and toolkit checks refuse (`check`, `user_override_allows_model`).
- Enforcement path is synchronous with per-request caching via contextvar (`service/llm/user_override_cache.py`, scope opened in `rest_api/main.py:1854`); cohort service is async `AsyncSession` *[19240]*.
- Enforcement keys on `user_id`; cohort membership is keyed on `email` (stored lower-case) *[19240]*; `UserEnrichment` carries both.
- Feature flags `projectModelOverride` / `userModelOverride` gate the existing layers (`config/customer/customer-config.yaml:278-288`, both `enabled: false`).
- Cohort models stored as deployment names; matching convention is `model_aliases` / `model_in_override`.

### Task Statements Checked Against the Code
- "Enforced from project list and per-(user, project) override; no platform-wide or group layer" — holds (`ProjectModelPolicy`, `resolve_user_override_model`); platform-disabled models are a separate check (`is_disabled_for_execution`).
- "Enforcement sits on every model call path" — partly contradicted: `enforce_allowed_model` is a no-op when `project` is None, which is how most node/summary/datasource calls invoke `get_llm_by_credentials`; nodes rely on earlier `resolve_*` calls.
- "Picker is project-scoped only" — holds (`get_allowed_chat_models`, `llm_models.py:43`).
- "No list vs empty list" — holds (above).
- "Predefined membership from enrichment + stored custom membership" — holds on 19240 branch (`cohorts_for_user`); not present on this branch.
- AC1 "request is refused" — differs from current execution behaviour, which substitutes a fallback model (`ProjectModelPolicy.choose`, override fallback tiers).
- "Existing mechanism kept: project and per-user lists" — keeps `ProjectModelPolicy` and `resolve_user_override_model` in place (consumers listed in Purpose A/B). How the cohort layer composes with an override that *replaces* the project list is not stated.
- AC5 "platform restriction" — unverified: no platform allowed-models list exists; closest are `is_disabled_for_execution` and LiteLLM per-user models.
- Depends on cohorts-cohort-api — holds: code is only on unmerged `EPMCDME-19240_cohort-api`.

### Consumers of Changed Contracts
- `enforce_allowed_model` → `dependecies.py:396` only (but 44 `get_llm_by_credentials` callers transitively).
- `ProjectModelPolicy` / `resolve_user_override_model` / `get_allowed_chat_models` → listed under Purposes A/B.
- `cohorts_for_user` return shape (`UserCohortItem.models: list | None`) → admin cohorts router *[19240]*.

### Architecture and Layers Affected
Service (`service/llm/model_availability_service.py`, `service/llm_service/llm_service.py`), core dependency (`core/dependecies.py`), workflow nodes (`workflows/nodes/*`), agent (`agents/assistant_agent.py`), REST routers (`llm_models.py`, `assistant/catalog.py`, `assistant/management.py`), repository/service of cohorts *[19240]*, enterprise LiteLLM.

### Integration Points
`UserEnrichment` filled by external `codemie-epam-sync`; LiteLLM proxy (`enterprise/litellm`); customer-config feature flags.

### Patterns and Conventions
Module-singleton repositories (`cohort_repository`, `user_enrichment_repository`); contextvar request cache for per-request lookups; metrics via `BaseMonitoringService.send_count_metric`; structured `key=value` logging.

---

## 3. Documentation Findings

### Guides and Architecture Docs
No `.ai-run/guides/` file covers model allowed-lists, overrides or enrichment (grep for `allowed_models`, `userModelOverride`, `enrichment`). Relevant general guides: `.ai-run/guides/architecture/service-layer-patterns.md`, `.ai-run/guides/data/database-patterns.md`.

### Architectural Decisions
Recorded in docstrings: override-replaces-whitelist (EPMCDME-15082), disabled model skips a tier, request override cache rationale (`user_override_cache.py` header). Cohort design notes: `docs/superpowers/tasks/2026-12-18-cohorts-cohort-api/mr-body.md`.

### Derived Conventions
Enforcement helpers return a resolved model name (substitution) or raise `ModelNotWhitelistedException` (refusal); feature gated by `customer_config.is_feature_enabled`.

---

## 4. Testing Landscape

### Existing Coverage
`tests/codemie/service/llm/test_project_model_policy.py`, `test_model_availability_service.py`, `test_user_override_cache.py`, `test_disabled_model_fallback.py`; `tests/codemie/core/test_dependecies.py`; `tests/codemie/workflows/test_nodes_user_model_override.py`, `workflows/nodes/test_model_selection.py`; `tests/codemie/service/test_user_override_wiring.py`, `assistant/test_model_resolution_chain.py`, `test_llm_service.py`; `tests/codemie/rest_api/routers/test_llm_models.py`, `test_project_model_availability.py`, `test_assistant_execution_model_selection.py`; `tests/codemie/test_model_narrowing_integration.py`. Cohort tests only on 19240 branch (`tests/codemie/service/cohort/*`, `repository/test_cohort_repository.py`).

### Testing Framework and Patterns
pytest; unit tests patch `customer_config.is_feature_enabled`, `load_user_override`, catalog; PG-backed repository tests via `make test-pg`.

### Coverage Gaps
No tests for any cohort-aware enforcement (none exists). `cohorts_for_user` PG repository test not run locally per 19240 MR notes.

---

## 5. Configuration and Environment

### Environment Variables
`LLM_PROXY_ENABLED` (picker source). *[19240]* `COHORT_MAX_SELECTION` (10000), `COHORT_CREATION_TIMEOUT_MINUTES` (15) in `configs/config.py`.

### Configuration Files
`config/customer/customer-config.yaml:278-288` — `projectModelOverride`, `userModelOverride` (both disabled by default).

### Feature Flags and Deployment Concerns
No cohort feature flag exists on either branch. Migration ordering depends on 19240 merging first.

---

## 6. Risk Indicators

- Hard dependency on unmerged `EPMCDME-19240_cohort-api` (tables, `cohorts_for_user`, migration); this branch has none of it.
- Many call paths: 44 `get_llm_by_credentials` callers, most without `project`, so `enforce_allowed_model` alone does not cover them; nodes resolve via `BaseNode.resolve_user_override_model`/`resolve_execution_model`.
- Two behaviours coexist: substitution (execution) vs refusal (`check`); AC1 asks for refusal.
- Existing override replaces the project list; composition of cohort → override → project is not settled by code (see Task Statements).
- Sync enforcement path vs async cohort service; user_id vs email keying.
- `cohorts_for_user` reads all assignments and a join per call; enforcement runs several times per request (AC9). Existing precedent: per-request contextvar cache.
- AC5 "platform restriction" has no existing allowed-list counterpart.
- Picker (`get_allowed_chat_models`) uses override OR project branches; plus `get_allowed_router_options` and LiteLLM external-user list.
- Existing mechanisms kept in place: `ProjectModelPolicy`, user override (see Task Statements).

---

## 7. Summary for Complexity Assessment

The task touches the service layer (`model_availability_service.py`, `llm_service.py`), the core `enforce_allowed_model` dependency, workflow nodes via `BaseNode`, the assistant agent/service resolution chain, and the `llm_models` picker router. The authorization surface is wide: about a dozen resolver/policy call sites and 44 transitive `get_llm_by_credentials` callers, most of which pass no project and rely on earlier resolution.

The cohort data layer is not on this branch: it exists only on the unmerged `EPMCDME-19240_cohort-api`, which provides tables, `CohortModelAssignment` (deployment names, no row = no limit), status rules (`effective_status`) and an async `cohorts_for_user(email)` that already merges Ready custom memberships with live predefined cohorts from `UserEnrichment`. Enforcement code is synchronous, user_id-keyed and cached per request, so bridging is novel. No platform allowed-list exists for the "platform" tier.

Test coverage of the existing project/override rules is broad (policy, service, nodes, routers, integration narrowing), giving patterns to extend; nothing covers cohort enforcement. Key risks: dependency on 19240, refusal vs substitution semantics, composition with the replacing user override, per-request latency, and coverage of every call path.

---

## 8. External References

None named by the task (dependency EPMCDME-19240 checked in-repo: unmerged branch `EPMCDME-19240_cohort-api`; MR notes at `docs/superpowers/tasks/2026-12-18-cohorts-cohort-api/mr-body.md`).
