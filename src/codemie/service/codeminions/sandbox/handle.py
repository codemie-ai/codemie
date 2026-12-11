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

"""What the runtime needs from a sandbox provider: a handle that builds an instance, and the instance itself.

A provider is selected by CODEMINIONS_SANDBOX_PROVIDER (providers.resolve). Its handle says whether it is
configured and builds either a static reason (a sentence naming one setting) or an instance. The runtime keeps the
gate, the probe serialisation and the timers; the instance owns its port, its self-check and its reason texts.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from codemie.configs.config import Config
    from codemie.service.codeminions.channel.client import Transport
    from codemie.service.codeminions.sandbox.capabilities import Capabilities
    from codemie.service.codeminions.sandbox.identity import SandboxIdentityVerifier
    from codemie.service.codeminions.sandbox.port import SandboxPort


@dataclass(frozen=True)
class ProviderReasons:
    """A provider's reason texts. Each names a setting, never a configured value."""

    not_probed: str
    construction: str
    probe_failure: str  # holds "{code}", the failed call's status name
    confinement: str

    def probe_failed(self, code: str) -> str:
        return self.probe_failure.format(code=code)


class ProviderInstance(Protocol):
    """A built provider: an ungated port plus what the runtime's gate and probe need."""

    port: SandboxPort
    scope: str | None
    reprobe_interval_s: float
    reasons: ProviderReasons

    def capabilities(self) -> Capabilities:
        """Synchronous, makes no call and never raises."""
        ...

    async def refresh(self) -> None:
        """Local check run before every availability read (e.g. rotated credentials); may mark a probe due by
        calling on_probe_due. Never raises."""
        ...

    async def self_check(self) -> str | None:
        """The availability probe: None when usable, else the reason. Fail-closed: the runtime treats an exception
        as unavailable."""
        ...

    def transport(self) -> Transport:
        """A new E2 transport to this provider's sandboxes; the caller owns it and closes it."""
        ...

    async def close(self) -> None:
        """Close what the instance owns (not the transports it handed out); safe to call twice."""
        ...


class ProviderHandle(Protocol):
    """Selects and builds one provider. reasons is available before any instance exists."""

    reasons: ProviderReasons

    def configured(self, config: Config) -> bool:
        """True when the provider is meant to run; a malformed provider setting counts as configured."""
        ...

    def build(self, config: Config, on_probe_due: Callable[[], None]) -> str | ProviderInstance:
        """A static reason or an instance; makes no call. May raise on a malformed setting."""
        ...

    def identity_verifier(self) -> SandboxIdentityVerifier:
        """Says which sandbox a caller identity the gateway verified is, and where its token travels."""
        ...
