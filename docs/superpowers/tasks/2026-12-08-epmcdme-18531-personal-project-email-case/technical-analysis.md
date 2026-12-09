# Technical Research

**Task**: assistant list personal-project filter email case-insensitive
**Generated**: 2026-12-08
**Research path**: filesystem

---

## 1. Original Context

[G0] L47: the personal-project filter of the assistant list misses shared assistants when the email casing differs (ticket EPMCDME-18531, "implement fix")

Context:
* The assistant list has a personal-project rule: when a user filters by their personal project, the list also shows each non-marketplace assistant shared with them by name, whatever project it lives in. It applies in the "visible to me" list and in the list that also includes marketplace assistants.
* The rule decides "this filter is my personal project" by comparing the filter value with the user's stored email, and the comparison is case-sensitive.
* The stored email takes the casing the identity provider sends at each login. The personal project keeps the casing it got at creation and is never renamed. The two can therefore differ only in letter case.
* The platform already has a shared rule for this situation: a project name is compared with an email ignoring case. Default-project resolution and budget routing were fixed with it earlier (EPMCDME-16566, EPMCDME-16625). The assistant list rule was added later and does not use it.
* The access control parity checks will record today's assistant list as the expected behaviour, so the defect must be fixed before they are recorded.

Story: As a user whose personal project name and login email differ in letter case, I want the assistants shared with me by name to appear when I filter the assistant list by my personal project so that I find them where the product says they are, whatever casing the identity provider sends.

Acceptance Criteria:
* AC1: Given a user whose stored email differs from their personal project name only in letter case, and a non-marketplace assistant in another project shared with them by name, when they list the assistants visible to them filtered by their personal project (the name as the project list shows it), then the shared assistant is in the result.
* AC2: Given the same user and shared assistant, when they list assistants including marketplace ones, filtered by their personal project, then the shared assistant is in the result.
* AC3: Given the same user, when they filter by their personal project, then the assistants created in their personal project are listed as today.
* AC4: Given a user whose stored email and personal project name have the same casing, when they filter by their personal project, then the result is the same as before the fix.
* AC5 (negative): Given a user with assistants shared to them by name, when they filter by another user's personal project, in any casing, then none of the assistants shared with them are added to the result.
* AC6 (negative): Given a request whose project filter value is not text, when the assistant list runs, then the personal-project rule raises no error and adds no shared assistants, and the rest of the list responds as it did before the fix.
* AC7: Automated regression tests cover AC1, AC2 and AC5 with mixed-case email and project names, and fail if the case-sensitive comparison returns.

Out of scope: NG1 matching the project filter to assistants' own project name ignoring case; NG2 changing stored emails/renaming projects/migration; NG3 recording parity fixtures.

Decisions: D1 personal-project rule only (no mirror case). D2 use the platform's existing rule for project names vs emails (equal ignoring case), consistent with default-project resolution and budget routing (EPMCDME-16566, EPMCDME-16625). D3 fix lands on main. D4 non-text project filter value -> no match, no error (AC6; the new comparison could fail on such a value where today's check does not). D6 AC6 applies only to the personal-project rule; rest of list keeps today's behaviour. D7 later parity fixtures filter by the personal project name as the project list shows it.

Open questions: none.

Repo guidance: load .ai-run/guides/ P0 guides as AGENTS.md directs (Database / Architecture / API as relevant). Find the existing shared case-insensitive project-name-vs-email helper and the assistant list personal-project rule (including both list variants, 'visible to me' and 'with marketplace').

---

## 2. Codebase Findings

### Existing Implementations

**Purpose A: decide "this project filter is my personal project" for the assistant list**
- `src/codemie/service/assistant/assistant_repository.py:626-634` `AssistantRepository._personal_project_grant_condition(user, filters)`: returns None when `not user.email` or `user.email not in self._project_filter_values(filters)` (line 632, exact, case-sensitive list membership). Otherwise returns `and_(Assistant.is_global == False, self._per_user_grant_condition(user))`, i.e. non-global assistants granted to the user by name. This is the only place the rule decides.
- `assistant_repository.py:621-624` `_project_filter_values(filters)`: returns `filters["project"]` if it is a list, else `[filters["project"]]` (so a missing key gives `[None]`; a str, int, dict or list element of any JSON type is passed through unchanged).
- Consumers of `_personal_project_grant_condition` (searched whole `src/` and `tests/`; no other caller):
  - `assistant_repository.py:609-619` `_apply_custom_filters`, used by `query()` (line 191) for every scope except `PROJECT_WITH_MARKETPLACE`. The grant is applied only when `scope == VISIBLE_TO_USER` ("visible to me" variant). When not None: `where(or_(Assistant.project.in_(<filter values>), personal_grant))`, then the `project` key is dropped from the filters passed to `AssistantFilter.add_sql_filters`.
  - `assistant_repository.py:676-728` `_build_project_with_marketplace_query` ("with marketplace" variant, scope `PROJECT_WITH_MARKETPLACE`): when not None, adds a third OR branch `AssistantFilter.add_sql_filters(select(Assistant).where(personal_grant), raw_filters=marketplace_filters)` (filters without `project`).
- `assistant_repository.py:603-613` `_per_user_grant_condition(user)`: `Assistant.id.in_(granted_ids_statement(ASSISTANT, literal(user.id)))`; `false()` for external users. This is the "shared by name" predicate; it is user-id based and not touched by the email casing.

**Purpose B: compare a project name with an email ignoring case (the platform's shared rule)**
- `src/codemie/rest_api/security/user.py:31-37` `same_project_name(a, b)`: `bool(a) and bool(b) and a.casefold() == b.casefold()`. Docstring cites EPMCDME-16566 / EPMCDME-16625. Behaviour on non-str: `None`, `""`, `0`, `[]`, `{}` return False; any truthy non-str (int, non-empty dict/list) raises `AttributeError` on `.casefold()`. This is the exact failure D4 refers to.
- Other users of `same_project_name`: `enterprise/litellm/credentials.py:228`, `enterprise/litellm/proxy_router.py:810`, `enterprise/litellm/llm_factory.py:756-759,863-864`, `service/llm_service/utils.py:157`, `service/user/authentication_service.py:379` (called as `security_user.same_project_name(m.project_name, email)`), `service/project/personal_project_service.py:137`, `service/budget/attribution_resolver.py:92,109,123`, and in `user.py` itself `_pick_member` (line 46). All pass names that are str or None.
- Divergent case-insensitive spellings of the same idea, not using the helper: `service/user/idp_sync_service.py:358` (`project_name.casefold() == user.email.casefold()`), `idp_sync_service.py:392` and `repository/application_repository.py:502` (`func.lower(...) == x.lower()`), `repository/user_repository.py:127,450,609,672,697`.
- `User.email` is the stored email (casing as the IdP sent at last login, per task). Importing `same_project_name` from `codemie.rest_api.security.user` into `assistant_repository.py`: `User` is already imported there (type use); I did not trace whether the module already imports from `security.user` at runtime.

**Other touched code**
- `src/codemie/rest_api/routers/assistant/catalog.py:98-155` `GET /assistants`: `filters: str` is `json.loads`-ed into `parsed_filters` with no per-key type validation (only `mcp_config_ids` is normalised). So `project` can arrive as any JSON type; this is how AC6's non-text value reaches the repository. Scope comes from the `scope` query param.
- `src/codemie/service/conversation_service.py:2458` calls `query(scope=VISIBLE_TO_USER, filters={'search': query})` (no project key; rule yields None).
- `src/codemie/service/filter/filter_services.py:121-127` `AssistantFilter` `project` config uses `compose_term_filter` (exact match; relates to NG1).

### Decisions Already in the Code
- Convention: a project name is never compared to an email exactly; `same_project_name` is the single named helper for it (`user.py:31-37`, docstring states this). The assistant list rule at `assistant_repository.py:632` is the exception.
- The personal-grant branch is scoped: `VISIBLE_TO_USER` only in `_apply_custom_filters` (line 611); `PROJECT_WITH_MARKETPLACE` always via its own builder; `ALL`/`CREATED_BY_USER`/`MARKETPLACE` get none. Reason: none recorded beyond comments "Assistants shared by name also show under the recipient's personal project".
- Project filter matching against `Assistant.project` is exact SQL equality / `IN` (lines 615, `AssistantFilter`), not case-insensitive. Reason: none found. Task NG1 keeps it.
- Non-matching/None path returns None and leaves the list untouched; no exception handling around the filter values.
- External users get `false()` for named grants (`_per_user_grant_condition`), so no grant branch is built (the SQL branch is still generated but is `false`).

### Task Statements Checked Against the Code
- "rule compares the filter value with the user's stored email, case-sensitive": holds (`assistant_repository.py:632`, `user.email not in [...]`).
- "applies in the visible-to-me list and in the list that also includes marketplace": holds (`_apply_custom_filters:609-617`, `_build_project_with_marketplace_query:719-728`); no third variant calls it.
- "platform already has a shared rule ... project name vs email ignoring case": holds (`user.py:31` `same_project_name`).
- "default-project resolution and budget routing use it (EPMCDME-16566/16625)": holds (`resolve_default_project`/`_pick_member` in `user.py`; `attribution_resolver.py`, `llm_factory.py`, `proxy_router.py`).
- "assistant list rule does not use it": holds (no import in `assistant_repository.py` of `same_project_name`; grep over `src`).
- D4 "the new comparison could fail on a non-text value where today's check does not": holds for `same_project_name` (raises `AttributeError` on truthy non-str); today's `in` check does not raise.
- D6 "rest of list keeps today's behaviour": the non-text value also reaches `AssistantFilter.add_sql_filters` and `Assistant.project.in_` in the unchanged path; that path is not touched by the personal rule.
- AC3/AC4 "created in personal project listed as today": in the visible variant that comes from `Assistant.project.in_(filter values)` (exact) in `_apply_custom_filters:615`; in the marketplace variant from `non_global_base_condition` with `Assistant.project == project` (`_get_non_global_base_condition:663-669`). Both are exact equality on the filter value as given, so a filter carrying the project name as listed matches the stored project name (NG1 stays).
- "stored email casing / personal project never renamed": unverified here (IdP behaviour); `personal_project_service.py:137` shows a rename guard using `same_project_name(old_email, new_email)`.
- "access control parity checks will record the list": unverified, outside the code reviewed (not searched for fixtures; NG3).

### Consumers of Changed Contracts
- The contract changed is the decision inside `_personal_project_grant_condition` (private, no signature change implied). Callers: only the two above (searched `_personal_project_grant_condition`, `personal_grant`, `_project_filter_values` over `src` and `tests`). `_project_filter_values` is also used in `_apply_custom_filters:615`, where it feeds `Assistant.project.in_`.
- Tests referencing the method directly: `tests/codemie/service/assistant/test_assistant_repository.py:993` (`user.email = ""` returns None).
- If `same_project_name` itself were changed, it has the 11 consumers listed above; the task (D2) names it as reused, not changed.

### Architecture and Layers Affected
- Service-layer repository: `src/codemie/service/assistant/assistant_repository.py` (builds SQLAlchemy/SQLModel conditions).
- Shared security helper (read-only reuse): `src/codemie/rest_api/security/user.py`.
- REST layer only as the entry of the filter value (`catalog.py:128`).

### Integration Points
- `User` -> `AssistantRepository` -> `named_grant_service.granted_ids_statement` (Permission table subquery; `"from permissions"` shows in the rendered SQL).
- PostgreSQL via `Session(Assistant.get_engine())`.

### Patterns and Conventions
- Private `_condition` helpers returning SQL expressions or None; `or_`/`and_` composition; `# noqa` on `== False` comparisons.
- No code comments added by the user's preference (memory); style of surrounding code uses short docstrings.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/` present (data/repository-patterns.md, architecture/layered-architecture.md, testing/testing-patterns.md etc.). Guides were consulted for the testing conventions; no guide specifically covers the assistant list personal-project rule.
- `docs/superpowers/tasks/` holds prior task dirs; this run dir contains only local state files.

### Architectural Decisions
- `user.py:32-35` docstring is the recorded decision: a project name must never be compared to an email exactly (EPMCDME-16566, EPMCDME-16625). No ADR for the assistant list rule.

### Derived Conventions
- Repository helpers stay private and are tested through the builders/`query()` with a mocked `Session` and SQL-string inspection.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/assistant/test_assistant_repository.py:915-994` `TestPersonalProjectShowsNamedGrants`: fixture `user` (MagicMock, `EMAIL = "recipient@example.com"`, `project_names`, `id`); tests count `"from permissions"` occurrences in rendered SQL for personal vs other project, for `_build_project_with_marketplace_query` (str and list filter), `query(VISIBLE_TO_USER)` via patched `Session`, external user (0 grants), empty-email returns None, and the other-filters (created_by) interplay. All use a project value identical in casing to the email; none cover mixed case, another user's personal project, or non-text filter values.
- `tests/codemie/rest_api/security/test_user.py` references `same_project_name`.

### Testing Framework and Patterns
- pytest, mock-based (`MagicMock`, `patch("codemie.service.assistant.assistant_repository.Session")`), no real database in this area (consistent with memory note "tests match area style"). `pytest.ini` sets `ENV=local` (every `User` is admin unless pinned; here the fixture is a MagicMock with `is_admin=False`).

### Coverage Gaps
- No existing test for mixed-case email vs project filter, for other-user personal project in any casing, or for non-str filter values (`int`, `dict`, nested list) through either list variant.

---

## 5. Configuration and Environment

### Environment Variables
- None found for this area (no flags or env reads in the touched functions).

### Configuration Files
- `config.EXTERNAL_USER_ALLOWED_PROJECTS` used in the marketplace condition (not part of the personal rule).

### Feature Flags and Deployment Concerns
- None found. No migration involved (NG2).

---

## 6. Risk Indicators

- Speculative: reusing `same_project_name` as-is on each filter value raises `AttributeError` for truthy non-str values (`user.py:36`); D4/AC6 require a guard, since `_project_filter_values` passes list elements and scalars unchanged (`assistant_repository.py:621-624`).
- Speculative: list-valued filters may mix a matching str with non-str items; behaviour for that combination is not stated by AC6 (rule must decide per element or per value).
- Speculative: the personal rule feeds two call sites; a fix in `_personal_project_grant_condition` changes both, but in the visible variant `Assistant.project.in_(values)` (`:615`) stays exact, so AC3 relies on the filter carrying the name as stored (D7).
- Existing tests count `"from permissions"` in SQL, which cannot distinguish a case-insensitive from a case-sensitive match on the string side; new tests need mixed-case inputs to fail on regression (AC7). Existing same-case test at `:977-982` must keep passing (AC4).
- Statement D2 keeps the divergent case-insensitive spellings (`idp_sync_service.py:358`, `func.lower` sites) in place; they stay as they are (see Existing Implementations, Purpose B).
- `catalog.py:128` does not validate `project` type, so AC6 inputs are reachable through the public API; also any non-dict JSON `filters` value breaks earlier in `query()` today (pre-existing, outside the task).

---

## 7. Summary for Complexity Assessment

The change sits in one private method of the service-layer repository, `AssistantRepository._personal_project_grant_condition` (`assistant_repository.py:626-634`), whose single case-sensitive check (`user.email not in values`, line 632) feeds both list variants (`_apply_custom_filters` for visible-to-me, `_build_project_with_marketplace_query` for with-marketplace). The shared helper `same_project_name` already exists in `codemie/rest_api/security/user.py:31` and is used in 11 places for the same purpose. No schema, config, router or migration surface is involved in what exists today.

The one technical wrinkle is that the helper raises on truthy non-str inputs, while the filter value is arbitrary JSON from `catalog.py:128`; today's `in` check does not raise. The remainder of the list (exact `Assistant.project` matching and `AssistantFilter`) is explicitly kept as is.

Test posture: a mock-based class `TestPersonalProjectShowsNamedGrants` (`tests/codemie/service/assistant/test_assistant_repository.py:915`) covers the rule with same-case values only, by counting permission subqueries in rendered SQL; there is no mixed-case, other-user or non-text coverage. Key risks are the non-text guard, list-valued filters, and writing tests that fail on a return of the case-sensitive comparison.

---

## 8. External References

None named by the task (EPMCDME-16566 and EPMCDME-16625 are cited only as ticket ids; their effect is visible in `user.py:31-37` and the callers listed in Section 2).
