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

"""agentgateway ext_authz mapping: wire headers/body <-> the logical E5 request and answer.

The core knows nothing of these header names; they live here only.
"""

from __future__ import annotations

from dataclasses import replace
from typing import cast

from codemie.service.integration_gateway.audit import bounded_id
from codemie.service.integration_gateway.types import E5Request, HttpAnswer

CALLER_TOKEN_HEADER = "x-codemie-caller-token"  # noqa: S105  # a header name, not a secret
ROUTE_HEADER = "x-codemie-route"
ORIG_PATH_HEADER = "x-codemie-orig-path"
ORIG_METHOD_HEADER = "x-codemie-orig-method"
CONTENT_TYPE_HEADER = "content-type"
REQUEST_ID_HEADER = "x-request-id"
TRACEPARENT_HEADER = "traceparent"
TOOL_CALL_ID_HEADER = "x-tool-call-id"
PARTIAL_BODY_HEADER = "x-envoy-auth-partial-body"
# The allow's upstream, read by the gateway's routing (extAuth runs PreRouting). Each is set, never appended.
UPSTREAM_HEADER = "x-codemie-upstream"
TLS_HEADER = "x-codemie-tls"
PATH_HEADER = "x-codemie-path"
_UPSTREAM_HEADERS = frozenset((UPSTREAM_HEADER, TLS_HEADER, PATH_HEADER))


def _single(by_name: dict[str, list[str]], name: str) -> str | None:
    """The value of a header seen exactly once; absent or repeated gives None.

    A value already joined by the proxy ("a, b" or "a,b") is one value and passes as is.
    """
    values = by_name.get(name, [])
    return values[0] if len(values) == 1 else None


def _method(by_name: dict[str, list[str]], wire_method: str | None) -> str | None:
    """The method the upstream will run, or None (the core denies it as malformed).

    agentgateway's HTTP extAuth calls the authorization endpoint with the original request method, so `wire_method`
    is that method. An `x-codemie-orig-method` header, when the deployment sets one, must name the same method; a
    repeated header or one that disagrees gives None. Without `wire_method` (a caller that has no wire request) the
    header alone is the method.
    """
    if wire_method is None:
        return _single(by_name, ORIG_METHOD_HEADER)
    wire = wire_method.upper()
    if ORIG_METHOD_HEADER not in by_name:
        return wire
    return wire if _single(by_name, ORIG_METHOD_HEADER) == wire else None


def to_e5(headers: list[tuple[str, str]], body: bytes, cut: bool = False, wire_method: str | None = None) -> E5Request:
    """Build the E5 request from the ext_authz headers, body prefix and request method. Never decides.

    `cut` (the reader stopped at its cap) replaces any partial-body header with `true`, so a cut body is partial.
    `wire_method` is the authorization request's own method (see `_method`).
    """
    if cut:
        headers = [(n, v) for n, v in headers if n.lower() != PARTIAL_BODY_HEADER] + [(PARTIAL_BODY_HEADER, "true")]
    by_name: dict[str, list[str]] = {}
    for name, value in headers:
        by_name.setdefault(name.lower(), []).append(value)

    # The orig-path header carries path and query (`/p?x=1`); split on the first `?`.
    raw_path: str | None = _single(by_name, ORIG_PATH_HEADER)
    raw_query: str | None = None
    if raw_path is not None and "?" in raw_path:
        raw_path, raw_query = raw_path.split("?", 1)

    return E5Request(
        header_names=tuple(by_name),
        body_prefix=body,
        body_complete=_single(by_name, PARTIAL_BODY_HEADER) == "false",
        caller_token=_single(by_name, CALLER_TOKEN_HEADER),
        route_id=_single(by_name, ROUTE_HEADER),
        method=_method(by_name, wire_method),
        raw_path=raw_path,
        raw_query=raw_query,
        content_type=_single(by_name, CONTENT_TYPE_HEADER),
        request_id=_single(by_name, REQUEST_ID_HEADER),
        traceparent=_single(by_name, TRACEPARENT_HEADER),
        tool_call_id=bounded_id(_single(by_name, TOOL_CALL_ID_HEADER)),
    )


def to_wire(answer: HttpAnswer) -> HttpAnswer:
    """The HTTP ext_authz answer, plus the allow's upstream as `host:port`, `true`/`false` and path headers.

    Each upstream header appears exactly once: any copy already on the answer is dropped before the authz-derived
    value is added, so the gateway can only set (overwrite) it. Without an upstream the answer passes unchanged.
    """
    upstream = answer.upstream
    if upstream is None:
        return answer
    kept = tuple((n, v) for n, v in answer.headers if n.lower() not in _UPSTREAM_HEADERS)
    added = (
        (UPSTREAM_HEADER, f"{upstream.host}:{upstream.port}"),
        (TLS_HEADER, "true" if upstream.tls else "false"),
        (PATH_HEADER, upstream.path),
    )
    # dataclasses.replace builds an instance of the argument's own class; the checker only infers DataclassInstance.
    return cast(HttpAnswer, replace(answer, headers=kept + added))


class _Mapping:
    """This module as the router's `WireAdapter`."""

    @staticmethod
    def to_e5(headers: list[tuple[str, str]], body: bytes, cut: bool, method: str) -> E5Request:
        return to_e5(headers, body, cut, method)

    @staticmethod
    def to_wire(answer: HttpAnswer) -> HttpAnswer:
        return to_wire(answer)


ADAPTER = _Mapping()
