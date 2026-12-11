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

"""The Substrate sandbox provider: its handle, its instance and its reason texts.

The instance owns the gRPC channel (ChannelManager), the adapter (its ungated port), the router transport
factory and the self-check the runtime's probe runs: refresh the channel credentials, list the own atespace
(reachability) and list the unowned sentinel atespace, which a confined identity must be refused
(PERMISSION_DENIED); a sentinel listing that succeeds means the identity is not confined.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import TYPE_CHECKING

import grpc

from codemie.service.codeminions.sandbox.capabilities import Capabilities
from codemie.service.codeminions.sandbox.errors import ProviderUnavailable
from codemie.service.codeminions.sandbox.handle import ProviderReasons
from codemie.service.codeminions.sandbox.substrate.adapter import SubstrateAdapter
from codemie.service.codeminions.sandbox.substrate.ateapi.v1 import ateapi_pb2 as pb
from codemie.service.codeminions.sandbox.substrate.ateapi.v1 import ateapi_pb2_grpc as pb_grpc
from codemie.service.codeminions.sandbox.substrate.channel import ChannelManager
from codemie.service.codeminions.sandbox.substrate.identity import SubstrateIdentityVerifier
from codemie.service.codeminions.sandbox.substrate.settings import (
    SENTINEL_ATESPACE,
    SubstrateEnv,
    SubstrateSettings,
    static_verdict,
)
from codemie.service.codeminions.sandbox.substrate.transport import RouterSettings, RouterTransport

if TYPE_CHECKING:
    from codemie.configs.config import Config

__all__ = ["CONFINEMENT_REASON", "SUBSTRATE", "SubstrateInstance"]

CONFINEMENT_REASON = "client identity holds roles outside the atespace setting CODEMINIONS_SUBSTRATE_ATESPACE"
REASONS = ProviderReasons(
    not_probed="CODEMINIONS_SUBSTRATE_ENDPOINT availability has not been probed yet",
    construction="CODEMINIONS_SUBSTRATE_*/CODEMINIONS_ROUTER_* settings could not be applied",
    probe_failure="CODEMINIONS_SUBSTRATE_ENDPOINT probe failed: {code}",
    confinement=CONFINEMENT_REASON,
)
# Substrate suspends with memory kept, and its snapshots are tags.
_CAPABILITIES = Capabilities(suspend_with_memory=True, snapshot_kind="tag")


class SubstrateInstance:
    """One built Substrate provider. Construction makes no call."""

    reasons = REASONS

    def __init__(self, settings: SubstrateSettings, router: RouterSettings, on_probe_due: Callable[[], None]):
        self._settings = settings
        self._router = router
        self._channels = ChannelManager(settings, on_probe_due)
        self.port = SubstrateAdapter(settings, self._channels, on_probe_due)
        self.scope: str | None = settings.atespace
        self.reprobe_interval_s = settings.reprobe_interval_s

    def capabilities(self) -> Capabilities:
        return _CAPABILITIES

    async def refresh(self) -> None:
        """Check the credential files: a rotation swaps the channel and marks a probe due, so the first call after a
        CA or bundle replacement is preceded by a probe on the new channel."""
        # No usable files and no channel yet: the self-check reports it with the setting name.
        with contextlib.suppress(ProviderUnavailable):
            await self._channels.get()

    async def self_check(self) -> str | None:
        try:
            channel = await self._channels.get()
        except ProviderUnavailable as unavailable:
            return unavailable.reason
        stub = pb_grpc.ControlStub(channel)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._settings.probe_deadline_s

        async def list_one(atespace: str) -> None:
            request = pb.ListActorsRequest(atespace=atespace, options=pb.ListOptions(page_size=1))
            await stub.ListActors(request, timeout=max(deadline - loop.time(), 0.001), wait_for_ready=True)

        try:
            await list_one(self._settings.atespace)
        except grpc.aio.AioRpcError as error:
            return REASONS.probe_failed(error.code().name)
        try:
            await list_one(SENTINEL_ATESPACE)
        except grpc.aio.AioRpcError as error:
            if error.code() == grpc.StatusCode.PERMISSION_DENIED:
                return None
            return REASONS.probe_failed(error.code().name)
        return CONFINEMENT_REASON

    def transport(self) -> RouterTransport:
        return RouterTransport(self._router, self._settings)

    async def close(self) -> None:
        """Close the channel with its grace-close tasks; the transports handed out belong to their callers."""
        await self._channels.close()


class _SubstrateHandle:
    reasons = REASONS

    def configured(self, config: Config) -> bool:
        """True when the endpoint is set; a malformed provider setting counts as configured, so the runtime reports
        the construction reason instead of staying silently off."""
        del config  # part of the handle contract; substrate reads its own settings
        try:
            return bool(SubstrateEnv().CODEMINIONS_SUBSTRATE_ENDPOINT)
        except Exception:
            return True

    def build(self, config: Config, on_probe_due: Callable[[], None]) -> str | SubstrateInstance:
        """A static reason or an instance; a malformed setting raises (pydantic ValidationError)."""
        del config  # part of the handle contract; substrate reads its own settings
        env = SubstrateEnv()
        settings = SubstrateSettings.from_env(env)
        reason = static_verdict(settings)
        if reason is not None:
            return reason
        return SubstrateInstance(settings, RouterSettings.from_env(env), on_probe_due)

    def identity_verifier(self) -> SubstrateIdentityVerifier:
        """The verifier of this provider's sandbox identity; it reads the provider settings when it verifies."""
        return SubstrateIdentityVerifier()


SUBSTRATE = _SubstrateHandle()
