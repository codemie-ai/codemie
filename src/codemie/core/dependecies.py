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

import boto3
import contextvars
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from botocore.config import Config
from langchain_core.vectorstores import VectorStoreRetriever
from langchain_elasticsearch import ElasticsearchStore
from langchain_openai import AzureChatOpenAI
from langchain_openai import AzureOpenAIEmbeddings
from openai.lib.azure import AzureOpenAI
from typing import Optional, Any, TypeVar

from codemie.agents.callbacks.tokens_callback import TokensCalculationCallback
from codemie.clients.elasticsearch import ElasticSearchClient
from codemie.configs import config, logger
from codemie.configs.llm_config import LLMProvider, LLMModel
from codemie.configs.logger import current_username, logging_user_id
from codemie.core.constants import (
    DEFAULT_MAX_OUTPUT_TOKENS_4K,
    DEFAULT_MAX_OUTPUT_TOKENS_8K,
    DatasourceTypes,
    HEADER_CODEMIE_VERSION,
    HEADER_CODEMIE_TAGGING_PROJECT,
)
from codemie.core.direct_provider_guard import guard_direct_provider, native_embeddings_allowed_in_strict
from codemie.core.models import ElasticSearchKwargs, GitRepo, SVNRepo, CodeFields, Application
from codemie.core.prompt_caching import enable_prompt_caching, should_cache_prompts
from codemie.service.llm.model_availability_service import ModelAvailabilityService, ProjectModelPolicy
from codemie.rest_api.models.settings import DialCredentials, LiteLLMContext
from codemie.service.llm_service.llm_service import llm_service, LLMService

T = TypeVar("T")


def get_embeddings_model(
    embedding_model: str | None = None,
    request_id: Optional[str] = None,
) -> Any:
    """Return an embeddings model instance for the given embedding model name.

    Routing rules:
    - Try LiteLLM if enterprise is available and enabled
    - If provider is Google Vertex AI, return VertexAIEmbeddings.
    - If provider is AWS Bedrock, return BedrockEmbeddings.
    - Otherwise, default to AzureOpenAIEmbeddings.
    """
    # Resolved lazily rather than as a default argument: default_embedding_model reads the embedding
    # catalog, which is database-backed, and a default argument would run that query at import time.
    if embedding_model is None:
        embedding_model = llm_service.default_embedding_model
    from codemie.enterprise.litellm import get_litellm_embedding_model

    llm_model_details = llm_service.get_model_details(embedding_model)

    # Try LiteLLM path (abstracted - returns None if not available)
    context = litellm_context.get(None)
    username = _resolve_username(current_username.get())
    user_id = logging_user_id.get(None)

    litellm_embeddings = get_litellm_embedding_model(
        embedding_model=embedding_model,
        llm_model_details=llm_model_details,
        litellm_context=context,
        username=username,
        user_id=user_id,
        request_id=request_id,
    )

    if litellm_embeddings:
        logger.debug(f"Init embeddings via LiteLLM proxy. Model={embedding_model}. Details={llm_model_details}")
        return litellm_embeddings

    provider = llm_model_details.provider
    guard_direct_provider(
        "embeddings",
        getattr(provider, "value", provider),
        embedding_model,
        opt_out=native_embeddings_allowed_in_strict(),
    )
    logger.debug(f"Init embeddings. Model={embedding_model}. Provider={provider}. Details={llm_model_details}")

    if provider == LLMProvider.GOOGLE_VERTEX_AI:
        from langchain_google_vertexai import VertexAIEmbeddings

        return VertexAIEmbeddings(
            project=config.GOOGLE_PROJECT_ID,
            location=config.GOOGLE_VERTEXAI_REGION,
            model_name=embedding_model,
            max_retries=10,
        )
    elif provider == LLMProvider.AWS_BEDROCK:
        from langchain_aws import BedrockEmbeddings

        return BedrockEmbeddings(client=get_bedrock_runtime_client(), model_id=embedding_model)
    else:
        logger.debug(f"Init embeddings with AzureOpenAIEmbeddings. ModelName={embedding_model}")
        return AzureOpenAIEmbeddings(
            api_key=config.AZURE_OPENAI_API_KEY,
            azure_endpoint=config.AZURE_OPENAI_URL,
            deployment=embedding_model,
            model=embedding_model,
            tiktoken_model_name=LLMService.BASE_NAME_GPT_41_MINI,
            openai_api_type=config.OPENAI_API_TYPE,
            openai_api_version=llm_model_details.api_version or config.OPENAI_API_VERSION,
            max_retries=10,
            request_timeout=config.DATASOURCE_REQUEST_TIMEOUT_SECONDS,
            show_progress_bar=True,
            check_embedding_ctx_length=False,
        )


def get_elasticsearch(index_name, embeddings_model: str | None = None) -> ElasticsearchStore:
    elastic_client = ElasticSearchClient.get_client()
    # get_embeddings_model resolves None to the default itself, so no import-time query is needed here.
    embeddings = get_embeddings_model(embeddings_model)

    return ElasticsearchStore(
        client=elastic_client,
        index_name=index_name,
        embedding=embeddings,
        custom_index_settings={
            "number_of_replicas": config.ELASTIC_DATASOURCE_REPLICAS,
        },
    )


""" Context var to hold current LLM credentials """
dial_credentials = contextvars.ContextVar("llm_creds")
litellm_context = contextvars.ContextVar("litellm_context")
disable_prompt_cache = contextvars.ContextVar("disable_prompt_cache", default=False)


def set_dial_credentials(creds: DialCredentials | None):
    """Set LLM credentials for current context"""
    if creds:
        dial_credentials.set(creds)


def set_litellm_context(context: LiteLLMContext | None):
    """Set LLM credentials for current context"""
    if context:
        litellm_context.set(context)


@contextmanager
def scoped_llm_context() -> Iterator[None]:
    """Undo LLM attribution and credentials set inside the block once it exits.

    A nested asset (sub-assistant prebuild, workflow node) sets its own context; without this the caller's
    later model builds and metrics would be charged by the nested asset's attribution (EPMCDME-16625).
    """
    # A copy, because model construction updates the context in place (_record_direct_budget_attribution).
    parent = litellm_context.get(None)
    litellm_token = litellm_context.set(parent.model_copy() if parent is not None else None)
    dial_token = dial_credentials.set(dial_credentials.get(None))
    try:
        yield
    finally:
        dial_credentials.reset(dial_token)
        litellm_context.reset(litellm_token)


@dataclass(frozen=True, slots=True)
class BuiltPayer:
    """The payer one model's construction recorded, restored when that model is the one called (EPMCDME-16625).

    A routed chat builds every candidate up front and each build records its own payer. Analytics must name the
    payer of the candidate that actually runs, not of the one built last.
    """

    request: tuple
    current_project: str | None
    budget_fallback_from: str | None
    budget_fallback_kind: str | None
    budget_funding_unknown: bool


def _request_of(context: LiteLLMContext) -> tuple:
    return context.principal_email, context.routing_project, tuple(context.budget_candidates or ())


def build_with_payer(build: Callable[[], T]) -> tuple[T, BuiltPayer | None]:
    """Build one model in its own copy of the context and return the payer that build recorded, if any.

    The copy starts with no recorded outcome, so a build that records none (own credentials) is not credited with
    an earlier build's payer. The caller's context is left as it was.
    """
    parent = litellm_context.get(None)
    scoped = parent.model_copy(update={"budget_outcome_built": False}) if parent is not None else None
    token = litellm_context.set(scoped)
    try:
        model = build()
        context = litellm_context.get(None)
        if context is None or not context.budget_outcome_built:
            return model, None
        return model, BuiltPayer(
            request=_request_of(context),
            current_project=context.current_project,
            budget_fallback_from=context.budget_fallback_from,
            budget_fallback_kind=context.budget_fallback_kind,
            budget_funding_unknown=context.budget_funding_unknown,
        )
    finally:
        litellm_context.reset(token)


def restore_built_payer(payer: BuiltPayer | None) -> None:
    """Make the current context name *payer* when it describes the same request; otherwise leave it as it is."""
    context = litellm_context.get(None)
    if payer is None or context is None or _request_of(context) != payer.request:
        return
    context.current_project = payer.current_project
    context.budget_fallback_from = payer.budget_fallback_from
    context.budget_fallback_kind = payer.budget_fallback_kind
    context.budget_funding_unknown = payer.budget_funding_unknown
    context.budget_outcome_built = True


def get_current_project(fallback: str | None = None) -> str:
    """Get the project metrics report from the current LiteLLM context (`LiteLLMContext.reported_project`).

    Falls back to *fallback* when no context has been set yet.
    """
    ctx = litellm_context.get(None)
    return (ctx.reported_project if ctx else None) or fallback or ""


def get_billing_project() -> str:
    """The project charged for the request, or the personal project when the personal budget pays."""
    ctx = litellm_context.get(None)
    return (ctx.current_project if ctx else None) or ""


def get_budget_fallback_from() -> str | None:
    """Project whose budget was expected but that fell back to personal/default for this request."""
    ctx = litellm_context.get(None)
    return ctx.budget_fallback_from if ctx else None


def get_budget_fallback_kind() -> str | None:
    """Where a fallen-back request was charged: 'default_project' or 'personal' (EPMCDME-16625)."""
    ctx = litellm_context.get(None)
    return ctx.budget_fallback_kind if ctx else None


def get_budget_funding_unknown() -> bool:
    """Whether a funded check failed when this request's payer was decided (EPMCDME-16625 final review AR-2)."""
    ctx = litellm_context.get(None)
    return bool(ctx and ctx.budget_funding_unknown)


def get_project_for_metric() -> str:
    """Return project for metric attribution. Falls back to username when project is unknown."""
    project = get_current_project()
    if project:
        return project
    return current_username.get("-")


def set_disable_prompt_cache(disable: bool):
    """Set prompt cache control flag for current context"""
    disable_prompt_cache.set(disable)


def get_disable_prompt_cache() -> bool:
    """Get prompt cache control flag from current context"""
    return disable_prompt_cache.get(False)


def get_bedrock_runtime_client():
    """
    This function will return bedrock runtime client.
    Uses dedicated AWS_BEDROCK_REGION if provided to avoid dependency on AWS_DEFAULT_REGION.
    """
    region_kwargs = {}
    region = getattr(config, 'AWS_BEDROCK_REGION', '').strip()
    if region:
        region_kwargs['region_name'] = region

    bedrock_runtime_client = boto3.client(
        "bedrock-runtime",
        **region_kwargs,
        config=Config(
            retries={
                "max_attempts": config.AWS_BEDROCK_MAX_RETRIES,
            },
            read_timeout=config.AWS_BEDROCK_READ_TIMEOUT,
        ),
    )

    return bedrock_runtime_client


def _should_wrap_llm_client(llm_model_details: LLMModel, llm: Any) -> bool:
    """
    Determine if LLM client should be wrapped for logging.

    Args:
        llm_model_details: Model configuration details
        llm: The LLM instance to check

    Returns:
        True if client should be wrapped, False otherwise
    """
    if llm_model_details.provider == LLMProvider.ANTHROPIC:
        return False
    if llm_model_details.provider in (LLMProvider.GOOGLE_VERTEX_AI, LLMProvider.VERTEX_AI_ANTHROPIC):
        return False
    return not (hasattr(llm, 'model_name') and llm.model_name)


def _resolve_username(username: str | None) -> str | None:
    """LiteLLM personal customer id for this request: the username, as budget provisioning and the CLI use.

    A caller that still logs the current user's email is mapped to their username, so both mean the same personal
    budget (EPMCDME-16625 D9). Other identities are kept as given.
    """
    from codemie.rest_api.security.user_context import get_current_user

    current_user = get_current_user()
    if not username or username in ("-", "unknown"):
        if current_user:
            return current_user.username or current_user.email or None
        return username

    email = getattr(current_user, "email", None) if current_user else None
    current_username = getattr(current_user, "username", None) if current_user else None
    if current_username and email and username.casefold() == email.casefold():
        return current_username
    return username


def enforce_allowed_model(
    requested_model: str,
    project: Application | None = None,
    user_id: str | None = None,
) -> str:
    """Enforce model constraints for the project and, when known, the user. Return the model to use.

    The user's model override comes first: once the user has one for this project it is their whole
    model set, so a model it grants is kept even when the project whitelist excludes it.

    Otherwise, if project has allowed_models configured, enforce the constraint:
     - Return the model if not blank and in the whitelist
     - Return the project default otherwise
     - Hardened: fallback to first allowed model if default is missing

    Backward compatible: if project is None or has no whitelist, return requestedModel unchanged.
    """
    if project is not None and user_id:
        override_model = ModelAvailabilityService.resolve_user_override_model(requested_model, user_id, project.id)
        if override_model:
            return override_model
    policy = ProjectModelPolicy.for_project(project)
    return policy.choose([requested_model], context="enforce_allowed_model") or ""


def _resolve_chat_model_details(
    llm_model: str | None,
    project: Application | None,
    fallback_to_default: bool,
) -> tuple[str, LLMModel]:
    """Resolve the lazy default and keep the model name aligned with any fallback."""
    # Resolve at call time: the database-backed catalog must not be read during module import.
    if llm_model is None:
        llm_model = llm_service.default_llm_model
    llm_model_details = llm_service.get_model_details(
        llm_model, project=project, fallback_to_default=fallback_to_default
    )
    if llm_model not in (llm_model_details.base_name, llm_model_details.deployment_name):
        llm_model = llm_model_details.base_name
    return llm_model, llm_model_details


def get_llm_by_credentials(  # noqa: PLR0913 - effort joins a signature that was already over the limit
    llm_model: str | None = None,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    streaming: bool = True,
    request_id: Optional[str] = None,
    project: Optional[Application] = None,
    fallback_to_default: bool = False,
    effort: str | None = None,
):
    user_id = logging_user_id.get(None)
    # Enforce project-level and user-level model restrictions before any provider calls
    llm_model = enforce_allowed_model(llm_model, project, user_id)
    from codemie.enterprise.litellm import get_litellm_chat_model

    llm_model, llm_model_details = _resolve_chat_model_details(llm_model, project, fallback_to_default)

    context = litellm_context.get(None)
    username = _resolve_username(current_username.get())

    # `request_id` reaches a header for the first time here. It was previously consumed only to
    # build the token callback below, so no per-request value ever left this function - which is
    # why delivering it widens this call and the two beneath it.
    litellm_llm = get_litellm_chat_model(
        llm_model_details=llm_model_details,
        litellm_context=context,
        username=username,
        user_id=user_id,
        temperature=temperature,
        top_p=top_p,
        streaming=streaming,
        request_id=request_id,
        effort=effort,
    )

    if litellm_llm:
        llm = litellm_llm
        is_using_litellm = True
    else:
        provider = llm_model_details.provider
        guard_direct_provider("chat", getattr(provider, "value", provider), llm_model_details.base_name)
        llm = get_llm_by_credentials_raw(llm_model_details.base_name, temperature, top_p, streaming, effort=effort)
        is_using_litellm = False

    if _should_wrap_llm_client(llm_model_details, llm):
        llm.client = LLMClientWrapper(llm.client)

    if request_id:
        llm.callbacks = [TokensCalculationCallback(request_id=request_id, llm_model=llm_model)]

    if should_cache_prompts(
        llm_model_details, uses_litellm=is_using_litellm, disabled_for_request=get_disable_prompt_cache()
    ):
        enable_prompt_caching(llm, uses_litellm=is_using_litellm)
        logger.debug(f"Prompt caching enabled for model={llm_model}")
    return llm


class LLMClientWrapper:
    def __init__(self, wrapped_class):
        self.wrapped_class = wrapped_class

    def __getattr__(self, attr):
        original_func = getattr(self.wrapped_class, attr)

        def wrapper(*args, **kwargs):
            try:
                if 'body' in kwargs:
                    logger.debug(f"Call LLM with the following body:\n{kwargs['body']}")
                else:
                    logger.debug(f"Call LLM with the following body:\n{json.dumps(kwargs)}")
            except Exception as e:
                logger.warning(f"Exception has been occurred during the logging request to LLM: \n{str(e)}")
            return original_func(*args, **kwargs)

        return wrapper


def filter_params(base_args, optional_args, llm_model_details):
    # Filter parameters based on LLMModel features
    if llm_model_details.features.temperature is False:
        base_args.pop('temperature', None)
        optional_args.pop('temperature', None)
    if llm_model_details.features.parallel_tool_calls is False:
        base_args['disabled_params'] = {"parallel_tool_calls": None}
    if llm_model_details.features.streaming is False:
        base_args['streaming'] = False
        base_args['disable_streaming'] = True
        if 'stream_usage' in base_args:
            base_args.pop('stream_usage')
    if llm_model_details.features.max_tokens is False:
        base_args['max_tokens'] = None
    if llm_model_details.features.top_p is False:
        base_args['top_p'] = None
    return {**base_args, **optional_args}


def _build_codemie_tagging_headers() -> dict[str, str]:
    headers: dict[str, str] = {HEADER_CODEMIE_VERSION: config.APP_VERSION}
    project = get_billing_project()
    if project:
        headers[HEADER_CODEMIE_TAGGING_PROJECT] = project
    return headers


def format_headers_for_openai_api(default_headers: dict) -> None:
    """Modifies the default_headers in-place: If the key is "anthropic_beta", its value is JSON-encoded."""
    for key in default_headers:
        if key == "anthropic_beta":
            default_headers[key] = json.dumps(default_headers[key])


def _reasoning_effort_kwargs(effort: str | None, llm_model_details: LLMModel) -> dict[str, str]:
    """Every effort model takes a clamped reasoning_effort; Claude and Gemini are capped for DIAL's adapters."""
    from codemie.configs.llm_effort import openai_reasoning_effort_kwargs

    return openai_reasoning_effort_kwargs(
        effort,
        llm_model_details.features.effort,
        cap_at_dial_adapter_levels=bool(
            llm_service.is_claude_models(llm_model_details.base_name)
            or llm_service.is_gemini_models(llm_model_details.base_name)
        ),
    )


def get_llm_by_credentials_raw(
    llm_model: str | None = None,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    streaming: bool = True,
    effort: str | None = None,
):
    """Get LLM instance based on current context credentials"""
    # Resolved lazily rather than as a default argument: default_llm_model reads the model catalog,
    # which is database-backed, and a default argument would run that query at module-import time.
    if llm_model is None:
        llm_model = llm_service.default_llm_model
    creds = dial_credentials.get(None)
    llm_model_details = llm_service.get_model_details(llm_model)
    logger.debug(f"Init llm. Model Details={llm_model_details}")

    if not creds:
        providers = {
            LLMProvider.GOOGLE_VERTEX_AI: get_vertex_llm,
            LLMProvider.AWS_BEDROCK: get_bedrock_llm,
            LLMProvider.ANTHROPIC: get_anthropic_llm,
        }
        llm_factory = providers.get(llm_model_details.provider)
        if llm_factory:
            llm = llm_factory(
                llm_model_details=llm_model_details,
                temperature=temperature,
                top_p=top_p,
                streaming=streaming,
                effort=effort,
            )
            if llm:
                return llm

    # Merge static config headers with dynamic headers
    merged_headers = _build_codemie_tagging_headers()
    if llm_model_details.configuration and llm_model_details.configuration.client_headers:
        merged_headers.update(llm_model_details.configuration.client_headers)

    # Resolve api_version: per-request creds > model-level config > global config
    resolved_api_version = creds.api_version if creds else (llm_model_details.api_version or config.OPENAI_API_VERSION)

    optional_args = {k: v for k, v in {}.items() if v is not None}
    base_args = {
        'azure_endpoint': creds.url if creds else config.AZURE_OPENAI_URL,
        'openai_api_version': resolved_api_version,
        'openai_api_key': creds.api_key if creds else config.AZURE_OPENAI_API_KEY,
        'openai_api_type': config.OPENAI_API_TYPE,
        'deployment_name': llm_model_details.deployment_name,
        'model_name': llm_model_details.base_name,
        'streaming': streaming,
        'max_retries': config.AZURE_OPENAI_MAX_RETRIES,
        'max_tokens': llm_model_details.max_output_tokens or DEFAULT_MAX_OUTPUT_TOKENS_4K,
    }

    base_args.update(_reasoning_effort_kwargs(effort, llm_model_details))

    # Add custom headers if any exist
    if merged_headers:
        format_headers_for_openai_api(merged_headers)
        base_args['default_headers'] = merged_headers

    return AzureChatOpenAI(**filter_params(base_args, optional_args, llm_model_details))


def _temperature_allowed(temperature: Optional[float], llm_model_details: LLMModel) -> bool:
    """True when temperature should be sent: it is set and the model has not opted out via features."""
    return temperature is not None and llm_model_details.features.temperature is not False


# Gemini effort maps to a thinking_budget on ChatVertexAI. The Vertex-hosted Claude branch is unchanged:
# no such model exists in the catalog, so effort is never forwarded to ChatAnthropicVertex.
def get_vertex_llm(
    llm_model_details: LLMModel,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    streaming: bool = True,
    effort: str | None = None,
):
    # Merge static config headers with dynamic headers
    merged_headers = _build_codemie_tagging_headers()
    if llm_model_details.configuration and llm_model_details.configuration.client_headers:
        merged_headers.update(llm_model_details.configuration.client_headers)

    base_args = {
        'project': config.GOOGLE_PROJECT_ID,
        'location': config.GOOGLE_VERTEXAI_REGION,
        'model_name': llm_model_details.deployment_name,
        'streaming': streaming,
        'max_retries': config.GOOGLE_VERTEXAI_MAX_RETRIES,
        'max_tokens': llm_model_details.max_output_tokens or DEFAULT_MAX_OUTPUT_TOKENS_8K,
        'top_p': top_p,
    }
    if _temperature_allowed(temperature, llm_model_details):
        base_args['temperature'] = temperature

    # Add headers to client_options if they exist
    if merged_headers:
        base_args['client_options'] = {"additional_headers": merged_headers}

    # Deferred to the first Vertex AI model construction: importing
    # langchain_google_vertexai costs ~400 MB RSS and several seconds per process.
    from codemie.agents.tools.schema_compatibility import patch_langchain_google_vertexai_schema

    patch_langchain_google_vertexai_schema()
    if llm_service.is_gemini_models(llm_model_details.base_name):
        from langchain_google_vertexai import ChatVertexAI
        from codemie.configs.llm_effort import gemini_thinking_kwargs

        base_args.update(gemini_thinking_kwargs(effort, llm_model_details.features.effort))
        return ChatVertexAI(**base_args)
    elif llm_service.is_claude_models(llm_model_details.base_name):
        from langchain_google_vertexai.model_garden import ChatAnthropicVertex

        base_args["location"] = config.GOOGLE_CLAUDE_VERTEXAI_REGION
        return ChatAnthropicVertex(**base_args)


def get_bedrock_llm(
    llm_model_details: LLMModel,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    streaming: bool = True,
    effort: str | None = None,
):
    from codemie.configs.llm_effort import bedrock_request_fields_with_effort
    from codemie.core.prompt_caching_bedrock import PromptCachingChatBedrockConverse

    # Merge static config headers with dynamic headers
    merged_headers = {}
    if llm_model_details.configuration and llm_model_details.configuration.client_headers:
        merged_headers.update(llm_model_details.configuration.client_headers)

    merged_headers = bedrock_request_fields_with_effort(merged_headers, effort, llm_model_details.features.effort)

    disabled_streaming = not streaming or not llm_model_details.features.streaming
    kwargs: dict[str, Any] = {
        'client': get_bedrock_runtime_client(),
        'model': llm_model_details.deployment_name,
        'max_tokens': llm_model_details.max_output_tokens or DEFAULT_MAX_OUTPUT_TOKENS_8K,
        'disable_streaming': disabled_streaming,
        'additional_model_request_fields': merged_headers if merged_headers else None,
    }
    if _temperature_allowed(temperature, llm_model_details):
        kwargs['temperature'] = temperature
    if top_p is not None and llm_model_details.features.top_p is not False:
        kwargs['top_p'] = top_p
    return PromptCachingChatBedrockConverse(**kwargs)


def get_anthropic_llm(
    llm_model_details: LLMModel,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    streaming: bool = True,
    effort: str | None = None,
):
    from langchain_anthropic import ChatAnthropic
    from codemie.configs.llm_effort import anthropic_effort_kwargs

    # Merge static config headers with dynamic headers
    merged_headers = _build_codemie_tagging_headers()
    if llm_model_details.configuration and llm_model_details.configuration.client_headers:
        merged_headers.update(llm_model_details.configuration.client_headers)

    model_kwargs = {"extra_headers": merged_headers}
    kwargs: dict[str, Any] = {
        'model': llm_model_details.deployment_name,
        'top_p': top_p,
        'max_tokens': llm_model_details.max_output_tokens or DEFAULT_MAX_OUTPUT_TOKENS_8K,
        'max_retries': config.ANTHROPIC_MAX_RETRIES,
        'streaming': streaming,
        'model_kwargs': model_kwargs,
    }
    if _temperature_allowed(temperature, llm_model_details):
        kwargs['temperature'] = temperature
    kwargs.update(anthropic_effort_kwargs(effort, llm_model_details.features.effort))
    return ChatAnthropic(**kwargs)


def get_elasticsearch_retriever(
    index_name: str, top_k: int = 10, embeddings_model: str | None = None
) -> VectorStoreRetriever:
    # get_elasticsearch resolves None to the default itself, so no import-time query is needed here.
    elastic_search = get_elasticsearch(index_name, embeddings_model)
    search_kwargs = ElasticSearchKwargs(k=top_k).model_dump()

    return elastic_search.as_retriever(search_kwargs=search_kwargs)


def get_indexed_repo(code_field: CodeFields) -> GitRepo | SVNRepo:
    if code_field.repo_type == DatasourceTypes.SVN:
        repo_id = SVNRepo.identifier_from_fields(
            app_id=code_field.app_name, name=code_field.repo_name, index_type=code_field.index_type
        )
        repo = SVNRepo.find_by_id(repo_id)
    else:
        repo_id = GitRepo.identifier_from_fields(
            app_id=code_field.app_name, name=code_field.repo_name, index_type=code_field.index_type
        )
        repo = GitRepo.find_by_id(repo_id)
    if repo:
        return repo
    raise KeyError(f"No repository found for {code_field.app_name}/{code_field.repo_name}")


def get_git_repo_retriever(code_field: CodeFields, top_k: int = 10) -> VectorStoreRetriever:
    indexed_repo = get_indexed_repo(code_field)
    repo = get_repo_from_fields(code_field)
    embeddings_model = llm_service.get_embedding_deployment_name(repo.embeddings_model)
    return get_elasticsearch_retriever(indexed_repo.get_identifier(), top_k, embeddings_model)


def get_stt_openai_client():
    # Guarded here, not only in the caller, so a new caller of this factory is refused in strict mode too.
    guard_direct_provider("stt", "azure_openai", config.STT_MODEL_NAME)
    return AzureOpenAI(
        api_version=config.OPENAI_API_VERSION,
        azure_endpoint=config.STT_API_URL,
        api_key=config.STT_API_KEY,
        azure_deployment=config.STT_API_DEPLOYMENT_NAME,
    )


def get_repo_from_fields(code_fields: CodeFields):
    application = Application.get_by_id(code_fields.app_name)
    if code_fields.repo_type == DatasourceTypes.SVN:
        repos = SVNRepo.get_by_app_id(app_id=application.name)
    else:
        repos = GitRepo.get_by_app_id(app_id=application.name)
    try:
        return next(
            repo for repo in repos if repo.name == code_fields.repo_name and repo.index_type == code_fields.index_type
        )
    except StopIteration:
        logger.error(f"Repository [{code_fields.repo_name}] not found")
