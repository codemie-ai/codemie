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

"""CR-001: the app wiring the turn owner depends on: ``_start_feed_wake`` runs ``turn_owner.watch`` on the installed hub
(the only place a claimed turn is aborted on a stop) and importing the app registers ``turn_owner.sweep`` for every
listener reconnect."""

from __future__ import annotations

import asyncio

import pytest

from codemie.rest_api import main
from codemie.service.conversation import turn_owner
from codemie.service.live_wake import hub as live_hub, runtime

pytestmark = pytest.mark.asyncio


async def test_the_feed_wake_start_runs_the_turn_owner_watch_on_the_installed_hub(monkeypatch):
    monkeypatch.setattr(runtime, "listens_on_postgres", lambda: False)
    before = set(turn_owner._TASKS)

    await main._start_feed_wake()
    try:
        [task] = set(turn_owner._TASKS) - before
        coro = task.get_coro()
        assert coro.__qualname__ == "watch" and not task.done()
        assert coro.cr_frame.f_locals["hub"] is live_hub.current() is not None
    finally:
        await main._stop_feed_wake()

    await asyncio.wait_for(task, 1)


async def test_importing_the_app_runs_the_sweep_on_every_listener_reconnect():
    sweeps = [cb for cb in runtime._reconnect_callbacks if getattr(cb, "func", None) is turn_owner.sweep]
    assert [cb.args for cb in sweeps] == [("assistant",)]
