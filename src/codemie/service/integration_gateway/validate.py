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

"""E5 validation: the checks every authorization request passes before any policy is evaluated.

`validate` runs the generic checks before the caller is resolved (route, path and query normalization, body size). The
rest waits for the integration: after selection, `select_path` asks the integration's core Api to route the path at
the candidate's origin (not served is `bad_path`; the route is the path class), runs the method-override and
partial-body checks with the catalogue's type-neutral names, has the Api classify the request and then applies the
gateway's hardening downgrade, and builds the upstream URL. No catalogue rule serves an integration. A public host has
no core Api: every path under it is served with the generic HTTP path class. So a deny before
resolution never depends on the integration, and a revoked caller is `revoked` whatever its path. Only `integration`
routes (`/i/`) call E5.

Hardening downgrade (AC4, AC6): the core classifies the normalized path, so the gateway keeps what only the raw
request shows. Outside the safe methods, a path that normalization changes (`//` collapsed, an escape decoded or
upper-cased) or that holds an encoded slash is never a read or a push: it becomes a write (a dot segment, `/./` or
`/../`, is refused as `bad_path` before this). The forwarded path stays the normalized one. Beyond that, a git read or
push whose raw final segment held a percent-escape becomes a write, and a read by a method outside the safe set on an
API path (a Jira search POST) becomes a write when the body was not fully read or the raw path held any
percent-escape. A git-upload-pack read with a partial body stays a read: its pkt-line body is never parsed as
parameters.
"""

from __future__ import annotations

from dataclasses import dataclass

from codemie.core.tool_confirmation_policy import SAFE_HTTP_METHODS
from codemie.service.integration_gateway.caller_credentials import find_method_override
from codemie.service.integration_gateway.callers import AllowedIntegration
from codemie.service.integration_gateway.candidates import Candidate, PublicHost, host_of
from codemie.service.integration_gateway.catalogue import Catalogue, Route
from codemie.service.integration_gateway.protocol import Classification, raw_final_escaped
from codemie.service.integration_gateway.public_hosts import PUBLIC_HOST_PATH_CLASS
from codemie.service.integration_gateway.types import Deny, DenyReason, E5Request
from codemie.service.integration_gateway.urls import check_query, normalize_path, normalized_url, under_prefix
from codemie_integrations.values import ApiRequest, Origin

MAX_BODY_PREFIX = 8192
_INTEGRATION_CLASS = "integration"
_LLM_LISTENER = "a-llm"
_READ_METHODS = SAFE_HTTP_METHODS
_GIT_ROUTE = "git"
_NOT_SERVED = "path is not served for this integration"
_ENCODED_SLASH = "%2F"


@dataclass(frozen=True)
class ValidatedRequest:
    """A request past the generic checks: its route and the normalized `host[:port]/path` remainder under the prefix.

    It has no upstream URL yet: the matched candidate gives it.
    """

    route: Route
    remainder: str


@dataclass(frozen=True)
class SelectedRequest:
    """A request with its integration: what the steps after selection read.

    `rest` is the path under the matched candidate's address prefix, sent to `origin` under `base_path`.
    `path_class` is the class every consumer reads: the Api's route for an integration, `PUBLIC_HOST_PATH_CLASS` for a
    public host. `operation` is the integration Api's classification after the hardening downgrade, None for a public
    host (its handler decides). `normalized_url` is the real upstream URL, for approval bindings and the audit
    row.
    """

    route: Route
    integration: AllowedIntegration | PublicHost
    rest: str
    normalized_url: str
    path_class: str
    origin: Origin
    base_path: str
    operation: Classification | None = None


def _calls_e5(route: Route) -> bool:
    """Only an `integration` route off the LLM listener calls E5; the LLM route never does."""
    return route.route_class == _INTEGRATION_CLASS and route.listener != _LLM_LISTENER


def _route_for(request: E5Request, catalogue: Catalogue) -> Route | Deny:
    route = catalogue.route(request.route_id) if request.route_id else None
    if route is None or not _calls_e5(route):
        return Deny(DenyReason.UNKNOWN_ROUTE, "unknown route")
    return route


def _remainder_for(request: E5Request, route: Route) -> str | Deny:
    if not request.method or not request.raw_path:
        return Deny(DenyReason.BAD_PATH, "request method or path is missing")
    path = normalize_path(request.raw_path)
    if isinstance(path, Deny):
        return path
    remainder = under_prefix(path, route.prefix)
    if remainder is None:
        return Deny(DenyReason.UNKNOWN_ROUTE, "path is outside the route")
    return check_query(request.raw_query) or remainder


def locate(request: E5Request, catalogue: Catalogue) -> tuple[Route | None, str | None]:
    """The route and normalized URL of a request, for the audit row of a refused one; no query check, no policy.

    The URL is the request path `/i/<host[:port]>/<path>` (query included; the audit keeps its names only). The route
    is None when it is unknown; the URL is None when the route is, or the path does not normalize or is outside the
    route's prefix.
    """
    route = _route_for(request, catalogue)
    if isinstance(route, Deny):
        return None, None
    remainder = _address_under(request, route)
    if remainder is None:
        return route, None
    return route, normalized_url(route.prefix, remainder, request.raw_query)


def address_of(request: E5Request, catalogue: Catalogue) -> str | None:
    """The normalized `host[:port]/path` remainder under the route's prefix, as validation reads it; no query check.

    None when the route is unknown, or the path is missing, does not normalize or is outside the prefix.
    """
    route = _route_for(request, catalogue)
    return None if isinstance(route, Deny) else _address_under(request, route)


def _address_under(request: E5Request, route: Route) -> str | None:
    if not request.raw_path:
        return None
    path = normalize_path(request.raw_path)
    if isinstance(path, Deny):
        return None
    return under_prefix(path, route.prefix)


def type_checks(request: E5Request, catalogue: Catalogue) -> Deny | None:
    """Method-override (C133) and partial-body checks, before any credential is read, the same for every type.

    The names are the catalogue's type-neutral method overrides. The method a request carries is the method the
    upstream runs, so the one classified. Caller credentials need no check here (§5.8): the gateway removes the
    caller's `Authorization` before the authorization call, so it is never forwarded.
    """
    listed = catalogue.method_overrides
    if find_method_override(request, listed):
        return Deny(DenyReason.BAD_PATH, "request carries a method override")
    if not request.body_complete and request.method in _READ_METHODS and listed.params:
        # The scan saw only the prefix, and no legitimate client sends a body over 8 KiB on these methods.
        return Deny(DenyReason.BAD_PATH, "request body was not fully inspected")
    return None


def validate(request: E5Request, catalogue: Catalogue) -> ValidatedRequest | Deny:
    """The validated route and remainder of an E5 request, or the first `Deny` in spec order."""
    if not request.caller_token:
        return Deny(DenyReason.INVALID_CALLER, "caller token is missing")
    route = _route_for(request, catalogue)
    if isinstance(route, Deny):
        return route
    remainder = _remainder_for(request, route)
    if isinstance(remainder, Deny):
        return remainder
    if len(request.body_prefix) > MAX_BODY_PREFIX:
        return Deny(DenyReason.INTERNAL, "request body prefix is too large")
    return ValidatedRequest(route, remainder)


def select_path(
    request: E5Request, validated: ValidatedRequest, candidate: Candidate, rest: str, catalogue: Catalogue
) -> SelectedRequest | Deny:
    """The selected request at `rest` under the matched candidate, or a `Deny`.

    An integration's Api routes the path at the candidate's origin; the route is the path class, and no route is
    `Deny(bad_path)`. A public host serves every path as `PUBLIC_HOST_PATH_CLASS`. The upstream is the candidate's
    origin and base path.
    """
    owner = candidate.owner
    path = f"{candidate.base_path}/{rest}"
    operation = None
    path_class = PUBLIC_HOST_PATH_CLASS if isinstance(owner, PublicHost) else owner.api.route(candidate.origin, path)
    if path_class is None:
        return Deny(DenyReason.BAD_PATH, _NOT_SERVED)
    refused = type_checks(request, catalogue)
    if refused is not None:
        return refused
    if isinstance(owner, AllowedIntegration):
        classified = owner.api.classify(ApiRequest(request.method, path, request.raw_query or "")).kind
        operation = _hardened(classified, path_class, request)
    url = _upstream_url(candidate, rest, request.raw_query)
    return SelectedRequest(
        validated.route, owner, rest, url, path_class, candidate.origin, candidate.base_path, operation
    )


def _hardened(operation: Classification, route: str, request: E5Request) -> Classification:
    """The core's classification after the gateway's raw-request hardening (module doc)."""
    if operation == "write" or request.method in _READ_METHODS:
        return operation
    if _changes_under_normalization(request.raw_path):
        return "write"
    if route == _GIT_ROUTE:
        return "write" if raw_final_escaped(request.raw_path) else operation
    return operation if request.body_complete and "%" not in request.raw_path else "write"


def _changes_under_normalization(raw_path: str) -> bool:
    """Whether the core classified a different path than the raw one: normalization changed it (or refused it), or it
    holds an encoded slash, which normalization keeps as is but an upstream may decode."""
    normalized = normalize_path(raw_path)
    return isinstance(normalized, Deny) or normalized != raw_path or _ENCODED_SLASH in raw_path.upper()


def _upstream_url(candidate: Candidate, rest: str, raw_query: str | None) -> str:
    """The upstream URL of `rest` at the candidate: origin (no default port) + base path + "/" + rest [+ query]."""
    origin = candidate.origin
    port = f":{origin.port}" if origin.port is not None else ""
    return normalized_url(f"{origin.scheme}://{host_of(origin)}{port}{candidate.base_path}/", rest, raw_query)
