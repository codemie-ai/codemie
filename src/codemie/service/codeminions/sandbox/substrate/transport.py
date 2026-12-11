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

"""mTLS HTTP transport to the E2 router that follows credential rotation on disk.

Every request checks the router's identity against ``CODEMINIONS_ROUTER_TLS_SERVER_NAME``: the name is sent as the
``sni_hostname`` request extension, which httpcore uses as ``server_hostname`` for both SNI and hostname
verification, so a router presenting another name fails the handshake before any request byte is written. The
``Host`` header is the actor's authority and plays no part in that check.

Before a request the CA file and client bundle are stat'ed; changed content builds a new client, and the replaced
one is closed after the longest poll plus its margin so in-flight polls on it finish. An unreadable or unparsable
file keeps the working client and is retried on the next request.

A TLS error raised while an answer body is read is mapped the same way as one raised while sending: the response's
stream is wrapped, so the channel sees a typed channel error and never this transport's settings.

``timing`` is the channel's view of these settings (``ChannelTiming``): the poll margin already clamped under the
router's route timeout, the request and pool timeouts and the pool size.

The transport belongs to the event loop that first used it; using it from another loop raises ``RuntimeError``.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import ssl
import tempfile
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from codemie.configs.logger import logger
from codemie.clients.codeminions_contract import contract
from codemie.service.codeminions.channel.client import ChannelTiming
from codemie.service.codeminions.channel.errors import ChannelError, HostUnavailable, RouterConfigError
from codemie.service.codeminions.credentials import BadCredentials, CredentialWatcher, Material, ca_context
from codemie.service.codeminions.sandbox.substrate.settings import ROUTER_DEFAULTS, SubstrateEnv, SubstrateSettings
from codemie.service.codeminions.sandbox.values import ChannelAddress

# The router base URL is read into SubstrateSettings.router_base_url.
BASE_URL_SETTING = "CODEMINIONS_ROUTER_BASE_URL"
CA_SETTING = "CODEMINIONS_ROUTER_CA_PATH"
BUNDLE_SETTING = "CODEMINIONS_ROUTER_BUNDLE_PATH"
TLS_SERVER_NAME_SETTING = "CODEMINIONS_ROUTER_TLS_SERVER_NAME"
# The router's route timeout; a long poll plus its margin must stay below it.
ROUTE_TIMEOUT_S = 300
_DEFAULTS = ROUTER_DEFAULTS


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _number(value: object, name: str) -> float:
    default = _DEFAULTS[name]
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    # Rejects nan, inf and non-positive values; bool is a number to float() but never a duration or size.
    return number if 0 < number < float("inf") and not isinstance(value, bool) else default


def _max_wait_s() -> int:
    """The largest wait_max_s over the contract versions the host accepts."""
    return max(contract.load(v).limits["wait_max_s"] for v in contract.window())


@dataclass(frozen=True)
class RouterSettings:
    """Settings of the router transport, read from the provider environment like the Substrate settings."""

    ca_path: str
    bundle_path: str
    tls_server_name: str
    wait_margin_s: float
    request_timeout_s: float
    pool_size: int
    pool_timeout_s: float
    wait_max_s: int

    @classmethod
    def load(cls) -> RouterSettings:
        """Read the provider's environment; a malformed value raises (pydantic ``ValidationError``)."""
        return cls.from_env(SubstrateEnv())

    @classmethod
    def from_env(cls, env: SubstrateEnv) -> RouterSettings:
        wait_max_s = _max_wait_s()
        size = _number(env.CODEMINIONS_ROUTER_POOL_SIZE, "POOL_SIZE")
        # Room left under the route timeout; a margin at or above it would let the router cut a poll short.
        room = ROUTE_TIMEOUT_S - wait_max_s - 1
        return cls(
            ca_path=_text(env.CODEMINIONS_ROUTER_CA_PATH),
            bundle_path=_text(env.CODEMINIONS_ROUTER_BUNDLE_PATH),
            tls_server_name=_text(env.CODEMINIONS_ROUTER_TLS_SERVER_NAME),
            wait_margin_s=min(_number(env.CODEMINIONS_ROUTER_WAIT_MARGIN_S, "WAIT_MARGIN_S"), room),
            request_timeout_s=_number(env.CODEMINIONS_ROUTER_REQUEST_TIMEOUT_S, "REQUEST_TIMEOUT_S"),
            pool_size=int(size) if size == int(size) else _DEFAULTS["POOL_SIZE"],
            pool_timeout_s=_number(env.CODEMINIONS_ROUTER_POOL_TIMEOUT_S, "POOL_TIMEOUT_S"),
            wait_max_s=wait_max_s,
        )

    @property
    def timing(self) -> ChannelTiming:
        return ChannelTiming(
            wait_margin_s=self.wait_margin_s,
            request_timeout_s=self.request_timeout_s,
            pool_timeout_s=self.pool_timeout_s,
            pool_size=self.pool_size,
        )


# OpenSSL X509_V_ERR_HOSTNAME_MISMATCH.
_HOSTNAME_MISMATCH = 62
# A TLS stream that ends early is a connection failure, not a credential problem.
_EOF_ERRORS = (ssl.SSLEOFError, ssl.SSLZeroReturnError)
# Answers are read under a byte cap, so they must arrive as sent: no compressed body is inflated before the cap.
_IDENTITY_ENCODING = {"Accept-Encoding": "identity"}


class RouterTransport:
    """Sends streamed HTTP requests to the router over mTLS, rebuilding the client when credentials change."""

    def __init__(self, settings: RouterSettings, base_settings: SubstrateSettings):
        self._settings = settings
        self._base_settings = base_settings
        self.timing = settings.timing
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock: asyncio.Lock | None = None
        self._client: httpx.AsyncClient | None = None
        self._watcher = CredentialWatcher(settings.ca_path, settings.bundle_path, CA_SETTING, BUNDLE_SETTING)
        self._closing: dict[asyncio.Task, httpx.AsyncClient] = {}

    async def request(  # noqa: PLR0913  # signature fixed by the plan: address, method, path plus keyword request options
        self,
        address: ChannelAddress,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str],
        json: Any = None,
        params: Mapping[str, Any] | None = None,
        read_timeout: float,
    ) -> httpx.Response:
        """Send one request and return the streamed response; the caller reads and closes its body."""
        base_url = address.base_url or self._base_settings.router_base_url
        _check_base_url(base_url)
        server_name = self._server_name()
        client = await self._get_client()
        request = client.build_request(
            method,
            base_url.rstrip("/") + path,
            headers=_merged_headers(address, headers),
            json=json,
            params=params,
            timeout=httpx.Timeout(
                self._settings.request_timeout_s, read=read_timeout, pool=self._settings.pool_timeout_s
            ),
            extensions={"sni_hostname": server_name},
        )
        try:
            response = await client.send(request, stream=True)
        except (httpx.TransportError, ssl.SSLError) as exc:
            # httpcore leaves an ssl.SSLError raised while reading (a TLS alert after the handshake) unwrapped.
            raise classify_failure(exc) from None
        response.stream = _ClassifyingStream(response.stream)
        return response

    async def close(self) -> None:
        client, self._client = self._client, None
        self._watcher.reset()
        pending = dict(self._closing)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for old in pending.values():
            await old.aclose()
        if client is not None:
            await client.aclose()

    def _server_name(self) -> str:
        if not self._settings.tls_server_name:
            raise RouterConfigError(TLS_SERVER_NAME_SETTING)
        return self._settings.tls_server_name

    async def _get_client(self) -> httpx.AsyncClient:
        self._bind_loop()
        try:
            material = self._watcher.changed(self._client is not None)
        except BadCredentials as bad:
            if self._client is None:
                raise RouterConfigError(bad.setting) from None
            logger.warning(f"Router credentials not reloaded: {bad.setting} is unreadable or unparsable")
            return self._client
        if material is None:
            return self._client
        return await self._swap(material)

    def _bind_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop, self._lock = loop, asyncio.Lock()
        elif self._loop is not loop:
            raise RuntimeError("RouterTransport was created on another event loop and cannot be used here")

    async def _swap(self, material: Material) -> httpx.AsyncClient:
        async with self._lock:
            if self._client is not None and material.digest == self._watcher.accepted_digest:
                return self._client
            try:
                built = self._build(material)
            except BadCredentials as bad:
                if self._client is None:
                    raise RouterConfigError(bad.setting) from None
                # Not rebuilt again until the files change: a bad rotation must not cost every request a rebuild.
                self._watcher.refuse(material)
                logger.warning(f"Router credentials not reloaded: {bad.setting} was refused by TLS")
                return self._client
            old, self._client = self._client, built
            self._watcher.accept(material)
        if old is not None:
            logger.info("Router credentials changed; switched to a rebuilt client")
            task = asyncio.create_task(self._retire(old))
            self._closing[task] = old
            task.add_done_callback(lambda done: self._closing.pop(done, None))
        return built

    async def _retire(self, old: httpx.AsyncClient) -> None:
        await asyncio.sleep(self._settings.wait_max_s + self._settings.wait_margin_s)
        await old.aclose()

    def _build(self, material: Material) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            verify=_ssl_context(material),
            limits=httpx.Limits(max_connections=self._settings.pool_size),
            timeout=httpx.Timeout(self._settings.request_timeout_s, pool=self._settings.pool_timeout_s),
        )


class _ClassifyingStream(httpx.AsyncByteStream):
    """An answer body whose TLS read errors leave as typed channel errors (``classify_failure``)."""

    def __init__(self, inner: httpx.AsyncByteStream) -> None:
        self._inner = inner

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._inner:
                yield chunk
        except ssl.SSLError as exc:
            # httpcore leaves an ssl.SSLError raised while reading (a TLS alert after the handshake) unwrapped.
            logger.warning(f"Channel answer read failed: {type(exc).__name__}")
            raise classify_failure(exc) from exc

    async def aclose(self) -> None:
        await self._inner.aclose()


def _merged_headers(address: ChannelAddress, headers: Mapping[str, str]) -> dict[str, str]:
    merged = {**address.headers_map(), **headers, **_IDENTITY_ENCODING}
    if address.authority:
        merged["Host"] = address.authority
    return merged


def _check_base_url(base_url: str) -> None:
    """Only https, or http to loopback, is allowed; anything else is a configuration error."""
    parts = urlsplit(base_url)
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and _is_loopback(parts.hostname):
        return
    raise RouterConfigError(BASE_URL_SETTING)


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _ssl_context(material: Material) -> ssl.SSLContext:
    """A verifying context trusting only the router CA, presenting the client bundle; never weakened."""
    ctx = ca_context(material.ca, CA_SETTING)
    _load_client_cert(ctx, material)
    return ctx


def _load_client_cert(ctx: ssl.SSLContext, material: Material) -> None:
    """``load_cert_chain`` reads only files, so the bundle goes through a 0600 temp file removed right after."""
    fd, path = tempfile.mkstemp(suffix=".pem")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(material.chain + material.key)
        ctx.load_cert_chain(path)
    except OSError:  # ssl.SSLError is an OSError
        raise BadCredentials(BUNDLE_SETTING) from None
    finally:
        Path(path).unlink()


def _chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _ssl_setting(exc: BaseException) -> str | None:
    if isinstance(exc, ssl.SSLCertVerificationError):
        return TLS_SERVER_NAME_SETTING if exc.verify_code == _HOSTNAME_MISMATCH else CA_SETTING
    if isinstance(exc, ssl.SSLError) and not isinstance(exc, _EOF_ERRORS):
        return BUNDLE_SETTING
    return None


def classify_failure(exc: Exception) -> ChannelError:
    """Map a transport failure to a typed channel error; only type names are logged, never the message."""
    for link in _chain(exc):
        # `link` is a caught exception being inspected, never raised
        setting = _ssl_setting(link)  # NOSONAR(S112)
        if setting is not None:
            # only the type name of the caught exception is logged; nothing is raised here
            logger.warning(f"Router TLS failed: {type(link).__name__}; check {setting}")  # NOSONAR(S112)
            return RouterConfigError(setting)
    cause = list(_chain(exc))[-1]  # the local root cause
    if isinstance(exc, httpx.PoolTimeout):
        logger.warning(f"Router connection pool exhausted: PoolTimeout caused by {type(cause).__name__}")
    else:
        logger.warning(f"Router unreachable: {type(exc).__name__} caused by {type(cause).__name__}")
    return HostUnavailable(type(exc).__name__)
