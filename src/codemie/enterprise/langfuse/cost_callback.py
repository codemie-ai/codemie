# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


"""Langfuse cost and usage enrichment for LLM generations (EPMCDME-10541).

Three writers touch a Langfuse generation produced by the LangChain handler:

1. the provider's ``update_current_generation`` (non-LangChain calls),
2. ``LangfuseLiteLLMErrorOutputCallback`` (error output on LiteLLM failures),
3. this module's ``LangfuseCostCallback`` (``cost_details`` and corrected ``usage_details``).

The callback runs before the Langfuse handler's ``on_llm_end``: cost goes in through a public
``update(cost_details=...)`` on the stored generation, usage through
``generation_info["usage_metadata"]``, which Langfuse's ``_parse_usage`` prefers. CodeMie spend
(``TokensCalculationCallback``) is only called read-only and ``message.usage_metadata`` is never mutated.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler

from codemie.configs import logger
from codemie.core.llm_cache import is_litellm_proxy_cache_hit, is_llm_cache_hit
from codemie.core.token_cost import cache_write_tokens, uncached_input_tokens
from codemie.core.utils import calculate_token_cost
from codemie.service.llm_service.llm_service import llm_service
from codemie.service.spend.routing import LLMCallClass, uses_litellm

if TYPE_CHECKING:
    from langchain_core.messages import BaseMessage
    from langchain_core.outputs import LLMResult

    from codemie.configs.llm_config import CostConfig
    from codemie.core.router import Router, RoutingDecision

# LiteLLM component header -> Langfuse cost key. Adjustments (original, discount, margin) are never keys.
_HEADER_COMPONENTS = {
    "x-litellm-response-cost-input": "input",
    "x-litellm-response-cost-output": "output",
    "x-litellm-response-cost-cache-read": "input_cache_read",
    "x-litellm-response-cost-cache-creation": "input_cache_creation",
    "x-litellm-response-cost-reasoning": "output_reasoning",
    "x-litellm-response-cost-tool-usage": "tool_usage",
}

_warned: set[tuple[str, str | None]] = set()


def _warn_once(reason: str, model: str | None, message: str) -> None:
    """Log a warning once per (reason, model) per process, so drift never floods the log."""
    key = (reason, model)
    if key in _warned:
        return
    _warned.add(key)
    logger.warning(f"Langfuse cost callback: {message} (model={model})")


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _output_side(usage: Mapping[str, Any]) -> dict[str, Any]:
    """Output keys Langfuse still owns: kept in the original names, Langfuse renames them."""
    result: dict[str, Any] = {
        "output_tokens": _int(usage.get("output_tokens")),
        "total_tokens": _int(usage.get("total_tokens")),
    }
    output_details = usage.get("output_token_details")
    if isinstance(output_details, Mapping) and output_details:
        result["output_token_details"] = dict(output_details)
    return result


def build_direct_usage(usage_metadata: Mapping[str, Any] | None) -> dict[str, int] | None:
    """Langfuse-shaped usage for a direct-provider call that used cache tokens, else None.

    Ephemeral (Anthropic) writes fold into ``input_cache_creation`` and ``input`` is the uncached
    part, through the same helpers spend and ``calculate_token_cost`` use, so usage and cost agree.
    """
    if not usage_metadata:
        return None
    details = usage_metadata.get("input_token_details") or {}
    read = _int(details.get("cache_read"))
    creation = cache_write_tokens(details)
    if read == 0 and creation == 0:
        return None
    input_tokens = _int(usage_metadata.get("input_tokens"))
    result: dict[str, Any] = {"input": uncached_input_tokens(input_tokens, read, creation)}
    if read > 0:
        result["input_cache_read"] = read
    if creation > 0:
        result["input_cache_creation"] = creation
    result.update(_output_side(usage_metadata))
    return result


def build_litellm_usage(usage_metadata: Mapping[str, Any] | None, write_tokens: int | None) -> dict[str, int] | None:
    """Langfuse-shaped usage for a LiteLLM call that reported cache-write tokens, else None."""
    write = _int(write_tokens)
    if write <= 0 or not usage_metadata:
        return None
    details = usage_metadata.get("input_token_details") or {}
    read = _int(details.get("cache_read"))
    input_tokens = _int(usage_metadata.get("input_tokens"))
    result: dict[str, Any] = {"input": max(0, (input_tokens - read) - write)}
    if read > 0:
        result["input_cache_read"] = read
    result["input_cache_creation"] = write
    result.update(_output_side(usage_metadata))
    return result


def litellm_header_cost_details(headers: Mapping[str, object]) -> dict[str, float] | None:
    """cost_details from LiteLLM response headers: the billed total plus the real cost lines.

    LiteLLM's headers overlap, while Langfuse cost keys are disjoint: the input header is the whole prompt
    cost (cache read and write included) and the output header includes reasoning. So ``input`` carries the
    uncached input cost and ``output`` the output cost without reasoning."""
    from codemie.agents.callbacks.tokens_callback import TokensCalculationCallback

    total = TokensCalculationCallback._extract_proxy_cost({"headers": headers})
    if total is None:
        return None
    result: dict[str, float] = {"total": total}
    for header, key in _HEADER_COMPONENTS.items():
        raw = headers.get(header)
        if raw is None or raw == "":
            continue
        try:
            result[key] = float(raw)
        except (TypeError, ValueError):
            continue
    _subtract_overlap(result, "input", ("input_cache_read", "input_cache_creation"))
    _subtract_overlap(result, "output", ("output_reasoning",))
    return result


def _subtract_overlap(costs: dict[str, float], whole: str, parts: tuple[str, ...]) -> None:
    """Make ``whole`` exclusive of ``parts`` it already contains, never below zero."""
    if whole in costs:
        costs[whole] = max(0.0, costs[whole] - sum(costs.get(part, 0.0) for part in parts))


def litellm_stream_cost_details(  # noqa: PLR0913  # one count per cost bucket, as in calculate_token_cost
    total: float,
    cost_config: CostConfig | None,
    model: str | None,
    uncached: int,
    read: int,
    write: int,
    output: int,
) -> dict[str, float]:
    """Split a streaming LiteLLM total across buckets by tokens x catalog price; total is exact.

    A cache write with no ``cache_creation_input_token_cost`` is weighted at the input price, as
    ``calculate_token_cost`` prices it."""
    if cost_config is None:
        _warn_once(
            "stream_split_no_cost_config", model, "streaming cost split skipped, no cost config; sending total only"
        )
        return {"total": total}
    write_price = cost_config.cache_creation_input_token_cost
    if write_price is None:
        write_price = cost_config.input
    buckets = [
        ("input", uncached, cost_config.input),
        ("input_cache_read", read, cost_config.cache_read_input_token_cost),
        ("input_cache_creation", write, write_price),
        ("output", output, cost_config.output),
    ]
    active = [(key, tokens, price) for key, tokens, price in buckets if tokens > 0]
    if any(price is None for _, _, price in active):
        _warn_once("stream_split_price", model, "streaming cost split skipped, missing price; sending total only")
        return {"total": total}
    weights = {key: tokens * price for key, tokens, price in active}
    weight_sum = sum(weights.values())
    if weight_sum == 0:
        return {"total": total}
    result = {key: total * weight / weight_sum for key, weight in weights.items()}
    result["total"] = total
    return result


def direct_cost_details(  # noqa: PLR0913  # passes calculate_token_cost's own arguments through
    cost_config: CostConfig,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached: int,
    creation: int,
) -> dict[str, float]:
    """cost_details from the same resolution spend uses; total is calculate_token_cost's own total."""
    total, read_cost, write_cost = calculate_token_cost(
        model, cost_config, input_tokens, output_tokens, cached, creation
    )
    output_cost = output_tokens * cost_config.output
    result: dict[str, float] = {"total": total, "output": output_cost}
    if read_cost > 0:
        result["input_cache_read"] = read_cost
    if write_cost > 0:
        result["input_cache_creation"] = write_cost
    # ``calculate_token_cost`` returns no input figure, so ``input`` is the part of its total not
    # explained by output and the two cache costs.
    result["input"] = max(0.0, total - output_cost - read_cost - write_cost)
    return result


def cache_hit_cost_details() -> dict[str, float]:
    """A cache hit costs nothing: explicit zero total, no components."""
    return {"total": 0.0}


def _attach_cost(handler: Any, run_id: UUID, cost_details: dict[str, float], model: str | None = None) -> None:
    """Hand cost_details to the Langfuse generation stored for run_id; degrade to a warning, never raise.

    ``_runs`` is the only private Langfuse attribute touched, and only here.
    """
    runs = getattr(handler, "_runs", None)
    if runs is None:
        _warn_once("no_runs", model, "Langfuse handler has no _runs; cost_details not attached")
        return
    try:
        generation = runs.get(run_id)
    except Exception:
        generation = None
    if generation is None:
        _warn_once("no_generation", model, "no Langfuse generation stored for run; cost_details not attached")
        return
    update = getattr(generation, "update", None)
    if update is None:
        _warn_once("no_update", model, "Langfuse generation has no update(); cost_details not attached")
        return
    try:
        update(cost_details=cost_details)
    except Exception as exc:
        _warn_once("update_failed", model, f"Langfuse generation update failed: {exc}")


def _has_litellm_headers(generation_info: Mapping[str, Any] | None) -> bool:
    headers = (generation_info or {}).get("headers")
    return isinstance(headers, Mapping) and any(str(key).lower().startswith("x-litellm") for key in headers)


@dataclass
class _Aggregate:
    """Tokens, cost sources and model hints gathered over the generations of one LLM response."""

    input_tokens: int = 0
    output_tokens: int = 0
    read: int = 0
    creation: int = 0
    stream_write: int | None = None
    stream_cost: float | None = None
    header_details: dict[str, float] | None = None
    litellm_evidence: bool = False
    response_model: str | None = None

    @property
    def is_litellm(self) -> bool:
        return self.stream_cost is not None or self.header_details is not None or self.litellm_evidence

    def add(self, gen: Any) -> None:
        from codemie.agents.callbacks.tokens_callback import TokensCalculationCallback

        in_t, out_t, cache_read, cache_creation = TokensCalculationCallback._usage_from_message(gen)
        self.input_tokens += in_t
        self.output_tokens += out_t
        self.read += cache_read
        self.creation += cache_creation
        info = gen.generation_info or {}
        if info.get("litellm_cost") is not None or _has_litellm_headers(info):
            self.litellm_evidence = True
        if self.stream_write is None and info.get("litellm_cache_write_tokens") is not None:
            self.stream_write = int(info["litellm_cache_write_tokens"])
        if self.stream_cost is None and info.get("litellm_cost") is not None:
            self.stream_cost = TokensCalculationCallback._extract_proxy_cost({"litellm_cost": info["litellm_cost"]})
        if self.header_details is None and isinstance(info.get("headers"), Mapping):
            self.header_details = litellm_header_cost_details(info["headers"])
        self.response_model = (
            self.response_model
            or info.get("model")
            or TokensCalculationCallback._served_model_from_response_metadata(gen)
        )


def _llm_cache_write(response: LLMResult, stream_write: int | None) -> Any:
    """Cache-write count: llm_output's, else (llm_output is None on a stream) the final chunk's stashed count."""
    llm_output = response.llm_output if isinstance(response.llm_output, Mapping) else {}
    token_usage = llm_output.get("token_usage")
    llm_write = token_usage.get("cache_creation_input_tokens") if isinstance(token_usage, Mapping) else None
    return stream_write if llm_write is None else llm_write


class LangfuseCostCallback(BaseCallbackHandler):
    """Puts cost_details and corrected usage_details on the Langfuse generation of each LLM call.

    Registered immediately before the Langfuse CallbackHandler, so its ``on_llm_end`` runs first.
    ``run_inline`` makes the async manager await it before the non-inline Langfuse handler.
    """

    run_inline = True

    def __init__(self, langfuse_handler: Any, llm_model: str | None) -> None:
        super().__init__()
        self.langfuse_handler = langfuse_handler
        self.llm_model = llm_model
        self._pending: dict[UUID, tuple[Router, RoutingDecision | None]] = {}
        self._started_models: dict[UUID, str] = {}
        self._fallback_router: Router | None = None

    def _resolve_fallback_router(self) -> Router | None:
        if self._fallback_router is None and self.llm_model:
            from codemie.service.llm_service.router_factory import create_router

            self._fallback_router = create_router(self.llm_model)
        return self._fallback_router

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],  # noqa: ARG002  # LangChain callback signature
        messages: list[list[BaseMessage]],  # noqa: ARG002  # LangChain callback signature
        *,
        run_id: UUID,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        from codemie.core.router_chat_model import read_routing_ctx

        stashed = read_routing_ctx(metadata)
        if stashed is not None:
            self._pending[run_id] = stashed
        params = kwargs.get("invocation_params")
        if isinstance(params, Mapping):
            started = params.get("model") or params.get("model_name")
            if isinstance(started, str) and started:
                self._started_models[run_id] = started

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:  # noqa: ARG002  # LangChain callback signature
        # Only drops per-run state. A failed generation is not priced here: Langfuse's own handler runs
        # after this one and writes cost_details={"total": 0} on error, so any cost set now would be lost.
        self._pending.pop(run_id, None)
        self._started_models.pop(run_id, None)

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:  # noqa: ARG002  # LangChain callback signature
        model = self._started_models.get(run_id) or self.llm_model
        try:
            self._process(response, run_id)
        except Exception as exc:
            logger.warning(f"Langfuse cost callback failed (model={model}): {exc}")

    # --- internals -------------------------------------------------------------------------

    def _routed_model(self, response: LLMResult, router: Router | None, decision: RoutingDecision | None) -> str | None:
        from codemie.core.router_chat_model import _iter_header_maps

        if router is None:
            router = self._resolve_fallback_router()
        if router is None:
            return None
        return router.routing_info(decision, _iter_header_maps(response)).routed_model

    def _process(self, response: LLMResult, run_id: UUID) -> None:
        router, decision = self._pending.pop(run_id, (None, None))
        started_model = self._started_models.pop(run_id, None)
        # Workflows build this callback with llm_model=None; the started model names the call instead.
        model = started_model or self.llm_model

        processed, cache_hit = self._split_cache_hits(response)
        if cache_hit:
            _attach_cost(self.langfuse_handler, run_id, cache_hit_cost_details(), model)
            return
        if not processed:
            return

        agg = _Aggregate()
        for gen in processed:
            agg.add(gen)

        billed_model = self._billed_model(response, router, decision, agg.response_model, started_model)
        llm_write = _llm_cache_write(response, agg.stream_write)
        is_litellm = agg.is_litellm or uses_litellm(LLMCallClass.CHAT)

        if is_litellm:
            cost_details = self._litellm_cost(agg, llm_write, billed_model)
        else:
            cost_details = self._direct_cost(billed_model, agg.input_tokens, agg.output_tokens, agg.read, agg.creation)

        if len(processed) == 1:
            self._write_usage(processed[0], is_litellm, llm_write, billed_model)
        if cost_details is not None:
            _attach_cost(self.langfuse_handler, run_id, cost_details, billed_model)

    @staticmethod
    def _split_cache_hits(response: LLMResult) -> tuple[list[Any], bool]:
        """Return the generations to price and whether the whole response was a cache hit."""
        if is_llm_cache_hit(response):
            return [], True
        all_gens = [gen for group in response.generations for gen in group]
        processed = [
            gen for gen in all_gens if not (gen.generation_info and is_litellm_proxy_cache_hit(gen.generation_info))
        ]
        return processed, bool(all_gens and not processed)

    def _billed_model(
        self,
        response: LLMResult,
        router: Router | None,
        decision: RoutingDecision | None,
        response_model: str | None,
        started_model: str | None,
    ) -> str | None:
        try:
            routed = self._routed_model(response, router, decision)
        except Exception as exc:
            _warn_once("routing_info", response_model or started_model or self.llm_model, f"routing_info failed: {exc}")
            routed = None
        return routed or response_model or started_model or self.llm_model

    @staticmethod
    def _litellm_cost(agg: _Aggregate, llm_write: Any, billed_model: str | None) -> dict[str, float] | None:
        if agg.stream_cost is not None:
            write = agg.creation or int(llm_write or 0)
            return litellm_stream_cost_details(
                agg.stream_cost,
                llm_service.get_model_cost(billed_model),
                billed_model,
                uncached_input_tokens(agg.input_tokens, agg.read, write),
                agg.read,
                write,
                agg.output_tokens,
            )
        if agg.header_details is not None:
            return agg.header_details
        _warn_once("litellm_no_cost", billed_model, "LiteLLM response carries no cost; usage only")
        return None

    def _direct_cost(
        self, billed_model: str | None, input_tokens: int, output_tokens: int, read: int, creation: int
    ) -> dict[str, float] | None:
        if billed_model is None:
            _warn_once("no_model", None, "no model on the response and none configured; pricing the default model")
        cost = llm_service.get_model_cost(billed_model)
        if cost is None:
            _warn_once("no_cost_config", billed_model, "no cost config; usage only")
            return None
        if not (input_tokens or output_tokens or read or creation):
            _warn_once("no_tokens", billed_model, "no token usage on the response; usage only")
            return None
        if self._is_default_fallback(billed_model, cost):
            _warn_once("default_model_fallback", billed_model, "no cost config for model; priced as the default model")
        return direct_cost_details(cost, billed_model or "", input_tokens, output_tokens, read, creation)

    @staticmethod
    def _is_default_fallback(billed_model: str | None, cost: Any) -> bool:
        if not billed_model:
            return False
        models = llm_service.get_all_llm_model_info()
        if any(billed_model in (m.base_name, m.deployment_name) and m.cost for m in models):
            return False
        return any(m.base_name == llm_service.default_llm_model and m.cost is cost for m in models)

    @staticmethod
    def _write_usage(gen: Any, is_litellm: bool, llm_write: Any, model: str | None) -> None:
        usage_metadata = getattr(getattr(gen, "message", None), "usage_metadata", None)
        usage = build_litellm_usage(usage_metadata, llm_write) if is_litellm else build_direct_usage(usage_metadata)
        if usage is None:
            return
        try:
            gen.generation_info = {**(gen.generation_info or {}), "usage_metadata": usage}
        except Exception as exc:
            _warn_once("usage_write", model, f"could not write usage_metadata: {exc}")
