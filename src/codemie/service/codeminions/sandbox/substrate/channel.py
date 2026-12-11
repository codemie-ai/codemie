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

"""mTLS gRPC channel to Substrate that follows credential rotation on disk.

The CA file is PEM. The client bundle is one PEM file holding the client cert chain followed by a PKCS8
private key. Before handing out the channel, ``get()`` stats both files and rebuilds the channel when their
content changed; an unreadable or unparsable file keeps the current channel and is retried on the next call.

``on_probe_due`` is called after every swap to a rebuilt channel, not on the first build: the runtime treats
startup as probe-due on its own. The replaced channel is closed with a grace of the mutation deadline in a
background task, so in-flight calls on it finish and ``get()`` never waits for them.

TLS 1.3 is a server-side precondition: ``grpc.ssl_channel_credentials`` exposes no minimum TLS version, so
Substrate must refuse anything older.

The channel belongs to the event loop that first called ``get()``; using it from another loop raises
``RuntimeError``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import grpc

from codemie.configs.logger import logger
from codemie.service.codeminions.credentials import BadCredentials, CredentialWatcher, Material
from codemie.service.codeminions.sandbox.errors import ProviderUnavailable
from codemie.service.codeminions.sandbox.substrate.settings import SubstrateSettings

CA_SETTING = "CODEMINIONS_SUBSTRATE_CA_PATH"
BUNDLE_SETTING = "CODEMINIONS_SUBSTRATE_BUNDLE_PATH"


class ChannelManager:
    """Hands out an mTLS channel to Substrate, rebuilding it when the credential files change."""

    def __init__(self, settings: SubstrateSettings, on_probe_due: Callable[[], None]):
        self._settings = settings
        self._on_probe_due = on_probe_due
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock: asyncio.Lock | None = None
        self._channel: grpc.aio.Channel | None = None
        self._watcher = CredentialWatcher(settings.ca_path, settings.bundle_path, CA_SETTING, BUNDLE_SETTING)
        self._closing: dict[asyncio.Task, grpc.aio.Channel] = {}

    async def get(self) -> grpc.aio.Channel:
        self._bind_loop()
        try:
            material = self._watcher.changed(self._channel is not None)
        except BadCredentials as bad:
            if self._channel is None:
                raise ProviderUnavailable(f"{bad.setting} is not a readable, parsable credential file") from None
            logger.warning(f"Substrate credentials not reloaded: {bad.setting} is unreadable or unparsable")
            return self._channel
        if material is None:
            return self._channel
        return await self._swap(material)

    async def close(self) -> None:
        channel, self._channel = self._channel, None
        self._watcher.reset()
        pending = dict(self._closing)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for old in pending.values():
            await old.close()
        if channel is not None:
            await channel.close()

    def _bind_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop, self._lock = loop, asyncio.Lock()
        elif self._loop is not loop:
            raise RuntimeError("Substrate ChannelManager was created on another event loop and cannot be used here")

    async def _swap(self, material: Material) -> grpc.aio.Channel:
        async with self._lock:
            if self._channel is not None and material.digest == self._watcher.accepted_digest:
                return self._channel
            old, self._channel = self._channel, self._build(material)
            self._watcher.accept(material)
            channel = self._channel
        if old is not None:
            logger.info("Substrate credentials changed; switched to a rebuilt channel")
            self._on_probe_due()
            task = asyncio.create_task(old.close(grace=self._settings.mutation_deadline_s))
            self._closing[task] = old
            task.add_done_callback(lambda done: self._closing.pop(done, None))
        return channel

    def _build(self, material: Material) -> grpc.aio.Channel:
        # Positional order per grpc: root_certificates, private_key, certificate_chain.
        credentials = grpc.ssl_channel_credentials(material.ca, material.key, material.chain)
        options = []
        if self._settings.tls_server_name:
            options.append(("grpc.ssl_target_name_override", self._settings.tls_server_name))
        return grpc.aio.secure_channel(self._settings.endpoint, credentials, options=options)
