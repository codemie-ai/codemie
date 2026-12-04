# EPMCDME-15168 white-label theming: run index

One feature, several repos. This repository (`codemie`) is the primary repo and holds the run
artifacts of every story. The `docs` repo is public and keeps no run artifacts.
Story files: `jira/story-N/` in the workspace.

| Story | Slice | Repos | Run folder | MR / PR |
|---|---|---|---|---|
| 1 Theming kit and UI shell | all | docs, codemie, codemie-ui | [2026-09-30-EPMCDME-15168-theming-kit](./2026-09-30-EPMCDME-15168-theming-kit/) | codemie MR !4474, codemie-ui MR !2081, docs PR #482 |
| 2 Platform emails | 1 Backend brand loader and email layer | codemie | [2026-10-13-EPMCDME-15168-platform-emails](./2026-10-13-EPMCDME-15168-platform-emails/) | codemie MR !4474 |
| 2 Platform emails | 2 Kit email block and guide | docs | [2026-10-13-EPMCDME-15168-kit-email-block](./2026-10-13-EPMCDME-15168-kit-email-block/) | docs PR #482 |
| 3 Keycloak surfaces | 1 Brand-aware Keycloak login and email theme | codemie-ui | [2026-10-13-EPMCDME-15168-keycloak-surfaces](./2026-10-13-EPMCDME-15168-keycloak-surfaces/) | codemie-ui MR !2081 |
| 3 Keycloak surfaces | 2 Realm themes and theme delivery in the charts | codemie-helm-charts | [2026-10-13-EPMCDME-15168-keycloak-helm-charts](./2026-10-13-EPMCDME-15168-keycloak-helm-charts/) | codemie-helm-charts MR !292 (draft) |
| 3 Keycloak surfaces | 3 apply-theme Keycloak phases, schema and guide | docs | [2026-10-13-EPMCDME-15168-keycloak-kit](./2026-10-13-EPMCDME-15168-keycloak-kit/) | docs PR #482 |
| 4 Brand-gate tests | not started | codemie-sdk (test-harness) | | |
| 5 Brand name in visible text (EPMCDME-16332) | 1 Thought label from the brand name | codemie | [2026-10-27-brand-name-thoughts-label-backend](./2026-10-27-brand-name-thoughts-label-backend/) | codemie MR !4474 |
| 5 Brand name in visible text (EPMCDME-16332) | 2 Visible UI texts | codemie-ui | [2026-10-27-brand-name-visible-text-ui](./2026-10-27-brand-name-visible-text-ui/) | codemie-ui MR !2081 |
| 5 Brand name in visible text (EPMCDME-16332) | 3 Guide: where the product name appears | docs | [2026-10-27-brand-name-visible-text-docs](./2026-10-27-brand-name-visible-text-docs/) | docs PR #482 |

MR links:
- codemie-helm-charts: https://gitbud.epam.com/epm-cdme/codemie-helm-charts/-/merge_requests/292
- codemie: https://gitbud.epam.com/epm-cdme/codemie/-/merge_requests/4474
- codemie-ui: https://gitbud.epam.com/epm-cdme/codemie-ui/-/merge_requests/2081
- docs: https://github.com/codemie-ai/docs/pull/482

Rules:
- A story that changes several repos has its run folders here, in this repository.
- Code and docs changes stay in their own repository, on branch `EPMCDME-15168_white-label-theming`.
- Files with `.local` in the name are local run state and are not committed.
