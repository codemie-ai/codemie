# Sonar cognitive complexity: extract_text_from_llm_output and Conversation.to_chat_history

**Goal:** Bring both functions to Sonar Cognitive Complexity <=12 with behavior-preserving extract-helper refactors. No public signature, output, dict-ordering or lazy `a2ui_intake` import changes.

**Conventions:** Commit per task using the repository's existing convention. Tests run via the project's pytest setup (see `.ai-run/guides/testing/testing-patterns.md`). Characterization tests must pass both before and after the refactor.

## Task 1: Refactor `extract_text_from_llm_output`

**Files:** modify `src/codemie/core/utils.py:84-130`; tests in `tests/codemie/core/test_core_utils.py` (near lines 137-229).

Test-first: no — characterization tests for the gaps (they pass before and after the refactor):
- `["a", "b"]` returns `"['a', 'b']"` (all-str list falls through to `str(list)`, not a join).
- `return_last=True` on `[{"type": "thinking", "text": "x"}]` returns `''`.

- [ ] Add the two tests first, in the existing style, and run them green against the current code. Then refactor and re-run the whole `extract_text_from_llm_output` test group. Hand-count the result: the function and each helper must be <=12.

Refactor: add module-level private helpers next to `_NON_TEXT_BLOCK_TYPES`:
- `_is_text_block_list(items: list) -> bool`: True when every element is dict/str and at least one is a dict. This is the exact gate `is_block_list and any(dict)`.
- `_text_block_values(items: list) -> list[str]`: the existing comprehension. A str element is kept as is. A dict element is kept when its `type` is not in `_NON_TEXT_BLOCK_TYPES`, as `block.get('text') or ''`. Keep the element order.

`extract_text_from_llm_output` keeps str passthrough and the list branch: gate, then `text_blocks[-1] if text_blocks else ''` for `return_last`, else `''.join`. Then `len == 0 -> ''`, then `str(llm_output)`. Docstring and signature stay unchanged.

## Task 2: Refactor `Conversation.to_chat_history`

**Files:** modify `src/codemie/rest_api/models/conversation.py:942-993`; tests in `tests/codemie/rest_api/models/test_conversation_a2ui_history.py` (or a nearby existing conversation-model test file).

Test-first: no — characterization test (passes before and after): a history holding a `GeneratedMessage` with an unknown role (e.g. `"system"`) next to valid user and assistant messages. The unknown-role message is skipped and the others are returned. The first-seen order of the `(role, history_index)` keys is kept, with the last write winning on a duplicate key.

- [ ] Add the test first and run it green against the current code. Then refactor and re-run `test_conversation_a2ui_history.py`, `tests/codemie/service/conversation/test_history_projection_empty_answer.py` and the retry cases in `tests/codemie/service/test_conversation_service.py:2129-2182`. Hand-count the result: `to_chat_history` and each helper must be <=12.

Refactor, with private methods on `Conversation` (or module-level helpers):
- `_dedupe_history_messages(self, failed_indexes: set[int]) -> dict[tuple, GeneratedMessage]`: holds the first loop. It skips non-`GeneratedMessage`, `history_index is None` and `history_index in failed_indexes`, and keys on `(role, history_index)` with the last write winning.
- `_user_chat_message(message)` and `_assistant_chat_message(message)` (static or module-level): each builds the `ChatMessage`. The `a2ui_intake` imports stay **inside** these helpers (lazy). The user helper materializes only when `a2ui_action is not None`. The assistant helper materializes only when `a2ui_envelopes` is truthy.

`to_chat_history` keeps the empty-history early return, calls the dedupe helper, and loops over `.items()` with the `match`. The `match` calls the two helpers and keeps the `case _` debug log `Skipping message with unknown role: {role}`. Keep the final count debug log.

## Negative constraints

- negative-constraints: do not change public signatures, output, dict-ordering semantics or lazy `a2ui_intake` imports; no git operations. Task 1 keeps the signature and fallthrough (all-str list goes to `str(list)`). Task 2 keeps the imports lazy inside the helpers and keeps the dedupe order. No task runs git commands.
