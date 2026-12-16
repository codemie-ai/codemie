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

from __future__ import annotations

import asyncio
import base64
import contextvars
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import httpx

from codemie.configs.config import config
from codemie.configs.logger import logger
from codemie.rest_api.security.user_context import get_current_user
from codemie.service.security.jwt_utils import parse_jwt_exp
from codemie.service.security.thread_safe_ttl_cache import ThreadSafeTTLCache
from codemie.service.security.token_providers.base_provider import TokenProviderException


class OIDCTokenExchangeService:
    """
    Singleton service for OIDC token exchange (RFC 8693).

    Exchanges a user's IdP token for a service-specific access token scoped
    to a given audience, using Keycloak's token exchange endpoint.

    The exchange is performed only when:
    - The MCP server configuration has an ``audience`` field set.
    - ``TOKEN_EXCHANGE_URL`` is configured.

    Otherwise the caller falls back to the raw IdP token.

    Configuration (via environment variables):
        TOKEN_EXCHANGE_URL: Keycloak token endpoint URL
        TOKEN_EXCHANGE_GRANT_TYPE: OAuth2 grant type (default: token-exchange URN)
        TOKEN_EXCHANGE_CLIENT_ID: OAuth2 client ID
        TOKEN_EXCHANGE_CLIENT_SECRET: OAuth2 client secret
        TOKEN_EXCHANGE_SUBJECT_TOKEN_TYPE: Subject token type URN
        TOKEN_EXCHANGE_TIMEOUT: HTTP request timeout in seconds (default: 5.0)

    Caching:
        Uses ``cachetools.TTLCache`` to cache exchanged tokens per
        ``(user_id, audience)`` pair for ``TOKEN_CACHE_TTL`` seconds
        (default 300 s). LRU eviction applies when ``TOKEN_CACHE_MAX_SIZE``
        is reached.

    Security:
        - Token values are NEVER logged.
        - Client secrets are read from config at call time, never stored in logs.
        - Cache keys contain only ``user_id`` and ``audience`` (no token data).
    """

    _instance: ClassVar[OIDCTokenExchangeService | None] = None
    _lock: ClassVar[threading.Lock] = threading.Lock()
    _store: ClassVar[Any] = None

    @classmethod
    def set_tms(cls, tms: Any, audit_context_provider: Any) -> None:
        from codemie.service.security.tms_token_store import TMSTokenStore

        cls._store = TMSTokenStore(tms, audit_context_provider)

    @classmethod
    def clear_tms(cls) -> None:
        cls._store = None

    def __new__(cls) -> OIDCTokenExchangeService:
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialize()
        return cls._instance

    def _initialize(self) -> None:
        self._cache = ThreadSafeTTLCache(maxsize=config.TOKEN_CACHE_MAX_SIZE, ttl=config.TOKEN_CACHE_TTL)
        logger.info(f"OIDCTokenExchangeService initialized with cache_ttl={config.TOKEN_CACHE_TTL}s")

    @staticmethod
    def _build_auth(base_data: dict) -> tuple[dict, dict]:
        """Return (data, headers) for the configured client auth method.

        - keycloak (client_secret_post): credentials in request body, no extra headers.
        - okta (client_secret_basic): credentials in Authorization header, removed from body.
        """
        if config.TOKEN_EXCHANGE_SERVICE == "okta":
            credentials = base64.b64encode(
                f"{config.TOKEN_EXCHANGE_CLIENT_ID}:{config.TOKEN_EXCHANGE_CLIENT_SECRET}".encode()
            ).decode()
            data = {k: v for k, v in base_data.items() if k not in ("client_id", "client_secret")}
            headers = {
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/x-www-form-urlencoded",
            }
            return data, headers

        # client_secret_post — credentials stay in the body (Keycloak default)
        return base_data, {}

    async def _aexchange_token(self, subject_token: str, audience: str) -> str:
        """
        POST to Keycloak token endpoint and return the exchanged access_token.

        Args:
            subject_token: The user's current IdP access token.
            audience: The target service audience for the exchanged token.

        Returns:
            The ``access_token`` string from the Keycloak response.

        Raises:
            TokenProviderException: On HTTP error, network error, or missing
                ``access_token`` in the response.
        """
        current_user = get_current_user()
        user_id = current_user.id if current_user else "unknown"

        base_data = {
            "grant_type": config.TOKEN_EXCHANGE_GRANT_TYPE,
            "client_id": config.TOKEN_EXCHANGE_CLIENT_ID,
            "client_secret": config.TOKEN_EXCHANGE_CLIENT_SECRET,
            "subject_token": subject_token,
            "subject_token_type": config.TOKEN_EXCHANGE_SUBJECT_TOKEN_TYPE,
            "audience": audience,
        }
        data, headers = self._build_auth(base_data)

        try:
            async with httpx.AsyncClient(timeout=config.TOKEN_EXCHANGE_TIMEOUT) as client:
                logger.debug(f"Performing OIDC token exchange for user_id={user_id} audience={audience}")
                response = await client.post(
                    config.TOKEN_EXCHANGE_URL,
                    data=data,
                    headers=headers,
                )
                response.raise_for_status()

                response_data = response.json()

                if "access_token" not in response_data:
                    raise TokenProviderException(
                        message="OIDC token exchange response missing access_token field",
                        details="Expected 'access_token' in token exchange response JSON",
                    )

                logger.debug(f"OIDC token exchange succeeded for user_id={user_id} audience={audience}")
                return response_data["access_token"]

        except httpx.HTTPStatusError as e:
            error_msg = f"OIDC token exchange failed with HTTP {e.response.status_code}"
            logger.error(f"{error_msg} for user_id={user_id} audience={audience}: {e.response.reason_phrase}")
            try:
                error_details = e.response.json()
                details = f"HTTP {e.response.status_code}: {error_details}"
            except Exception:
                details = f"HTTP {e.response.status_code}: {e.response.text[:200]}"
            raise TokenProviderException(message=error_msg, details=details) from e

        except httpx.RequestError as e:
            error_msg = "OIDC token exchange request failed"
            logger.error(f"{error_msg} for user_id={user_id} audience={audience}: {e}")
            raise TokenProviderException(message=error_msg, details=f"Network error: {e}") from e

        except TokenProviderException:
            raise

        except Exception as e:
            error_msg = "Unexpected error during OIDC token exchange"
            logger.exception(f"{error_msg} for user_id={user_id} audience={audience}: {e}")
            raise TokenProviderException(message=error_msg, details=f"Error type: {e}") from e

    async def _aexchange_token_with_response(self, subject_token: str, audience: str) -> tuple[str, dict]:
        current_user = get_current_user()
        user_id = current_user.id if current_user else "unknown"

        base_data = {
            "grant_type": config.TOKEN_EXCHANGE_GRANT_TYPE,
            "client_id": config.TOKEN_EXCHANGE_CLIENT_ID,
            "client_secret": config.TOKEN_EXCHANGE_CLIENT_SECRET,
            "subject_token": subject_token,
            "subject_token_type": config.TOKEN_EXCHANGE_SUBJECT_TOKEN_TYPE,
            "audience": audience,
        }
        data, headers = self._build_auth(base_data)

        try:
            async with httpx.AsyncClient(timeout=config.TOKEN_EXCHANGE_TIMEOUT) as client:
                logger.debug(f"Performing OIDC token exchange for user_id={user_id} audience={audience}")
                response = await client.post(config.TOKEN_EXCHANGE_URL, data=data, headers=headers)
                response.raise_for_status()
                response_data = response.json()

                if "access_token" not in response_data:
                    raise TokenProviderException(
                        message="OIDC token exchange response missing access_token field",
                        details="Expected 'access_token' in token exchange response JSON",
                    )

                logger.debug(f"OIDC token exchange succeeded for user_id={user_id} audience={audience}")
                return response_data["access_token"], response_data

        except httpx.HTTPStatusError as e:
            error_msg = f"OIDC token exchange failed with HTTP {e.response.status_code}"
            logger.error(f"{error_msg} for user_id={user_id} audience={audience}: {e.response.reason_phrase}")
            try:
                error_details = e.response.json()
                details = f"HTTP {e.response.status_code}: {error_details}"
            except Exception:
                details = f"HTTP {e.response.status_code}: {e.response.text[:200]}"
            raise TokenProviderException(message=error_msg, details=details) from e

        except httpx.RequestError as e:
            error_msg = "OIDC token exchange request failed"
            logger.error(f"{error_msg} for user_id={user_id} audience={audience}: {e}")
            raise TokenProviderException(message=error_msg, details=f"Network error: {e}") from e

        except TokenProviderException:
            raise

        except Exception as e:
            error_msg = "Unexpected error during OIDC token exchange"
            logger.exception(f"{error_msg} for user_id={user_id} audience={audience}: {e}")
            raise TokenProviderException(message=error_msg, details=f"Error type: {e}") from e

    @staticmethod
    def _resolve_expires_at(response_data: dict, access_token: str) -> datetime | None:
        if "expires_in" in response_data:
            return datetime.now(UTC) + timedelta(seconds=int(response_data["expires_in"]))
        return parse_jwt_exp(access_token)

    def _run_async(self, coro):
        """Run an async coroutine from sync context, handling running event loops."""
        try:
            asyncio.get_running_loop()
            in_running_loop = True
        except RuntimeError:
            in_running_loop = False

        if in_running_loop:
            # The worker thread gets a copy of the caller's context: it carries the user token and the recovered flag.
            caller_context = contextvars.copy_context()
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(caller_context.run, lambda: asyncio.run(coro))
                return future.result()
        else:
            return asyncio.run(coro)

    @staticmethod
    def _build_refresh_metadata_kwargs(response_data: dict) -> dict | None:
        refresh_token = response_data.get("refresh_token")
        if not refresh_token:
            return None
        return {
            "token_endpoint": config.TOKEN_EXCHANGE_URL,
            "client_id": config.TOKEN_EXCHANGE_CLIENT_ID,
            "client_auth_method": (
                "client_secret_basic" if config.TOKEN_EXCHANGE_SERVICE == "okta" else "client_secret_post"
            ),
            "client_secret": config.TOKEN_EXCHANGE_CLIENT_SECRET or None,
            "scopes": response_data.get("scope", "").split() or [],
        }

    def _get_via_tms(self, user_id: str, audience: str, token_exchange_service: Any) -> str | None:
        auth_config_id = f"oidc_exchange:{audience}"

        cached = self._store.get(user_id, auth_config_id)
        if cached is not None:
            logger.debug(f"OIDC exchange TMS hit for user_id={user_id} audience={audience}")
            return cached

        logger.debug(f"OIDC exchange TMS miss for user_id={user_id} audience={audience}")

        idp_token = self._get_subject_token(user_id, token_exchange_service)
        if not idp_token:
            return None

        exchanged_token, response_data = self._run_async(self._aexchange_token_with_response(idp_token, audience))
        masked_refresh = "***" if response_data.get("refresh_token") else "N/A"
        masked_response = {**response_data, "access_token": "***", "refresh_token": masked_refresh}
        logger.debug(f"OIDC exchange response: {masked_response}")

        self._store.put(
            user_id,
            auth_config_id,
            access_token=exchanged_token,
            expires_at=self._resolve_expires_at(response_data, exchanged_token),
            refresh_token=response_data.get("refresh_token"),
            refresh_metadata_kwargs=self._build_refresh_metadata_kwargs(response_data),
            scope=response_data.get("scope"),
        )
        return exchanged_token

    def _get_via_legacy_cache(self, user_id: str, audience: str, token_exchange_service: Any) -> str | None:
        cache_key = f"oidc_exchange:{user_id}:{audience}"

        cached = self._cache.get(cache_key)
        if cached is not None:
            logger.debug(f"OIDC exchange token cache hit for user_id={user_id} audience={audience}")
            return cached

        logger.debug(f"OIDC exchange token cache miss for user_id={user_id} audience={audience}")

        idp_token = self._get_subject_token(user_id, token_exchange_service)
        if not idp_token:
            return None

        exchanged_token = self._run_async(self._aexchange_token(idp_token, audience))
        self._cache[cache_key] = exchanged_token
        logger.debug(f"Cached OIDC exchanged token for user_id={user_id} audience={audience}")
        return exchanged_token

    @staticmethod
    def _get_subject_token(user_id: str, token_exchange_service: Any) -> str | None:
        """Resolve the subject token for OIDC exchange, logging its principal type.

        Never logs token values — only user_id and principal type.
        """
        token, principal_type = token_exchange_service.get_token_with_principal_type_for_current_user()
        if not token:
            logger.debug(
                f"No bearer token available for OIDC exchange for user_id={user_id} (neither user nor client principal)"
            )
            return None

        logger.debug(
            f"OIDC exchange subject token resolved with {principal_type.value}-principal for user_id={user_id}"
        )
        return token

    def purge_user_cache(self, user_id: str) -> None:
        """Drop this process's cached exchanged tokens for ``user_id`` without any TMS round-trip."""
        self._cache.purge_prefix(f"oidc_exchange:{user_id}:")
        if self._store is not None:
            self._store.purge_fallback_for_user(user_id)

    def get_exchanged_token(self, audience: str) -> str | None:
        from codemie.service.security.token_exchange_service import token_exchange_service

        current_user = get_current_user()
        if not current_user:
            logger.debug("No current user in context for OIDC token exchange")
            return None

        user_id = current_user.id
        if self._store is not None:
            return self._get_via_tms(user_id, audience, token_exchange_service)
        return self._get_via_legacy_cache(user_id, audience, token_exchange_service)


# Module-level singleton instance
oidc_token_exchange_service = OIDCTokenExchangeService()
