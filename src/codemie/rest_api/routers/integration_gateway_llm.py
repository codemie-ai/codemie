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


"""LLM routes of the internal integration-gateway listener.

The caller's Bearer token is verified by the `llm` verifier, the identity's registered kind resolves it as an
`LlmCaller` (revocation and user status included; `codemie.service.integration_llm.caller`), and the proxy core runs
the call as that user under gateway attribution. Every refusal is the
same 401 (a kind that fails to resolve included, logged by error type only); no audit row, decision hook or approval
is involved, and the token is never logged.

`LlmInFlightBound` (AR-5, AR-6) bounds the calls on these routes, streams included, without waiting: past the bound a
call answers 503 at once, as the proxy answers a backend overload or an unreachable downstream (a busy listener is not
a caller refusal, so not the uniform 401). The bound (`INTEGRATION_GATEWAY_LLM_MAX_IN_FLIGHT`, default the LLM proxy
client's connection limit) is overload protection only. A call uses the application pool only for short pre-stream
checks (caller resolution, user load, project membership), each its own transaction; the stream holds no database
connection, so the bound is not part of the gateway's app-pool budget.

A LiteLLM budget refusal (spec Behaviour 1/4) is relayed to the sandbox unchanged, after it is handed to the caller's
`refusal_sink` (`{reason, scope, model}`, plus `budget_line` when one is built) when its caller kind set one.
`budget_line` is LiteLLM-authored text: the budget line the assistant shows, taken from the relayed body through
`LiteLLMErrorClassifier` and kept only when it matches an allowed LiteLLM budget shape within `BUDGET_LINE_MAX_CHARS`
(`codemie.core.budget_text.is_budget_line`). A refusal the proxy rewrote (the premium-model advice) carries none,
and the line is never logged. The sink is awaited before the
response for up to `REFUSAL_APPEND_TIMEOUT_S`; a failed sink is logged by error type only and changes nothing in the
response. A timeout cancels only the await: a sink working in a thread may still commit after the response, so it is
logged as pending, not lost.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from codemie.configs.logger import logger

from codemie.core.constants import BUDGET_EXCEEDED, LLM_MODEL, PROJECT
from codemie.core.error_constants import ErrorCode
from codemie.core.budget_text import budget_context_line, is_budget_line
from codemie.core.errors import LiteLLMErrorClassifier
from codemie.enterprise.litellm.llm_factory import generate_litellm_headers_from_context
from codemie.enterprise.litellm.proxy_router import SPEND_SCOPE, ProxyCaller, add_proxy_routes, is_budget_exceeded
from codemie.rest_api.models.settings import LiteLLMContext
from codemie.rest_api.routers.integration_gateway_llm_attribution import (
    GATEWAY_STRIP_HEADERS,
    GATEWAY_STRIP_BODY_FIELDS,
    GATEWAY_STRIP_PREFIXES,
    gateway_request_info,
)
from codemie.service.integration_llm.caller import LlmCaller, LlmCallerResolver
from codemie.service.integration_gateway.callers import CallerKinds
from codemie.service.integration_gateway.seams import CallerVerifier
from codemie.service.integration_gateway.types import Deny

PREFIX = "/v1/integration-gateway/llm"
UNAUTHORIZED = "Unauthorized"
BUSY = "Service busy; retry"
# a header name, not a secret
DEFAULT_TOKEN_HEADER = "authorization"  # noqa: S105
# an auth scheme, not a secret
DEFAULT_TOKEN_SCHEME = "Bearer"  # noqa: S105
REFUSAL_REASON = BUDGET_EXCEEDED
REFUSAL_APPEND_TIMEOUT_S = 2.0
MODEL_MAX_LENGTH = 128
_MODEL_PATTERN = re.compile(r"[A-Za-z0-9._:/@-]+")


def _unauthorized() -> HTTPException:
    return HTTPException(status_code=401, detail=UNAUTHORIZED)


def _caller_token(request: Request, header: str, scheme: str) -> str:
    """The token in `header`: after `scheme` and a space when there is a scheme, the whole value when it is empty."""
    value = request.headers.get(header, "")
    if scheme:
        prefix = scheme.lower() + " "
        if value[: len(prefix)].lower() != prefix:
            raise _unauthorized()
        value = value[len(prefix) :]
    if not (token := value.strip()):
        raise _unauthorized()
    return token


def _bounded_model(model: Any) -> str | None:
    """The model name when it is a short, plain identifier; None otherwise (it is caller-controlled)."""
    if isinstance(model, str) and len(model) <= MODEL_MAX_LENGTH and _MODEL_PATTERN.fullmatch(model):
        return model
    return None


def _budget_line(status: int, body: bytes) -> str | None:
    """The assistant's budget context line for a relayed budget refusal, when it is an allowed LiteLLM shape.

    The classifier gets the openai SDK's error string for the same response, so the line is what the assistant
    shows. Never raises; a failure is logged by error type only, never with the body or the line."""
    try:
        parsed = json.loads(body)
        response = LiteLLMErrorClassifier().classify(f"Error code: {status} - {parsed}")
        error = response.get_error() if response is not None else None
        if error is None or error.error_code != ErrorCode.LITE_LLM_BUDGET_EXCEEDED_ERROR:
            return None
        line = budget_context_line(error.details or {})
        return line if is_budget_line(line) else None
    except ValueError:
        return None  # not JSON
    # the refusal is still recorded, without a line; type name only
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Integration gateway LLM budget line not built: error={type(exc).__name__}")
        return None


def _refusal_recorder(
    sink: Callable[[Mapping[str, object]], Awaitable[bool]],
) -> Callable[[int, bytes, dict[str, Any]], Awaitable[None]]:
    """The error-response hook of a caller with a refusal sink: a budget refusal is handed to the sink before it is
    relayed. Never raises; the response is not touched."""

    async def record(status: int, body: bytes, request_info: dict[str, Any]) -> None:
        if not is_budget_exceeded(body):
            return
        payload = {
            "reason": REFUSAL_REASON,
            "scope": request_info.get(SPEND_SCOPE),
            "model": _bounded_model(request_info.get(LLM_MODEL)),
        }
        if (line := _budget_line(status, body)) is not None:
            payload["budget_line"] = line
        try:
            await asyncio.wait_for(sink(payload), REFUSAL_APPEND_TIMEOUT_S)
        except TimeoutError:
            # Only the await is cancelled: a sink running in a worker thread may still commit after the response.
            logger.warning("Integration gateway LLM refusal record pending: error=TimeoutError")
        except Exception as exc:  # noqa: BLE001 - the refusal still reaches the sandbox; type name only
            logger.warning(f"Integration gateway LLM refusal not recorded: error={type(exc).__name__}")

    return record


def make_llm_router(
    verifier: CallerVerifier,
    kinds: CallerKinds,
    *,
    token_header: str = DEFAULT_TOKEN_HEADER,
    token_scheme: str = DEFAULT_TOKEN_SCHEME,
) -> APIRouter:
    """The LLM proxy endpoints under PREFIX, each resolving its caller with `verifier` and `kinds`.

    The caller token is read from `token_header` (after `token_scheme`, none for a raw token); that header is
    never passed downstream.
    """
    router = APIRouter(prefix=PREFIX, include_in_schema=False)
    strip_headers = GATEWAY_STRIP_HEADERS | {token_header.lower()}

    async def gateway_caller(request: Request) -> ProxyCaller:
        identity = await verifier.verify(_caller_token(request, token_header.lower(), token_scheme))
        if isinstance(identity, Deny):
            raise _unauthorized()
        resolver = kinds.implementation(identity.kind)
        if not isinstance(resolver, LlmCallerResolver):
            raise _unauthorized()
        try:
            caller = await resolver.resolve_llm(identity)
        except Exception as exc:  # noqa: BLE001 - an infrastructure failure is the same 401; type name only
            logger.warning(f"Integration gateway LLM caller not resolved: error={type(exc).__name__}")
            raise _unauthorized() from None
        if not isinstance(caller, LlmCaller):
            raise _unauthorized()
        request_info = gateway_request_info(caller.user, caller.principal.project, caller.request_id)
        # Tags follow the web path's rule for the session's project; no credentials are part of the context.
        tag_headers = generate_litellm_headers_from_context(
            LiteLLMContext(credentials=None, current_project=request_info[PROJECT])
        )
        return ProxyCaller(
            user=caller.user,
            request_info=request_info,
            strip_headers=strip_headers,
            strip_prefixes=GATEWAY_STRIP_PREFIXES,
            strip_body_fields=GATEWAY_STRIP_BODY_FIELDS,
            extra_headers=tag_headers,
            refuse_redirects=True,
            on_error_response=_refusal_recorder(caller.refusal_sink) if caller.refusal_sink is not None else None,
            no_retry_on_budget=True,
            model_check_project=caller.principal.project,
        )

    add_proxy_routes(router, gateway_caller)
    return router


class LlmInFlightBound:
    """ASGI middleware: at most `limit` calls under PREFIX at once, held until the response (a stream included) ends."""

    def __init__(self, app: ASGIApp, limit: int) -> None:
        if limit < 1:
            raise ValueError("the LLM in-flight bound must be at least 1")
        self.app = app
        self.limit = limit
        self.in_flight = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if path != PREFIX and not path.startswith(PREFIX + "/"):
            await self.app(scope, receive, send)
            return
        if self.in_flight >= self.limit:
            logger.warning(f"Integration gateway LLM call refused, busy: in_flight={self.in_flight}")
            await JSONResponse({"detail": BUSY}, status_code=503)(scope, receive, send)
            return
        self.in_flight += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.in_flight -= 1
