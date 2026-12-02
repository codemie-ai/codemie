# EPMCDME-18169: name the request's project on personal-budget calls; budget readers decide by payer

## Intent

A ledger row should record two facts: where a call was made (`attr_project`, from `codemie_project`) and which budget paid (`end_user`). EPMCDME-16989 stopped sending the project when the personal budget pays, so analytics lost the origin. Restore the project, and make budget figures look at who paid, so the call counts once. Sender and holder changes ship together in one MR.

Short names: `repo` = `repository/spend_logs_repository.py`, `proxy` = `enterprise/litellm/proxy_router.py`, `factory` = `enterprise/litellm/llm_factory.py` (all under `src/codemie/`). "Project customer" = `end_user` starting with `codemie:project:` (`PROJECT_PREFIX`).

## Approaches

- Send the project, decide budgets by payer (chosen, the ticket's).
- Filter readers by `attr_project` only, sender unchanged: loses the origin.
- Switch the personal filter to "paid personally" as well: rejected, see Decisions.

## Behavior

**Sender.** When the personal budget pays after a project step of the walk could not, send the first project step of that walk (its target).
- CLI: `proxy:1145-1147` sends `decision.candidates[0]`. Not `request_info[PROJECT]`, which is the personal project then (`proxy:854`), and not `fallback_kind`, which is None when the probe found a funded step but the runtime walk did not (`proxy:1109-1145`).
- Web: `budget_fallback_from`, only when `budget_fallback_kind` is personal. Shared by chat, embeddings and STT (`factory:654-712`). Never `routing_project`.
- A walk with no project step sends nothing: no named project and no default project, or a personal default (settled, case A).
- The existing username/email checks stay. Default project pays: send it, as today. `end_user` never changes.

**No project named (case B).** When no project was named (no header, no asset, marketplace asset, or a header/asset whose project the user is not in) and the personal budget pays, nothing is sent, even if the user's default project D exists but cannot pay. The resolver records whether the target was named by a member (`select_target`, `service/budget/attribution_resolver.py:133`, returned a project). The CLI and the web context carry that marker, and the sender requires it together with the rules above. A D the member named is still sent. An asset in the caller's own personal project also has D as target; it was not named, so nothing is sent.

**Budget holders** (`repo:287-309`). Project, member and group holders require a project customer. This replaces `_charged_a_customer()`, and is not added to `_project_scoped_match*`, which access and report filters share. `_personal_predicate` and the person total are unchanged. Two tests pin the opposite and change: `"LIKE" not in` (`test_spend_logs_repository.py:200`) and the 9.00 row pin (`test_spend_logs_holder_access_boundary.py:509`), which becomes 1.00.

**Overview CLI widget** (`widgets.py:244,305,310`). Charged to the project means a project customer paid. `ReadShape.group_by` takes projected columns only, so the flag is derived from `end_user`, already an hourly column. Own-key side effect: own-key calls stop counting as the project's charge there, because no project customer was billed. They land in personal, since that widget has no third bucket. What own-key calls send does not change.

**Profile page and admin user-details card** (`/v1/analytics/budget_usage`). Project rows are read through `ProjectMemberHolder` and personal rows through `PersonalHolder` (`budget_usage_service.py:302-332`, `member_spend_service.py:355`), so a personally paid call leaves the project row and stays in the personal one with no other change.

**"Total Spent by Project" table** (`project_handler.py:127-362`). Its rows come from Elasticsearch, where a personally paid call sits under the personal project, so X may have no row. Rows for projects that have ledger money only are added, by one new project listing on the spend port (names from `attr_project`, in SQL, same access scope and users/projects filter as the money). Inside this table only:
- Pagination and sorting: the added names join the candidates before the figure is filled, so they are ordered with the rest, counted in `total_count` and the footer, and paged. An exact zero is dropped, as for any row. The listing also runs when Elasticsearch returns no rows.
- Duplicates: an exact name match to an Elasticsearch row adds nothing. A name is priced by the existing per-project read.
- Access: the same `access_predicate`, so a member sees their own share and a project admin the project.
- Pre-floor boundary: the listing covers the part at or above the floor only. A window wholly below adds nothing. In a crossing window the added row has no pre-floor figure, so it is labelled incomplete (`combine_rendered_spend`), not zero.
- `client_source`: no ledger read, so no added rows (`report_period_or_none`).
- A failed listing leaves the table as Elasticsearch gave it, and is logged.

**Access rule** (`repo:431`). A restricted caller also sees rows with their `attr_user_id` that no project customer paid for, including with no projects at all. A missing `end_user` counts as no project customer. Own-key rows come along.
- The SQL side deliberately admits more than Elasticsearch. `elasticsearch_filter`, `SecureQueryBuilder` and the test pinning them byte-identical (`test_access_scope.py`) stay as they are. Elasticsearch files a personal call under the caller's own project (see `AccessScope`, `ledger.py:413`), so it has no row to widen for; the docstrings of `AccessScope` and `access_predicate` say why they differ.
- A consequence: tables that list rows from Elasticsearch do not list a left project, except the project table above.

**Docs.** `spend_logs_metadata.py` (origin, not payer), `.ai-run/guides/integration/budget-attribution.md` (payer/origin split, own-key effect), `_personal_predicate` docstring.

## Acceptance criteria

- AC1: A CLI call naming a project X the user belongs to, or a web chat, embeddings or STT call on an asset of X, paid by the personal budget, sends `codemie_project = X` with `end_user` the personal customer, also when the CLI probe found X funded but the runtime walk did not. A walk with no project step sends nothing, and neither does a call that named no project (case B), when the personal budget pays.
- AC2: That call is in the personal figure only: `current_spending`, project-member and project-group figures do not change. Own-customer rows stored as `project_scoped` no longer count for the project.
- AC3: A call paid by default project D sends `codemie_project = D`.
- AC4: The Overview CLI widget shows a personally paid call as personal.
- AC5: Project filters and grouping show the call under X. The project table lists X even when only the ledger has money for it, with the paging, sorting, scope and floor behavior above. The ledger row is what chargeback labels `personal_in_project`.
- AC6: A restricted user who left X, or who has no projects, sees their own rows made in X that no project customer paid for, and none of another person's. They do not see their own project-paid rows in a project they left. (Admins, maintainers and auditors are unrestricted, so the ticket's reason does not apply to them.)
- AC7: A funded member's call still sends the project and counts in the project budget, the member figure and the CLI widget.
- AC8: not done; see Non-goals.
- AC9: On `/v1/analytics/budget_usage` a personally paid call appears only in the personal row, with its amount absent from the project row. Covered by a test.
- AC10: Elasticsearch filter output is byte-identical to before.

## Non-goals

- codemie-ui: response shapes are unchanged and no label, tooltip, column or type names the payer/origin rule. Only displayed figures move. The UI worktree is removed.
- AC8 (EXPLAIN ANALYZE or benchmarks), by the user's decision. Open risk: the new access branch and project listing are unmeasured on a production-sized month.
- EPMCDME-18165, own-key sending, or any own-key special case.
- Project and person tables and popups, projects-spending's meaning of money, `get_spending`: they stay on `attr_project`.
- Changing `_personal_pot` or the personal filter's meaning.
- New index, migration, or rewriting stored rows (including rows with no project from the 16989 period).

## Decisions

- D1: only the Overview CLI widget changes over all spend widgets. — user
- D2: "user's personal page" means the profile page and the admin user-details card (budget_usage) over the person popup. Read by us and told to the user.
- D3: personal project keeps meaning "made outside a project" over "paid personally". — user
- D4: the project table lists ledger-only projects over accepting missing rows. Follows from AC5; our reading.
- D5: no project named and an unfunded default project: send nothing over sending D. — user
- D6: default project pays sends that project over the original target. From ticket AC3.
- D7: own-key calls left as they are, with the widget side effect documented, over a special case. — user
- D8: restricted users see their own rows no project customer paid for, by user id, over project membership. — user
- D9: own-key rows come along with D8 over leaving them out. — user
- D10: SQL access is deliberately wider than Elasticsearch over changing the twin. Ours.
- D11: a row with no `end_user` counts as not project-paid for access over hiding it. Ours.
- D12: AC8 skipped over a benchmark. — user
- D13: codemie-ui unchanged over a label change. — user
- D14: web takes the project from `budget_fallback_from` only, over `routing_project`. Coordinator's standing constraint.
- D15: sender and holders in one MR, over separate releases. Coordinator's standing constraint.
- D16: the CLI sender uses the walk's first project step over `fallback_kind`, which the runtime walk can contradict. Ours.
- D17: a walk with no project step sends nothing over sending the personal project. From the ticket, told to the user.

## Risks

- Project figures fall for rows stored since 2026-11-01 on the person's own customer, as the ticket intends.
- Stopped-budget rows on an own customer leave the project figure (the reason 16929 avoided the prefix test).
- The prefix test assumes every project-paid call carries a `codemie:project:` customer. The builder in codemie-enterprise (`litellm/service.py`, `_project_customer_id`) returns that form and all 93 project-paid rows in the local database have it; production data was not checked.
