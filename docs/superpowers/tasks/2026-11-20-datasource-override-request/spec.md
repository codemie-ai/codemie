# Spec: Chat datasource override on the request (EPMCDME-17508, parent EPMCDME-5060)

Backend only. Requirements, Q1-Q12 and the API contract: `docs/tickets/EPMCDME-5060.md`.

## Goal
A user chatting with an assistant can send a list of datasource ids with the request. For that request the assistant searches only those datasources instead of its own. Without the field, behaviour is exactly as today.

## Behavior
- New optional field `context_override: list[str] | None` (wire `contextOverride` via `ConfiguredModel` alias) on `AssistantChatRequest` (`src/codemie/core/models.py`, next to `skill_ids`/`tools_config`). Values are `IndexInfo` ids. The field description states that any datasource the user can read is accepted, including other projects. The list has no length cap.
- Absent, `None` or `[]`: `assistant.context` is used unchanged.
- Non-empty: the list replaces `assistant.context` for this request. Duplicates are removed, order is kept.
- Each id is resolved with `IndexInfo.find_by_id`, then checked with `Ability(user).can(Action.READ, index)`. An unknown id and an unreadable id both give `ExtendedHTTPException(422)` with the same message `Invalid datasource: <id>`.
- Validation runs at the start of the context-tool step in `ToolkitService.add_context_tools` (`toolkit_service.py:1253`), before any context tool is built. Nothing is searched at build time, so a 422 means nothing is searched. The observable rule is "422 before any datasource is searched".
- Override entries: the resolved `IndexInfo` (the row whose READ was checked) is passed directly to the builders; the index is NOT looked up again by `(project_name, repo_name)` (no `_find_index`/`_find_code_index`/`filter_by_repo_name` call on this path). The builder is chosen from `index.index_type`, with the same type prefixes as the KnowledgeBase/Code/Provider filters in `index.py` (KB: `_add_kb_tools`; PROVIDER: `_add_provider_context_tools`; CODE: `_add_code_tools` and `_add_git_related_tools`). `CodeFields.app_name` and the provider/git project come from `index.project_name`, not `assistant.project`. The row used for tools is always the row that passed READ.
- Own entries (`assistant.context`, no field or `[]`): the existing name-based lookup by `assistant.project` and `context.name` stays unchanged (AC3, AC4).
- Git credentials for a CODE override follow the index's project (`index.project_name`).
- Sub-assistants of an orchestrator ignore the override and keep their own datasources: the field is not applied when the request copy reaches a sub-assistant (`assistant_factory.py:88-97`). The override applies to the root assistant only.
- The existing per-context `_ensure_context_retrieval_available` check (`:1248`) and the `has_code_context` Git-tools warning (`:1313`) are kept. The warning stays log-only when an override has no CODE datasource.
- The response schema is unchanged. The workflow path (`assistant_service.py:1005`) builds its request without the field and is not changed.

## Acceptance criteria
- AC1: A chat request with a list of datasources the user may read: the assistant gets context tools only for those datasources.
- AC2: A request naming an unknown or unreadable datasource gets 422 `Invalid datasource: <id>` (same text for both), and nothing is searched. A mixed valid/invalid list is also rejected.
- AC3: A request without the field gives the same tools as before, including assistants with several datasource kinds (KB + CODE + PROVIDER). The regression test is written first, on current main.
- AC4: `context_override: []` is treated like an absent field; an automated test covers it.
- AC5: Tool-invoke (`ToolExecutionService`, not modified) and datasource search on a KB + CODE + PROVIDER assistant return the same results as on main, shown by tests written first. If the CODE tool-invoke baseline already fails on main (`tool_execution_service.py:339` calls `AssistantService._get_code_fields`; the only definition found is on `ToolkitService`), it is recorded as a known failure or fixed separately; NG2 stays.
- AC6: For each kind (KB, CODE, PROVIDER), an override datasource from project B on an assistant of project A gives tools whose `app_name`/`project_id` is B; a same-named repo in project A is not used.
- AC7: Duplicate ids in the list are collapsed, order kept.
- AC8 (mandatory test): two indexes with the same project and repo name, one unreadable and newer; the request names the readable one and only that id's index is searched.
- AC9: An orchestrator chat with an override: the sub-assistants keep their own datasources (test with a sub-assistant).
- One end-to-end test of the override path through `collect_agent_tools` (none exists in the codemie-sdk harness).

## Decisions
- Resolve a datasource by id and use the index's own project over a `repo_name`-only fallback, which can select another project's index (Q8) — user
- Any datasource the user can READ via `Ability`, including other projects, over restricting to the assistant's project (Q3) — user
- A chosen list replaces the assistant's own datasources over adding to them (D9) — user
- An empty list means the assistant's own datasources over "no datasources" (Q7, D8) — user
- Same 422 message for not found and not allowed over distinct messages (no existence leak)
- Git-tools warning stays log-only over blocking the request when an override has no CODE datasource (Q9) — user
- Chat path only: `ToolkitService` changes and `ToolExecutionService` stays untouched over reusing the branch's tool-invoke change (D6, Q10) — user
- New branch from main, the old 5060 branch only as reference over rebasing it (Q10) — user
- Override entries pass the resolved `IndexInfo` straight to builders, chosen by `index_type`, over a second lookup by (project_name, repo_name) — user, answers AR-1
- Sub-assistants ignore the override and keep their own datasources over inheriting it — user, answers AR-2
- No cap on the list length over a fixed maximum — user, answers AR-5
- Git credentials for a CODE override follow the index's project over the assistant's project — user, answers AR-1

## Non-goals
- NG1: Dropdown, per-chat storage, reset on tagging, error display (UI sub-task EPMCDME-17509).
- NG2: Any change to `ToolExecutionService` or the direct tool-invoke path.
- NG3: Changing datasources saved in an assistant, workflows, agent-to-agent calls (sub-assistants keep their own datasources), other non-chat entry points.
- NG4: Permission model changes beyond the READ check on the chosen datasources.
- NG5: A way to choose "no datasource".
- NG6: Blocking requests when Git tools are enabled and the override has no CODE datasource.

## Risks and assumptions
- `toolkit_service.py` is on every assistant path and the reference branch is 442 commits behind main; the no-field path must be proven unchanged by tests.
- Open risk (AR-5): N sequential `find_by_id` calls per chat start with no cap; the cost is unmeasured. Check during implementation.
- Open risk (AR-1): core tools are built before `add_context_tools` (`:587` vs `:603`), and `get_file_system_toolkit` (`toolkit_settings_service.py:220-230`) reads `assistant.context`. With an override the file-system tool may stay wired to the assistant's own CODE datasource. Not verified whether it reads the repo via `code_fields`; the implementation checks this and reports it before merge.
- Open risk (AR-3): resume after a tool-approval pause (`tool_call_resume.py:200-217`) does not restore `context_override`, so the turn may continue on the assistant's own datasources. Resume behaviour is undecided and unchanged by this spec.
- Open risk (AR-4): the CODE tool-invoke baseline may already fail on main (see AC5).
- Open risk: a 422 raised in `ToolkitService` leaves an ERROR history turn after the placeholder save; tell UI sub-task EPMCDME-17509.
- Follow-ups with no owner: tool-invoke with override, a "no datasource" choice (needs a new field, not `[]`), stored overrides (`Context` has no id).
- Assumption: `IndexInfo.project_name` and `index_type` are enough to select a builder and project for every override entry.
- Owner approvals and landing order (backend first) are still to be confirmed with the owners.
