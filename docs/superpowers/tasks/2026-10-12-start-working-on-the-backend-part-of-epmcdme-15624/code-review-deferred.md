# Deferred from code review — 2026-10-12-start-working-on-the-backend-part-of-epmcdme-15624 (2026-10-12)

- **total_percent reads 0.0 when summed max_budget is 0 but spend is above 0** — `src/codemie/service/budget/cost_center_budget_summary.py:161` — the falsy check `if budget_limit` hides a zero limit. Pre-existing: the shared helper is owned by EPMCDME-15623 and this ticket forbids modifying it.
- **member_count ignores the sync and duration filters applied to totals** — `src/codemie/repository/project_budget_repository.py:327` — counts members on budget rows the totals skip. Pre-existing: the helper and its repository query are owned by EPMCDME-15623 and this ticket forbids modifying the helper.
