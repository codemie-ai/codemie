# Spec: Clear the 4 strict-ruff issues in the MCP list sort (MR 4769, EPMCDME-15540)

## Problem

The `build` job fails on the strict ruff gate (`scripts/check_ruff_changed.py`) with 4 new issues in files changed by the MR:

- PLR0913 at `src/codemie/repository/mcp_config_repository.py:68` (`query_configs`, 6 > 5)
- PLR0913 at `src/codemie/rest_api/routers/mcp_config.py:154` (`list_mcp_configs`, 9 > 5)
- B008 at `src/codemie/rest_api/routers/mcp_config.py:162` (`Query()` default of `sort_by`)
- PLR0913 at `src/codemie/service/mcp_config_service.py:727` (`list_configs`, 8 > 5)

## Approach

Add inline suppressions on the exact line each issue is reported on, following repo precedent (about 149 existing uses; analysis section 2, "Decisions Already in the Code"):

- `# noqa: PLR0913 - <reason>` on each of the three `def` lines. Reasons: router "FastAPI route: one parameter per query parameter" (as `routers/cli_analytics.py:792`); service and repository "flat filters mirror the query params" (as `activity_repository.py:141`).
- `# noqa: B008 - FastAPI dependency injection` on line 162 (as `routers/admin.py:393`).

No signature, logic, default, bound or description changes. If `ruff format` moves a comment off the reported line, the comment is re-placed on the reported line.

## Acceptance criteria

1. `scripts/check_ruff_changed.py` reports none of the 4 issues, and no new issue appears in the three files.
2. Each suppression is on the line the tool reports, names a single rule and carries a ` - reason` in the repo style.
3. The diff is comment-only: no change to any signature, default, `Query(...)` argument, call site or logic.
4. The OpenAPI query contract of `GET /v1/mcp-configs` (names, defaults, bounds, descriptions) is unchanged.
5. The existing tests `tests/codemie/repository/test_mcp_config_repository.py`, `tests/codemie/service/test_mcp_config_service_list.py` and `tests/codemie/rest_api/routers/test_mcp_config_list_sort.py` pass unmodified.

## Non-goals

- Refactoring signatures into parameter objects or `Annotated[..., Query()]`: it would break the keyword-based assertions in the router test and leaves the router's PLR0913 in place (analysis section 6).
- Converting the other `Query(...)` defaults or `Depends(authenticate)` in `mcp_config.py`.
- Fixing the 25 pre-existing ruff issues.
- Changing ruff or `pyproject.toml` configuration (including the B008 ignore) or the gate script.
- Any endpoint, service or repository behavior change.

## Decisions

- Inline `noqa` with a reason over refactoring to a parameter object or `Annotated` Query: does the fix need a signature change? No; the repo precedent covers these cases and it keeps the OpenAPI contract and test call shapes intact.
- Inline per-line `noqa` over a `per-file-ignores` entry in `pyproject.toml`: where does the suppression live? Next to the code, so it stays scoped to these 4 lines.
- B008 suppressed only on line 162, the one the gate reports, over annotating every `Query(...)` default: the other lines are not reported, so they stay untouched.

## Risks

- A formatter pass could move a comment off the reported line; verify by re-running the gate after formatting.
