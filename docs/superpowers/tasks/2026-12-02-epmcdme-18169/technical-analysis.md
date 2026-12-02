# Technical Research

**Task**: litellm spend-metadata spend-ledger usage-attribution
**Generated**: 2026-12-02
**Research path**: filesystem

---

## 1. Original Context

User request: "lets implement then. all parts: codemie-ui and codemie backend. go on. work in a worktree"

Ticket EPMCDME-18169 "Send codemie_project as the request's project on personal-budget calls; budget readers decide by end_user":

Context
Every LiteLLM ledger row (litellm_spend_logs) should record two separate facts:
* Where the request was made: attr_project, filled from codemie_project in x-litellm-spend-logs-metadata. Analytics reads this.
* Which budget paid: end_user. A codemie:project: customer means a project budget paid; the username means the personal budget paid. Budget figures read this.

On EPMCDME-13429 the CLI sent the request's project even when the personal budget paid, so analytics showed the origin project. But the project budget holders checked only project + category, not who paid, so the call was counted in both the personal budget and the project's current_spending (EPMCDME-16989 repro: pr-700 ledger 0.004378 -> 0.006716 while its LiteLLM key stayed at 0.004378). EPMCDME-16989 fixed it at the sender by no longer sending codemie_project on personal fallback, which also dropped the origin. The web path never sent it.

The chargeback job (codemie-chargeback, spend_service.py _paid_from_personal_budget) already labels rows personal_in_project when attr_form=project_scoped, attr_source=explicit and end_user lacks the codemie:project: prefix. This ticket restores those rows.

Approach: Restore the data (as on 13429) and fix the readers instead of the sender.

1. Send the project when the personal budget pays
* CLI: in proxy_router.py _resolve_budget_attribution_stream, the personal-fallback branch sets SPEND_ATTRIBUTION_PROJECT to the request project instead of None.
* Web: llm_factory.py _project_in_context / _spend_attribution_values use budget_fallback_from / routing_project when the personal budget pays, instead of dropping the project.
* end_user stays the personal customer (username / premium customer), unchanged.
* Default-project fallback: when the default project D pays, codemie_project stays D (the project whose member customer was charged). Otherwise the request project's figures would pick up D's charges. The original target for that case remains available only in Elasticsearch metrics (budget_fallback_from).
* Personal project (username/email) and calls with no project still send no codemie_project.

2. Budget figures decide by who paid (spend_logs_repository.py predicate_for_holder)
* ProjectHolder, ProjectMemberHolder, ProjectGroupHolder: additionally require end_user LIKE 'codemie:project:%' (PROJECT_PREFIX). _charged_a_customer alone is not enough.
* PersonalHolder (_personal_predicate) already keys on end_user: no change. PersonTotalHolder: no change.

3. CLI spend widgets on user and project pages show only the budget that paid
* widgets.py (lines ~244, 305, 310) treats form == "project_scoped" as charged to the project. Change to a payer flag.
* Add the flag to _cli_attribution_statement / CliSpendRow, e.g. grouped end_user LIKE 'codemie:project:%' AS project_paid. end_user is already a key of litellm_spend_hourly, so the projected read still works.
* A personally paid call in project X shows as personal, not as X's spend.

4. Analytics shows the origin project
* Dashboard project filters and project grouping (report_filter_predicate, grouped dimension reads) keep using attr_project: personally paid calls made in X appear under X.
* Personal filter (_personal_pot): decide and document whether "personal" means "paid personally" (switch to end_user) or "made outside a project" (keep as is).
* Access rule (access_predicate): a user must always see rows they paid for themselves (end_user = their username, within attr_user_id = their id). Otherwise an admin/maintainer non-member would lose their own personal-paid rows made in a project. Project admins will see members' personally paid calls made in their project (intended origin view).

5. Contract and docs
* spend_logs_metadata.py docstring: codemie_project is the project the request was made in; on a project-paid call it equals the charged project; payer is end_user.
* .ai-run/guides/integration/budget-attribution.md: document the payer/origin split.
* _personal_predicate docstring: update the note about pre-fix rows.

Performance: No new index or migration. Holder predicates add a filter on rows already narrowed by ix_spend_logs_project_category_time / ix_spend_hourly_project_time, and end_user is already read there and is a key of the hourly projection. Hourly key count grows slightly. The access-rule OR branch is the only change to verify with EXPLAIN ANALYZE on a production-sized month, keeping it inside the attr_user_id branch.

History: Rows written while EPMCDME-16989 was live have no project and stay as they are. Rows from 2026-11-01 until the 16989 release already carry the project and become correct once the holder change ships.

Acceptance criteria
* AC1: A CLI or web call in project X paid by the personal budget sends codemie_project = X with end_user = the personal customer; the row is project_scoped/X.
* AC2: That call counts in the user's personal budget only; X's current_spending, project-member and project-group figures are not incremented. For non-bypass traffic, a project's ledger spend matches its LiteLLM key spend.
* AC3: A call paid by the default project D carries codemie_project = D.
* AC4: CLI spend widgets on user and project pages show a personally paid call as personal, not as project spend.
* AC5: Analytics project filters/grouping show the personally paid call under X; chargeback classifies it personal_in_project.
* AC6: A user (including an admin/maintainer non-member of X) still sees their own personally paid rows made in X.
* AC7: Funded-member calls still send codemie_project and count in the project budget (regression).
* AC8: EXPLAIN ANALYZE of the access-scoped reads shows no regression versus current main.

Already found in this session (verify against this branch, do not take on trust):

1. LiteLLMContext.routing_project is the credentials project; for a shared non-marketplace asset it is the asset's project even for non-members. So web must not fall back to it when the personal budget pays; budget_fallback_from names the resolver's target (asset project for members, else the default project).
2. On the CLI, request_info[PROJECT] is already the personal project name when the personal budget pays; the resolver's target is decision.targeted_project, which is the user's default project for a non-member header (EPMCDME-16625, header ignored).
3. AccessScope returns everything() for admins/maintainers, so AC6's stated reason may not hold; the real affected case may be a user who left X.
4. The Usage Attribution widget ProjectSpend (shared-projects table and project popup), the analytics projects-spending table ("Total Cost ($)"), and the get_spending platform tool read attr_project with no payer check and are not named in the ticket. AC4 says project pages show personally paid calls as personal; check which widgets that covers.
5. Own-credentials (bypass) calls: branch EPMCDME-18165 (unmerged, not in this branch) strips the client end user, giving end_user 'N/A'. Do not implement it here; list interactions.
6. For codemie-ui, determine what (if anything) has to change: labels/tooltips/columns of the spend views affected above, tests that pin them, and types. State plainly if a UI change is needed or not and why.

---

## 2. Codebase Findings

Paths are under `codemie` `src/codemie/` unless marked `ui:` (`codemie-ui/src/`) or `tests/`. Short names: `repo` = `repository/spend_logs_repository.py`, `proxy` = `enterprise/litellm/proxy_router.py`, `factory` = `enterprise/litellm/llm_factory.py`, `widgets` = `service/usage_attribution/spend_widgets/widgets.py`, `uah` = `service/usage_attribution/handler.py`. Repositories: codemie `affected`; codemie-ui `not_affected` (see Task Statements).

### Existing Implementations

**Name the request's project on the ledger row**
- CLI: `proxy:1058-1158` `_resolve_budget_attribution_stream` writes `request_info[SPEND_ATTRIBUTION_PROJECT]` on three branches: bypass (`:1093`, request project), project runtime (`:1132`, paying step), personal fallback (`:1147`, `None`). Only reader: `proxy:441-460` `_proxy_attribution_project`, which drops an **exact-case** match of username/email.
- Web: `factory:654-674` `_project_in_context` returns `current_project` unless it equals username/`principal_email`. On personal payment `current_project` is the personal project, so nothing is sent. `factory:677-712` `_spend_attribution_values` is shared by chat (`:368`), embeddings (`:1137`) and STT (`stt_client.py:75`), each after `_configure_direct_runtime_overrides`, so it reads the context after `_record_direct_budget_attribution` (`:741-766`) set `current_project`, `budget_fallback_from` and `budget_fallback_kind`.
- The outcome both paths share: `service/budget/attribution_resolver.py:182-194` `charge_outcome`; `FallbackKind` tells personal from default-project.

**Budget figures by payer**
- `repo:275-320`: the three project holders use project + category (+ user) + `_charged_a_customer()` (`end_user NOT IN ('N/A','')`). `repo:364-395` `_personal_predicate`: explicit half on user + category + `NOT LIKE 'codemie:project:%'` + not no-customer.
- `ProjectHolder` callers: `rest_api/routers/projects/crud.py:173` and `service/project/project_spending_service.py:312` (`current_spending`; also cost-center summary via the same service), `service/analytics/handlers/member_spend_service.py:232`. `ProjectMemberHolder`: `member_spend_service.py:359` (user page's project spend), `:461` (project members). `ProjectGroupHolder`: no constructor in `src`.

**CLI money by payer**
- `repo:872-925` `_cli_attribution_statement` -> `CliSpendRow` (`service/spend/ledger.py:58`; built positionally, `repo:870`) -> `CliUsageSpend` (`widgets:182-`). `form == "project_scoped"` at `widgets:244` (charged money; project entries), `:305` (personal evidence), `:310` (`projects_cb`). Unpaid-by-project money becomes `pe`: `sh` is always 0 in `_money_inputs`.
- Port pass-throughs: `spend_ledger.py:398`, `cutover.py:393`, `default_ledger.py:659`, `legacy_ledger.py:390`, `ledger_registry.py:223`, `spend_service.py:345`.
- `WhoPaysSpend` classifies request ids from Elasticsearch: independent of `attr_project`/`attr_form`.

**Analytics by origin project**
- `repo:489-530` `report_filter_predicate`, `:547-` `composed_predicate`, `:349-361` `_personal_pot`, `:431-471` `access_predicate`; no `end_user` term in any.
- Per-project money via `service/analytics/handlers/ledger_group_spend.py:212`: `ProjectSpend` (`widgets:164`; `uah:577` table, `:962` popup), projects-spending (`project_handler.py:334-362`), projects-activity CLI cost (`:603`), CLI Insights projects (`cli/insights_handler.py:200`); `ComposedScope(project=...)`: `platform_tool.py:666`, `workflow_service.py:78`, `conversation_service.py:141`. All read `attr_project` with no payer test.

### Decisions Already in the Code
- **No prefix match on project holders.** `tests/codemie/repository/test_spend_logs_repository.py:200-202` asserts `"LIKE" not in` each project holder. Reason: 16929 `plan.md:38` (a LIKE drops stopped-budget rows, reverses the `_personal_predicate` note). Row-level pin: `test_spend_logs_holder_access_boundary.py:509-546`, project and member figure `9.00` = 1.00 funded + 8.00 `project_scoped` on the own customer.
- `_project_scoped_match` / `_match_any` carry no `end_user` (`test_spend_logs_repository.py:220`); they are shared by holders, access and report filters.
- **Sender names only the charged project** (16989): module docstring `service/spend/spend_logs_metadata.py:29`, test class `test_spend_logs_metadata_transport.py:624`; a project premium key never authenticates a personal fallback (`:742`).
- 16989 AC7: calls with no project header or naming username/email send no `codemie_project`.
- **Convention:** payer by prefix is `Row.end_user.startswith(PROJECT_PREFIX, autoescape=True)` (`repo:389`), constant `service/spend/attribution.py:52`; translates to the projection (`test_spend_projection.py:235`).
- **Per-row report filters are evaluated in Python** by `repository/grouped_rows.py:200-213`, which accepts only `=`, `IN`, `AND`, `OR`, true/false; anything else raises `UnmatchablePredicate`. `report_filter_predicate` (hence `_personal_pot`) reaches it through `spend_group_batch.py:48`. A `LIKE`/`NOT`/`NOT IN` there fails the projects and people tables.
- **`ReadShape.group_by` holds only projected column names** (`spend_projection.py:136-146`), read by `getattr(Row, name)` and `window.c[name]`; an expression such as `end_user LIKE ...` is not a group key. `end_user` itself is one; `Aggregate.selector` takes predicates. Raw and projected halves are reconciled by the same key names (`repo:910-925`). `end_user` is nullable; `NULL LIKE` is NULL.
- **Access SQL/ES twins:** `elasticsearch_filter` is pinned byte-identical to the query builder (`tests/codemie/service/spend/test_access_scope.py`); the SQL side already widens beyond it (principal form), by user id, never alias (`repo:441-449`). `AccessScope` (`ledger.py:390`) carries `user_id` and project lists, no username; with no projects it matches nothing (`repo:460-463`).
- ES names the **payer** project: personal calls are filed under the email project (`llm_proxy_monitoring_service.py:527-535`, guide). Ledger and ES agree today because both drop the origin.
- `spend_widgets/AGENTS.md:18`: change `KEY_VERSION` (`caching.py:33`, `v4`) when the cached shape changes.

### Task Statements Checked Against the Code
- Session 1 `routing_project` is the credentials project - **holds** (`service/llm_service/utils.py:56-71,324`; for non-global assets returns the asset's project without a membership test). Ticket bullet naming `routing_project` as a source - **contradicted** for non-members.
- Session 2 - **holds** (`proxy:854`; `attribution_resolver.py:133-147,205`). `decision.targeted_project` = first candidate, which may be the personal project (then `fallback_kind` is None, `BUDGET_FALLBACK_FROM` unset).
- "Calls with no project send none" vs using `budget_fallback_from`/`targeted_project` - **conflict**: with no header / no asset / marketplace asset / non-member, the target is default project D, so an unfunded D yields `budget_fallback_from = D`. `AttributionDecision` does not record whether the target was explicit; `CLI_REQUESTED_PROJECT` is popped at `proxy:837`.
- AC3 - **holds** today on both paths (`proxy:1132`; `factory:758`). AC7 sender - **holds**.
- 16989 repro user (admin non-member naming pr-700) - **changed since**: after 16625 the header is ignored and the target is D. So AC1's X for a non-member is D.
- Session 3 / AC6 reason - **contradicted**: `rest_api/security/user.py:139` sets `is_admin` for maintainers, `access_filter.py:132` -> `AccessScope.everything()`. Restricted callers losing rows: a user no longer in X (and one with no projects at all, `false()`).
- `end_user = their username` - **contradicted** in part: personal customers also include category/premium variants (`build_user_id`, `get_premium_username`; `proxy:893,980`), and `AccessScope` has no username.
- Widget lines 244/305/310 - **holds**. "On user and project pages" - **contradicted**: `CliUsageSpend` is read only by `cli_summary` (`uah:484-560`, Overview). The people table and person popup use `PeopleSpend` (person total, no payer split); the project table and popup use `ProjectSpend` (attr_project, no payer).
- Session 4 - **holds**. Section 4 "grouping keeps attr_project" and AC5 conflict with a literal AC4 for `ProjectSpend`. That UI is titled "Shared Projects Without a Budget" and shows the CLI figure with "`cli_sh` paid personally" inside it (`ui:pages/analytics/components/usage-attribution/modals/SharedProjectModal.tsx:159-169`, `tables/SharedProjectsTable.tsx:142`), i.e. origin semantics. Since 16989 the ledger CLI figure omits what `cli_sh` (Elasticsearch) reports: with no funded CLI the tile reads "No CLI usage".
- `PersonalHolder` no change - **holds**; keeps the pre-fix rows. `_personal_pot` "no project at all" - **holds** for rows made outside a project.
- AC5 grouping - **partly**: projects-spending candidate rows come from ES `attributes.project` (`project_handler.py:364-394`), where personal calls sit under the email project. X's ledger money shows only if X has an ES candidate row; `_personal_pot` shrinks by the same amount. Shared-project rows come from ES sections that include fallback, so X is listed there.
- Hourly `end_user` key, no migration - **holds** (`spend_logs_model.py:257-269`). "Key count grows slightly" - **unverified**; the only measurement is the comment's 41 in 138,876, taken for another change.
- All project-paid calls carry a project customer - **holds** (prefix itself see end): `_create_project_runtime_body_stream` requires a provider member ref (`proxy:1187`), and the provider sets it (`budget_provider_adapter.py:1604`); web rejects a runtime without it (`factory:1067-1083`). The ref's own prefix was taken from `budget_provider_adapter.py:62-77` and test fixtures; its builder was not read.
- Bypass (session 5): web - with own creds every step counts as funded (`utils.py:157`), so no fallback; CLI sends the request project (`proxy:1093`). Until 18165, `end_user` on such rows can be what the client sent (session claim, not traced here). A prefix test excludes `N/A`, empty and client-supplied non-prefixed values alike. `_personal_predicate` still counts a client-supplied username. Chargeback leaves `N/A` as `member_budget`.
- Session 6, **codemie-ui change: not needed**. No label, tooltip, column or type names the payer/origin rule this task changes; response shapes are unchanged (`CliUsageFigures` unchanged; no wire field). Views read: `SharedProjectsTable`, `SharedProjectModal`, `CliCategoriesTable`, `OverviewView`, `HowItWorksParts.tsx:28` ("charged back when the LiteLLM customer it was billed to is a project budget" - matches the payer rule), `InsightsTab.tsx:81` "Spending ranked by project", `ProjectBudgetsSection.tsx:538` "Project spend", `UserProjectSpendingTable`. Tests use fixtures (`SharedProjectModal.test.tsx:34,95`, `tables.test.tsx:47`), not backend figures. Displayed figures change; text does not.

### Consumers of Changed Contracts
- `codemie_project` meaning: uploader stores `project_scoped`/`attr_project` from it; readers are all `_project_scoped_match*` users above, `project_dimension_residue` (only parsed NULL-project rows; unaffected) and chargeback.
- `SPEND_ATTRIBUTION_PROJECT`: no reader outside `proxy`. `_project_in_context`: direct tests `test_spend_logs_metadata_transport.py:55-93,144`.
- `CliSpendRow`: constructors are `repo:870` and `test_cli_usage.py:53` (keyword). `_cli_attribution_statement`: `test_spend_logs_repository_projection.py:71-74`.
- Project-holder predicates: the only modules constructing `ProjectHolder`/`ProjectMemberHolder` are the three listed above; other `consumed_for_holders` callers (`budget_usage_service.py:400`, `user_management_service.py:88`, `leaderboard/collector.py:1171`, `analytics/spending.py:108`) import neither. `may_hold_rows` keys only person holders: unaffected.
- `access_predicate`: every `narrowed_by_access` read (all widgets, dimension reads, residues); budgets pass `None`.
- `CliUsageSpend` evidence: `widgets:307-311` feeds `projects` for new repositories; classifier uses it for the shared-project signal (`classifier.py:212-219`) and `projects_cb` for budgeted reuse (`:207-210`).

### Architecture and Layers Affected
Enterprise LiteLLM transport (`proxy`, `factory`); spend port types (`ledger.py`); repository predicates (`repo`); usage-attribution widgets; docs/guide. No API, migration or UI layer found.

### Integration Points
LiteLLM header -> codemie-enterprise uploader -> `litellm_spend_logs` -> triggers -> `litellm_spend_hourly`; chargeback BigQuery job reads the ledger; ES metrics keep the payer project.

### Patterns and Conventions
Attribution `WHERE` only in `repo` (its module docstring); `read_statement` renders from one `ReadShape`; batch-versus-single agreement tests; outcomes named only by `charge_outcome`.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/integration/budget-attribution.md` (metrics name the payer; no payer/origin text for the ledger). `spend_widgets/AGENTS.md`. UI guides read for routing only.

### Architectural Decisions
- 16929 plan (c), 16989 spec Decisions (read-time filter rejected; "Drop the fallback project from the ledger entirely"), EPMCDME-15204 (personal by customer), 16625 (target/walk).

### Derived Conventions
- Docstrings in `repo` carry rationale and are asserted only through behaviour.

---

## 4. Testing Landscape

### Existing Coverage
- `test_spend_logs_metadata_transport.py:530-696` routing cases end to end (header -> row -> holder); expects `None` for personal fallback at `:539-541`, `:727`. `test_cli_attribution_chain.py:221-` runtime walk. `test_llm_factory.py:2149-` default-project record. `test_spend_logs_repository.py:91-226` predicate SQL. `test_spend_logs_holder_access_boundary.py` and `test_spend_logs_access_boundary.py` rows. `test_spend_logs_repository_projection.py`, `test_grouped_rows.py`, `test_cli_usage.py`.

### Testing Framework and Patterns
- pytest, `pytest.mark.asyncio`, SQLite sessions wrapped as async (`_SyncSessionAsAsync`), compiled-SQL string checks, patched `proxy_router`.

### Coverage Gaps
- No web test of `codemie_project` on a personal fallback with `budget_fallback_from`. None for the no-header/D-unfunded case.
- No access-boundary row for a person who left a project; `_money_inputs`, `_add_value_context` payer handling tested only with a principal row (`test_cli_usage.py:53`); no CLI statement test with `end_user`.

---

## 5. Configuration and Environment

### Environment Variables
- `SPEND_LEDGER_PROJECTION_ENABLED` (True), `SPEND_LEDGER_COVERAGE_FLOOR` (2026-11-01), `SPEND_LEDGER_IDENTITY_FLOOR`, `SPEND_LEDGER_POOL_SIZE`, `SPEND_LEDGER_STATEMENT_TIMEOUT_MS` (`configs/config.py:850-899`).

### Configuration Files
- `scripts/usage_attribution_bench/project_reads.py:133` runs `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`; `workflow_and_spend.py:172` builds an `AccessScope`. Both seed data.

### Feature Flags and Deployment Concerns
- None found. Widget cache keys include the access scope (`caching.py:111`).

---

## 6. Risk Indicators

- Ticket ambiguity: no-project calls whose default D is unfunded (send D or nothing); see Task Statements.
- Pinned decision reversed: `"LIKE" not in` and the `9.00` row pins (16929) encode the opposite of section 2 of the ticket.
- `_personal_pot` by `end_user` would raise `UnmatchablePredicate` in `grouped_rows`; as-is it means "made outside a project". Keeping it keeps an existing mechanism in place.
- `project_paid` as an expression group key does not fit `ReadShape.group_by`.
- AC4 versus `ProjectSpend` origin figures (and section 4/AC5): unresolved, see Task Statements.
- Case-sensitive username/email drop at `proxy:458` versus case-insensitive personal checks elsewhere (`same_project_name`).
- ES tables file personal calls under the email project while the ledger files them under X: projects-spending may omit X's money.
- 16989 made `codemie_project` "charged project"; chargeback and the uploader depend on it.
- AC8 needs a production-sized month; only synthetic bench data exists in the repo.
- Speculative: the CLI sender needs the target without reading `request_info[PROJECT]`, because that is the email when the personal budget pays.
- Bypass rows (18165) interact through `N/A`.

---

## 7. Summary for Complexity Assessment

Backend-only in effect: two sender sites (`proxy_router`, `llm_factory` with chat, embeddings and STT sharing one helper), one repository module (three holder predicates, access rule, CLI statement), one port dataclass, one widget class, and docs/guide. No UI, API, schema, index or flag change was found; codemie-ui shows the same shapes and its texts already describe the customer-based rule.

Technical novelty is low to moderate: the payer test exists (`_personal_predicate`), but three constraints are not obvious: grouped rows accept only `=`/`IN` (blocks `LIKE` in `_personal_pot`), `ReadShape.group_by` accepts columns only (blocks an expression flag), and access has no username and a byte-pinned ES twin. Two ticket statements are contradicted (`routing_project`, admin reason of AC6) and three need a decision (no-project/D unfunded, `_personal_pot` meaning, `ProjectSpend` versus AC4).

Test coverage is strong and pins today's opposite behaviour (16929 and 16989), so several tests invert. Main risks: sender semantics for defaults, ES-versus-ledger grouping differences, and the access change needing EXPLAIN on a production-sized month.

---

## 8. External References

- `.tmp/codemie-chargeback-research/codemie-chargeback/src/codemie_spend_tracking_v3/service/spend_service.py` - resolved. `_paid_from_personal_budget` (:67-80): needs `attr_form` project-scoped, `attr_source` explicit, `end_user` not empty/`N/A`, not prefixed `codemie:project:`. `_spend_subject_type` (:90-94): principal -> `budget`, personal-paid -> `personal_in_project`, else `member_budget`. Bypass rows with `N/A` stay `member_budget`. Budget cap for personal-paid rows is the personal one (:83-87).
- `repos/codemie-enterprise/src/codemie_enterprise/spend_uploader/attribution.py` - resolved (clone, pin not checked). `decide` (:104-139): a valid UUID + known category + absent-or-nonempty project gives `explicit`, and `project_scoped` iff project; `end_user` is stored with `N/A` for missing (`transform.py:11`). It never compares project with `end_user`, so AC1's row needs no uploader change.
