# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""Raw asyncpg connection for LISTEN/NOTIFY, built from explicit arguments (never a DSN).

Kept apart from ``PostgresClient``: the listener needs the URL's host, port, user, database and TLS mode as separate
asyncpg arguments, and, with an IAM provider, a password callable that fetches a fresh token off the event loop.
"""

from __future__ import annotations

import asyncio
import socket
import ssl
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple

import asyncpg
from sqlalchemy.engine import URL, make_url

from codemie.clients import postgres
from codemie.configs import config
from codemie.configs.logger import logger

# asyncpg takes `ssl=`. verify-ca/verify-full are not in this map: the listener enforces them with an SSLContext.
_SSL_MODES: dict[str, str | bool] = {
    "require": "require",
    "prefer": "prefer",
    "allow": "allow",
    "disable": False,
    "true": "require",
    "false": False,
}


class Keepalive(NamedTuple):
    """TCP keepalive settings: the server-side ``SET`` statements and the client socket options both come from one."""

    idle_s: int
    interval_s: int
    count: int
    user_timeout_ms: int


KEEPALIVE = Keepalive(idle_s=10, interval_s=5, count=3, user_timeout_ms=25000)


def set_socket_keepalives(conn: Any, ka: Keepalive = KEEPALIVE) -> None:
    """Set kernel TCP keepalives on an asyncpg connection's client socket, so a dead peer is noticed without probes.

    asyncpg 0.30 has no public API for the socket; it is reached through the connection's transport (also with TLS,
    where the transport still exposes the underlying socket). A missing socket, constant or refused option is only
    logged at warning level.
    """
    transport = getattr(conn, "_transport", None)
    sock = transport.get_extra_info("socket") if transport is not None else None
    if sock is None:
        logger.warning("Listener connection has no client socket, TCP keepalives not set on it")
        return
    idle_name = "TCP_KEEPIDLE" if hasattr(socket, "TCP_KEEPIDLE") else "TCP_KEEPALIVE"
    options: list[tuple[str, str, int]] = [
        ("SOL_SOCKET", "SO_KEEPALIVE", 1),
        ("IPPROTO_TCP", idle_name, ka.idle_s),
        ("IPPROTO_TCP", "TCP_KEEPINTVL", ka.interval_s),
        ("IPPROTO_TCP", "TCP_KEEPCNT", ka.count),
        ("IPPROTO_TCP", "TCP_USER_TIMEOUT", ka.user_timeout_ms),
    ]
    for level_name, opt_name, value in options:
        level, opt = getattr(socket, level_name, None), getattr(socket, opt_name, None)
        if level is None or opt is None:
            logger.warning(f"Socket option {opt_name} is not available here, left unset on the listener connection")
            continue
        try:
            sock.setsockopt(level, opt, value)
        except OSError as exc:
            logger.warning(f"Could not set {opt_name} on the listener socket: {type(exc).__name__}")


def _query_value(url: URL, key: str) -> str | None:
    """A query key of the URL; a repeated key uses the last value, as libpq does."""
    value = url.query.get(key)
    if isinstance(value, tuple):
        value = value[-1] if value else None
    return str(value) if value else None


def _resolve_endpoint(url: URL) -> tuple[str | None, int | None, str | None]:
    """The host, port and user to connect to: the URL's own parts win, then the ``host``/``port`` query keys.

    A libpq URL may carry them only in the query (``postgresql:///db?host=/var/run/postgresql&port=5433``, a socket
    directory or a host list); the same triple feeds the connection and the IAM token.
    """
    host = url.host or _query_value(url, "host")
    port = url.port
    if port is None:
        raw_port = _query_value(url, "port")
        port = int(raw_port) if raw_port and raw_port.isdigit() else None
    return host, port, url.username


def _ssl_context(
    mode: str, rootcert: str | None, client_chain: tuple[str, str | None, str | None] | None
) -> ssl.SSLContext:
    """The TLS context of a listener that needs an SSLContext: a verify mode, or any TLS mode with a client chain.

    ``verify-ca`` checks the chain only, ``verify-full`` the host name too; ``sslrootcert`` names the only trusted
    root, without it the system trust store is used. The other modes (``require``/``prefer``/``allow``) do not verify
    the server, as in libpq. An unreadable root file raises, so the connect fails instead of falling back to an
    unverified connection. ``client_chain`` is ``(sslcert, sslkey, sslpassword)``; a chain that cannot be loaded
    raises a ``ValueError`` naming only the ``sslcert`` option, never a path or the password.
    """
    context = ssl.create_default_context(cafile=rootcert)
    verifying = mode in ("verify-ca", "verify-full")
    context.check_hostname = mode == "verify-full"
    context.verify_mode = ssl.CERT_REQUIRED if verifying else ssl.CERT_NONE
    if client_chain:
        try:
            context.load_cert_chain(*client_chain)
        except OSError:  # ssl.SSLError is an OSError
            raise ValueError(
                "The client certificate of the listener (sslcert/sslkey/sslpassword) cannot be loaded"
            ) from None
    return context


async def connect_listener(
    *,
    connect: Callable[..., Awaitable[asyncpg.Connection]] = asyncpg.connect,
    timeout: float,
) -> asyncpg.Connection:
    """Open one raw asyncpg connection (for LISTEN) from explicit arguments, never a DSN.

    With ``PG_IAM_AUTH_PROVIDER`` the password is an async callable that fetches a fresh token off the
    event loop on every connect. TLS comes from the URL's ``sslmode``/``ssl`` key; no key means no ``ssl``.
    ``sslcert``/``sslkey``/``sslpassword`` add a client certificate to any TLS mode; ``require``/``prefer``/``allow``
    with ``sslcert`` send a certificate without server verification, use ``verify-ca``/``verify-full`` when
    verification is needed.
    """
    url = make_url(postgres.PostgresClient._get_connection_string())
    host, port, user = _resolve_endpoint(url)
    kwargs: dict = {
        "host": host,
        "port": port,
        "user": user,
        "database": url.database,
        "timeout": timeout,
    }
    if config.PG_IAM_AUTH_PROVIDER:

        async def _password() -> str:
            return await asyncio.to_thread(postgres._get_iam_token, host=host, port=port, user=user)

        kwargs["password"] = _password
    else:
        kwargs["password"] = url.password
    mode = (_query_value(url, "sslmode") or _query_value(url, "ssl") or "").lower()
    sslcert = _query_value(url, "sslcert")
    client_chain = (sslcert, _query_value(url, "sslkey"), _query_value(url, "sslpassword")) if sslcert else None
    if mode in ("verify-ca", "verify-full") or (client_chain and mode in _SSL_MODES and _SSL_MODES[mode]):
        kwargs["ssl"] = _ssl_context(mode, _query_value(url, "sslrootcert"), client_chain)
    elif mode:
        kwargs["ssl"] = _SSL_MODES.get(mode, mode)
    return await connect(**kwargs)
