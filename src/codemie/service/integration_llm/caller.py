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

"""Who an LLM call through the gateway runs as (AR-11): the LLM routes' caller seam, outside the gateway core.

It sits in the service layer, not beside the router, so caller kinds (service code) can implement it without
importing a router.

A registered caller kind that serves LLM calls also implements `LlmCallerResolver`; the LLM routes look the kind up in
the caller-kind registry and ask it for an `LlmCaller`. A kind without it cannot make LLM calls (the uniform 401).

A kind whose callers keep a record of refused calls sets `LlmCaller.refusal_sink`; the routes then hand it each verified
LLM refusal. Without a sink a refusal is relayed and nothing is recorded.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User
    from codemie.service.integration_gateway.callers import CallerRefusal, Principal
    from codemie.service.integration_gateway.types import Deny, VerifiedIdentity


@dataclass(frozen=True)
class LlmCaller:
    """The caller an LLM call runs as: its principal, its freshly loaded active user and kind-specific ids.

    `refusal_sink` records a verified LLM refusal for this caller and answers whether it was stored; None when the
    caller kind records none. `request_id` is the id the caller's calls share upstream; None gives each call its own.
    """

    principal: Principal
    user: User
    attributes: Mapping[str, str] = field(default_factory=dict)
    refusal_sink: Callable[[Mapping[str, object]], Awaitable[bool]] | None = None
    request_id: str | None = None


@runtime_checkable
class LlmCallerResolver(Protocol):
    async def resolve_llm(self, identity: VerifiedIdentity) -> LlmCaller | Deny | CallerRefusal:
        """Resolve a verified identity for an LLM call; a revoked caller or inactive user is a refusal."""
        ...
