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

"""Guard for direct provider fallbacks (EPMCDME-18314).

Every place that would build a direct provider client (Azure OpenAI, Anthropic, ...) instead of going
through the managed LiteLLM route calls :func:`guard_direct_provider` first. In strict proxy mode the
call raises :class:`DirectProviderDisabledError` (503); otherwise it logs one structured warning.

Config-only on purpose: core must not import the enterprise package for this.
See ``.ai-run/guides/integration/direct-provider-access.md``.
"""

from __future__ import annotations

from codemie.configs import config, logger
from codemie.core.exceptions import DirectProviderDisabledError


def is_strict_proxy_mode() -> bool:
    """True when LLM_PROXY_STRICT, LLM_PROXY_ENABLED and LLM_PROXY_MODE=lite_llm are all set."""
    return bool(config.LLM_PROXY_STRICT and config.LLM_PROXY_ENABLED and config.LLM_PROXY_MODE == "lite_llm")


def guard_direct_provider(purpose: str, provider: str | None, model: str | None, *, opt_out: bool = False) -> None:
    """Refuse a direct provider fallback in strict mode, otherwise log it.

    Args:
        purpose: What the client is for: ``chat``, ``embeddings``, ``stt`` or ``image_generation``.
        provider: Provider name of the direct client, never a URL or key.
        model: Model name, never a URL or key.
        opt_out: An approved exception that is allowed even in strict mode (native embeddings with
            ``LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS``). It is still logged.

    Raises:
        DirectProviderDisabledError: in strict mode without an opt-out.
    """
    strict = is_strict_proxy_mode()
    if strict and not opt_out:
        raise DirectProviderDisabledError(purpose, model)
    logger.warning(
        f"Direct provider fallback: purpose={purpose}, provider={provider}, model={model}, strict={strict}",
        extra={"purpose": purpose, "provider": provider, "model": model, "strict": strict},
    )


class StrictModeConfigError(RuntimeError):
    """LLM_PROXY_STRICT is set together with settings that would leave it without effect or break a flow."""


def native_embeddings_allowed_in_strict() -> bool:
    """True when native embeddings are both selected and approved for strict mode.

    LLM_PROXY_EMBEDDINGS_DISABLED alone only picks the route; strict mode also needs the separate,
    default-off approval LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS.
    """
    return bool(config.LLM_PROXY_EMBEDDINGS_DISABLED and config.LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS)


def check_strict_mode_config() -> None:
    """Refuse to start when LLM_PROXY_STRICT is requested with settings that conflict with it.

    Does nothing when LLM_PROXY_STRICT is off, so deployments without strict mode keep their behaviour.

    Raises:
        StrictModeConfigError: strict mode is set but LiteLLM is not the active proxy, or native
            embeddings are selected without the strict-mode approval.
    """
    if not config.LLM_PROXY_STRICT:
        return
    if not is_strict_proxy_mode():
        raise StrictModeConfigError(
            "LLM_PROXY_STRICT=true needs LLM_PROXY_ENABLED=true and LLM_PROXY_MODE=lite_llm "
            f"(now LLM_PROXY_ENABLED={config.LLM_PROXY_ENABLED}, LLM_PROXY_MODE={config.LLM_PROXY_MODE}). "
            "Fix the proxy settings or set LLM_PROXY_STRICT=false."
        )
    if config.LLM_PROXY_EMBEDDINGS_DISABLED and not config.LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS:
        raise StrictModeConfigError(
            "LLM_PROXY_STRICT=true with LLM_PROXY_EMBEDDINGS_DISABLED=true would refuse every embeddings "
            "call. Route embeddings through LiteLLM (LLM_PROXY_EMBEDDINGS_DISABLED=false) or, with an "
            "approved exception, set LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS=true."
        )
    if config.LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS:
        logger.warning("Strict proxy mode: native embeddings are allowed by LLM_PROXY_STRICT_ALLOW_NATIVE_EMBEDDINGS")
