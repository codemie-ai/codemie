# Workflow conversation starters follow-up - Implementation Plan

> **For agentic workers:** use superpowers:subagent-driven-development or superpowers:executing-plans. Commit per task using the repository's existing convention. Local commits only: backend on its current branch, UI on `EPMCDME-16606-workflow-conversation-starters` in `C:\Codemie_repos\codemie-ui-16606` (MR codemie-ui!2355). No push, no new MR, do not reply to or resolve GitLab threads, do not start any stack or the demo stand.

**Goal:** Lock in (with tests) that workflow starters survive Clear and every chat path, verify the MR 4929 review comments against current code, and enforce the backend's 200-character starter limit in the workflow UI form.

**Repos:** backend `C:\Codemie_repos\codemie-16606`, UI `C:\Codemie_repos\codemie-ui-16606`.

## Root-cause evidence (supersedes technical-analysis.md)

Evidence is a code trace only (not run). The bug was seen on a demo stand built before cf4b1e011; the stand is stopped and stays stopped. No repro exists on HEAD.

1. UI `src/store/chats.ts:773-778` `clearChatHistory` awaits `DELETE v1/conversations/{id}/history`, discards the body, then `getChat(id)` (385) -> `GET v1/conversations/{id}`.
2. `get_conversation_by_id` -> `_enrich_conversation_with_assistant_or_workflow_data` (`routers/conversation/retrieval.py:204-210`) -> `_enrich_conv_with_workflow` (91-131): `workflow.conversation_starters or []`; `[]` only on `KeyError` (deleted workflow).
3. Clear sets `history = []`, then `update_conversation_assistants()` (`models/conversation.py:641-655`) resets `assistant_ids = [initial_assistant_id]` (the workflow id), which equals `assistant_data[0].assistant_id`.
4. `transformChatBEtoFE` (`utils/chatHelpers.ts:51-61`) maps `conversation_starters` -> `assistantData[].conversationStarters`; `setOpenChat` (`chats.ts:556-587`) does `Object.assign(existingChat, newChat)` (no pending turn after Clear), replacing `assistantData`.
5. `ChatPromptStarters.tsx:39-41` finds `assistantData` by `assistantIds[0]` (matches per 3) and renders `conversationStarters` (140-153); `ChatPage.tsx:189-193` shows it when history is empty.

Conclusion: on HEAD Clear keeps the starters; the DELETE response is never used. No production-code change for Clear, and the DELETE endpoints are not touched.

## Task 1: Backend regression tests for GET of an emptied workflow conversation

**Files:** Test: `tests/codemie/rest_api/routers/test_conversation.py` (append after line 730; reuse the history-less `workflow_conversation` fixture at 616 and the `WorkflowConfig(...)` construction at 662-670; same patches and `AsyncClient` style as 658-696).

Test-first: no - behavior already exists on HEAD (cf4b1e011), so the tests pass at once. To confirm they bite, temporarily revert `retrieval.py:116` to `[]` and see the starters case fail, then restore.

- [ ] Add (or parametrize) tests calling `GET /v1/conversations/789`: (a) workflow with `conversation_starters=["Summarize the report"]` -> `assistant_data[0].conversation_starters == ["Summarize the report"]`; (b) workflow with `conversation_starters=[]` -> `== []`; (c) `WorkflowConfig.get_by_id` raises `KeyError` -> one entry, `assistant_id == "workflow-123"`, `conversation_starters == []`. Run: `pytest tests/codemie/rest_api/routers/test_conversation.py -k workflow -v` (command form per `.ai-run/guides/testing/testing-patterns.md`).

## Task 2: UI 200-character limit for workflow conversation starters (workflows only)

Backend rule (`workflow_models.py:466-501`): at most 4 starters (UI already caps the count at 4 via `maxLength={4}`), each non-empty and at most 200 characters after trimming. The assistant starters form must not change.

**Files (UI repo):** Modify `src/pages/workflows/components/workflowSchema.ts:49`; `src/pages/assistants/components/AssistantForm/components/AssistantSetup/ConversationStartersField.tsx` (one new optional prop, assistants do not pass it); `src/pages/workflows/components/WorkflowFormFields.tsx:301`; `src/pages/workflows/editor/configPanels/GeneralConfigTab.tsx:225`. Tests: `src/pages/workflows/components/__tests__/workflowSchema.test.ts` (after line 129), `WorkflowFormFields.test.tsx` (near 488).

Test-first: yes - `baseWorkflowSchema.validate({...base, conversation_starters: ['x'.repeat(201)]})` rejects with a message naming the 200 limit; currently it resolves.

Decisions:
- Error display: the backend 422 message is already shown on save (`useIssuesOutcome.showSaveFailure` -> `processBackendError` -> `toaster.error` of `error.message`, built by `main.py:1909-1934`). So no change is needed for that. A display change IS still needed, because the new client-side Yup rule blocks submit before the request and both forms render only `errors.conversation_starters?.[0]`, so a too-long 2nd-4th starter would fail silently. Fix: `InputArray` already supports `itemErrors` (`InputArray.tsx:31,142,178`); pass it through.
- Input `maxLength`: skipped. `InputArray`'s `maxLength` prop means item count, and `ConversationStartersField` forwards no per-input attributes, so a character cap would need an `InputArray` API change. No counter, no AI-generated-starters change.

- [ ] Schema tests: 200-char entry accepted; 201-char rejected; 200 chars plus surrounding spaces accepted (backend trims first); blank entries still accepted (`mapConversationStarters` drops them).
- [ ] `workflowSchema.ts:49`: item schema `Yup.string().default('').trim().max(CONVERSATION_STARTER_MAX_LENGTH, 'Conversation starter must be at most 200 characters')`, with exported `CONVERSATION_STARTER_MAX_LENGTH = 200`.
- [ ] `ConversationStartersField`: add optional `itemErrors?: Array<string | undefined>` forwarded to `InputArray`. In `WorkflowFormFields` and `GeneralConfigTab` pass `itemErrors` built from `errors.conversation_starters` (per-index `message`) and drop the `[0]`-only `error`. Test in `WorkflowFormFields.test.tsx`: a 201-char second starter shows the message under that input.
- [ ] Run vitest for the touched test files (command per the UI repo's package.json).

## Task 3: Verify MR 4929 review comments against current code (verdict per item)

Source: https://gitbud.epam.com/epm-cdme/codemie/-/merge_requests/4929. Rule: check each item against HEAD code and tests, fix only real gaps, report a verdict per item. Cf4b1e011 is meant to address all of them.

Verdicts from reading the code (re-confirm while executing):
- **AC2a, create-chat path (Yedynak)**: `routers/conversation/crud.py:165` uses `workflow.conversation_starters or []`. Test: `test_create_workflow_conversation_carries_workflow_starters` (`test_conversation.py:699-730`, starters and None). Verdict: addressed, tested.
- **AC2b, load-chat path (Yedynak)**: `retrieval.py:116` uses the workflow's starters; the `[]` at 127 is only the deleted-workflow fallback. Test: `test_get_conversation_with_existing_workflow` (696 asserts starters). Gap: the deleted-workflow test (628-654) never asserts `conversation_starters == []`. Closed by Task 1(c).
- **AC6a, reject >4 / empty / whitespace / >200 with rule-specific message (Yedynak + two autoreview threads)**: `validate_conversation_starters` (`workflow_models.py:477-501`) wired into Create and Update requests (`:524-527`, `:554-557`); OpenAPI `Field` limits at 466-475. Tests: `test_workflow.py:415-471` cover too-many, empty, whitespace-only, too-long (message asserted) for both models and for the PUT and POST endpoints, with no save. Verdict: addressed, tested.
- **AC6b, rejected update keeps stored starters**: `test_update_workflow_rejects_invalid_starters_without_saving` asserts `update_workflow` and `get_workflow` are not called (422 happens at request parsing). Verdict: addressed, tested.
- **AC6c, `[]` clears, omitted keeps**: service semantics tested at `test_workflow_service.py:1263-1294`; router mapping at `workflow.py:672-674` (None stays None) has no endpoint-level test. Verdict: addressed in code; small test gap.

Test-first: no - behavior exists, so the gap test passes at once. Check it bites by temporarily removing `workflow.py:672-674`.

- [ ] Add one endpoint-level test in `tests/codemie/rest_api/routers/test_workflow.py` (next to line 438): PUT without `conversation_starters` passes `updated_config.conversation_starters is None` to the patched `WorkflowService.update_workflow`, and PUT with `[]` passes `[]`. Follow the existing PUT fixtures at 440-455.
- [ ] Report the verdict table above (adjusted if a re-read disagrees) in the handoff. Reply to nothing on GitLab.

## Negative-constraint pass

- "Don't change production code without a proven repro": honored; Tasks 1 and 3 are test-only, Task 2 is UI schema and display.
- "Drop DELETE-response enrichment and delete-by-index": honored; no task touches `history.py`.
- "Assistant starters form must not change": honored; the only shared-file edit is an optional prop with no behavior change for assistants.
- "No character counter, no AI-generated starters change": honored.
- "Don't reply to or resolve GitLab threads; no push; no new MR; do not start the stand or any stack": honored; no task does any of these.
