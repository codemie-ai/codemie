# MCP delete 409: one details shape on the FK-violation path (EPMCDME-18261)

Commit per task using the repository's existing convention. Validation (lint, full tests) is owned by the calling flow. Tests need real Postgres per `.ai-run/guides/testing/testing-patterns.md`; never pass `--skip-enterprise`.

Requirements: `story.md` (AC1-AC6, D5). No UI change, no locking change.

## Task 1 — Recount after rollback and share the 409 construction

**Files:** `src/codemie/service/mcp_config_service.py` (`delete` :755-783, `_linked_summary` :795, `_linked_counts` :985)

Test-first: yes — the stubbed-counter tests in Task 2 fail against the current string `details`.

- [ ] Add `_in_use_error(cls, linked: dict[str, int]) -> ExtendedHTTPException` that builds the existing in-use 409 (message via `_linked_summary`, `details=linked`, current help). Use it in the normal path (:765-770); behavior must stay byte-identical (AC1).
- [ ] Add `_recount_after_conflict(cls, config_id) -> dict[str, int] | None`: call `_linked_counts([config_id])`. Return `None` if any type is `None`. Otherwise return a flat dict `{asset.response_field: counts[field].get(config_id, 0)}` over `LINKED_ASSET_TYPES`.
- [ ] In `except IntegrityError` (:775-783), after the log line, call the recount. If the result is not None and `any(values)`, raise `_in_use_error(recount) from exc`. Otherwise raise 409 with `message="MCP configuration was modified by another request while deleting. Nothing was deleted. Please retry."`, `details={asset.response_field: None for asset in LINKED_ASSET_TYPES}` (all three keys, never 0, never mixed), and `help` repeating the retry advice (e.g. "Retry the delete; nothing was changed"). Keep `from exc`.
- [ ] Optional, only if trivial: fix the stale `details (str)` wording in the `ExtendedHTTPException` docstring (`src/codemie/core/exceptions.py:44-69`) to `str | dict`. Router docstring already says per-type counts; leave it.

## Task 2 — Assert the 409 shape on the FK-violation path

**Files:** `tests/codemie/service/test_mcp_config_delete_sort_postgres.py` (:323, :345; helpers `_with_overrides`, `_delete_error`, `_add_assistant`, `entry`, `_config_exists`)

Test-first: yes — each new or extended assertion fails before Task 1 (string `details`, old message).

- [ ] In `test_an_fk_violation_at_the_end_is_a_409_and_deletes_nothing` (:323) and `test_a_stale_count_never_strips_the_id_from_an_enabled_custom_copy` (:345): the stubs return 0 for the guard and the recount, so assert the all-null case: `error.details == {"linked_assistants_count": None, "linked_skills_count": None, "linked_workflows_count": None}` and `error.message` equals the retry message. Keep the existing rollback and row assertions.
- [ ] New test, recount non-zero (AC2): `_add_assistant([entry("link", LIVE), entry("off", LIVE, enabled=False)])`. Override `linked_assistants_count` with a counter factory that closes over a call list. The first call (the in-transaction guard) returns zeros. Later calls (the recount via `_linked_counts`) return `{id: 1}`. Stubbing `counter()` affects both calls, so the stub must be stateful, not a constant. Skills and workflows keep their real counters (0). Assert `details == {"linked_assistants_count": 1, "linked_skills_count": 0, "linked_workflows_count": 0}`, `error.message == "Cannot delete MCP configuration in use: Assistants 1, Skills 0, Workflows 0"`, status 409, and the config and link rows are still there.
- [ ] New test, one type unreadable (AC3): same setup, guard returns 0, and on the second call `linked_skills_count`'s counter raises `RuntimeError`. Assistants' recount is non-zero, so the test proves a mix is never emitted. Assert `details` has all three keys `None`, the retry message, and that nothing was deleted. Stateful stub as above.

## Negative-constraint pass

- No UI change (NG1): no task touches `codemie-ui`.
- No locking or race fix (D6/NG4): Task 1 only reads after rollback; `delete`'s lock and transaction are untouched.
- Not 0 and not a mix (AC3/D5): Task 1's all-or-nothing rule; Task 2's partial-read test.
- Other errors unchanged (NG3): not-found path untouched.
- Status stays 409 (D4): both branches use `HTTP_409_CONFLICT`.
- Tests are not run with `--skip-enterprise`: noted in the header.
