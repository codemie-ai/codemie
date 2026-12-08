# Cache Token Counts on GeneratedMessage Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fill `GeneratedMessage.cache_creation_input_tokens` and `cache_read_input_tokens` with provider-reported counts for assistant chat turns and workflow messages in a chat.

**Architecture:** `LiteLLMChatOpenAI` restores the cache-write count that langchain-openai 1.2.1 drops, into the standard `usage_metadata.input_token_details["cache_creation"]`. The token callback carries it on `LLMRun`, the request summary sums it into `TokensUsage`, and the chat-turn and workflow paths copy both counts onto the message.

**Tech Stack:** Python 3.12, LangChain (langchain-openai 1.2.1, langchain-core 1.4.6), Pydantic/SQLModel, pytest.

**Spec:** `docs/superpowers/specs/2026-12-08-generated-message-cache-tokens-design.md`

## Global Constraints

- No dependency changes: langchain-openai stays `^1.2.1`, langchain-core stays `1.4.6`.
- No change to `calculate_token_cost` or to any money figure.
- No database migration: new fields default to `0` so stored `TokensUsage` JSON without them still loads.
- The write count is read from `prompt_tokens_details.cache_write_tokens`, the same key langchain-openai ≥ 1.3.5 maps, into `input_token_details["cache_creation"]`; never overwrite a value the parent already set.
- Both counts are parts of `input_tokens`, summed across every LLM call of a turn; `0` when nothing was cached.
- Commits: `EPMCDME-16827: <summary>`, ending with the session's attribution lines. Never commit `src/codemie/repository/hosted_applications/filesystem.py` or `src/codemie/datasource/loader/git_loader.py` (local Windows workarounds); stage files explicitly.
- Tests run with: `poetry run pytest <path> -q` from the worktree root.

## Review Focus

1. A LiteLLM response with no `prompt_tokens_details` (GPT models, LiteLLM response-cache replays) must not gain a `cache_creation` key and must not raise. Pinned in Task 1.
2. `cache_write_tokens` that is `None`, `0`, or not an `int` (including `bool`): `None`/non-int is ignored, `0` is kept as `0`. Pinned in Task 1.
3. A message whose `usage_metadata` already has `cache_creation` (a future langchain-openai upgrade) keeps its value. Pinned in Task 1.
4. A stored `TokensUsage` dict without the new field (old workflow executions) loads with `cache_creation_tokens == 0`. Pinned in Task 2.
5. A turn with several LLM calls (tool loop) reports the sum of each count across calls. Pinned in Task 2.

---

### Task 1: Restore the cache-write count in `LiteLLMChatOpenAI`

**Files:**
- Modify: `src/codemie/enterprise/litellm/llm_factory.py` (class `LiteLLMChatOpenAI`, existing `_convert_chunk_to_generation_chunk` override at ~line 273)
- Test: `tests/enterprise/litellm/test_llm_factory.py`

**Interfaces:**
- Produces: on every generation the class returns, `message.usage_metadata["input_token_details"]["cache_creation"]` equals the raw usage's `prompt_tokens_details.cache_write_tokens` when that is an `int`. Later tasks read it through the existing `TokensCalculationCallback._usage_from_message`.
- New private helpers on `LiteLLMChatOpenAI`:
  - `@staticmethod _cache_write_tokens(token_usage: dict | None) -> int | None`
  - `@staticmethod _with_cache_creation(message: BaseMessage, token_usage: dict | None) -> None` (mutates `message.usage_metadata` in place when it is an `AIMessage`/`AIMessageChunk` with `usage_metadata`, the write count is not `None`, and `cache_creation` is absent)
- New override: `_create_chat_result(self, response: dict | openai.BaseModel, generation_info: dict | None = None) -> ChatResult` — calls `super()`, takes the raw usage the same way the parent does (`response if isinstance(response, dict) else response.model_dump()`, then `.get("usage")`), applies `_with_cache_creation` to each generation's message.
- Extended override: `_convert_chunk_to_generation_chunk` applies `_with_cache_creation(gen_chunk.message, chunk.get("usage"))` before its existing `litellm_cost` handling; the `litellm_cost` behavior is unchanged.

- [ ] **Step 1: Write the failing tests**

Use the exact usage LiteLLM returned for Claude (captured locally):

```python
WRITE_USAGE = {
    "completion_tokens": 6, "prompt_tokens": 5140, "total_tokens": 5146,
    "prompt_tokens_details": {"cached_tokens": 0, "text_tokens": 2, "cache_write_tokens": 5138, "cache_creation_tokens": 5138},
    "cache_creation_input_tokens": 5138, "cache_read_input_tokens": 0,
}
READ_USAGE = {
    "completion_tokens": 6, "prompt_tokens": 5141, "total_tokens": 5147,
    "prompt_tokens_details": {"cached_tokens": 5131, "text_tokens": 2, "cache_write_tokens": 8, "cache_creation_tokens": 8},
    "cache_creation_input_tokens": 8, "cache_read_input_tokens": 5131,
}
```

Tests (build the model the way existing tests in this file do; drive `_create_chat_result` with a response dict `{"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}], "usage": <usage>, "model": "claude-sonnet-5"}` and `_convert_chunk_to_generation_chunk` with a final chunk `{"choices": [], "usage": <usage>}` plus `AIMessageChunk` as `default_chunk_class`):

```python
def test_non_streamed_result_carries_cache_write_tokens(): ...
    # details == {"cache_read": 0, "cache_creation": 5138}
def test_non_streamed_result_carries_cache_read_and_write(): ...
    # with READ_USAGE: details["cache_read"] == 5131 and details["cache_creation"] == 8
def test_stream_usage_chunk_carries_cache_write_tokens(): ...
    # details["cache_creation"] == 5138, and generation_info["litellm_cost"] still set when usage has "cost"
def test_usage_without_prompt_tokens_details_adds_no_cache_creation(): ...
    # usage = {"completion_tokens": 1, "prompt_tokens": 8, "total_tokens": 9}; "cache_creation" not in details
def test_cache_write_tokens_zero_is_kept_and_invalid_is_ignored(): ...
    # 0 -> details["cache_creation"] == 0; None, "5", True -> "cache_creation" not in details
def test_existing_cache_creation_is_not_overwritten(): ...
    # message.usage_metadata already has cache_creation=7 -> stays 7 after _with_cache_creation(message, WRITE_USAGE)
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `poetry run pytest tests/enterprise/litellm/test_llm_factory.py -q -k "cache_write or cache_creation or cache_read_and_write"`
Expected: FAIL (`cache_creation` missing / `AttributeError` for the new helpers).

- [ ] **Step 3: Implement the helpers and both overrides as specified in Interfaces**

Copy `usage_metadata` and `input_token_details` before assigning (they are dicts on the message; do not mutate a shared dict). Docstring on `_cache_write_tokens`: langchain-openai < 1.3.5 drops this count; delete the mapping after upgrading.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `poetry run pytest tests/enterprise/litellm/test_llm_factory.py -q`
Expected: PASS (all tests in the file, including the existing `litellm_cost` ones).

- [ ] **Step 5: Commit**

```bash
git add src/codemie/enterprise/litellm/llm_factory.py tests/enterprise/litellm/test_llm_factory.py
git commit -m "EPMCDME-16827: Restore the cache-write token count on LiteLLM responses"
```

---

### Task 2: Carry the write count through `LLMRun` and `TokensUsage`

**Files:**
- Modify: `src/codemie/service/request_summary_manager.py` (`LLMRun`, `RequestSummary.calculate`)
- Modify: `src/codemie/core/models.py:1020` (`TokensUsage`)
- Modify: `src/codemie/agents/callbacks/tokens_callback.py` (`on_llm_end` `LLMRun(...)` at ~line 427; `on_llm_error` loop and `LLMRun(...)` at ~lines 471-519)
- Test: `tests/codemie/service/test_request_summary_manager.py`, `tests/codemie/agents/callbacks/test_tokens_callback.py`

**Interfaces:**
- Consumes: `input_token_details["cache_creation"]` from Task 1 (read by the existing `_usage_from_message`).
- Produces:
  - `LLMRun.cache_creation_tokens: int = 0`
  - `TokensUsage.cache_creation_tokens: int = 0` (next to `cached_tokens`)
  - `RequestSummary.calculate()` sets `tokens_usage.cache_creation_tokens = sum(run.cache_creation_tokens for run in self.llm_runs)`

- [ ] **Step 1: Write the failing tests**

```python
# test_request_summary_manager.py
def test_calculate_sums_cache_read_and_write_across_runs():
    # runs: (cached_tokens=5131, cache_creation_tokens=8), (cached_tokens=100, cache_creation_tokens=300)
    # -> tokens_usage.cached_tokens == 5231 and tokens_usage.cache_creation_tokens == 308
def test_tokens_usage_without_cache_creation_field_loads_as_zero():
    # TokensUsage.model_validate({"input_tokens": 1, "output_tokens": 1, "money_spent": 0.0}).cache_creation_tokens == 0

# test_tokens_callback.py (follow the file's existing on_llm_end/on_llm_error fixtures)
def test_on_llm_end_records_cache_creation_tokens():
    # usage_metadata input_token_details {"cache_read": 5131, "cache_creation": 8}
    # -> recorded LLMRun.cached_tokens == 5131 and LLMRun.cache_creation_tokens == 8
def test_on_llm_error_records_cache_creation_tokens():
    # same usage on the error path -> LLMRun.cache_creation_tokens == 8
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `poetry run pytest tests/codemie/service/test_request_summary_manager.py tests/codemie/agents/callbacks/test_tokens_callback.py -q -k "cache_creation or cache_read_and_write"`
Expected: FAIL (unknown field / attribute `cache_creation_tokens`).

- [ ] **Step 3: Add the fields, pass `cache_creation_tokens=cache_creation_tokens` in `on_llm_end`, accumulate `input_token_details.get("cache_creation", 0)` in `on_llm_error` and pass it, and sum it in `calculate()`**

`on_llm_error` keeps `cache_creation_tokens=0` in its `calculate_token_cost` call (no money change).

- [ ] **Step 4: Run the tests to verify they pass**

Run: `poetry run pytest tests/codemie/service/test_request_summary_manager.py tests/codemie/agents/callbacks/test_tokens_callback.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/codemie/service/request_summary_manager.py src/codemie/core/models.py src/codemie/agents/callbacks/tokens_callback.py tests/codemie/service/test_request_summary_manager.py tests/codemie/agents/callbacks/test_tokens_callback.py
git commit -m "EPMCDME-16827: Carry the cache-write token count into request usage"
```

---

### Task 3: Save both counts on the chat turn's assistant message

**Files:**
- Modify: `src/codemie/rest_api/models/conversation.py` (`ChatTurnData` ~line 53; assistant `GeneratedMessage(...)` in the turn builder ~line 581)
- Modify: `src/codemie/service/conversation_service.py:608-640` (`ChatTurnData(...)`)
- Test: create `tests/codemie/rest_api/models/test_conversation_cache_tokens.py`; extend `tests/codemie/service/test_conversation_service.py`

**Interfaces:**
- Consumes: `TokensUsage.cached_tokens`, `TokensUsage.cache_creation_tokens` (Task 2).
- Produces:
  - `ChatTurnData.cache_read_input_tokens: int = 0`, `ChatTurnData.cache_creation_input_tokens: int = 0` (placed with the other defaulted fields)
  - the assistant `GeneratedMessage` gets `cache_read_input_tokens=turn.cache_read_input_tokens`, `cache_creation_input_tokens=turn.cache_creation_input_tokens`
  - `conversation_service` passes `cache_read_input_tokens=params.tokens_usage.cached_tokens`, `cache_creation_input_tokens=params.tokens_usage.cache_creation_tokens`

- [ ] **Step 1: Write the failing tests**

```python
# test_conversation_cache_tokens.py (build ChatTurnData and call update_chat_history as test_conversation_money_spent.py does)
def test_assistant_message_carries_cache_token_counts():
    # ChatTurnData(..., cache_read_input_tokens=5131, cache_creation_input_tokens=8)
    # -> assistant message .cache_read_input_tokens == 5131 and .cache_creation_input_tokens == 8
def test_assistant_message_cache_counts_default_to_zero():
    # ChatTurnData without them -> both == 0
def test_user_message_has_no_cache_counts():
    # the user GeneratedMessage of the same turn -> both is None

# test_conversation_service.py (follow its existing upsert/tokens_usage test setup)
def test_upsert_passes_cache_counts_from_tokens_usage():
    # tokens_usage=TokensUsage(..., cached_tokens=5131, cache_creation_tokens=8)
    # -> ChatTurnData passed to update_chat_history has cache_read_input_tokens == 5131, cache_creation_input_tokens == 8
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `poetry run pytest tests/codemie/rest_api/models/test_conversation_cache_tokens.py tests/codemie/service/test_conversation_service.py -q -k "cache"`
Expected: FAIL (unexpected keyword / fields are `None`).

- [ ] **Step 3: Add the two `ChatTurnData` fields and the two pass-throughs as specified in Interfaces**

- [ ] **Step 4: Run the tests to verify they pass**

Run: `poetry run pytest tests/codemie/rest_api/models/ tests/codemie/service/test_conversation_service.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/codemie/rest_api/models/conversation.py src/codemie/service/conversation_service.py tests/codemie/rest_api/models/test_conversation_cache_tokens.py tests/codemie/service/test_conversation_service.py
git commit -m "EPMCDME-16827: Save cache token counts on chat turn messages"
```

---

### Task 4: Copy both counts onto workflow messages in a chat

**Files:**
- Modify: `src/codemie/service/workflow_execution/workflow_execution_service.py:709-712`
- Modify: `src/codemie/service/conversation/history_materializer.py:107-128` (`_materialize_execution_reference`)
- Test: `tests/codemie/service/workflow_execution/test_workflow_execution_service.py`, `tests/codemie/service/conversation/test_history_materializer_money.py`

**Interfaces:**
- Consumes: `TokensUsage.cached_tokens`, `TokensUsage.cache_creation_tokens` (Task 2).
- Produces: workflow assistant messages get `cache_read_input_tokens = tokens_usage.cached_tokens` and `cache_creation_input_tokens = tokens_usage.cache_creation_tokens`; when `tokens_usage` is `None`, both stay `None` (same rule as the input/output/money fields beside them).

- [ ] **Step 1: Write the failing tests**

```python
# test_workflow_execution_service.py (reuse the file's fixture for the final-output message update)
def test_final_message_carries_workflow_cache_counts():
    # execution.tokens_usage = TokensUsage(..., cached_tokens=5131, cache_creation_tokens=8)
    # -> assistant_message.cache_read_input_tokens == 5131 and .cache_creation_input_tokens == 8

# test_history_materializer_money.py (reuse its execution/reference builders)
def test_materialized_reference_carries_cache_counts():
    # -> materialized message .cache_read_input_tokens == 5131 and .cache_creation_input_tokens == 8
def test_materialized_reference_without_usage_has_no_cache_counts():
    # execution.tokens_usage is None -> both is None
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `poetry run pytest tests/codemie/service/workflow_execution/test_workflow_execution_service.py tests/codemie/service/conversation/test_history_materializer_money.py -q -k "cache"`
Expected: FAIL (fields are `None`).

- [ ] **Step 3: Add the two assignments in each place, next to the input/output/money copies**

- [ ] **Step 4: Run the tests to verify they pass**

Run: `poetry run pytest tests/codemie/service/workflow_execution/ tests/codemie/service/conversation/ -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/codemie/service/workflow_execution/workflow_execution_service.py src/codemie/service/conversation/history_materializer.py tests/codemie/service/workflow_execution/test_workflow_execution_service.py tests/codemie/service/conversation/test_history_materializer_money.py
git commit -m "EPMCDME-16827: Copy cache token counts onto workflow chat messages"
```

---

### Task 5: Verify end to end on the local stack

No product code. Backend: `worktrees/codemie-16827` on port 8081 (auto-reloads on code changes). Harness: `worktrees/codemie-test-harness-16827` (local, never pushed).

- [ ] **Step 1: Lint and the touched test areas**

Run (worktree root): `make ruff` then `poetry run pytest tests/enterprise/litellm tests/codemie/agents/callbacks tests/codemie/service tests/codemie/rest_api/models -q`
Expected: no lint errors; all tests pass.

- [ ] **Step 2: Run the PR #77 tests with the expected-failure marks ignored**

Run (harness worktree root):
`AUTH_USERNAME=admin@codemie.ai AUTH_PASSWORD=password CODEMIE_API_DOMAIN=http://127.0.0.1:8081 FRONTEND_URL=http://localhost:5173 PYTHONPATH="$(cygpath -w ../../docs/e2e)" poetry run pytest -p local_e2e_plugin -p no:cacheprovider -o log_cli=false --ui-headless codemie_test_harness/tests/llm/assistants/test_prompt_caching.py --runxfail -rA`
Expected: 4 passed.

- [ ] **Step 3: Cross-check against LiteLLM's spend log**

Run: `podman exec postgres psql -U postgres -d litellm -tAc "select to_char(\"startTime\",'HH24:MI:SS'), metadata->'usage_object'->>'cache_creation_input_tokens', metadata->'usage_object'->>'cache_read_input_tokens' from \"LiteLLM_SpendLogs\" where model_id like 'claude-sonnet-5%' and \"startTime\" > now() - interval '5 minutes' order by \"startTime\""`
Expected: for each test conversation, the message's `cacheCreationInputTokens` / `cacheReadInputTokens` equal the sum of its calls' rows (e.g. test 1: first answer write ≈ 7,4xx, second answer read equal to that write).

- [ ] **Step 4: Check a workflow message in a chat**

Create a temporary E2E test under the harness worktree (not committed) that runs a one-node Claude Sonnet 5 workflow twice in one chat conversation with a long stable system prompt, then reads the conversation history; or do the same through the API by hand.
Expected: the workflow messages have non-null `cacheCreationInputTokens` / `cacheReadInputTokens`, the second with a read > 0.

- [ ] **Step 5: Report** the commands run and their results; do not commit harness changes.
