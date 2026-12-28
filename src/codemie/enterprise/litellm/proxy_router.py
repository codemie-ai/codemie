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

import asyncio
import functools
import json
import re
import uuid
from dataclasses import dataclass, field
from functools import partial
from datetime import datetime
from hashlib import sha256
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, NamedTuple
from collections.abc import Awaitable, Callable, Mapping

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from packaging.version import InvalidVersion, Version
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, StreamingResponse
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.header_decoding import decode_attribution_header
from codemie.service.monitoring.base_monitoring_service import limit_string, send_log_metric
from codemie.service.monitoring.metrics_constants import MetricsAttributes, LLM_ERROR_TOTAL_METRIC
from codemie.configs.logger import logging_user_id, current_username, logging_conversation_id, logging_uuid
from codemie.core.errors import ErrorResponse, ExceptionClassificationPipeline

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User

# Import from codemie (allowed in integration layer)
from codemie.configs import config, logger
from codemie.clients.postgres import get_async_session
from codemie.core.constants import (
    REQUEST_ID,
    LLM_MODEL,
    SESSION_ID,
    CLIENT_TYPE,
    USER_AGENT,
    CODEMIE_CLI,
    CHROME_EXTENSION,
    BRANCH,
    REPOSITORY,
    PROJECT,
    SPEND_ATTRIBUTION_PROJECT,
    INTEGRATION,
    HEADER_CODEMIE_CLI,
    HEADER_CODEMIE_CLIENT,
    HEADER_CODEMIE_CHROME_EXTENSION,
    HEADER_CODEMIE_SESSION_ID,
    HEADER_CODEMIE_REQUEST_ID,
    HEADER_CODEMIE_CLI_MODEL,
    HEADER_CODEMIE_INTEGRATION,
    HEADER_CODEMIE_CLI_BRANCH,
    HEADER_CODEMIE_CLI_REPOSITORY,
    HEADER_CODEMIE_CLI_PROJECT,
    LITELLM_CUSTOMER_ID_HEADER,
)
from codemie.core.dependecies import litellm_context
from codemie.core.utils import calculate_token_cost
from codemie.enterprise.litellm.end_user_fields import is_form_media_type, strip_end_user_fields
from codemie.rest_api.security.authentication import BEARER_AUTHORIZATION_HEADER, authenticate
from codemie.rest_api.security.user import User, same_project_name
from codemie.service.budget.attribution_resolver import (
    AssetKind,
    AttributionDecision,
    ChargeOutcome,
    FundingCheckAborted,
    aresolve_attribution,
    charge_outcome,
    attribution_input_for_user,
    member_projects,
    member_spelling,
)
from codemie.enterprise.litellm.dependencies import check_user_budget
from codemie.service.budget.budget_enums import BudgetCategory as CoreBudgetCategory
from codemie.service.spend.spend_logs_metadata import (
    SPEND_LOGS_METADATA_HEADER,
    spend_logs_metadata_header,
)
from codemie.service.spend.traffic_class import TrafficOrigin
from codemie.service.budget.budget_resolution_service import budget_resolution_service
from codemie.service.budget.budget_service import budget_service
from codemie.service.budget.service_account_budget_guard import guard_personal_charge
from codemie.service.llm_service.llm_service import llm_service
from codemie.service.monitoring.llm_proxy_monitoring_service import LLMProxyMonitoringService
from codemie.service.monitoring.routing_monitoring_service import RoutingMonitoringService

from .client import get_llm_proxy_client
from .budget_categories import BudgetCategory
from .credentials import (
    IntegrationHeaderError,
    IntegrationHeaderRejection,
    ResolvedLiteLLMUserCredentials,
    resolve_integration_credentials,
    resolve_litellm_user_credentials,
)
from .dependencies import (
    get_category_budget_id,
    get_premium_username,
    is_litellm_enabled,
    is_premium_models_enabled,
)
from .llm_factory import generate_litellm_headers_from_context, resolve_mirrored_budget_id
from .project_member_runtime_sync import ensure_project_member_runtime_ready
from .runtime_budget_selection import RuntimeBudgetMode, select_runtime_budget_mode

# Import proxy utils from loader (with enterprise package availability check)
from ..loader import parse_usage_from_response
from codemie.core.proxy_routing_headers import (
    with_routing_metadata_stream,
    _routing_info_to_headers,
)
from codemie.core.routing_info import RoutingInfo
from codemie.core.routing_costs import compute_original_cost, is_top_tier, with_counterfactual_costs
from codemie.core.router import is_routable_endpoint
from codemie.core.router_proxy_session import RouterProxySession
from codemie.service.llm.model_access_context import cohort_feature_enabled
from .proxy_cohort_access import (
    enforce_cohort_model,
    is_embeddings_endpoint,
    narrow_models_to_cohort,
    proxy_access_project,
)


CODEMIE_CACHE_HIT_HEADER = "x-codemie-litellm-cache-hit"
LITELLM_CACHE_KEY_HEADER = "x-litellm-cache-key"
# LiteLLM's own complexity router may re-route a request to a different concrete
# model after CodeMie's proxy-side Switchyard already selected an alias; when it
# does, this header carries the model that was actually billed downstream.
ROUTED_MODEL_HEADER = "x-litellm-router-routed-model"
UNKNOWN = "unknown"
#: Recovery hint closing every 426 unsupported-CLI-version message.
CLI_UPGRADE_HINT = "Run: codemie self-update"

#: Key under which the resolved budget category travels on `request_info` to the header builder.
SPEND_ATTRIBUTION_CATEGORY = "spend_attribution_category"
#: Key under which the budget scope that paid for the call travels on `request_info`. Recorded at the three
#: attribution exits and never derived from `SPEND_ATTRIBUTION_PROJECT`: the personal-credentials bypass sets
#: that one to the session's project although the user's own key pays. Absent where no exit set it.
SPEND_SCOPE = "spend_scope"
SPEND_SCOPE_USER = "user"
SPEND_SCOPE_PROJECT = "project"
SPEND_SCOPE_PREMIUM = "premium"

# HTTP headers that should NOT be forwarded between proxies (hop-by-hop headers)
# See: https://datatracker.ietf.org/doc/html/rfc2616#section-13.5.1
#: LiteLLM's own per-call identifier. On a failure row it is the row's `request_id`, and a row key is
#: LiteLLM's to mint, never a client's to choose - so any inbound value is stripped. CodeMie sets none
#: either: correlation rides in the spend-logs metadata header, and LiteLLM ignores this one for the
#: row key on success (measured 2026-08-24).
LITELLM_CALL_ID_HEADER = "x-litellm-call-id"

#: The 502 detail when a caller that refuses redirects gets a 3xx from LiteLLM.
UPSTREAM_REDIRECT_REFUSED = "LLM proxy upstream answered with a redirect"
LITELLM_END_USER_ID_HEADER = "x-litellm-end-user-id"

PROXY_HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    # CodeMie-specific headers (used for internal tracking, not forwarded).
    # All entries must be lowercase — the filter uses k.lower() for case-insensitive matching.
    HEADER_CODEMIE_INTEGRATION.lower(),
    HEADER_CODEMIE_CLIENT.lower(),
    HEADER_CODEMIE_CHROME_EXTENSION.lower(),
    HEADER_CODEMIE_SESSION_ID.lower(),
    HEADER_CODEMIE_REQUEST_ID.lower(),
    HEADER_CODEMIE_CLI.lower(),
    HEADER_CODEMIE_CLI_MODEL.lower(),
    HEADER_CODEMIE_CLI_BRANCH.lower(),
    HEADER_CODEMIE_CLI_REPOSITORY.lower(),
    HEADER_CODEMIE_CLI_PROJECT.lower(),
    BEARER_AUTHORIZATION_HEADER.lower(),
    LITELLM_CUSTOMER_ID_HEADER.lower(),
    # **Release-blocking, and an attribution-integrity control rather than hygiene.** This header
    # now carries identity, so a client able to set it could book its own spend against ANOTHER
    # PROJECT'S BUDGET - both readings well-formed, nothing failing. Listing it here strips any
    # inbound value; `_apply_spend_logs_metadata_header` then sets the one CodeMie vouches for.
    SPEND_LOGS_METADATA_HEADER.lower(),
    LITELLM_CALL_ID_HEADER,
    LITELLM_END_USER_ID_HEADER,
}

# Hop-by-hop headers that must NOT be forwarded from upstream responses to clients.
# Starlette's StreamingResponse manages its own transfer framing; forwarding these
# from the upstream causes protocol conflicts (e.g. double chunked encoding).
PROXY_RESPONSE_HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}

# Individual x-litellm-* headers forwarded to clients for observability.
# x-litellm-router-* headers are never forwarded — the canonical x-codemie-routing-*
# vocabulary (see _routing_info_to_headers in core/proxy_routing_headers.py) replaces them.
LITELLM_FORWARDED_HEADERS = frozenset(
    {
        "x-litellm-model-name",
    }
)


@dataclass(frozen=True)
class _HeaderExposurePolicy:
    """One upstream backend's own header-hiding policy: every response header name under
    ``prefix`` is hidden from clients by default (assumed internal to that backend — call
    IDs, spend figures, key material, ...), except the individually allowlisted names in
    ``exposed``. This proxy currently forwards to exactly one such backend (LiteLLM,
    ``x-litellm-*``); if a second upstream starts putting its own internal header family on
    responses this proxy forwards, it gets one more policy appended to
    ``_HEADER_EXPOSURE_POLICIES`` below — ``_should_forward_response_header`` itself never
    needs to change."""

    prefix: str
    exposed: frozenset[str]

    def hides(self, header_name_lower: str) -> bool:
        return header_name_lower.startswith(self.prefix) and header_name_lower not in self.exposed


_HEADER_EXPOSURE_POLICIES: tuple[_HeaderExposurePolicy, ...] = (
    _HeaderExposurePolicy(prefix="x-litellm-", exposed=LITELLM_FORWARDED_HEADERS),
)


def _should_forward_response_header(name: str) -> bool:
    """Return True when *name* should be included in the upstream response forwarded to clients."""
    ln = name.lower()
    if ln in PROXY_RESPONSE_HOP_BY_HOP_HEADERS or ln == CODEMIE_CACHE_HIT_HEADER:
        return False
    return not any(policy.hides(ln) for policy in _HEADER_EXPOSURE_POLICIES)


def _sanitize_local_response_headers(headers: dict) -> dict:
    """Drop upstream body/framing headers when constructing a new local response."""
    return {k: v for k, v in headers.items() if k.lower() not in {"content-length", "content-encoding"}}


# The plain model-listing endpoints (GET /v1/models, GET /models). Excludes the
# Gemini-style /v1/models/{model}:action variants, which carry a path segment
# after ``models`` and must pass straight through.
_MODELS_LIST_ENDPOINTS: frozenset[str] = frozenset({"v1/models", "models"})
_UNBILLED_ENDPOINTS: frozenset[str] = _MODELS_LIST_ENDPOINTS | {
    "v1/health",
    "health",
    "v1/messages/count_tokens",
    "messages/count_tokens",
}
_GEMINI_COUNT_ACTION_SUFFIX = ":counttokens"


def _route_key(endpoint: str) -> str:
    return endpoint.split("?", 1)[0].strip("/").lower()


def _is_models_list_endpoint(endpoint: str) -> bool:
    """Return True for the plain model-listing endpoint (GET /v1/models)."""
    return _route_key(endpoint) in _MODELS_LIST_ENDPOINTS


def _charges_budget(endpoint: str) -> bool:
    """False for model listing, health checks and token counting: no budget is charged for them."""
    route = _route_key(endpoint)
    return route not in _UNBILLED_ENDPOINTS and not route.endswith(_GEMINI_COUNT_ACTION_SUFFIX)


def _cohort_step_applies(
    endpoint: str, request_info: dict[str, Any], *, is_form: bool = False, body_unreadable: bool = False
) -> bool:
    """Whether a proxied call's model goes through the cohort step: a billed, non-embeddings call naming a model,
    a form request, whose model is read from the form itself, or a body the proxy cannot read.

    Listing, health and token counting run no model, and embedding models are not limited by cohorts.
    """
    return (
        cohort_feature_enabled()
        and _charges_budget(endpoint)
        and not is_embeddings_endpoint(endpoint)
        and (is_form or body_unreadable or request_info.get(LLM_MODEL, UNKNOWN) != UNKNOWN)
    )


def _is_unreadable_body(request: Request, body_bytes: bytes, request_body: Any) -> bool:
    """A compressed body, which LiteLLM decompresses after the proxy has read it, or one that is not a JSON object."""
    encoding = request.headers.get("content-encoding", "").strip().lower()
    return encoding not in ("", "identity") or not _is_json_object_body(body_bytes, request_body)


def _build_router_model_entry(
    template: dict[str, object] | None, model_id: str, label: str | None
) -> dict[str, object]:
    """Build a /v1/models entry for a Switchyard router.

    Mirrors the schema of an existing list entry (``template``) so both the
    OpenAI (``{"object": "model", ...}``) and Anthropic (``{"type": "model",
    "display_name": ...}``) shapes are preserved, overriding only the identity
    fields. Falls back to the OpenAI shape when the list is empty.
    """
    if template is None:
        return {"id": model_id, "object": "model", "created": 0, "owned_by": "codemie"}
    entry: dict[str, object] = dict(template)
    entry["id"] = model_id
    if "display_name" in entry:
        entry["display_name"] = label or model_id
    if "name" in entry:
        entry["name"] = label or model_id
    return entry


def _augment_models_list_response(body: bytes, user: User | str | None = None, project: str | None = None) -> bytes:
    """Append configured Switchyard routers to a LiteLLM /v1/models response.

    For a cohort-limited user the list is first narrowed to the models and routers a request in project
    would be allowed.

    LiteLLM lists only concrete deployments; routers are virtual models resolved
    inside this proxy and never reach LiteLLM, so a client that validates a
    selected model against /v1/models (e.g. Claude Code) would reject a router
    alias as unknown. Returns the body unchanged on any parse failure or when
    there is nothing to add.
    """
    try:
        payload: object = json.loads(body)
    except ValueError:
        return body
    if not isinstance(payload, dict):
        return body
    data = payload.get("data")
    if not isinstance(data, list):
        return body

    template = next((entry for entry in data if isinstance(entry, dict)), None)
    routers = llm_service.get_all_routers()
    narrowed, routers = narrow_models_to_cohort(data, routers, user, project)
    changed = len(narrowed) != len(data)
    data = narrowed
    payload["data"] = data
    existing_ids = {entry.get("id") for entry in data if isinstance(entry, dict)}

    appended = False
    for router in routers:
        if router.base_name in existing_ids:
            continue
        data.append(_build_router_model_entry(template, router.base_name, router.label))
        appended = True

    if not appended and not changed:
        return body
    return json.dumps(payload).encode("utf-8")


def _anonymized_key_fingerprint(secret_value: str | None) -> str | None:
    """Return a stable non-secret fingerprint for provider keys used in logs."""
    if not secret_value:
        return None
    return sha256(secret_value.encode("utf-8")).hexdigest()[:12]


def _log_proxy_auth_source_selected(
    *,
    auth_source: str,
    api_key: str | None,
    request_info: dict | None,
    integration_id: str | None = None,
) -> None:
    integration_part = f"integration_id={integration_id!r} " if integration_id else ""
    logger.debug(
        f"budget_event=proxy_auth_source_selected component=proxy_router "
        f"auth_source={auth_source} {integration_part}api_key_present={bool(api_key)} "
        f"api_key_fingerprint={_anonymized_key_fingerprint(api_key)!r} "
        f"customer_header_applied={bool(request_info and request_info.get('litellm_customer_id'))} "
        f"provider_headers_applied={bool(request_info and request_info.get('budget_provider_headers'))}"
    )


def _apply_proxy_auth_header(
    headers: dict,
    request_info: dict | None,
    user_credentials: ResolvedLiteLLMUserCredentials | None = None,
) -> Response | None:
    if request_info is not None and request_info.get("budget_provider_api_key"):
        provider_key = request_info["budget_provider_api_key"]
        headers["Authorization"] = f"Bearer {provider_key}"
        _log_proxy_auth_source_selected(
            auth_source="project_budget_key",
            api_key=provider_key,
            request_info=request_info,
        )
        return None

    # A non-personal key is the project's premium key; a call with no project runtime fell back to the
    # personal budget and names no project, so that key must not pay for it.
    if user_credentials is not None and user_credentials.is_personal:
        api_key = user_credentials.credentials.api_key
        headers["Authorization"] = f"Bearer {api_key}"
        _log_proxy_auth_source_selected(
            auth_source="user_credentials",
            api_key=api_key,
            request_info=request_info,
            integration_id=user_credentials.alias,
        )
        return None

    proxy_key = config.LITE_LLM_PROXY_APP_KEY or config.LITE_LLM_APP_KEY
    headers["Authorization"] = f"Bearer {proxy_key}"
    _log_proxy_auth_source_selected(auth_source="app_key", api_key=proxy_key, request_info=request_info)
    return None


def _apply_budget_provider_headers(headers: dict, request_info: dict | None) -> None:
    if request_info is not None and request_info.get("litellm_customer_id"):
        headers[LITELLM_CUSTOMER_ID_HEADER] = request_info["litellm_customer_id"]
        logger.debug(
            f"budget_event=proxy_customer_header_applied component=proxy_router "
            f"header_name={LITELLM_CUSTOMER_ID_HEADER!r} "
            f"litellm_customer_key={request_info['litellm_customer_id']!r}"
        )
    if request_info is not None and request_info.get("budget_provider_headers"):
        headers.update(request_info["budget_provider_headers"])
        logger.debug(
            f"budget_event=proxy_provider_headers_applied component=proxy_router "
            f"provider_header_names={sorted(request_info['budget_provider_headers'].keys())!r}"
        )


def _apply_spend_logs_metadata_header(headers: dict, request_info: dict | None, user: User | None) -> None:
    """Set the correlation and identity CodeMie vouches for on this proxied call.

    Any client-supplied value was already dropped by the not-forwarded set above; this is the
    "reset" half of that strip, and the two must stay together.

    **The dimension key is deliberately absent.** Nothing on this path knows a workflow - the
    request metadata carries client type, session, request id, model, user agent and CLI details and
    no workflow - so it is omitted rather than invented. A proxy row is natively identifiable by its
    category instead.

    **The origin and the category answer two different questions and are allowed to disagree.** The
    category says which budget paid; the origin says what the request was for. A CLI session calling
    a premium model is billed `premium_models` - correctly, because that is the budget that was
    charged - and is still CLI traffic, so the origin is keyed on the client type alone. Until this
    key existed the category was the only word a row had for "CLI", and every CLI call that a
    premium or platform budget paid for was lost to the CLI split. Every other proxied call is
    `proxy`, so no row of a known kind on this path lands NULL by design.

    **The repository, branch and client are the client's own report**, from the CLI headers. They
    say where and with what the work happened, not who pays, so a forged value is wrong evidence,
    never wrong money.

    **The run id is minted here** because one inbound proxied request is exactly one outbound LLM
    call. Minting it is not cosmetic: without it every attempt row carries a NULL run id and each
    counts as its own request, inflating request volume for precisely the calls the provider
    retried. With it, the attempts share one id, are summed for money, and counted once.
    """
    if request_info is None:
        return

    # The category comes from the budget routing that already ran for this request, never from a
    # second derivation here - one rule, one place. Every routing path records it, the own-credentials
    # bypass included; where none ran, the identity triple is omitted whole rather than completed with a
    # guess.
    category = request_info.get(SPEND_ATTRIBUTION_CATEGORY)

    # **The run id is recorded on `request_info`, not merely sent.** AD-29's join key must exist on
    # BOTH sides of the ledger/metric-store union: the ledger gets it from this header, and the
    # metric emission reads it back from here. Minted inline and discarded, the metric side would
    # emit None for every proxy request and the union's NULL branch would have nothing to join on -
    # which is the gap obligation (a) exists to close.
    run_id = str(uuid.uuid4())
    request_info[MetricsAttributes.RUN_ID] = run_id

    headers.update(
        spend_logs_metadata_header(
            request_id=request_info.get(REQUEST_ID),
            run_id=run_id,
            user_id=user.id if user else None,
            category=category,
            project=_proxy_attribution_project(request_info, user),
            origin=(TrafficOrigin.CLI if _is_cli_request(request_info) else TrafficOrigin.PROXY).value,
            repository=request_info.get(REPOSITORY) or None,
            branch=request_info.get(BRANCH) or None,
            client=_reported_client(request_info),
        )
    )


def _reported_client(request_info: dict) -> str | None:
    """The client the CLI named, or None. `unknown` is both this module's placeholder for a missing
    header and the word the CLI itself sends for an agent with no client type."""
    client = request_info.get(CLIENT_TYPE)
    return None if not client or client == UNKNOWN else client


def _proxy_attribution_project(request_info: dict, user: User | None) -> str | None:
    """The project this proxied call's row names, or None: the one that paid, else the one a member named.

    Routing records it on `request_info[SPEND_ATTRIBUTION_PROJECT]`. `request_info[PROJECT]` is not read
    here, because it holds the personal project when the personal budget pays.

    On the own-credentials bypass the recorded project is the request's own, and that falls back to
    the caller's **username** when no project header was sent, while a header naming the caller's
    personal project carries their **email**. Sent as `codemie_project` either would attribute a
    person's spend to a "project" named after them. Both are checked because they differ wherever
    the identity provider's username is not the email.
    """
    project = request_info.get(SPEND_ATTRIBUTION_PROJECT) or None
    if not project:
        return None
    if user and project in {user.username, user.email}:
        return None
    return project


def _apply_context_headers(headers: dict) -> None:
    try:
        context = litellm_context.get(None)
        if context:
            additional_headers = generate_litellm_headers_from_context(context)
            if additional_headers:
                headers.update(additional_headers)
    except LookupError:
        pass


# Proxy router for LiteLLM endpoints
# No prefix - endpoints will be registered with full paths (both /v1/* and /*)
proxy_router = APIRouter(
    tags=["LLM Proxy"],
    prefix="",
    dependencies=[],
)


def _check_cli_version(request: Request) -> None:
    """Reject CLI requests whose X-CodeMie-CLI version is below the configured minimum.

    Non-CLI requests (no header) and requests when CODEMIE_MIN_CLI_VERSION is unset
    are always allowed through.
    """
    min_version_str = config.CODEMIE_MIN_CLI_VERSION
    if not min_version_str:
        return

    cli_header = request.headers.get(HEADER_CODEMIE_CLI, "").strip()
    if not cli_header:
        return

    # Misconfigured CODEMIE_MIN_CLI_VERSION — InvalidVersion propagates as 500.
    min_version = Version(min_version_str)

    # Header is either "codemie-cli/X.Y.Z" or plain "X.Y.Z".
    version_str = cli_header.rsplit("/", 1)[-1]

    try:
        cli_version = Version(version_str)
    except InvalidVersion:
        logger.warning(
            f"Rejected proxy request: invalid CLI version header '{cli_header}', minimum required is {min_version_str}"
        )
        raise HTTPException(
            status_code=426,
            detail=(
                f"Unsupported CodeMie CLI version '{cli_header}'. "
                f"Please upgrade to CodeMie CLI {min_version_str} or higher. "
                f"{CLI_UPGRADE_HINT}"
            ),
        )

    if cli_version < min_version:
        logger.warning(f"Rejected proxy request: CLI version '{cli_version}' is below minimum '{min_version_str}'")
        raise HTTPException(
            status_code=426,
            detail=(
                f"Unsupported CodeMie CLI version '{cli_version}'. "
                f"Please upgrade to CodeMie CLI {min_version_str} or higher. "
                f"{CLI_UPGRADE_HINT}"
            ),
        )


def _validate_project_header(headers: Headers | httpx.Headers | dict, user: User | None = None) -> None:
    """Validate project header is present and non-empty.

    Requests with a default-project fallback or a valid username fallback are allowed.

    Args:
        headers: Request headers
        user: Authenticated user (optional)

    Raises:
        ProjectRequiredException: If project header is missing or empty
    """
    from codemie.core.models import Application
    from codemie.core.project_validator import ProjectRequiredException, require_valid_project

    project = headers.get(HEADER_CODEMIE_CLI_PROJECT)

    # If no header, the user's default project is used by _extract_request_info
    if not project and user and user.default_project:
        return

    # If no header, fall back to the user's username only if it actually names a project
    if not project and user and user.username and Application.find_by_id(user.username):
        return  # Valid fallback exists, allow the request

    # Validate using shared validator
    try:
        require_valid_project(project)
    except ProjectRequiredException:
        # Re-raise with CLI-specific message
        raise ProjectRequiredException(
            "Project is required for API requests. "
            "Please set the project header (X-CodeMie-Project) or configure your CLI with a valid project."
        )


# The project named by the CLI header, kept only until attribution decides whether the user may charge it.
# Never emitted: a project the user is not a member of must not appear in analytics (EPMCDME-16625 D3).
CLI_REQUESTED_PROJECT = "cli_requested_project"


async def _authorize_project_header(headers: Headers | httpx.Headers | dict, request_info: dict, user: User) -> None:
    """Reject a request whose explicit project header names a project the caller cannot use.

    Without this the header is trusted, so a removed member could keep charging the project
    budget through a leftover allocation. Only an explicit header is checked: the default-project
    and username fallbacks come from the caller's own memberships. There is no exemption for the
    integration header, because the client chooses its value.
    On success `request_info[PROJECT]` is set to the stored project name so the exact-match budget
    lookup is not missed on letter case - for members only. An admin or maintainer may name a project
    they are not a member of, but its header is ignored for billing (EPMCDME-16625 D3), so it must not
    reach the credentials lookup either, or the call runs on that project's key (AR-2).

    Raises:
        ExtendedHTTPException: 403 when the project does not exist or the caller has no access to it.
    """
    from codemie.repository.application_repository import application_repository
    from codemie.repository.user_project_repository import user_project_repository

    project = headers.get(HEADER_CODEMIE_CLI_PROJECT)
    if not project or not project.strip():
        return

    async with get_async_session() as session:
        application = await application_repository.aget_active_project_for_read(session, project)
        allowed = application is not None and user.has_access_to_application(application.name)
        if allowed and not user.is_admin_or_maintainer:
            # The auth cache holds project lists for 30s and is not cleared on every removal path,
            # so confirm the membership row still exists.
            membership = await user_project_repository.aget_by_user_and_project(session, user.id, application.name)
            allowed = membership is not None

    if not allowed:
        logger.warning(f"proxy_project_access_denied: user_id={user.id!r} project_name={project[:200]!r}")
        # Same answer for a missing and a forbidden project, so existence is not disclosed.
        raise ExtendedHTTPException(
            code=403,
            message="Access to the project is denied",
            details="The project in the request does not exist or you are not a member of it.",
            help="Use a project you are assigned to (X-CodeMie-Project header or CLI profile), "
            "or ask a project admin to add you.",
        )

    if member_spelling(application.name, member_projects(user)) is not None:
        request_info[PROJECT] = application.name


async def _resolve_integration_credentials(request_info: dict, user: User) -> ResolvedLiteLLMUserCredentials | None:
    from sqlalchemy.exc import SQLAlchemyError

    integration_id = request_info.get(INTEGRATION)
    if not integration_id or not integration_id.strip():
        return None

    project_name = request_info.get(PROJECT) if request_info.get(CLI_REQUESTED_PROJECT) else None
    try:
        return await asyncio.to_thread(
            resolve_integration_credentials, integration_id, user_id=user.id, project_name=project_name
        )
    except IntegrationHeaderError as e:
        logger.warning(
            f"proxy_integration_access_denied: user_id={user.id!r} project_name={project_name!r} "
            f"reason={e.rejection} integration_id={integration_id[:200]!r}"
        )
        raise _integration_rejected(e, project_name) from None
    except SQLAlchemyError as e:
        logger.warning(
            f"proxy_integration_check_unavailable: user_id={user.id!r} "
            f"integration_id={integration_id[:200]!r} exception_type={type(e).__name__}"
        )
        raise ExtendedHTTPException(
            code=503,
            message="Integration check is temporarily unavailable",
            details="The integration in the request could not be checked because the database is unavailable.",
            help="Retry the request in a moment.",
        ) from None


def _integration_rejected(error: IntegrationHeaderError, project_name: str | None) -> ExtendedHTTPException:
    if error.rejection is IntegrationHeaderRejection.PROJECT_MISMATCH:
        return ExtendedHTTPException(
            code=403,
            message="The integration belongs to another project",
            details=f"Your integration belongs to project {error.integration_project!r}, "
            f"but the request runs under project {project_name!r}.",
            help="Send the integration's project in the X-CodeMie-Project header (you must be a member of it), "
            "or use a global integration.",
        )
    if error.rejection in (IntegrationHeaderRejection.EMPTY_KEY, IntegrationHeaderRejection.DECRYPT_FAILED):
        return ExtendedHTTPException(
            code=400,
            message="The key of your LiteLLM integration is missing or unreadable",
            details="The integration in the request is yours, but its API key cannot be used.",
            help="Retry the request, and re-save the integration with its API key if the error persists.",
        )
    return ExtendedHTTPException(
        code=403,
        message="Access to the integration is denied",
        details="The integration in the request does not exist or you cannot use it.",
        help="Use your own LiteLLM integration for this project, or remove codeMieIntegration from your CLI profile.",
    )


def _extract_request_info(headers: Headers | httpx.Headers | dict, user: User | None = None) -> dict:
    """Extract request metadata from headers (uses codemie constants).

    Note: Project header is validated by _validate_project_header before this function.
    """
    requested_project = headers.get(HEADER_CODEMIE_CLI_PROJECT) or None
    # Credential lookup, the personal-key bypass and analytics read PROJECT before attribution runs, so it
    # never names a project the user is not a member of (EPMCDME-16625 D3); the raw header is kept only for
    # attribution to log it as ignored.
    header_project = (
        member_spelling(requested_project, member_projects(user)) if user is not None else requested_project
    )
    project = header_project or (user.default_project if user else None) or (user.username if user else "")
    return {
        CLIENT_TYPE: headers.get(HEADER_CODEMIE_CLIENT, UNKNOWN),
        SESSION_ID: headers.get(HEADER_CODEMIE_SESSION_ID, str(uuid.uuid4())),
        REQUEST_ID: headers.get(HEADER_CODEMIE_REQUEST_ID, str(uuid.uuid4())),
        LLM_MODEL: headers.get(HEADER_CODEMIE_CLI_MODEL, UNKNOWN),
        USER_AGENT: headers.get("User-Agent", UNKNOWN),
        CODEMIE_CLI: headers.get(HEADER_CODEMIE_CLI, ""),
        CHROME_EXTENSION: headers.get(HEADER_CODEMIE_CHROME_EXTENSION, ""),
        BRANCH: decode_attribution_header(headers.get(HEADER_CODEMIE_CLI_BRANCH, "")) or "",
        REPOSITORY: decode_attribution_header(headers.get(HEADER_CODEMIE_CLI_REPOSITORY, "")) or "",
        PROJECT: project,
        CLI_REQUESTED_PROJECT: requested_project,
        INTEGRATION: headers.get(HEADER_CODEMIE_INTEGRATION) or None,
    }


@dataclass(frozen=True)
class ProxyCaller:
    """Who a proxied call runs as and how it is attributed, as a route's caller dependency resolved it.

    `request_info` is this request's own dict: the proxy core fills in the model and attribution results.
    `strip_headers` are lowercase inbound header names this route never forwards downstream, and
    `strip_prefixes` lowercase name prefixes it never forwards. `strip_body_fields` are top-level JSON body
    keys it never forwards, and when set a non-empty body that is not a JSON object is refused with a 400 (its fields
    could not be stripped); the default (every user route) leaves the body byte-identical. `extra_headers` are set
    downstream last, over anything inbound or context-derived; the default (every user route) adds none.
    `refuse_redirects`, when set, turns an upstream 3xx into a 502 so the caller never follows LiteLLM's
    redirect to another host; the default (every user route) relays it. `on_error_response`, when set, is
    awaited with `(status, body, request_info)` before a non-streaming error response (status >= 400) is
    returned; it only reads, and the response goes back unchanged. The default (every user route) is none.
    `no_retry_on_budget`, when set, makes a non-streaming budget refusal (status >= 400, `error.type ==
    "budget_exceeded"`) carry `x-should-retry: false`, replacing any forwarded value, so the caller's client does
    not retry it; status and body are untouched. The default (every user route) adds none.
    `model_check_project` names the project whose models the call is held to, whoever pays; it is never an input to
    attribution. None (every user route) takes the project from `request_info` (`proxy_access_project`).
    """

    user: User
    request_info: dict[str, Any]
    strip_headers: frozenset[str] = frozenset()
    strip_prefixes: tuple[str, ...] = ()
    strip_body_fields: frozenset[str] = frozenset()
    extra_headers: Mapping[str, str] = field(default_factory=dict)
    refuse_redirects: bool = False
    on_error_response: Callable[[int, bytes, dict[str, Any]], Awaitable[None]] | None = None
    no_retry_on_budget: bool = False
    model_check_project: str | None = None


async def user_proxy_caller(request: Request, user: User = Depends(authenticate)) -> ProxyCaller:
    """Caller dependency of the user routes: attribution from the CodeMie request headers, as before."""
    _check_cli_version(request)
    # Rejects requests without a valid project, exempts background consumers
    _validate_project_header(request.headers, user)
    request_info = _extract_request_info(request.headers, user)
    await _authorize_project_header(request.headers, request_info, user)
    return ProxyCaller(user=user, request_info=request_info)


async def _read_request_body(request: Request) -> tuple[bytes, dict]:
    """Read and parse the request body.

    Returns:
        (body_bytes, body_json): Raw bytes and parsed JSON (empty dict if not JSON)
    """
    body_bytes = await request.body()
    body_json = {}
    try:
        body_json = json.loads(body_bytes)
    except json.JSONDecodeError as e:
        logger.debug(f"Invalid JSON in request body: {e}")
    except Exception as e:
        logger.debug(f"Failed to parse request body: {e}")
    return body_bytes, body_json


NON_JSON_OBJECT_BODY = "Request body must be a JSON object"


def _is_json_object_body(body_bytes: bytes, body_json: Any) -> bool:
    """True for an empty body or one that parses as a JSON object (`_read_request_body` maps a parse failure to {})."""
    if not body_bytes.strip():
        return True
    if not isinstance(body_json, dict):
        return False
    if body_json:
        return True
    try:
        return isinstance(json.loads(body_bytes), dict)
    except ValueError:
        return False


def _strip_body_fields(body_bytes: bytes, body_json: Any, fields: frozenset[str]) -> tuple[bytes, Any]:
    """Drop `fields` from a JSON-object body; the bytes are re-serialized only when a key was dropped.

    With `fields` set, a non-empty body that is not a JSON object (multipart, text, a JSON array, unparseable bytes)
    is refused with a 400: its fields cannot be stripped, so it is never forwarded. Logs the dropped key names, never
    values.
    """
    if not fields:
        return body_bytes, body_json
    if not _is_json_object_body(body_bytes, body_json):
        logger.info("LLM proxy refused a caller body that is not a JSON object")
        raise HTTPException(status_code=400, detail=NON_JSON_OBJECT_BODY)
    if not isinstance(body_json, dict):
        return body_bytes, body_json
    dropped = sorted(fields.intersection(body_json))
    if not dropped:
        return body_bytes, body_json
    cleaned = {key: value for key, value in body_json.items() if key not in fields}
    logger.info(f"LLM proxy dropped caller body fields: fields={dropped}")
    return json.dumps(cleaned).encode(), cleaned


def _extract_model(
    body_json: dict,
    request_info: dict,
    path_params: dict | None = None,
) -> str | None:
    """Resolve the LLM model name from available sources, in priority order:

    1. Request body "model" field (OpenAI-style: /v1/chat/completions, /v1/messages, etc.)
    2. URL path parameter "model_name" (Gemini-style: /v1beta/models/{model_name}:generateContent)
    3. Request header (HEADER_CODEMIE_CLI_MODEL)
    4. None — unresolvable (e.g. GET /v1/models, GET /health); omitted from metrics

    Returns:
        Resolved model name, or None if unresolvable
    """
    if model := body_json.get("model"):
        logger.debug(f"Extracted model from request body: {model}")
        return model

    if path_params and (model := path_params.get("model_name")):
        logger.debug(f"Extracted model from URL path params: {model}")
        return model

    if (header_model := request_info.get(LLM_MODEL)) and header_model != UNKNOWN:
        logger.debug(f"Extracted model from request header: {header_model}")
        return header_model

    return None


def _stream_body_bytes(body_bytes: bytes):
    async def passthrough():
        yield body_bytes

    return passthrough()


@dataclass(slots=True)
class BudgetAvailability:
    user_budget_ids: dict[str, str | None] = field(default_factory=dict)
    project_scopes: set[BudgetCategory] = field(default_factory=set)


async def _probe_project_budget_scopes(project_name: str | None, user_id: str) -> set[BudgetCategory]:
    """Delegates to the shared funded probe so web and CLI use one definition (EPMCDME-16625)."""
    from codemie.service.budget.budget_resolution_service import probe_project_budget_scopes

    # The shared probe speaks the core enum; this router compares against the LiteLLM one.
    return {BudgetCategory(scope.value) for scope in await probe_project_budget_scopes(project_name, user_id)}


async def _resolve_budget_availability(
    user: User,
    request_info: dict,
    *,
    include_project: bool = True,
    user_budget_ids: dict[str, str | None] | None = None,
) -> BudgetAvailability:
    """The user's budget ids and the project's funded categories; pass ``user_budget_ids`` already read once for
    the request, so a failing lookup is not waited for again on every attribution step (final review AR-6)."""
    project = (request_info.get(PROJECT) or None) if include_project else None
    if user_budget_ids is None:
        user_budget_ids = await budget_service.get_all_category_budget_ids_for_request(user.id)
    return BudgetAvailability(
        user_budget_ids=user_budget_ids,
        project_scopes=await _probe_project_budget_scopes(project, user.id),
    )


def _flag_personal_budget_fallback(
    user: User,
    request_info: dict,
    availability: BudgetAvailability,
    *,
    project_budget_used: bool | None = None,
) -> None:
    """Record that a named project had no budget for this user, so spend goes to personal/default.

    Monitoring reads the flag: usage that names no project is reported under the personal project, with the
    original project kept as budget_fallback_from (EPMCDME-15111 AC6/AC10). request_info[PROJECT] is left
    untouched because credential and runtime lookups still key on it.
    """
    project = request_info.get(PROJECT)
    funded = bool(availability.project_scopes) if project_budget_used is None else project_budget_used
    if funded or not project or any(same_project_name(project, name) for name in (user.username, user.email)):
        return
    # Attribution may already have moved the charge from the requested project to the default project;
    # keep the originally targeted project and record that the personal budget paid in the end.
    outcome = charge_outcome([request_info.get(MetricsAttributes.BUDGET_FALLBACK_FROM) or project], None)
    _write_charge_outcome(request_info, outcome)
    logger.info(
        f"budget_event=budget_attribution_fallback component=proxy_router user_id={user.id!r} "
        f"username={user.username!r} fallback_from_project={outcome.fallback_from!r} runtime_project={project!r} "
        f"charged_scope='personal'"
    )


def _write_charge_outcome(request_info: dict, outcome: ChargeOutcome) -> None:
    """Record a charge outcome on request_info, where proxy metrics read it.

    No fallback also drops the funding-unknown mark: it qualifies a fallback, as on the web path, so a target that
    paid after a failed check is not flagged.
    """
    if outcome.fallback_kind is None:
        request_info.pop(MetricsAttributes.BUDGET_FALLBACK_FROM, None)
        request_info.pop(MetricsAttributes.BUDGET_FALLBACK_KIND, None)
        request_info.pop(MetricsAttributes.BUDGET_FUNDING_UNKNOWN, None)
        return
    request_info[MetricsAttributes.BUDGET_FALLBACK_FROM] = outcome.fallback_from
    request_info[MetricsAttributes.BUDGET_FALLBACK_KIND] = outcome.fallback_kind.value


def _budget_check_unavailable(user: User, reason: Exception) -> ExtendedHTTPException:
    """The 503 a CLI request gets when its budget cannot be checked because the database pool is exhausted."""
    logger.warning(
        f"budget_event=funded_check_aborted component=proxy_router user_id={user.id!r} "
        f"username={user.username!r} reason={reason}"
    )
    return ExtendedHTTPException(
        code=503,
        message="Budget check is temporarily unavailable",
        details="The budget for this request could not be checked because the service is overloaded.",
        help="Retry the request in a moment.",
    )


async def _runtime_step_availability(
    user: User, request_info: dict, *, include_project: bool, user_budget_ids: dict[str, str | None]
) -> BudgetAvailability:
    """Availability for one step of the runtime walk; a pool checkout timeout fails as the decision walk does."""
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError

    try:
        return await _resolve_budget_availability(
            user, request_info, include_project=include_project, user_budget_ids=user_budget_ids
        )
    except PoolTimeoutError as e:
        raise _budget_check_unavailable(user, e) from e


async def _project_funds_request(
    user: User, request_info: dict, project: str, user_budget_ids: dict[str, str | None] | None = None
) -> bool:
    """Whether the project pays for this request: funded in the category the request will actually use.

    A pool checkout timeout stops the walk instead of counting as unknown funding: every later step would wait for
    the same pool again, so the request fails at once (final review AR-6).
    """
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError

    probe_info = {**request_info, PROJECT: project}
    try:
        availability = await _resolve_budget_availability(user, probe_info, user_budget_ids=user_budget_ids)
    except PoolTimeoutError as e:
        raise FundingCheckAborted(f"database pool exhausted while checking project {project!r}") from e
    category, _username, _budget_id, _model = _resolve_tracking_identity(
        user=user, request_info=probe_info, availability=availability
    )
    return category in availability.project_scopes


async def _apply_budget_attribution(
    user: User, request_info: dict, user_budget_ids: dict[str, str | None] | None = None
) -> AttributionDecision:
    """Pick the project this CLI/IDE request is charged to: target -> default project -> personal (EPMCDME-16625).

    The header project is honoured only for its members; otherwise it is ignored, logged and kept out of
    analytics. request_info[PROJECT] becomes the charged project (the personal project when the personal budget pays).
    """
    requested = request_info.pop(CLI_REQUESTED_PROJECT, None)
    attribution_input = attribution_input_for_user(user, kind=AssetKind.CLI, cli_project=requested)

    async def is_funded(project: str) -> bool:
        return await _project_funds_request(user, request_info, project, user_budget_ids)

    try:
        decision = await aresolve_attribution(attribution_input, is_funded)
    except FundingCheckAborted as e:
        raise _budget_check_unavailable(user, e) from e
    if decision.ignored_cli_project:
        logger.info(
            f"budget_event=cli_project_header_ignored component=proxy_router user_id={user.id!r} "
            f"username={user.username!r} ignored_project={decision.ignored_cli_project!r} reason=not_a_member"
        )
    # When the personal budget pays, name it as the web path does: its email-named personal project, which metrics
    # show when no project was named. The LiteLLM customer stays the username.
    request_info[PROJECT] = decision.charged_project or user.email or user.username
    if decision.funding_unknown and decision.fallback_kind is not None:
        # Sent with metrics so fallbacks decided while funding was unreadable can be filtered (final review AR-2).
        request_info[MetricsAttributes.BUDGET_FUNDING_UNKNOWN] = True
    if decision.fallback_kind is not None:
        request_info[MetricsAttributes.BUDGET_FALLBACK_FROM] = decision.targeted_project
        request_info[MetricsAttributes.BUDGET_FALLBACK_KIND] = decision.fallback_kind.value
        logger.info(
            f"budget_event=budget_attribution_fallback component=proxy_router user_id={user.id!r} "
            f"username={user.username!r} fallback_from_project={decision.targeted_project!r} "
            f"charged_scope={decision.fallback_kind.value!r} charged_project={decision.charged_project!r} "
            f"funding_unknown={decision.funding_unknown}"
        )
    return decision


def _runtime_steps(decision: AttributionDecision) -> list[str]:
    """Projects the stream may charge, in order: the charged project, then the walk's later project steps (AR-1).

    When a funded check failed, every project step is checked again from the target, as model construction does on
    web, so a passing database error does not move the charge to the personal budget.
    """
    if decision.funding_unknown:
        return list(decision.candidates)
    charged = decision.charged_project
    if charged is None:
        return []
    if charged in decision.candidates:
        return list(decision.candidates[decision.candidates.index(charged) :])
    return [charged]


def _resolve_tracking_identity(
    *,
    user: User,
    request_info: dict,
    availability: BudgetAvailability,
) -> tuple[BudgetCategory, str, str | None, str]:
    llm_model = request_info.get(LLM_MODEL, UNKNOWN)
    username = get_premium_username(user.username, llm_model)
    premium_budget_id = availability.user_budget_ids.get(BudgetCategory.PREMIUM_MODELS.value)
    if username is not None and BudgetCategory.PREMIUM_MODELS in availability.project_scopes:
        logger.debug(
            f"budget_event=runtime_category_selected component=proxy_router user_id={user.id!r} "
            f"username={user.username!r} project_name={request_info.get(PROJECT)!r} "
            f"budget_category={BudgetCategory.PREMIUM_MODELS.value!r} budget_id={premium_budget_id!r} "
            f"model={llm_model!r} reason=project_premium_available"
        )
        return BudgetCategory.PREMIUM_MODELS, username, premium_budget_id, llm_model

    if not availability.project_scopes:
        premium_budget_id = premium_budget_id or get_category_budget_id(BudgetCategory.PREMIUM_MODELS)

    if username is not None and premium_budget_id and not availability.project_scopes:
        logger.debug(
            f"budget_event=runtime_category_selected component=proxy_router user_id={user.id!r} "
            f"username={user.username!r} project_name={request_info.get(PROJECT)!r} "
            f"budget_category={BudgetCategory.PREMIUM_MODELS.value!r} budget_id={premium_budget_id!r} "
            f"model={llm_model!r} reason=premium_model"
        )
        return BudgetCategory.PREMIUM_MODELS, username, premium_budget_id, llm_model

    return _resolve_non_premium_tracking_identity(
        user=user,
        request_info=request_info,
        availability=availability,
        llm_model=llm_model,
    )


def _is_cli_request(request_info: dict) -> bool:
    return bool(request_info.get(CODEMIE_CLI)) or request_info.get(CLIENT_TYPE) in {
        "codemie-cli",
        "codemie_cli",
    }


def _classify_proxy_traffic(user: User, request_info: dict) -> BudgetCategory:
    """What KIND of traffic this proxied call is, independent of which budget pays for it.

    **The resolvers below deliberately tangle the two questions and this one deliberately does not.**
    They pick a category *in order to select a budget*, so a CLI call with no CLI budget available is
    billed as platform - correct there, because the category must agree with what was billed. On the
    own-credentials bypass no CodeMie budget is consulted, so asking them would answer `platform` for
    everything, **including CLI traffic** - and `attr_category = 'cli'` is the native discriminator a
    CLI-scoped report depends on, so that bucket would quietly empty for every bypass user.

    Do not rewire the budget-selecting resolvers onto this function.
    """
    llm_model = request_info.get(LLM_MODEL, UNKNOWN)
    if get_premium_username(user.username, llm_model) is not None:
        return BudgetCategory.PREMIUM_MODELS
    if _is_cli_request(request_info):
        return BudgetCategory.CLI
    return BudgetCategory.PLATFORM


def _resolve_cli_tracking_identity(
    *,
    user: User,
    request_info: dict,
    availability: BudgetAvailability,
    llm_model: str,
) -> tuple[BudgetCategory, str, str | None, str] | None:
    from codemie.enterprise.litellm.budget_categories import build_user_id

    project_has_budget = bool(availability.project_scopes)
    cli_budget_id = availability.user_budget_ids.get(BudgetCategory.CLI.value)
    configured_cli_budget_id = None if project_has_budget else get_category_budget_id(BudgetCategory.CLI)
    if project_has_budget:
        cli_available = BudgetCategory.CLI in availability.project_scopes
    else:
        cli_available = bool(cli_budget_id or configured_cli_budget_id)
    if not cli_available:
        return None

    selected_budget_id = cli_budget_id if project_has_budget else (cli_budget_id or configured_cli_budget_id)
    logger.debug(
        f"budget_event=runtime_category_selected component=proxy_router user_id={user.id!r} "
        f"username={user.username!r} project_name={request_info.get(PROJECT)!r} "
        f"budget_category={BudgetCategory.CLI.value!r} "
        f"budget_id={selected_budget_id!r} "
        f"model={llm_model!r} reason={'project_cli_available' if project_has_budget else 'cli_request'}"
    )
    return (
        BudgetCategory.CLI,
        build_user_id(user.username, BudgetCategory.CLI),
        selected_budget_id,
        llm_model,
    )


def _resolve_non_premium_tracking_identity(
    *,
    user: User,
    request_info: dict,
    llm_model: str,
    availability: BudgetAvailability | None = None,
    category_budget_ids: dict[str, str | None] | None = None,
) -> tuple[BudgetCategory, str, str | None, str]:
    availability = availability or BudgetAvailability(user_budget_ids=category_budget_ids or {})
    cli_tracking_identity = None
    if _is_cli_request(request_info):
        cli_tracking_identity = _resolve_cli_tracking_identity(
            user=user,
            request_info=request_info,
            availability=availability,
            llm_model=llm_model,
        )

    if cli_tracking_identity is not None:
        return cli_tracking_identity

    project_has_budget = bool(availability.project_scopes)
    logger.debug(
        f"budget_event=runtime_category_selected component=proxy_router user_id={user.id!r} "
        f"username={user.username!r} project_name={request_info.get(PROJECT)!r} "
        f"budget_category={BudgetCategory.PLATFORM.value!r} "
        f"budget_id={availability.user_budget_ids.get(BudgetCategory.PLATFORM.value)!r} "
        f"model={llm_model!r} reason={'project_platform_default' if project_has_budget else 'platform_default'}"
    )
    return (
        BudgetCategory.PLATFORM,
        user.username,
        availability.user_budget_ids.get(BudgetCategory.PLATFORM.value),
        llm_model,
    )


def _reject_form_body_for_own_key(
    headers: Headers, user: User, user_credentials: ResolvedLiteLLMUserCredentials | None
) -> None:
    if user_credentials is None or not user_credentials.is_personal:
        return
    form_content_type = next((value for value in headers.getlist("content-type") if is_form_media_type(value)), None)
    if form_content_type is None:
        return
    media_type = form_content_type.partition(";")[0].strip()
    logger.warning(f"proxy_own_key_form_body_rejected: user_id={user.id!r} media_type={media_type!r}")
    raise ExtendedHTTPException(
        code=400,
        message="Form request bodies are not supported with a personal LiteLLM key",
        details="Requests that use your own LiteLLM integration must send a JSON body.",
        help="Send the request body as application/json.",
    )


async def _resolve_bypass_mode_stream(body_bytes: bytes):
    return _stream_body_bytes(strip_end_user_fields(body_bytes))


async def _resolve_step_runtime(step: str | None, *, user: User, category: BudgetCategory, request_info: dict):
    """The project budget runtime for one step of the walk; the personal step (None) has none."""
    if step is None:
        return None
    return await _resolve_project_budget_runtime(user=user, category=category, request_info=request_info)


def _record_personal_fallback_origin(request_info: dict, decision: AttributionDecision) -> None:
    """Every project step was tried; the personal fallback names where the request was aimed first."""
    if not request_info.get(MetricsAttributes.BUDGET_FALLBACK_FROM):
        request_info[MetricsAttributes.BUDGET_FALLBACK_FROM] = decision.targeted_project


def _record_paying_step(user: User, request_info: dict, decision: AttributionDecision, *, paying_step: str) -> None:
    """Correct the fallback fields when the runtime walk paid at another step than the decision (AR-1).

    The decision's own step keeps what attribution recorded; any other step is named by charge_outcome.
    """
    if paying_step == decision.charged_project:
        return
    outcome = charge_outcome(decision.candidates, paying_step)
    _write_charge_outcome(request_info, outcome)
    if outcome.fallback_kind is not None:
        logger.info(
            f"budget_event=budget_attribution_fallback component=proxy_router user_id={user.id!r} "
            f"username={user.username!r} fallback_from_project={outcome.fallback_from!r} "
            f"runtime_project={decision.charged_project!r} charged_scope={outcome.fallback_kind.value!r} "
            f"charged_project={paying_step!r}"
        )


async def _guard_personal_charge_for_cli(
    *, user: User, request_info: dict, decision: AttributionDecision, user_budget_ids: dict[str, str | None]
) -> None:
    """Reject a personal charge the service-account budget guard does not allow for this CLI request."""

    def resolve_category(categories):
        availability = BudgetAvailability(user_budget_ids=user_budget_ids, project_scopes=categories)
        return _resolve_tracking_identity(user=user, request_info=request_info, availability=availability)[0]

    await guard_personal_charge(
        user_id=user.id,
        project=decision.candidates[0] if decision.candidates else None,
        project_named=decision.named_project is not None,
        personal_project=None if decision.candidates else decision.targeted_project,
        resolve_category=resolve_category,
        component="proxy_router",
    )


class _AttributionStep(NamedTuple):
    """What one step of the budget walk resolved: its tracking identity and, for a project step, its runtime."""

    availability: BudgetAvailability
    category: BudgetCategory
    username: str
    tracking_budget_id: str | None
    llm_model: str
    project_name: str | None
    project_runtime: Any


async def _resolve_attribution_step(
    user: User, request_info: dict, step: str | None, user_budget_ids: dict
) -> _AttributionStep:
    """Resolve one step of the walk (a project, or None for the personal step), recording it on `request_info`."""
    if step is not None:
        request_info[PROJECT] = step
    availability = await _runtime_step_availability(
        user, request_info, include_project=step is not None, user_budget_ids=user_budget_ids
    )
    category, username, tracking_budget_id, llm_model = _resolve_tracking_identity(
        user=user,
        request_info=request_info,
        availability=availability,
    )
    # Carried to the header builder on `request_info` so the attribution header names the category this
    # routing chose rather than deriving it a second time - a second derivation is a second answer the
    # first time either branch changes. Recorded before the project-budget branch returns: a project's
    # call left without it would carry no identity at all, and its row would depend on the customer key
    # being parseable to be attributed.
    request_info[SPEND_ATTRIBUTION_CATEGORY] = category.value

    project_runtime = await _resolve_step_runtime(step, user=user, category=category, request_info=request_info)
    project_name = request_info.get(PROJECT) or None
    return _AttributionStep(
        availability, category, username, tracking_budget_id, llm_model, project_name, project_runtime
    )


def _personal_spend_scope(category: BudgetCategory, username: str | None) -> str | None:
    """The spend scope of a call the person's own customer pays for.

    Scope user only when a customer id will be applied (`_create_global_budget_body_stream` sets one for a
    non-blank username); without one no personal budget is named, so the scope is unknown.
    """
    if category == BudgetCategory.PREMIUM_MODELS:
        return SPEND_SCOPE_PREMIUM
    return SPEND_SCOPE_USER if username and username.strip() else None


async def _user_credentials_stream(
    body_bytes: bytes, user: User, request_info: dict, user_credentials: ResolvedLiteLLMUserCredentials | None
):
    """Bypass stream for personal credentials; None when budget resolution runs (logged for others)."""
    if user_credentials is None:
        return None
    if user_credentials.is_personal:
        logger.info(
            f"budget_event=runtime_mode_selected component=proxy_router user_id={user.id!r} "
            f"username={user.username!r} project_name={request_info.get(PROJECT)!r} "
            f"mode={RuntimeBudgetMode.USER_CREDENTIALS_BYPASS.value!r} "
            f"reason=user_credentials setting_alias={user_credentials.alias!r}"
        )
        # **Enforcement is bypassed; attribution is not.** The row still names who made the call, so
        # `attr_user_id` is populated rather than left NULL forever - a NULL there makes the
        # project-member holder blind to this traffic and leaves the rest depending on the alias set.
        # Classified by traffic kind, since no budget is selected on this path to agree with.
        request_info[SPEND_ATTRIBUTION_CATEGORY] = _classify_proxy_traffic(user, request_info).value
        request_info[SPEND_ATTRIBUTION_PROJECT] = request_info.get(PROJECT) or None
        request_info[SPEND_SCOPE] = SPEND_SCOPE_USER
        return await _resolve_bypass_mode_stream(body_bytes)

    logger.info(
        f"budget_event=runtime_mode_selected component=proxy_router user_id={user.id!r} "
        f"username={user.username!r} project_name={request_info.get(PROJECT)!r} "
        f"mode=budget_resolution alias={user_credentials.alias!r} "
        f"reason=non_personal_credentials_bypass_skipped"
    )
    return None


async def _resolve_budget_attribution_stream(
    body_bytes: bytes,
    user: User,
    request_info: dict,
    user_credentials: ResolvedLiteLLMUserCredentials | None = None,
    charges_budget: bool = True,
):
    """
    Create the request body stream and record the LiteLLM customer id for budget attribution.

    When a dedicated proxy budget applies, the LiteLLM customer id is derived as
    ``{user.username}_{budget_name}`` so that spend is attributed to a separate budget
    identity. Premium-model attribution takes precedence; otherwise proxy requests may
    use the dedicated proxy budget. If neither feature applies, the standard
    ``user.username`` is used.

    Args:
        body_bytes: Buffered request body
        user: Authenticated user
        request_info: Request metadata

    Returns:
        AsyncGenerator: Body stream with the request body unchanged
    """
    bypass = await _user_credentials_stream(body_bytes, user, request_info, user_credentials)
    if bypass is not None:
        return bypass

    # Read once per request: on a database failure the lookup is not cached, and each step would wait for it again.
    user_budget_ids = await budget_service.get_all_category_budget_ids_for_request(user.id)
    decision = await _apply_budget_attribution(user, request_info, user_budget_ids)
    # When attribution chose the personal budget there is no project budget to resolve: request_info[PROJECT] then
    # names the personal project only for analytics, and must never be probed or provisioned as a project budget.
    steps = _runtime_steps(decision)
    for step in steps or [None]:
        resolved = await _resolve_attribution_step(user, request_info, step, user_budget_ids)
        availability, category, username, tracking_budget_id, llm_model, project_name, project_runtime = resolved
        if project_runtime is not None:
            _record_paying_step(user, request_info, decision, paying_step=step)
            request_info[SPEND_ATTRIBUTION_PROJECT] = project_name
            request_info[SPEND_SCOPE] = (
                SPEND_SCOPE_PREMIUM if category == BudgetCategory.PREMIUM_MODELS else SPEND_SCOPE_PROJECT
            )
            return await _create_project_runtime_body_stream(
                body_bytes=body_bytes,
                user=user,
                request_info=request_info,
                category=category,
                llm_model=llm_model,
                project_name=project_name,
                project_runtime=project_runtime,
            )

    if charges_budget:
        await _guard_personal_charge_for_cli(
            user=user, request_info=request_info, decision=decision, user_budget_ids=user_budget_ids
        )
    if steps:
        _record_personal_fallback_origin(request_info, decision)
    # The person's own customer pays; the row names the project only as where the call was made.
    request_info[SPEND_ATTRIBUTION_PROJECT] = decision.named_project
    request_info[SPEND_SCOPE] = _personal_spend_scope(category, username)
    _flag_personal_budget_fallback(user, request_info, availability, project_budget_used=False)
    return await _create_global_budget_body_stream(
        body_bytes=body_bytes,
        user=user,
        request_info=request_info,
        category=category,
        username=username,
        tracking_budget_id=tracking_budget_id,
        llm_model=llm_model,
        project_name=project_name,
    )


async def _create_project_runtime_body_stream(
    *,
    body_bytes: bytes,
    user: User,
    request_info: dict,
    category: BudgetCategory,
    llm_model: str,
    project_name: str | None,
    project_runtime,
):
    """Handle body stream creation when a project-scoped budget runtime applies."""
    selection = select_runtime_budget_mode(
        has_user_litellm_credentials=False,
        project_name=project_name,
        project_member_tracking_enabled=True,
        resolved_project_budget=True,
    )
    if selection.mode != RuntimeBudgetMode.PROJECT_BUDGET_WITH_MEMBER_TRACKING:
        logger.debug(
            f"budget_event=runtime_mode_selected component=proxy_router user_id={user.id!r} "
            f"username={user.username!r} project_name={project_name!r} "
            f"budget_category={category.value!r} model={llm_model!r} "
            f"mode={selection.mode.value!r} reason=project_key_only"
        )
        return _stream_body_bytes(body_bytes)

    project_runtime_username = project_runtime.headers.get(LITELLM_CUSTOMER_ID_HEADER)
    if not isinstance(project_runtime_username, str) or not project_runtime_username:
        raise RuntimeError(
            f"Project member runtime selected but provider returned no runtime user for {project_name!r}"
        )
    logger.debug(
        f"budget_event=runtime_mode_selected component=proxy_router user_id={user.id!r} "
        f"username={user.username!r} project_name={project_name!r} "
        f"budget_category={category.value!r} model={llm_model!r} "
        f"mode={selection.mode.value!r} provider_member_ref={project_runtime_username!r} "
        f"litellm_customer_key={project_runtime_username!r}"
    )
    if project_runtime_username.strip():
        request_info["litellm_customer_id"] = project_runtime_username
    return _stream_body_bytes(body_bytes)


async def _create_global_budget_body_stream(
    *,
    body_bytes: bytes,
    user: User,
    request_info: dict,
    category: BudgetCategory,
    username: str,
    tracking_budget_id: str | None,
    llm_model: str,
    project_name: str | None,
):
    """Handle body stream creation for the global/personal budget path."""
    budget_id = tracking_budget_id or get_category_budget_id(category)

    if budget_id:
        logger.debug(
            f"budget_event=runtime_mode_selected component=proxy_router user_id={user.id!r} "
            f"username={user.username!r} project_name={project_name!r} "
            f"budget_category={category.value!r} budget_id={budget_id!r} model={llm_model!r} "
            f"mode={RuntimeBudgetMode.GLOBAL_OR_PERSONAL_BUDGET.value!r}"
        )

    logger.debug(
        f"budget_event=runtime_budget_customer_resolved component=proxy_router user_id={user.id!r} "
        f"username={user.username!r} provider_member_ref={username!r} "
        f"litellm_customer_key={username!r} budget_category={category.value!r} "
        f"budget_id={budget_id!r} model={llm_model!r}"
    )

    customer = await asyncio.to_thread(check_user_budget, username=username, budget_id=budget_id, user_id=user.id)
    await budget_service.track_proxy_budget_assignment_for_request(
        user_id=user.id,
        category=category,
        budget_id=resolve_mirrored_budget_id(customer, category),
    )
    username_is_valid = bool(username and username.strip())
    if username_is_valid:
        request_info["litellm_customer_id"] = username

    return _stream_body_bytes(body_bytes)


async def _resolve_project_budget_runtime(user: User, category: BudgetCategory, request_info: dict):
    """Resolve project-scoped budget runtime overrides, falling back to global behavior."""
    project_name = request_info.get(PROJECT) or None
    if not project_name:
        logger.debug(
            f"budget_event=budget_resolution_global_fallback component=proxy_router user_id={user.id!r} "
            f"username={user.username!r} project_name={project_name!r} budget_category={category.value!r} "
            f"reason=missing_project_name"
        )
        return None

    core_category = CoreBudgetCategory(category.value)
    logger.debug(
        f"budget_event=runtime_project_budget_resolution_started component=proxy_router user_id={user.id!r} "
        f"username={user.username!r} project_name={project_name!r} budget_category={category.value!r} "
        f"model={request_info.get(LLM_MODEL)!r}"
    )
    await ensure_project_member_runtime_ready(
        user_id=user.id,
        username=user.username,
        project_name=project_name,
        budget_category=core_category,
    )

    async with get_async_session() as session:
        resolved = await budget_resolution_service.resolve(
            session,
            user_id=user.id,
            project_name=project_name,
            budget_category=core_category,
        )
    logger.debug(
        f"budget_event=runtime_budget_resolved component=proxy_router user_id={user.id!r} "
        f"username={user.username!r} project_name={project_name!r} "
        f"budget_category={category.value!r} scope={resolved.scope.value!r} "
        f"budget_id={resolved.budget_id!r} effective_budget_id={resolved.effective_budget_id!r} "
        f"shared_budget_id={resolved.shared_budget_id!r} override_budget_id={resolved.override_budget_id!r} "
        f"allocation_id={resolved.member_allocation_id!r} model={request_info.get(LLM_MODEL)!r}"
    )

    provider_result = await budget_resolution_service.dispatch_runtime(
        resolved, user_id=user.id, username=user.username, model=request_info.get(LLM_MODEL)
    )
    if provider_result is None:
        logger.debug(
            f"budget_event=runtime_project_budget_resolution_skipped component=proxy_router user_id={user.id!r} "
            f"username={user.username!r} project_name={project_name!r} budget_category={category.value!r} "
            f"reason=no_provider_result"
        )
        return None

    if provider_result.headers:
        request_info["budget_provider_headers"] = provider_result.headers
    if provider_result.api_key:
        request_info["budget_provider_api_key"] = provider_result.api_key
    if provider_result.base_url:
        request_info["budget_provider_base_url"] = provider_result.base_url
    logger.debug(
        f"budget_event=runtime_provider_overrides_applied component=proxy_router user_id={user.id!r} "
        f"username={user.username!r} project_name={project_name!r} budget_category={category.value!r} "
        f"provider={provider_result.provider!r} api_key_present={provider_result.api_key is not None} "
        f"api_key_fingerprint={_anonymized_key_fingerprint(provider_result.api_key)!r} "
        f"base_url_present={provider_result.base_url is not None} headers_applied={bool(provider_result.headers)} "
        f"provider_header_names={sorted(provider_result.headers.keys())!r} "
        f"litellm_customer_key={provider_result.headers.get(LITELLM_CUSTOMER_ID_HEADER)!r}"
    )

    return provider_result


def _prepare_proxy_headers(
    request: Request,
    request_info: dict | None = None,
    user_credentials: ResolvedLiteLLMUserCredentials | None = None,
    user: User | None = None,
    strip_headers: frozenset[str] = frozenset(),
    strip_prefixes: tuple[str, ...] = (),
    extra_headers: Mapping[str, str] | None = None,
) -> dict | Response:
    """
    Prepare headers for proxying (uses codemie services).

    Args:
        request: FastAPI request
        strip_headers: Further lowercase header names the caller's route never forwards
        strip_prefixes: Lowercase header-name prefixes the caller's route never forwards
        extra_headers: Headers the caller's route sets downstream, after stripping and context headers

    Returns:
        dict | Response: Headers or error response
    """
    # Extract and filter hop-by-hop headers
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in PROXY_HOP_BY_HOP_HEADERS
        and k.lower() not in strip_headers
        and not k.lower().startswith(strip_prefixes)
    }

    auth_error = _apply_proxy_auth_header(headers, request_info, user_credentials)
    if auth_error is not None:
        return auth_error
    _apply_budget_provider_headers(headers, request_info)
    _apply_context_headers(headers)
    _apply_spend_logs_metadata_header(headers, request_info, user)
    if extra_headers:
        replaced = {name.lower() for name in extra_headers}
        headers = {k: v for k, v in headers.items() if k.lower() not in replaced}
        headers.update(extra_headers)

    return headers


async def _parse_usage_with_cost(
    response_content: bytes,
    llm_model: str,
    is_streaming: bool,
    response_headers: dict | None = None,
) -> dict:
    """
    Thin wrapper: call pure enterprise usage parsing and add cache-hit detection.

    Args:
        response_content: Response bytes
        llm_model: Model name
        is_streaming: Is streaming response
        response_headers: HTTP response headers from the downstream response.  Pass only
            for non-streaming responses so the enterprise layer can read
            ``x-litellm-response-cost``; pass ``None`` for SSE streaming.

    Returns:
        dict: Usage data whose ``money_spent`` is LiteLLM's own recorded cost, or ``None``
            while that cost has not been settled yet.
    """
    # Check if enterprise package is available
    if parse_usage_from_response is None:
        # Fallback: nothing was parsed, so nothing is known about the cost either. `None`,
        # not a zero - a zero here would claim the call was free rather than admit that this
        # deployment cannot answer.
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_tokens": 0,
            "cache_creation_tokens": 0,
            "money_spent": None,
            "cached_tokens_money_spent": 0.0,
        }

    # Call pure enterprise business logic. No local cost calculator is handed over: this is
    # the LiteLLM path by definition, so the cost is read off the response and never
    # re-priced here.
    usage_data = parse_usage_from_response(
        response_content=response_content,
        is_streaming=is_streaming,
        llm_model=llm_model,
        response_headers=response_headers,
    )
    response_headers = response_headers or {}
    # Cache-hit detection is header-only here: ``response_content`` is raw response bytes, so
    # the ``codemie.core.llm_cache`` helpers used on the agent path (which inspect LangChain
    # LLMResult / Mapping shapes) cannot match and would be dead code.
    #
    # ``x-litellm-cache-hit`` is emitted by AutorouterCallback off the logging object's
    # ``caching_details``, which is the only reliable signal for /v1/messages: those responses
    # are TypedDicts, so LiteLLM never populates ``_hidden_params`` and therefore never sends
    # its own ``x-litellm-cache-key`` for that endpoint.
    usage_data["cache_hit"] = bool(
        response_headers.get(LITELLM_CACHE_KEY_HEADER)
        or response_headers.get(CODEMIE_CACHE_HIT_HEADER, "").lower() == "true"
        or response_headers.get("x-litellm-cache-hit", "").lower() == "true"
    )
    return usage_data


def handle_agent_exception(exc: Exception) -> ErrorResponse:
    """Classify an agent exception and return a structured error response.

    Uses a chain-of-responsibility pipeline.
    First classifier that recognizes the exception wins; fallback always returns Internal.

    Args:
        exc: The exception raised during agent execution (LiteLLM call, Agent call, etc.).

    Returns:
        ErrorResponse: Structured response suitable for API responses and client handling.
    """

    pipeline = ExceptionClassificationPipeline.get_pipeline()
    error_response: ErrorResponse = pipeline.handle(exc)
    emit_llm_error_log(error_response, exc)
    return error_response


def emit_llm_error_log(
    error_response: ErrorResponse,
    exc: Exception | None = None,
) -> None:
    """Emit a structured log entry for ELK alerting via ``send_log_metric``."""
    error_code: str = error_response.get_error().error_code.value
    error_message = str(error_response.get_error().details)
    try:
        attributes: dict[str, object] = {
            MetricsAttributes.LLM_ERROR_CODE: error_code,
            MetricsAttributes.ERROR: limit_string(error_message),
            MetricsAttributes.USER_ID: logging_user_id.get("-"),
            MetricsAttributes.USER_EMAIL: current_username.get("-"),
            MetricsAttributes.CONVERSATION_ID: logging_conversation_id.get("-"),
            MetricsAttributes.REQUEST_UUID: logging_uuid.get("-"),
            MetricsAttributes.REQUEST_ID: logging_uuid.get("-"),
            MetricsAttributes.SESSION_ID: logging_conversation_id.get("-"),
        }
        if exc is not None:
            llm_model = getattr(exc, "model", None)
            llm_provider = getattr(exc, "llm_provider", None)
            status_code = getattr(exc, "status_code", None)
            if llm_model:
                attributes[MetricsAttributes.LLM_MODEL] = llm_model
            if llm_provider:
                attributes["llm_provider"] = llm_provider
            if status_code is not None:
                attributes["status_code"] = status_code
        send_log_metric(LLM_ERROR_TOTAL_METRIC, attributes)
    except Exception as log_exc:
        logger.warning(f"Failed to emit LLM error log metric: {log_exc}")


def _resolve_routed_model(
    response_headers: dict,
    llm_model: str,
    request_info: dict,
    session_id: str | None,
    request_id: str | None,
) -> str:
    """Return the actually-billed model, patching request_info in place if LiteLLM re-routed.

    LiteLLM's own complexity router can re-route past CodeMie's proxy-side Switchyard alias to
    a different concrete model. When it does, use the actually-billed model for cost
    calculation and usage metrics instead of the pre-request alias, so money_spent reflects
    the real spend.
    """
    routed_model = response_headers.get(ROUTED_MODEL_HEADER)
    if not routed_model or routed_model == llm_model:
        return llm_model
    logger.debug(
        f"[USAGE-ROUTED-MODEL] session={session_id}, request={request_id}, "
        f"requested={llm_model}, routed={routed_model}"
    )
    # Switchyard can rewrite request_info[LLM_MODEL] up front (the routed model is
    # known before the call), so its metrics all agree. The complexity router only
    # reveals its choice in the response headers, so patch request_info here too:
    # track_proxy_metrics / the Langfuse trace are background tasks that run after
    # this generator finishes and read request_info lazily, so they would otherwise
    # keep reporting the pre-request alias while usage reports the routed model.
    request_info[LLM_MODEL] = routed_model
    return routed_model


def _cost_text(money_spent: float | None) -> str:
    """A call's cost as a log line shows it.

    An unsettled cost has no number to format, and a TypeError raised inside a debug line would take
    the request path down with it.
    """
    return f"${money_spent:.6f}" if money_spent is not None else "unsettled"


def _queue_usage_tracking(
    *,
    usage_data: dict,
    user: "User",
    endpoint: str,
    request_info: dict,
    llm_model: str,
    background_tasks: BackgroundTasks,
    downstream_response: httpx.Response,
    session_id: str | None,
    request_id: str | None,
) -> None:
    """Queue the usage-tracking background task, unless this was a cache hit or empty.

    The gate is about tokens, not money: a call with tokens and no settled cost still emits its token
    counts, with the money attribute simply absent.
    """
    if usage_data.get("cache_hit"):
        logger.debug(
            f"[USAGE-SKIP-CACHE-HIT] session={session_id}, request={request_id}, model={llm_model}, "
            f"input={usage_data['input_tokens']}, output={usage_data['output_tokens']}, "
            f"cached={usage_data['cached_tokens']}, cost={_cost_text(usage_data['money_spent'])}"
        )
        return
    if usage_data["input_tokens"] <= 0 and usage_data["output_tokens"] <= 0:
        logger.debug(f"[USAGE-SKIP] session={session_id}, request={request_id}, no tokens")
        return

    logger.debug(f"[USAGE-TRACK] session={session_id}, request={request_id}, queuing task")
    background_tasks.add_task(
        LLMProxyMonitoringService.track_usage,
        user=user,
        endpoint=endpoint,
        request_info=request_info,
        llm_model=llm_model,
        input_tokens=usage_data["input_tokens"],
        output_tokens=usage_data["output_tokens"],
        cached_tokens=usage_data["cached_tokens"],
        cache_creation_tokens=usage_data.get("cache_creation_tokens", 0),
        money_spent=usage_data["money_spent"],
        cached_tokens_money_spent=usage_data["cached_tokens_money_spent"],
        status_code=downstream_response.status_code,
    )


def _stamp_usage_onto_routing(proxy_routing: RoutingInfo, usage_data: dict) -> RoutingInfo:
    """Stamp this call's actual token usage onto an already-assembled RoutingInfo — unrelated
    to how proxy_routing was built (router_session.routing_info() already resolved the
    decision-vs-headers question, including counterfactual_model), so kept as its own small
    step rather than folded into that call."""
    if proxy_routing.is_empty():
        return proxy_routing
    return proxy_routing.model_copy(
        update={
            "routed_input_tokens": usage_data["input_tokens"],
            "routed_output_tokens": usage_data["output_tokens"],
            "routed_cached_tokens": usage_data["cached_tokens"],
            "routed_cache_creation_tokens": usage_data.get("cache_creation_tokens", 0),
            "routed_total_tokens": usage_data["input_tokens"] + usage_data["output_tokens"],
            "routed_cache_hit": bool(usage_data.get("cache_hit")),
        }
    )


def _apply_proxy_counterfactual_costs(proxy_routing: RoutingInfo, usage_data: dict) -> RoutingInfo:
    """Re-price tokens at counterfactual_model and stamp actual-vs-counterfactual savings.

    Original cost includes both the routed model call and the classifier call.

    An unsettled call cost is priced locally for these figures only: the ledger settles the call's
    own spend later, but this routing event is emitted now and the spend backfill
    (`service/spend_backfill`) corrects its money fields from the ledger only later, so until then the
    event needs a priced actual cost to show an original cost, an estimated max and savings for routed
    calls. A response that carried no usage at all prices nothing and stamps nothing.
    """
    if not (proxy_routing.counterfactual_model and proxy_routing.routed_model):
        return proxy_routing
    money_spent = usage_data.get("money_spent")
    if money_spent is None and not (usage_data["input_tokens"] or usage_data["output_tokens"]):
        return proxy_routing
    try:
        if money_spent is None:
            money_spent, _, _ = calculate_token_cost(
                llm_model=proxy_routing.routed_model,
                cost_config=llm_service.get_model_cost(proxy_routing.routed_model),
                input_tokens=usage_data["input_tokens"],
                output_tokens=usage_data["output_tokens"],
                cached_tokens=usage_data["cached_tokens"],
                cache_creation_tokens=usage_data.get("cache_creation_tokens", 0),
            )
        cache_hit = usage_data.get("cache_hit")
        if cache_hit:
            proxy_routing = proxy_routing.model_copy(update={"classifier_cost_usd": 0.0})
            estimated_max_usd = 0.0
        elif is_top_tier(proxy_routing.tier):
            # Already at top tier; use actual spend, not re-pricing, to avoid
            # catalog-vs-proxy rounding showing up as fake savings.
            estimated_max_usd = money_spent
        else:
            # Re-price tokens at counterfactual_model.
            estimated_max_usd, _, _ = calculate_token_cost(
                llm_model=proxy_routing.counterfactual_model,
                cost_config=llm_service.get_model_cost(proxy_routing.counterfactual_model),
                input_tokens=usage_data["input_tokens"],
                output_tokens=usage_data["output_tokens"],
                cached_tokens=usage_data["cached_tokens"],
                cache_creation_tokens=usage_data.get("cache_creation_tokens", 0),
            )
        actual_cost_usd = compute_original_cost(
            0.0 if cache_hit else money_spent, proxy_routing.classifier_cost_usd or 0.0
        )
        return with_counterfactual_costs(
            proxy_routing,
            actual_cost_usd=actual_cost_usd,
            estimated_max_cost_usd=estimated_max_usd,
        )
    except Exception:
        logger.debug(f"Could not compute counterfactual costs for {proxy_routing.counterfactual_model}")
        return proxy_routing


def _queue_routing_metric(
    *,
    proxy_routing: RoutingInfo,
    user: "User",
    session_id: str | None,
    request_info: dict,
    request_id: str | None,
    endpoint: str,
    background_tasks: BackgroundTasks,
) -> None:
    if proxy_routing.is_empty():
        return
    background_tasks.add_task(
        RoutingMonitoringService.send_routing_metric,
        user=user,
        routing=proxy_routing,
        conversation_id=session_id,
        assistant_id=request_info.get("assistant_id"),
        project=LLMProxyMonitoringService.reported_project(request_info, user) or "",
        request_id=request_id,
        endpoint=endpoint,
        llm_run_id=request_info.get(MetricsAttributes.RUN_ID),
        budget_fallback_from=request_info.get(MetricsAttributes.BUDGET_FALLBACK_FROM),
        budget_fallback_kind=request_info.get(MetricsAttributes.BUDGET_FALLBACK_KIND),
    )


async def _finalize_stream_usage_tracking(
    *,
    downstream_response: httpx.Response,
    user: "User",
    endpoint: str,
    request_info: dict,
    llm_model: str,
    background_tasks: BackgroundTasks,
    buffer: bytearray,
    session_id: str | None,
    request_id: str | None,
    router_session: RouterProxySession,
) -> None:
    """Parse usage from a completed stream buffer and queue the usage-tracking background task.

    Split out of ``_streaming_response_with_usage_tracking`` purely to keep that function's
    cognitive complexity within the project's Sonar threshold (S3776) — no behavior change.
    """
    content_type = downstream_response.headers.get("content-type", "")
    is_streaming = "text/event-stream" in content_type or "stream" in content_type

    # Preserve internal upstream headers for cache-hit detection. The enterprise
    # usage parser only reads x-litellm-response-cost for non-streaming responses.
    response_headers = dict(downstream_response.headers)

    llm_model = _resolve_routed_model(response_headers, llm_model, request_info, session_id, request_id)

    logger.debug(
        f"[USAGE-PARSE-START] session={session_id}, request={request_id}, "
        f"content_type={content_type}, is_streaming={is_streaming}, buffer_size={len(buffer)}"
    )

    # Parse usage (calls pure enterprise logic via thin wrapper)
    usage_data = await _parse_usage_with_cost(
        response_content=bytes(buffer),
        llm_model=llm_model,
        is_streaming=is_streaming,
        response_headers=response_headers,
    )

    logger.debug(
        f"[USAGE-PARSE-RESULT] session={session_id}, request={request_id}, "
        f"input={usage_data['input_tokens']}, output={usage_data['output_tokens']}, "
        f"cached={usage_data['cached_tokens']}, cost={_cost_text(usage_data['money_spent'])}"
    )

    _queue_usage_tracking(
        usage_data=usage_data,
        user=user,
        endpoint=endpoint,
        request_info=request_info,
        llm_model=llm_model,
        background_tasks=background_tasks,
        downstream_response=downstream_response,
        session_id=session_id,
        request_id=request_id,
    )

    proxy_routing = router_session.routing_info(response_headers)
    proxy_routing = _stamp_usage_onto_routing(proxy_routing, usage_data)
    proxy_routing = _apply_proxy_counterfactual_costs(proxy_routing, usage_data)

    _queue_routing_metric(
        proxy_routing=proxy_routing,
        user=user,
        session_id=session_id,
        request_info=request_info,
        request_id=request_id,
        endpoint=endpoint,
        background_tasks=background_tasks,
    )


async def _streaming_response_with_usage_tracking(  # noqa: PLR0913  # collaborators injected explicitly
    downstream_response: httpx.Response,
    user: "User",
    endpoint: str,
    request_info: dict,
    llm_model: str,
    background_tasks: BackgroundTasks,
    router_session: RouterProxySession,
):
    """
    Stream response with usage tracking (uses codemie services).

    Args:
        downstream_response: LiteLLM proxy response
        user: Authenticated user
        endpoint: Endpoint path
        request_info: Request metadata
        llm_model: Model name
        background_tasks: FastAPI background tasks

    Yields:
        bytes: Response chunks
    """
    buffer = bytearray()
    stream_completed = False
    chunks_received = 0
    total_bytes = 0

    session_id = request_info.get(SESSION_ID)
    request_id = request_info.get(REQUEST_ID)

    logger.debug(
        f"[STREAM-START] Usage tracking: session={session_id}, request={request_id}, "
        f"endpoint={endpoint}, model={llm_model}, status={downstream_response.status_code}"
    )

    try:
        client_routing = router_session.routing_info(downstream_response.headers)
        chunk_source = with_routing_metadata_stream(
            downstream_response.aiter_raw(), _routing_info_to_headers(client_routing)
        )
        async for chunk in chunk_source:
            chunks_received += 1
            total_bytes += len(chunk)
            buffer.extend(chunk)
            logger.debug(
                f"[STREAM-CHUNK] session={session_id}, request={request_id}, chunk_size={len(chunk)}, "
                f"total_bytes={total_bytes}, chunk_num={chunks_received}"
            )
            yield chunk
        stream_completed = True
        logger.debug(
            f"[STREAM-COMPLETED] session={session_id}, request={request_id}, "
            f"total_chunks={chunks_received}, total_bytes={total_bytes}"
        )
    except Exception as e:
        logger.error(
            f"[STREAM-ERROR] Usage tracking interrupted: session={session_id}, request={request_id}, "
            f"endpoint={endpoint}, model={llm_model}, chunks={chunks_received}, bytes={total_bytes}, "
            f"exception={type(e).__name__}, error={str(e)}",
            exc_info=True,
        )
        # Return without re-raising so the generator closes cleanly.
        # The partial buffer is discarded; usage is not tracked for incomplete streams.
        return
    finally:
        try:
            await downstream_response.aclose()
            logger.debug(f"[STREAM-CLOSED] session={session_id}, request={request_id}, completed={stream_completed}")
        except Exception as close_err:
            logger.warning(
                f"[STREAM-CLOSE-ERROR] Failed to close downstream: session={session_id}, "
                f"request={request_id}, error={str(close_err)}"
            )

    # Track usage only when the full stream was received without errors
    if stream_completed and config.LLM_PROXY_TRACK_USAGE:
        await _finalize_stream_usage_tracking(
            downstream_response=downstream_response,
            user=user,
            endpoint=endpoint,
            request_info=request_info,
            llm_model=llm_model,
            background_tasks=background_tasks,
            buffer=buffer,
            session_id=session_id,
            request_id=request_id,
            router_session=router_session,
        )


async def _passthrough_stream(downstream_response: httpx.Response, request_info: dict | None = None):
    """
    Forward raw downstream bytes to the client with safe error handling.

    Used for the non-usage-tracking path.  Ensures the downstream connection
    is always closed and that mid-stream exceptions do not propagate to
    Starlette (which would drop the client connection without sending the
    final HTTP terminator).

    Args:
        downstream_response: Open httpx streaming response
        request_info: Optional request metadata for logging

    Yields:
        bytes: Raw response chunks
    """
    if request_info is None:
        request_info = {}

    session_id = request_info.get(SESSION_ID, UNKNOWN)
    request_id = request_info.get(REQUEST_ID, UNKNOWN)
    chunks_received = 0
    total_bytes = 0

    logger.debug(
        f"[STREAM-START] Passthrough: session={session_id}, request={request_id}, "
        f"status={downstream_response.status_code}"
    )

    try:
        async for chunk in downstream_response.aiter_raw():
            chunks_received += 1
            total_bytes += len(chunk)
            logger.debug(
                f"[STREAM-CHUNK] Passthrough: session={session_id}, request={request_id}, "
                f"chunk_size={len(chunk)}, total_bytes={total_bytes}, chunk_num={chunks_received}"
            )
            yield chunk
        logger.debug(
            f"[STREAM-COMPLETED] Passthrough: session={session_id}, request={request_id}, "
            f"total_chunks={chunks_received}, total_bytes={total_bytes}"
        )
    except Exception as e:
        logger.error(
            f"[STREAM-ERROR] Passthrough interrupted: session={session_id}, request={request_id}, "
            f"chunks={chunks_received}, bytes={total_bytes}, "
            f"exception={type(e).__name__}, error={str(e)}",
            exc_info=True,
        )
    finally:
        try:
            await downstream_response.aclose()
            logger.debug(f"[STREAM-CLOSED] Passthrough: session={session_id}, request={request_id}")
        except Exception as close_err:
            logger.warning(
                f"[STREAM-CLOSE-ERROR] Passthrough close failed: session={session_id}, "
                f"request={request_id}, error={str(close_err)}"
            )


def _budget_exceeded_error(body: bytes) -> dict[str, Any] | None:
    """Return the ``error`` object of a LiteLLM ``budget_exceeded`` body, or ``None`` for anything else."""
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    error = data.get("error")
    if not isinstance(error, dict) or error.get("type") != "budget_exceeded":
        return None
    return error


def is_budget_exceeded(body: bytes) -> bool:
    """True when *body* is a LiteLLM budget refusal (JSON ``error.type == "budget_exceeded"``). Never raises."""
    return _budget_exceeded_error(body) is not None


def _build_premium_budget_error_body(body_bytes: bytes) -> bytes | None:
    """Check whether *body_bytes* is a LiteLLM budget-exceeded error for a premium user.

    Returns replacement JSON bytes with a user-friendly message when all conditions hold:
      1. The response body is valid JSON with ``error.type == "budget_exceeded"``.
      2. The error message contains ``_{budget_name} over budget`` — i.e. the LiteLLM
         ``end_user`` was the derived premium identity ``{username}_{budget_name}``.
      3. The premium models budget feature is enabled (a ``premium_models`` budget
         is configured in ``predefined budgets``).

    Returns ``None`` when any condition is not met (caller should pass the original bytes
    through unchanged).
    """
    budget_name = get_category_budget_id(BudgetCategory.PREMIUM_MODELS) or ""
    if not budget_name:
        return None

    error = _budget_exceeded_error(body_bytes)
    if error is None:
        return None

    # The end_user injected into LiteLLM for premium models is "{username}_{budget_name}".
    # LiteLLM surfaces it in the message as: "End User=<identity> over budget."
    error_message = error.get("message", "")
    if f"_{budget_name} over budget" not in error_message:
        return None

    premium_models = config.LITELLM_PREMIUM_MODELS_ALIASES
    models_list = ", ".join(premium_models) if premium_models else "premium models"
    friendly_message = (
        f"Your budget for premium models ({models_list}) has been exceeded. "
        f"To continue, please switch to regular models. "
        f"If you are using codemie-cli, run 'codemie setup' and select a different model, "
        f"or pass the --model flag (e.g. codemie --model <regular-model>). "
        f"For more information refer to https://docs.codemie.ai/user-guide/codemie-cli/"
    )

    replacement = {
        "error": {
            "message": friendly_message,
            "type": "budget_exceeded",
            "param": None,
            "code": "400",
        }
    }
    return json.dumps(replacement).encode()


async def _handle_error_response(
    downstream_response: httpx.Response,
    response_headers: dict,
) -> Response:
    """Read an error response body and return an appropriate ``Response``.

    For premium-budget-exceeded errors the body is replaced with a user-friendly
    message (see ``_build_premium_budget_error_body``).  All other error bodies are
    forwarded unchanged.

    The downstream connection is always closed before returning.
    """
    try:
        body_bytes = await downstream_response.aread()
    except Exception as exc:
        logger.warning(f"[ERROR-BODY-READ] Failed to read error response body: {exc}")
        body_bytes = b""
    finally:
        try:
            await downstream_response.aclose()
        except Exception as close_err:
            logger.warning(f"[ERROR-BODY-CLOSE] Failed to close error response: {close_err}")

    if is_premium_models_enabled():
        replacement = _build_premium_budget_error_body(body_bytes)
        if replacement is not None:
            logger.debug("[PREMIUM-BUDGET-ERROR] Replacing raw budget error with user-friendly message")
            return Response(
                content=replacement,
                status_code=400,
                headers=_sanitize_local_response_headers(response_headers),
                media_type="application/json",
            )

    return Response(
        content=body_bytes,
        status_code=downstream_response.status_code,
        headers=_sanitize_local_response_headers(response_headers),
        media_type=downstream_response.headers.get("content-type"),
    )


async def _send_downstream_request(
    *,
    request: Request,
    url: httpx.URL,
    headers: dict,
    body_stream,
    user: User,
    endpoint: str,
    request_info: dict,
    request_body: dict,
    background_tasks: BackgroundTasks,
    start_time: datetime,
    session_id: str | None,
    request_id: str | None,
) -> httpx.Response | Response:
    """Send the proxied request downstream and queue proxy-metrics tracking.

    Returns the downstream httpx.Response on success, or a FastAPI Response (503) if the
    downstream connection itself failed (as opposed to the downstream returning an error
    status, which the caller handles separately).
    """
    llm_proxy_client = get_llm_proxy_client()
    try:
        downstream_request = llm_proxy_client.build_request(
            method=request.method,
            url=url,
            headers=headers,
            content=body_stream,
            timeout=config.LLM_PROXY_TIMEOUT,
        )

        logger.debug(
            f"[REQUEST-SENT] session={session_id}, request={request_id}, method={request.method}, "
            f"endpoint={endpoint}, timeout={config.LLM_PROXY_TIMEOUT}"
        )

        downstream_response = await llm_proxy_client.send(downstream_request, stream=True)

        end_time = datetime.now()
        response_status = downstream_response.status_code
        duration_ms = (end_time - start_time).total_seconds() * 1000

        logger.debug(
            f"[RESPONSE-RECEIVED] session={session_id}, request={request_id}, status={response_status}, "
            f"duration_ms={duration_ms:.1f}, content_type={downstream_response.headers.get('content-type', 'unknown')}"
        )

        background_tasks.add_task(
            LLMProxyMonitoringService.track_proxy_metrics,
            user=user,
            endpoint=endpoint,
            request_info=request_info,
            response_status=response_status,
            start_time=start_time,
            end_time=end_time,
            request_body=request_body,
        )
        return downstream_response

    except httpx.RequestError as e:
        end_time = datetime.now()

        logger.error(
            f"[PROXY-ERROR] Request error: session={session_id}, request={request_id}, "
            f"endpoint={endpoint}, exception={type(e).__name__}, error={str(e)}",
            exc_info=True,
        )

        background_tasks.add_task(
            LLMProxyMonitoringService.track_proxy_metrics,
            user=user,
            endpoint=endpoint,
            request_info=request_info,
            request_body=request_body,
            response_status=503,
            start_time=start_time,
            end_time=end_time,
            error_message=str(e),
        )

        return Response(content=f"Error connecting to downstream service: {e}", status_code=503)


async def _build_proxy_response(
    *,
    downstream_response: httpx.Response,
    response_headers: dict,
    response_status: int,
    endpoint: str,
    user: User,
    request_info: dict,
    llm_model: str,
    background_tasks: BackgroundTasks,
    router_session: RouterProxySession,
    session_id: str | None,
    request_id: str | None,
    access_project: str | None = None,
) -> Response | StreamingResponse:
    """Dispatch the downstream response into the appropriate client-facing response shape.

    access_project is the project whose models /v1/models lists; request_info names the one that pays.
    """
    # GET /v1/models is a plain pass-through to LiteLLM, which lists only concrete
    # deployments. Switchyard routers are virtual models resolved inside this proxy,
    # so they never appear here — and clients that validate a selected model against
    # /v1/models (e.g. Claude Code) reject a router alias as unknown. Augment the
    # list so routers advertised on /llm_models are recognized here too. The body is
    # small, so read it fully, rewrite it, and return a non-streaming response.
    if response_status == 200 and _is_models_list_endpoint(endpoint):
        raw_models_body = await downstream_response.aread()
        await downstream_response.aclose()
        augment = partial(_augment_models_list_response, raw_models_body, user, access_project)
        # The cohort read is synchronous: keep it off the event loop (AC9).
        return Response(
            content=await asyncio.to_thread(augment) if cohort_feature_enabled() else augment(),
            status_code=200,
            headers=_sanitize_local_response_headers(response_headers),
            media_type=downstream_response.headers.get("content-type"),
        )

    if config.LLM_PROXY_TRACK_USAGE and response_status == 200:
        logger.debug(f"[STREAMING-PATH] session={session_id}, request={request_id}, using usage_tracking path")
        return StreamingResponse(
            _streaming_response_with_usage_tracking(
                downstream_response=downstream_response,
                user=user,
                endpoint=endpoint,
                request_info=request_info,
                llm_model=llm_model,
                background_tasks=background_tasks,
                router_session=router_session,
            ),
            status_code=downstream_response.status_code,
            headers=response_headers,
            media_type=downstream_response.headers.get("content-type"),
        )

    logger.debug(
        f"[STREAMING-PATH] session={session_id}, request={request_id}, using passthrough "
        f"(track_usage={config.LLM_PROXY_TRACK_USAGE}, status={response_status})"
    )
    # Error responses are small — read them fully so we can inspect / replace the body.
    if response_status >= 400:
        return await _handle_error_response(downstream_response, response_headers)
    return StreamingResponse(
        _passthrough_stream(downstream_response, request_info),
        status_code=downstream_response.status_code,
        headers=response_headers,
        media_type=downstream_response.headers.get("content-type"),
    )


def _downstream_url(request_info: dict, endpoint: str) -> httpx.URL:
    """The upstream URL: under the budget provider's base URL when one was selected, else the client's own base."""
    provider_base_url = request_info.get("budget_provider_base_url")
    if provider_base_url:
        return httpx.URL(f"{str(provider_base_url).rstrip('/')}/{endpoint.lstrip('/')}")
    return httpx.URL(path=endpoint)


def _check_proxy_request_allowed(
    request: Request,
    user: User,
    request_info: dict,
    integration_credentials: ResolvedLiteLLMUserCredentials | None,
    endpoint: str,
) -> ResolvedLiteLLMUserCredentials | None:
    """Pre-send checks in order: LiteLLM enabled (else 400), user credentials resolved, then the form-body rule."""
    if not is_litellm_enabled():
        raise HTTPException(
            status_code=400,
            detail=f"LLM Proxy endpoint {endpoint} not available. LLM_PROXY_ENABLED={config.LLM_PROXY_ENABLED}",
        )

    user_credentials = integration_credentials or resolve_litellm_user_credentials(
        user_id=user.id,
        username=user.username,
        project_name=request_info.get(PROJECT),
        llm_model=request_info.get(LLM_MODEL),
    )
    _reject_form_body_for_own_key(request.headers, user, user_credentials)
    return user_credentials


async def _apply_cohort_step(  # noqa: PLR0913  # the proxy's request state, passed through
    request: Request,
    endpoint: str,
    request_info: dict,
    user: User,
    body_bytes: bytes,
    request_body: Any,
    path_params: dict | None,
    access_project: str | None,
) -> tuple[bytes, Any]:
    """Hold a cohort-limited user's model to what they may use in access_project; the body is unchanged when the
    step doesn't apply."""
    form_content_type = next((v for v in request.headers.getlist("content-type") if is_form_media_type(v)), None)
    is_form = form_content_type is not None
    body_unreadable = not is_form and _is_unreadable_body(request, body_bytes, request_body)
    if not _cohort_step_applies(endpoint, request_info, is_form=is_form, body_unreadable=body_unreadable):
        return body_bytes, request_body
    # The cohort read is synchronous: keep it off the event loop (AC9).
    return await asyncio.to_thread(
        functools.partial(
            enforce_cohort_model,
            user,
            request_info,
            body_bytes,
            request_body,
            access_project,
            path_model=(path_params or {}).get("model_name"),
            can_route=is_routable_endpoint(endpoint),
            form_content_type=form_content_type,
            body_unreadable=body_unreadable,
        )
    )


async def _proxy_to_llm_proxy(  # noqa: PLR0913  # collaborators injected explicitly
    request: Request,
    caller: ProxyCaller | None = None,
    *,
    endpoint: str,
    background_tasks: BackgroundTasks,
    path_params: dict | None = None,
    user: User | None = None,
):
    """
    Main proxy orchestrator (thin coordination layer).

    Coordinates pure enterprise logic with codemie services.

    Args:
        request: FastAPI request
        caller: The route's resolved caller (user, request info, headers to strip)
        endpoint: Target endpoint path
        background_tasks: FastAPI background tasks
        path_params: URL path parameters extracted by FastAPI (e.g. {"model_name": "gemini-3-flash"})
        user: Shortcut for the user routes: without `caller`, the user caller is resolved from it

    Returns:
        StreamingResponse: Proxied response
    """
    start_time = datetime.now()

    if caller is None:
        caller = await user_proxy_caller(request, user)
    user = caller.user
    request_info = caller.request_info
    integration_credentials = await _resolve_integration_credentials(request_info, user)

    body_bytes, request_body = await _read_request_body(request)
    body_bytes, request_body = _strip_body_fields(body_bytes, request_body, caller.strip_body_fields)
    request_info[LLM_MODEL] = _extract_model(request_body, request_info, path_params) or UNKNOWN

    access_project = caller.model_check_project or proxy_access_project(request_info, user)
    # Before routing: a router's classifier is itself a model call, which a refused request must not reach.
    body_bytes, request_body = await _apply_cohort_step(
        request, endpoint, request_info, user, body_bytes, request_body, path_params, access_project
    )

    # Router-based model routing: score conversation history and pick model tier.
    router_session = RouterProxySession.for_request(request_info.get(LLM_MODEL, UNKNOWN))
    body_bytes, request_body = await router_session.decide_and_rewrite(endpoint, request_body, body_bytes)
    if router_session.decision is not None:
        request_info[LLM_MODEL] = router_session.decision.model

    user_credentials = _check_proxy_request_allowed(request, user, request_info, integration_credentials, endpoint)

    # Create body stream
    body_stream = await _resolve_budget_attribution_stream(
        body_bytes=body_bytes,
        user=user,
        request_info=request_info,
        user_credentials=user_credentials,
        charges_budget=_charges_budget(endpoint),
    )

    # Extract IDs for logging
    session_id = request_info.get(SESSION_ID)
    request_id = request_info.get(REQUEST_ID)
    llm_model = request_info.get(LLM_MODEL, UNKNOWN)

    logger.debug(
        f"LLM proxy: session={session_id}, request={request_id}, "
        f"user={user.username}, endpoint={endpoint}, model={llm_model}"
    )

    # Prepare headers (uses codemie services)
    headers = _prepare_proxy_headers(
        request,
        request_info,
        user_credentials=user_credentials,
        user=user,
        strip_headers=caller.strip_headers,
        strip_prefixes=caller.strip_prefixes,
        extra_headers=caller.extra_headers,
    )
    if isinstance(headers, Response):
        return headers

    # Proxy request
    url = _downstream_url(request_info, endpoint)

    downstream_result = await _send_downstream_request(
        request=request,
        url=url,
        headers=headers,
        body_stream=body_stream,
        user=user,
        endpoint=endpoint,
        request_info=request_info,
        request_body=request_body,
        background_tasks=background_tasks,
        start_time=start_time,
        session_id=session_id,
        request_id=request_id,
    )
    if isinstance(downstream_result, Response):
        return downstream_result
    downstream_response = downstream_result
    response_status = downstream_response.status_code
    if caller.refuse_redirects and HTTPStatus.MULTIPLE_CHOICES <= response_status < HTTPStatus.BAD_REQUEST:
        await downstream_response.aclose()
        logger.warning(f"LLM proxy upstream redirect refused: status={response_status}, endpoint={endpoint}")
        return JSONResponse({"detail": UPSTREAM_REDIRECT_REFUSED}, status_code=HTTPStatus.BAD_GATEWAY)

    # Strip hop-by-hop headers and LiteLLM internal headers before forwarding the upstream response.
    # Starlette's StreamingResponse manages its own transfer framing, so
    # forwarding headers like transfer-encoding or connection from the upstream
    # would create protocol conflicts with the client.
    # LiteLLM internal headers (x-litellm-*) should not be exposed to clients.
    # Exception: LITELLM_FORWARDED_HEADERS is explicitly forwarded for client observability.
    # The raw x-litellm-router-* vocabulary is no longer forwarded at all — the canonical
    # x-codemie-routing-* vocabulary (assembled below) replaces it entirely.
    response_headers = {k: v for k, v in downstream_response.headers.items() if _should_forward_response_header(k)}
    if downstream_response.headers.get("x-litellm-cache-hit", "").lower() == "true":
        response_headers[CODEMIE_CACHE_HIT_HEADER] = "true"
    # Always determine a canonical RoutingInfo, regardless of which mechanism routed: Switchyard
    # decided synchronously, or only LiteLLM's own auto-router did — in which case
    # router_session.routing_info() parses it back from the raw (unfiltered) downstream
    # headers, same as _finalize_stream_usage_tracking already does for the ES analytics
    # event, including counterfactual_model (router-owned state by construction — see
    # core/router.py — no separate resolution step). Either way, emit the one
    # x-codemie-routing-* vocabulary — never the raw x-litellm-router-* one (already stripped
    # above by _should_forward_response_header).
    response_headers.update(_routing_info_to_headers(router_session.routing_info(downstream_response.headers)))

    response = await _build_proxy_response(
        downstream_response=downstream_response,
        response_headers=response_headers,
        response_status=response_status,
        endpoint=endpoint,
        user=user,
        request_info=request_info,
        llm_model=llm_model,
        background_tasks=background_tasks,
        router_session=router_session,
        session_id=session_id,
        request_id=request_id,
        access_project=access_project,
    )
    # Streams are never inspected; a read error body is small and already in memory.
    if (
        caller.on_error_response is not None
        and not isinstance(response, StreamingResponse)
        and response.status_code >= HTTPStatus.BAD_REQUEST
    ):
        await caller.on_error_response(response.status_code, response.body, request_info)
    if (
        caller.no_retry_on_budget
        and not isinstance(response, StreamingResponse)
        and response.status_code >= HTTPStatus.BAD_REQUEST
        and is_budget_exceeded(response.body)
    ):
        response.headers["x-should-retry"] = "false"
    return response


def _create_proxy_endpoint(endpoint: str, caller_dependency: Callable[..., Any] = user_proxy_caller):
    """
    Factory to create proxy endpoint handler with dynamic path parameters.

    SECURITY NOTE: This function uses exec() to dynamically generate function signatures.
    This is safe because:
    1. Endpoint comes from server configuration (LITE_LLM_PROXY_ENDPOINTS), not user input
    2. Path parameter names are validated to contain only alphanumeric characters and underscores
    3. FastAPI requires explicit parameters in function signatures (cannot use **kwargs)
    4. All inputs are controlled by server administrators, not end users

    Args:
        endpoint: Endpoint path from server config (may contain path parameters like {model_name})
        caller_dependency: FastAPI dependency returning the route's ProxyCaller

    Returns:
        Async function that handles the proxy request with proper FastAPI signature

    Raises:
        ValueError: If path parameter names contain invalid characters
    """
    path_params = re.findall(r'\{(\w+)}', endpoint)

    if not path_params:
        # Simple handler without path parameters
        async def proxy_handler(
            request: Request,
            background_tasks: BackgroundTasks,
            caller: ProxyCaller = Depends(caller_dependency),  # noqa: B008  # FastAPI dependency injection
        ):
            return await _proxy_to_llm_proxy(
                request=request, caller=caller, endpoint=endpoint, background_tasks=background_tasks
            )

        return proxy_handler

    # SECURITY VALIDATION: Ensure path parameters contain only safe characters
    # This prevents any potential code injection through parameter names
    for param in path_params:
        if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', param):
            raise ValueError(
                f"Invalid path parameter name '{param}' in endpoint '{endpoint}'. "
                f"Parameter names must be valid Python identifiers (alphanumeric + underscore only)."
            )

    # Dynamic handler with path parameters
    param_annotations = ', '.join([f'{p}: str' for p in path_params])

    func_code = f"""
async def proxy_handler(
    request: Request,
    background_tasks: BackgroundTasks,
    {param_annotations},
    caller: ProxyCaller = Depends(caller_dependency)
):
    forward_path = endpoint_template
    param_values = {{{', '.join([f"'{p}': {p}" for p in path_params])}}}
    for param_name, param_value in param_values.items():
        forward_path = forward_path.replace(f"{{{{{{param_name}}}}}}", param_value)

    return await _proxy_to_llm_proxy(
        request=request, caller=caller, endpoint=forward_path,
        background_tasks=background_tasks, path_params=param_values,
    )
"""

    namespace = {
        'Request': Request,
        'BackgroundTasks': BackgroundTasks,
        'ProxyCaller': ProxyCaller,
        'Depends': Depends,
        'caller_dependency': caller_dependency,
        '_proxy_to_llm_proxy': _proxy_to_llm_proxy,
        'endpoint_template': endpoint,
    }

    exec(func_code, namespace)
    return namespace['proxy_handler']


def add_proxy_routes(router: APIRouter, caller_dependency: Callable[..., Any]) -> None:
    """Add every configured LiteLLM proxy endpoint to `router`, each resolving its caller with `caller_dependency`.

    The dependency returns a ProxyCaller; it alone decides the user and attribution of the call. A failing
    endpoint config is logged and skipped so the others still register.
    """
    for endpoint_config in config.LITE_LLM_PROXY_ENDPOINTS:
        try:
            if isinstance(endpoint_config, dict):
                endpoint_path = endpoint_config.get("path")
                http_methods = endpoint_config.get("methods", ["POST"])
                if not endpoint_path:
                    logger.error(f"Endpoint config missing 'path': {endpoint_config}")
                    continue
            else:
                logger.error(f"Invalid endpoint config: {endpoint_config}")
                continue

            safe_name = endpoint_path.replace('/', '_').replace('{', '').replace('}', '').replace(':', '_')

            router.add_api_route(
                path=endpoint_path,
                endpoint=_create_proxy_endpoint(endpoint=endpoint_path, caller_dependency=caller_dependency),
                methods=http_methods,
                name=f"llm_proxy{safe_name}",
            )

            logger.debug(f"Registered LLM proxy endpoint: {', '.join(http_methods)} {endpoint_path}")

        except Exception as e:
            logger.error(f"Failed to register endpoint '{endpoint_config}': {e}")


def register_proxy_endpoints():
    """
    Explicitly register proxy endpoints if LiteLLM is enabled.

    This function should be called from the router module to register
    all configured LiteLLM proxy endpoints on the proxy_router.

    Design principle: Explicit is better than implicit.
    This makes endpoint registration visible and testable.
    """
    if not is_litellm_enabled():
        logger.debug("LiteLLM not enabled, skipping proxy endpoint registration")
        return

    logger.info("Registering LiteLLM proxy endpoints")
    add_proxy_routes(proxy_router, user_proxy_caller)
