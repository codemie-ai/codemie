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

"""Caller-token verifier (E6) for the integration gateway and the LLM gateway-caller routes.

Built from one JwksClient shared by both audiences and one TokenSignatureValidator per audience. It never uses the
user-auth singletons in `jwks/runtime.py`. Algorithm, claims and audience come from code; the setting carries only
issuer coordinates and the caller kind.
"""

from __future__ import annotations

import ssl
from typing import TYPE_CHECKING, Any

import httpx

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.enterprise.loader import HAS_IDP
from codemie.rest_api.security.jwks.runtime import parse_trusted_issuers
from codemie.service.integration_gateway.seams import CallerVerifier
from codemie.service.integration_gateway.types import Deny, DenyReason, VerifiedIdentity

if TYPE_CHECKING:
    from codemie_enterprise.idp.jwks import TokenSignatureValidator

SETTING_NAME = "INTEGRATION_GATEWAY_CALLER_ISSUERS"
ALLOWED_KEYS = frozenset({"kind", "issuer", "jwks_uri", "discovery_url"})
AUDIENCES: dict[str, str] = {"gateway": "codemie-integrations", "llm": "codemie-llm"}
ALLOWED_ALGORITHMS = ("ES256",)
REQUIRED_CLAIMS = ("iss", "sub", "aud", "exp", "iat")

_DENY = Deny(DenyReason.INVALID_CALLER, "caller token is not valid")


class _JwksCallerVerifier:
    def __init__(self, validator: TokenSignatureValidator, kinds: dict[str, str]) -> None:
        self._validator = validator
        self._kinds = kinds

    async def verify(self, token: str) -> VerifiedIdentity | Deny:
        try:
            claims: dict[str, Any] = await self._validator.validate(token)
            iss = claims["iss"]
            aud = claims["aud"]
            return VerifiedIdentity(
                kind=self._kinds[iss],
                iss=iss,
                sub=str(claims["sub"]),
                aud=(aud,) if isinstance(aud, str) else tuple(aud),
                exp=int(claims["exp"]),
                claims=claims,
            )
        except Exception as e:  # noqa: BLE001 - every failure is one deny; only the error type is logged
            logger.warning(f"Gateway caller token rejected: error_type={type(e).__name__}")
            return _DENY


def build_caller_verifiers(raw_issuers: str, verify: ssl.SSLContext | None = None) -> dict[str, CallerVerifier]:
    """Return the `gateway` and `llm` verifiers for the caller issuers in `raw_issuers`.

    `verify` is the trust for the issuers' discovery and JWKS fetches; None keeps the default trust store.
    Raises RuntimeError without the enterprise package and ValueError (naming the setting) for a bad value.
    """
    if not HAS_IDP:
        raise RuntimeError("Gateway caller verification requires the codemie-enterprise package.")
    from codemie_enterprise.idp.jwks import JwksClient, TokenSignatureValidator, TrustedIssuer

    items = parse_trusted_issuers(raw_issuers, SETTING_NAME, allowed_keys=ALLOWED_KEYS)
    kinds: dict[str, str] = {}
    entries: list[dict[str, Any]] = []
    for i, item in enumerate(items):
        entry = dict(item)
        kind = entry.pop("kind", None)
        if not isinstance(kind, str) or not kind:
            raise ValueError(f"{SETTING_NAME} entry {i} must have a non-empty string kind")
        kinds[str(entry.get("issuer"))] = kind
        entries.append(entry)

    try:
        issuers_by_audience = {
            key: [TrustedIssuer(**entry, audience=audience, required_claims=REQUIRED_CLAIMS) for entry in entries]
            for key, audience in AUDIENCES.items()
        }
    except Exception as e:
        raise ValueError(f"{SETTING_NAME} is invalid: {type(e).__name__}") from e
    # An injected client makes JwksClient ignore `http_timeout`, so the timeout is set on the client itself.
    # The client lives as long as the gateway app and is never closed.
    http_client = (
        httpx.AsyncClient(verify=verify, timeout=config.JWKS_HTTP_TIMEOUT_SECONDS) if verify is not None else None
    )
    client_kwargs: dict[str, Any] = {"http_client": http_client} if http_client is not None else {}
    # One key cache for both audiences: JwksClient fetches by issuer coordinates only, never by audience.
    client = JwksClient(
        issuers=next(iter(issuers_by_audience.values())),
        ttl_seconds=config.JWKS_CACHE_TTL_SECONDS,
        http_timeout=config.JWKS_HTTP_TIMEOUT_SECONDS,
        **client_kwargs,
    )
    verifiers: dict[str, CallerVerifier] = {}
    for key, issuers in issuers_by_audience.items():
        validator = TokenSignatureValidator(
            jwks_client=client,
            issuers=issuers,
            leeway_seconds=config.JWKS_LEEWAY_SECONDS,
            allowed_algorithms=ALLOWED_ALGORITHMS,
        )
        verifiers[key] = _JwksCallerVerifier(validator, kinds)
    return verifiers
