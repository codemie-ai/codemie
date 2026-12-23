# Cohort Storage and Admin API - Spec (EPMCDME-19240)

Story: ./story.md. Size M (20/36). Repository: codemie (backend).

## Goal

Platform-admin API under `/v1/admin/...` to filter users, list predefined and custom cohorts, create custom cohorts in the background, and store one allowed-models list per cohort. Enforcement and UI consume this contract and are out of scope.

## Current state (from technical-analysis.md)

- `UserEnrichment` (`rest_api/models/user_management.py:123-143`) holds email, user_id, job_title, job_function, level, primary_skill, job_title_group, country, city. An external sync overwrites rows in place.
- `UserEnrichmentRepository` only has `get_by_emails`. There is no list, filter, count or distinct-values query.
- Admin routers use the `/v1/admin/...` prefix, module-level singleton repositories and alembic migrations (`cost_centers.py:82`, `budget_router.py:45`). In `budget_router.py:68-132` `authenticate` only identifies the user; the role check is a separate per-route dependency, and existing routes admit different audiences. The analysis statement that `Depends(authenticate)` makes a router admin-only is therefore corrected: it does not.
- Allowed-models semantics: `None` is unrestricted, `[]` is deny-all (`model_availability_service.py:127-200`). The catalog comes from `llm_service.get_all_llm_model_info`.

## Design

Behavior, not code. Names are proposals for the plan.

1. **Enrichment queries.** Extend `UserEnrichmentRepository` with a paged search (text over email and user_id; country, job title and primary skill filters, OR inside a filter, AND across; returns page and total), distinct values per attribute with text search, and count and member lookups for an (attribute, value) pair. Filtering and paging happen in SQL; search text is bound as a parameter with LIKE wildcards escaped.
2. **Custom cohort storage.** A table holds id, name, lower-cased name (unique index), status (Creating, Ready, Failed), failure reason, member count (snapshot size), timestamps. A members table (cohort id, user email; index on email; cascade on cohort delete) is written once at creation (snapshot).
3. **One assignment store.** A single table holds the allowed-models list for both kinds of cohort, keyed by a **cohort key**: the custom cohort's id, or for a predefined cohort the pair (attribute, value). The columns are kind (custom or predefined), key and models; the key for a predefined cohort is stored as attribute and value, never inside the cohort or enrichment tables. Custom rows carry no models column. Enforcement reads this one store. The API offers a lookup "cohorts, with their lists, that contain this user email" (members for custom, live attribute values for predefined). How cohort lists combine with project lists and user overrides is owned by the enforcement story and is not decided here.
4. **Creation.** The request validates: the name (non-empty, unique ignoring case against custom names and current predefined values; the check is at creation only), a selection that is not empty, ids that exist in enrichment, and a configured maximum number of chosen ids plus exceptions (proposal 10,000). It counts the resolved selection and rejects a selection that resolves to zero users. It stores the cohort as Creating and returns it at once. A background task, run off the event loop with its own DB session, resolves filters minus exceptions plus chosen ids, writes members in batches, then sets Ready with the count, only `WHERE status = Creating`. On any error it removes the members written so far, then sets Failed with a reason; Failed cohorts return no members. A Creating row older than a configured timeout (proposal 15 minutes) reads as Failed ("interrupted"). The plan names the existing in-process background mechanism the routers already use.
5. **Predefined cohorts.** No stored row. The id is a deterministic encoding of the cohort key. Attributes come from one explicit allow-list in one place: country, job title, primary skill, job title group. Empty values are skipped. Members and member count are live. A later sync can rename a value: its assignment is then kept, reported as orphaned (no live value) in a list field for cleanup, and the people concerned are unrestricted until cleaned up (fail open, D3). A later collision between a predefined value and a custom name is allowed and shown by type.
6. **Cohort list.** One endpoint merges predefined and custom cohorts, filters by type, country, job title, primary skill and job title group (multi-value), and pages with a stable order (name, then id). Items carry id, name, type, attributes (common value or "Mixed"), member count, models. Plan note: build it from one GROUP BY per attribute, combine in memory, and measure at 6,000 rows before any cache.
7. **Members.** Paged and searchable. Predefined are queried live; custom read the snapshot joined to enrichment. One resolver maps a cohort id to its kind and key and is used by members, models and delete.
8. **Models.** Save takes a non-empty list valid against the catalog; the plan states whether the stored name is the deployment name or the alias. Clear removes the assignment (no restriction). Rejected for Creating or Failed cohorts.
9. **Delete.** Custom cohorts in any status, with members and assignment (a delete during creation stops the task from marking it Ready). Delete or edit of a predefined cohort is rejected.
10. **Authorization.** One named platform-admin dependency (the same one the existing admin-only routers use; the plan names it) is attached at router level for the whole cohort router, never per route, so no route can skip it.
11. **No enrichment.** Empty results, no error, no predefined cohorts.

## Acceptance criteria

- AC1 user list: page sizes 25/50/100, search, multi-value filters, total, searchable distinct values (story AC1)
- AC2 create: accepted at once as Creating, resolved in the background, status and count when Ready (story AC2)
- AC3 duplicate name (case-insensitive, predefined or custom) or empty selection rejected, nothing stored (story AC3)
- AC4 cohort list filters and fields (story AC4)
- AC13 predefined cohorts derived live from the data, none for unheld values (story AC13)
- AC14 predefined: live members, models saved and cleared, delete or edit rejected, assignment kept by attribute and value (story AC14)
- AC5 members paged with search (story AC5)
- AC6 models saved, empty rejected, Clear removes (story AC6)
- AC7 delete custom cohort and its assignment (story AC7)
- AC8 non-admin refused on every endpoint (story AC8); the admin dependency is on the router, and a test per route proves a non-admin is refused
- AC9 no enrichment gives empty results (story AC9)
- AC10 about 6,000 users: no user list in the body, creation off the event loop, other requests unaffected (story AC10)
- AC11 Ready or Failed with reason, readable by polling, no notification; Creating and Failed can be deleted (story AC11)
- AC12 model assignment rejected for Creating or Failed (story AC12)
- AC15 selection resolving to zero users, unknown ids, or over the maximum size is rejected at request; nothing stored
- AC16 a failed or interrupted creation leaves no members; a Creating row past the timeout reads Failed
- AC17 both kinds of cohort read and write assignments through the one store; a user-to-cohorts-with-lists lookup exists
- AC18 predefined assignments with no live value are listed as orphaned

## Non-goals

- Enforcing lists on model calls, and the rule combining cohort, project and user lists (story NG1).
- The admin page (story NG2).
- Budgets, editing a custom cohort's members, renaming, hiding, deleting or editing predefined cohorts (story NG3).
- Push notification of the admin; readable status (polling) is enough.
- Any change to the enrichment sync or its table, including a stable cohort id there.

## Decisions

- D1: Selection is sent as filters plus unticked exceptions (parent D8, D11) — user concern; design proposed by PO
- D2: Only platform admins may call the API (parent D5) — user
- D3: No models assigned means no restriction (parent D12) — proposed by PO
- D4: Predefined cohorts derived live from Enrichment, identified by attribute and value (parent D17–D20) — user; live membership and identity proposed by PO
- D5: A filter takes several values, OR inside and AND across (parent D21) — user; OR proposed by PO
- Admin is told by a readable status polled by the UI (parent D16) over push notification — user
- One assignment store for both cohort kinds, keyed by cohort key, over a separate table per kind — user
- Admin dependency at router level over per-route dependencies, with a refusal test per route — user
- Background creation as an in-process task off the event loop with its own session over a new queue or worker
- Creation timeout reading as Failed, and member cleanup on failure, over leaving stuck or partial cohorts
- Attributes from an explicit allow-list over inferred enrichment columns
- Predefined cohort id is an encoding of the cohort key over a stored row
- Name uniqueness by unique index on lower-cased name plus a creation-time check against predefined values over an application-only check
- Orphaned predefined assignments are kept and listed over silently deleted
- Combination of cohort lists with project and user lists left to the enforcement story over decided here

## Risks

- A rename in the enrichment sync drops a predefined restriction until an admin cleans up the orphaned assignment (fail open); how often the sync renames is unknown.
- Which in-process background mechanism fits, and restart behavior across replicas, is for the plan; the timeout bounds the effect.
- The same text can occur under two attributes; ids differ, the name check treats equal text as taken.
- The member list exposes personal data; admin-only.
- Predefined counts change with each sync; custom counts are snapshots and can differ from a live join.
- Enforcement must still define how lists combine.
