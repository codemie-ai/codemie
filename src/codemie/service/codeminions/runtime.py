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

"""CodeMinions runtime owner: provider selection, static verdict, live probe state and the gated sandbox port.

Callers reach the sandbox only through ``CodeMinionsRuntime.port``. Every async port call first awaits
``availability()``; while CodeMinions is unavailable it raises ``ProviderUnavailable(reason)`` and the call was
NOT sent to the provider, so the caller may safely treat it as "nothing happened". Errors raised after the gate come
from the provider adapter (``OutcomeUnknown`` and friends) and keep their own meaning.

The provider is selected by ``CODEMINIONS_SANDBOX_PROVIDER`` (``sandbox.providers``); its instance owns the port,
the self-check and the reason texts. This module keeps the gate, the probe serialisation and the timers.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import Request

from codemie.configs.logger import logger
from codemie.service.codeminions.sandbox.capabilities import Capabilities
from codemie.service.codeminions.sandbox.errors import ProviderUnavailable
from codemie.service.codeminions.sandbox.port import SandboxPort
from codemie.service.codeminions.sandbox.providers import resolve
from codemie.service.codeminions.sandbox.values import Actor, ChannelAddress, Diff, Snapshot

if TYPE_CHECKING:
    from codemie.configs.config import Config
    from codemie.service.codeminions.channel.client import Transport
    from codemie.service.codeminions.sandbox.handle import ProviderHandle, ProviderInstance
    from codemie.service.codeminions.sessions.egress import EgressPolicy

__all__ = [
    "Availability",
    "CodeMinionsRuntime",
    "codeminions_runtime",
    "ProviderUnavailable",
    "SandboxPort",
]

_UNKNOWN_PROVIDER_REASON = "CODEMINIONS_SANDBOX_PROVIDER names no known provider"
_CLOSED_REASON = "CodeMinions runtime is shut down"


@dataclass(frozen=True)
class Availability:
    """Verdict of the runtime; ``reason`` names a setting, never a value, and is None when available."""

    available: bool
    reason: str | None = None


_AVAILABLE = Availability(available=True)


class CodeMinionsRuntime:
    """Owns the provider instance and the availability probe. Construction never raises or calls out."""

    def __init__(self, config: Config, *, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._instance: ProviderInstance | None = None
        self._capabilities: Capabilities | None = None
        self._discarded: ProviderInstance | None = None  # built, then unusable (its capabilities raised)
        self._static: Availability | None = None
        self.configured = False
        handle = resolve(config.CODEMINIONS_SANDBOX_PROVIDER)
        if handle is None:
            # A value naming no provider is a malformed setting: configured, so startup reports the reason.
            self.configured = True
            self._static = Availability(False, _UNKNOWN_PROVIDER_REASON)
        else:
            self._build(handle, config)
        self._last = self._static or Availability(False, self._instance.reasons.not_probed)
        self._due = self._static is None
        self._failed_at: float | None = None
        self._probe_task: asyncio.Task | None = None
        self.port: SandboxPort = _GatedPort(self)

    def _build(self, handle: ProviderHandle, config: Config) -> None:
        try:
            self.configured = handle.configured(config)
        except Exception:  # a provider that cannot tell is treated as meant to run, so its reason is reported
            self.configured = True
        built = None
        try:
            built = handle.build(config, self.on_probe_due)
            if isinstance(built, str):
                self._static = Availability(False, built)
            else:
                self._capabilities = built.capabilities()
                self._instance = built
        except Exception as exc:  # the runtime must never break application startup
            logger.warning(f"CodeMinions runtime could not be constructed: {type(exc).__name__}")
            self._instance = None
            self._capabilities = None
            self._static = Availability(False, handle.reasons.construction)
            if built is not None and not isinstance(built, str):
                self._discarded = built  # close() still closes it

    # --- provider facts (no gate, never raise) --------------------------------------------------------------------

    @property
    def scope(self) -> str | None:
        """The provider's scope, or None without a usable provider instance."""
        instance = self._instance
        return instance.scope if instance is not None else None

    @property
    def capabilities(self) -> Capabilities | None:
        """The provider's capabilities, or None without a usable provider instance."""
        return self._capabilities if self._instance is not None else None

    def transport(self) -> Transport | None:
        """A new E2 transport to the provider's sandboxes (the caller owns and closes it), or None without one."""
        instance = self._instance
        if instance is None:
            return None
        try:
            return instance.transport()
        except Exception as exc:
            logger.warning(f"CodeMinions transport could not be built: {type(exc).__name__}")
            return None

    # --- availability ---------------------------------------------------------------------------------------------

    def on_probe_due(self) -> None:
        """Called by the provider when reachability may have changed."""
        self._due = True

    def availability_nowait(self) -> Availability:
        """The last verdict, without probing or blocking."""
        return self._last

    async def availability(self) -> Availability:
        """The current verdict; runs (or joins) the one serialised probe first when a probe is due."""
        if self._static is not None:
            return self._static
        instance = self._instance
        await instance.refresh()
        # close() may have run while refresh() was waiting; the instance is then gone and the verdict is final.
        if self._static is not None:
            return self._static
        if self._probe_task is None:
            if not self._probe_is_due(instance.reprobe_interval_s):
                return self._last
            self._probe_task = asyncio.create_task(self._probe(instance))
        # A cancelled waiter must not cancel the probe other callers are waiting on.
        return await asyncio.shield(self._probe_task)

    def _probe_is_due(self, reprobe_interval_s: float) -> bool:
        if self._due:
            return True
        return (
            not self._last.available
            and self._failed_at is not None
            and self._clock() - self._failed_at >= reprobe_interval_s
        )

    async def _probe(self, instance: ProviderInstance) -> Availability:
        try:
            # Cleared before the check: a change it does not cover marks the next probe due again.
            self._due = False
            reason = await instance.self_check()
            result = _AVAILABLE if reason is None else Availability(False, reason)
        except Exception as exc:
            logger.warning(f"CodeMinions availability probe failed unexpectedly: {type(exc).__name__}")
            result = Availability(False, instance.reasons.probe_failed("UNKNOWN"))
        finally:
            self._probe_task = None
        self._last = result
        self._failed_at = None if result.available else self._clock()
        if not result.available:
            logger.warning(f"CodeMinions unavailable: {result.reason}")
        return result

    async def _gate(self) -> SandboxPort:
        verdict = await self.availability()
        instance = self._instance
        if not verdict.available or instance is None:
            raise ProviderUnavailable(verdict.reason or _CLOSED_REASON)
        return instance.port

    # --- lifecycle ------------------------------------------------------------------------------------------------

    async def close(self) -> None:
        """Cancel an in-flight probe and close the provider instance (an unusable built one too); safe to call twice."""
        self._static = self._last = Availability(False, _CLOSED_REASON)
        task, self._probe_task = self._probe_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        instances = (self._instance, self._discarded)
        self._instance = self._discarded = None
        for instance in instances:
            if instance is not None:
                await instance.close()


class _GatedPort:
    """SandboxPort that checks availability before each call and raises ``ProviderUnavailable`` without sending."""

    def __init__(self, runtime: CodeMinionsRuntime):
        self._runtime = runtime

    async def create(self, name: str, template: str | None = None, snapshot: str | None = None) -> Actor:
        return await (await self._runtime._gate()).create(name, template=template, snapshot=snapshot)

    async def get(self, name: str) -> Actor:
        return await (await self._runtime._gate()).get(name)

    async def list(self) -> list[Actor]:
        return await (await self._runtime._gate()).list()

    async def suspend(self, name: str, durable: bool = False) -> Actor:
        return await (await self._runtime._gate()).suspend(name, durable=durable)

    async def resume(self, name: str) -> Actor:
        return await (await self._runtime._gate()).resume(name)

    async def snapshot(self, name: str, actor: Actor) -> Snapshot:
        return await (await self._runtime._gate()).snapshot(name, actor)

    async def delete(self, name: str, uid: str | None = None) -> None:
        await (await self._runtime._gate()).delete(name, uid=uid)

    async def ensure_egress_policy(self, actor_name: str, policy: EgressPolicy) -> None:
        await (await self._runtime._gate()).ensure_egress_policy(actor_name, policy)

    async def get_snapshot(self, name: str) -> Snapshot:
        return await (await self._runtime._gate()).get_snapshot(name)

    async def list_snapshots(self) -> list[Snapshot]:
        return await (await self._runtime._gate()).list_snapshots()

    async def delete_snapshot(self, name: str, uid: str | None = None) -> None:
        await (await self._runtime._gate()).delete_snapshot(name, uid=uid)

    async def diff(self, known_actors: Collection[str], known_snapshots: Collection[str]) -> Diff:
        return await (await self._runtime._gate()).diff(known_actors, known_snapshots)

    def channel_address(self, name: str, uid: str | None = None) -> ChannelAddress:
        """No RPC, so no gate; without a provider instance there is nothing to address and it raises."""
        instance = self._runtime._instance
        if instance is None:
            raise ProviderUnavailable(self._runtime.availability_nowait().reason or _CLOSED_REASON)
        return instance.port.channel_address(name, uid=uid)


def codeminions_runtime(request: Request) -> CodeMinionsRuntime:
    """FastAPI dependency: the runtime the lifespan stored on the application."""
    return request.app.state.codeminions
