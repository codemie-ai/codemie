# Cache token counts on GeneratedMessage

Ticket: EPMCDME-16827 (follow-up to the provider-native prompt caching change, MR !4819).

## Intent

`GeneratedMessage.cache_creation_input_tokens` and `cache_read_input_tokens` are declared but never
assigned, so the conversation API always returns `cacheCreationInputTokens` / `cacheReadInputTokens`
as `null`, even when the provider wrote to or read from its prompt cache. The fields should carry the
provider-reported counts, so cache accounting can be checked against provider usage (EPMCDME-16827
AC-5) and the QA tests in codemie-test-harness PR #77 can assert on them.

## Cause (verified locally)

A probe sent real Claude Sonnet 5 calls through `LiteLLMChatOpenAI` and `TokensCalculationCallback`,
streamed and non-streamed:

| Layer | Cache read | Cache write |
|---|---|---|
| LiteLLM response usage | `prompt_tokens_details.cached_tokens` | `prompt_tokens_details.cache_write_tokens` (also `cache_creation_tokens`, top-level `cache_creation_input_tokens`) |
| `usage_metadata` (langchain-openai 1.2.1) | `input_token_details.cache_read` | dropped |
| `LLMRun` → `TokensUsage` | `cached_tokens` | no field |
| Saved `GeneratedMessage` | `null` | `null` |

1. `langchain_openai.chat_models.base._create_usage_metadata` (1.2.1) maps only `cached_tokens`.
   Streamed chunks (`base.py:1337`) and non-streamed results (`base.py:1762`) both use it. No release
   before 1.3.5 maps a write count. langchain-ai/langchain#38762 (released in 1.3.5) added
   `cache_write_tokens` → `cache_creation` for OpenAI's explicit prompt caching; LiteLLM uses the same
   field name for Claude writes.
2. The write count is not carried past the callback, and neither count is copied onto the saved
   message: `conversation_service.py:617` (chat turn), `workflow_execution_service.py:710` and
   `history_materializer.py:115` (workflow messages in a chat) copy only input/output tokens and money.

## Approaches

- **A. Upgrade langchain-openai to ≥ 1.3.5.** No custom mapping, but it requires `langchain-core`
  ≥ 1.4.9 (currently pinned to 1.4.6 for a security fix) and `openai` ≥ 2.45 (currently 2.26): core
  libraries for every agent and workflow, a much larger change and risk.
- **B. Fill the write count in `LiteLLMChatOpenAI` (chosen).** Map `prompt_tokens_details.cache_write_tokens`
  into `usage_metadata.input_token_details.cache_creation` on both the streamed and the non-streamed
  path, the same field and key upstream 1.3.5 uses. The LiteLLM route then matches the direct Anthropic
  and Bedrock routes, whose LangChain packages already fill `cache_creation`. Becomes a no-op on a later
  upgrade and can then be deleted.
- **C. Side channel, as MR !4802 does** (`generation_info["litellm_cache_write_tokens"]`, read by its
  Langfuse callback). It leaves `usage_metadata` untouched because !4802's scope is Langfuse display
  only. For this ticket the count must reach CodeMie's own records, so C would need the token callback
  to read a non-standard channel as well.

Chosen: **B**, by the user.

## Design

1. **`LiteLLMChatOpenAI`** (`enterprise/litellm/llm_factory.py`): after the parent builds the message's
   `usage_metadata`, set `input_token_details["cache_creation"]` from the raw usage's
   `prompt_tokens_details.cache_write_tokens` when the parent did not set it. Covers the streamed path
   (extend the existing `_convert_chunk_to_generation_chunk` override) and the non-streamed path.
2. **Token callback** (`agents/callbacks/tokens_callback.py`): it already reads `cache_creation`; store it
   on `LLMRun` as a new count field next to `cached_tokens`, on the success path and on the error path.
3. **Request totals** (`service/request_summary_manager.py`): sum it into a new `TokensUsage` count field
   (default 0, so stored rows without it still load). Workflow runs store `TokensUsage` from the same
   summary as JSON, so they get it with no migration.
4. **Chat turn** (`conversation_service.py`, `ChatTurnData`, `Conversation.update_chat_history`): copy
   `TokensUsage.cached_tokens` → `cache_read_input_tokens` and the new write count →
   `cache_creation_input_tokens` onto the assistant `GeneratedMessage`.
5. **Workflow messages in a chat**: the same two copies in `workflow_execution_service.py:710` and
   `history_materializer.py:115`.

### Meaning of the values

- Both counts are parts of `input_tokens`, not additions to it (LiteLLM's `prompt_tokens` already
  includes them). Summed across every LLM call of the turn, like `input_tokens`.
- `0` when nothing was cached (non-Claude models, caching disabled); `null` on chat messages saved
  before this change. Workflow messages are rebuilt from the run's stored usage on every read, so a run
  stored before this change shows a write count of `0` (its read count was already stored).
- Whole responses served by LiteLLM's own response cache stay skipped by the callback, as today.

## Non-goals

- No change to `calculate_token_cost` or to money figures. On the LiteLLM route `money_spent` comes from
  LiteLLM, so it is unaffected. Routing analytics, which price locally, will price writes at the
  model's cache-write rate instead of as plain input; every Claude model in the local LiteLLM reports a
  cache-write rate.
- No langchain-openai / langchain-core upgrade.
- No change to analytics/metrics or the UI.
- Side effect on Langfuse, accepted: Langfuse's LangChain handler reads `usage_metadata.input_token_details`,
  so on the LiteLLM route cache writes now appear as `input_cache_creation` and are subtracted from
  `input`, as they already are on the direct Anthropic and Bedrock routes. Langfuse prices them with the
  model's `input_cache_creation` price, which must exist for the deployed Claude aliases. MR !4802 can read
  the standard key instead of its own `litellm_cache_write_tokens` and must not report writes twice.

## Constraints and coordination

- No database migration: conversation history and workflow `tokens_usage` are JSON-backed columns.
- MR !4802 (EPMCDME-10541, open) changes the same `_convert_chunk_to_generation_chunk` override. Tell
  its author; whichever MR merges second adapts. !4802 could then read the standard
  `cache_creation` field instead of its own side channel.

## Verification

- Unit tests per layer: the mapping on both paths, `LLMRun`/`TokensUsage` aggregation, the chat-turn
  save, and both workflow copy points.
- E2E: codemie-test-harness PR #77 tests (locally adjusted: single-deployment `claude-sonnet-5`, unique
  system prompt per test) against the local backend with `--runxfail`; all four must pass, and the
  values must match LiteLLM's spend-log rows for the same calls.
- Workflow messages: a temporary E2E test, or a manual API check, of a workflow run inside a chat.

## Left to the builder

- Field names for the new `LLMRun` / `TokensUsage` write counts, and the exact hook for the
  non-streamed path.
