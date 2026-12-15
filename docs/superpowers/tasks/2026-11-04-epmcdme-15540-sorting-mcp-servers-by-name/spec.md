# Spec: EPMCDME-15540 — Backend sorting of MCP servers by Name

## Intent
The MCP Management page needs a predictable, alphabetical MCP Servers list that the user can reverse, sorted across the full dataset rather than the visible page. The ticket's comment 5 requires sorting on the backend, following user management. Frontend wiring is out of scope for this repo.

## Current behaviour (cited)
- `GET /v1/mcp-configs` (`src/codemie/rest_api/routers/mcp_config.py:146-191`) takes `page`, `per_page` (1-100), `category`, `search`, `is_public`, `active_only` (default true). It has no sort params.
- `MCPConfigService.list_configs` (`src/codemie/service/mcp_config_service.py:728-799`) loads every row that matches `is_active`/`is_public` (the unfiltered path uses `get_all()`, which caps at 10 000 rows, `base.py:413-431`). It then filters in Python: `category` is exact membership in the JSONB `categories` list, and `search` is a case-insensitive literal substring of `name` or of a non-null `description`. It sorts by `(-usage_count, name)` (case-sensitive) and pages by slicing. It returns `MCPConfigListResponse{total, configs, page, per_page}` (`mcp_config.py:386-392`).
- Reference: user management (`user_management_router.py:135-142`; `user_repository.py:49-51, 175-209`).

## Required behaviour
1. The endpoint accepts `sort_by: Literal["name"] | None = None` and `sort_order: Literal["asc","desc"] = "asc"`. `sort_order` is ignored when `sort_by` is absent. Any other value returns 422 (FastAPI validation).
2. With `sort_by=name`, sorting is case-insensitive (`lower(name)`), with the tie-breaker `id asc`, which stays ascending when the order is descending.
3. Without `sort_by`, results keep the order the endpoint had before this change: `usage_count` descending (most used first), then `name COLLATE "C"` ascending (code-point order, case-sensitive, the same as the old Python sort), then `id` ascending. The `id` tie-breaker is new; the old order had none and returned tied rows in an unspecified order. This is deliberately not the user-management default (see Divergences).
4. Filtering, ordering and paging run in SQL: `WHERE` + `ORDER BY` + `OFFSET page*per_page LIMIT per_page`. `total` comes from a separate count query with the same `WHERE` and no `ORDER BY`, as in users and projects.
5. Filter semantics are preserved exactly. `is_active=true` applies when `active_only`, and `is_public` applies when given. `category` matches when the JSONB array contains that exact string (case-sensitive). `search` matches a case-insensitive substring of `name`, or of `description` when it is non-null. LIKE wildcards (`%`, `_`, `\`) in the search term match literally, as Python `in` does today: use the shared `escape_like_wildcards` (`core/db_utils.py:22`) with `ilike(pattern, escape="\\")` on name and description, as `UserRepository._apply_filters` does (`user_repository.py:633-644`).
6. The response shape `MCPConfigListResponse{total, configs, page, per_page}` and the per-item `_to_response` conversion are unchanged.
7. The query lives in a new `src/codemie/repository/mcp_config_repository.py` with a private `_SORT_COLUMN_MAP = {"name": func.lower(MCPConfig.name)}`. The service passes the sort params through, and the router docstring is updated to describe the default usage order and the `sort_by` behaviour.
8. The repository builds the filter conditions once, in one private function that both the count query and the page query call (as users do, not chained twice as in projects). Any future list filter goes into that function as a SQL condition, never as a Python filter applied afterwards, because that would break `total` and paging.
9. Repository methods take a database session that the service opens. Count and page run in that one session. The small drift between total and page under concurrent edits is the same as in users and projects, and is accepted.
10. The sort-key vocabulary (`Literal["name"]`) is declared once as a local type alias and used in the router, service and repository signatures.
11. Placement rule: multi-row list queries for MCP configs go to `MCPConfigRepository`; single-row CRUD stays on the `MCPConfig` model.

## Acceptance criteria
- AC1: With no sort params, `GET /v1/mcp-configs` returns configs ordered by `usage_count` descending, then name in code-point order (`COLLATE "C"`), then `id`, the same as before this change.
- AC2: `sort_by=name&sort_order=desc` returns Z→A, case-insensitively.
- AC3: `sort_by=name&sort_order=asc` returns name A→Z, case-insensitively. It differs from the default whenever the usage order and the name order differ (the compiled `ORDER BY` clauses of the two paths differ, and a unit test asserts it).
- AC4: With `sort_by=name`, letter case never affects order: names with mixed case and special characters (for example "alpha", "Beta", "_x", "Zeta") sort without errors, and "Zeta" never comes before "alpha". Where names starting with punctuation land depends on the database collation and is not asserted. In the default order, case matters only as a tie-break between equal `usage_count` values, in code-point order, so "Beta" comes before "alpha". That position is fixed by `COLLATE "C"` and is asserted.
- AC5: Concatenating pages 0..n with a fixed sort gives the full sorted set with no duplicates or gaps, including servers that share a name (tie-broken by id).
- AC6: `sort_order` without `sort_by` is ignored (the default usage order applies); `sort_by` other than `name` or an invalid `sort_order` returns 422.
- AC7: `category`, `search`, `is_public` and `active_only` return the same set as before, and `total` equals the full filtered count. A search containing `%`, `_` or `\` matches literally.
- AC8: The OpenAPI snapshot baseline is regenerated to include the two new query params.
- AC9: Tests cover repository `ORDER BY` compilation for the default order and for `sort_by=name` (as in `tests/codemie/repository/test_user_repository_sort.py`), filter and pagination behaviour as compiled SQL, service delegation, and router parameter validation. No test runs the list query against a real PostgreSQL: CI does not run live database tests, and `main` has removed the existing ones, so a live test would never run on the pipeline. The compiled-SQL tests are the agreed coverage. They check which `ORDER BY` is generated, not how it orders real rows, so case-insensitive ordering, the `COLLATE "C"` tie-break and LIKE escaping are not exercised against data in CI. A throwaway-database test was run once locally during development and passed before it was removed.

## Non-goals
- Frontend changes (MCPManagementPage.tsx, the shared Table).
- Sorting by any column other than Name.
- The Categories Management page's sort gap.
- A shared sorting helper across users, projects, MCP and assistants. None exists, and extracting one is deferred.
- Changing the response shape to `{data, pagination}`.
- A functional index on `lower(name)`.
- Making usage count sortable through a parameter. `sort_by=usage_count` returns 422; usage order is only the default when `sort_by` is absent.
- Changing who can list other users' private configs when `is_public` is omitted (pre-existing behaviour).
- Bounding `page` above `ge=0`. The users, projects, vendors and cost-centre lists do not bound it either, and a page far beyond the data is not a case this change handles. An absurdly large `page` can overflow the bigint `OFFSET` and return HTTP 500, as it does on those endpoints.

## Behaviour change (flagged)
The default order does not change for any caller of `GET /v1/mcp-configs`: it stays most-used first, then name. Two observable differences remain. First, rows with equal `usage_count` and equal name now have a deterministic `id` tie-break instead of the database's unspecified order. Second, the unfiltered path (`active_only=false`, no `is_public`) loses its incidental 10 000-row cap, because paging now happens in SQL. The MCP management page's A→Z page load moves to the frontend, which must send `sort_by=name&sort_order=asc`; that frontend change is outside this repo. The assistant MCP picker and other callers keep their current order.

## Divergences from the users/projects pattern
- **Response shape:** flat `MCPConfigListResponse{total, configs, page, per_page}` instead of projects' `{data, pagination}`. This keeps the contract for existing clients.
- **Case-insensitivity:** for `sort_by=name` only, follows users (`func.lower`), not projects, which sorts `Application.name` case-sensitively (`application_repository.py:347`). The default order is case-sensitive (see Default order).
- **No `coalesce/nullif` fallback:** `MCPConfig.name` is non-null, unlike `UserDB.name`.
- **Tie-breaker:** `id asc` only. Users use `email asc, id asc`, and projects use `name asc`; MCP has no email. With `sort_by=name`, name is the primary key of the sort. The default order uses `usage_count` and then name before `id`.
- **Default order:** the pre-existing usage order is kept: `usage_count` desc, then name `COLLATE "C"`, then `id`. Users have no unsorted state, and projects default to `date desc, name asc`. MCP already had a server-side order that existing clients rely on, so it is kept instead of adopting the user-management A→Z default. The name tie-break is case-sensitive, to reproduce the old Python sort.
- **Search + sort:** MCP search has no relevance ranking, so the default usage order or the explicit name order always applies during search. Projects documents that `sort_by` is ignored during search, although its code applies `sort_by` first (`application_repository.py:371` vs `422`).
- **Active-record model:** `MCPConfig` keeps its `BaseModelWithSQLSupport` CRUD. Only the list query moves to the new repository, so MCP persistence is split between the model classmethods and the repository (see Required behaviour 11).
- **Sort param types:** `Literal` (users/projects) rather than the `SortOrder` enum used by assistants catalog, skills and conversations.
- **Partial reuse:** the projects and users sort maps are private and model-bound, so MCP declares its own sort map instead of importing one. The search-escaping helper `escape_like_wildcards` is shared and is reused.

## Decisions
- Keep the pre-existing usage order when `sort_by` is absent (`usage_count` desc, then name, then `id`), over name A→Z: several pages request this list without sort params and depend on the usage order (answers what "none" means) — user
- No default-order change for any client, including the assistant picker, so no page-only default is needed (answers whether the default changes globally) — user
- `COLLATE "C"` for the name tie-break in the default order, over `lower(name)`, so the default reproduces the old code-point sort exactly — user
- SQL `WHERE`/`ORDER BY`/`OFFSET`/`LIMIT` with category and search moved into the query, over keeping in-memory sorting and slicing — user
- Copy user-management conventions into MCP code, over extracting a shared sort helper — user
- A new `MCPConfigRepository` for the list query, over inlining SQLAlchemy in the service or adding to `BaseModelWithSQLSupport`
- `Literal` sort params, over the `SortOrder` enum
- `id asc` as the last key in both orders, over adding `date`. The default order's `usage_count` and name keys come before it.
- Escape LIKE wildcards in `search` with the shared `escape_like_wildcards`, over passing the raw term to `ILIKE` or writing a new escaper
- Sort applies during search, over projects' documented "ignored when searching"
- One private filter-building function shared by count and page queries, over chaining filters twice as projects does
- Service-opened session passed to repository methods, over each method opening its own session
- One local type alias for the sort key, over repeating the `Literal` in each layer
- Multi-row list queries in the repository and single-row CRUD on the model, over leaving placement unstated
- Leave `page` bounded only by `ge=0`, as in the other list endpoints, over adding an upper bound that no other endpoint has — user
- No real-PostgreSQL test in this change; compiled-SQL tests only, over adding a live database test: CI does not run live database tests and `main` removed the existing ones — user

## Open risks
- The MCP management page keeps usage order until the frontend sends `sort_by=name&sort_order=asc`, because the backend default no longer sorts A→Z.
- PostgreSQL `lower()`/`ILIKE` and Python `str.lower()` can differ for some non-ASCII characters. Search results could shift marginally for such names.
- For `sort_by=name`, database collation can differ between environments, which places names with leading punctuation differently. The default order is unaffected because it uses `COLLATE "C"`.
- The default order relies on `COLLATE "C"` matching Python code-point order for the stored strings. That holds for valid UTF-8 text on PostgreSQL, and every PostgreSQL server provides the `C` collation.
- No test exercises the list query on a real PostgreSQL (see AC9). A regression in real-row ordering, the `COLLATE "C"` tie-break or LIKE escaping would not be caught by CI.
- `page` has no upper bound, as on the other list endpoints: an absurdly large value can return HTTP 500 instead of an empty page.
- There is no `lower(name)` index, which is acceptable at the catalog's size.
- No follow-up ticket or owner exists for extracting a shared sort helper; the Categories page will need a fourth copy.
- Any authenticated user who omits `is_public` sees other users' private configs. This predates the change; it is a question for the product owner outside this story.
