# EPMCDME-15540 MCP Servers Name Sorting Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `GET /v1/mcp-configs` gets `sort_by`/`sort_order` and returns a case-insensitive name order, with filtering, sorting and paging done in SQL.

**Architecture:** A new `MCPConfigRepository` holds one private filter builder that both the count query and the page query use, plus a private `_SORT_COLUMN_MAP`. `MCPConfigService.list_configs` opens one session and calls count and then page. The router validates the `Literal` params and passes them through. Everything is copied from `UserRepository.count_users`/`query_users` (`src/codemie/repository/user_repository.py:175-209`).

**Tech Stack:** FastAPI, SQLModel/SQLAlchemy (PostgreSQL), pytest.

**Spec:** `docs/superpowers/tasks/2026-11-04-epmcdme-15540-sorting-mcp-servers-by-name/spec.md`

Commit after each task, following the repository's existing commit convention.

## Global Constraints

- `sort_by: MCPConfigSortBy | None = None`, where `MCPConfigSortBy = Literal["name"]`. `sort_order: Literal["asc","desc"] = "asc"`. `sort_order` is ignored when `sort_by` is absent.
- With `sort_by=name`, ORDER BY is `lower(name) <asc|desc>, id asc`. With no `sort_by` it is `usage_count desc, name COLLATE "C" asc, id asc`, the pre-existing usage order, and `sort_order` is ignored.
- The response stays `MCPConfigListResponse{total, configs, page, per_page}`, and `_to_response` is unchanged.
- No filter runs in Python after the query. Every filter is a SQL condition in the shared builder (RB8).

## Divergences from established patterns

Each one mirrors the spec's list. The tasks that carry one point back with `[Dn]`.

- **D1 Response shape:** flat `MCPConfigListResponse`, not projects' `{data, pagination}`. (T2, T3)
- **D2 Case-insensitivity:** `func.lower` as in users, for `sort_by=name` only. Projects sorts `Application.name` raw. The default order is case-sensitive (D5). (T1)
- **D3 No `coalesce/nullif`:** `MCPConfig.name` is non-null. (T1)
- **D4 Tie-breaker:** `id asc` only, as the last key. Users use `email, id` and projects use `name`. (T1)
- **D5 Default:** the pre-existing usage order is kept: `usage_count desc, name COLLATE "C", id`. Users have no unsorted state, and projects default to `date desc, name asc`. MCP's old order is relied on by existing clients, so it is kept, not replaced with A→Z. (T1, T2, T3)
- **D6 Search + sort:** sort always applies, including the default usage order. There is no relevance ranking, unlike projects' "ignored during search". (T1)
- **D7 Split persistence:** only the list query moves to the repository. Single-row CRUD stays on the `MCPConfig` active-record model. (T1)
- **D8 `Literal` params,** not the `SortOrder` enum (assistants, conversations). (T1, T3)
- **D9 Partial reuse:** MCP gets its own private sort map, because the users and projects maps are private and bound to their models. `escape_like_wildcards` (`core/db_utils.py:22`) is reused. (T1)
- **D10 Alias placement:** `MCPConfigSortBy` goes in `rest_api/models/mcp_config.py` (plan note STR-1). Users repeat the `Literal` in each layer instead. (T1)
- **D11 NUL guard:** a `\x00` in `search` or `category` adds `false()` to the WHERE, so the result is empty with total 0 and no NUL reaches psycopg2. This follows `cli_analytics/postgres/reader.py:886-887`. No other main-DB caller of `escape_like_wildcards` has this guard (plan note RUN-1). A `page` past the bigint range is accepted as a 500, as in users. (T1)
- **D12 Live test:** main DB, as in `tests/codemie/service/project/test_live_registration_lifecycle.py`, not the asyncpg analytics tests (AR-3). (T1)

## Review Focus

- An empty `?search=` or `?category=` must not filter, as today's `if search:` does. Tested in T1.
- `search=%00` or `category=%00` must give an empty page, not a 500. Tested in T1 (D11).
- A trailing `\` in the search term (`abc\`) matches literally and does not raise. Tested in T1 (live).
- A `page` past the end gives `configs=[]` with the full `total`. Tested in T1 (live).
- Names that are exact duplicates must not repeat or drop across pages. Tested in T1 (live, tie broken by id).
- The default order must not change for existing clients: most used first, then name, with "Beta" before "alpha" on equal usage (C collation). Tested in T1 (compiled SQL and live oracle), and the service and router pass no sort key by default (T2, T3).

---

### Task 1: MCPConfigRepository with SQL filter, sort and paging

**Files:**
- Modify: `src/codemie/rest_api/models/mcp_config.py`: add `MCPConfigSortBy` and `MCPConfigListFilters` next to `MCPConfigListResponse` (`:386`).
- Create: `src/codemie/repository/mcp_config_repository.py`
- Test: `tests/codemie/repository/test_mcp_config_repository.py`
- Test: `tests/codemie/repository/test_live_mcp_config_repository.py`

**Interfaces (produces):**
```python
MCPConfigSortBy = Literal["name"]

@dataclass(frozen=True)
class MCPConfigListFilters:
    category: str | None = None
    search: str | None = None
    is_public: bool | None = None
    active_only: bool = True

class MCPConfigRepository:
    _SORT_COLUMN_MAP = {"name": func.lower(MCPConfig.name)}
    @staticmethod
    def _apply_filters(query, filters: MCPConfigListFilters): ...
    def count_configs(self, session: Session, filters: MCPConfigListFilters) -> int: ...
    def query_configs(self, session: Session, filters: MCPConfigListFilters, page: int = 0, per_page: int = 20,
                      *, sort_by: MCPConfigSortBy | None = None,
                      sort_order: Literal["asc", "desc"] = "asc") -> list[MCPConfig]: ...

mcp_config_repository = MCPConfigRepository()
```
Test-first: yes. The failing tests are: the compiled default ORDER BY (`usage_count desc, name COLLATE "C" asc, id asc`) with no sort params and with `sort_order="desc"` and no `sort_by`; the live-PG default-order oracle, the most-used-first row, the "Beta" before "alpha" tie and the default-vs-name difference; the WHERE contents for each filter; the NUL guard; and the live-PG filter and paging lists. The default-order tests fail on the A→Z order that the branch had before this correction.

- [ ] **Step 1: Write the unit tests.** Base them on `tests/codemie/repository/test_user_repository_sort.py`: a `MagicMock(spec=Session)`, then compile `session.exec.call_args[0][0]` with the postgresql dialect. Let `T = MCPConfig.__table__.fullname`. Assert:
  - The ORDER BY is `f'{T}.usage_count desc, {T}.name collate "c" asc, {T}.id asc'` (lowercased by the helper) in two cases: no sort params, and `sort_order="desc"` with no `sort_by`. With `sort_by="name"` it is `f"lower({T}.name) asc, {T}.id asc"`, and with `sort_by="name", sort_order="desc"` it is `f"lower({T}.name) desc, {T}.id asc"`.
  - `page=2, per_page=5` renders `limit 5 offset 10`.
  - Compiled without literal binds, the WHERE contains:
    - `is_active` only when `active_only=True`;
    - `is_public` only when it is not None;
    - `categories @>` for `category="db"`;
    - for `search="a%b"`, two `ilike` with `escape '\'` and the bound param `%a\%b%`;
    - no `@>` and no `ilike` for `category=""` and `search=""`;
    - `false` for `search="a\x00"` and for `category="\x00"`.
  - The count statement contains no `order by` and has the same WHERE as the page statement.
- [ ] **Step 2: Write the live test** in the shape of `test_live_registration_lifecycle.py:35-68`:
  - `skipif(not TEST_LOCAL_PG_URL)`, a psycopg2 engine, then `DROP TABLE IF EXISTS mcp_configs CASCADE`. Null and restore `MCPConfig.__table__.schema` as `registration_db.create/restore` does. Call `create_all(tables=[MCPConfig.__table__])` and drop the table on teardown. The module docstring says the URL must name a disposable database.
  - Seed these names: "alpha", "Beta", "_x", "Zeta", two rows both called "dup", "50% off", "a_b", `"back\\slash"`, an inactive row, a private row, and rows with categories `["db"]` and `["DB"]`. Give them explicit ids and usage counts: "Zeta" 5 (the most used), "dup" 3 each, `"back\\slash"` 2, "alpha" and "Beta" 1 each (equal, so only the C collation separates them), the rest 0.
  - Assert exact id lists for each of these:
    - the default order against a database oracle (`ORDER BY usage_count DESC, name COLLATE "C" ASC, id ASC`), with "m04" (Zeta) first, "Beta" before "alpha", and the default differing from name order;
    - sort_by asc and desc order against the database oracle, with "Zeta" never before "alpha";
    - concatenating `per_page=3` pages over the full set, for both the default and `sort_by=name`;
    - a page past the end returning `[]` with the full total;
    - `category="db"`, which must exclude "DB";
    - `search` of `%`, `_` and `\`, plus `abc\` returning `[]` without raising;
    - `is_public` and `active_only`;
    - `total` for each filter set.
  - Do not assert where "_x" lands under `sort_by=name` (AC4).
- [ ] **Step 3: Run** `poetry run pytest tests/codemie/repository/test_mcp_config_repository.py tests/codemie/repository/test_live_mcp_config_repository.py -v`. Expect an ImportError.
- [ ] **Step 4: Implement** the repository by mirroring `user_repository.py:175-209`.
  - `_apply_filters` is the only place conditions are added (RB8). It uses `MCPConfig.categories.contains([category])` and `escape_like_wildcards(search)` wrapped in `f"%{escaped}%"`. That pattern goes into `name.ilike(..., escape="\\")` OR `description.ilike(..., escape="\\")`. A NUL check comes first: `where(false())` [D11].
  - `query_configs` orders by `MCPConfig.usage_count.desc(), collate(MCPConfig.name, "C").asc(), MCPConfig.id.asc()` when `sort_by` is None, and ignores `sort_order`. With `sort_by` it orders by `_SORT_COLUMN_MAP[sort_by]` in the `sort_order` direction, then `id asc` [D5, D2].
  - Count runs `select(func.count()).select_from(query.subquery())`.
  - Do not import the users or projects sort maps [D9], and add no index or migration.
- [ ] **Step 5: Run** the same command. Expect PASS. The live test is skipped when `TEST_LOCAL_PG_URL` is unset, so run it once with the URL set.

### Task 2: Service passes through to the repository

**Files:**
- Modify: `src/codemie/service/mcp_config_service.py:728-799`
- Test: `tests/codemie/service/test_mcp_config_service_list.py`

**Interfaces:** Consumes everything T1 produces. Produces `MCPConfigService.list_configs(page, per_page, category, search, is_public, active_only, sort_by: MCPConfigSortBy | None = None, sort_order: Literal["asc","desc"] = "asc") -> MCPConfigListResponse`.

Test-first: no. The service already passes `sort_by` and `sort_order` through unchanged, and passes `sort_by=None` by default, so the default order comes from the repository and its failing tests in T1. The service test patches `codemie.service.mcp_config_service.get_session` and `codemie.service.mcp_config_service.mcp_config_repository`. It asserts that `count_configs` and `query_configs` receive the same session and an equal `MCPConfigListFilters(...)`, that `query_configs` gets `page`, `per_page`, `sort_by` and `sort_order`, and that with no sort params `sort_by` is None (`test_default_call_passes_no_sort_key_so_usage_order_applies`), so the service never adds a name sort. The response is `total` from count plus `configs=[_to_response(row) ...]`.

- [ ] **Step 1:** Write or update the test. **Step 2:** Run `poetry run pytest tests/codemie/service/test_mcp_config_service_list.py -v`. Expect PASS, since the pass-through already exists.
- [ ] **Step 3:** The service opens one session with `get_session()`, counts, then pages (RB9, as in `user_management_service.py:683-689`). It does no Python filtering, sorting or slicing. Its `sort_by` docstring line reads "None keeps the default usage order (most used first, then name, then id)" [D5]. The response construction stays as it is [D1].
- [ ] **Step 4:** Run the same command again. Expect PASS.

### Task 3: Router sort params, docstring and OpenAPI baseline

**Files:**
- Modify: `src/codemie/rest_api/routers/mcp_config.py:153-191`
- Modify: `tests/codemie/rest_api/router_guards/baselines/openapi.json` (regenerated)
- Test: `tests/codemie/rest_api/routers/test_mcp_config_list_sort.py`

**Interfaces:** Consumes T2's `list_configs` signature and `MCPConfigSortBy` from T1.

Test-first: yes. The failing tests use the httpx `AsyncClient` and auth override from `tests/codemie/rest_api/routers/test_mcp_config.py:62`, with `patch.object(MCPConfigService, "list_configs")`. They check four cases:
- `?sort_by=name&sort_order=desc` reaches the service as `sort_by="name", sort_order="desc"`;
- no params reaches it as `sort_by=None, sort_order="asc"`;
- `?sort_by=usage_count` returns 422;
- `?sort_by=name&sort_order=up` returns 422.

They fail because the route ignores those params.

- [ ] **Step 1:** Write the tests. **Step 2:** Run `poetry run pytest tests/codemie/rest_api/routers/test_mcp_config_list_sort.py -v`. Expect FAIL.
- [ ] **Step 3:** Add `sort_by: MCPConfigSortBy | None = Query(None, ...)` and `sort_order: Literal["asc","desc"] = Query("asc", description="... ignored without sort_by")`, and pass both to the service [D8]. The endpoint docstring says that without sort_by results keep the usage order (most used first, then name in code-point order, then id), and that sort_by=name sorts case-insensitively in the sort_order direction with ties by id. The Query descriptions do not mention A→Z, so they stay as they are. List both params under Query Parameters.
- [ ] **Step 4:** The OpenAPI baseline needs no edit, because the two params already exist in it and their descriptions are unchanged. The endpoint's `description=` argument is explicit, so the docstring is not published. Do not run `regenerate_baselines` in the sandbox: the live output lacks unrelated paths such as `/chat/completions`, so regenerating would remove them. Run the router test command plus `tests/codemie/rest_api/router_guards/test_openapi_snapshot.py`. The snapshot already fails for that unrelated reason, and its failure must not mention `mcp-configs`.

## Negative-constraint pass

- No frontend files are touched. Only `src/` and `tests/` are changed (T1-T3).
- No sort column other than name: `MCPConfigSortBy = Literal["name"]` (T1, T3).
- The Categories page is left alone, and no shared sort helper is extracted. T1 declares its own map [D9].
- The response shape is not changed (T2) [D1].
- No `lower(name)` index or migration is added (T1).
- Usage count is not sortable through any param: T3's `Literal` rejects `sort_by=usage_count` with 422. Usage order is only the default when `sort_by` is absent (T1, T3).
- `is_public`-omitted visibility is unchanged: T1 adds no `user_id` condition.
- No Python filter is applied after the query (T1, T2, RB8).
