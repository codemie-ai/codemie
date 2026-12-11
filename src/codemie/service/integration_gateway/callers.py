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

"""Caller kinds (C123): the registry the gateway resolves a verified identity through, and integration selection.

Implementations of `CallerKind` live outside this package and are registered at wiring. The core never sees phases; it
only gets a `CallerContext`, whose tool-call policy is an opaque value from `codemie.core.tool_confirmation_policy`
and whose `approval_available` flag is how a kind says nobody can approve, so a request that must ask is refused.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from codemie.core.tool_confirmation_policy import ToolCallPolicy
from codemie.service.integration_gateway.approvals import ApprovalSink
from codemie.service.integration_gateway.lanes import LaneName
from codemie.service.integration_gateway.types import Deny, DenyReason, VerifiedIdentity
from codemie_integrations.api import IntegrationApi

if TYPE_CHECKING:
    from codemie.service.integration_gateway.seams import CredentialHandle, DecisionHook


@dataclass(frozen=True)
class Principal:
    user_id: str
    project: str | None = None


@dataclass(frozen=True)
class AllowedIntegration:
    """An integration setting a caller may use, as its core Api (built without secrets).

    The Api answers its origins (`upstream()`), what it serves at each (`route`) and what a request does (`classify`).
    `credential`, when set, is what the releaser releases from: the caller kind's loaded record of the setting (never
    compared, never in repr).
    """

    setting_id: str
    api: IntegrationApi
    credential: CredentialHandle | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class CallerContext:
    """What a caller kind answers for an identity.

    `allowed_integrations` is in the kind's priority order. `approval_sink` receives approval requests.
    `tool_call_policy` decides which requests ask for approval (`needs_confirmation`); `approval_available` False
    (no approver exists) turns every request the policy asks about into `write_denied`; the policy applies unchanged.
    `decision_hook`, when set, is told each answer the decision steps gave, after the answer (best effort).
    `public_host_groups` are the ids of the public host groups the caller may read now (its current phase's); the
    decision resolves them to hosts from the customer config on every request, and an id the config no longer holds
    gives no host.
    """

    principal: Principal
    allowed_integrations: tuple[AllowedIntegration, ...]
    approval_sink: ApprovalSink
    tool_call_policy: ToolCallPolicy = ToolCallPolicy.ASK_FOR_APPROVAL
    approval_available: bool = True
    attributes: Mapping[str, str] = field(default_factory=dict)
    decision_hook: DecisionHook | None = None
    public_host_groups: tuple[str, ...] = ()


@dataclass(frozen=True)
class CallerRefusal:
    """A kind's deny plus what it learned about the caller, for the audit row."""

    deny: Deny
    principal: Principal | None = None
    attributes: Mapping[str, str] = field(default_factory=dict)


class CallerKind(Protocol):
    async def resolve(self, identity: VerifiedIdentity, *, lane: LaneName) -> CallerContext | Deny | CallerRefusal:
        """Resolve an identity; validity (revocation) is checked here, a revoked caller gives `Deny(revoked)`.

        `lane` is the lane the decision runs on, picked from the request address before this call.
        """
        ...


class CallerKinds:
    """Registry kind -> implementation, filled at wiring."""

    def __init__(self) -> None:
        self._kinds: dict[str, CallerKind] = {}
        self._alerts_default: str | None = None

    def register(self, kind: str, impl: CallerKind, *, alerts_default: bool = False) -> None:
        """`alerts_default`: platform alerts that name no caller kind are recorded as this kind's (one kind only)."""
        if kind in self._kinds:
            raise ValueError(f"caller kind {kind!r} is already registered")
        if alerts_default and self._alerts_default is not None:
            raise ValueError(f"caller kind {self._alerts_default!r} is already the alerts default")
        self._kinds[kind] = impl
        if alerts_default:
            self._alerts_default = kind

    @property
    def alerts_default(self) -> str | None:
        return self._alerts_default

    def registered(self, kind: str) -> bool:
        return kind in self._kinds

    def implementation(self, kind: str) -> CallerKind | None:
        """The registered implementation, for a seam outside the core that a kind may also implement (LLM calls)."""
        return self._kinds.get(kind)

    async def resolve(
        self, identity: VerifiedIdentity, *, lane: LaneName = LaneName.INTEGRATION
    ) -> CallerContext | Deny | CallerRefusal:
        impl = self._kinds.get(identity.kind)
        if impl is None:
            return Deny(DenyReason.INVALID_CALLER, "unknown caller kind")
        return await impl.resolve(identity, lane=lane)
