# EPMCDME-18169 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Record the project a member named on calls their personal budget pays, and make budget figures, the Overview CLI widget and the access rule decide by the customer that was billed.

**Architecture:** The readers change first, the sender last, so no commit in the branch double counts. The sender gets one new fact from the resolver: the project step a member named. Readers test `end_user` with the existing `PROJECT_PREFIX` idiom; no schema change.

**Tech Stack:** Python 3.12, SQLAlchemy/SQLModel, FastAPI, pytest, Ruff.

**Spec:** `docs/superpowers/tasks/2026-12-02-epmcdme-18169/spec.md`

## Global Constraints

- Sender and holders ship in one MR. No index, no migration, no API shape change, no codemie-ui change.
- Web never reads `routing_project` for the spend project. `end_user` never changes.
- When the default project pays, it is sent, as today. Own-key sending does not change.
- `_project_scoped_match*`, `_personal_predicate`, `_person_total_predicate`, `_personal_pot`, `elasticsearch_filter` and `SecureQueryBuilder` stay as they are.
- Tests run with the main checkout's interpreter: `PYTHONPATH=src C:/Users/KostiantynPshenychny/Documents/epm-cdme/repos/codemie/.venv/Scripts/python.exe -m pytest <files>` from the worktree root, only for the files named in the task.
- Commits: `EPMCDME-18169: <Summary>`.

## Review Focus

- A row with no `end_user` (NULL) and the caller's user id: the access rule must admit it (`NOT LIKE` on NULL is NULL). Task 3.
- One person, project and repository with both project-paid and personally paid calls: the widget splits the money, neither part is lost. Task 2.
- A ledger project name that differs only in letter case from an Elasticsearch row: it must not be priced twice. Task 4.
- A CLI probe that found the named project funded while the runtime walk did not: the named project is still sent. Task 5.
- A CLI header naming the caller's own email in other letter case: nothing is sent. Task 5.

---

### Task 1: Project holders count only project-customer rows

**Files:**
- Modify: `src/codemie/repository/spend_logs_repository.py` (`predicate_for_holder`, `_charged_a_customer`, `_personal_predicate` docstring)
- Test: `tests/codemie/repository/test_spend_logs_repository.py`, `tests/codemie/repository/test_spend_logs_holder_access_boundary.py`, `tests/codemie/service/analytics/handlers/test_budget_usage_service.py`

**Interfaces:**
- Produces: `_charged_a_project_customer() -> ColumnElement[bool]`, replacing `_charged_a_customer`.

Test-first: yes — the three holders render `end_user LIKE 'codemie:project:'...`, and a personally paid `project_scoped` row is outside the project figure.

- [ ] **Step 1: Change the pins.** `test_the_holder_drops_rows_billed_to_no_customer` and `test_the_holder_does_not_match_on_a_customer_prefix` become one test: for each holder, `"end_user LIKE 'codemie:project:' || '%'"` is in the SQL. The row test becomes `test_the_project_holder_counts_project_paid_rows_only` and expects `Decimal("1.00")`; the member test expects the same; the personal test keeps `Decimal("40.00")`.
- [ ] **Step 2: Add the budget_usage test** (AC9): `get_user_project_rows` is given a personally paid row in a project; the project row reads 0 for it and the personal row holds its amount.
- [ ] **Step 3: Run, expect failures** in the three files.
- [ ] **Step 4: Implement.** `_charged_a_project_customer()` returns `Row.end_user.startswith(PROJECT_PREFIX, autoescape=True)`. The three project holders use it. Update the `predicate_for_holder` and `_personal_predicate` docstrings: rows naming a project and charged to the person count in the personal figure only.
- [ ] **Step 5: Run, expect pass. Commit** `EPMCDME-18169: Count only project-customer rows in project budget figures`.

### Task 2: The Overview CLI widget decides by payer

**Files:**
- Modify: `src/codemie/service/spend/ledger.py` (`CliSpendRow`), `src/codemie/repository/spend_logs_repository.py` (`_cli_attribution_statement`), `src/codemie/service/usage_attribution/spend_widgets/widgets.py`, `src/codemie/service/usage_attribution/spend_widgets/caching.py` (`KEY_VERSION` to `"v5"`)
- Test: `tests/codemie/service/usage_attribution/spend_widgets/test_cli_usage.py`, the repository test covering `_cli_attribution_statement`

**Interfaces:**
- Produces: `CliSpendRow.charged: Decimal`, appended after `spend`: the part a project customer paid.

Test-first: yes — a `project_scoped` row with `charged=0` is personal in the figures.

- [ ] **Step 1: Write the widget tests.** With `form="project_scoped"`, `spend=10`, `charged=4`: the person's charged part is 4, `evidence["personal"]` grows by 6, `projects_cb` by 4, and the project entry's `spend`, `cb`, people and repos amounts are 4. With `charged=0`: no project entry.
- [ ] **Step 2: Write the statement test.** The raw and the projected statement both return `spend` and `charged`, where `charged` sums the rows whose `end_user` is a project customer, and the reconciliation remainder carries both.
- [ ] **Step 3: Run, expect failures.**
- [ ] **Step 4: Implement.** `charged = coalesce(sum(spend) filter(project customer), 0)` in the detailed selects; the projected totals use two `Aggregate`s (`spend`, and one with the same selector labelled `charged`); the reconciliation sums both and keeps a remainder when either is non-zero. No `end_user` group key: own-key customers carry a JSON value per session and would multiply the groups.
- [ ] **Step 5: Run, expect pass. Commit** `EPMCDME-18169: Decide CLI widget charges by the paying customer`.

### Task 3: Users keep seeing their own calls that no project paid for

**Files:**
- Modify: `src/codemie/repository/spend_logs_repository.py` (`access_predicate`), `src/codemie/service/spend/ledger.py` (`AccessScope` docstring)
- Test: `tests/codemie/repository/test_spend_logs_access_boundary.py`, `tests/codemie/repository/test_spend_logs_holder_access_boundary.py`

Test-first: yes — a restricted caller with no projects sees their own personally paid project row.

- [ ] **Step 1: Write row tests.** For caller ALICE: own row in a left project, personal customer: seen; `end_user` NULL: seen; `'N/A'`: seen; own project-paid row in a left project: not seen; BOB's row in the same project: not seen. All five also with no projects at all. A member still sees own project-paid rows in projects they belong to, and an admin of a project still sees everyone's. Existing tests expecting nothing for a caller with no projects change to "only their own rows no project paid for". `test_access_scope.py` is not edited (AC10).
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.** `unpaid = or_(Row.end_user.is_(None), ~Row.end_user.startswith(PROJECT_PREFIX, autoescape=True))`. Own clause: the person term AND (`plain_projects` match OR principal form OR `unpaid`). With no projects at all: the person term AND `unpaid`. Docstrings of `access_predicate` and `AccessScope` say the SQL side admits more than Elasticsearch, and why.
- [ ] **Step 4: Run, expect pass** (including `tests/codemie/service/spend` access tests). **Commit** `EPMCDME-18169: Keep a caller's own rows that no project paid for in their analytics`.

### Task 4: "Total Spent by Project" lists projects with ledger money only

**Files:**
- Modify: `src/codemie/repository/spend_logs_repository.py`, `src/codemie/service/spend/ledger.py`, `src/codemie/enterprise/litellm/spend_ledger.py`, `src/codemie/service/spend/{cutover,default_ledger,legacy_ledger,ledger_registry,spend_service}.py`, `src/codemie/service/analytics/handlers/project_handler.py`
- Test: `tests/codemie/service/analytics/handlers/test_project_handler.py`, the ledger and repository tests beside the changed modules

**Interfaces:**
- Produces: `project_names(period: TimeRange, *, access: AccessScope | None, report_filter: ReportFilter | None) -> tuple[str, ...] | None` on `SpendLedger` and `spend_service`; `None` when unavailable. Repository: `project_names(session, period, access, report_filter) -> tuple[str, ...]`.

Test-first: yes — a project returned by `spend_service.project_names` and absent from Elasticsearch appears in the table with its figure.

- [ ] **Step 1: Write handler tests** (patching `spend_service`): an added project is priced, ordered, counted in the total and paged with the rest; an exact zero is dropped; it appears when Elasticsearch returns no rows; a name equal to a row, ignoring letter case, adds nothing; a window wholly below the floor, or with `client_source`, never asks; in a crossing window the added row is labelled incomplete; a `None` or failed listing leaves the rows as they were.
- [ ] **Step 2: Write port tests.** The PostgreSQL ledger asks only for the admitted period and passes `access` and `report_filter`; the cutover ledger asks the current half only; the other ledgers return `None`; a raising ledger makes `spend_service.project_names` return `None`.
- [ ] **Step 3: Run, expect failures.**
- [ ] **Step 4: Implement.** The repository reads distinct `attr_project` through `ReadShape(group_by=("attr_project",))` with `Row.attr_project.is_not(None)`, narrowed by access and filter. The enricher adds a candidate row per new name (no pre-floor money) before `_money_by_project`, only when `split_at_floor(period, pre_floor)` has a part at or above the floor. Comparison with existing rows is case-insensitive (`same_project_name`): pricing a case variant of a personal project would count its owner's pot twice.
- [ ] **Step 5: Run, expect pass. Commit** `EPMCDME-18169: List projects with ledger money only in Total Spent by Project`.

### Task 5: Send the named project when the personal budget pays

**Files:**
- Modify: `src/codemie/service/budget/attribution_resolver.py`, `src/codemie/rest_api/models/settings.py` (`LiteLLMContext`), `src/codemie/service/llm_service/utils.py` (`_context_from_decision`), `src/codemie/enterprise/litellm/proxy_router.py`, `src/codemie/enterprise/litellm/llm_factory.py` (`_project_in_context`), `src/codemie/service/spend/spend_logs_metadata.py` (docstring), `.ai-run/guides/integration/budget-attribution.md`
- Test: `tests/codemie/service/budget/test_attribution_resolver.py`, `tests/enterprise/litellm/test_cli_attribution_chain.py`, `tests/enterprise/litellm/test_spend_logs_metadata_transport.py`, `tests/enterprise/litellm/test_llm_factory.py`, `tests/codemie/service/llm_service/test_utils_litellm_context.py`

**Interfaces:**
- Produces: `AttributionDecision.target_named: bool = False` and property `named_project -> str | None` (the first candidate when `target_named`, else None); `LiteLLMContext.named_project: str | None = None`.

Test-first: yes — a member's CLI call in X paid personally sends `codemie_project = X`.

- [ ] **Step 1: Write resolver tests.** Named: member CLI header, member asset. Not named: no header, non-member header, no asset, marketplace asset, own personal project, non-member asset. `named_project` is None when the target is personal, also in another letter case.
- [ ] **Step 2: Write CLI tests** at the header boundary: X named and unfunded, D unfunded: X; D named and unfunded: D; X named, probe funded and runtime None: X; D pays: D; no header and D unfunded: nothing; non-member admin header: nothing; own email header in another case: nothing; bypass unchanged. Invert the tests that pin today's empty value for a named project.
- [ ] **Step 3: Write web tests** through `_spend_attribution_values` after `_configure_direct_runtime_overrides`: the same table, for chat, embeddings and STT; `routing_project` set to another project is ignored; own credentials unchanged; a context rebuilt by `restore_built_payer` keeps `named_project`.
- [ ] **Step 4: Run, expect failures.**
- [ ] **Step 5: Implement.** The resolver sets `target_named = target is not None`. CLI personal branch: `request_info[SPEND_ATTRIBUTION_PROJECT] = decision.named_project`. Web: when `budget_fallback_kind` is `FallbackKind.PERSONAL`, the project is `named_project` (equal to `budget_fallback_from` there), else `current_project`; the username/email checks stay.
- [ ] **Step 6: Update the docs.** `spend_logs_metadata.py`: the project that paid, or the project a member named when the personal budget paid; the payer is `end_user`. Guide: the payer/origin split, the no-project case, the own-key effect on the widget. Docstrings in `proxy_router.py` and `llm_factory.py` that state the old rule.
- [ ] **Step 7: Run, expect pass. Commit** `EPMCDME-18169: Send the named project when the personal budget pays`.
