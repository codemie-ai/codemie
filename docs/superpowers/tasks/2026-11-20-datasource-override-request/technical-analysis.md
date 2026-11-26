# Technical Research

**Task**: toolkit datasource context override
**Generated**: 2026-11-20
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-5060 / sub-task EPMCDME-17508 "Backend: Chat Datasource Override on the Request". The full requirements, acceptance criteria (AC1-AC5), decisions, API contract, findings and plan are in C:\WORK\codemie-dev\codemie\docs\tickets\EPMCDME-5060.md (read first). Summary: add optional `context_override: list[str] | None` (IndexInfo ids) to `AssistantChatRequest` (src/codemie/core/models.py); in `ToolkitService` (chat path only) a non-empty list REPLACES assistant.context for the request (dedupe, order preserved, resolve by id, Ability READ check, 422 `Invalid datasource: <id>` identical for unknown/not-allowed, raised before any tool is built); absent/None/[] -> assistant.context unchanged; cross-project datasources resolved by id and looked up with the index's own project (no repo_name-only fallback); ToolExecutionService NOT changed; response schema unchanged. Reference branch only: origin/EPMCDME-5060_datasource-multiselect-api (do not reuse; main is 442 commits ahead).

Ticket file ACs: AC1 only chosen datasources searched; AC2 unknown/not-allowed -> 422, nothing searched; AC3 no field -> as before (several datasource kinds); AC4 `[]` == absent, with test; AC5 tool-invoke endpoint and datasource search unchanged. Q3: any datasource the user can READ via `Ability`, including other projects. Q9: Git-tools warning stays log-only.

---

## 2. Codebase Findings

### Existing Implementations
Purpose: choose which datasources the chat agent gets tools for.
- `src/codemie/service/tools/toolkit_service.py:1253` `ToolkitService.add_context_tools(assistant, request, llm_model, user, request_uuid, is_react, exclude_extra_context_tools, request_headers)`: loops `assistant.context` (line 1282). Per context: `_ensure_context_retrieval_available` (1248; raises `ToolException` when type is KB/CODE and Elasticsearch not configured), then by `ContextType`: KNOWLEDGE_BASE -> `_add_kb_tools` (1517), PROVIDER -> `_add_provider_context_tools` (1541), CODE -> `_add_code_tools` (1607) + `_add_git_related_tools` (~1695). `has_code_context` flag and a log-only warning at 1313 when Git toolkit tools are enabled without a CODE context.
- Single caller: `collect_agent_tools` (line 520; context tools at 603). `collect_agent_tools` callers: `src/codemie/service/assistant_service.py:698` (chat) and `:1005` (workflow assistant, builds its own `AssistantChatRequest` at 976 without the field).
- Name-based lookups inside builders, all keyed by `(assistant.project, context.name)`: `_add_kb_tools` (1526) and `_add_provider_context_tools` (1566) via `_find_index` (1792, `klass.filter_by_project_and_repo`, returns newest first, `[0]`); `_add_code_tools` and `_add_git_related_tools` via `_get_code_fields` (1756) -> `_find_code_index` (1737); `_get_code_fields` builds `CodeFields(app_name=assistant.project, repo_name=context.name, ...)`. Provider tools also receive `project_id=assistant.project` (1595). `_add_git_related_tools` passes `project_name=assistant.project` to `ToolkitSettingService.get_git_tools_with_creds` (1726). Missing KB/provider index: silent return (logged); missing CODE index: `ToolException`.
- `Context` (`src/codemie/rest_api/models/assistant.py:115`): only `context_type` and `name`; no index id or project. `ContextType` (98): KNOWLEDGE_BASE, CODE, PROVIDER; `is_retrieval_dependent` = KB, CODE.
- `IndexInfo` (`src/codemie/rest_api/models/index.py:287`, SQL model): `find_by_id` inherited (`rest_api/models/base.py:400`); `filter_by_project_and_repo` (1217, plain) and on the filtered subclasses (1385); `filter_by_repo_name` (1394, no project: the lookup the ticket forbids). Index has `project_name`, `repo_name`, `index_type`.
- Existing READ-check on an index: `Ability(user).can(Action.READ, index)` (e.g. `rest_api/routers/index/queries.py:139,154`; also `guardrail_service.py:705`, `iac_export/...`). Line 228 of queries.py uses `check_resource_permissions=True` variant.
- Per-request additions pattern on the request model: `src/codemie/core/models.py:674` `AssistantChatRequest(FileNamesCountValidatorMixin, RunAttributesValidatorMixin, ConfiguredModel)`; `tools_config` (745), `skill_ids` (756, `Optional[list[str]] = Field(default=None, description=...)`), `enable_web_search` (763). `ConfiguredModel` (115) uses `alias_generator=to_camel`, `populate_by_name=True`: wire name accepted as `contextOverride` and `context_override`.
- `ExtendedHTTPException(code=422, message=...)` is the 422 pattern, used in `core/models.py:684`. Not currently imported in toolkit_service.py (grep found no hit).
- Other constructors of `AssistantChatRequest` (none set the new field): `rest_api/a2a/server/codemie_task_manager.py:275`, `service/assistant/assistant_health_check_service.py:293`, `service/assistant_evaluation_service.py:143`, `service/tools/tool_service.py:153,176`, `service/workflow_execution/workflow_output_change_request_service.py:34`.

Other touched code: reference branch tip `69b379917` "Reduce add_context_tools cognitive complexity" (read only; not fetched in detail here).

### Decisions Already in the Code
- Datasources are stored on the assistant by name (`Context.name` = repo_name) not id; resolution is by `(project, repo_name)`. The task needs resolution by id then use of the index's own project: stored by name+assistant project, needed by id across projects. Builders take `assistant`/`context`, not an `IndexInfo`, except `KBToolkit.get_tools(kb_index=...)` and provider `get_datasource_tools(datasource=index_info)`.
- Retrieval-backend availability is enforced per context inside the loop (raises `ToolException`), i.e. after earlier contexts' tools may already be built.
- Missing-index handling differs by type (silent skip vs `ToolException`).
- Convention: `ExtendedHTTPException` for 422 request validation; `Ability(user).can(Action.READ, ...)` for access.

### Task Statements Checked Against the Code
- "ToolkitService reads datasources from assistant.context only (~1276)": holds (1282).
- "`_ensure_context_retrieval_available`, `has_code_context` + Git warning exist on main": holds (1248, 1280, 1313).
- "ToolkitService is the only chat-path service changed": holds as to the loop; but `collect_agent_tools` is also used by the workflow path (assistant_service:1005), which never sets the field.
- "Tool builders look up by (assistant.project, repo_name)": holds (see above); also `CodeFields.app_name`, provider `project_id`, git creds `project_name` use `assistant.project`.
- "Keep ToolExecutionService unchanged / AC5": `tool_execution_service.py:246,330,499` use `ToolkitService.get_toolkit_methods()`, `get_core_tools` and have their own retrieval check; none calls `add_context_tools`. Holds.
- "Old branch/MRs not on main": unverified beyond branch existing on origin (`git log` resolves tip 69b379917).
- "No end-to-end test of override in codemie-sdk harness": unverified (outside this repo).

### Consumers of Changed Contracts
- `AssistantChatRequest` new field: all constructors listed above (additive, default None); API routers taking `AssistantChatRequest` (not enumerated); OpenAPI schema. The UI sends camelCase.
- `add_context_tools`: only `collect_agent_tools`; tests in `tests/codemie/service/tools/test_toolkit_service_git_datasource_warning.py` patch `_add_kb_tools`, `_add_code_tools`, `_add_git_related_tools`, `_add_provider_context_tools` by name and call `add_context_tools` directly (signature/patch targets constrain changes).
- `_find_index`, `_find_code_index`, `_get_code_fields`, `_add_*_tools`: grep in `tests/codemie/service/tools/test_toolkit_service.py` (190 ToolkitService hits) exercises them; not enumerated individually.
- `collect_agent_tools` consumers: assistant_service.py:698, :1005.

### Architecture and Layers Affected
Request model (core/models.py) -> service (ToolkitService) -> persistence model (IndexInfo) -> permissions (Ability) -> tool builders (KBToolkit, CodeToolkit, provider toolkits, git settings).

### Integration Points
`Ability`/`Action` (permission), `IndexInfo` SQL queries (PostgreSQL), `ElasticSearchClient.is_configured`, `ProviderToolkitsFactory`, `ToolkitSettingService.get_git_tools_with_creds`.

### Patterns and Conventions
Classmethods on `ToolkitService` with `cls._helper`; Google-style docstrings; per-request additions as optional pydantic Fields with description; ruff.

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` present per AGENTS.md (P0 for this work: layered-architecture, rest-api-patterns, testing-patterns, error-handling, quality-gates). Not read in depth. Ticket file docs/tickets/EPMCDME-5060.md is the plan.

### Architectural Decisions
Decisions D5, D6, D8, D9, Q3, Q7-Q11 recorded in the ticket file (see Section 1).

### Derived Conventions
Error: `ExtendedHTTPException`; access: `Ability`; tests only on explicit request per AGENTS.md (the ticket asks for them).

---

## 4. Testing Landscape

### Existing Coverage
`tests/codemie/service/tools/test_toolkit_service.py` (large), `test_toolkit_service_git_datasource_warning.py` (add_context_tools Git warning, 15 hits), `test_toolkit_service_skill_tool_wiring.py`, `test_toolkit_methods_forwarding.py`, `test_tool_execution_*.py` (direct tool invoke/search, AC5), `test_tool_access_assembly.py`.

### Testing Framework and Patterns
pytest with `patch.object(ToolkitService, "<builder>")` style mocks and direct `add_context_tools` calls.

### Coverage Gaps
No existing test for a request-level context override; no cross-project lookup test; no AC4 test. Not checked: whether a test exercises `add_context_tools` with several real KB+CODE+PROVIDER contexts unmocked.

---

## 5. Configuration and Environment

### Environment Variables
None specific found; retrieval depends on `ElasticSearchClient.is_configured()`.

### Configuration Files
None governing this.

### Feature Flags and Deployment Concerns
None found. No migration surface in what exists (no schema field touched by the request model).

---

## 6. Risk Indicators

- `toolkit_service.py` is on every assistant chat/workflow path; 442-commit drift from the reference branch.
- Speculative: name-based builders (`_find_index`, `_get_code_fields`, `CodeFields.app_name`, provider `project_id`, git `project_name`) all use `assistant.project`; an index from another project needs a different input path to those builders (the ticket's finding 3). Spans 4 builders.
- Speculative: validating before any tool is built (AC2) must happen before `get_core_tools` at 587 or at the start of `add_context_tools`; core tools are built before context tools in `collect_agent_tools`.
- Retrieval-availability check is per context in the loop; ordering relative to 422 validation is not defined by existing code.
- Existing mechanism kept in place: assistant-own context resolved by name + assistant.project (Section 2 Existing Implementations) remains for absent/empty field.
- Git warning will fire when an override has no CODE datasource but Git tools enabled (log-only, accepted Q9).
- N `find_by_id` DB calls per chat start (not measured).
- `contextOverride` camelCase alias via `ConfiguredModel`.

---

## 7. Summary for Complexity Assessment

The change spans the request model (`core/models.py`, one optional field next to `skill_ids`) and `ToolkitService` (`add_context_tools` plus the lookup helpers `_find_index`, `_find_code_index`, `_get_code_fields` and four builders), using existing `IndexInfo.find_by_id`, `Ability.can(READ)` and `ExtendedHTTPException`. Production surface is small (reference branch ~70 lines) but sits on the hot path of every assistant request, shared with the workflow path.

The novel part is cross-project resolution: today every builder derives the project from `assistant.project` and the datasource from a name stored in `Context`, so an id-resolved index from another project does not fit the current signatures. Technical novelty is otherwise low; patterns for 422 and Ability exist.

Test posture is good for `ToolkitService` generally (large test file, git-warning tests patching builders), with no coverage of the override, empty-list or cross-project behaviours. Key risks: regression on the no-field path, cross-project lookup correctness, validation ordering (before any tool built), and drift from the reference branch.

---

## 8. External References

The task named `C:\WORK\codemie-dev\codemie\docs\tickets\EPMCDME-5060.md` (resolved, read; content summarised in Section 1 and 2) and the branch `origin/EPMCDME-5060_datasource-multiselect-api` (resolves; tip 69b379917; only referenced, not read in detail). Facts reference file `.../references/architecture/facts.md` was not read.
