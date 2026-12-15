# Technical Research

**Task**: src/codemie/repository/mcp_config_repository.py MCPConfigRepository (top-up facts)
**Generated**: 2026-11-05
**Research path**: codegraph

---

## 1. Original Context

Top-up research - record facts only, for the names the spec relies on that the analysis does not cover: src/codemie/repository/mcp_config_repository.py, MCPConfigRepository. For each: where it is defined, what it does today on the path this task changes (the default ORDER BY is now usage_count DESC, name COLLATE C, id; sort_by=name is lower(name) per sort_order, then id), and who consumes it.

---

## 2. Codebase Findings

### Existing Implementations

- **`MCPConfigRepository`** (class) — `src/codemie/repository/mcp_config_repository.py:28`. Sync SQLModel repository for MCP config list queries. Module singleton `mcp_config_repository = MCPConfigRepository()` at `:95`. Consumers: `src/codemie/service/mcp_config_service.py` (imports the singleton at its module top, line 34; used in `list_configs`, `:772-780`). Tests reach it through `tests/codemie/repository/test_live_mcp_config_repository.py` and `tests/codemie/repository/test_mcp_config_repository.py`.
- **`_SORT_COLUMN_MAP`** (class attribute) — `:32-34`. Single entry: `"name": func.lower(MCPConfig.name)`. Its type is `dict[str, ColumnElement[str]]`. It is the only sort key the repository knows; `MCPConfigSortBy` is `Literal["name"]` (`src/codemie/rest_api/models/mcp_config.py:396`), so the two are in step today.
- **`_apply_filters`** (staticmethod) — `:36-61`. The only place WHERE conditions are added. Rules: a NUL (`\x00`) in `search` or `category` yields `where(false())` (`:40-41`); `category` uses `MCPConfig.categories.contains([category])` (`:44`); `search` is `%`-wrapped after `escape_like_wildcards` and matched with `ilike` on `name` OR `description`, escape `\\` (`:46-53`); `is_public` filters only when not None (`:55-56`); `active_only` filters `is_active IS true` (`:58-59`). Called by both `count_configs` and `query_configs`. Calls `codemie.core.db_utils.escape_like_wildcards`.
- **`count_configs(session, filters) -> int`** — `:63-66`. Counts `select(func.count())` over the `_apply_filters` subquery; no ORDER BY, no pagination.
- **`query_configs(session, filters, page=0, per_page=20, *, sort_by=None, sort_order="asc") -> list[MCPConfig]`** — `:68-92`. Applies filters, then the ORDER BY, then `offset(page*per_page).limit(per_page)`.
  - **Default path (`sort_by is None`), `:85-86`**: `ORDER BY usage_count DESC, collate(name, "C") ASC, id ASC`. `sort_order` is ignored here (documented in docstring `:80-81`). Matches the task's description of the default order.
  - **`sort_by` set, `:87-90`**: `primary = _SORT_COLUMN_MAP[sort_by]`, descending if `sort_order == "desc"` else ascending (any value other than `"desc"` is ascending), then `id ASC` as tie-breaker. So `sort_by="name"` is `ORDER BY lower(name) {ASC|DESC}, id ASC`. Matches the task's description.
  - An unknown `sort_by` value raises `KeyError` at `:88` (no guard). Only reachable if a caller bypasses the `Literal` type.
- **`MCPConfig.usage_count`, `MCPConfig.name`, `MCPConfig.id`, `MCPConfig.categories`, `MCPConfig.description`, `MCPConfig.is_public`, `MCPConfig.is_active`** — referenced from the repository (`:33-59, :86, :90`). Model defined at `src/codemie/rest_api/models/mcp_config.py:197`. Column types were not inspected in this pass.
- **`MCPConfigListFilters`** (frozen dataclass) — `src/codemie/rest_api/models/mcp_config.py:399-406`. Fields: `category`, `search`, `is_public`, `active_only=True`. Consumed by the repository and built in `list_configs`.

Consumers, by call site:

- `src/codemie/service/mcp_config_service.py:771-780` — `MCPConfigService.list_configs` (`:733`, classmethod). Opens one `get_session()`, calls `count_configs(session, filters)` at `:772` and `query_configs(session, filters, page, per_page, sort_by=sort_by, sort_order=sort_order)` at `:773-780`. Both calls share one session and one `filters` object. The result is wrapped as `MCPConfigListResponse` (`:782-787`, model at `mcp_config.py:387`).
- `list_configs` is called from two places in `src/codemie/rest_api/routers/mcp_config.py` (codegraph reports 2 callers; not opened in this pass). The router's `sort_by` parameter type is not verified here.

Caller counts, stated with their limit: codegraph's blast-radius lines report **8 callers** of `count_configs` and **2 callers** of `query_configs`, both attributed to `mcp_config_service.py`. Only one production call site for each (`:772` and `:773`) was resolved in source. The other `count_configs` edges are test functions in `tests/codemie/repository/test_live_mcp_config_repository.py` and `tests/codemie/repository/test_mcp_config_repository.py` (the `calls` relationships list `test_*` functions). Treat the "8" as the total including tests, not as 8 production sites.

**Distance from purpose today**: The default-order branch and the `sort_by=name` branch already exist in this file in the state the task describes (usage DESC, then C-collated name, then id; and lowercased name with direction, then id). No other sort key exists in the repository.

**Rules applied**: filters are AND-combined in `_apply_filters`; NUL terms short-circuit to an empty result; search is a case-insensitive substring over name and description; `active_only` defaults to True at the dataclass and at `list_configs` (`mcp_config_service.py:740`).

### Decisions Already in the Code

- **Count and page share one filter path** — `_apply_filters` is the only place conditions are added (docstring `:38`). Convention: new predicates go there, not into `count_configs` or `query_configs` separately.
- **Name sort is case-insensitive by `lower(name)`; default order is case-sensitive code-point by `COLLATE "C"`** — `:33` and `:86`. Two different collations for the two paths. Alternative (not in code): one collation for both. Reason recorded in comments: `:31` ("Case-insensitive name; ties are broken by id in query_configs") and `:80` ("code-point order (``COLLATE "C"``)"). No further reason recorded.
- **Ties are always broken by `id ASC`** — `:86` and `:90`. Recorded reason: none found beyond the comment at `:31`.
- **Pagination is offset-based in SQL** — `:92` (`offset`/`limit`). Count is a separate query (`:66`), so `total` and the page are two statements in one session, not one snapshot transaction (no explicit transaction in the repository).
- **`sort_order` is a no-op when `sort_by` is None** — `:80-81`, `:757` in the service docstring. Recorded in both docstrings.

### Task Statements Checked Against the Code

- "The default ORDER BY is now usage_count DESC, name COLLATE C, id" — **holds**. `mcp_config_repository.py:86`.
- "sort_by=name is lower(name) per sort_order, then id" — **holds**. `:33` and `:88-90`. Direction is DESC only when `sort_order == "desc"`; the service default is `"asc"` (`mcp_config_service.py:742`).
- "Filtering, sorting and paging run in SQL through one session" — **holds**. `mcp_config_service.py:771-780` opens one `get_session()` for both queries (`:747` docstring).

### Consumers of Changed Contracts

The contract named by the top-up is `MCPConfigRepository.query_configs` (signature and ordering) and `count_configs` (filter parity with the page).

- `query_configs` — 2 codegraph-reported callers, both in `mcp_config_service.py` (`:773`). Test consumers: `tests/codemie/repository/test_live_mcp_config_repository.py` (incl. `test_default_order_puts_most_used_first`, `_ids` helper, `test_concatenated_pages_equal_full_set`, `test_zeta_is_never_before_alpha`, `test_search_percent_is_literal`, `test_is_public_false_returns_private_only`).
- `count_configs` — production caller `mcp_config_service.py:772`; test consumers as above, plus `test_category_is_case_sensitive`, `test_page_past_end_is_empty_with_full_total`, `test_trailing_backslash_matches_nothing_without_raising`, `test_nul_in_search_gives_empty_page_not_error`, `test_total_for_default_filters`.
- `MCPConfigRepository` class and the `mcp_config_repository` singleton — only `mcp_config_service.py` imports it in production (line 34). Module-level `mcp_config_repository` is used at `:772`/`:773`.
- `MCPConfigListFilters` — consumed by `list_configs` (`mcp_config_service.py:764`) and the repository; tests instantiate it in the test files above.
- `MCPConfigListResponse` — 5 callers in `src/codemie/rest_api/routers/mcp_config.py` and `src/codemie/service/mcp_config_service.py`; test `tests/codemie/rest_api/routers/test_mcp_config_list_sort.py`.
- Still unchecked in this pass: whether the router passes `sort_order` with a value other than `"asc"`/`"desc"`, and the `MCPConfig.usage_count` default and nullability. Both are outside this file.

**Test coverage of the default and name paths**: `tests/codemie/repository/test_live_mcp_config_repository.py` (live DB) asserts default usage order and name ordering; `tests/codemie/repository/test_mcp_config_repository.py` and `tests/codemie/service/test_mcp_config_service_list.py` are modified in the working tree (per git status) and were not opened.

### Architecture and Layers Affected

- Repository layer: `src/codemie/repository/mcp_config_repository.py` (the file above).
- Service layer: `src/codemie/service/mcp_config_service.py` `list_configs` (`:733-787`) and `_to_response` (`:861`).
- Model layer: `src/codemie/rest_api/models/mcp_config.py` — `MCPConfigSortBy` (`:396`), `MCPConfigListFilters` (`:399`), `MCPConfigListResponse` (`:387`), `MCPConfig` (`:197`).

### Integration Points

- SQLModel `Session` via `codemie.clients.postgres.get_session` (service side, `:771`).
- `codemie.core.db_utils.escape_like_wildcards` (repository `:24`, `:47`).
- Not in this repository's reach: the PostgreSQL collation `"C"` must exist on the target database. Nothing in the repository configures it.

### Patterns and Conventions

- Repository as a plain class with a module-level singleton (`:95`); service calls the singleton, not the class.
- Predicates centralised in a staticmethod used by both count and page (`:36-38`).
- Sort columns are a dict map keyed by the public sort name (`:32-34`), so a new key is a map entry plus a `MCPConfigSortBy` literal.

---

## 3. Documentation Findings

No guides found under `.ai-run/guides/**` relevant to this path (not searched in depth in this top-up; the file is documented by its own docstrings at `:15`, `:31`, `:38`, `:80-82`).

### Guides and Architecture Docs
No guides found — conventions derived from code exploration.

### Architectural Decisions
None recorded beyond the docstrings cited above.

### Derived Conventions
- Filters live only in `_apply_filters` (`:38`).
- Ties broken by `id ASC` (`:31`, `:86`, `:90`).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/repository/test_live_mcp_config_repository.py` — live-DB tests for `query_configs` and `count_configs`: default usage order, name ordering, pagination concatenation, category case sensitivity, NUL handling, LIKE escaping, `is_public`, `active_only`.
- `tests/codemie/repository/test_mcp_config_repository.py` — modified in the working tree; not opened.
- `tests/codemie/service/test_mcp_config_service_list.py` — modified in the working tree; not opened.
- `tests/codemie/rest_api/routers/test_mcp_config_list_sort.py` — router sort tests; not opened.

### Testing Framework and Patterns
Not verified in this top-up.

### Coverage Gaps
- `sort_order` values other than `"asc"`/`"desc"`, and an unknown `sort_by`, are not covered by any test identified here (`:88` would raise `KeyError`).

---

## 5. Configuration and Environment

No environment variables or config files govern `MCPConfigRepository` directly. Database connection comes from the shared `get_session()` in `codemie.clients.postgres` (not inspected in this pass).

### Environment Variables
None found for this file.

### Configuration Files
None found for this file.

### Feature Flags and Deployment Concerns
None found for this file.

---

## 6. Risk Indicators

- `src/codemie/repository/mcp_config_repository.py:88` — unknown `sort_by` raises `KeyError`; the guard is only the `Literal` type on `MCPConfigSortBy` (`mcp_config.py:396`). Other callers reaching the repository directly bypass that type check.
- `src/codemie/repository/mcp_config_repository.py:89` — any `sort_order` other than `"desc"` is treated as ascending; no validation.
- `src/codemie/repository/mcp_config_repository.py:86` and `:33` — two collations for name (`COLLATE "C"` by default, `lower()` for `sort_by=name`); the default order and the name sort disagree on case handling for mixed-case names.
- `src/codemie/repository/mcp_config_repository.py:66` and `:92` — count and page are separate statements (no shared transaction) in one session; a write between them can make `total` and the page disagree.
- Test gaps listed in Section 4.

---

## 7. Summary for Complexity Assessment

`MCPConfigRepository` is a single 95-line file with two query methods (`count_configs`, `query_configs`) and one filter staticmethod (`_apply_filters`). The top-up's stated default ORDER BY and `sort_by=name` ORDER BY both match the source at lines 85-90. The only production consumer is `MCPConfigService.list_configs` (`mcp_config_service.py:771-780`), which calls both methods in one session. The repository's sort surface is a single key, `name`, so adding a sort key touches `_SORT_COLUMN_MAP`, `MCPConfigSortBy`, and the service signature together.

Tests for the default order and the name order exist in the live repository test file. The service and router sort tests were modified in the working tree and were not opened in this pass. Key risk factors are the unvalidated `sort_order` and `sort_by` at the repository boundary, and the two different name collations between the default and the `sort_by=name` paths.

---

## 8. External References

None named by the task outside this repository. The named path is inside the repository and was researched directly.

---

## Open items for the caller

- Router callers of `list_configs` (2 per codegraph) not opened; their `sort_by` and `sort_order` parsing is unverified.
- `MCPConfig.usage_count` column definition and default not inspected.
- Production-caller count of `count_configs` (8 per codegraph) includes test functions; the only resolved production call site is `mcp_config_service.py:772`.
