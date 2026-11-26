# Chat datasource override (EPMCDME-17508) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** Optional `context_override` on `AssistantChatRequest` replaces `assistant.context` for one chat request.

**Architecture:** One resolver in `ToolkitService` turns ids into READ-checked `IndexInfo` rows at the top of `add_context_tools`. Builders get an optional `index` kwarg: when set, that exact row and `index.project_name` are used and no name lookup runs. Own entries keep the name-based path unchanged.

**Tech Stack:** Python, pydantic, SQLModel `IndexInfo`, `Ability`, pytest.

**Spec:** `docs/superpowers/tasks/2026-11-20-datasource-override-request/spec.md` (ticket: `docs/tickets/EPMCDME-5060.md`)

Commit per task using the repository's existing convention. Tests follow `.ai-run/guides/testing/testing-patterns.md`; new tests go in `tests/codemie/service/tools/`. Whole-suite gates and browser checks are run by the calling flow, not here.

## Global Constraints
- 422 via `ExtendedHTTPException(code=422, message=f"Invalid datasource: {id}")`, identical for unknown and unreadable.
- `ToolExecutionService`, the workflow path (`assistant_service.py:1005`) and the response schema are not changed (NG2, NG3).
- No `_find_index` / `_find_code_index` / `filter_by_repo_name` call for override entries.
- `[]`, `None`, absent are equal: `assistant.context` is used.
- No cap on list length. Git-tools warning stays log-only.

## Review Focus
- Duplicate-(project, repo) rows, one unreadable and newer: only the named readable row is used (Task 4, AC8).
- Mixed valid/invalid list: 422 and no builder called (Task 3).
- Sub-assistant of an orchestrator keeps its own datasources (Task 5).
- Override has no CODE datasource while Git tools are on: warning only, no error (Task 4).
- Elasticsearch not configured with a KB/CODE override: same `ToolException` as today (Task 4).

---

### Task 1: Regression baselines on current main (AC3, AC5)

**Files:**
- Create: `tests/codemie/service/tools/test_toolkit_service_context_baseline.py`
- Create: `tests/codemie/service/tools/test_tool_execution_multikind_baseline.py`

**Interfaces:** Produces baseline tests that must pass unchanged after every later task.

Test-first: no — characterization tests of existing behavior; they must pass on unmodified main before any production change.

- [ ] Write `test_add_context_tools_without_field_kb_code_provider`: assistant with one KB, one CODE, one PROVIDER `Context`; patch `ToolkitService._find_index`, `_find_code_index`, the toolkit factories and `ElasticSearchClient.is_configured`; assert the tool names and the lookup args `(assistant.project, context.name)` per kind. Mirror the patching style of `test_toolkit_service_git_datasource_warning.py`.
- [ ] Write the AC5 baseline: tool-invoke and datasource search on a KB + CODE + PROVIDER assistant through `ToolExecutionService` (see `tool_execution_service.py:246,330,499`) return the current results.
- [ ] The CODE tool-invoke path calls `AssistantService._get_code_fields` (`tool_execution_service.py:339`), whose only definition is on `ToolkitService`. If that test fails on main, mark it `xfail(strict=True, reason="known failure on main, AC5/AR-4")` and list it in the final report; do not fix it here.
- [ ] Run both files on unmodified main; expect PASS (plus the recorded xfail, if any).

### Task 2: `context_override` request field (AC4 part)

**Files:**
- Modify: `src/codemie/core/models.py` (`AssistantChatRequest`, next to `skill_ids` ~756)
- Test: `tests/codemie/core/test_assistant_chat_request_context_override.py`

**Interfaces:** Produces `AssistantChatRequest.context_override: Optional[list[str]]`, default None, wire alias `contextOverride`.

Test-first: yes — failing test: `AssistantChatRequest(text="x", context_override=["a"])` and `model_validate({"text": "x", "contextOverride": ["a"]})` both expose `context_override == ["a"]`; default is None. Fails now because the field is unknown.

- [ ] Write tests: default None, snake and camel names, `[]` kept as `[]`.
- [ ] Run, expect FAIL.
- [ ] Add `context_override: Optional[list[str]] = Field(default=None, description=...)`. Description: datasource ids that replace the assistant's own datasources for this request; any datasource the user can read is accepted, including other projects; empty or absent means the assistant's own.
- [ ] Run, expect PASS.

### Task 3: Resolver and validation in `ToolkitService` (AC2, AC7)

**Files:**
- Modify: `src/codemie/service/tools/toolkit_service.py` (import `ExtendedHTTPException`, `Ability`, `Action`, `IndexInfo`; new classmethod near `_ensure_context_retrieval_available` ~1248)
- Test: `tests/codemie/service/tools/test_toolkit_service_context_override.py`

**Interfaces:** Produces `ToolkitService._resolve_context_override(ids: list[str], user: User) -> list[IndexInfo]`: dedupes keeping first-seen order, `IndexInfo.find_by_id` per id, `Ability(user).can(Action.READ, index)`, raises `ExtendedHTTPException(422, "Invalid datasource: <id>")` on the first unknown or unreadable id.

Test-first: yes — failing tests: unknown id and unreadable id both raise 422 with the same text; mixed list `[good, bad]` raises; `["a", "b", "a"]` resolves to `[a, b]`.

- [ ] Write the three tests with `find_by_id` and `Ability` patched.
- [ ] Run, expect FAIL (attribute missing).
- [ ] Implement the classmethod; module-level `Ability`/`Action` imports follow the existing usage in `rest_api/routers/index/queries.py:139`.
- [ ] Run, expect PASS.

### Task 4: Wire the override into `add_context_tools` and builders (AC1, AC4, AC6, AC8)

**Files:**
- Modify: `src/codemie/service/tools/toolkit_service.py`: `add_context_tools` (1253-1321), `_add_kb_tools` (1517), `_add_provider_context_tools` (1541, `project_id` ~1595), `_add_code_tools` (1607), `_add_git_related_tools` (1692, `project_name` ~1726), `_get_code_fields` (1756)
- Test: `tests/codemie/service/tools/test_toolkit_service_context_override.py`

**Interfaces:**
- Consumes: `_resolve_context_override` (Task 3), `Context.index_info_type(index)` (`rest_api/models/assistant.py:127`) to pick the builder from `index_type`.
- Produces: optional kwarg `index: IndexInfo | None = None` on the four builders and on `_get_code_fields`. When set: skip `_find_index`/`_find_code_index`, use the row as `kb_index` / provider datasource / source of `CodeFields` (`app_name=index.project_name`, `repo_name=index.repo_name`, `index_type`, `repo_type` from the row), and `index.project_name` for provider `project_id` and Git credentials. The override loop builds `Context(context_type=Context.index_info_type(index), name=index.repo_name)` per entry and keeps `_ensure_context_retrieval_available`.

Test-first: yes — failing tests:
- override `[kb_id]` on an assistant owning KB+CODE gives only the KB tool and no call to `_find_index`;
- `context_override=[]` gives exactly the Task 1 baseline result (AC4);
- per kind, an override index from project B on an assistant of project A gives `app_name` / `project_id` / Git `project_name` == B, with a same-named repo in A present and unused (AC6);
- AC8: two rows with the same project and repo, the newer one unreadable; the request names the readable id; the KB/CODE/provider builder receives that row and `filter_by_project_and_repo` is never called;
- an override with no CODE entry and Git tools enabled logs the warning and does not raise;
- ES not configured with a KB override raises the existing `ToolException`;
- when `_resolve_context_override` raises, no builder is called.

- [ ] Write the tests above.
- [ ] Run, expect FAIL.
- [ ] Add the `index` kwarg to the builders. The own-entry branch (index None) stays byte-identical in behavior.
- [ ] In `add_context_tools`: `entries = resolve(request.context_override)` when truthy, else iterate `assistant.context` as today. Resolution runs before the loop, so nothing is built when it fails.
- [ ] Run the new file, then `test_toolkit_service.py`, `test_toolkit_service_git_datasource_warning.py` and the Task 1 baselines; expect PASS.

### Task 5: Sub-assistants ignore the override (AC9)

**Files:**
- Modify: `src/codemie/service/tools/assistant_factory.py:88-97` (sub-assistant request copy)
- Test: `tests/codemie/service/tools/test_assistant_factory_context_override.py`

**Interfaces:** Consumes `AssistantChatRequest.context_override`.

Test-first: yes — failing test: orchestrator chat with `context_override=["x"]`; the request copy handed to the sub-assistant has `context_override is None` and the sub-assistant tools come from its own `context`, while the root request keeps the field.

- [ ] Write the test, run, expect FAIL.
- [ ] Clear the field on the copy (`model_copy(update={"context_override": None})` merged with the existing copy call).
- [ ] Run, expect PASS.

### Task 6: End-to-end through `collect_agent_tools`

**Files:**
- Test: `tests/codemie/service/tools/test_toolkit_service_context_override.py`

**Interfaces:** Consumes everything above. Production code changes only if the test exposes a defect.

Test-first: yes — failing-first is not applicable here because the earlier tasks make it pass; the test must fail if the Task 4 wiring is removed. Test: `ToolkitService.collect_agent_tools` (line 520) with an override of readable KB + CODE datasources from another project returns context tools only for them, and an invalid id gives 422 before any context tool is built.

- [ ] Write and run the test; expect PASS.

### Task 7: File-system toolkit check (AR-1, report only)

**Files:**
- Read: `src/codemie/service/tools/toolkit_settings_service.py:220-230`, the `FileSystemToolkit` use of `code_fields`
- Test: `tests/codemie/service/tools/test_toolkit_service_context_override.py`

**Interfaces:** Consumes `get_file_system_toolkit`, which reads `assistant.context` and is built before `add_context_tools` (`toolkit_service.py:587` vs `:603`).

Test-first: no — investigation. The check pins the current behavior in a characterization test rather than changing it.

- [ ] Check whether `FileSystemToolkit` reads the repo through `configs["code_fields"]`.
- [ ] Add a characterization test: with an override and an assistant that owns a CODE datasource, record which `code_fields` the file-system toolkit receives.
- [ ] Do not change `toolkit_settings_service.py` in this plan. Put the finding in the final report: "file-system tool follows the override: yes/no, reads via code_fields: yes/no". If it stays on the assistant's own CODE datasource, flag it for the owners as an open decision.
