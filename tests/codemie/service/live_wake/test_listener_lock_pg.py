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

"""AR-2 on a real PostgreSQL: while another session holds the process lock and wakes keep arriving, the listener's take
is refused; once the session lets go, the listener holds the lock within ``LOCK_RETAKE_S`` plus one round, wakes still
arriving. Own ``PROCESS_KEY`` and channel per test, so parallel workers do not interfere. Needs
``HOSTED_TEST_DATABASE_URL``.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import time

import asyncpg
import pytest
from sqlalchemy.engine import make_url

from codemie.service.live_wake import listener as wake_listener, process_lock
from codemie.service.live_wake.hub import WakeHub
from codemie.service.live_wake.listener import WakeListener

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("HOSTED_TEST_DATABASE_URL"),
        reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
    ),
]

TEST_RETAKE_S = 0.2


def _dsn() -> str:
    url = make_url(os.environ["HOSTED_TEST_DATABASE_URL"])
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


async def _connect(*, timeout: float):
    return await asyncpg.connect(_dsn(), timeout=timeout)


async def test_the_listener_retakes_a_released_lock_while_wakes_keep_arriving_pg(monkeypatch):
    key = secrets.randbelow(2**31 - 2) + 1
    channel = f"lean_wake_lock_{secrets.token_hex(4)}"
    monkeypatch.setattr(process_lock, "PROCESS_KEY", key)
    monkeypatch.setattr(process_lock, "_held", False)
    monkeypatch.setattr(wake_listener, "LOCK_RETAKE_S", TEST_RETAKE_S)
    monkeypatch.setattr(wake_listener, "CHANNEL", channel)

    hub = WakeHub()
    holder = await _connect(timeout=10)
    await holder.execute("SELECT pg_advisory_lock($1, $2)", process_lock.NAMESPACE, key)
    listener = WakeListener(hub, _connect)
    stop_feeding = asyncio.Event()

    async def feed() -> None:
        while not stop_feeding.is_set():
            hub.committed(["session:s-lock"])
            await asyncio.sleep(0.01)

    feeder = asyncio.create_task(feed())
    try:
        await listener.start()
        deadline = time.monotonic() + 5
        while not listener.ever_connected():
            assert time.monotonic() < deadline, "listener never connected"
            await asyncio.sleep(0.01)
        await asyncio.sleep(TEST_RETAKE_S * 3)  # several rounds and timed retakes, all refused
        assert not process_lock.holds_lock()

        await holder.execute("SELECT pg_advisory_unlock($1, $2)", process_lock.NAMESPACE, key)
        released = time.monotonic()
        while not process_lock.holds_lock():
            assert time.monotonic() - released < TEST_RETAKE_S + 1.0, "the lock was not retaken"
            await asyncio.sleep(0.01)
    finally:
        stop_feeding.set()
        await feeder
        await listener.stop()
        await holder.close()
