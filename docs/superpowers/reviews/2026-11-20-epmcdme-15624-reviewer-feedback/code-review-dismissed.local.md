# Dismissed by triage — 2026-11-20-epmcdme-15624-reviewer-feedback (2026-11-20)

- **Maintainer can read any cost center** — `src/codemie/rest_api/routers/cost_centers.py` — blind — already-handled: get_for_read_or_404 calls ensure_read_access (admin/maintainer/auditor); cost centers are role-gated, not owner-scoped.
- **Missing maintainer/403 route tests** — `tests/codemie/rest_api/routers/test_cost_centers_router.py` — blind — below-floor: dependency registration asserted; role check lives in the service.
- **Access-check test lacks not-called assertion** — `tests/codemie/rest_api/routers/test_cost_centers_router.py` — blind — false-positive: assert_not_awaited on aget_project_names_by_cost_center_name is present.
