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

"""Tests for the LISTEN/NOTIFY relay of the live wake, on a fake asyncpg connection and a fake sleep."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable

import pytest

from codemie.service.live_wake import hub as wake_hub, listener as wake_listener, process_lock
from codemie.service.live_wake.hub import WakeHub
from codemie.service.feed_wake import CHANNEL, WAKE_ALL_KEY
from codemie.service.live_wake.listener import WakeListener

pytestmark = pytest.mark.asyncio

NOTIFY_SQL = "SELECT pg_notify($1, p) FROM unnest($2::text[]) AS p"
LOCK_SQL = "SELECT pg_try_advisory_lock($1, $2)"
KEEPALIVE_SETS = (
    "SET tcp_keepalives_idle = 10",
    "SET tcp_keepalives_interval = 5",
    "SET tcp_keepalives_count = 3",
    "SET tcp_user_timeout = 25000",
)
OTHER_PID = 99


class RecordingHub(WakeHub):
    def __init__(self, log: list) -> None:
        super().__init__()
        self.log = log
        self.woken: list[str] = []

    def wake(self, session_id: str) -> None:
        self.woken.append(session_id)
        super().wake(session_id)

    def wake_all(self) -> None:
        self.log.append("wake_all")
        super().wake_all()

    def attach_sender(self) -> None:
        self.log.append("attach")
        super().attach_sender()

    def detach_sender(self, clear_queue: bool) -> None:
        self.log.append("detach")
        super().detach_sender(clear_queue)


class FakeConn:
    def __init__(self, log: list, pid: int = 42) -> None:
        self.log = log
        self.pid = pid
        self.executed: list[tuple] = []
        self.listeners: dict[str, Callable] = {}
        self.term_listeners: list[Callable] = []
        self.hang: set[str] = set()
        self.close_hangs = False
        self.closed = False
        self.terminated = False
        self.lock_results: list = []
        self.take_times: list[float] = []
        self.fail_execute: BaseException | None = (
            None  # scripted outcomes of the lock take (a bool or an exception); True after
        )

    def get_server_pid(self) -> int:
        return self.pid

    async def add_listener(self, channel: str, callback: Callable) -> None:
        self.log.append(("listen", channel))
        self.listeners[channel] = callback

    def add_termination_listener(self, callback: Callable) -> None:
        self.term_listeners.append(callback)

    def is_closed(self) -> bool:
        return self.closed or self.terminated

    async def execute(self, sql: str, *args, timeout: float | None = None) -> str:
        self.executed.append((sql, args, timeout))
        if sql in self.hang:
            await asyncio.wait_for(asyncio.Event().wait(), timeout)
        if isinstance(self.fail_execute, BaseException):
            raise self.fail_execute
        return "SELECT 1"

    async def fetchval(self, sql: str, *args, timeout: float | None = None):
        self.executed.append((sql, args, timeout))
        self.log.append(("fetchval", sql))
        self.take_times.append(time.monotonic())
        outcome = self.lock_results.pop(0) if self.lock_results else True
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def lock_takes(self) -> list[tuple]:
        return [args for sql, args, _ in self.executed if sql == LOCK_SQL]

    async def close(self) -> None:
        if self.close_hangs:
            await asyncio.Event().wait()
        self.closed = True

    def terminate(self) -> None:
        self.terminated = True

    def lose(self) -> None:
        self.closed = True
        for callback in self.term_listeners:
            callback(self)

    def notify(self, pid: int, payload: str) -> None:
        self.listeners[CHANNEL](self, pid, CHANNEL, payload)


class FakeConnect:
    """Hands out the scripted outcomes in order (a connection or an exception); hangs once they run out."""

    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.timeouts: list[float] = []

    async def __call__(self, *, timeout: float):
        self.timeouts.append(timeout)
        if not self.outcomes:
            await asyncio.Event().wait()
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeSleep:
    """Records the delays; blocks forever after ``limit`` calls so a failing loop stops spinning."""

    def __init__(self, limit: int = 100) -> None:
        self.delays: list[float] = []
        self.limit = limit

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        if len(self.delays) >= self.limit:
            await asyncio.Event().wait()
        await asyncio.sleep(0)


async def until(cond: Callable[[], bool], timeout: float = 2.0) -> None:
    async def poll() -> None:
        while not cond():
            await asyncio.sleep(0.001)

    await asyncio.wait_for(poll(), timeout)


class FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def not_held(monkeypatch):
    monkeypatch.setattr(process_lock, "_held", False)


@pytest.fixture(autouse=True)
def no_client_socket(monkeypatch):
    """The fake connections have no socket; the socket helper has its own tests."""
    monkeypatch.setattr(wake_listener, "set_socket_keepalives", lambda conn: None)


@pytest.fixture
def log() -> list:
    return []


@pytest.fixture
def hub(log) -> RecordingHub:
    return RecordingHub(log)


@pytest.fixture
def warnings(monkeypatch) -> list[str]:
    seen: list[str] = []
    monkeypatch.setattr(wake_listener.logger, "warning", lambda msg, *a, **k: seen.append(msg))
    return seen


async def started(hub, connect, sleep=None) -> WakeListener:
    listener = WakeListener(hub, connect, sleep=sleep or FakeSleep())
    await listener.start()
    return listener


async def test_start_returns_while_connect_hangs(hub):
    connect = FakeConnect()
    listener = WakeListener(hub, connect, sleep=FakeSleep())
    await asyncio.wait_for(listener.start(), 0.1)
    await until(lambda: connect.timeouts == [wake_listener.CONNECT_TIMEOUT_S])
    await asyncio.wait_for(listener.stop(), 1)


async def test_attaches_then_listens_then_wakes_all_then_takes_the_lock(hub, log):
    conn = FakeConn(log)
    listener = await started(hub, FakeConnect(conn))
    await until(lambda: process_lock.holds_lock())
    assert log == ["attach", ("listen", CHANNEL), "wake_all", ("fetchval", LOCK_SQL)]
    await listener.stop()


async def test_sets_the_server_side_keepalives_before_listening(hub, log):
    conn = FakeConn(log)
    listener = await started(hub, FakeConnect(conn))
    await until(lambda: "attach" in log)
    sets = [sql for sql, _, _ in conn.executed if sql.startswith("SET ")]
    assert sets == ["; ".join(KEEPALIVE_SETS)]
    assert conn.executed[0][0] == sets[0]
    await listener.stop()


async def test_a_failing_keepalive_set_does_not_stop_the_listener(hub, log):
    conn = FakeConn(log)
    conn.fail_execute = RuntimeError("unsupported")
    connect = FakeConnect(conn)
    listener = await started(hub, connect)
    await until(lambda: process_lock.holds_lock())
    assert len(connect.timeouts) == 1
    await listener.stop()


async def test_takes_the_two_key_lock_of_this_process(hub, log):
    conn = FakeConn(log)
    listener = await started(hub, FakeConnect(conn))
    await until(lambda: process_lock.holds_lock())
    assert conn.lock_takes() == [(process_lock.NAMESPACE, process_lock.PROCESS_KEY)]
    await listener.stop()


async def test_idle_listener_with_lock_runs_no_statement(hub, log, monkeypatch):
    monkeypatch.setattr(wake_listener, "LOCK_RETAKE_S", 0.01)
    conn = FakeConn(log)
    listener = await started(hub, FakeConnect(conn))
    await until(lambda: process_lock.holds_lock())
    await asyncio.sleep(0.1)  # many LOCK_RETAKE_S: a held lock needs no retake and an idle listener sends nothing
    assert [sql for sql, _, _ in conn.executed] == ["; ".join(KEEPALIVE_SETS), LOCK_SQL]
    assert not conn.is_closed()
    await listener.stop()


async def test_idle_listener_without_lock_retakes_every_lock_retake_s(hub, log, monkeypatch):
    monkeypatch.setattr(wake_listener, "LOCK_RETAKE_S", 0.02)
    conn = FakeConn(log)
    conn.lock_results = [False, False]
    listener = await started(hub, FakeConnect(conn))
    await until(lambda: process_lock.holds_lock())
    assert len(conn.lock_takes()) == 3
    gaps = [later - earlier for earlier, later in zip(conn.take_times, conn.take_times[1:])]
    assert all(gap >= 0.015 for gap in gaps), gaps
    assert {sql for sql, _, _ in conn.executed} == {"; ".join(KEEPALIVE_SETS), LOCK_SQL}  # no other statement
    await asyncio.sleep(0.05)
    assert len(conn.lock_takes()) == 3  # held: no more takes
    await listener.stop()


async def test_a_busy_pod_retakes_a_refused_lock_every_lock_retake_s(hub, log, monkeypatch):
    """AR-2: batches keep every round busy, yet the lock is retaken once LOCK_RETAKE_S has passed."""
    monkeypatch.setattr(wake_listener, "LOCK_RETAKE_S", 0.02)
    conn = FakeConn(log)
    conn.lock_results = [False, False]
    listener = await started(hub, FakeConnect(conn))
    committing = True

    async def commits() -> None:
        while committing:
            hub.committed(["session:s-1"])
            await asyncio.sleep(0.001)

    feeder = asyncio.create_task(commits())
    try:
        await until(lambda: process_lock.holds_lock())
        assert len(conn.lock_takes()) == 3
        assert any(sql == NOTIFY_SQL for sql, _, _ in conn.executed)  # the rounds were batches
    finally:
        committing = False
        await feeder
        await listener.stop()


async def test_a_failing_lock_take_never_ends_serve(hub, log, monkeypatch):
    monkeypatch.setattr(wake_listener, "LOCK_RETAKE_S", 0.01)
    conn = FakeConn(log)
    conn.lock_results = [RuntimeError("boom"), asyncio.TimeoutError(), True]
    connect = FakeConnect(conn)
    listener = await started(hub, connect)
    await until(lambda: process_lock.holds_lock())
    assert len(connect.timeouts) == 1
    assert log.count("attach") == 1
    assert not conn.is_closed()
    await listener.stop()


async def test_losing_the_connection_drops_the_lock_and_retakes_it(hub, log):
    first, second = FakeConn(log), FakeConn(log)
    second.lock_results = [False]
    listener = await started(hub, FakeConnect(first, second))
    await until(lambda: process_lock.holds_lock())
    first.lose()
    await until(lambda: log.count("attach") == 2 and second.lock_takes() != [])
    assert not process_lock.holds_lock()
    await listener.stop()


async def test_stop_drops_the_lock(hub, log):
    listener = await started(hub, FakeConnect(FakeConn(log)))
    await until(lambda: process_lock.holds_lock())
    await listener.stop()
    assert not process_lock.holds_lock()


async def test_reconnect_callbacks_run_after_each_connect(hub, log):
    first, second = FakeConn(log), FakeConn(log)
    calls: list[int] = []

    async def sweep() -> None:
        calls.append(log.count("attach"))

    listener = WakeListener(hub, FakeConnect(first, second), sleep=FakeSleep(), on_reconnect=[sweep])
    await listener.start()
    await until(lambda: calls == [1])
    first.lose()
    await until(lambda: calls == [1, 2])
    await listener.stop()


async def test_a_raising_reconnect_callback_does_not_end_serve(hub, log):
    conn = FakeConn(log)
    connect = FakeConnect(conn)
    ran: list[str] = []

    async def broken() -> None:
        raise RuntimeError("sweep failed")

    async def fine() -> None:
        ran.append("fine")

    listener = WakeListener(hub, connect, sleep=FakeSleep(), on_reconnect=[broken, fine])
    await listener.start()
    await until(lambda: ran == ["fine"])
    await asyncio.sleep(0.01)
    assert len(connect.timeouts) == 1
    assert not conn.is_closed()
    await listener.stop()


async def test_callbacks_registered_later_run_on_the_next_connect(hub, log):
    first, second = FakeConn(log), FakeConn(log)
    callbacks: list = []
    calls: list[str] = []
    listener = WakeListener(hub, FakeConnect(first, second), sleep=FakeSleep(), on_reconnect=callbacks)
    await listener.start()
    await until(lambda: "wake_all" in log)

    async def sweep() -> None:
        calls.append("sweep")

    callbacks.append(sweep)
    first.lose()
    await until(lambda: calls == ["sweep"])
    await listener.stop()


async def test_on_down_runs_once_per_loss_not_on_stop_or_failed_reconnect(hub, log):
    first, second = FakeConn(log), FakeConn(log)
    downs: list[int] = []

    async def abort_turns() -> None:
        downs.append(log.count("attach"))

    connect = FakeConnect(OSError(), first, OSError(), OSError(), second)
    listener = WakeListener(hub, connect, sleep=FakeSleep(), on_down=[abort_turns])
    await listener.start()
    await until(lambda: "attach" in log)
    await asyncio.sleep(0.01)
    assert downs == []  # a failure before the first connect is no loss
    first.lose()
    await until(lambda: log.count("attach") == 2)
    await asyncio.sleep(0.01)
    assert downs == [1]  # the two failed reconnects ran nothing more
    assert len(connect.timeouts) == 5
    await listener.stop()
    await asyncio.sleep(0.01)
    assert downs == [1]


async def test_a_raising_on_down_callback_does_not_stop_the_reconnect(hub, log, warnings):
    first, second = FakeConn(log), FakeConn(log)

    async def broken() -> None:
        raise RuntimeError("abort failed")

    listener = WakeListener(hub, FakeConnect(first, second), sleep=FakeSleep(), on_down=[broken])
    await listener.start()
    await until(lambda: "attach" in log)
    first.lose()
    await until(lambda: log.count("attach") == 2)
    await until(lambda: any("RuntimeError" in w for w in warnings))
    await listener.stop()


async def test_down_since_is_the_creation_time_until_the_first_connect(hub):
    clock = FakeClock(5.0)
    listener = WakeListener(hub, FakeConnect(), sleep=FakeSleep(), clock=clock)
    clock.now = 50.0
    assert listener.down_since() == 5.0
    await listener.start()
    await asyncio.sleep(0.01)
    assert listener.down_since() == 5.0
    await listener.stop()


async def test_ever_connected_turns_true_at_the_first_connect_and_stays(hub, log):
    listener = WakeListener(hub, FakeConnect(FakeConn(log)), sleep=FakeSleep(), clock=FakeClock(1.0))
    assert listener.ever_connected() is False
    await listener.start()
    await until(lambda: listener.down_since() is None)
    assert listener.ever_connected() is True
    await listener.stop()
    assert listener.ever_connected() is True


async def test_down_since_is_none_while_connected_and_the_loss_time_after(hub, log):
    clock = FakeClock(1.0)
    first, second = FakeConn(log), FakeConn(log)
    listener = WakeListener(hub, FakeConnect(first, second, OSError()), sleep=FakeSleep(limit=3), clock=clock)
    await listener.start()
    await until(lambda: listener.down_since() is None)
    clock.now = 30.0
    first.lose()
    await until(lambda: log.count("attach") == 2)
    assert listener.down_since() is None
    clock.now = 70.0
    second.lose()
    await until(lambda: listener.down_since() is not None)
    assert listener.down_since() == 70.0
    await listener.stop()


async def test_failed_reconnects_keep_the_first_loss_time(hub, log):
    clock = FakeClock(1.0)
    first = FakeConn(log)
    sleep = FakeSleep(limit=3)
    listener = WakeListener(hub, FakeConnect(first, OSError(), OSError(), OSError()), sleep=sleep, clock=clock)
    await listener.start()
    await until(lambda: listener.down_since() is None)
    clock.now = 10.0
    first.lose()
    await until(lambda: len(sleep.delays) >= 1)
    clock.now = 40.0
    await until(lambda: len(sleep.delays) == 3)
    assert listener.down_since() == 10.0
    await listener.stop()


async def test_notification_wakes_its_key_and_drops_bad_payloads(hub, log):
    conn = FakeConn(log)
    listener = await started(hub, FakeConnect(conn))
    await until(lambda: "attach" in log)
    conn.notify(OTHER_PID, json.dumps({"key": "conversation:c", "extra": 1}))
    for bad in (
        "not json",
        "{}",
        '{"key": 5}',
        '{"key": ""}',
        '{"session_id": 5}',
        '{"session_id": ""}',
        "[1]",
        "null",
    ):
        conn.notify(OTHER_PID, bad)
    assert hub.woken == ["conversation:c"]
    await listener.stop()


async def test_old_session_id_payload_is_dropped(hub, log):
    conn = FakeConn(log)
    listener = await started(hub, FakeConnect(conn))
    await until(lambda: "attach" in log)
    conn.notify(OTHER_PID, json.dumps({"session_id": "s"}))
    assert hub.woken == []
    await listener.stop()


async def test_key_payload_wakes_its_key(hub, log):
    conn = FakeConn(log)
    listener = await started(hub, FakeConnect(conn))
    await until(lambda: "attach" in log)
    conn.notify(OTHER_PID, json.dumps({"key": "session:s"}))
    assert hub.woken == ["session:s"]
    await listener.stop()


async def test_own_notification_is_dropped(hub, log):
    conn = FakeConn(log, pid=7)
    listener = await started(hub, FakeConnect(conn))
    await until(lambda: "attach" in log)
    conn.notify(7, json.dumps({"key": "session:s"}))
    assert hub.woken == []
    await listener.stop()


async def test_queued_keys_go_out_in_one_notify_with_the_key_only(hub, log):
    conn = FakeConn(log)
    listener = await started(hub, FakeConnect(conn))
    await until(lambda: "attach" in log)
    hub.committed(["session:a", "conversation:b"])
    await until(lambda: any(sql == NOTIFY_SQL for sql, _, _ in conn.executed))
    sends = [(args, timeout) for sql, args, timeout in conn.executed if sql == NOTIFY_SQL]
    assert len(sends) == 1
    (channel, payloads), timeout = sends[0]
    assert channel == CHANNEL
    assert timeout == wake_listener.STATEMENT_TIMEOUT_S
    assert sorted(json.loads(p)["key"] for p in payloads) == ["conversation:b", "session:a"]
    assert all(set(json.loads(p)) == {"key"} for p in payloads)
    await listener.stop()


async def test_an_overflowed_queue_sends_one_wake_all_payload_and_wakes_locally(hub, log, monkeypatch):
    monkeypatch.setattr(wake_hub, "MAX_QUEUED", 2)
    conn = FakeConn(log)
    listener = await started(hub, FakeConnect(conn))
    await until(lambda: "attach" in log)
    wake_alls = log.count("wake_all")
    hub.committed(["session:a", "session:b", "session:c"])
    await until(lambda: any(sql == NOTIFY_SQL for sql, _, _ in conn.executed))
    sends = [args for sql, args, _ in conn.executed if sql == NOTIFY_SQL]
    assert len(sends) == 1
    assert [json.loads(p) for p in sends[0][1]] == [{"key": WAKE_ALL_KEY}]
    assert log.count("wake_all") == wake_alls + 1
    await listener.stop()


async def test_receiving_the_wake_all_key_wakes_every_waiter(hub, log):
    conn = FakeConn(log)
    listener = await started(hub, FakeConnect(conn))
    await until(lambda: "attach" in log)
    wake_alls = log.count("wake_all")
    conn.notify(OTHER_PID, json.dumps({"key": WAKE_ALL_KEY}))
    assert log.count("wake_all") == wake_alls + 1
    assert hub.woken == []
    await listener.stop()


async def test_hung_notify_times_out_and_reconnects(hub, log, monkeypatch):
    monkeypatch.setattr(wake_listener, "STATEMENT_TIMEOUT_S", 0.01)
    first, second = FakeConn(log), FakeConn(log)
    first.hang.add(NOTIFY_SQL)
    listener = await started(hub, FakeConnect(first, second))
    await until(lambda: "attach" in log)
    hub.committed(["a"])
    await until(lambda: log.count("attach") == 2)
    assert log.count("wake_all") == 2
    assert "detach" in log
    assert first.is_closed()
    await listener.stop()


async def test_a_failed_notify_puts_its_batch_back_for_the_reconnect(hub, log, monkeypatch):
    """CR-005: the batch was taken from the queue before its send failed: the reconnect sends it."""
    monkeypatch.setattr(wake_listener, "STATEMENT_TIMEOUT_S", 0.01)
    first, second = FakeConn(log), FakeConn(log)
    first.hang.add(NOTIFY_SQL)
    listener = await started(hub, FakeConnect(first, second))
    await until(lambda: "attach" in log)
    hub.committed(["session:lost-in-send"])
    await until(lambda: any(sql == NOTIFY_SQL for sql, _, _ in second.executed))
    (_, payloads) = next(args for sql, args, _ in second.executed if sql == NOTIFY_SQL)
    assert [json.loads(p)["key"] for p in payloads] == ["session:lost-in-send"]
    await listener.stop()


async def test_a_batch_completed_in_the_round_the_connection_closes_is_sent_after_the_reconnect(hub, log):
    """Thread 4: the batch finished in the same round the close was seen: it was taken from the queue already."""
    first, second = FakeConn(log), FakeConn(log)
    listener = await started(hub, FakeConnect(first, second))
    await until(lambda: "attach" in log)
    hub.committed(["session:done-with-the-close"])
    first.lose()  # no await between: batch and close complete in one round
    await until(lambda: any(sql == NOTIFY_SQL for sql, _, _ in second.executed))
    (_, payloads) = next(args for sql, args, _ in second.executed if sql == NOTIFY_SQL)
    assert [json.loads(p)["key"] for p in payloads] == ["session:done-with-the-close"]
    await listener.stop()


async def test_each_connect_applies_the_client_socket_keepalives_to_its_connection(hub, log, monkeypatch):
    """CR-004: the client socket keepalives are an idle listener's only dead-connection detector: every connect of
    ``_serve`` applies them to the connection it opened, before it listens."""
    applied: list = []
    monkeypatch.setattr(wake_listener, "set_socket_keepalives", lambda conn: applied.append((conn, len(log))))
    first, second = FakeConn(log), FakeConn(log)
    listener = await started(hub, FakeConnect(first, second))
    await until(lambda: "attach" in log)
    first.lose()
    await until(lambda: log.count("attach") == 2)
    assert [conn for conn, _ in applied] == [first, second]
    attaches = [index for index, entry in enumerate(log) if entry == "attach"]
    assert [before for _, before in applied][0] <= attaches[0]  # applied before the listener attaches and listens
    await listener.stop()


async def test_connection_loss_reconnects_and_wakes_all(hub, log):
    first, second = FakeConn(log), FakeConn(log)
    listener = await started(hub, FakeConnect(first, second))
    await until(lambda: "attach" in log)
    first.lose()
    await until(lambda: log.count("attach") == 2)
    assert log.count("wake_all") == 2
    await listener.stop()


async def test_queue_keeps_enqueuing_while_down_after_a_failure(hub, log):
    first = FakeConn(log)
    listener = await started(hub, FakeConnect(first))
    await until(lambda: "attach" in log)
    first.lose()
    await until(lambda: "detach" in log)
    hub.committed(["a"])
    assert hub._queued == {"a"}
    await listener.stop()
    assert hub._queued == set()


async def test_commits_while_detached_are_sent_on_reconnect(hub, log):
    first, second = FakeConn(log), FakeConn(log)
    released = asyncio.Event()

    async def held_sleep(_delay: float) -> None:
        await released.wait()

    listener = WakeListener(hub, FakeConnect(first, second), sleep=held_sleep)
    await listener.start()
    await until(lambda: "attach" in log)
    first.lose()
    await until(lambda: "detach" in log)
    hub.committed(["session:while-down"])
    released.set()
    await until(lambda: any(sql == NOTIFY_SQL for sql, _, _ in second.executed))
    (_, payloads) = next(args for sql, args, _ in second.executed if sql == NOTIFY_SQL)
    assert [json.loads(p)["key"] for p in payloads] == ["session:while-down"]
    await listener.stop()


async def test_backoff_grows_to_the_cap(hub):
    sleep = FakeSleep(limit=12)
    listener = await started(hub, FakeConnect(*[OSError("down")] * 12), sleep)
    await until(lambda: len(sleep.delays) == 12)
    expected = [min(wake_listener.BACKOFF_MIN_S * 2**i, wake_listener.BACKOFF_MAX_S) for i in range(12)]
    assert sleep.delays == expected
    assert sleep.delays[-1] == wake_listener.BACKOFF_MAX_S
    await listener.stop()


async def test_backoff_resets_after_a_successful_connect(hub, log):
    conn = FakeConn(log)
    sleep = FakeSleep(limit=4)
    listener = await started(hub, FakeConnect(OSError(), OSError(), conn, OSError()), sleep)
    await until(lambda: "attach" in log)
    conn.lose()
    await until(lambda: len(sleep.delays) == 4)
    low = wake_listener.BACKOFF_MIN_S
    assert sleep.delays == [low, 2 * low, low, 2 * low]
    await listener.stop()


async def test_failure_is_logged_once_per_outage_with_the_type_only(hub, log, warnings):
    conn = FakeConn(log)
    sleep = FakeSleep(limit=5)
    secret = "postgresql://u:" + "pw" + "@host/db"
    listener = await started(hub, FakeConnect(OSError(secret), OSError(secret), OSError(secret), conn), sleep)
    await until(lambda: "attach" in log)
    assert len(warnings) == 1
    assert "OSError" in warnings[0]
    assert secret not in warnings[0]
    conn.lose()
    await until(lambda: len(warnings) == 2)
    await listener.stop()


async def test_stop_closes_the_connection_and_detaches(hub, log):
    conn = FakeConn(log)
    listener = await started(hub, FakeConnect(conn))
    await until(lambda: "attach" in log)
    await asyncio.wait_for(listener.stop(), 1)
    assert conn.closed and not conn.terminated
    hub.committed(["a"])
    assert hub._queued == set()


async def test_stop_terminates_when_close_hangs_and_is_idempotent(hub, log, monkeypatch):
    monkeypatch.setattr(wake_listener, "CLOSE_TIMEOUT_S", 0.01)
    conn = FakeConn(log)
    conn.close_hangs = True
    listener = await started(hub, FakeConnect(conn))
    await until(lambda: "attach" in log)
    await asyncio.wait_for(listener.stop(), 1)
    assert conn.terminated
    await asyncio.wait_for(listener.stop(), 1)


async def test_stop_before_start_is_a_no_op(hub):
    await asyncio.wait_for(WakeListener(hub, FakeConnect(), sleep=FakeSleep()).stop(), 1)
