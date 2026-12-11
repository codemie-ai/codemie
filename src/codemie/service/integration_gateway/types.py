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

"""Vendor-neutral value types of the gateway core: E5 request and answer, HTTP answer, E6 identity."""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


_QUERY_SEPARATORS = re.compile(r"[&;]")


def _digest(data: bytes) -> str:
    return f"len={len(data)} sha256={hashlib.sha256(data).hexdigest()}"


def _query_names(raw_query: str | None) -> str | None:
    """The query with every value dropped: parameter names only, `&`-joined, so no refused value reaches a log."""
    if raw_query is None:
        return None
    return "&".join(param.partition("=")[0] for param in _QUERY_SEPARATORS.split(raw_query) if param)


class DenyReason(StrEnum):
    UNKNOWN_ROUTE = "unknown_route"
    BAD_PATH = "bad_path"
    NO_INTEGRATION = "no_integration"
    WRITE_DENIED = "write_denied"
    APPROVAL_REQUIRED = "approval_required"
    INVALID_CALLER = "invalid_caller"
    REVOKED = "revoked"
    # The integration's OAuth consent is missing or revoked: a person must give it (a policy deny, 403).
    CONSENT_REQUIRED = "consent_required"
    # A public host (customer config `public_host_groups`) outside the caller's current-phase groups (policy deny, 403).
    PUBLIC_HOST_NOT_ALLOWED = "public_host_not_allowed"
    # Not policy denies (AR-2), both rendered 503 with Retry-After: `internal` is a seam that raised, an undeliverable
    # credential or a failed commit; `unavailable` is overload, the decision budget or a failed audit write.
    INTERNAL = "internal"
    UNAVAILABLE = "unavailable"


class DecisionKind(StrEnum):
    """The kind of an E5 answer: what the gateway does with the request."""

    ALLOW = "allow"
    ALLOW_CREDENTIAL = "allow+credential"
    APPROVAL_REQUIRED = "approval_required"
    DENY = "deny"


@dataclass(frozen=True)
class E5Request:
    """Logical E5 authorization request. Secret fields, query values and the body never reach repr()/str()."""

    header_names: tuple[str, ...]
    body_prefix: bytes
    body_complete: bool
    caller_token: str | None = field(default=None, repr=False)
    route_id: str | None = None
    method: str | None = None
    raw_path: str | None = None
    raw_query: str | None = None
    content_type: str | None = None
    request_id: str | None = None
    traceparent: str | None = None
    tool_call_id: str | None = None

    def __repr__(self) -> str:
        return (
            f"E5Request(route_id={self.route_id!r}, method={self.method!r}, raw_path={self.raw_path!r}, "
            f"raw_query={_query_names(self.raw_query)!r}, content_type={self.content_type!r}, "
            f"header_names={self.header_names!r}, body_prefix=<{_digest(self.body_prefix)}>, "
            f"body_complete={self.body_complete!r}, request_id={self.request_id!r}, "
            f"traceparent={self.traceparent!r}, tool_call_id={self.tool_call_id!r})"
        )

    __str__ = __repr__

    def to_json(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "caller_token": self.caller_token,
            "route_id": self.route_id,
            "method": self.method,
            "raw_path": self.raw_path,
            "raw_query": self.raw_query,
            "content_type": self.content_type,
            "header_names": list(self.header_names),
            "body_prefix": base64.b64encode(self.body_prefix).decode("ascii"),
            "body_complete": self.body_complete,
            "request_id": self.request_id,
            "traceparent": self.traceparent,
        }
        if self.tool_call_id is not None:
            data["tool_call_id"] = self.tool_call_id
        return data


@dataclass(frozen=True)
class Upstream:
    """Where an allowed request goes: bare host (IPv6 in brackets), port, TLS or not, and path with the raw query.

    Neutral: an adapter maps it to its own wire form. repr() keeps the query's parameter names only.
    """

    host: str
    port: int
    tls: bool
    path: str

    def __repr__(self) -> str:
        base, sep, query = self.path.partition("?")
        path = f"{base}?{_query_names(query)}" if sep else base
        return f"Upstream(host={self.host!r}, port={self.port!r}, tls={self.tls!r}, path={path!r})"

    __str__ = __repr__


@dataclass(frozen=True)
class Allow:
    """An allow. `decide` always sets `upstream` (from the selected setting); None leaves the answer without one."""

    authorization: str | None = field(default=None, repr=False)
    upstream: Upstream | None = None

    @property
    def kind(self) -> DecisionKind:
        return DecisionKind.ALLOW if self.authorization is None else DecisionKind.ALLOW_CREDENTIAL

    def to_json(self) -> dict[str, Any]:
        body: dict[str, Any] = {"decision": "allow", "kind": self.kind.value}
        if self.authorization is not None:
            body["authorization"] = self.authorization
        if self.upstream is not None:
            body.update(
                upstream_host=self.upstream.host,
                upstream_port=self.upstream.port,
                tls=self.upstream.tls,
                path=self.upstream.path,
            )
        return body


@dataclass(frozen=True)
class Deny:
    reason: DenyReason
    message: str
    approval_id: str | None = None

    @property
    def kind(self) -> DecisionKind:
        return DecisionKind.APPROVAL_REQUIRED if self.reason is DenyReason.APPROVAL_REQUIRED else DecisionKind.DENY

    def to_json(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "decision": "deny",
            "kind": self.kind.value,
            "reason": self.reason.value,
            "message": self.message,
        }
        if self.approval_id is not None:
            body["approval_id"] = self.approval_id
        return body


@dataclass(frozen=True)
class HttpAnswer:
    """The HTTP answer to the edge. `upstream` is the allow's neutral upstream; the adapter puts it on its wire."""

    status: int
    headers: tuple[tuple[str, str], ...]
    content_type: str | None
    body: bytes
    upstream: Upstream | None = None

    def __repr__(self) -> str:
        masked = tuple((n, "***" if n.lower() == "authorization" else v) for n, v in self.headers)
        return (
            f"HttpAnswer(status={self.status!r}, headers={masked!r}, content_type={self.content_type!r}, "
            f"body=<{_digest(self.body)}>, upstream={self.upstream!r})"
        )

    __str__ = __repr__


@dataclass(frozen=True)
class VerifiedIdentity:
    """E6: identity a verifier returns for a caller token."""

    kind: str
    iss: str
    sub: str
    aud: tuple[str, ...]
    exp: int
    claims: Mapping[str, Any] = field(default_factory=dict, repr=False)
