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

"""The CodeMinions shutdown drain: one deadline from ``CODEMINIONS_SHUTDOWN_DRAIN_S`` covers the approval-notice tasks,
the tracked stop steps and the channel drain; the first two are awaited before the channel and the runtime close."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI

from codemie.configs import config
from codemie.rest_api.main import _stop_codeminions
from codemie.service.codeminions import wiring
from codemie.service.codeminions_chat.assistant_kind import CODEMINION_KIND
from codemie.service.codeminions_chat.feed_minion_decisions import MINION_DECISIONS
from codemie.service.codeminions_chat.turn_sender import MinionTurnSender
from codemie.service.conversation import turn_senders


class _Notices:
    """An approval service whose notice step runs ``body``."""

    def __init__(self, body):
        self._body = body

    async def notify_decided(self, item_id: str) -> None:
        await self._body(item_id)


def _outcome(item_id: str = "item-1"):
    return SimpleNamespace(item=SimpleNamespace(item_id=item_id, requested_by=SimpleNamespace(kind=MINION_DECISIONS)))


def _sender(monkeypatch, body) -> MinionTurnSender:
    sender = MinionTurnSender(approvals=lambda: _Notices(body), claim=lambda _cid: None)
    monkeypatch.setitem(turn_senders._SENDERS, CODEMINION_KIND.name, sender)
    return sender


def _app(events: list[str]) -> FastAPI:
    app = FastAPI()
    runtime = MagicMock()
    runtime.close = AsyncMock(side_effect=lambda: events.append("runtime-closed"))
    app.state.codeminions = runtime
    return app


@pytest.fixture
def closed_wiring(monkeypatch):
    """``close_wiring`` replaced by a recorder of its order and of the drain it was given."""
    events: list[str] = []
    drains: list[float] = []

    async def _close_wiring(drain_s=0):
        events.append("wiring-closed")
        drains.append(drain_s)

    monkeypatch.setattr(wiring, "close_wiring", _close_wiring)
    return events, drains


@pytest.mark.asyncio
async def test_a_notice_task_is_awaited_before_the_channel_and_the_runtime_close(monkeypatch, closed_wiring):
    events, _ = closed_wiring
    monkeypatch.setattr(config, "CODEMINIONS_SHUTDOWN_DRAIN_S", 2.0)

    async def _notice(_item_id):
        await asyncio.sleep(0.05)
        events.append("notice-done")

    sender = _sender(monkeypatch, _notice)
    await sender.continue_after(_outcome(), SimpleNamespace(conversation_id="c-1"))

    await asyncio.wait_for(_stop_codeminions(_app(events)), timeout=3)

    assert events == ["notice-done", "wiring-closed", "runtime-closed"]


@pytest.mark.asyncio
async def test_the_channel_drain_gets_what_the_notice_tasks_left_of_the_budget(monkeypatch, closed_wiring):
    events, drains = closed_wiring
    monkeypatch.setattr(config, "CODEMINIONS_SHUTDOWN_DRAIN_S", 1.0)

    async def _notice(_item_id):
        await asyncio.sleep(0.2)

    sender = _sender(monkeypatch, _notice)
    await sender.continue_after(_outcome(), SimpleNamespace(conversation_id="c-1"))

    await asyncio.wait_for(_stop_codeminions(_app(events)), timeout=3)

    assert len(drains) == 1
    assert 0.5 < drains[0] <= 0.81


@pytest.mark.asyncio
async def test_a_notice_task_past_the_budget_is_cancelled_before_the_channel_closes(monkeypatch, closed_wiring):
    events, drains = closed_wiring
    monkeypatch.setattr(config, "CODEMINIONS_SHUTDOWN_DRAIN_S", 0.1)

    async def _notice(_item_id):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            events.append("notice-cancelled")
            raise

    sender = _sender(monkeypatch, _notice)
    await sender.continue_after(_outcome(), SimpleNamespace(conversation_id="c-1"))
    await asyncio.sleep(0)

    await asyncio.wait_for(_stop_codeminions(_app(events)), timeout=2)

    assert events == ["notice-cancelled", "wiring-closed", "runtime-closed"]
    assert len(drains) == 1
    assert drains[0] < 0.01


@pytest.mark.asyncio
async def test_a_tracked_stop_step_is_awaited_before_close_wiring_starts(monkeypatch):
    await wiring.close_wiring()
    monkeypatch.setattr(config, "CODEMINIONS_SHUTDOWN_DRAIN_S", 2.0)
    monkeypatch.setitem(turn_senders._SENDERS, CODEMINION_KIND.name, MinionTurnSender())
    events: list[str] = []
    wired = wiring.wiring_for(MagicMock())
    monkeypatch.setattr(wired._transport, "close", AsyncMock())
    real_close_wiring = wiring.close_wiring
    drains: list[float] = []

    async def _close_wiring(drain_s=0):
        events.append("wiring-closing")
        drains.append(drain_s)
        await real_close_wiring(drain_s)

    monkeypatch.setattr(wiring, "close_wiring", _close_wiring)

    async def _stop_step():
        await asyncio.sleep(0.05)
        events.append("stop-done")

    wired.snapshots.track(_stop_step())

    await asyncio.wait_for(_stop_codeminions(_app(events)), timeout=3)

    assert events == ["stop-done", "wiring-closing", "runtime-closed"]
    assert 1.0 < drains[0] < 2.0
