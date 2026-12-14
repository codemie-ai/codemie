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

"""LiteLLM route parameters for image generation calls (EPMCDME-18314)."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple

from .llm_factory import _configure_direct_runtime_overrides, _generate_litellm_headers, _spend_attribution_values
from codemie.service.spend.spend_logs_metadata import spend_logs_metadata_header

if TYPE_CHECKING:
    from codemie.configs.llm_config import LLMModel
    from codemie.rest_api.models.settings import LiteLLMContext, LiteLLMCredentials


class LiteLLMImageParams(NamedTuple):
    api_base: str
    api_key: str
    headers: dict[str, str]
    # Spend-logs metadata header with a fresh run id, built once per image call (not per tool build),
    # so two images in one assistant turn count as two requests. SDK retries of one call share it.
    request_headers: Callable[[], dict[str, str]] | None = None


def get_litellm_image_params(
    llm_model_details: LLMModel,
    litellm_context: LiteLLMContext | None,
    username: str | None,
    user_id: str | None = None,
) -> LiteLLMImageParams | None:
    """Endpoint, key and headers for an image call through the LiteLLM proxy.

    Mirrors get_litellm_stt_client: the user's LiteLLM key (or the app key), tagging headers,
    budget attribution and the spend-logs metadata header. The image tool builds its own
    AzureOpenAI-compatible client from these. Returns None when LiteLLM is not the active proxy or
    LITE_LLM_URL is not set.
    """
    # Imported here like get_litellm_stt_client: this package reads config lazily.
    from .dependencies import is_litellm_enabled  # noqa: PLC0415
    from codemie.configs import config  # noqa: PLC0415
    from codemie.core.constants import LLMProxyMode  # noqa: PLC0415

    if not is_litellm_enabled() or LLMProxyMode.lite_llm != config.LLM_PROXY_MODE or not config.LITE_LLM_URL:
        return None

    creds: LiteLLMCredentials | None = litellm_context.credentials if litellm_context else None
    merged_headers = _generate_litellm_headers(llm_model_details, litellm_context)
    request_params: dict[str, Any] = {
        "openai_api_key": creds.api_key if creds and creds.api_key else config.LITE_LLM_APP_KEY,
        "azure_endpoint": config.LITE_LLM_URL,
    }
    resolved_category = _configure_direct_runtime_overrides(
        llm_model_details=llm_model_details,
        litellm_context=litellm_context,
        username=username,
        user_id=user_id,
        creds=creds,
        merged_headers=merged_headers,
        request_params=request_params,
    )

    attribution = _spend_attribution_values(
        request_id=None,
        user_id=user_id,
        category=resolved_category,
        litellm_context=litellm_context,
        username=username,
    )

    def request_headers() -> dict[str, str]:
        return spend_logs_metadata_header(**attribution, run_id=str(uuid.uuid4()))

    return LiteLLMImageParams(
        api_base=request_params["azure_endpoint"],
        api_key=request_params["openai_api_key"],
        headers=merged_headers,
        request_headers=request_headers,
    )
