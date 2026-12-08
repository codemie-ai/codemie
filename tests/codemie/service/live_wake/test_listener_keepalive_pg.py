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

"""AC8 on a real PostgreSQL: the listener's own connection, opened by ``connect_listener`` in the TLS mode production
uses (``sslmode=require``), carries SO_KEEPALIVE and the idle value of the shared ``KEEPALIVE`` tuple on its client
socket. Needs ``HOSTED_TEST_DATABASE_URL``.
"""

from __future__ import annotations

import os
import socket
from unittest.mock import patch

import pytest
from sqlalchemy.engine import make_url

from codemie.clients import postgres_listener
from codemie.service.live_wake.listener import WakeListener

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("HOSTED_TEST_DATABASE_URL"),
        reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
    ),
]


def _url(sslmode: str) -> str:
    url = make_url(os.environ["HOSTED_TEST_DATABASE_URL"]).set(drivername="postgresql")
    return url.update_query_dict({"sslmode": sslmode}).render_as_string(hide_password=False)


async def _connect_like_production():
    """Production runs ``sslmode=require``, and only that is tested: a database that refuses TLS skips the test, since
    a plain socket would not prove the keepalives reach the socket under the TLS transport."""
    with (
        patch.object(postgres_listener.config, "PG_URL", _url("require")),
        patch.object(postgres_listener.config, "PG_IAM_AUTH_PROVIDER", ""),
    ):
        try:
            return await postgres_listener.connect_listener(timeout=10)
        except ConnectionError as exc:
            pytest.skip(f"The test database refuses TLS (sslmode=require): {type(exc).__name__}")


async def test_the_listener_connection_has_the_shared_keepalives_on_its_tls_socket_pg():
    conn = await _connect_like_production()
    try:
        assert conn._transport.get_extra_info("ssl_object") is not None  # the TLS transport, never a plain socket
        await WakeListener._set_keepalives(conn)

        sock = conn._transport.get_extra_info("socket")
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0
        idle_name = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE")
        assert sock.getsockopt(socket.IPPROTO_TCP, idle_name) == postgres_listener.KEEPALIVE.idle_s
        assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL) == postgres_listener.KEEPALIVE.interval_s
        assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == postgres_listener.KEEPALIVE.count
    finally:
        await conn.close()
