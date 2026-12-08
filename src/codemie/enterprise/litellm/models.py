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

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from .model_assignments import get_cached_litellm_models, get_user_model_assignments, is_model_assigned

if TYPE_CHECKING:
    from codemie.configs.llm_config import CostConfig, LiteLLMModels, LLMModel, ModelType, SttConfig


class UserKeysSpending(BaseModel):
    """Pydantic model for user keys spending data grouped by type.

    Used by get_user_keys_spending() to return spending data for virtual keys
    grouped by USER-scoped and PROJECT-scoped keys.

    Attributes:
        user_keys: List of spending dictionaries for USER-scoped keys
        project_keys: List of spending dictionaries for PROJECT-scoped keys
    """

    user_keys: list[dict[str, Any]]
    project_keys: list[dict[str, Any]]


def _is_claude_family(provider_str: str, litellm_params: dict[str, Any], model_info: dict[str, Any]) -> bool:
    """Detect Claude from the underlying deployment, not the alias: Bedrock also serves non-Claude models.

    base_model names the model behind opaque ids such as Bedrock application inference profile ARNs.
    """
    from codemie.configs.llm_config import LLMProvider

    if provider_str in (LLMProvider.ANTHROPIC.value, LLMProvider.VERTEX_AI_ANTHROPIC.value):
        return True
    model_ids = [litellm_params.get("model"), litellm_params.get("base_model"), model_info.get("base_model")]
    return any(
        "anthropic" in model_id.lower() or "claude" in model_id.lower()
        for model_id in model_ids
        if isinstance(model_id, str)
    )


def _parse_stt_config(raw: dict[str, Any] | None, model_name: str) -> "SttConfig | None":
    from codemie.configs.llm_config import SttConfig

    if not raw:
        return None
    try:
        return SttConfig(**raw)
    except Exception as exc:  # malformed data from the live proxy must not break the whole catalog fetch
        from codemie.configs import logger

        logger.warning(f"Invalid stt_config entry for model {model_name}: {exc}")
        return None


def _parse_cost(model_info: dict[str, Any]) -> CostConfig | None:
    """Per-token prices need both input and output; duration-priced models (STT) need only a per-second price."""
    from codemie.configs.llm_config import CostConfig

    input_cost = model_info.get("input_cost_per_token")
    output_cost = model_info.get("output_cost_per_token")
    cost_per_second = model_info.get("input_cost_per_second")

    if (input_cost is None or output_cost is None) and cost_per_second is None:
        return None
    return CostConfig(
        input=input_cost or 0.0,
        output=output_cost or 0.0,
        cache_read_input_token_cost=model_info.get("cache_read_input_token_cost"),
        cache_creation_input_token_cost=model_info.get("cache_creation_input_token_cost"),
        cache_creation_input_token_cost_above_1hr=model_info.get("cache_creation_input_token_cost_above_1hr"),
        input_cost_per_second=cost_per_second,
    )


def _supports_temperature(model_info: dict[str, Any], supported_params: list[str]) -> bool:
    # supports_sampling_params=False means temperature is rejected even when listed as supported.
    return "temperature" in supported_params and model_info.get("supports_sampling_params") is not False


def _is_gemini_family(model_name: str, litellm_params: dict[str, Any], model_info: dict[str, Any]) -> bool:
    """Detect Gemini by alias or deployment id: aliases such as "pro-model" hide the model behind them."""
    model_ids = [
        model_name,
        litellm_params.get("model"),
        litellm_params.get("base_model"),
        model_info.get("base_model"),
    ]
    return any("gemini" in model_id.lower() for model_id in model_ids if isinstance(model_id, str))


def _effort_levels(model_info: dict[str, Any], *, claude_family: bool, gemini: bool) -> list[str] | None:
    """Effort ceiling for a LiteLLM model, or None when it accepts no effort.

    Claude needs output_config (Claude 4.5 reports supports_reasoning yet rejects effort); other
    reasoning models take reasoning_effort. Gemini maps effort to a thinking budget capped at high.
    litellm.get_model_info() drops supports_output_config, so a Claude model also qualifies through
    its xhigh/max flags, the same signals LiteLLM itself uses to accept output_config.effort.
    """
    from codemie.configs.llm_effort import EffortLevel

    supports_output_config = bool(
        model_info.get("supports_output_config")
        or model_info.get("supports_xhigh_reasoning_effort")
        or model_info.get("supports_max_reasoning_effort")
    )
    if not supports_output_config and not model_info.get("supports_reasoning"):
        return None
    if claude_family and not supports_output_config:
        return None
    levels = [EffortLevel.LOW, EffortLevel.MEDIUM, EffortLevel.HIGH]
    if gemini:
        return levels
    if model_info.get("supports_xhigh_reasoning_effort"):
        levels.append(EffortLevel.XHIGH)
    if model_info.get("supports_max_reasoning_effort"):
        levels.append(EffortLevel.MAX)
    return levels


def map_litellm_to_llm_model(litellm_model: dict[str, Any]) -> "LLMModel":
    """
    Map LiteLLM model info dict to core LLMModel dataclass.

    This function stays in core because it depends on core types
    (LLMModel, LLMProvider, LLMFeatures, etc.) that enterprise cannot import.

    Used by get_available_models() for model mapping.

    Args:
        litellm_model: Model info dict from LiteLLM API

    Returns:
        LLMModel instance with all core type mappings

    Usage:
        from codemie.enterprise.litellm import map_litellm_to_llm_model

        llm_model = map_litellm_to_llm_model(raw_model_from_api)
    """
    from codemie.configs.llm_config import (
        LiteLLMRouterConfig,
        LLMFeatures,
        LLMModel,
        LLMProvider,
        ModelCategory,
        ModelSwitchyard,
    )

    model_name = litellm_model.get("model_name", "")
    model_info = litellm_model.get("model_info", {})
    litellm_params = litellm_model.get("litellm_params", {})

    # Map provider string to LLMProvider enum (core type)
    provider_str = model_info.get("litellm_provider", "")
    provider_map = {
        "openai": LLMProvider.AZURE_OPENAI,
        "azure": LLMProvider.AZURE_OPENAI,
        "bedrock": LLMProvider.AWS_BEDROCK,
        "bedrock_converse": LLMProvider.AWS_BEDROCK,
        "vertex_ai": LLMProvider.GOOGLE_VERTEX_AI,
        "anthropic": LLMProvider.ANTHROPIC,
        LLMProvider.VERTEX_AI_ANTHROPIC.value: LLMProvider.VERTEX_AI_ANTHROPIC,
    }
    provider = provider_map.get(provider_str, LLMProvider.AZURE_OPENAI)

    claude_family = _is_claude_family(provider_str, litellm_params, model_info)

    streaming = model_info.get("supports_native_streaming") is not False
    top_p_enabled = model_info.get("top_p") is not False

    # Extract supported OpenAI params for feature detection
    supported_params = model_info.get("supported_openai_params", [])

    # Build LLMFeatures (core type)
    features = LLMFeatures(
        streaming=streaming,
        tools=model_info.get("supports_function_calling", False),
        system_prompt=model_info.get("supports_system_messages", True),
        parallel_tool_calls="parallel_tool_calls" in supported_params,
        temperature=_supports_temperature(model_info, supported_params),
        max_tokens="max_tokens" in supported_params or "max_completion_tokens" in supported_params,
        top_p=top_p_enabled,
        effort=_effort_levels(
            model_info,
            claude_family=claude_family,
            gemini=_is_gemini_family(model_name, litellm_params, model_info),
        ),
    )

    cost = _parse_cost(model_info)

    # Extract default categories (core type)
    default_categories_raw = model_info.get("default_for_categories", [])
    default_for_categories = []

    for category in default_categories_raw:
        try:
            default_for_categories.append(ModelCategory(category))
        except ValueError:
            from codemie.configs import logger

            logger.warning(f"Unknown category '{category}' for model {model_name}")

    # Extract switchyard config, when the live proxy declares any for this model
    switchyard_raw = model_info.get("switchyard") or []
    switchyard: list[ModelSwitchyard] = []
    for raw_entry in switchyard_raw:
        try:
            switchyard.append(ModelSwitchyard(**raw_entry))
        except Exception as exc:
            # malformed data from the live proxy must not break the whole catalog fetch
            from codemie.configs import logger

            logger.warning(f"Invalid switchyard entry for model {model_name}: {exc}")

    # Extract the LiteLLM auto-router declaration, when the live proxy carries one for this model
    litellm_router_raw = model_info.get("litellm_router")
    litellm_router: LiteLLMRouterConfig | None = None
    if litellm_router_raw:
        try:
            litellm_router = LiteLLMRouterConfig(**litellm_router_raw)
        except Exception as exc:
            # malformed data from the live proxy must not break the whole catalog fetch
            from codemie.configs import logger

            logger.warning(f"Invalid litellm_router entry for model {model_name}: {exc}")

    stt_config = _parse_stt_config(model_info.get("stt_config"), model_name)

    # Extract model properties
    multimodal = model_info.get("supports_vision", False)
    enabled = model_info.get("enabled", True) is True
    supports_image_generation = model_info.get("supports_image_generation", False) is True
    react_agent = not model_info.get("supports_function_calling", False)
    label = model_info.get("label", model_info.get("id", model_name))
    forbidden_for_web = model_info.get("forbidden_for_web", False)
    api_version = litellm_params.get("api_version", None)
    max_input_tokens = model_info.get("max_input_tokens")
    max_output_tokens = model_info.get("max_output_tokens")

    # Return core LLMModel instance
    return LLMModel(
        base_name=model_name,
        deployment_name=model_name,
        label=label,
        multimodal=multimodal,
        react_agent=react_agent,
        enabled=enabled,
        supports_image_generation=supports_image_generation,
        provider=provider,
        features=features,
        default_for_categories=default_for_categories,
        cost=cost,
        default=ModelCategory.GLOBAL in default_for_categories if default_for_categories else False,
        forbidden_for_web=forbidden_for_web,
        api_version=api_version,
        max_input_tokens=max_input_tokens,
        max_output_tokens=max_output_tokens,
        claude_family=claude_family,
        switchyard=switchyard,
        litellm_router=litellm_router,
        stt_config=stt_config,
    )


_UNSUPPORTED_MODES = frozenset({"realtime"})


def get_model_type(litellm_model: dict[str, Any]) -> ModelType | None:
    """Return the ModelType of a raw LiteLLM model, or None for modes CodeMie cannot use (for example realtime)."""
    from codemie.configs import logger
    from codemie.configs.llm_config import ModelType

    mode_str = litellm_model.get("model_info", {}).get("mode", ModelType.CHAT.value)
    if mode_str in _UNSUPPORTED_MODES:
        logger.info(f"Skipping model {litellm_model.get('model_name')}: mode '{mode_str}' is not supported")
        return None
    try:
        return ModelType(mode_str)
    except ValueError:
        logger.warning(f"Unknown model mode '{mode_str}', defaulting to CHAT")
        return ModelType.CHAT


def _process_model_for_user(
    litellm_model: dict[str, Any], assignments: frozenset[str]
) -> tuple[LLMModel | None, ModelType | None]:
    """
    Process a single LiteLLM model and determine its type.

    Returns:
        Tuple of (mapped_model, model_type) where model_type is a ModelType, or None if filtered or unsupported
    """
    from codemie.configs import logger

    # CRITICAL FILTER: Only include models the user's key is assigned to
    model_name = litellm_model.get("model_name")
    if not is_model_assigned(model_name, assignments):
        logger.debug(f"Filtering out unassigned model: {model_name}")
        return None, None

    llm_model = map_litellm_to_llm_model(litellm_model)
    if not llm_model.enabled:
        return None, None

    return llm_model, get_model_type(litellm_model)


def get_user_allowed_models(
    user_id: str, user_applications: list[str], project_name: str | None = None
) -> LiteLLMModels | None:
    """
    Get models allowed for a user based on their personal LiteLLM integration.

    This function combines:
    - get_personal_litellm_credentials (depends on core SettingsService)
    - Enterprise service for fetching models
    - Core mapping for LLMModel conversion

    Uses the user's personal LiteLLM credentials only (the same rules as runtime resolution);
    project-scoped keys are never used here.
    Fetches models from LiteLLM and maps them to LLMModel objects.

    Args:
        user_id: User ID
        user_applications: Projects the user belongs to, checked when `project_name` is None
        project_name: Optional project being listed; when set, only this project (and global) is checked

    Returns:
        None when the user has no LiteLLM integration (callers apply their defaults).
        Otherwise LiteLLMModels with the models the user's key may use. It is empty, never None,
        when the lookup failed or nothing is assigned, so a user is not shown the
        full catalog by mistake.

    Usage:
        from codemie.enterprise.litellm import get_user_allowed_models

        models = get_user_allowed_models(user.id, user.project_names)
        if models:
            chat_models = models.chat_models
            embedding_models = models.embedding_models
    """
    from codemie.configs import logger
    from codemie.configs.llm_config import LiteLLMModels, ModelType

    # Import from same module to avoid circular imports
    from .credentials import get_personal_litellm_credentials

    # Get LiteLLM credentials for user (core-dependent)
    litellm_credentials = get_personal_litellm_credentials(
        user_id, user_applications=user_applications, project_name=project_name
    )

    if not litellm_credentials:
        logger.info(f"No LiteLLM integration for user {user_id}")
        return None

    empty_result = LiteLLMModels(chat_models=[], embedding_models=[])

    raw_models = get_cached_litellm_models(user_id=user_id, api_key=litellm_credentials.api_key)
    if raw_models is None:
        logger.warning(f"Could not fetch LiteLLM models for user {user_id}; returning no models")
        return empty_result

    assignments = get_user_model_assignments(user_id=user_id, api_key=litellm_credentials.api_key)
    if assignments is None:
        logger.warning(f"Could not fetch LiteLLM model assignments for user {user_id}; returning no models")
        return empty_result

    logger.debug(f"User {user_id} key restricted to {len(assignments)} model entries (0 = unrestricted)")

    # Map to LLMModel objects and deduplicate
    chat_models = {}
    embedding_models = {}
    audio_transcription_models = {}
    buckets = {
        ModelType.CHAT: chat_models,
        ModelType.EMBEDDING: embedding_models,
        ModelType.AUDIO_TRANSCRIPTION: audio_transcription_models,
    }

    for litellm_model in raw_models:
        if not isinstance(litellm_model, dict):
            logger.warning(f"Skipping malformed LiteLLM model entry of type {type(litellm_model).__name__}")
            continue
        try:
            llm_model, model_type = _process_model_for_user(litellm_model, assignments)
            if llm_model is None:
                continue

            if model_type is not None:
                buckets[model_type][llm_model.base_name] = llm_model

        except Exception as e:  # malformed data from the live proxy must not break the whole catalog fetch
            logger.error(f"Error mapping model {litellm_model.get('model_name')}: {e}")
            continue

    litellm_models = LiteLLMModels(
        chat_models=list(chat_models.values()),
        embedding_models=list(embedding_models.values()),
        audio_transcription_models=list(audio_transcription_models.values()),
    )

    logger.info(
        f"Fetched {len(litellm_models.chat_models)} chat models, "
        f"{len(litellm_models.embedding_models)} embedding models and "
        f"{len(litellm_models.audio_transcription_models)} audio transcription models for user {user_id}"
    )

    return litellm_models
