# EPMCDME-10541 - Langfuse shows cache cost for LLM calls

## Problem

When provider prompt caching is in play, Langfuse generations show wrong or missing cache cost. We never send `cost_details`, so Langfuse prices server-side from its model table, and the token shape we feed it is wrong on some paths. The ticket says `cache_disabled`; the real field is `disable_cache` (`core/models.py:715`), and it only gates Claude's SmartCache (`core/dependecies.py:312-335`). The fix does not depend on the flag: it must be right whenever cache tokens appear.

Verified state (analysis sec. 2 and the verification run in the task):
- LiteLLM path: `langchain_openai` maps only `cached_tokens` to `cache_read`; cache writes are priced as plain input.
- ChatAnthropic (`provider: anthropic`): cache writes arrive as `ephemeral_5m_input_tokens` / `ephemeral_1h_input_tokens` with `cache_creation` set to 0, keys Langfuse does not price, so Langfuse shows no cache-write cost. ChatAnthropicVertex reports plain `cache_creation` and is not affected.
- ChatBedrockConverse: `input_tokens` already excludes cache, but Langfuse subtracts cache again (50 becomes 0).
- Cache reads are priced correctly on all paths.

## Goals

1. Each LLM generation in Langfuse carries `cost_details` from the cost CodeMie already treats as true: LiteLLM's figures on the LiteLLM path, the same cost resolution `TokensCalculationCallback` uses (`llm_service.get_model_cost` + `calculate_token_cost`, `core/utils.py:398`) on direct paths. The Langfuse total equals that authoritative total exactly.
2. `usage_details` on direct paths are corrected: ephemeral cache-write tokens land on a priced cache-creation key, and Bedrock input is not subtracted twice. On the LiteLLM path, cache-write tokens are split out when the response reports them.
3. Works for agents and workflows, streaming and non-streaming, LiteLLM on and off (`LLM_PROXY_ENABLED=false` with enterprise installed).

## Non-goals

- Documentation is in scope: admin guide, Langfuse section, "Cost and Prompt Caching", in https://github.com/codemie-ai/docs/pull/578.
- No Langfuse UI, dashboards or reports; no filtering/breakdown work beyond the per-call data.
- No change to LiteLLM or Langfuse configuration, nor Langfuse model-price definitions.
- No change to `usage_metadata` as seen by CodeMie. The new callback only calls the spend functions (and read-only routing helpers spend already uses); the one spend change is the cache-write fix below, including its failed-call path.
- No fix of the Bedrock magnitude heuristic in `calculate_token_cost` (Langfuse mirrors spend by design).
- Spend cache-write fix (added after review, in scope): spend reads `ephemeral_5m/1h_input_tokens` when `cache_creation` is 0, and `calculate_token_cost` prices writes at the input price when `cache_creation_input_token_cost` is not set. See Consistency with CodeMie spend. On a failed call (`TokensCalculationCallback.on_llm_error`, non-LiteLLM path) spend also counts those writes and passes `cached_tokens_money_spent` and `cached_tokens_creation_cost` into `LLMRun`, as the success path does, also when the call reports only cache tokens, so the request summary shows the cache cost of failed calls (added in MR review).
- No use of `litellm.model_cost` for the streaming split; prices come from `llm_service.get_model_cost`.
- No reading of a cost figure out of `TokensCalculationCallback` / `request_summary_manager` (see Decisions).
- No streaming cost breakdown taken from the usage chunk (the deployed LiteLLM version sends none). Only the cache-write token count is read from the final chunk.
- No patching or subclassing of `codemie_enterprise` or of `langfuse`.
- Behaviour without codemie-enterprise Langfuse is unchanged.
- No pre-implementation trace check and no conclusions about caching from the local LiteLLM (it routes via DIAL and strips `cache_control`).
- Phoenix parity is out of scope.

## Consistency with CodeMie spend

Langfuse shows the cost CodeMie spend books, through the same functions, and does not reprice. Spend reads `input_token_details.cache_creation`, else `ephemeral_5m_input_tokens` + `ephemeral_1h_input_tokens` (`codemie.core.token_cost.cache_write_tokens`, shared by spend and the Langfuse usage builder, as is the uncached-input rule `uncached_input_tokens`), and `calculate_token_cost` prices those writes at `cache_creation_input_token_cost`, else at `cost.input`. On direct Anthropic both usage and cost therefore carry an `input_cache_creation` line. This spend fix was added after the autoreview finding, at the developer's request. If spend's pricing changes, Langfuse follows without a code change here.

## Design

### Component

New `LangfuseCostCallback(BaseCallbackHandler)` in a new module `src/codemie/enterprise/langfuse/cost_callback.py` (enterprise integration layer, next to `dependencies.py`). `run_inline = True`. It is constructed with the configured `llm_model` (the same value the builders pass to `TokensCalculationCallback`); the workflow builder passes `None`, because its graph config is shared by all nodes and has no single model. It implements `on_chat_model_start` (to stash the routing pair and the started model, below) and `on_llm_end`. Its per-run state is that stash, keyed by `run_id` and popped in `on_llm_end` and `on_llm_error`; the served model otherwise comes from the response itself. `on_llm_error` only drops that state and never prices the failed call: Langfuse's own `CallbackHandler.on_llm_error` runs after this callback and writes `cost_details={"total": 0}`, the last write wins, so a failed generation shows 0 in Langfuse (spend still books it). The module docstring names the three channels that write to a Langfuse generation (provider `update_current_generation`, the error callback, this one).

It follows the existing `LangfuseTraceIOCallback`-before-`CallbackHandler` pattern. It is an in-repo sibling, because the handler is built inside `codemie_enterprise`.

### Registration

One helper in `enterprise/langfuse/dependencies.py` takes the provider's handler list and the `llm_model`, and returns the list with the cost callback inserted immediately before the `langfuse.langchain.CallbackHandler` instance. If no such instance is in the list (no enterprise, Phoenix, noop, Langfuse off) the list is returned untouched and nothing is registered. Both builders call it: `agents/utils.py:418-427` and `workflows/workflow.py:1086-1090`. A test fails when a run-config builder that adds the Langfuse handler does not call the helper. `run_inline = True` is required because inline handlers are awaited before the non-inline Langfuse handler under the async manager; under the sync manager list order is enough.

### Callback order versus the spend callback (verified)

`TokensCalculationCallback` is a model-local callback (`llm.callbacks = [...]`, `core/dependecies.py:296`); ours and Langfuse's come from the run config (inheritable). LangChain's `_configure` puts inheritable handlers first and adds local ones after them (`langchain_core/callbacks/manager.py:2412-2448`). `ahandle_event` awaits inline handlers sequentially in list order, then gathers the non-inline ones (`manager.py:437-453`). So `on_llm_end` runs ours first, spend second (both inline), Langfuse last; the sync manager is list order too. Spend has not finished when ours runs, so its computed cost is not available to ours. It is also not stored in a shareable per-run form: `on_llm_end` ends in `request_summary_manager.update_llm_run(request_id, LLMRun(...))` (`tokens_callback.py:426-437`), an aggregate by request that carries only totals and cache costs, with no input/output split, and its money is `None` (unsettled) on the LiteLLM path. Making spend run first or publish per-run data would edit spend code (non-goal). Therefore the new callback calls the same functions itself.

### How the data reaches the generation (verified in langfuse 4.15.2)

Read in the installed package (`langfuse/langchain/CallbackHandler.py`, `langfuse/_client/span.py`):
- `on_llm_start` stores the generation in `handler._runs[run_id]` (`:1248` via `_attach_observation` `:711`; dict declared `:171`).
- `on_llm_end` (`:1318-1351`) computes `llm_usage = _parse_usage(response)` (`:1337`), then `_detach_observation` pops the entry from `_runs` (`:1342`, `:740`), then calls `generation.update(output, usage=llm_usage, usage_details=llm_usage, input, model).end()` (`:1345-1351`). It never passes `cost_details`.
- `update` returns early on a non-recording span (`span.py:676`), otherwise sets attributes with every `None` argument filtered out (`attributes.py:158`; `span.py:732`). So an earlier `update(cost_details=...)` survives Langfuse's later `update`, while an earlier `update(usage_details=...)` is overwritten.
- `_parse_usage` (`:1723-1769`) takes `llm_output["token_usage"]`/`["usage"]` first, then, per generation, `generation_info["usage_metadata"]` if present and parseable (`:1736-1744`; this skips the message-based sources for that generation), otherwise `response_metadata["usage"]` or `message.usage_metadata` (`:1746-1767`). `_parse_usage_model` (`:1525-1720`) renames `input_tokens`/`output_tokens`/`total_tokens`, subtracts every `input_token_details` entry from `input` (`:1594-1605`, this is the Bedrock double subtraction), expands `output_token_details` the same way, passes unknown int keys through, and drops non-int values (`:1718`).

Mechanism (smaller than wrapping the generation, and it needs no proxy object):
- **cost_details**: the callback looks up `handler._runs.get(run_id)` before Langfuse's `on_llm_end` runs, and calls the public `update(cost_details=...)` on it. `_runs` is the only private attribute touched, in one function `_attach_cost(handler, run_id, cost_details)`. The callback holds the handler given at registration.
- **usage_details**: the callback writes a Langfuse-shaped dict to `generation_info["usage_metadata"]` of the response's generations (a new key on the in-memory `LLMResult`; no repo code reads that key - grep of `src/`; `message.usage_metadata`, which CodeMie spend reads, is never touched).

**usage merge rule.** The callback writes the key only when a correction applies (direct path with cache tokens; LiteLLM path with a cache-write count). Otherwise nothing is written and Langfuse's own parse stands, exactly as today (AC10). When written, Langfuse's `_parse_usage` takes it over wholesale for that generation, so there are no per-key merges and no stale keys. The dict has two parts. The callback owns the input side: `input` (uncached tokens), `input_cache_read`, `input_cache_creation`, with no `input_token_details`, so Langfuse subtracts nothing further. Langfuse still owns the output side: the dict carries `output_tokens`, `total_tokens` and a copy of `output_token_details` (reasoning and so on) in the original names, and Langfuse renames and splits them as for any call.

**Failure behaviour.** If `_runs` is missing, the entry is absent or not a recording generation, `update` is missing or raises, or `generation_info` cannot take the key: skip that part, log one warning per reason and model per process (not per call; includes the model name), never raise. A missing handler affects cost only; the usage correction does not depend on it.

### Getting cost per call (decided by evidence in the response, not by config)

Inspect each generation's `generation_info` and message. Gates, stated against `TokensCalculationCallback` (`tokens_callback.py:97-139`, `:182-185`, `:207-213`): the Langfuse callback does **not** gate on `LLM_PROXY_TRACK_USAGE` (the presence of headers or `litellm_cost` is the evidence); it applies the same cache-hit detection (`is_llm_cache_hit(response)` and per-generation `is_litellm_proxy_cache_hit`): such a generation is not priced and gets `cost_details = {"total": 0}` with no component keys (usage as today). Spend books nothing for it, and sending no `cost_details` would let Langfuse price the cached tokens itself; and, like the spend callback, it never prices locally when `uses_litellm(CHAT)` is true. The branch logic stays duplicated on purpose: sharing it would edit the spend code (non-goal). A parity test feeds the same generations to both and asserts they pick the same source and, on direct paths, the same total.

**Served model (same resolution as spend, `tokens_callback.py:415`).** The model used for pricing (direct path, and the streaming split) is `routed_model or response_model or started_model or llm_model`, built from four inputs the callback gets without touching spend code:
- `routed_model`: in `on_chat_model_start(..., metadata)` the callback calls `read_routing_ctx(metadata)` (`core/router_chat_model.py`, the same read-only helper spend calls at `tokens_callback.py:557-561`) and stashes the `(router, decision)` pair by `run_id`; spend's own `_pending` is private to it and, also, not yet consumed when ours runs, so ours keeps its own copy. In `on_llm_end` the callback pops the pair, falls back to `create_router(llm_model)` (memoized, as `tokens_callback.py:71-77`) when none was stashed, and calls `router.routing_info(decision, _iter_header_maps(response)).routed_model` (`tokens_callback.py:402`, `:415`). Both are read-only helpers spend already uses; `routing_info` is assumed side-effect free (to be confirmed in the plan).
- `response_model`: `generation_info["model"]`, else `message.response_metadata["model"]`/`["model_name"]` (`tokens_callback.py:181`, `:161-168`).
- `started_model`: the model in `on_chat_model_start`'s `invocation_params` (`model`, else `model_name`), stashed by `run_id`. It stands in for the configured model of a workflow node, which spend's per-node callback gets as `llm_model`; outside workflows it equals the configured model. Warnings name it too, so a workflow's warnings do not all read `model=None`.
- `llm_model`: the constructor argument above (`None` in workflows).

- **LiteLLM non-streaming**: the total is read with the spend callback's own parser (`TokensCalculationCallback._extract_proxy_cost`, `tokens_callback.py:80-90`, called read-only) from `generation_info["headers"]`. Headers reach `generation_info` via `include_response_headers` (`enterprise/litellm/llm_factory.py:429`, tied to `LLM_PROXY_TRACK_USAGE`), which `langchain_openai` copies as `dict(raw_response.headers)` (`chat_models/base.py:1641-1642`, `:1665`); httpx lower-cases header keys, and values are strings (the repo reads the lower-case total key at `tokens_callback.py:86`). Component headers, verified in the installed litellm 1.99.2 (`proxy/common_request_processing.py` ~:1440-1520, values from `cost_breakdown` ~:1296-1321, None/empty values omitted): `x-litellm-response-cost` (the billed total: original minus discount plus margin), `-original`, `-discount-amount`, `-margin-amount`, `-margin-percent`, `-input`, `-output`, `-cache-read`, `-cache-creation`, `-reasoning`, `-tool-usage`. Only the first has a repo reader today. Header presence on real responses is confirmed post-implementation (open risk). With track-usage off, no headers: usage only plus the warning below.
- **LiteLLM streaming**: `generation_info["litellm_cost"]` (total, `llm_factory.py:273-289`, independent of the track-usage flag). Streaming returns only the total (the usage chunk carries no breakdown in the deployed version), so the total is split proportionally using prices from the proxy catalog, `llm_service.get_model_cost(billed_model)` (a `CostConfig`, `configs/llm_config.py:26`; not `litellm.model_cost`), with `billed_model` resolved as above. Split rule: buckets are uncached input (`CostConfig.input`), cache read (`cache_read_input_token_cost`), cache write (`cache_creation_input_token_cost`, else `CostConfig.input`, as `calculate_token_cost` prices writes) and output (`CostConfig.output`); batch rates are ignored; each bucket's weight is tokens x price and its component is `total * weight / sum(weights)`, for buckets with tokens > 0 only. If any bucket with tokens > 0 has no price (`None`) or `get_model_cost` returns nothing, send `total` only (no components, no cache zeros), keep the cache token counts in usage, and log a warning naming the model. Unverified on the live proxy (see risks).
- **Direct paths** (no LiteLLM evidence, and `uses_litellm(CHAT)` is false): exactly the spend resolution - `llm_service.get_model_cost(billed_model)` with `billed_model` as defined above, then `calculate_token_cost(...)` with the message's `usage_metadata` (`cached_tokens`, `cache_creation_tokens` as spend passes them, `tokens_callback.py:131-139`). No exact-match test and no parallel pricing branch: `get_model_cost` may return the router's cost or the default model's cost (`llm_service.py:591-599`) and that price is used, so Langfuse equals what spend books for the same call. When the default-model fallback is hit (name has no exact `base_name`/`deployment_name` match and the returned cost is the default model's; detected read-only, plan to pick the check), log a warning naming the served model. If `get_model_cost` returns nothing (no cost config at all) or there are no tokens: usage only, no cost keys, a warning naming the model.
- **No LiteLLM evidence but `uses_litellm(CHAT)` is true, or LiteLLM evidence with no cost** (no cost header, no `litellm_cost`, e.g. track-usage off): do not price locally (AD-4/AD-22/AD-28, `tokens_callback.py:107-117`). Send usage only, no cost keys, and log a warning naming the model.
- **Missing data** (price missing, no tokens): send what is known and log a warning that names the model. Never send a zero for a figure that is unknown. (A cache hit is not unknown: its total is 0.)

### `cost_details` keys and the total

Keys use Langfuse's usage-key names: `input` (uncached input), `output`, `input_cache_read`, `input_cache_creation`, plus `output_reasoning` and `tool_usage` when LiteLLM reports them, and `total`.

**Rule: `total` is the authoritative total, sent explicitly; components are forwarded as returned.** `total` equals LiteLLM's `x-litellm-response-cost` / `litellm_cost` / `calculate_token_cost` total exactly (same float, not re-summed). Every real cost-line component LiteLLM returned is forwarded under its own key (input, output, cache-read, cache-creation, reasoning, tool-usage), unchanged, with two exceptions, because Langfuse cost keys are disjoint while LiteLLM's headers overlap: `-input` is the whole prompt cost (cache read and write included, `_calculate_input_cost`), so `input` is `max(0, -input - -cache-read - -cache-creation)`; and `-output` includes reasoning (`-reasoning` is a subset of it), so when both are present `output` is `max(0, -output - -reasoning)`. `-original`, `-discount-amount`, `-margin-amount` and `-margin-percent` are adjustments, not cost lines, and are not forwarded. No remainder is derived and no component is adjusted so that the parts sum to the total; they may not sum to it (discount or margin). A missing component header is omitted, never zeroed; a missing total means no cost keys. The one exception is a LiteLLM cache hit (whole-response or per-generation): `total` is `0` and there are no component keys. On direct paths `output` is `output_tokens * cost.output` and cache read/write come from `calculate_token_cost`; `input` is the remaining part of that function's own total, so batch rates and the function's heuristics stay inside the total and nothing is priced a second time.

Verified vs unverified: the SDK passes the `cost_details` dict through unchanged (`update` attribute path, above). How the Langfuse server displays an explicit `total` next to components that do not sum to it is server-side and not in the SDK, so it is unverified; checked in the manual verification step.

### `usage_details` normalisation

Built from a copy of the message's `usage_metadata`, never written back to it:
- Anthropic / Vertex (direct): fold `ephemeral_5m_input_tokens` + `ephemeral_1h_input_tokens` into `input_cache_creation` when `cache_creation` is 0. When `cache_creation` is non-zero, do not double count. `input` is the uncached input.
- Bedrock (direct): `input_tokens` already excludes cache, so `input` is passed as is; no second subtraction.
- LiteLLM path: when the response reports cache-write tokens (top-level `cache_creation_input_tokens` in `llm_output["token_usage"]` on a non-streaming call; on a stream `llm_output` is None, so the count comes from the final chunk's usage: `LiteLLMChatOpenAI._convert_chunk_to_generation_chunk` stashes `cache_creation_input_tokens`, else `prompt_tokens_details.cache_write_tokens`, in `generation_info["litellm_cache_write_tokens"]` next to `litellm_cost`, and the callback uses it when `llm_output` has none; both assumed, to be confirmed on the live proxy), `input_cache_creation` equals that count and `input` is the existing uncached input reduced by it (never below 0). `input_cache_read` is kept as `langchain_openai` reports it. When the count is not available, nothing is written and usage stays as today.

### Rejected alternatives

- Wrapping the stored generation so Langfuse's `update` is merged with ours: works, but needs a proxy object over a Langfuse type; `generation_info["usage_metadata"]` plus a pre-end public `update` achieves the same with less drift surface.
- Setting `usage_details` with an earlier `update`: overwritten at `CallbackHandler.py:1345-1348`.
- `update_current_generation` from the provider/callback: documented for non-LangChain calls only (`base.py:183`); the generation is not guaranteed to be the current OTEL span and is ended inside `on_llm_end`.
- Fixing in `TokensCalculationCallback` or adding `cache_creation` to `usage_metadata`: changes CodeMie spend (magnitude-sensitive `calculate_token_cost`) - explicit non-goal.
- Reusing the cost spend computed for the same run: spend runs after ours (order above) and stores only request-level aggregates; making it run first or publish per-run data edits spend code.
- Relying on Langfuse's model-price table: server-side, outside the repo, and misses ephemeral keys; also cannot use LiteLLM's authoritative figures.
- Patching or subclassing the handler in `codemie_enterprise`: separate package release; enterprise 2.3.47 is unchanged here.
- Mutating `message.usage_metadata` (or a mutate-then-restore pair of callbacks): shared with CodeMie spend; the restore cannot be ordered after Langfuse's non-inline handler.
- Local re-pricing on the LiteLLM path: forbidden by AD-4.
- Splitting every LiteLLM total proportionally: wrong when a real breakdown exists (non-streaming headers); kept only for streaming, where only the total is returned.
- Streaming split prices from `litellm.model_cost`: a second price table beside the proxy catalog CodeMie prices with; replaced by `llm_service.get_model_cost`.
- Sending no `cost_details` on a LiteLLM cache hit: Langfuse would then price the cached tokens itself; replaced by explicit `total` 0.
- Forwarding only the five standard components: drops reasoning/tool-usage; replaced by forwarding the real components plus an explicit total.
- Deriving an `other` remainder so components sum to the total: rejected by the user; the components are forwarded as LiteLLM returned them.
- A parallel direct-path branch with exact model matching: would make Langfuse differ from spend on the default-model fallback.
- Reading the routed model from spend's `_pending`: private to the spend callback and not yet consumed; ours stashes its own copy via `read_routing_ctx`.

## Decisions

- Cost callback placed before the Langfuse handler with `run_inline = True` over an after-handler or patched handler - where cost is handed over. — user
- New in-repo module under `enterprise/langfuse/` over editing `agents/utils.py` or `codemie_enterprise`: where the callback lives.
- Helper that inserts the callback is used from both `agents/utils.py` and `workflows/workflow.py` over duplicating logic, with a coverage test over moving the insertion into the shared provider funnel: how two builders stay in sync without touching other handler consumers.
- Non-streaming LiteLLM headers sent to `cost_details` as-is over recomputing - what cost source non-streaming uses. — user
- Streaming: LiteLLM total, then proportional split with prices from `llm_service.get_model_cost`, else total plus tokens with a warning over always splitting; the split is kept because streaming returns only the total. — user
- Streaming split prices from `llm_service.get_model_cost` (proxy catalog) over `litellm.model_cost`: the catalog CodeMie already prices with. — user
- Streaming usage-chunk breakdown branch dropped over keeping it: the deployed LiteLLM version sends none. — user
- Direct paths reuse the spend cost resolution (`get_model_cost` + `calculate_token_cost`, including the default-model fallback) over a new calculation or an exact-match rule. — user
- Direct-path model name resolved as spend does (routed model, else response model, else the configured model: `started_model`, then `llm_model`) over the response model alone: keeps parity without a model in the response and for routers. — user
- Routed model obtained by the callback's own `read_routing_ctx` stash and `routing_info` over reading spend's private state: spend's copy is not reachable or consumed yet.
- Default-model fallback on a direct path logs a warning naming the model over silence or treating it as missing. — user
- Scope covers LiteLLM and direct providers, including enterprise installed with LiteLLM off. — user
- Missing data: send what is known and log a warning naming the model, never a zero. — user
- LiteLLM cache hit (whole-response or per-generation) sends `cost_details` with `total` 0 and no components over sending nothing: Langfuse would price the tokens itself. — user
- CodeMie spend calculation untouched. — user
- Bedrock magnitude heuristic left as is over fixing it here: Langfuse mirrors spend. — user
- Anthropic ephemeral cache writes fixed in spend itself (reversing the earlier "mirror spend as is" choice after review): Langfuse still mirrors spend. — user
- Cost computed by calling the shared functions again over reading spend's result for the same run: spend finishes after our callback and publishes only request aggregates.
- Path chosen by evidence in the response over `LLM_PROXY_ENABLED`: a mixed deployment can use LiteLLM for some calls only.
- Pricing-source branch kept duplicated in the new callback with a parity test over sharing one function with the spend callback: sharing edits spend code (non-goal).
- On the LiteLLM path with no cost found (including track-usage off for non-streaming), send usage only over local pricing (AD-4).
- `total` is always sent explicitly and equals the authoritative total over letting Langfuse sum the components.
- Reasoning subtracted from LiteLLM's `output` header (floor 0), so Langfuse does not count reasoning twice, over forwarding `output` as returned; requested in MR review. — user
- Cache read and write subtracted from LiteLLM's `input` header (floor 0), so the cache cost is not counted twice, over forwarding `input` as returned; requested in MR review.
- A failed call is not priced in Langfuse (it shows `total` 0, written by Langfuse's own error handler, which runs after ours), over pricing it in `on_llm_error`, because that cost is overwritten; requested in MR review.
- Streaming split prices a cache write with no `cache_creation_input_token_cost` at the input price, as `calculate_token_cost` does, over sending total only; requested in MR review. — user
- Real cost-line components (incl. reasoning, tool-usage) forwarded under their own keys as LiteLLM returned them, discount/margin not forwarded, no `other` remainder derived, over the earlier five-keys-only rule or a remainder so parts sum to the total. — user
- `cost_details` is set by a pre-end public `update` on the generation looked up in `handler._runs` over wrapping the generation: Langfuse never passes `cost_details` and ignores `None`.
- `usage_details` is handed over through `generation_info["usage_metadata"]` (callback owns the input side, Langfuse the output side) over mutating `message.usage_metadata` or an earlier `update`: Langfuse overwrites `usage_details` at `on_llm_end`.
- Drift warnings logged once per reason and model per process over per call, so each workflow node's model gets its own warning (MR review asked for warnings to name the started model). — user
- Workflow nodes priced by the model captured at `on_chat_model_start` (`started_model`) over a single `llm_model`: the workflow graph config is shared by all nodes. — user
- Without enterprise Langfuse the callback is not registered (no-op).
- Verification on real cached calls is a manual post-implementation step, not a gate. — user
- Timing of per-call `get_model_cost` on the event loop is decided in the plan over deciding it in the spec. — user

## Acceptance criteria

1. AC1: With the real `langfuse` 4.15.2 `CallbackHandler`, driven through the async/streaming callback path and through the sync manager, a generation for a LiteLLM non-streaming response with cache read and write and component headers ends with `cost_details` whose `input`, `output`, `input_cache_read`, `input_cache_creation` equal the matching `x-litellm-response-cost-*` values (`input` minus the cache read and write headers, `output` minus `-reasoning` when that header is present, see AC2) and `total` equals `x-litellm-response-cost`. A missing component header is absent from `cost_details`.
2. AC2: With `-reasoning`, `-tool-usage`, `-discount-amount`, `-margin-amount` present, `cost_details["total"]` equals `x-litellm-response-cost` exactly, `output` equals `max(0, -output - -reasoning)`, and every other forwarded component equals its header; no other key is present (no `other`, and `-original`, discount, margin entries are not keys), even when the components do not sum to the total. On the direct path with batch rates configured, `total` equals `calculate_token_cost`'s total.
3. AC3: Streaming LiteLLM with only `litellm_cost`: `total` equals it, and components come from the proportional split using `llm_service.get_model_cost` prices (weight = tokens x price per bucket with tokens > 0; a write with no `cache_creation_input_token_cost` is weighted at the input price; no `litellm.model_cost`); with a missing price for a bucket that has tokens, or no cost config, only `total` is sent, with no cache zeros, usage keeps the cache token counts, and a warning naming the model is logged.
4. AC4: ChatAnthropic/Vertex output (50 uncached, 9000 read, 1000 write, 20 out) produces Langfuse usage `input=50`, `input_cache_read=9000`, `input_cache_creation=1000`, `output=20`, and `cost_details` whose `total` is what `calculate_token_cost` returns.
5. AC5: ChatBedrockConverse output with the same numbers produces `input=50` (not 0), and the same cache keys.
6. AC6: Direct path: the priced model is `routed_model or response_model or started_model or llm_model`, matching spend's `routed_model or response_model or llm_model` (`started_model` is the node's configured model in workflows and the configured model elsewhere). With no model in the response, the started (configured) model is priced; with a router that resolved another model (`routing_info(...).routed_model`), that model is priced. A served model with no exact cost-config match that resolves to the default model's price gets `cost_details` from that price (same as spend) and one warning naming the model; when `get_model_cost` returns nothing (no cost config at all), usage is sent, no cost keys are invented, and a warning names the model.
7. AC7: `message.usage_metadata` objects and `TokensCalculationCallback` results are identical with and without the new callback.
8. AC8: Callback is `run_inline`; in both `agents/utils.py` and `workflows/workflow.py` it sits immediately before the Langfuse handler; with no Langfuse handler present, the list is unchanged; a builder that adds the Langfuse handler without the helper fails a test.
9. AC9: If the handler's internals are missing or changed (`_runs` absent, entry missing, `update` absent or raising), the call completes, one warning per reason and model is logged for the process, usage correction still applies, and no exception propagates.
10. AC10: Non-LLM spans and calls without cache tokens get exactly the usage Langfuse computes today (the callback writes no `usage_metadata` key) and correct cost.
11. AC11: A LiteLLM-path response with no cost header and no `litellm_cost` (including non-streaming with `LLM_PROXY_TRACK_USAGE` off, so no headers) produces usage only, no cost keys, and a warning naming the model.
12. AC12: LiteLLM `usage_details`: when cache-write token counts are available, `input_cache_creation` equals the write tokens and `input` is reduced by that amount (floor 0); when not available, usage is left as today.
13. AC13: Parity with spend: for the same generations the callback and `TokensCalculationCallback` choose the same cost source and the same billed model (including a response with no model and a router-resolved model), and on direct paths the Langfuse `total` equals spend's `money_spent` (including the default-model fallback). A LiteLLM whole-response cache hit (`is_llm_cache_hit` / `is_litellm_proxy_cache_hit`) gets `cost_details` with `total` equal to 0 and no component keys, as spend books nothing for it (sending nothing would let Langfuse price the tokens itself).

## Test strategy

- Real-handler tests: instantiate `langfuse.langchain.CallbackHandler` with an in-memory OTEL exporter or stubbed client, run `ainvoke`/`astream` (and a sync `invoke`) on a fake chat model that emits the recorded `LLMResult` shapes above, with both callbacks in the registered order, and read attributes from the ended generation (AC1-AC5, AC10, AC12). This test is also the drift detector for the Langfuse internals.
- Unit tests for key mapping and total equality (headers with reasoning/tool-usage/discount/margin, non-summing components, direct path with batch rates; AC2), the proportional split with `get_model_cost` prices (a missing read price and no cost config give total only, a missing write price falls back to the input price; AC3), the cache-hit `total` 0 case (AC13), the usage normalisation, model-name resolution (routed, response, configured; AC6), default-model fallback detection and the warning content, with `caplog`.
- Ordering tests next to `tests/codemie/agents/test_agents_utils.py:655-706`, a workflow-config test, the builder-coverage test (AC8), and a test with the real LangChain manager that the order is ours, spend, Langfuse.
- Spend-isolation test (AC7), parity test (AC13; same generations through both callbacks incl. fallback model, no-model and router-resolved cases, and cache-hit cases) and the degradation test (AC9, with a stubbed handler lacking `_runs`).
- The user runs the suites; the spec does not run them.

## Manual verification (post-implementation, not a gate)

On a deployment where caching really triggers (not the local DIAL-routed LiteLLM): send repeated calls with cache read and write on (a) LiteLLM non-streaming, (b) LiteLLM streaming, (c) direct Anthropic or Vertex, (d) direct Bedrock. In Langfuse, check the usage keys, that the cost breakdown shows cache read and cache write, that the displayed total equals LiteLLM's total (also with reasoning/tool-usage/discount/margin) and is not doubled, and how Langfuse displays components that do not sum to the total. Record (1) which `x-litellm-response-cost-*` headers exist on real LiteLLM 1.99.4 non-streaming responses, (2) whether `llm_output["token_usage"]` carries `cache_creation_input_tokens`.

## Open risks

- The `x-litellm-response-cost-*` component headers are verified in the installed litellm 1.99.2 source only, not on a real response, and are present only with `LLM_PROXY_TRACK_USAGE` on. If absent, non-streaming LiteLLM falls back to total-only (no cache breakdown), which would not meet the ticket for that path. A cleaner fix is to normalise LiteLLM cost capture once in `LiteLLMChatOpenAI` for both modes and let spend and Langfuse read it; that touches existing code and is not applied here.
- Streaming proportional split is unverified on the live LiteLLM proxy. It uses proxy-catalog prices (`llm_service.get_model_cost`), which may differ from the prices LiteLLM actually billed, so component shares are approximate while `total` is exact; it is a second pricing function on a path where AD-4 forbids local re-pricing (kept by the user's decision).
- Consistency with CodeMie spend: on direct Anthropic, spend now prices `ephemeral_*` cache writes as writes, so Langfuse shows an `input_cache_creation` cost line equal to spend's. Writes on a model with no `cache_creation_input_token_cost` are priced at the input rate (previously $0 on paths that report `cache_creation`).
- Bedrock and `calculate_token_cost` (consistency with CodeMie spend, out of scope): it detects the input convention by magnitude (`core/utils.py:451`). For Bedrock, where `input_tokens` already excludes cache, an uncached input at least as large as cache read plus write (for example 20000 uncached with 9000 read) is treated as a superset. The new Langfuse cost on direct Bedrock equals the CodeMie spend figure; Langfuse mirrors spend by design.
- Default-model fallback is used knowingly, so a wrong model name shows a confident price (with a warning).
- Forwarded components may not sum to `total` (discount, margin). The reasoning subtraction assumes every LiteLLM provider includes reasoning in `x-litellm-response-cost-output`, as the LiteLLM docs state; checked in post-implementation verification. How the Langfuse server displays that is unverified and is checked in post-implementation verification.
- Model-name parity relies on `router.routing_info(...)` and `read_routing_ctx` being side-effect free when called from a second callback; to be confirmed in the plan.
- The pricing-source branch exists in two places (spend and Langfuse callback); a later AD change must update both (parity test catches drift).
- Langfuse internals drift (`_runs`, `update` signature, `generation_info["usage_metadata"]` precedence in `_parse_usage`) after a `langfuse` upgrade; mitigated by the single `_runs` access, warning-only degradation and the real-handler test.
- Registration relies on the helper being called by each builder; a future builder is covered only by the coverage test. Moving insertion into the provider funnel (`dependencies.py:213`) was not done because other `get_callback_handler()` consumers are unconfirmed.
- Decide in the plan: per-call `get_model_cost` (`get_all_llm_model_info` scan) runs on the event loop in a second callback, as spend does; time it with the production model list and choose (keep, or move off-loop/cache) there.
- Phoenix parity has no owner; a follow-up would add a second writer to Phoenix spans.
- `generation_info["usage_metadata"]` is a new key on a shared in-memory `LLMResult`; no current reader exists, a future one would see the Langfuse-shaped dict.
- The LiteLLM cache-write source is assumed: `llm_output["token_usage"].cache_creation_input_tokens` non-streaming, the final stream chunk's usage (`cache_creation_input_tokens` or `prompt_tokens_details.cache_write_tokens`) streaming. If absent, the LiteLLM usage correction does nothing and the streaming split has no write bucket.
