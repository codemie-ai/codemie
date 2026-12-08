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

"""Tests for the per-session waiter registry and send queue of the feed wake hub."""

from __future__ import annotations

import asyncio

import pytest

from codemie.service.live_wake import hub as wake
from codemie.service.live_wake.hub import WakeHub

pytestmark = pytest.mark.asyncio

S = "session-s"
T = "session-t"


async def test_wake_releases_only_that_sessions_waiter():
    hub = WakeHub()
    armed_s, armed_t = hub.arm(S), hub.arm(T)
    shutdown = asyncio.Event()
    task_s = asyncio.create_task(hub.wait(armed_s, 5, shutdown))
    task_t = asyncio.create_task(hub.wait(armed_t, 0.05, shutdown))
    await asyncio.sleep(0)
    hub.wake(S)
    assert await task_s is True
    assert await task_t is False


async def test_wake_between_arm_and_wait_ends_the_wait_at_once():
    hub = WakeHub()
    armed = hub.arm(S)
    hub.wake(S)
    assert await asyncio.wait_for(hub.wait(armed, 5, asyncio.Event()), 1) is True


async def test_duplicate_wakes_are_harmless():
    hub = WakeHub()
    armed = hub.arm(S)
    hub.wake(S)
    hub.wake(S)
    assert await hub.wait(armed, 5, asyncio.Event()) is True
    hub.wake(S)
    assert hub._waiters == {}


async def test_wake_without_waiters_allocates_nothing():
    hub = WakeHub()
    hub.wake(S)
    hub.committed([S])
    assert hub._waiters == {}


async def test_registry_is_empty_after_wake_timeout_and_cancel():
    hub = WakeHub()
    shutdown = asyncio.Event()
    armed = hub.arm(S)
    hub.wake(S)
    await hub.wait(armed, 5, shutdown)
    assert hub._waiters == {}

    assert await hub.wait(hub.arm(S), 0.01, shutdown) is False
    assert hub._waiters == {}

    task = asyncio.create_task(hub.wait(hub.arm(S), 5, shutdown))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert hub._waiters == {}


async def test_two_waiters_on_one_session_are_both_woken_and_removed():
    hub = WakeHub()
    shutdown = asyncio.Event()
    tasks = [asyncio.create_task(hub.wait(hub.arm(S), 5, shutdown)) for _ in range(2)]
    await asyncio.sleep(0)
    hub.wake(S)
    assert await asyncio.gather(*tasks) == [True, True]
    assert hub._waiters == {}


async def test_shutdown_ends_the_wait_with_false():
    hub = WakeHub()
    shutdown = asyncio.Event()
    task = asyncio.create_task(hub.wait(hub.arm(S), 5, shutdown))
    await asyncio.sleep(0)
    shutdown.set()
    assert await asyncio.wait_for(task, 1) is False
    assert hub._waiters == {}


async def test_wake_all_releases_every_waiter():
    hub = WakeHub()
    shutdown = asyncio.Event()
    tasks = [asyncio.create_task(hub.wait(hub.arm(sid), 5, shutdown)) for sid in (S, T)]
    await asyncio.sleep(0)
    hub.wake_all()
    assert await asyncio.gather(*tasks) == [True, True]
    assert hub._waiters == {}


async def test_committed_wakes_local_waiters_and_queues_coalesced_ids():
    hub = WakeHub()
    hub.attach_sender()
    armed = hub.arm(S)
    hub.committed([S, T, S])
    assert await hub.wait(armed, 5, asyncio.Event()) is True
    assert await asyncio.wait_for(hub.next_batch(), 1) == ({S, T}, False)
    hub.committed([S])
    assert await asyncio.wait_for(hub.next_batch(), 1) == ({S}, False)


async def test_next_batch_waits_for_queued_ids():
    hub = WakeHub()
    hub.attach_sender()
    task = asyncio.create_task(hub.next_batch())
    await asyncio.sleep(0.01)
    assert not task.done()
    hub.committed([S])
    assert await asyncio.wait_for(task, 1) == ({S}, False)


async def test_nothing_is_queued_without_an_attached_sender():
    hub = WakeHub()
    hub.committed([S])
    hub.attach_sender()
    task = asyncio.create_task(hub.next_batch())
    await asyncio.sleep(0.01)
    assert not task.done()
    task.cancel()


async def test_detach_sets_down_and_wakes_no_waiter():
    hub = WakeHub()
    armed = hub.arm(S)
    hub.attach_sender()
    assert not hub.down.is_set()
    hub.detach_sender(clear_queue=False)
    assert hub.down.is_set()
    assert not armed.event.is_set()
    hub.attach_sender()
    assert not hub.down.is_set()
    hub.disarm(armed)


async def test_wait_any_returns_on_extra_event():
    hub = WakeHub()
    armed = hub.arm(S)
    extra = asyncio.Event()
    task = asyncio.create_task(hub.wait_any((armed,), 5, asyncio.Event(), extra))
    await asyncio.sleep(0)
    extra.set()
    assert await asyncio.wait_for(task, 1) is False
    assert hub._waiters == {}


async def test_down_starts_clear_and_stays_clear_without_listener():
    hub = WakeHub()
    assert not hub.down.is_set()
    assert hub.expects_listener is False and hub.reliable
    hub.committed([S])
    assert not hub.down.is_set()
    armed = hub.arm(S)
    assert await hub.wait_any((armed,), 0.01, asyncio.Event(), hub.down) is False


async def test_failure_detach_keeps_queue_and_committed_still_enqueues():
    hub = WakeHub()
    hub.attach_sender()
    hub.committed([S])
    hub.detach_sender(clear_queue=False)
    hub.committed([T])
    hub.attach_sender()
    assert await asyncio.wait_for(hub.next_batch(), 1) == ({S, T}, False)


async def test_stop_detach_clears_queue():
    hub = WakeHub()
    hub.attach_sender()
    hub.committed([S])
    hub.detach_sender(clear_queue=True)
    hub.committed([T])
    hub.attach_sender()
    task = asyncio.create_task(hub.next_batch())
    await asyncio.sleep(0.01)
    assert not task.done()
    task.cancel()


async def test_feed_live_false_without_hub_or_unreliable():
    assert wake.feed_live(None) is False
    hub = WakeHub()
    assert wake.feed_live(hub) is True
    hub.expects_listener = True
    assert wake.feed_live(hub) is False
    hub.attach_sender()
    assert wake.feed_live(hub) is True


async def test_overflow_drops_all_asks_a_rescan_and_logs_once_per_episode(monkeypatch):
    monkeypatch.setattr(wake, "MAX_QUEUED", 3)
    warnings: list[str] = []
    monkeypatch.setattr(wake.logger, "warning", lambda msg, *a, **k: warnings.append(msg))
    hub = WakeHub()
    hub.attach_sender()
    hub.committed(["id-a", "id-b"])
    hub.committed(["id-c", "id-d"])
    hub.committed(["id-e", "id-f", "id-g", "id-h"])
    assert len(warnings) == 1
    assert not any(f"id-{c}" in warnings[0] for c in "abcdefgh")
    # the queue is empty, yet the batch is released and reports the rescan
    assert await asyncio.wait_for(hub.next_batch(), 1) == (set(), True)
    task = asyncio.create_task(hub.next_batch())
    await asyncio.sleep(0.01)
    assert not task.done()  # the flag was taken with the batch

    # queueing works again and ends the episode; the next overflow warns anew
    hub.committed(["id-a"])
    assert await asyncio.wait_for(task, 1) == ({"id-a"}, False)
    hub.committed(["id-a", "id-b", "id-c", "id-d"])
    assert len(warnings) == 2


async def test_a_failed_send_restores_the_rescan_flag(monkeypatch):
    monkeypatch.setattr(wake, "MAX_QUEUED", 1)
    hub = WakeHub()
    hub.attach_sender()
    hub.committed(["id-a", "id-b"])
    keys, rescan = await asyncio.wait_for(hub.next_batch(), 1)
    hub.requeue(keys, rescan)
    assert await asyncio.wait_for(hub.next_batch(), 1) == (set(), True)


async def test_stop_detach_clears_the_rescan_flag(monkeypatch):
    monkeypatch.setattr(wake, "MAX_QUEUED", 1)
    hub = WakeHub()
    hub.attach_sender()
    hub.committed(["id-a", "id-b"])
    hub.detach_sender(clear_queue=True)
    hub.attach_sender()
    task = asyncio.create_task(hub.next_batch())
    await asyncio.sleep(0.01)
    assert not task.done()
    task.cancel()


async def test_wait_any_returns_on_a_wake_of_any_key_and_releases_every_waiter():
    hub = WakeHub()
    armed = [hub.arm(S), hub.arm(T)]
    waiting = asyncio.create_task(hub.wait_any(armed, 5, asyncio.Event()))
    await asyncio.sleep(0)
    hub.wake(T)
    assert await asyncio.wait_for(waiting, 1) is True
    assert hub._waiters == {}


async def test_wait_any_times_out_and_releases_every_waiter():
    hub = WakeHub()
    armed = [hub.arm(S), hub.arm(T)]
    assert await hub.wait_any(armed, 0.05, asyncio.Event()) is False
    assert hub._waiters == {}


async def test_wait_any_with_no_waiters_sleeps_until_the_timeout():
    hub = WakeHub()
    assert await hub.wait_any([], 0.05, asyncio.Event()) is False


async def test_wake_local_threadsafe_from_a_worker_thread_wakes_an_armed_waiter_and_queues_nothing():
    hub = WakeHub()
    hub.attach_sender()
    armed = hub.arm(S)
    wake.install(hub, asyncio.get_running_loop())
    try:
        await asyncio.to_thread(wake.wake_local_threadsafe, S)
        assert await asyncio.wait_for(hub.wait(armed, 5, asyncio.Event()), 1) is True
        assert hub._queued == set()
    finally:
        wake.uninstall(hub)


async def test_wake_local_threadsafe_without_a_hub_returns_quietly():
    wake.uninstall()
    wake.wake_local_threadsafe(S)


async def test_wake_local_threadsafe_on_a_closed_loop_returns_quietly():
    loop = asyncio.new_event_loop()
    loop.close()
    hub = WakeHub()
    wake.install(hub, loop)
    try:
        wake.wake_local_threadsafe(S)
    finally:
        wake.uninstall(hub)
