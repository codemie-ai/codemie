# Technical Research

**Task**: langfuse observability prompt-caching llm-cost
**Generated**: 2026-11-09
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-10541 (Bug) — Cache cost not displayed in Langfuse when LLM caching is enabled via cache_disabled API parameter

When utilizing the LLM provider caching capability, there is a `cache_disabled` parameter available in the API endpoints. If the cache is *not* disabled (i.e., cache is used), Langfuse only displays the normal cost and does not display the cache cost separately. This results in incomplete analytics and reporting, as users cannot distinguish between costs incurred through cache hits and normal LLM usage.

Steps: configure provider with caching enabled (don't set disable_cache=true); send a request that gets a cache hit; check Langfuse; only normal cost is reported, cache cost not displayed.

Expected: Langfuse displays both normal LLM cost and cache cost for all provider requests, including cached ones; users can differentiate and audit the breakdown.

Acceptance criteria:
- Cache cost for LLM provider requests is correctly calculated and shown in Langfuse alongside normal cost.
- Both cache and normal costs are displayed for any request where caching was involved.
- Reporting allows filtering and breakdown of cached vs non-cached costs.
- Documentation is updated to cover cache cost handling for LLM providers.

Context from prior analysis (verify, don't trust blindly):
- Backend only (codemie repo). The API field is actually `disable_cache` (core/models.py:715, workflow_execution.py:332) -> set_disable_prompt_cache ContextVar -> core/dependecies.py:312-335 enables SmartCacheCallbackHandler for Claude.
- Langfuse receives usage via langfuse.langchain CallbackHandler (langfuse 4.15.2). We never send cost_details, so Langfuse prices server-side from its model table: cache read cost shows only if the Langfuse model definition matches our LiteLLM model name and has an input_cache_read price.
- LLM calls go through LiteLLMChatOpenAI(AzureChatOpenAI) in src/codemie/enterprise/litellm/llm_factory.py:154. langchain_openai maps prompt_tokens_details.cached_tokens -> input_token_details.cache_read (Langfuse -> input_cache_read), but LiteLLM's top-level cache_creation_input_tokens (cache writes) is dropped and priced as plain input.
- LiteLLMChatOpenAI._convert_chunk_to_generation_chunk (llm_factory.py ~287) stores LiteLLM's actual cost into generation_info["litellm_cost"] (streaming only?); consumed only by TokensCalculationCallback (src/codemie/agents/callbacks/tokens_callback.py:82).
- Langfuse provider has update_current_generation(usage_details, cost_details) at src/codemie/enterprise/observability/langfuse_provider.py:258; Langfuse CallbackHandler factory in src/codemie/enterprise/langfuse/dependencies.py.
- Proposed direction: forward litellm_cost + cache read/write token counts onto the Langfuse generation as cost_details/usage_details. Investigate how feasible that is given the Langfuse LangChain CallbackHandler owns the generation lifecycle (e.g. subclass/wrap CallbackHandler on_llm_end, or set usage in the LLMResult before Langfuse reads it), non-streaming path, non-LiteLLM paths, workflows, and where docs live (codemie-docs repo at /Users/Anton_Atrashkou/codemie-dev/codemie-docs, and codemie/docs).

---

## 2. Codebase Findings

Repo: Python/FastAPI, Poetry. Pinned: langchain-core 1.4.0, langchain-openai ^1.2.1 (installed 1.2.1), langchain-anthropic 1.4.0, langchain-anthropic-smart-cache ^0.2.3, litellm 1.99.2; installed langfuse 4.15.2, codemie_enterprise 2.3.44 (site-packages, not in repo).

### Existing Implementations

**Purpose A — "Langfuse shows token usage per LLM call, split into cache read / cache write / normal input"**
- `langfuse.langchain.CallbackHandler.on_llm_end` (site-packages `langfuse/langchain/CallbackHandler.py:1318-1352`) — the only writer of usage onto LangChain generations. Calls `_parse_usage(response)` and `generation.update(output, usage, usage_details=llm_usage, input, model).end()`. **Never sets `cost_details`** on LLM generations (only `cost_details={"total": 0}` on non-LLM spans, lines 469/863/1161/1385). The generation is detached by `run_id` (`_detach_observation`) and ended inside the same call.
- `_parse_usage` (`CallbackHandler.py:1723`): reads `llm_output["token_usage"]`, then iterates generations and **overrides** it with `message.usage_metadata` when present (`:1760`). For `ChatOpenAI`/`LiteLLMChatOpenAI` messages, `usage_metadata` is present, so the LangChain-normalized form wins.
- `_parse_usage_model` (`CallbackHandler.py:1525`): `input_token_details.{k}` -> `input_{k}` and subtracts it from `input`; `prompt_tokens_details` dict -> `input_{k}` (only reached if raw OpenAI usage is the source); Anthropic nested `cache_creation` -> `cache_creation_*`. Drops non-int values.
- `langchain_openai._create_usage_metadata` (site-packages `langchain_openai/chat_models/base.py:3984-4031`): maps only `prompt_tokens_details.cached_tokens` -> `input_token_details.cache_read` and `audio_tokens`. Top-level `cache_creation_input_tokens` and `prompt_tokens_details.cache_write_tokens`/`cache_creation_tokens` are not mapped. Net Langfuse usage on the LiteLLM path: `input` (= prompt_tokens − cache_read, still including cache writes), `output`, `total`, `input_cache_read`, `output_reasoning`.
- `langchain_anthropic` (direct, non-LiteLLM): `chat_models.py:2077-2078` sets `input_token_details.cache_read` and `cache_creation` (+ ephemeral tiers) -> Langfuse gets `input_cache_read` and `input_cache_creation`.
- `TokensCalculationCallback._usage_from_message` (`src/codemie/agents/callbacks/tokens_callback.py:142-158`): reads the same `usage_metadata.input_token_details.cache_read` / `cache_creation` for CodeMie's own metrics/spend.

**Purpose B — "Langfuse shows cost per call, with cache cost separate"**
- Nothing in CodeMie sends `cost_details` for LangChain LLM calls. Langfuse prices server-side from its model table (server behaviour; unverified from repo — no code registers Langfuse model definitions: grep `models.create|input_cache_read` in `src` and `codemie_enterprise` found nothing).
- `LiteLLMChatOpenAI._convert_chunk_to_generation_chunk` (`src/codemie/enterprise/litellm/llm_factory.py:276-290`): copies LiteLLM `usage.cost` into `generation_info["litellm_cost"]` — **streaming path only** (no `_create_chat_result` override in the class). Single total, no cache split.
- `TokensCalculationCallback._extract_proxy_cost` (`tokens_callback.py:79-90`): sole reader of `litellm_cost`; falls back to `generation_info["headers"]["x-litellm-response-cost"]`. No code sets `include_response_headers` (grep found none), so the non-streaming header source depends on langchain_openai defaults.
- `calculate_token_cost` (`src/codemie/core/utils.py:~405-470`): local pricing returning `(total, cached_tokens_cost, cache_creation_cost)` using `CostConfig` (`cache_read_input_token_cost`, `cache_creation_input_token_cost`); handles OpenAI-superset vs Anthropic-native input forms by magnitude. Used by `TokensCalculationCallback._calculate_cost` only off the LiteLLM path (`tokens_callback.py:121-123` returns `None` when `uses_litellm(CHAT)`).
- `ObservabilityProvider.update_current_generation(usage_details, cost_details)` — `base.py:168`, `langfuse_provider.py:258` (calls `client.update_current_generation`), `phoenix_provider.py:252` (maps to OpenInference keys). Only consumer: `src/codemie/service/stt_service.py:332` (with `_cost_details` at `:190` producing `{"input","output","total"}`). Docstring (`base.py:183`): "for calls made outside LangChain ... inside a frame opened with observe(as_type='generation')".
- `llm_proxy_monitoring_service.py:~270-320`: proxy (coding-agent) traces to Langfuse via `langfuse.start_span`, gated by `LLM_PROXY_LANGFUSE_TRACES`; a span, no usage/cost.

**Purpose C — "Prompt caching is on/off per request"**
- `disable_cache` fields: `src/codemie/core/models.py:715`, `src/codemie/core/workflow_models/workflow_execution.py:332`; threaded through `workflows/workflow.py:144/338/693/907`, `supervisor_workflow.py:48`, `workflows/nodes/agent_node.py:88/291`, `workflows/utils/utils.py:528`.
- ContextVar `disable_prompt_cache` (`src/codemie/core/dependecies.py:128,170-177`); gate at `dependecies.py:312-335` adds `SmartCacheCallbackHandler` for Claude only (excluding Bedrock claude-3-5-sonnet, Vertex Claude unless `VERTEX_AI_ANTHROPIC_ENABLE_PROMPT_CACHE`, and Azure OpenAI unless via LiteLLM). Non-Claude providers (OpenAI auto-caching) are unaffected by the flag.
- Separate concept: LiteLLM whole-response cache (`src/codemie/core/llm_cache.py`, `is_litellm_proxy_cache_hit` via `x-litellm-cache-key`); `llm_cache.py:40` explicitly treats provider `cache_read` as *not* a whole-response hit; `TokensCalculationCallback` skips such generations (`tokens_callback.py:205-210`).

**Other touched code**
- Callback assembly: `codemie_enterprise/langfuse/service.py:108-137` returns `[LangfuseTraceIOCallback(), CallbackHandler()]` (order is load-bearing per its comment). `src/codemie/agents/utils.py:418-427` builds agent run-config callbacks and appends `LangfuseLiteLLMErrorOutputCallback`; `src/codemie/workflows/workflow.py:1086-1090` builds workflow graph callbacks (no error callback). Model-local callbacks (`TokensCalculationCallback`, `SmartCacheCallbackHandler`) attached at `dependecies.py:296,327`.
- `LangfuseLiteLLMErrorOutputCallback` (`agents/utils.py:50-90`): existing pattern of a sibling `BaseCallbackHandler` writing to the Langfuse generation via `client.update_current_generation`, on `on_llm_error`.

### Decisions Already in the Code
- Langfuse CallbackHandler is instantiated inside the external `codemie_enterprise` package, not in this repo (`service.py:128-134`); `src/codemie/enterprise/langfuse/dependencies.py:213` just forwards. Alternative (subclass in-repo) none found; reason: enterprise packaging.
- LiteLLM cost is authoritative on the LiteLLM path; local re-pricing is forbidden there ("AD-4", "AD-22", "AD-28" in `tokens_callback.py:107-117`).
- `update_current_generation` is designated for non-LangChain calls (`base.py:183-186`); LangChain generations are owned and ended by `CallbackHandler.on_llm_end`.
- Provider prompt cache vs LiteLLM response cache are kept distinct (`llm_cache.py:38-42`).
- Cost data shape: LiteLLM's chunk `usage.cost` is a single total; cache split is only available as token counts (`cache_read_input_tokens`, `cache_creation_input_tokens` in `spend_logs_model.py:172-173`, LiteLLM `Usage`/`PromptTokensDetailsWrapper.cache_write_tokens` in `litellm/types/utils.py:1623`).

### Task Statements Checked Against the Code
- "parameter is `cache_disabled`" — contradicted: field is `disable_cache` (`core/models.py:715`); `cache_disabled` is only a local variable (`dependecies.py:312`). Prior-analysis correction holds.
- `disable_cache` -> ContextVar -> SmartCacheCallbackHandler for Claude — holds (`dependecies.py:312-335`).
- "We never send cost_details" — holds for LangChain LLM generations (only STT uses it).
- Langfuse prices from its model table / needs `input_cache_read` price — unverified (Langfuse server behaviour; settle with Langfuse model-definition docs or a recorded trace).
- langchain_openai maps cached_tokens -> cache_read; cache_creation dropped and counted as input — holds (`langchain_openai/chat_models/base.py:3996-4003`; Langfuse `_parse_usage_model` subtracts only cache_read from `input`).
- LiteLLMChatOpenAI at llm_factory.py:154 — holds. `litellm_cost` streaming only — holds (only `_convert_chunk_to_generation_chunk` sets it). Consumed only by TokensCalculationCallback — holds (`tokens_callback.py:82`; no other grep hit).
- `update_current_generation` at langfuse_provider.py:258 — holds; it targets the *current OTEL-context* generation, while CallbackHandler ends its generation within `on_llm_end` via `_detach_observation(run_id)` — whether a sibling callback can still update it depends on callback order and context; unverified.
- "Reporting allows filtering and breakdown" — refers to Langfuse UI; no CodeMie code involved; unverified.
- Proposed direction (forward cost/cache tokens) keeps `TokensCalculationCallback` as the CodeMie spend mechanism in place (separate consumer of the same data).

### Consumers of Changed Contracts
- `generation_info["litellm_cost"]`: `tokens_callback.py:82`; test `tests/enterprise/litellm/test_llm_factory.py:928-976`.
- `message.usage_metadata.input_token_details`: Langfuse `_parse_usage`, `TokensCalculationCallback._usage_from_message` (`:152-158`) and `:481`, Phoenix OTEL auto-instrumentation (not inspected). Any added key (e.g. `cache_creation`) would change `input` subtraction in Langfuse and `cache_creation_tokens` in CodeMie spend — `calculate_token_cost` is magnitude-sensitive (`core/utils.py:~450`).
- `get_callback_handler()` list: `agents/utils.py:418`, `workflows/workflow.py:1086`, `enterprise/observability/__init__.py:24`, `langfuse_provider.py:113,179`.
- `ObservabilityProvider.update_current_generation`: `stt_service.py:332,350`; tests `tests/enterprise/observability/test_update_current_generation.py`.

### Architecture and Layers Affected
- Enterprise integration layer: `enterprise/litellm/llm_factory.py`, `enterprise/observability/*`, `enterprise/langfuse/*`, external `codemie_enterprise.langfuse.service`.
- Agent callback layer: `agents/utils.py`, `agents/callbacks/tokens_callback.py`.
- LLM construction: `core/dependecies.py`.
- Workflow runtime: `workflows/workflow.py` callback config.

### Integration Points
- LiteLLM proxy (OpenAI-compatible usage incl. `cost`, `cache_creation_input_tokens`, `prompt_tokens_details`).
- Langfuse server (OTEL-based v4 SDK); Phoenix via OpenInference.
- Direct providers (Anthropic, Bedrock, Vertex) via `get_llm_by_credentials_raw` (`dependecies.py:395+`).

### Patterns and Conventions
- Observability goes through `get_observability_provider()` (provider-agnostic; Langfuse/Phoenix/noop); every method "must never raise" (`_safe_call`).
- Per-request callbacks appended after provider handlers (`agents/utils.py:425-427`).
- LiteLLMChatOpenAI overrides LangChain hooks with `object.__setattr__` for non-field attrs.

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/integration/llm-providers.md:47-51` — mentions Langfuse only for STT generation tracing.
- `codemie/docs/` — no Langfuse or cache-cost doc (grep).
- codemie-docs: `docs/admin/configuration/observability/index.md:81-108` ("What Langfuse Tracks": "Token usage and estimated cost per request"); `docs/admin/configuration/codemie/api-configuration.md` (env vars). No page mentions `disable_cache` or prompt caching (grep).

### Architectural Decisions
- AD-4/AD-22/AD-28 cost rules (inline, `tokens_callback.py:107-117`).
- Callback order note in `codemie_enterprise/langfuse/service.py:131-133`.

### Derived Conventions
- Provider-agnostic observability primitives with Phoenix parity (key mapping in `phoenix_provider.py:277-281`).

---

## 4. Testing Landscape

### Existing Coverage
- `tests/enterprise/litellm/test_llm_factory.py:928-976` — litellm_cost injection.
- `tests/codemie/agents/callbacks/test_tokens_callback.py` — usage/cost extraction.
- `tests/codemie/agents/test_agents_utils.py:655-706` — error callback and its ordering after Langfuse handler.
- `tests/enterprise/observability/test_update_current_generation.py`, `test_langfuse_provider.py`, `test_phoenix_provider.py`, `test_noop_provider.py`.
- `tests/codemie/service/test_stt_service.py` — cost_details usage.

### Testing Framework and Patterns
pytest with `unittest.mock` patches of `get_observability_provider` / Langfuse client; fake `LLMResult`/`ChatGeneration` objects.

### Coverage Gaps
- No test drives a real `langfuse.langchain.CallbackHandler` with cache usage (no test imports `_parse_usage`).
- No test for non-streaming LiteLLM cost propagation; no test of `disable_cache` -> Langfuse output.

---

## 5. Configuration and Environment

### Environment Variables
`LANGFUSE_TRACES`, `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BLOCKED_INSTRUMENTATION_SCOPES`, `OBSERVABILITY_PROVIDER` (`config.py:635-646`); `LLM_PROXY_TRACK_USAGE`, `LLM_PROXY_LANGFUSE_TRACES` (`config.py:731-732`); `VERTEX_AI_ANTHROPIC_ENABLE_PROMPT_CACHE`.

### Configuration Files
`src/codemie/configs/config.py`; model `CostConfig` (llm_config) with cache read/creation prices.

### Feature Flags and Deployment Concerns
Langfuse is enterprise-gated (`HAS_LANGFUSE`); CallbackHandler factory ships in `codemie_enterprise` 2.3.44 — a change there is a separate package release.

---

## 6. Risk Indicators

- Langfuse `CallbackHandler.on_llm_end` updates and ends the generation in one call; it reads only `usage_details`, never `cost_details` (`CallbackHandler.py:1346-1352`). Speculative: any cost forwarding must land in the `LLMResult`/message before that call or replace/wrap the handler, which lives in `codemie_enterprise`.
- Speculative: `client.update_current_generation` from a sibling callback may not target the CallbackHandler's generation (it is detached by run_id, not necessarily OTEL-current); unverified.
- `litellm_cost` exists only on the streaming path (`llm_factory.py:276-290`); non-streaming models (`features.streaming=False`, `dependecies.py:368-372`) carry no cost.
- LiteLLM cost is a single total; no cache-cost split exists anywhere in the LiteLLM path — split would be token-based.
- Adding `cache_creation` to `usage_metadata` changes `TokensCalculationCallback` spend inputs and Langfuse `input` subtraction (Consumers subsection).
- Ticket names `cache_disabled`; real field is `disable_cache`; and `disable_cache` only affects Claude (Purpose C) — OpenAI auto-caching is independent of the flag.
- Ambiguity between provider prompt cache and LiteLLM response cache (`llm_cache.py`).
- Server-side Langfuse model price definitions are outside the repo; "filtering/breakdown" AC depends on Langfuse UI.
- Phoenix provider parity (`phoenix_provider.py`) and workflows (`workflow.py:1086`, no error-callback) are additional surfaces.

---

## 7. Summary for Complexity Assessment

The Langfuse generation for every LangChain LLM call is written by the third-party `langfuse.langchain.CallbackHandler` (instantiated in the external `codemie_enterprise` package), which derives usage from `message.usage_metadata` and never sends `cost_details`. On the LiteLLM path (`LiteLLMChatOpenAI`), `langchain_openai` maps only `cached_tokens` to `cache_read`, so Langfuse sees `input_cache_read` but cache writes are folded into `input`; LiteLLM's authoritative cost is captured as `generation_info["litellm_cost"]` on streaming only and is read solely by CodeMie's `TokensCalculationCallback`. Direct Anthropic calls already emit both `cache_read` and `cache_creation`.

Layers touched: enterprise LiteLLM factory, observability provider/callback assembly (agents and workflows), possibly the external enterprise package. Novelty: injecting cost/usage into a third-party handler's generation lifecycle; the in-repo `update_current_generation` primitive is documented for non-LangChain calls only. Data for a cache-cost split exists only as token counts plus a single LiteLLM total.

Tests exist for litellm_cost injection, tokens callback, and provider primitives, but nothing exercises Langfuse's real usage parsing or non-streaming cost. Key risks: handler ownership/order, streaming vs non-streaming asymmetry, side effects on CodeMie spend accounting if `usage_metadata` changes, Langfuse server-side price definitions outside the repo, and the `cache_disabled`/`disable_cache` naming plus Claude-only scope of the flag.

---

## 8. External References

- `/Users/Anton_Atrashkou/codemie-dev/codemie-docs` — resolved. Relevant page: `docs/admin/configuration/observability/index.md:81-108` — Langfuse section; "What Langfuse Tracks: ... Token usage and estimated cost per request". No page covers `disable_cache` or prompt-cache cost.
- `codemie/docs` — resolved; no Langfuse/cache-cost content (only `docs/superpowers/...` task dirs and unrelated feature docs).
- Installed packages read as evidence: `langfuse 4.15.2` `langchain/CallbackHandler.py` (on_llm_end `:1318`, `_parse_usage_model` `:1525`, `_parse_usage` `:1723`); `langchain_openai 1.2.1` `chat_models/base.py:3984`; `codemie_enterprise 2.3.44` `langfuse/service.py:108-137`.
