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


"""Bounds how many workspace sends one API process works on at once.

A send holds its files and the packed archive in memory until it ends, so concurrent large sends could exhaust a
worker. Further sends wait for a free slot and are refused as busy once the queue time passes.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from codemie.configs import config
from codemie.core.hosted_applications.errors import HostedApplicationError


class _Slots:
    """The semaphore of the running event loop, with the limit it was built for."""

    loop: asyncio.AbstractEventLoop | None = None
    limit: int = 0
    semaphore: asyncio.Semaphore | None = None


_slots = _Slots()


def _semaphore() -> asyncio.Semaphore:
    """A semaphore belongs to one event loop; it is rebuilt when the loop or the configured limit changes."""
    loop = asyncio.get_running_loop()
    limit = config.HOSTED_APPS_WORKSPACE_SEND_MAX_CONCURRENT
    if _slots.semaphore is None or _slots.loop is not loop or _slots.limit != limit:
        _slots.loop, _slots.limit, _slots.semaphore = loop, limit, asyncio.Semaphore(limit)
    return _slots.semaphore


@asynccontextmanager
async def admitted() -> AsyncIterator[None]:
    """Hold one send slot for the body, or raise ``SEND_BUSY`` when none frees up within the queue time."""
    semaphore = _semaphore()
    try:
        await asyncio.wait_for(semaphore.acquire(), config.HOSTED_APPS_WORKSPACE_SEND_QUEUE_SECONDS)
    except TimeoutError as exc:
        raise HostedApplicationError(
            "SEND_BUSY", "Too many workspace sends are running; retry in a moment", 429
        ) from exc
    try:
        yield
    finally:
        semaphore.release()
