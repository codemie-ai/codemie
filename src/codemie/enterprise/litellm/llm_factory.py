# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Optional, TypeVar

from langchain_openai import AzureChatOpenAI, AzureOpenAIEmbeddings
from langchain_core.language_models import LanguageModelInput
from langchain_core.runnables import Runnable
from pydantic import BaseModel

from codemie.configs import logger
from codemie.service.spend.origin_context import current_origin
from codemie.service.spend.run_context import current_run_id
from codemie.service.spend.spend_logs_metadata import spend_logs_metadata_header

from codemie.core.constants import LITELLM_CUSTOMER_ID_HEADER
from codemie.rest_api.security.user import same_project_name
from .project_member_runtime_sync import ensure_project_member_runtime_ready_sync
from .runtime_budget_selection import RuntimeBudgetMode, select_runtime_budget_mode

if TYPE_CHECKING:
    from codemie.configs.llm_config import LLMModel
    from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory
    from codemie.rest_api.models.settings import LiteLLMContext, LiteLLMCredentials


@dataclass
class EmbeddingUsage:
    """Accumulated embedding cost captured from LiteLLM proxy response headers."""

    input_tokens: int
    cost: float


class EmbeddingClientWrapper:
    """
    Wraps the OpenAI SDK embeddings resource to intercept the raw HTTP response.

    Calls ``_real.with_raw_response.create(**kwargs)``, reads the
    ``x-litellm-response-cost`` header injected by the LiteLLM proxy, and
    accumulates tokens + cost across all calls until :meth:`consume_last_usage`
    drains the accumulator.  Thread-safe for use inside ThreadPoolExecutor.
    """

    __slots__ = ('_real', '_lock', '_tokens', '_cost', '_has_data')

    def __init__(self, real_client: Any) -> None:
        self._real = real_client
        self._lock = threading.Lock()
        self._tokens: int = 0
        self._cost: float = 0.0
        self._has_data: bool = False

    def create(self, **kwargs: Any) -> Any:
        raw = self._real.with_raw_response.create(**kwargs)
        parsed = raw.parse()
        cost_str = raw.headers.get("x-litellm-response-cost")
        if cost_str is not None:
            try:
                cost = float(cost_str)
            except (ValueError, TypeError):
                cost = None
        else:
            cost = None

        if cost is not None and parsed.usage is not None:
            with self._lock:
                self._tokens += parsed.usage.prompt_tokens
                self._cost += cost
                self._has_data = True

        return parsed

    def consume_last_usage(self) -> EmbeddingUsage | None:
        with self._lock:
            if not self._has_data:
                return None
            usage = EmbeddingUsage(input_tokens=self._tokens, cost=self._cost)
            self._tokens = 0
            self._cost = 0.0
            self._has_data = False
            return usage


class LiteLLMAzureOpenAIEmbeddings(AzureOpenAIEmbeddings):
    """
    AzureOpenAIEmbeddings subclass that captures the LiteLLM proxy cost header.

    Replaces ``self.client`` with an :class:`EmbeddingClientWrapper` after the
    parent ``__init__`` runs, so every ``embed_query`` / ``embed_documents``
    call routes through the wrapper and accumulates real cost data from the
    ``x-litellm-response-cost`` response header.

    Call :meth:`consume_last_usage` after an embedding run to drain the
    accumulated :class:`EmbeddingUsage`; returns ``None`` if no proxy cost was
    captured.
    """

    def __init__(self, codemie_run_id: Optional[str] = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        original_client = self.client
        object.__setattr__(self, 'client', EmbeddingClientWrapper(original_client))
        # The run id this instance stamps on its outbound calls, exposed so the in-memory LLMRun
        # built after the operation can carry the SAME id. Until a caller reads it the two ids
        # differ, and a per-run cost lookup for an embedding operation finds no row - see the
        # correlation note in the spend implementation state.
        object.__setattr__(self, 'codemie_run_id', codemie_run_id)

    def consume_last_usage(self) -> EmbeddingUsage | None:
        return self.client.consume_last_usage()


# Chat model kwarg that caps output tokens on the LiteLLM proxy request
_MAX_TOKENS_PARAM = "max_tokens"

_BM = TypeVar("_BM", bound=BaseModel)
_DictOrPydanticClass = dict[str, Any] | type[_BM]
_DictOrPydantic = dict | _BM


def _metadata_value(metadata: dict[str, Any], key: str) -> Any:
    if key in metadata:
        return metadata[key]
    raw = metadata.get("raw")
    if isinstance(raw, dict):
        return raw.get(key)
    return None


def _anonymized_key_fingerprint(secret_value: str | None) -> str | None:
    """Return a stable non-secret fingerprint for provider keys used in logs."""
    if not secret_value:
        return None
    return sha256(secret_value.encode("utf-8")).hexdigest()[:12]


class LiteLLMChatOpenAI(AzureChatOpenAI):
    """
    Extended AzureChatOpenAI that forces 'function_calling' for all structured output.

    Overrides with_structured_output to unconditionally use method='function_calling'
    for all model providers. The LiteLLM proxy does not reliably handle the
    json_schema response_format, causing JSONDecodeError on responses with extra data.

    Attributes:
        llm_model_details: Model configuration (not a Pydantic field)
    """

    def __init__(
        self,
        llm_model_details: "LLMModel",
        spend_attribution: Optional[dict[str, str | None]] = None,
        **kwargs: Any,
    ):
        """
        Initialize LiteLLMChatOpenAI.

        Args:
            llm_model_details: Model configuration details
            spend_attribution: Correlation and identity values for the spend row each call
                produces, everything except the per-call run id. Held here because one model object
                serves a whole agent loop and the run id differs per call within it.
            **kwargs: Keyword arguments passed to AzureChatOpenAI parent class
        """
        # Initialize parent AzureChatOpenAI class first
        super().__init__(**kwargs)

        # Store llm_model_details as a regular attribute (not a Pydantic field)
        # Use object.__setattr__ to bypass Pydantic's __setattr__
        object.__setattr__(self, 'llm_model_details', llm_model_details)
        object.__setattr__(self, 'spend_attribution', spend_attribution or {})

    def _get_request_payload(
        self,
        input_: LanguageModelInput,
        *,
        stop: Optional[list[str]] = None,
        **kwargs: Any,
    ) -> dict:
        """Add this individual call's spend metadata, naming the run id that is in flight.

        **This method rather than `default_headers`, because headers are fixed at construction.**
        One model object is reused for every iteration of an agent loop, so a run id set at
        construction would name one call for all of them and a per-call cost lookup would sum the
        wrong rows. This is the single place both the sync and async paths build their payload, and
        the SDK accepts `extra_headers` there - so one override covers every call the model makes.

        A retry the SDK performs internally re-sends under the **same** run id, which is correct:
        each attempt may have cost money and is summed, while the call is counted once.

        **The origin published on the invoking thread wins over the construction-time one, and the
        construction-time one stands where nothing was published.** The second case is the live one:
        a model handed to a pool thread that copies no context is invoked where nothing was
        published at all, and the construction-time value is what keeps its rows from landing NULL.
        The first is the guard for nesting - a model built under one origin and invoked inside a
        narrower block - which no path takes today (every tool builds its model inside its own
        block) and which this read makes right rather than silently wrong should one appear.
        """
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)

        attribution: dict[str, str | None] = getattr(self, 'spend_attribution', None) or {}
        if not attribution:
            return payload

        origin = current_origin()
        header = spend_logs_metadata_header(
            **{
                **attribution,
                "run_id": current_run_id(attribution.get("request_id")),
                "origin": (origin.value if origin else None) or attribution.get("origin"),
            }
        )
        if header:
            # Ours last: a per-request header must win over the construction-time copy, which
            # carries the same keys minus the run id.
            payload["extra_headers"] = {**payload.get("extra_headers", {}), **header}
        return payload

    def with_structured_output(
        self,
        schema: Optional[_DictOrPydanticClass] = None,
        *,
        include_raw: bool = False,
        strict: Optional[bool] = None,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, _DictOrPydantic]:
        """
        Override with_structured_output to force function_calling for LiteLLM compatibility.

        The LiteLLM proxy does not reliably handle json_schema response_format,
        causing JSONDecodeError on responses with extra data. Tool-calling-based
        structured output (function_calling) works correctly with the proxy.

        Args:
            schema: Pydantic model or dict defining the output structure
            include_raw: Whether to include raw response
            strict: Whether to use strict mode
            **kwargs: Additional arguments (note: 'tools' is not supported)

        Returns:
            Runnable that produces structured output

        Raises:
            ValueError: If 'tools' kwarg is passed (incompatible with function_calling)
        """
        if "tools" in kwargs:
            raise ValueError(
                "LiteLLMChatOpenAI.with_structured_output does not support the 'tools' parameter "
                "because it forces method='function_calling'. Remove the 'tools' argument."
            )
        logger.debug(f"Using function_calling method for model: {self.llm_model_details.base_name}")
        return super().with_structured_output(
            schema, method="function_calling", include_raw=include_raw, strict=strict, **kwargs
        )

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict,
        default_chunk_class: type,
        base_generation_info: dict | None,
    ):
        gen_chunk = super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)
        if gen_chunk is None:
            return None
        token_usage = chunk.get("usage") if isinstance(chunk, dict) else None
        # Main's usage_metadata cache_creation feeds spend and message counts; the generation_info
        # stash below feeds the Langfuse LiteLLM path, which reads only that and never usage_metadata.
        self._with_cache_creation(gen_chunk.message, token_usage)
        if not token_usage:
            return gen_chunk
        cost = token_usage.get("cost")
        cache_write = self._stream_cache_write_tokens(token_usage)
        if cost is None and cache_write is None:
            return gen_chunk
        from langchain_core.outputs import ChatGenerationChunk

        info = dict(gen_chunk.generation_info or {})
        if cost is not None:
            info["litellm_cost"] = cost
        if cache_write is not None:
            info["litellm_cache_write_tokens"] = cache_write
        return ChatGenerationChunk(message=gen_chunk.message, generation_info=info)

    @staticmethod
    def _stream_cache_write_tokens(token_usage: dict) -> int | None:
        """Cache-write token count of a final streaming usage chunk; langchain_openai drops it."""
        write = token_usage.get("cache_creation_input_tokens")
        if write is None:
            details = token_usage.get("prompt_tokens_details")
            write = details.get("cache_write_tokens") if isinstance(details, dict) else None
        return write if isinstance(write, int) and not isinstance(write, bool) else None

    def _create_chat_result(self, response: Any, generation_info: dict | None = None):
        result = super()._create_chat_result(response, generation_info)
        response_dict = response if isinstance(response, dict) else response.model_dump()
        for generation in result.generations:
            self._with_cache_creation(generation.message, response_dict.get("usage"))
        return result

    @staticmethod
    def _cache_write_tokens(token_usage: dict | None) -> int | None:
        """Cache-write token count LiteLLM reports, which langchain-openai drops before 1.3.5.

        Read from the key langchain-openai 1.3.5+ maps itself; drop this mapping after upgrading.
        """
        details = (token_usage or {}).get("prompt_tokens_details")
        write = details.get("cache_write_tokens") if isinstance(details, dict) else None
        return write if isinstance(write, int) and not isinstance(write, bool) else None

    @classmethod
    def _with_cache_creation(cls, message: Any, token_usage: dict | None) -> None:
        usage_metadata = getattr(message, "usage_metadata", None)
        write = cls._cache_write_tokens(token_usage)
        if not usage_metadata or write is None:
            return
        input_details = dict(usage_metadata.get("input_token_details") or {})
        if "cache_creation" in input_details:
            return
        input_details["cache_creation"] = write
        message.usage_metadata = {**usage_metadata, "input_token_details": input_details}


def create_litellm_chat_model(  # noqa: PLR0913 - effort joins a signature that was already over the limit
    llm_model_details: "LLMModel",
    litellm_context: Optional["LiteLLMContext"],
    username: Optional[str],
    user_id: Optional[str] = None,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    streaming: bool = True,
    request_id: Optional[str] = None,
    effort: str | None = None,
) -> AzureChatOpenAI:
    """
    Create LiteLLM chat model instance (enterprise business logic).

    This function creates an AzureChatOpenAI instance configured to connect
    to LiteLLM proxy. It handles:
    - Credentials from context (user-specific) or app key
    - Budget checking for non-credentialed users
    - Header generation (x-litellm-tags, etc.)
    - Model configuration

    Args:
        llm_model_details: LLM model configuration from core
        litellm_context: Optional LiteLLM context with credentials and project info
        username: Username for budget tracking
        temperature: Optional temperature override
        top_p: Optional top_p override
        streaming: Enable streaming responses

    Returns:
        AzureChatOpenAI instance configured for LiteLLM proxy

    Raises:
        Exception: If model creation fails
    """

    logger.debug(f"Creating LiteLLM chat model: {llm_model_details.base_name}")

    # Extract credentials from context
    creds: Optional["LiteLLMCredentials"] = litellm_context.credentials if litellm_context else None

    # Generate merged headers (business logic)
    merged_headers = _generate_litellm_headers(llm_model_details, litellm_context)

    # If the key is empty, set placeholder value
    # (empty string would cause LangChain to read from environment)
    if creds and not creds.api_key:
        creds.api_key = "empty_key"

    base_args = _build_chat_model_base_args(
        llm_model_details=llm_model_details,
        creds=creds,
        temperature=temperature,
        top_p=top_p,
        streaming=streaming,
        effort=effort,
    )

    resolved_category = _configure_direct_runtime_overrides(
        llm_model_details=llm_model_details,
        litellm_context=litellm_context,
        username=username,
        user_id=user_id,
        creds=creds,
        merged_headers=merged_headers,
        request_params=base_args,
    )

    # Enable streaming usage tracking
    if streaming:
        base_args['stream_usage'] = True

    # Attribution and correlation for the spend row this call will produce. Built AFTER budget
    # routing, because that is what decides the category, and carried on the model object so each
    # individual call can re-emit it with its own run id - see LiteLLMChatOpenAI.
    spend_attribution = _spend_attribution_values(
        request_id=request_id,
        user_id=user_id,
        category=resolved_category,
        litellm_context=litellm_context,
        username=username,
    )
    # The construction-time copy carries no run id: one model object serves every iteration of an
    # agent loop, so a run id fixed here would name one call for many.
    merged_headers.update(spend_logs_metadata_header(**spend_attribution))

    # Add custom headers
    if merged_headers:
        _format_headers_for_openai_api(merged_headers)
        base_args['default_headers'] = merged_headers

    # Filter parameters based on model features
    filtered_args = _filter_litellm_params(base_args, llm_model_details)
    _log_output_limit(llm_model_details, filtered_args)

    # Return LiteLLMChatOpenAI instance (forces function_calling for all structured output)
    return LiteLLMChatOpenAI(
        llm_model_details=llm_model_details,
        spend_attribution=spend_attribution,
        **filtered_args,
    )


def _resolve_max_output_tokens(llm_model_details: "LLMModel") -> Optional[int]:
    """Return the max_output_tokens to forward for a Claude model when it is a positive integer, otherwise None.

    Only Claude models are covered: the proxy applies a max_tokens default for them (4096 when the Bedrock
    profile is missing from LiteLLM's model map), while other providers get no limit unless one is sent.
    A Claude model behind an alias is recognised by `claude_family`, set from the proxy's underlying model.
    """
    from codemie.configs.llm_config import LLMModel, is_positive_token_limit

    # Called unbound so a details object that only quacks like LLMModel is judged by the same rule
    if not LLMModel.is_claude(llm_model_details):
        return None
    value = getattr(llm_model_details, "max_output_tokens", None)
    return value if is_positive_token_limit(value) else None


def _build_chat_model_base_args(  # noqa: PLR0913 - effort joins a signature that was already over the limit
    *,
    llm_model_details: "LLMModel",
    creds: Optional["LiteLLMCredentials"],
    temperature: Optional[float],
    top_p: Optional[float],
    streaming: bool,
    effort: str | None = None,
) -> dict[str, Any]:
    from codemie.configs import config

    base_args = {
        'azure_endpoint': config.LITE_LLM_URL,
        'openai_api_version': llm_model_details.api_version or config.OPENAI_API_VERSION,
        'openai_api_key': creds.api_key if creds else config.LITE_LLM_APP_KEY,
        'openai_api_type': config.OPENAI_API_TYPE,
        'deployment_name': llm_model_details.base_name,
        'model_name': llm_model_details.base_name,
        'streaming': streaming,
        'max_retries': config.AZURE_OPENAI_MAX_RETRIES,
        'top_p': top_p,
        'include_response_headers': config.LLM_PROXY_TRACK_USAGE,
        'reasoning_effort': effort,
    }

    if temperature is not None:
        base_args['temperature'] = temperature

    # Without an explicit limit the proxy falls back to LiteLLM defaults (4096 for unmapped models)
    max_output_tokens = _resolve_max_output_tokens(llm_model_details)
    if config.LLM_PROXY_FORWARD_MAX_OUTPUT_TOKENS and max_output_tokens is not None:
        base_args[_MAX_TOKENS_PARAM] = max_output_tokens

    return base_args


def _build_embedding_model_params(
    *,
    embedding_model: str,
    creds: Optional["LiteLLMCredentials"],
) -> dict[str, Any]:
    from codemie.configs import config
    from codemie.service.llm_service.llm_service import LLMService

    return {
        'openai_api_key': creds.api_key if creds and creds.api_key else config.LITE_LLM_APP_KEY,
        "azure_endpoint": config.LITE_LLM_URL,
        "deployment": embedding_model,
        "model": embedding_model,
        "tiktoken_model_name": LLMService.BASE_NAME_GPT_41_MINI,
        "openai_api_type": config.OPENAI_API_TYPE,
        "api_version": config.OPENAI_API_VERSION,
        "max_retries": 10,
        "request_timeout": config.DATASOURCE_REQUEST_TIMEOUT_SECONDS,
        "show_progress_bar": True,
        "check_embedding_ctx_length": False,
    }


def _has_project_runtime_overrides(
    runtime_headers: dict[str, str],
    runtime_api_key: str | None,
    runtime_base_url: str | None,
) -> bool:
    return bool(runtime_headers or runtime_api_key or runtime_base_url)


def _apply_project_runtime_overrides(
    *,
    merged_headers: dict[str, str],
    request_params: dict[str, Any],
    runtime_headers: dict[str, str],
    runtime_api_key: str | None,
    runtime_base_url: str | None,
) -> None:
    from codemie.configs import config

    merged_headers.update(runtime_headers)
    request_params["openai_api_key"] = runtime_api_key or config.LITE_LLM_APP_KEY
    if runtime_base_url:
        request_params["azure_endpoint"] = runtime_base_url


def resolve_mirrored_budget_id(customer: Any | None, category: Any) -> str | None:
    """The budget_id to mirror into user_budget_assignments after check_user_budget().

    Uses the budget_id from the actual LiteLLM customer record so that users with a
    custom budget get the correct ID mirrored.  Falls back to the configured default
    budget_id for the given category when the customer has no budget table attached.
    """
    budget_table = getattr(customer, "litellm_budget_table", None) if customer is not None else None
    budget_id: str | None = getattr(budget_table, "budget_id", None) if budget_table is not None else None
    if budget_id:
        return budget_id

    from .budget_categories import BudgetCategory as LiteLLMBudgetCategory
    from .dependencies import get_category_budget_id

    try:
        litellm_category = LiteLLMBudgetCategory(category.value)
    except ValueError:
        logger.warning(
            "budget_event=mirror_skipped component=litellm_llm_factory reason=unknown_category category=%r",
            category.value,
        )
        return None
    return get_category_budget_id(litellm_category)


def _mirror_budget_assignment(*, user_id: str | None, customer: Any | None, category: "CoreBudgetCategory") -> None:
    """Best-effort: mirror a budget assignment into user_budget_assignments.

    Called from the synchronous direct-runtime path after check_user_budget() creates
    the LiteLLM customer.  Dispatches to the main event loop without blocking so that
    the model-creation call-site is not affected if the DB write is slow or fails.
    """
    if not user_id:
        return
    import asyncio

    from codemie.core.event_loop import _main_event_loop
    from codemie.service.budget.budget_service import budget_service

    budget_id = resolve_mirrored_budget_id(customer, category)
    if not budget_id:
        return
    loop = _main_event_loop
    if loop is None or not loop.is_running():
        return
    asyncio.run_coroutine_threadsafe(
        budget_service.track_proxy_budget_assignment_for_request(
            user_id=user_id,
            category=category,
            budget_id=budget_id,
        ),
        loop,
    )


def _try_apply_premium_budget(
    *,
    llm_model_details: "LLMModel",
    username: Optional[str],
    user_id: Optional[str],
    request_params: dict[str, Any],
    merged_headers: dict[str, str],
    has_project_context: bool = False,
) -> bool:
    """Apply the premium-model budget when the model/user qualify. Returns whether it was applied."""
    from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory
    from .budget_categories import BudgetCategory as LiteLLMBudgetCategory
    from .dependencies import check_user_budget, get_category_budget_id, get_premium_username

    # Personal premium budget only applies when there is no project context. When a project
    # context exists but has no premium scope (or no member allocation), the request must fall
    # through to the project platform budget — not silently redirect to the personal premium
    # budget that was added for no-project personal agents
    if has_project_context:
        return False

    if not username:
        return False

    premium_username = get_premium_username(username, llm_model_details.base_name)
    if premium_username is None:
        return False

    premium_budget_id = (
        _get_direct_request_category_budget_id(user_id, LiteLLMBudgetCategory.PREMIUM_MODELS) if user_id else None
    ) or get_category_budget_id(LiteLLMBudgetCategory.PREMIUM_MODELS)
    if not premium_budget_id:
        return False

    logger.info(
        f"budget_event=runtime_mode_selected component=litellm_llm_factory "
        f"user_id={user_id!r} username={username!r} model={llm_model_details.base_name!r} "
        f"mode={RuntimeBudgetMode.GLOBAL_OR_PERSONAL_BUDGET.value!r} "
        f"budget_category={LiteLLMBudgetCategory.PREMIUM_MODELS.value!r} "
        f"litellm_customer_key={premium_username!r}"
    )
    customer = check_user_budget(username=premium_username, user_id=user_id, budget_id=premium_budget_id)
    merged_headers[LITELLM_CUSTOMER_ID_HEADER] = premium_username
    _mirror_budget_assignment(user_id=user_id, customer=customer, category=CoreBudgetCategory.PREMIUM_MODELS)
    return True


def _apply_platform_budget(
    *,
    llm_model_details: "LLMModel",
    username: Optional[str],
    user_id: Optional[str],
    request_params: dict[str, Any],
    merged_headers: dict[str, str],
) -> None:
    from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory
    from .budget_categories import BudgetCategory as LiteLLMBudgetCategory
    from .dependencies import check_user_budget, get_category_budget_id

    platform_budget_id = (
        _get_direct_request_category_budget_id(user_id, LiteLLMBudgetCategory.PLATFORM) if user_id else None
    ) or get_category_budget_id(LiteLLMBudgetCategory.PLATFORM)
    logger.info(
        f"budget_event=runtime_mode_selected component=litellm_llm_factory "
        f"user_id={user_id!r} username={username!r} model={llm_model_details.base_name!r} "
        f"mode={RuntimeBudgetMode.GLOBAL_OR_PERSONAL_BUDGET.value!r} "
        f"litellm_customer_key={username!r}"
    )
    customer = check_user_budget(username=username, user_id=user_id, budget_id=platform_budget_id)
    if username is not None:
        merged_headers[LITELLM_CUSTOMER_ID_HEADER] = username
    _mirror_budget_assignment(user_id=user_id, customer=customer, category=CoreBudgetCategory.PLATFORM)


def _runtime_project(context: Optional["LiteLLMContext"]) -> str | None:
    """Project the runtime resolves budgets for when no attribution walk was recorded on the context.

    A charge already moved to the default project is resolved there (EPMCDME-16625). A personal fallback
    re-tries the original project so a routed/premium model can still use a funded category there.
    """
    from codemie.service.budget.attribution_resolver import FallbackKind

    if not context:
        return None
    if context.budget_fallback_kind == FallbackKind.DEFAULT_PROJECT:
        return context.current_project
    return context.budget_fallback_from or context.current_project


def _runtime_candidates(context: Optional["LiteLLMContext"]) -> list[str | None]:
    """Projects model construction tries, in order, before the personal budget.

    The attribution walk (target, then default) is walked again here with the model actually built: the funded
    check probed one model's category, and a model in another category must still reach the default project
    rather than drop straight to the personal budget (EPMCDME-16625 D5, AR-1).
    """
    if context and context.budget_candidates is not None:
        # An empty walk (no target, no default) goes straight to the personal budget, as on the CLI: the personal
        # project is never probed as a project budget.
        return list(context.budget_candidates)
    return [_runtime_project(context)]


def _project_in_context(
    litellm_context: Optional["LiteLLMContext"],
    username: Optional[str],
) -> str | None:
    """The project this call's row names, or None: the one that paid, else the one a member named.

    **`current_project` is not always a project.** For a non-member accessing a global assistant it
    holds the user's own email, and in the user's personal project it is that project's name, which
    is the same email. Sent as `codemie_project` either would book a person's spend against a
    "project" named after them, landing a well-formed `project_scoped` row attributed to something
    that is not a project - no error, no NULL, nothing to notice - and out of their personal figure.

    **`username` is the LiteLLM customer key, which is the username**, so it names the personal
    scope only where the username is the email. `principal_email` is the email itself; both are
    checked, so the comparison holds whichever identity provider made the user.
    """
    if not litellm_context:
        return None
    project = litellm_context.spend_project
    if not project or project in {username, litellm_context.principal_email} - {None}:
        return None
    return project


def _spend_attribution_values(
    *,
    request_id: Optional[str],
    user_id: Optional[str],
    category: Optional["CoreBudgetCategory"],
    litellm_context: Optional["LiteLLMContext"],
    username: Optional[str],
) -> dict[str, str | None]:
    """Everything the spend-logs metadata header needs except the per-call run id.

    Kept as a dict rather than built straight into a header because the chat path needs it **twice**
    - once at construction, without a run id, and again per call with one - and building it twice
    from two expressions is how the two drift.

    The workflow id is read from the workflow context var and **never** from `LiteLLMContext`: by
    model-construction time that context holds the *node's assistant*, because building a workflow
    node's agent overwrites the workflow-level context. A value taken from there is wrong and
    self-consistent - no NULL, no defect count, nothing to notice.

    The origin is read here because the entry point published it on this thread before the model was
    built, which is the only moment several kinds of work are still identifiable. It is read **again
    per call** in `LiteLLMChatOpenAI._get_request_payload`: a chat model is built once and invoked
    many times, sometimes from a nested block that published a narrower origin, so neither read alone
    covers both cases.
    """
    from codemie.rest_api.security.workflow_context import get_current_workflow_id

    origin = current_origin()
    return {
        "request_id": request_id,
        "user_id": user_id,
        "category": category.value if category is not None else None,
        "project": _project_in_context(litellm_context, username),
        "workflow_id": get_current_workflow_id(),
        "origin": origin.value if origin else None,
    }


def _classify_direct_traffic(
    llm_model_details: "LLMModel",
    username: Optional[str],
) -> "CoreBudgetCategory":
    """What KIND of traffic this is, independent of which budget pays for it.

    **The two questions are tangled together everywhere else in this file, and separating them here
    is the whole point.** The branches below pick a category *in order to select a budget*, so their
    answer legitimately depends on which budgets exist: a premium call with no premium budget is
    billed as platform. On the own-credentials bypass no CodeMie budget is consulted at all, so only
    the classification question remains - and asking the budget-shaped resolvers instead would
    answer `platform` for everything, because no budget is available to select.

    Do **not** rewire the budget-selecting branches onto this function. Their category must agree
    with what was actually billed; this one answers what the traffic *is*.
    """
    from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory

    from .dependencies import get_premium_username

    if username and get_premium_username(username, llm_model_details.base_name) is not None:
        return CoreBudgetCategory.PREMIUM_MODELS
    # Direct runtime traffic is never CLI - that arrives through the proxy.
    return CoreBudgetCategory.PLATFORM


def _record_direct_budget_attribution(
    context: Optional["LiteLLMContext"], project: str | None, *, project_budget_used: bool
) -> None:
    """Update analytics from the runtime outcome without losing the original routing project.

    The outcome is named by the resolver's charge_outcome, as on the CLI. The context is marked as carrying a
    built outcome, so a later re-decision that cannot read funding does not replace it (final review AR-2).
    """
    from codemie.service.budget.attribution_resolver import FallbackKind, charge_outcome

    if not context or not project:
        return
    personal = context.personal_project
    steps = list(context.budget_candidates) if context.budget_candidates else [context.budget_fallback_from or project]
    paying = project if (project_budget_used or not personal) and not same_project_name(project, personal) else None
    outcome = charge_outcome([step for step in steps if not same_project_name(step, personal)], paying)
    # The charged project keeps the member project's own casing when it is the personal project (EPMCDME-16566).
    context.current_project = paying or (project if same_project_name(project, personal) else personal)
    context.budget_fallback_from = outcome.fallback_from
    context.budget_fallback_kind = outcome.fallback_kind.value if outcome.fallback_kind else None
    context.budget_outcome_built = True
    if paying is None and outcome.fallback_kind is FallbackKind.PERSONAL:
        logger.info(
            f"budget_event=budget_attribution_fallback component=litellm_llm_factory "
            f"fallback_from_project={outcome.fallback_from!r} runtime_project={project!r} charged_scope='personal'"
        )


def _is_personal_project(project: str | None, context: LiteLLMContext | None, username: str | None) -> bool:
    return same_project_name(project, username) or bool(
        context and same_project_name(project, context.personal_project)
    )


def _guard_service_account_personal_charge(
    *,
    llm_model_details: LLMModel,
    litellm_context: LiteLLMContext | None,
    candidates: list[str | None],
    username: str | None,
    user_id: str | None,
) -> None:
    from codemie.service.budget.budget_service import budget_service
    from codemie.service.budget.service_account_budget_guard import guard_personal_charge_sync

    def resolve_category(categories: set[CoreBudgetCategory]) -> CoreBudgetCategory:
        return _resolve_direct_budget_category(
            username=username or "",
            llm_model=llm_model_details.base_name,
            availability=DirectBudgetAvailability(
                user_budget_ids=budget_service.get_all_category_budget_ids_for_request_sync(user_id),
                project_scopes=categories,
            ),
        )

    project = candidates[0] if candidates else None
    personal_project = None
    if project is None or _is_personal_project(project, litellm_context, username):
        personal_project = project or (litellm_context.current_project if litellm_context else None)
        project = None
    guard_personal_charge_sync(
        user_id=user_id,
        project=project,
        project_named=bool(litellm_context and litellm_context.named_project),
        personal_project=personal_project,
        resolve_category=resolve_category,
        component="litellm_llm_factory",
    )


def _configure_direct_runtime_overrides(
    *,
    llm_model_details: "LLMModel",
    litellm_context: Optional["LiteLLMContext"],
    username: Optional[str],
    user_id: Optional[str],
    creds: Optional["LiteLLMCredentials"],
    merged_headers: dict[str, str],
    request_params: dict[str, Any],
) -> Optional["CoreBudgetCategory"]:
    """Apply runtime budget routing, and report **which category it resolved**.

    The category is returned rather than re-derived by the caller because it is decided here, by
    branching this function already performs. Deriving it a second time for the attribution header
    would put one rule in two places, and the two would answer differently the first time either
    branch changed.

    `None` means no category was resolved - the own-credentials bypass - and a caller must then send
    **no** identity at all rather than guessing one, because a partial identity tuple is refused as
    a whole downstream and a guessed one is worse than an absent one.
    """
    from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory

    if creds:
        logger.info(
            f"budget_event=runtime_mode_selected component=litellm_llm_factory "
            f"user_id={user_id!r} username={username!r} "
            f"mode={RuntimeBudgetMode.USER_CREDENTIALS_BYPASS.value!r} reason=own_credentials"
        )
        # Personal-key bypass never injects the member customer: the request is paid by
        # the user's own key, so member-budget attribution/enforcement must not apply.
        # Mirrors the proxy path (c8e6529e7, EPMCDME-11961); global and non-global
        # personal keys behave identically here (EPMCDME-13264).
        #
        # **Enforcement is skipped; attribution is not.** Identity is sent on this path too, so the
        # row carries a canonical `attr_user_id` instead of leaving it NULL forever - a NULL there
        # makes the project-member holder structurally blind to this traffic and leaves every other
        # holder depending on the username/email alias set, which exists as insurance rather than as
        # a path anything should rely on. The category is the traffic's own kind, not a budget
        # selection, because no budget is selected here.
        return _classify_direct_traffic(llm_model_details, username)

    # Walk the attribution steps again for the model actually built: the first project whose budget covers this
    # model's category pays, and only after every step is the personal/global budget used (AR-1).
    candidates = _runtime_candidates(litellm_context)
    has_real_project_context = False
    for project in candidates:
        runtime_context = litellm_context
        if litellm_context and project != litellm_context.current_project:
            runtime_context = litellm_context.model_copy(update={"current_project": project})
        (
            project_runtime_headers,
            project_runtime_api_key,
            project_runtime_base_url,
            has_project_budget_scopes,
            project_runtime_category,
        ) = _resolve_direct_project_budget_runtime(
            llm_model_details=llm_model_details,
            litellm_context=runtime_context,
            user_id=user_id,
            username=username,
        )

        if _has_project_runtime_overrides(
            project_runtime_headers,
            project_runtime_api_key,
            project_runtime_base_url,
        ):
            _record_direct_budget_attribution(litellm_context, project, project_budget_used=True)
            _apply_project_runtime_overrides(
                merged_headers=merged_headers,
                request_params=request_params,
                runtime_headers=project_runtime_headers,
                runtime_api_key=project_runtime_api_key,
                runtime_base_url=project_runtime_base_url,
            )
            logger.info(
                f"budget_event=runtime_provider_overrides_applied component=litellm_llm_factory "
                f"user_id={user_id!r} username={username!r} model={llm_model_details.base_name!r} "
                f"api_key_present={project_runtime_api_key is not None} "
                f"api_key_fingerprint={_anonymized_key_fingerprint(project_runtime_api_key)!r} "
                f"base_url_present={project_runtime_base_url is not None} "
                f"headers_applied={bool(project_runtime_headers)} "
                f"provider_header_names={sorted(project_runtime_headers.keys())!r} "
                f"litellm_customer_key={project_runtime_headers.get(LITELLM_CUSTOMER_ID_HEADER)!r}"
            )
            return project_runtime_category

        # A personal project (the email) is not a real project context, and a project with no budget scopes
        # for this user falls through to the personal/default budget like an own (no-project) assistant.
        has_real_project_context = has_real_project_context or bool(
            runtime_context
            and runtime_context.current_project
            and not _is_personal_project(runtime_context.current_project, runtime_context, username)
            and has_project_budget_scopes
        )

    _guard_service_account_personal_charge(
        llm_model_details=llm_model_details,
        litellm_context=litellm_context,
        candidates=candidates,
        username=username,
        user_id=user_id,
    )

    context_project = litellm_context.current_project if litellm_context else None
    project = candidates[0] if candidates else context_project
    if _try_apply_premium_budget(
        llm_model_details=llm_model_details,
        username=username,
        user_id=user_id,
        request_params=request_params,
        merged_headers=merged_headers,
        has_project_context=has_real_project_context,
    ):
        _record_direct_budget_attribution(litellm_context, project, project_budget_used=False)
        return CoreBudgetCategory.PREMIUM_MODELS

    _apply_platform_budget(
        llm_model_details=llm_model_details,
        username=username,
        user_id=user_id,
        request_params=request_params,
        merged_headers=merged_headers,
    )
    _record_direct_budget_attribution(litellm_context, project, project_budget_used=False)
    return CoreBudgetCategory.PLATFORM


def _get_direct_request_category_budget_id(user_id: str, category: str) -> str | None:
    """Return the user's currently assigned budget id for a direct request category."""
    from sqlmodel import Session, select

    from codemie.clients.postgres import PostgresClient
    from codemie.service.budget.budget_models import UserBudgetAssignment

    with Session(PostgresClient.get_engine()) as session:
        return session.exec(
            select(UserBudgetAssignment.budget_id).where(
                UserBudgetAssignment.user_id == user_id,
                UserBudgetAssignment.category == category,
            )
        ).first()


@dataclass(slots=True)
class DirectBudgetAvailability:
    user_budget_ids: dict[str, str | None] = field(default_factory=dict)
    project_scopes: set["CoreBudgetCategory"] = field(default_factory=set)


def _probe_direct_project_budget_scopes(project_name: str, user_id: str) -> set["CoreBudgetCategory"]:
    """Delegates to the shared funded probe so web and CLI use one definition (EPMCDME-16625)."""
    from codemie.service.budget.budget_resolution_service import probe_project_budget_scopes_sync

    return probe_project_budget_scopes_sync(project_name, user_id)


def _resolve_direct_budget_availability(project_name: str, user_id: str) -> DirectBudgetAvailability:
    from codemie.service.budget.budget_service import budget_service

    return DirectBudgetAvailability(
        user_budget_ids=budget_service.get_all_category_budget_ids_for_request_sync(user_id),
        project_scopes=_probe_direct_project_budget_scopes(project_name, user_id),
    )


def _resolve_direct_budget_category(
    *,
    username: str,
    llm_model: str,
    availability: DirectBudgetAvailability,
) -> "CoreBudgetCategory":
    from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory

    from .budget_categories import BudgetCategory as LiteLLMBudgetCategory
    from .dependencies import get_category_budget_id, get_premium_username

    premium_budget_id = availability.user_budget_ids.get(CoreBudgetCategory.PREMIUM_MODELS.value)
    if (
        get_premium_username(username, llm_model) is not None
        and CoreBudgetCategory.PREMIUM_MODELS in availability.project_scopes
    ):
        logger.info(
            f"budget_event=runtime_category_selected component=litellm_llm_factory "
            f"username={username!r} model={llm_model!r} "
            f"budget_category={CoreBudgetCategory.PREMIUM_MODELS.value!r} reason=project_premium_scope"
        )
        return CoreBudgetCategory.PREMIUM_MODELS

    if not availability.project_scopes:
        premium_budget_id = premium_budget_id or get_category_budget_id(LiteLLMBudgetCategory.PREMIUM_MODELS)

    if (
        get_premium_username(username, llm_model) is not None
        and premium_budget_id
        and (not availability.project_scopes or CoreBudgetCategory.PREMIUM_MODELS in availability.project_scopes)
    ):
        logger.info(
            f"budget_event=runtime_category_selected component=litellm_llm_factory "
            f"username={username!r} model={llm_model!r} "
            f"budget_category={CoreBudgetCategory.PREMIUM_MODELS.value!r} reason=premium_model_no_project_scope"
        )
        return CoreBudgetCategory.PREMIUM_MODELS

    logger.info(
        f"budget_event=runtime_category_selected component=litellm_llm_factory "
        f"username={username!r} model={llm_model!r} "
        f"budget_category={CoreBudgetCategory.PLATFORM.value!r} reason=platform_default"
    )
    return CoreBudgetCategory.PLATFORM


def _resolve_direct_project_budget_runtime(
    *,
    llm_model_details: "LLMModel",
    litellm_context: Optional["LiteLLMContext"],
    user_id: Optional[str],
    username: Optional[str],
) -> tuple[dict[str, str], str | None, str | None, bool, Optional["CoreBudgetCategory"]]:
    """Resolve project budget headers for direct LiteLLM chat model usage.

    The 4th element (has_project_budget_scopes) is True when the project has at least one budget
    scope for this user. False means the caller must not block personal/default budget fallback.
    The 5th is the category this resolution selected, or None where it selected none - returned so
    the attribution header names the same category the routing chose, rather than a second guess at
    it.
    """
    if not litellm_context or not litellm_context.current_project or not user_id or not username:
        logger.info(
            f"budget_event=budget_resolution_global_fallback component=litellm_llm_factory path=sync "
            f"user_id={user_id!r} username={username!r} "
            f"project_name={(litellm_context.current_project if litellm_context else None)!r} "
            f"model={llm_model_details.base_name!r} reason=missing_context_or_project"
        )
        return {}, None, None, False, None

    from codemie.service.budget.budget_resolution_service import budget_resolution_service

    availability = _resolve_direct_budget_availability(
        litellm_context.current_project,
        user_id,
    )

    # Project has no budget assignments for this user — fall through to personal/default budget
    # so that premium enforcement applies just as it would for an own (no-project) assistant.
    if not availability.project_scopes:
        logger.info(
            f"budget_event=budget_resolution_global_fallback component=litellm_llm_factory path=sync "
            f"user_id={user_id!r} username={username!r} "
            f"project_name={litellm_context.current_project!r} "
            f"model={llm_model_details.base_name!r} reason=no_project_budget_scopes"
        )
        return {}, None, None, False, None

    category = _resolve_direct_budget_category(
        username=username,
        llm_model=llm_model_details.base_name,
        availability=availability,
    )

    project_name = litellm_context.current_project
    logger.info(
        f"budget_event=runtime_category_selected component=litellm_llm_factory "
        f"user_id={user_id!r} username={username!r} project_name={project_name!r} "
        f"budget_category={category.value!r} model={llm_model_details.base_name!r}"
    )
    ensure_project_member_runtime_ready_sync(
        user_id=user_id,
        username=username,
        project_name=project_name,
        budget_category=category,
    )

    resolved = budget_resolution_service.resolve_sync(
        user_id=user_id,
        project_name=project_name,
        budget_category=category,
    )
    logger.info(
        f"budget_event=runtime_budget_resolved component=litellm_llm_factory "
        f"user_id={user_id!r} username={username!r} project_name={project_name!r} "
        f"budget_category={category.value!r} scope={resolved.scope.value!r} "
        f"budget_id={resolved.budget_id!r} effective_budget_id={resolved.effective_budget_id!r} "
        f"shared_budget_id={resolved.shared_budget_id!r} override_budget_id={resolved.override_budget_id!r} "
        f"allocation_id={resolved.member_allocation_id!r} model={llm_model_details.base_name!r}"
    )
    provider_result = budget_resolution_service.dispatch_runtime_sync(
        resolved, user_id=user_id, username=username, model=llm_model_details.base_name
    )
    if provider_result is None:
        logger.info(
            f"budget_event=runtime_project_budget_resolution_skipped component=litellm_llm_factory "
            f"user_id={user_id!r} username={username!r} project_name={project_name!r} "
            f"budget_category={category.value!r} model={llm_model_details.base_name!r} "
            f"reason=no_provider_result"
        )
        return {}, None, None, True, category

    selection = select_runtime_budget_mode(
        has_user_litellm_credentials=False,
        project_name=project_name,
        project_member_tracking_enabled=True,
        resolved_project_budget=True,
    )
    runtime_user = provider_result.headers.get(LITELLM_CUSTOMER_ID_HEADER)
    logger.info(
        f"budget_event=runtime_mode_selected component=litellm_llm_factory "
        f"user_id={user_id!r} username={username!r} project_name={project_name!r} "
        f"budget_category={category.value!r} model={llm_model_details.base_name!r} "
        f"mode={selection.mode.value!r} "
        f"api_key_present={provider_result.api_key is not None} "
        f"api_key_fingerprint={_anonymized_key_fingerprint(provider_result.api_key)!r} "
        f"headers_applied={bool(provider_result.headers)} "
        f"provider_header_names={sorted(provider_result.headers.keys())!r} "
        f"litellm_customer_key={runtime_user!r}"
    )
    if selection.mode == RuntimeBudgetMode.PROJECT_BUDGET_WITH_MEMBER_TRACKING:
        if not isinstance(runtime_user, str) or not runtime_user:
            raise RuntimeError(
                f"Project member runtime selected but provider returned no runtime user for {project_name!r}"
            )
        return provider_result.headers, provider_result.api_key, provider_result.base_url, True, category

    return provider_result.headers, provider_result.api_key, provider_result.base_url, True, category


def create_litellm_embedding_model(
    embedding_model: str,
    llm_model_details: "LLMModel",
    litellm_context: Optional["LiteLLMContext"],
    username: Optional[str],
    user_id: Optional[str] = None,
    request_id: Optional[str] = None,
) -> "AzureOpenAIEmbeddings":
    """
    Create LiteLLM embedding model instance (enterprise business logic).

    This function creates an AzureOpenAIEmbeddings instance configured for
    LiteLLM proxy embeddings endpoint.

    Args:
        embedding_model: Model name for embeddings
        llm_model_details: Model configuration details
        litellm_context: Optional LiteLLM context with credentials
        username: Username for budget tracking
        user_id: Codemie user id for project member budget tracking

    Returns:
        AzureOpenAIEmbeddings instance configured for LiteLLM proxy
    """
    logger.debug(f"Creating LiteLLM embedding model: {embedding_model}")

    # Extract credentials
    creds: Optional["LiteLLMCredentials"] = litellm_context.credentials if litellm_context else None

    # Generate headers
    merged_headers = _generate_litellm_headers(llm_model_details, litellm_context)

    embedding_params = _build_embedding_model_params(embedding_model=embedding_model, creds=creds)
    resolved_category = _configure_direct_runtime_overrides(
        llm_model_details=llm_model_details,
        litellm_context=litellm_context,
        username=username,
        user_id=user_id,
        creds=creds,
        merged_headers=merged_headers,
        request_params=embedding_params,
    )

    # **Both correlation ids ride in the fixed headers here, unlike on the chat path.** A model
    # instance is built per embedding operation, so there is no finer grain for a run id to have
    # and no agent loop to reuse the object across - the defect that forces the chat path's
    # per-call mechanism cannot arise. The run id is minted here because nothing upstream supplies
    # one for an embedding operation.
    attribution = _spend_attribution_values(
        request_id=request_id,
        user_id=user_id,
        category=resolved_category,
        litellm_context=litellm_context,
        username=username,
    )
    embedding_run_id = str(uuid.uuid4())
    merged_headers.update(spend_logs_metadata_header(**attribution, run_id=embedding_run_id))

    # Add headers
    if merged_headers:
        embedding_params['default_headers'] = merged_headers

    return LiteLLMAzureOpenAIEmbeddings(codemie_run_id=embedding_run_id, **embedding_params)


def generate_litellm_headers_from_context(
    litellm_context: Optional["LiteLLMContext"],
) -> dict[str, str]:
    """
    Generate LiteLLM context-based headers (public API for routers/services).

    Generates x-litellm-tags header based on current project in context.
    This is the public API for code that needs to add LiteLLM headers to requests.

    Args:
        litellm_context: LiteLLM context with current project info

    Returns:
        Dictionary of headers to include in requests (always includes x-litellm-tags)
    """
    from codemie.configs import config

    headers = {}

    # Determine tag value based on context
    tag_value = config.LITE_LLM_TAGS_HEADER_VALUE  # default

    # Tags follow the project the request runs for, not the budget that pays for it (EPMCDME-16625).
    tag_project = litellm_context and (litellm_context.routing_project or litellm_context.current_project)
    if tag_project:
        # Parse allowed projects from config
        allowed_projects = [
            project.strip() for project in config.LITE_LLM_PROJECTS_TO_TAGS_LIST.split(",") if project.strip()
        ]

        # Use project name if it's in allowed list
        if allowed_projects and tag_project in allowed_projects:
            tag_value = tag_project

    # Always add the header (either project name or default)
    headers["x-litellm-tags"] = tag_value

    return headers


def _generate_litellm_headers(
    llm_model_details: "LLMModel",
    litellm_context: Optional["LiteLLMContext"],
) -> dict[str, str]:
    """
    Generate LiteLLM-specific headers (internal - for model creation).

    Handles:
    - Static model configuration headers
    - Dynamic x-litellm-tags header based on project
    - Project-to-tags mapping

    Args:
        llm_model_details: Model configuration with optional static headers
        litellm_context: LiteLLM context with current project info

    Returns:
        Dictionary of headers to include in requests
    """
    merged_headers = {}

    # Add static headers from model configuration
    if llm_model_details.configuration and llm_model_details.configuration.client_headers:
        merged_headers.update(llm_model_details.configuration.client_headers)

    # Add context-based headers (x-litellm-tags)
    context_headers = generate_litellm_headers_from_context(litellm_context)
    if context_headers:
        merged_headers.update(context_headers)

    return merged_headers


def _format_headers_for_openai_api(default_headers: dict[str, Any]) -> None:
    """
    Format headers for OpenAI API (in-place modification).

    Special handling for anthropic_beta header which needs JSON encoding.

    Args:
        default_headers: Headers dictionary to modify in-place
    """
    for key in default_headers:
        if key == "anthropic_beta":
            default_headers[key] = json.dumps(default_headers[key])


def _filter_litellm_params(
    base_args: dict[str, Any],
    llm_model_details: "LLMModel",
) -> dict[str, Any]:
    """
    Filter LiteLLM model parameters based on model features.

    Some models don't support certain parameters (temperature, streaming, etc.).
    This function removes or adjusts parameters based on model capabilities.

    Args:
        base_args: Base model arguments
        llm_model_details: Model details with feature flags

    Returns:
        Filtered arguments dictionary
    """
    filtered = base_args.copy()

    # Filter based on model features
    if llm_model_details.features.temperature is False:
        filtered.pop('temperature', None)

    if llm_model_details.features.parallel_tool_calls is False:
        filtered['disabled_params'] = {"parallel_tool_calls": None}

    if llm_model_details.features.streaming is False:
        filtered['streaming'] = False
        filtered['disable_streaming'] = True
        if 'stream_usage' in filtered:
            filtered.pop('stream_usage')

    if llm_model_details.features.max_tokens is False:
        filtered[_MAX_TOKENS_PARAM] = None

    if llm_model_details.features.top_p is False:
        filtered['top_p'] = None

    # Clamp the requested effort level down to the model's own declared ceiling — never pass
    # a too-high value through raw (Anthropic's own validation raises unconditionally for
    # that, with no drop_params escape hatch) and never raise when the model has no effort
    # support at all.
    from codemie.configs.llm_effort import openai_reasoning_effort_kwargs

    requested_effort = filtered.pop('reasoning_effort', None)
    filtered.update(openai_reasoning_effort_kwargs(requested_effort, llm_model_details.features.effort))

    return filtered


def _log_output_limit(llm_model_details: "LLMModel", filtered_args: dict[str, Any]) -> None:
    """Log the output-token limit sent to the proxy so truncation can be diagnosed per request."""
    from codemie.configs import config

    max_tokens = filtered_args.get(_MAX_TOKENS_PARAM)
    if max_tokens:
        source = "model_config"
    elif llm_model_details.features.max_tokens is False:
        source = "disabled_by_feature"
    elif not config.LLM_PROXY_FORWARD_MAX_OUTPUT_TOKENS:
        source = "disabled_by_config"
    else:
        source = "proxy_default"
    logger.info(
        f"llm_output_limit model={llm_model_details.base_name} max_tokens={max_tokens or 'unset'} source={source}"
    )


def get_litellm_chat_model(  # noqa: PLR0913 - effort joins a signature that was already over the limit
    llm_model_details: "LLMModel",
    litellm_context: Optional["LiteLLMContext"],
    username: Optional[str],
    user_id: Optional[str] = None,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    streaming: bool = True,
    request_id: Optional[str] = None,
    effort: str | None = None,
) -> Optional["AzureChatOpenAI"]:
    """
    Get LiteLLM chat model if enterprise is enabled AND proxy mode is lite_llm.

    This is the public wrapper called from core. It provides graceful degradation:
    - Returns None if LiteLLM not enabled (core falls back to internal providers)
    - Returns None if LLM_PROXY_MODE is not "lite_llm" (use internal proxy instead)
    - Returns None on error (graceful degradation)
    - Returns model if successful

    This function is the abstraction boundary between core and enterprise.
    Core doesn't know HOW LiteLLM works, just calls this and checks for None.

    Args:
        llm_model_details: Model configuration
        litellm_context: LiteLLM context with credentials
        username: Username for budget tracking
        temperature: Optional temperature override
        top_p: Optional top_p override
        streaming: Enable streaming

    Returns:
        AzureChatOpenAI configured for LiteLLM, or None if not available
    """
    from .dependencies import is_litellm_enabled
    from codemie.configs import config
    from codemie.core.constants import LLMProxyMode

    # Check if LiteLLM is enabled (HAS_LITELLM + LLM_PROXY_ENABLED)
    if not is_litellm_enabled():
        return None

    # Check if we're specifically using LiteLLM mode (routing check)
    if LLMProxyMode.lite_llm != config.LLM_PROXY_MODE:
        return None

    try:
        return create_litellm_chat_model(
            llm_model_details=llm_model_details,
            litellm_context=litellm_context,
            username=username,
            user_id=user_id,
            temperature=temperature,
            top_p=top_p,
            streaming=streaming,
            request_id=request_id,
            effort=effort,
        )
    except Exception:
        logger.exception("Failed to create LiteLLM chat model while LiteLLM proxy is enabled")
        raise


def get_litellm_embedding_model(
    embedding_model: str,
    llm_model_details: "LLMModel",
    litellm_context: Optional["LiteLLMContext"],
    username: Optional[str],
    user_id: Optional[str] = None,
    request_id: Optional[str] = None,
) -> Optional["AzureOpenAIEmbeddings"]:
    """
    Get LiteLLM embedding model if enterprise is enabled AND proxy mode is lite_llm.

    Similar to get_litellm_chat_model but for embeddings.

    Args:
        embedding_model: Model name
        llm_model_details: Model configuration
        litellm_context: LiteLLM context with credentials
        username: Username for budget tracking
        user_id: Codemie user id for project member budget tracking

    Returns:
        AzureOpenAIEmbeddings configured for LiteLLM, or None if not available
    """
    from .dependencies import is_litellm_enabled
    from codemie.configs import config
    from codemie.core.constants import LLMProxyMode

    # Check if LiteLLM embeddings are explicitly disabled (use native providers instead)
    if config.LLM_PROXY_EMBEDDINGS_DISABLED:
        logger.debug("LiteLLM embeddings disabled via config, falling back to native providers")
        return None

    # Check if LiteLLM is enabled (HAS_LITELLM + LLM_PROXY_ENABLED)
    if not is_litellm_enabled():
        return None

    # Check if we're specifically using LiteLLM mode (routing check)
    if LLMProxyMode.lite_llm != config.LLM_PROXY_MODE:
        return None

    try:
        return create_litellm_embedding_model(
            embedding_model=embedding_model,
            llm_model_details=llm_model_details,
            litellm_context=litellm_context,
            username=username,
            user_id=user_id,
            request_id=request_id,
        )
    except Exception:
        logger.exception("Failed to create LiteLLM embedding model while LiteLLM proxy is enabled")
        raise
