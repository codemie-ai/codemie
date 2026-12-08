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

"""PostgresClient.dispose_async_engines closes the async and ledger engines inside the running event loop."""

from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.clients.postgres import PostgresClient


@pytest.fixture
def caches():
    with (
        patch.dict(PostgresClient._async_engines, clear=True),
        patch.dict(PostgresClient._ledger_async_engines, clear=True),
        patch.dict(PostgresClient._ledger_stream_slots, clear=True),
    ):
        yield


@pytest.mark.asyncio
async def test_dispose_async_engines_awaits_dispose_on_async_and_ledger_engines_and_clears_caches(caches):
    pid = os.getpid()
    async_engine = MagicMock(dispose=AsyncMock())
    ledger_engine = MagicMock(dispose=AsyncMock())
    PostgresClient._async_engines[pid] = async_engine
    PostgresClient._ledger_async_engines[pid] = ledger_engine
    PostgresClient._ledger_stream_slots[pid] = asyncio.BoundedSemaphore(1)

    await PostgresClient.dispose_async_engines()

    async_engine.dispose.assert_awaited_once()
    ledger_engine.dispose.assert_awaited_once()
    assert pid not in PostgresClient._async_engines
    assert pid not in PostgresClient._ledger_async_engines
    assert pid not in PostgresClient._ledger_stream_slots


@pytest.mark.asyncio
async def test_dispose_async_engines_without_cached_engines_does_not_raise(caches):
    await PostgresClient.dispose_async_engines()

    assert not PostgresClient._async_engines
    assert not PostgresClient._ledger_async_engines
    assert not PostgresClient._ledger_stream_slots


@pytest.mark.asyncio
async def test_dispose_async_engines_with_only_the_async_engine_cached(caches):
    pid = os.getpid()
    async_engine = MagicMock(dispose=AsyncMock())
    PostgresClient._async_engines[pid] = async_engine

    await PostgresClient.dispose_async_engines()

    async_engine.dispose.assert_awaited_once()
    assert pid not in PostgresClient._async_engines


@pytest.mark.asyncio
async def test_dispose_async_engines_disposes_the_ledger_engine_when_the_async_engine_dispose_raises(caches):
    pid = os.getpid()
    async_engine = MagicMock(dispose=AsyncMock(side_effect=RuntimeError("loop is closed")))
    ledger_engine = MagicMock(dispose=AsyncMock())
    PostgresClient._async_engines[pid] = async_engine
    PostgresClient._ledger_async_engines[pid] = ledger_engine

    await PostgresClient.dispose_async_engines()

    async_engine.dispose.assert_awaited_once()
    ledger_engine.dispose.assert_awaited_once()
    assert pid not in PostgresClient._async_engines
    assert pid not in PostgresClient._ledger_async_engines
