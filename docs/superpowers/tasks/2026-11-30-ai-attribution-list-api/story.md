---
schema_version: 1
id: ai-attribution-list-api
parent: 2026-11-25-ai-attribution-projects-list
repository: codemie
depends_on: []
---
# AI Attribution filter in the projects list API — Story

**Date**: 2026-11-25
**Status**: Approved
**Ticket**: EPMCDME-18060 (sub-task of EPMCDME-17826)
**Parent**: ../../story.md
**Feature**: ai-attribution-projects-list

---

## Context

- The per-project setting already exists in this repository (the project's CLI Analytics setting, shown to users as "AI Attribution"), and the projects list already returns it per project.
- The list returns it only to global admins, maintainers and admins of that particular project; for everyone else the value is left out, and "left out" means "not visible to you", never "Disabled".
- The list already filters on the server by search, cost center and assigned budgets, before paging, so totals and page counts stay right. There is no filter by this setting.
- Personal projects can never have the setting on.

---

## Complexity

**Size**: M (17/36) · **Recommended flow**: sdlc-standard

One repository with an established filter pattern to follow. The care is in matching only statuses the requester may see, which needs a visibility scope of its own because the list's admin flag also covers auditors.

---

## Story

**As a** platform or project administrator using the Project Management list, **I want** the projects list to be able to return only the projects with AI Attribution enabled, **so that** the screen can narrow the list correctly across all pages without exposing statuses I may not see.

---

## Background

The screen cannot filter correctly on the page it has loaded: the list is paged, so a filter applied in the browser would miss projects on other pages. The narrowing has to happen where the full list is known, and it has to respect who may see each project's status.

---

## Acceptance Criteria

- [ ] AC1: Given the AI Attribution filter is requested, when the list is returned, then it contains only projects whose AI Attribution is enabled, taken from the whole list and not from one page, and the total equals the number of rows over all pages for any viewer and filter combination.
- [ ] AC2: Given a project has AI Attribution enabled but the requester may not see its status (an auditor, or an admin of a different project), when the filter is requested, then that project is not in the result.
- [ ] AC3: Given the filter is not requested, when the list is returned, then the result is the same as before this story.
- [ ] AC4: Given the filter is requested together with search, cost center or assigned-budget filters, when the list is returned, then every project in the result satisfies all of them.
- [ ] AC5: Given the setting of a project was changed, when the list is requested again, then the filtered result reflects the current setting.
- [ ] AC6: Given no project matches the filter, when it is requested, then the list is returned empty with a total of zero, not an error.
- [ ] AC7: Given a requester who may not see a project's status, when the list is returned with or without the filter, then that project still carries no status value.
- [ ] AC8: Given an auditor or an ordinary member requests the filter, when no project's status is visible to them, then the result is empty with a total of zero.

---

## Out of Scope

- NG1: Any screen change; the column and the filter control belong to the UI story.
- NG2: A filter for projects with AI Attribution disabled.
- NG3: Changing who may see or change the status of a project.
- NG4: The Python SDK and its test harness.

---

## Decisions

- D1: Which setting is "AI Attribution"? → The per-project CLI Analytics setting — user (parent D1)
- D2: What about projects whose status the requester may not see? → They are not counted by the filter, and their status is never returned — user (parent D2)
- D3: Does the filter offer anything besides "enabled"? → No — proposed by PO: parent D3
- D4: Who defines who may see a status? → `cli_analytics_policy` only; it exposes one scope value used by both the response mask and the filter, passed as its own parameter and never folded into `is_admin` (which includes auditors). An empty set of viewable projects matches nothing — proposed by PO: architecture review AR-1
- D5: Count and data statements → the predicate is built once and applied to both — proposed by PO: architecture review AR-2
- D6: What is the query parameter called? → `cli_analytics_enabled` (boolean flag), the same name as the response field and the project create/update field; not `ai_attribution_*`, which would sit next to the separate Usage Attribution feature — user

---

## Open Questions

- None
