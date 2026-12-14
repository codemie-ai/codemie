# Technical Research

**Task**: workflow conversation starters clear
**Generated**: 2026-11-26
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-16606 follow-up: workflow conversation starters disappear after Clear
(Context: branch EPMCDME-16606-workflow-conversation-starters adds conversation starters to workflows; latest commit "Validate workflow conversation starters and return them on every chat path". Bug: after the user clicks Clear in a workflow chat, the starters are no longer returned/shown. Find where Clear is handled in the backend (conversation clear/reset endpoints, services, response models) and how workflow starters are returned on chat paths, and why Clear drops them.)

---

## 2. Codebase Findings

### Existing Implementations
- Clear endpoint: `src/codemie/rest_api/routers/conversation/history.py:78-96` `DELETE /conversations/{conversation_id}/history` -> `delete_conversation_history`. Flow: `Conversation.get_by_id` -> `Ability.can(WRITE)` -> `ConversationService.clear_conversation_history(conversation)` -> `_with_stripped_history(updated)` -> returned with `response_model=Conversation`. No workflow lookup and no `assistant_data` enrichment anywhere in this handler.
- `src/codemie/service/conversation_service.py:1566` `clear_conversation_history`: `_guard_finished`, `history = []`, `update_conversation_assistants()`, `conversation.update()`, then deletes WorkflowExecutions for the conversation. It does not touch `assistant_data`. Returns the same entity.
- `Conversation.update_conversation_assistants` (`rest_api/models/conversation.py:641`) resets `assistant_ids` to `[initial_assistant_id]` when history is empty; it also does not touch `assistant_data`.
- `_with_stripped_history` (`routers/conversation/_common.py:26`) only does `model_copy(update={"history": ...})`; `assistant_data` is carried over as stored.
- Sibling path with same gap: `DELETE .../history/{history_index}` (`history.py:55-75`, `ConversationService.remove_conversation_history_index`, ~line 1561) also returns the entity with no enrichment.
- Paths that DO return workflow starters (the "every chat path" commit cf4b1e011), all building `AssistantDetails(... conversation_starters=workflow.conversation_starters or [])` from `WorkflowConfig.get_by_id`:
  - `routers/conversation/retrieval.py:91-131` `_enrich_conv_with_workflow` (KeyError fallback gives `conversation_starters=[]`), called from `_enrich_conversation_with_assistant_or_workflow_data` (line 204, gated on `conversation.is_workflow_conversation`) and used near lines 56 and 271.
  - `routers/conversation/crud.py:124-169` `create_conversation` (POST /conversations).
  - `service/conversation_service.py:~1337-1351` `create_conversation` (builds `assistant_data` for workflow).
- Assistant (non-workflow) conversations: retrieval.py:212-225 builds `assistant_data` from `Assistant.get_by_ids`, same on-read pattern.
- Model: `Conversation.assistant_data: List[AssistantDetails]` is a persisted column (`PydanticListType`, models/conversation.py:384). Response models at ~line 1139 default `assistant_data` to an empty list. `is_workflow_conversation` flag at line 398.

### Architecture and Layers Affected
Router (`rest_api/routers/conversation/{history,retrieval,crud}.py`), service (`ConversationService`), model (`Conversation`, `AssistantDetails`), `WorkflowConfig` (`core/workflow_models`, has `conversation_starters`).

### Integration Points
`WorkflowConfig.get_by_id` (raises KeyError when missing per retrieval.py; crud.py checks `not workflow`). `WorkflowExecution.delete_by_conversation_ids` in Clear.

### Patterns and Conventions
Starters are derived at read time from the live WorkflowConfig, not trusted from stored `assistant_data`; each returning path duplicates the `AssistantDetails(...)` construction inline (three copies of the same block, no shared helper).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists (api/rest-api-patterns.md, architecture/service-layer-patterns.md, testing/testing-patterns.md apply); not read in depth.

### Architectural Decisions
None recorded for starters.

### Derived Conventions
Routers enrich response objects in-memory before returning; enrichment is not persisted.

---

## 4. Testing Landscape

### Existing Coverage
`tests/codemie/rest_api/routers/test_conversation.py` (28 hits for assistant_data/is_workflow/starters), `test_conversation_hide_tool_outputs.py`, `test_conversation_pagination.py`. No test for the Clear endpoint or workflow starters in its response was found (grep for "clear" / `delete_conversation_history` in test_conversation.py found no relevant test).

### Testing Framework and Patterns
pytest with FastAPI router tests (per guides).

### Coverage Gaps
`delete_conversation_history` and `delete_conversation_history_by_index` have no response-shape tests for workflow conversations.

---

## 5. Configuration and Environment

### Environment Variables
None relevant.

### Configuration Files
Alembic migration `src/external/alembic/versions/c7d8e9f0a1b2_add_conversation_starters_to_workflows.py` adds the workflow column.

### Feature Flags and Deployment Concerns
None found.

---

## 6. Risk Indicators

- Root cause (high confidence from code reading, not executed): the Clear handler returns the persisted conversation without calling `_enrich_conversation_with_assistant_or_workflow_data` / `_enrich_conv_with_workflow`. Starters are only injected on read, so the Clear response carries whatever `assistant_data` is stored (likely empty or lacking starters, since starters were injected in-memory on GET/POST). The UI replaces its state with the Clear response, so starters vanish until a re-GET.
- Speculative: the same gap affects `DELETE .../history/{history_index}` when it empties history; fixing both with one shared enrichment call is a candidate.
- Speculative: the fix would reuse `_enrich_conv_with_workflow` (private to retrieval.py) from history.py, or move it to `_common.py`; watch for circular imports (`conversation_service` already defers imports).
- Do not persist enriched data: `_with_stripped_history` copies, and its docstring says never persist the copy; enrichment should happen on the response copy after `update()`, else stale starters get stored.
- Deleted workflow: KeyError fallback returns empty starters; Clear should behave the same.
- Duplicated inline `AssistantDetails` construction across three places invites drift.

---

## 7. Summary for Complexity Assessment

Small, localized bug. Clear is handled by one router function (`history.py:delete_conversation_history`) calling `ConversationService.clear_conversation_history`, which empties history and deletes workflow executions but never populates `assistant_data`. Starters on other chat paths (GET conversation, POST create) are computed at read time from `WorkflowConfig`, via `_enrich_conv_with_workflow` in retrieval.py and inline blocks in crud.py and the service. The Clear and delete-by-index responses skip that enrichment, so the starters are absent.

Layers: router (primarily), optionally a shared helper in `_common.py`. Roughly 1-3 source files. No schema or config change is evident. Test coverage for the Clear endpoint is absent, so new router tests would be needed for workflow and non-workflow conversations plus a deleted-workflow case.

Risks are low: import cycles if the helper is moved, and avoiding persistence of enriched data.

---

## 8. External References

None named by the task.
