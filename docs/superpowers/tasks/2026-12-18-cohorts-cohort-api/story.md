---
schema_version: 1
id: cohorts-cohort-api
parent: cohort-management
repository: codemie
depends_on: []
---
# Cohort Storage and Admin API — Story

**Date**: 2026-12-15
**Status**: Approved
**Ticket**: EPMCDME-19240 (https://jiraeu.epam.com/browse/EPMCDME-19240)
**Parent**: ../../story.md
**Feature**: cohorts

---

## Context

- No cohort concept exists in codemie. Per-user country, job title, primary skill and job title group live in the enrichment table, filled by an external sync; only a lookup by email exists, with no list, filter, count or distinct-values query.
- Admin endpoints follow the `/v1/admin/...` convention with platform-admin authentication.
- Allowed-models lists are stored today only on projects and per (user, project) override.
- Predefined cohorts are not stored as groups: they are derived from the distinct values in the enrichment table, so the attribute list must not be hard-coded.

---

## Complexity

**Size**: M (20/36) · **Recommended flow**: sdlc-standard

New cohort models, repository, selection-resolution service, allowed-model handling and admin router, plus extension of the read-only UserEnrichmentRepository. Predefined cohorts and multi-value filters were added after this size was set; not re-scored.

---

## Story

**As a** platform admin, **I want** an admin API to list and filter users, list the predefined cohorts the data implies, create custom cohorts from a selection of any size, and store an allowed-models list per cohort, **so that** the Cohorts page and the enforcement can rely on one stored cohort and assignment.

---

## Background

The user base is in the thousands, so the API pages and filters users on the server and accepts a selection as filters plus unticked exceptions rather than a list of users (parent D8, D11).

---

## Acceptance Criteria

- [ ] AC1: Given a platform admin, when they request users with a page size of 25, 50 or 100, a search text and independent country, job title and primary skill filters, each holding one or more values (values inside a filter match with OR, the filters combine with AND), then one page is returned with the total matching count; the distinct values for the three filters are available, searchable by text.
- [ ] AC2: Given a selection described as filters (each with a list of values) plus unticked exceptions, and/or individually chosen user ids, when a custom cohort is created with a name, then the request is accepted at once and the server works out the members in the background; the cohort is returned with status Creating, and its status and member count are available when it is Ready.
- [ ] AC3: Given a name already used by another cohort, predefined or custom (compared ignoring case), or an empty selection, when a custom cohort is created, then the request is rejected with a clear error and nothing is stored.
- [ ] AC4: Given the cohort list request with filters on type (predefined or custom), country, job title, primary skill or job title group (each with one or more values) and paging, then matching cohorts are returned with id, name, type, attributes (the common value or "Mixed"), member count and assigned models.
- [ ] AC13: Given Enrichment data, when cohorts are listed, then a predefined cohort is returned for every value held for each attribute Enrichment stores (for example a country, a job title, a primary skill, a job title group, a track), with its live member count, without anyone creating it; the attributes and values are read from the data, not from a fixed list, and a value no user holds is not returned.
- [ ] AC14: Given a predefined cohort, then its members are the users holding the value now, its models can be saved and cleared like any cohort's, and a request to delete or edit it is rejected; an assignment is kept against its attribute and value.
- [ ] AC5: Given a cohort, when its members are requested with paging and a search, then the read-only members are returned with the total.
- [ ] AC6: Given one cohort and a non-empty list of models from the catalog, when an admin saves it, then it is stored and returned later; an empty list is rejected, and Clear removes the assignment so the cohort has no restriction.
- [ ] AC7: Given a custom cohort, when an admin deletes it, then it and its assignment are removed.
- [ ] AC8: Given a user who is not a platform admin, when they call any cohort or user-selection endpoint, then the request is refused.
- [ ] AC9: Given a deployment where Enrichment data is missing, when users or cohorts are requested, then empty results are returned without an error, and no predefined cohorts are listed.
- [ ] AC10: Given a selection of about 6,000 users, when a cohort is created, then the request body does not contain a list of all users and creation does not affect other requests.
- [ ] AC11: Given a cohort being created, when its members are ready, then its status becomes Ready and the admin can be told; given a failure, then its status becomes Failed with a reason, and it can be deleted; a Creating cohort can be deleted too.
- [ ] AC12: Given a cohort that is Creating or Failed, when models are assigned to it, then the request is rejected.

---

## Out of Scope

- NG1: Enforcing the lists on model calls (child cohorts-cohort-enforcement).
- NG2: The admin page (child cohorts-cohorts-ui).
- NG3: Budgets; editing a custom cohort's members after creation; renaming; hiding, deleting or editing predefined cohorts.

---

## Decisions

- D1: Selection is sent as filters plus unticked exceptions (parent D8, D11) — user concern; design proposed by PO
- D2: Who may call the API → platform admins only (parent D5) — user
- D3: No models assigned means no restriction (parent D12) — proposed by PO
- D4: Predefined cohorts are derived live from Enrichment, one per attribute value, with identity attribute plus value (parent D17–D20) — user; live membership and identity proposed by PO
- D5: A filter takes several values; OR inside a filter, AND between filters (parent D21) — user; OR proposed by PO

---

## Constraints

- Membership of a custom cohort is a snapshot taken at creation (parent D14); creation runs in the background (parent D15); no size cap is named. Membership of a predefined cohort is live (parent D19) and only as fresh as the last Enrichment sync.
- Produces the contract consumed by cohorts-cohort-enforcement and cohorts-cohorts-ui (reference only there).
- The member list returns personal data; platform admins only.

---

## Open Questions

- None
