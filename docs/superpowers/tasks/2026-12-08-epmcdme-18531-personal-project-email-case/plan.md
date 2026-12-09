# Personal-project email case fix (EPMCDME-18531) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox (`- [ ]`) syntax.

**Goal:** The assistant list's personal-project rule recognises the user's personal project when the filter and the stored email differ only in letter case, without erroring on non-text filter values.

**Architecture:** One private method, `AssistantRepository._personal_project_grant_condition`, decides the rule for both list variants (`_apply_custom_filters` for visible-to-me, `_build_project_with_marketplace_query` for with-marketplace). Replace its case-sensitive membership check with the shared `same_project_name` helper, guarded by `isinstance(str)` per element.

**Tech Stack:** Python, SQLModel/SQLAlchemy, pytest (mock-based).

**Spec:** none (inline requirements, Jira EPMCDME-18531); research in `technical-analysis.md` next to this file.

Commit per task using the repository's existing convention. No code comments, no docs pages.

## Global Constraints

- Do not change `same_project_name` (`src/codemie/rest_api/security/user.py:31-37`), stored emails, project names, or the exact matching on `Assistant.project` / `AssistantFilter` (NG1, NG2, D1).
- No parity fixtures (NG3). No real-Postgres tests; tests stay mock-based and count `"from permissions"` subqueries in rendered SQL, extending `TestPersonalProjectShowsNamedGrants`.

## Acceptance criteria

- AC1: mixed-case email vs personal project name, visible-to-me list filtered by the personal project includes the by-name shared non-marketplace assistant.
- AC2: same for the list including marketplace assistants.
- AC3: assistants created in the personal project are listed as before.
- AC4: same-casing user: result unchanged.
- AC5: filtering by another user's personal project, in any casing, adds no shared assistants.
- AC6: non-text project filter value (int, dict, truthy non-str, list with non-str items): no error, no shared assistants added, rest of list as before; mixed lists decide per element (a matching str grants, non-str ignored).
- AC7: regression tests for AC1, AC2, AC5 with mixed-case names that fail if the case-sensitive comparison returns; AC6 covered; AC4 stays green.

## Review Focus

- Mixed list `[<case-variant email>, 5]`: grant is still added (per-element decision).
- List of only non-str items `[5, {"a": 1}]`: no grant, no exception.
- Falsy non-str (`None`, `0`, `""`, missing `project` key): no grant, as today.
- Filter that differs from the email by more than case (e.g. `other@example.com`): no grant in any casing.

## Task 1: Case-insensitive personal-project match

**Files:**
- Modify: `src/codemie/service/assistant/assistant_repository.py:30` (import) and `:632` (check)
- Test: `tests/codemie/service/assistant/test_assistant_repository.py` (class `TestPersonalProjectShowsNamedGrants`, ends near line 993)

**Interfaces:**
- Consumes: `same_project_name(a, b) -> bool` from `codemie.rest_api.security.user` (add to the existing `User` import on line 30).
- Produces: unchanged signature `_personal_project_grant_condition(self, user: User, filters: Dict[str, Any] | None)`; returns None or the grant `and_(...)` as today.

**Test-first:** yes — mixed-case user (`user.email = "Recipient@Example.com"`, filter `"recipient@example.com"`) currently yields the same grant-subquery count as another project, so the "+1 grant" assertion fails (RED).

- [ ] **Step 1: Write failing tests** in the existing class, reusing `_grant_subqueries`, `_visible_query_sql` and the `user` fixture. Set `user.email = "Recipient@Example.com"` inside each new test; filter values use `self.EMAIL` (lower case) and its upper-case form.
  - `test_mixed_case_email_adds_grant_branch_in_marketplace_variant` (AC2), parametrized over `"recipient@example.com"`, `"RECIPIENT@EXAMPLE.COM"` and `["recipient@example.com", "DEMO_PROJECT"]`: `_build_project_with_marketplace_query` grant count equals the `"DEMO_PROJECT"` count + 1.
  - `test_mixed_case_email_adds_grant_branch_in_visible_variant` (AC1), same parameters, patched `Session` as in `test_visible_to_user_relaxes_only_personal_project_filter`: count equals the `"DEMO_PROJECT"` count + 1.
  - `test_personal_project_assistants_still_listed_with_mixed_case` (AC3): in both variants the project predicate for the filter value is still present (marketplace: `str(query.whereclause).count("assistants.project = ")` not lower than for `"DEMO_PROJECT"`; visible: rendered SQL contains `assistants.project in`).
  - `test_other_users_personal_project_adds_no_grant_in_any_casing` (AC5), parametrized over `"other@example.com"`, `"OTHER@example.com"`, `"Other@Example.COM"`, and a list of them: grant count equals the `"DEMO_PROJECT"` count in both variants.
  - AC4 is covered by the existing same-case tests; do not modify them.
- [ ] **Step 2: Run** `poetry run pytest tests/codemie/service/assistant/test_assistant_repository.py -k TestPersonalProjectShowsNamedGrants -v`. Expected: the AC1/AC2 tests FAIL, AC3/AC5 and existing tests pass.
- [ ] **Step 3: Implement** at `assistant_repository.py:632`: keep the `not user.email` early return; return None unless `any(same_project_name(value, user.email) for value in self._project_filter_values(filters))`. Import `same_project_name` alongside `User` at line 30. Leave `_project_filter_values` and the `Assistant.project.in_` line (`:615`) untouched.
- [ ] **Step 4: Re-run** the Step 2 command. Expected: all PASS.

## Task 2: Guard non-text filter values

**Files:**
- Modify: `src/codemie/service/assistant/assistant_repository.py:632`
- Test: `tests/codemie/service/assistant/test_assistant_repository.py` (same class)

**Interfaces:**
- Consumes: Task 1's `any(same_project_name(...))` expression.
- Produces: same method signature; non-str elements are skipped, never passed to `same_project_name`.

**Test-first:** yes — `_personal_project_grant_condition(user, {"project": 5})` currently raises `AttributeError` from `same_project_name` (`int.casefold`), so the no-error assertion fails (RED).

- [ ] **Step 1: Write failing tests** in the same class.
  - `test_non_text_project_filter_adds_no_grant_and_raises_nothing` (AC6), parametrized over `5`, `{"a": 1}`, `[5]`, `[5, {"a": 1}]`, `["DEMO_PROJECT", 7]`, `None`, `0`, `""`: `_personal_project_grant_condition(user, {"project": value})` is None.
  - `test_missing_project_key_adds_no_grant`: filters `{}` and `None` return None.
  - `test_mixed_list_matching_str_still_grants`: `{"project": ["RECIPIENT@example.com", 5, {"a": 1}]}` returns a non-None condition whose `_grant_subqueries` is 1.
  - `test_non_text_filter_does_not_break_list_variants`: for values `5` and `[5]`, `_build_project_with_marketplace_query` and the patched-`Session` visible query complete with the same grant count as `"DEMO_PROJECT"`. If the unchanged path (`Assistant.project.in_` / `AssistantFilter`) rejects a value on its own, keep that value at the condition level only (D6).
- [ ] **Step 2: Run** the Task 1 command. Expected: the non-text tests with truthy non-str values FAIL with `AttributeError`.
- [ ] **Step 3: Implement** at the same expression: add `isinstance(value, str) and` before the `same_project_name(...)` call inside the `any(...)` generator.
- [ ] **Step 4: Run** the Task 1 command, then `poetry run pytest tests/codemie/service/assistant tests/codemie/rest_api/security/test_user.py -q`. Expected: all PASS.

## Negative-constraint pass

- No comments / no docs pages: no task adds either.
- NG1/D1: `Assistant.project.in_` (`:615`), `AssistantFilter` and `_project_filter_values` are not modified (Global Constraints, Task 1 Step 3).
- NG2: no data, email or project-name changes; no migration.
- NG3: no parity fixtures; tests are mock-based only.
- D2: `same_project_name` is reused, not modified or reimplemented.
- D4/D6: Task 2 skips non-str elements; the rest of the list path is untouched.
- No git operations beyond the per-task commit the flow performs.
