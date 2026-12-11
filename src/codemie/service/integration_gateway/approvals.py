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

"""Approval bindings (C102) and the core approval gate.

The core owns the caller-neutral binding and its lifetime, stated once in `lifetime_of` (AR-1); the caller kind's
`ApprovalSink` stores rows, writes the expiry from that lifetime at the decision and returns only a row still valid. A
partial-body API write is never auto-approved.
"""

from __future__ import annotations

import enum
import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, ClassVar, Literal, Protocol

from codemie.service.integration_gateway.types import Deny, DenyReason
from codemie.service.integration_gateway.urls import approval_url


@dataclass(frozen=True)
class GitPushBinding:
    """A push of an exact ref -> sha set plus the refs it deletes; never consumed, usable for 15 minutes."""

    integration: str
    repo: str
    refs: Mapping[str, str] | tuple[tuple[str, str], ...]
    deletes: tuple[str, ...] = ()

    LIFETIME: ClassVar[timedelta] = timedelta(minutes=15)
    single_use: ClassVar[bool] = False

    def __post_init__(self) -> None:
        # Normalised to sorted pairs so the binding is hashable and order-independent.
        pairs = self.refs.items() if isinstance(self.refs, Mapping) else self.refs
        object.__setattr__(self, "refs", tuple(sorted(pairs)))
        object.__setattr__(self, "deletes", tuple(sorted(self.deletes)))


@dataclass(frozen=True)
class BodyBinding:
    """An API write with a fully inspected body; single use, 15 minutes."""

    integration: str
    method: str
    normalized_url: str
    body_sha256: str
    classification: str = "write"

    LIFETIME: ClassVar[timedelta] = timedelta(minutes=15)
    single_use: ClassVar[bool] = True


@dataclass(frozen=True)
class PartialBodyBinding:
    """An API write whose body was not fully inspected; never hashed, single use, 5 minutes."""

    integration: str
    method: str
    normalized_url: str
    classification: str = "write"

    LIFETIME: ClassVar[timedelta] = timedelta(minutes=5)
    single_use: ClassVar[bool] = True
    body_inspected: ClassVar[bool] = False


Binding = GitPushBinding | BodyBinding | PartialBodyBinding


def api_write_binding(
    integration: str, method: str, url: str, body_prefix: bytes, body_complete: bool
) -> BodyBinding | PartialBodyBinding:
    """`BodyBinding` only for a complete body; a partial body is never hashed."""
    # kept for the existing tests; remove in F25
    from codemie.service.integration_gateway.protocol import ProtocolRequest, RawFacts
    from codemie.service.integration_gateway.protocol_http import HTTP

    request = ProtocolRequest(
        method, "", url, integration, raw=RawFacts(body_complete=body_complete), body_prefix=body_prefix
    )
    return HTTP.binding(request, "write")


class ProbeType(enum.Enum):
    """A push body of exactly a flush packet: nothing is written, so no approval is needed."""

    PROBE = "probe"


PROBE: Literal[ProbeType.PROBE] = ProbeType.PROBE

_BINDING_KIND_PUSH = "git_push"
_BINDING_KIND_WRITE = "http_write"
_BINDING_KIND_READ = "http_read"
# The `binding_kind` values of a scope; a caller kind's approval store must know exactly these (AR-10).
BINDING_KINDS = frozenset({_BINDING_KIND_PUSH, _BINDING_KIND_WRITE, _BINDING_KIND_READ})


def binding_scope(binding: Binding) -> dict[str, Any]:
    """The JSON `scope` of an approval row: what was approved, never a secret or a query value."""
    if isinstance(binding, GitPushBinding):
        push: dict[str, Any] = {
            "binding_kind": _BINDING_KIND_PUSH,
            "integration": binding.integration,
            "repo": binding.repo,
            "refs": dict(binding.refs),
        }
        if binding.deletes:  # shown on the card as deletes, never as a zero sha
            push["deletes"] = list(binding.deletes)
        return push
    scope: dict[str, Any] = {
        "binding_kind": _BINDING_KIND_READ if binding.classification == "read" else _BINDING_KIND_WRITE,
        "integration": binding.integration,
        "method": binding.method,
        "url": approval_url(binding.normalized_url),
        "body_inspected": isinstance(binding, BodyBinding),
    }
    if isinstance(binding, BodyBinding):
        scope["body_sha256"] = binding.body_sha256
    _, sep, query = binding.normalized_url.partition("?")
    if sep and query:
        scope["query_sha256"] = hashlib.sha256(query.encode()).hexdigest()
    return scope


def lifetime_of(scope: Mapping[str, Any]) -> timedelta:
    """How long an approved row stays usable after its decision, from its `scope`: push 15 min, full body 15, partial
    body 5. The one statement of the lifetime: the approval store writes `expires_at` from it."""
    if scope.get("binding_kind") == _BINDING_KIND_PUSH:
        return GitPushBinding.LIFETIME
    return BodyBinding.LIFETIME if scope.get("body_inspected") else PartialBodyBinding.LIFETIME


@dataclass(frozen=True)
class ApprovalDisplay:
    """What an approval row stores for display only: never part of the binding, its scope, its hash or the lookup.

    `request` is a request preview and may hold a body excerpt, so it stays out of `repr`."""

    tool_call_id: str | None = None
    request: dict[str, Any] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ApprovalRef:
    id: str
    state: str  # "pending" | "approved"


class ApprovalClaim(Protocol):
    """A single-use consume taken before the audit write (CR-003): kept after the audit commit, else rolled back.

    CR-010: a sink should not hold a connection or transaction open between `claim` and `commit`/`rollback`; it may
    commit the consume at once and make `rollback` a compensating release. The core runs `rollback` off the answer
    path (AR-14), so a release may retry briefly; a store outage longer than its retry window leaves the approval
    consumed (the write stays refused, the agent asks again).
    """

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...


class ApprovalSink(Protocol):
    """Per caller kind. Validity is the store's: an approved row is usable until the expiry written at its decision
    from `lifetime_of`; a pending row never lapses."""

    async def find_or_create(self, binding: Binding, display: ApprovalDisplay | None = None) -> ApprovalRef | Deny:
        """An approved unconsumed row before its expiry, else the pending row, else a new pending. A `Deny` (for
        example `revoked` when the caller has ended) is the answer as it is.

        `display` (tool call id, request preview) is display only: stored on a new row, never part of the binding,
        its scope or the lookup."""
        ...

    async def claim(self, approval_id: str, request_id: str | None) -> ApprovalClaim | None:
        """Take the single-use consume without committing it; None when another request holds or spent it (lost)."""
        ...


@dataclass(frozen=True)
class Granted:
    approval_id: str | None
    consume: bool


async def gate(
    binding: Binding | Callable[[], Binding | Deny | ProbeType],
    ask: bool,
    is_safe: bool,
    sink: ApprovalSink,
    display: ApprovalDisplay | None = None,
) -> Granted | Deny:
    """Decide whether a request asks: granted at once, or an approval looked up through the sink.

    `ask` is the policy's verdict (`needs_confirmation`). Not asking grants a safe request whatever its body, and an
    unsafe one only when its body was fully inspected: a partial-body unsafe request always goes to approval.
    A callable `binding` is read once, only when the request goes to approval: a push is not parsed when nothing asks.
    It may answer a `Deny` (unbindable) or `PROBE` (nothing is written, so granted without a row).
    `display` goes to the sink next to the binding, for display only; it changes no answer.
    """
    partial = isinstance(binding, PartialBodyBinding)
    if not ask and (is_safe or not partial):
        return Granted(None, False)
    if callable(binding):
        resolved = binding()
        if isinstance(resolved, Deny):
            return resolved
        if resolved is PROBE:
            return Granted(None, False)
        binding = resolved  # type: ignore[assignment]
    ref = await sink.find_or_create(binding, display=display)  # type: ignore[arg-type]
    if isinstance(ref, Deny):
        return ref
    if ref.state == "approved":
        return Granted(ref.id, binding.single_use)  # type: ignore[union-attr]
    message = "approval required"
    if partial:
        message += ": the request body was not fully inspected"
    return Deny(DenyReason.APPROVAL_REQUIRED, message, approval_id=ref.id)
