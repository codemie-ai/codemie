# Technical Research

**Task**: mcp-config delete 409 FK RESTRICT linked counts MCPConfigService
**Generated**: 2026-12-07
**Research path**: codegraph

---

## 1. Original Context

EPMCDME-18261 (Bug, Minor): MCP configs API: DELETE /v1/mcp-configs/{id} refused by the FK RESTRICT race returns 409 with string details ("Assistants, skills and workflows reference this configuration") instead of dict {linked_assistants_count, linked_skills_count, linked_workflows_count} as the normal in-use path does. Fallback in src/codemie/service/mcp_config_service.py:775-781 vs normal path :766-768. Tests tests/codemie/service/test_mcp_config_delete_sort_postgres.py:162,197 assert dict shape; no test covers the string branch. UI toast formatter (codemie-ui utils/formatDeleteError.ts:33-46) reads counts. Expected: every 409 from DELETE has same dict shape. Race not reproducible on demand.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: a refused delete tells the admin how many assets block it, in one shape.
- `MCPConfigService.delete` (`src/codemie/service/mcp_config_service.py:740-786`), called only by router `delete_mcp_config` (`src/codemie/rest_api/routers/mcp_config.py:281-306`, admin only).
  - Normal in-use path (`:763-770`): one Session, `SELECT ... FOR UPDATE` on the config row, `_locked_link_counts` (`:802`); if any count is non-zero it raises 409. `message` is "Cannot delete MCP configuration in use: Assistants N, Skills N, Workflows N" via `_linked_summary` (`:795`). `details=linked` is a dict keyed by `response_field`. `help` is "Remove this MCP server from all <_asset_names()> before deleting".
  - Fallback (`:775-783`): `except IntegrityError` wraps the whole `with Session` block. It logs a warning and raises 409 with a fixed `message`, `details=f"{_asset_names().capitalize()} reference this configuration"` (a string) and the same `help`. It carries no counts. Per the comment on `:776`, the transaction has rolled back and nothing is deleted.
  - The except sits outside the `with Session` block, so the session is closed when the handler runs. `linked` is local to the try and not in scope in the handler.
- Count registry: `MCPConfigService.LINKED_ASSET_TYPES` (`:962-982`), three `LinkedAssetType` entries (assistants, skills, workflows) with fields `asset_type`, `row_table`, `response_field`, `counter`, row model and id column.
  - Counters: `AssistantRepository().count_linked_by_mcp_config` (`:84`), `SkillRepository.count_linked_by_mcp_config` (`skill_repository.py:361`), `_count_workflow_links` (`:97`). All three have the signature `(Session, list[str]) -> dict[str,int]` and use `count_assets_using_config` over the projection tables.
  - `_locked_link_counts` (`:802`) counts inside the caller's locking transaction.
  - `_linked_counts(config_ids)` (`:985-1006`) opens its own Session, runs each type in a SAVEPOINT, and returns None for a type whose count fails. It is used by list, sort and `_apply_linked_counts`.
- `ExtendedHTTPException` (`src/codemie/core/exceptions.py:44-69`): `details: str | dict`. The docstring says `str`, the signature accepts dict. The app handler is `extended_http_exception_handler` (`src/codemie/rest_api/main.py:1774`), which serializes it.
- UI consumer (outside this repo): `codemie-ui/src/pages/settings/administration/utils/formatDeleteError.ts:33-46`. For an object `details` it reads the three count keys when they are numbers and returns "Cannot delete: used by N assistants, ...". Otherwise it falls back to `parsed.message || parsed.help || 'Failed to delete MCP server'`. A string `details` is therefore ignored, and the toast shows `message` ("Cannot delete MCP configuration in use") with no counts. The task's line numbers (33-46) match.

Other touched code: none beyond the above.

### Decisions Already in the Code
- 409 body shape: `details` is the per-type count dict keyed by response field names (`:768`). Introduced in EPMCDME-16490 and extended to workflows in EPMCDME-16640. The `docs/superpowers/tasks/2026-11-05-EPMCDME-16490-mcp-tables/lens-blind.local.md` review already flagged "IntegrityError branch still returns a string". The reason for leaving it is none found. The 16640 task-5 report says "IntegrityError details built via _asset_names()" and treats it as a string.
- Convention: the asset-type list lives in one registry (`LINKED_ASSET_TYPES`). Prose and counts are derived from it (`_asset_names`, `_linked_summary`, `_locked_link_counts`).
- The fallback runs after rollback, so no count exists at that point. Any count needs a read that runs after the failed transaction. The existing out-of-transaction reader is `_linked_counts` (own Session, SAVEPOINT per type, None on failure).

### Task Statements Checked Against the Code
- "Fallback at :775-781 returns string details": holds (`:781`).
- "Normal path :766-768 returns dict": holds (`:765-770`, `details=linked`).
- "Tests :162,197 assert dict shape": holds (`test_mcp_config_delete_sort_postgres.py:162`, `:197`, also `:315`).
- "No test covers the string branch": contradicted in part. `test_an_fk_violation_at_the_end_is_a_409_and_deletes_nothing` (`:323-342`) and `test_a_stale_count_never_strips_the_id_from_an_enabled_custom_copy` (`:345-354`) reach the IntegrityError branch by stubbing counters to return 0. Both assert only `error.code == 409`, rollback and row state. Neither asserts `details`, so the string shape itself is unasserted.
- "UI reads counts": holds (see formatDeleteError.ts above). A string `details` makes the toast drop the counts.
- "Race not reproducible on demand": the stubbed-counter tests above reproduce the same branch deterministically. The real race is blocked by the row lock for writers that take the share lock, per the comment at `:757`.

### Consumers of Changed Contracts
Contract: the 409 `details` of DELETE /v1/mcp-configs/{id}.
- `formatDeleteError.ts:33-46` (codemie-ui), which reads dict keys and ignores a string.
- Tests asserting the dict: `test_mcp_config_delete_sort_postgres.py:162`, `:197`, `:315`.
- Tests asserting only the code on the fallback: `:339`, `:353`.
- Router docstring `routers/mcp_config.py:295` says "409 (and per-type counts)".
- OpenAPI baseline: not checked; `details` is typed `str | dict` in the exception, and the router returns `dict`.
- No other caller of `MCPConfigService.delete` found in src (only the router at `:306`). Other searches found no other emitter of the string "reference this configuration".

### Architecture and Layers Affected
Service layer (`MCPConfigService`), router (docstring only), and the Postgres-backed service tests.

### Integration Points
Repositories (`AssistantRepository`, `SkillRepository`, `count_assets_using_config`), projection tables `assistant_mcp_servers`, `skill_mcp_servers` and `workflow_mcp_servers` with FK RESTRICT to `mcp_configs`, and the UI toast.

### Patterns and Conventions
Classmethod service, `ExtendedHTTPException(code, message, details, help)`, registry-driven counts, `begin_nested` per type for failure isolation.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/development/error-handling.md`, `.ai-run/guides/api/endpoint-conventions.md` and `.ai-run/guides/testing/testing-service-patterns.md` exist and were not read in depth. `.ai-run/guides/integration/mcp-integration.md` was listed and not read. Prior task docs under `docs/superpowers/tasks/2026-11-05-EPMCDME-16490-mcp-tables/` and `2026-11-10-EPMCDME-16640-workflow-mcp-projection-table/` record the design.

### Architectural Decisions
AC13 of 16490: "delete returns 409 with per-type counts, atomic, FK violation 409".

### Derived Conventions
See Section 2.

---

## 4. Testing Landscape

### Existing Coverage
`tests/codemie/service/test_mcp_config_delete_sort_postgres.py` covers delete, the 409 counts, the lock wait, FK violation (code only), rollback and count failure. `tests/codemie/service/test_mcp_config_linked_counts_postgres.py` and `tests/codemie/service/test_mcp_config_service_linked_counts.py` cover counts.

### Testing Framework and Patterns
pytest with a real Postgres (`pg_engine` fixture). `_with_overrides(monkeypatch, <response_field>={"counter": ...})` stubs the registry counters. `_delete_error` returns the raised exception.

### Coverage Gaps
No assertion on `details` for the IntegrityError branch.

---

## 5. Configuration and Environment

### Environment Variables
None specific. Tests need Postgres (see project memory on `TEST_LOCAL_PG_URL`).

### Configuration Files
None.

### Feature Flags and Deployment Concerns
None found.

---

## 6. Risk Indicators

- Task statement "no test covers the string branch" is partly contradicted: the branch is exercised without a `details` assertion (Section 2).
- The fallback runs with no counts available. Speculative: obtaining them needs a read after rollback, and `_linked_counts` can return None for a type (the Section 2 shape for such a case is not defined by existing code).
- Speculative: counts read after the failed transaction can differ from what blocked the delete, or all be 0 if the blocking row vanished.
- The stubbed-counter tests deliberately return 0 counts, so a recount after rollback would find a non-zero count where those tests set the stub (the stub applies to `asset.counter()` and so also to `_linked_counts`), which interacts with any new assertion.
- `ExtendedHTTPException` docstring says `details (str)` while the type accepts dict (docs mismatch only).
- The UI repo is outside this repo; the verdict on its handling of dict is based on reading `formatDeleteError.ts` only.

---

## 7. Summary for Complexity Assessment

The change surface is one `except IntegrityError` branch in `MCPConfigService.delete` (`mcp_config_service.py:775-783`), plus service tests in one Postgres test file. The router and the UI formatter already handle the dict shape, and the registry and count helpers exist. No new layers are involved.

There is little technical novelty. The count registry, `_linked_counts` (out-of-transaction, failure-tolerant) and `_locked_link_counts` already exist. The one open point is that the fallback has no counts in scope, because the transaction has rolled back and the Session is closed.

Test posture: the branch is reachable deterministically through stubbed counters in existing tests (`:323`, `:345`), which assert code and rollback but not `details`. Risks are small: count availability after rollback, and interplay with counter stubs in tests.

---

## 8. External References

`codemie-ui/src/pages/settings/administration/utils/formatDeleteError.ts` named by the task, resolved at `C:\Epam\codemie-dev\codemie-ui\src\pages\settings\administration\utils\formatDeleteError.ts`. Facts: `details` as an object yields "Cannot delete: used by N assistants, N skills, N workflows" from numeric keys `linked_assistants_count`, `linked_skills_count`, `linked_workflows_count` (lines 18-22, 37-43). Any other shape falls back to `message || help || 'Failed to delete MCP server'` (line 45). The interface allows `details?: string | object | null` (line 26).
