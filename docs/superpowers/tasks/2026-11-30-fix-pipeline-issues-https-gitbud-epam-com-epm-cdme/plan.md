# Plan: clear the 4 strict-ruff issues in the MCP list sort (MR 4769)

Spec: `spec.md` in this directory. Commit per task using the repository's existing convention.

Comment-only change. No signature, default, `Query(...)` argument or logic edits. Noqa style is ` - reason` (repo convention), one rule per comment, placed on the line the gate reports. For each task, after editing run `ruff format` on the file first, then run the strict gate `scripts/check_ruff_changed.py` last, because format can move a comment off the reported line. If it does, re-place the comment on the reported line.

## Task 1 — Repository PLR0913 noqa

Files: `src/codemie/repository/mcp_config_repository.py:68`

- Append `# noqa: PLR0913 - flat filters mirror the query params` to the `def query_configs(` line.
- Test-first: yes — the strict ruff gate reports PLR0913 at `mcp_config_repository.py:68` before the change and nothing for this file after it. Existing `tests/codemie/repository/test_mcp_config_repository.py` must pass unmodified.

## Task 2 — Service PLR0913 noqa

Files: `src/codemie/service/mcp_config_service.py:727`

- Append `# noqa: PLR0913 - flat filters mirror the query params` to the `def list_configs(` line.
- Test-first: yes — the strict ruff gate reports PLR0913 at `mcp_config_service.py:727` before the change and nothing for this file after it. Existing `tests/codemie/service/test_mcp_config_service_list.py` must pass unmodified.

## Task 3 — Router PLR0913 and B008 noqa

Files: `src/codemie/rest_api/routers/mcp_config.py:154` and `:162`

- Append `# noqa: PLR0913 - FastAPI route: one parameter per query parameter` to the `def list_mcp_configs(` line (154).
- Append `# noqa: B008 - FastAPI dependency injection` to the `sort_by: MCPConfigSortBy | None = Query(None, ...)` line (162). If that `Query(` call spans lines, put the comment on the line the gate reports (col 39).
- Test-first: yes — the strict ruff gate reports PLR0913 at line 154 and B008 at line 162 before the change and neither after it, with no new issue in the file. Existing `tests/codemie/rest_api/routers/test_mcp_config_list_sort.py` must pass unmodified, and the OpenAPI query contract stays unchanged.

## Self-review

negative-constraints: honored. Spec non-goals (no parameter objects or `Annotated` Query, no other `Query`/`Depends` edits, no pre-existing issue fixes, no `pyproject.toml` or gate script change, no behavior change) are met by Tasks 1-3, which only add comments on the 4 reported lines. No task touches config or the other `Query` defaults. Arch-review plan note (format before the gate, gate last) is applied in the header.
