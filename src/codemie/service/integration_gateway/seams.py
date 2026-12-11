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

"""Seams of the gateway core: Protocols only, implemented by later slices.

Seam methods are async; the decision owns the time limit, so none takes a deadline except `AuditSink.record`: the
decision hands the sink the remaining part of its limit as a `time.monotonic()` instant, because only the sink can
apply it to a COMMIT already sent.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from codemie.service.integration_gateway.callers import Principal
from codemie.service.integration_gateway.types import Deny, E5Request, HttpAnswer, VerifiedIdentity
from codemie_integrations.api import IntegrationApi
from codemie_integrations.values import ConsentRequired, CredentialFacts, CredentialPlan


@dataclass(frozen=True)
class AuditCaller:
    """E7 caller: `attributes` carries kind-specific ids (for example a session id); never secrets."""

    kind: str
    iss: str | None
    sub: str | None
    principal: Principal | None
    attributes: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AuditRecord:
    """Minimal E7 audit record. Holds identifiers and a credential fingerprint only, never a credential or body.

    `time` is an RFC 3339 string, `source` names the emitting gateway, `route`/`request_id`/`trace_id`/`method`/`url`
    describe the request (the url in its audit form), `decision` is `allow` or `deny`, `reason` the deny reason,
    `approval_id` the approval involved, `credential_id` the released setting, `credential_fp` its fingerprint
    and `tool_call_id` the bounded id of the tool call that made the request.
    """

    id: str
    time: str
    source: str
    caller: AuditCaller | None
    method: str | None
    url: str | None
    route: str | None
    request_id: str | None
    trace_id: str | None
    decision: str
    reason: str | None = None
    approval_id: str | None = None
    credential_id: str | None = None
    credential_fp: str | None = field(default=None, repr=False)
    tool_call_id: str | None = None


class CallerVerifier(Protocol):
    async def verify(self, token: str) -> VerifiedIdentity | Deny: ...


@dataclass(frozen=True)
class CredentialHandle:
    """What a caller kind hands the releaser for one allowed integration, from the same read it decided access on.

    `api` is the integration's no-secret core Api the caller kind allowed. `material` is the caller kind's loaded
    record (opaque to the core, never in repr); None when the kind loaded none, which the releaser refuses.
    """

    setting_id: str
    api: IntegrationApi
    material: object = field(repr=False)  # the loaded setting row; opaque to the core


class CredentialReleaser(Protocol):
    async def release(
        self, principal: Principal, handle: CredentialHandle, facts: CredentialFacts
    ) -> CredentialPlan | ConsentRequired | Deny:
        """The integration's credential plan for the request `facts` describe (what `credential_needs()` asks for).

        The caller kind that built the handle has checked the principal's access on the same read; a setting whose Api
        is no longer `handle.api` (class or `upstream()`) is `Deny(no_integration)`. `ConsentRequired` means a person
        must give the integration's OAuth consent; the decision turns it into `Deny(consent_required)`.
        """
        ...


@dataclass(frozen=True)
class DecisionNote:
    """One answer the decision steps gave, told to the caller's `DecisionHook` after the answer.

    `url` is in its E7 audit form; `reason` is the deny reason, None for an allow. Every field except `request` is an
    identifier, never a secret. `route_class` is the route's E8 class, for a hook's log line only (a dropped note logs
    session and route class). `tool_call_id` is the request's bounded tool-call tag, for display only. `request` is
    the display-only, redacted request preview, None when there is none; it never reaches repr(). `lane` names the
    lane the decision ran on (`integration` or `fast`).
    """

    decision: str
    reason: str | None
    route: str | None
    method: str | None
    url: str | None
    approval_id: str | None
    request_id: str | None
    route_class: str | None = None
    tool_call_id: str | None = None
    request: Mapping[str, Any] | None = field(default=None, repr=False)
    lane: str = "integration"


class DecisionHook(Protocol):
    async def decided(self, note: DecisionNote) -> None:
        """Best effort: a failure is logged by the core and never changes the answer."""
        ...


class AuditSink(Protocol):
    async def record(self, records: Sequence[AuditRecord], *, strict: bool, deadline: float) -> None:
        """Write all records or none. `deadline` is a `time.monotonic()` instant; with `strict` a failure raises."""
        ...


class WireAdapter(Protocol):
    """One edge's authorization wire (AR-7): the router reads the request, the adapter owns every wire rule.

    `to_e5` maps the request headers, the body prefix and the authorization request's own method to the logical E5
    request; `cut` says the router stopped reading the body at its cap, which must make the body partial whatever the
    headers say. The E5 method must be the method the upstream runs. `to_wire` maps the rendered answer back to the
    edge's wire.
    """

    def to_e5(self, headers: list[tuple[str, str]], body: bytes, cut: bool, method: str) -> E5Request: ...

    def to_wire(self, answer: HttpAnswer) -> HttpAnswer: ...
