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

"""The bridge's wiring: the user sessions' wake hub and the post-commit history pair schedule."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from codemie.service.codeminions import wiring
from codemie.service.codeminions.channel.client import ChannelClient, UnavailableTransport
from codemie.service.codeminions_chat import wake as wake_module, wiring as chat_wiring
from codemie.service.codeminions_chat.history_pairs import HistoryPairWriter, PairScheduler
from codemie.service.codeminions_chat.turn_end import TurnEndStep
from tests.codemie.sqlite_harness import constrained_sqlite_engine


def _sqlite_wiring() -> wiring.CodeMinionsWiring:
    engine = constrained_sqlite_engine()
    return wiring.CodeMinionsWiring(None, ChannelClient(UnavailableTransport()), wiring._no_address, engine=engine)


# --- the post-commit history pair schedule -----------------------------------------------------------------------


@pytest.fixture
def clean_pairs():
    yield
    wake_module.uninstall_pairs()


@pytest.mark.asyncio
async def test_start_pairs_installs_the_pair_schedule_and_stop_pairs_uninstalls_it(clean_pairs):
    built = chat_wiring.ChatWiring(_sqlite_wiring())

    await built.start_pairs()

    schedule = wake_module._pairs
    assert isinstance(schedule, PairScheduler)
    assert wake_module._pairs_loop is asyncio.get_running_loop()
    assert isinstance(schedule._writer, HistoryPairWriter)
    assert isinstance(schedule._turn_end, TurnEndStep)
    assert schedule._writer._events is built.core.events
    assert schedule._turn_end._events is built.core.events

    await built.stop_pairs()
    await built.stop_pairs()  # idempotent

    assert wake_module._pairs is None and wake_module._pairs_loop is None


@pytest.mark.asyncio
async def test_stop_pairs_leaves_a_schedule_installed_by_another_wiring(clean_pairs):
    first, second = chat_wiring.ChatWiring(_sqlite_wiring()), chat_wiring.ChatWiring(_sqlite_wiring())
    await first.start_pairs()
    await second.start_pairs()
    installed = wake_module._pairs

    await first.stop_pairs()

    assert wake_module._pairs is installed
    await second.stop_pairs()
    assert wake_module._pairs is None


@pytest.mark.asyncio
async def test_module_stop_pairs_stops_the_current_wirings_schedule(clean_pairs, monkeypatch):
    core = _sqlite_wiring()
    monkeypatch.setattr(wiring, "_current", core)
    await chat_wiring.chat_for(core).start_pairs()

    await chat_wiring.stop_pairs()  # the lifespan shutdown order: the pairs, then the core wiring

    assert wake_module._pairs is None


def test_pair_lock_is_chosen_by_the_engine_dialect():
    from codemie.service.codeminions_chat.conversation_lock import ConversationLock, NoConversationLock  # noqa: PLC0415

    sqlite = chat_wiring.ChatWiring(_sqlite_wiring())._pair_scheduler()
    assert isinstance(sqlite._writer._lock, NoConversationLock)

    core = _sqlite_wiring()
    core.engine = MagicMock()
    core.engine.dialect.name = "postgresql"
    postgres = chat_wiring.ChatWiring(core)._pair_scheduler()
    assert isinstance(postgres._writer._lock, ConversationLock)
    assert postgres._turn_end._lock is postgres._writer._lock
