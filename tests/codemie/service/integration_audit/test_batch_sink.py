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

"""The group-commit audit sink: one INSERT per batch on a held connection, every answer after its batch's COMMIT."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

import pytest

from codemie.service.integration_audit import batch_sink as batch_module
from codemie.service.integration_audit.batch_sink import BatchingAuditSink
from codemie.service.integration_audit.sink import COMMIT_FLOOR_SECONDS, AuditWriteError, PostgresAuditSink
from codemie.service.integration_gateway.lanes import LaneName
from codemie.service.integration_gateway.seams import AuditRecord

BOUND = 5.0  # every await in these tests is bounded, so a RED cannot hang the run


def _record(n: int = 1, decision: str = "allow") -> AuditRecord:
    return AuditRecord(
        f"a-{n}", "2026-11-26T10:00:00Z", "authz", None, "GET", "https://h/p", "r", f"q-{n}", "t-1", decision
    )


class Boom(BaseException):  # noqa: N818 - a crash that is not an Exception, so it ends the writer
    pass


class FakeDb:
    """A fake audit engine and repository sharing one call log.

    Connections past `pool` hang in `start` (the pool is busy). `insert_errors` / `commit_errors` are used up one per
    call; `insert_delay` makes an INSERT hang; `commit_gate`, when set, holds each COMMIT until it is set.
    """

    def __init__(self, pool: int = 10) -> None:
        self.calls: list[str] = []
        self.inserts: list[tuple[list[AuditRecord], LaneName, int]] = []
        self.insert_errors: list[BaseException] = []
        self.commit_errors: list[BaseException] = []
        self.insert_delay = 0.0
        self.commit_gate: asyncio.Event | None = None
        self.pool = pool
        self.connects = 0

    # engine
    def connect(self) -> FakeConnection:
        self.connects += 1
        self.calls.append("connect")
        return FakeConnection(self, self.connects)

    # repository
    async def insert(self, conn, records, statement_timeout_ms: int, lane: LaneName = LaneName.INTEGRATION) -> None:
        self.calls.append("insert")
        self.inserts.append((list(records), lane, statement_timeout_ms))
        if self.insert_delay:
            await asyncio.sleep(self.insert_delay)
        if self.insert_errors:
            raise self.insert_errors.pop(0)


class FakeTransaction:
    def __init__(self, db: FakeDb) -> None:
        self._db = db

    async def commit(self) -> None:
        self._db.calls.append("commit")
        if self._db.commit_gate is not None:
            await self._db.commit_gate.wait()
        if self._db.commit_errors:
            raise self._db.commit_errors.pop(0)
        self._db.calls.append("committed")

    async def rollback(self) -> None:
        self._db.calls.append("rollback")


class FakeConnection:
    def __init__(self, db: FakeDb, number: int) -> None:
        self._db = db
        self._number = number

    async def start(self) -> FakeConnection:
        self._db.calls.append("start")
        if self._number > self._db.pool:
            await asyncio.Event().wait()
        return self

    async def begin(self) -> FakeTransaction:
        self._db.calls.append("begin")
        return FakeTransaction(self._db)

    async def invalidate(self) -> None:
        self._db.calls.append("invalidate")

    async def close(self) -> None:
        self._db.calls.append("close")


def _sink(db: FakeDb) -> BatchingAuditSink:
    return BatchingAuditSink(PostgresAuditSink(engine=db, repository=db))


def _call(sink: BatchingAuditSink, n: int = 1, *, seconds: float = 2.0, decision: str = "allow", strict: bool = True):
    return asyncio.create_task(sink.record([_record(n, decision)], strict=strict, deadline=time.monotonic() + seconds))


async def _until(condition) -> None:
    async with asyncio.timeout(BOUND):
        while not condition():
            await asyncio.sleep(0.005)


async def _finish(*tasks) -> list:
    async with asyncio.timeout(BOUND):
        return await asyncio.gather(*tasks, return_exceptions=True)


def test_the_bounds_are_the_design_numbers():
    assert batch_module.QUEUE_MAX_ROWS == 1000
    assert batch_module.BATCH_MAX_ROWS == 100
    assert batch_module.FLUSH_INTERVAL_SECONDS == 0.05


@pytest.mark.asyncio
async def test_several_calls_go_in_one_fast_lane_insert_and_are_answered_only_after_commit():
    db = FakeDb()
    db.commit_gate = asyncio.Event()
    sink = _sink(db)
    tasks = [_call(sink, n) for n in range(3)]

    await _until(lambda: "commit" in db.calls)
    await asyncio.sleep(0.02)
    assert not any(task.done() for task in tasks)
    db.commit_gate.set()

    assert await _finish(*tasks) == [None, None, None]
    assert len(db.inserts) == 1
    records, lane, _ = db.inserts[0]
    assert records == [_record(n) for n in range(3)]
    assert lane is LaneName.FAST
    assert db.calls == ["connect", "start", "begin", "insert", "commit", "committed"]
    await sink.aclose()


@pytest.mark.asyncio
async def test_a_full_batch_flushes_at_once_and_the_rest_waits_for_the_next(monkeypatch):
    monkeypatch.setattr(batch_module, "FLUSH_INTERVAL_SECONDS", 0.5)
    db = FakeDb()
    sink = _sink(db)
    tasks = [_call(sink, n) for n in range(101)]

    await _until(lambda: len(db.inserts) == 1)
    assert len(db.inserts[0][0]) == 100
    await _finish(*tasks)
    assert [len(insert[0]) for insert in db.inserts] == [100, 1]
    await sink.aclose()


@pytest.mark.asyncio
async def test_the_statement_timeout_comes_from_the_earliest_deadline():
    db = FakeDb()
    sink = _sink(db)

    await _finish(_call(sink, 1, seconds=1.0), _call(sink, 2, seconds=3.0))

    (_, _, timeout_ms), *_ = db.inserts
    assert 800 < timeout_ms <= round((1.0 - COMMIT_FLOOR_SECONDS) * 1000)
    await sink.aclose()


@pytest.mark.asyncio
async def test_a_failed_flush_fails_every_caller_by_type_name_and_the_next_call_reconnects():
    db = FakeDb()
    db.insert_errors = [RuntimeError("secret detail")]
    sink = _sink(db)

    results = await _finish(_call(sink, 1), _call(sink, 2))

    assert [type(r) for r in results] == [AuditWriteError, AuditWriteError]
    assert [str(r) for r in results] == ["RuntimeError", "RuntimeError"]
    assert "commit" not in db.calls
    assert db.calls[-2:] == ["rollback", "close"]
    assert await _finish(_call(sink, 3)) == [None]
    assert db.connects == 2
    await sink.aclose()


@pytest.mark.asyncio
async def test_a_stale_kept_connection_is_replaced_and_the_batch_retried_once():
    db = FakeDb()
    sink = _sink(db)
    assert await _finish(_call(sink, 1)) == [None]
    db.insert_errors = [RuntimeError("server closed the connection")]

    assert await _finish(_call(sink, 2)) == [None]

    assert db.connects == 2
    assert len(db.inserts) == 3
    assert db.calls.count("commit") == 2
    await sink.aclose()


@pytest.mark.asyncio
async def test_a_failure_on_a_fresh_connection_is_not_retried():
    db = FakeDb()
    db.insert_errors = [RuntimeError("x")]
    sink = _sink(db)

    results = await _finish(_call(sink, 1))

    assert [str(r) for r in results] == ["RuntimeError"]
    assert db.connects == 1
    await sink.aclose()


@pytest.mark.asyncio
async def test_a_retry_that_fails_too_fails_the_batch_after_one_retry():
    db = FakeDb()
    sink = _sink(db)
    assert await _finish(_call(sink, 1)) == [None]
    db.insert_errors = [RuntimeError("a"), RuntimeError("b")]

    results = await _finish(_call(sink, 2))

    assert [str(r) for r in results] == ["RuntimeError"]
    assert db.connects == 2
    await sink.aclose()


@pytest.mark.asyncio
async def test_a_failed_commit_fails_the_batch_and_the_next_call_reconnects():
    db = FakeDb()
    db.commit_errors = [ConnectionError("lost")]
    sink = _sink(db)

    (result,) = await _finish(_call(sink, 1))

    assert isinstance(result, AuditWriteError) and str(result) == "ConnectionError"
    assert db.calls[-1] == "close"
    assert await _finish(_call(sink, 2)) == [None]
    assert db.connects == 2
    await sink.aclose()


@pytest.mark.asyncio
async def test_a_non_strict_failure_logs_the_type_name_only():
    db = FakeDb()
    db.insert_errors = [RuntimeError("secret detail")]
    sink = _sink(db)

    with patch.object(batch_module, "logger") as logger:
        assert await _finish(_call(sink, 1, strict=False)) == [None]

    logged = repr(logger.warning.call_args)
    assert "RuntimeError" in logged and "secret detail" not in logged
    await sink.aclose()


@pytest.mark.asyncio
async def test_a_hung_flush_ends_at_its_deadline_without_a_commit():
    db = FakeDb()
    db.insert_delay = 10.0
    sink = _sink(db)
    started = time.monotonic()

    (result,) = await _finish(_call(sink, 1, seconds=0.3))

    assert isinstance(result, AuditWriteError)
    assert time.monotonic() - started < 0.6
    assert "commit" not in db.calls
    assert db.calls[-2:] == ["rollback", "close"]
    db.insert_delay = 0.0
    assert await _finish(_call(sink, 2)) == [None]
    await sink.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["allow", "deny"])
async def test_a_full_queue_refuses_at_once_whatever_the_row(monkeypatch, decision):
    monkeypatch.setattr(batch_module, "QUEUE_MAX_ROWS", 2)
    db = FakeDb()
    db.commit_gate = asyncio.Event()
    sink = _sink(db)
    first = _call(sink, 1)
    await _until(lambda: "commit" in db.calls)
    queued = [_call(sink, 2), _call(sink, 3)]
    await asyncio.sleep(0)

    started = time.monotonic()
    with pytest.raises(AuditWriteError) as raised:
        await sink.record([_record(4, decision)], strict=True, deadline=time.monotonic() + 2.0)

    assert str(raised.value) == "QueueFull"
    assert time.monotonic() - started < 0.05
    db.commit_gate.set()
    assert await _finish(first, *queued) == [None, None, None]
    assert [r.request_id for insert in db.inserts for r in insert[0]] == ["q-1", "q-2", "q-3"]
    await sink.aclose()


@pytest.mark.asyncio
async def test_a_row_that_expires_in_the_queue_is_removed_and_never_inserted():
    db = FakeDb()
    db.commit_gate = asyncio.Event()
    sink = _sink(db)
    first = _call(sink, 1)
    await _until(lambda: "commit" in db.calls)
    short = _call(sink, 2, seconds=0.2)
    long = _call(sink, 3)

    (result,) = await _finish(short)
    assert isinstance(result, AuditWriteError) and str(result) == "TimeoutError"
    db.commit_gate.set()

    assert await _finish(first, long) == [None, None]
    assert [r.request_id for insert in db.inserts for r in insert[0]] == ["q-1", "q-3"]
    await sink.aclose()


@pytest.mark.asyncio
async def test_a_row_below_the_commit_floor_when_its_batch_is_taken_is_not_inserted():
    db = FakeDb()
    sink = _sink(db)

    (result,) = await _finish(_call(sink, 1, seconds=batch_module.FLUSH_INTERVAL_SECONDS + 0.02))

    assert isinstance(result, AuditWriteError) and str(result) == "TimeoutError"
    assert db.inserts == []
    assert "connect" not in db.calls
    await sink.aclose()


@pytest.mark.asyncio
async def test_a_cancelled_caller_takes_its_queued_row_out():
    db = FakeDb()
    db.commit_gate = asyncio.Event()
    sink = _sink(db)
    first = _call(sink, 1)
    await _until(lambda: "commit" in db.calls)
    gone = _call(sink, 2)
    await asyncio.sleep(0)
    gone.cancel()
    keep = _call(sink, 3)
    db.commit_gate.set()

    assert await _finish(first, keep) == [None, None]
    assert gone.cancelled()
    assert [r.request_id for insert in db.inserts for r in insert[0]] == ["q-1", "q-3"]
    await sink.aclose()


@pytest.mark.asyncio
async def test_a_caller_whose_batch_is_committing_awaits_the_commit_past_its_deadline():
    db = FakeDb()
    db.commit_gate = asyncio.Event()
    sink = _sink(db)
    task = _call(sink, 1, seconds=0.2)
    await _until(lambda: "commit" in db.calls)
    await asyncio.sleep(0.3)
    assert not task.done()

    db.commit_gate.set()
    assert await _finish(task) == [None]
    await sink.aclose()


@pytest.mark.asyncio
async def test_a_writer_crash_fails_what_is_pending_and_the_next_call_starts_a_new_writer():
    db = FakeDb()
    db.insert_errors = [Boom()]
    sink = _sink(db)

    with patch.object(batch_module, "logger"):
        (result,) = await _finish(_call(sink, 1))
        assert isinstance(result, AuditWriteError) and str(result) == "Boom"
        assert await _finish(_call(sink, 2)) == [None]

    assert db.connects == 2
    await sink.aclose()


@pytest.mark.asyncio
async def test_aclose_flushes_what_is_queued_then_closes_the_connection_and_refuses_new_rows(monkeypatch):
    monkeypatch.setattr(batch_module, "FLUSH_INTERVAL_SECONDS", 10.0)
    db = FakeDb()
    sink = _sink(db)
    task = _call(sink, 1)
    await asyncio.sleep(0.02)
    assert db.inserts == []

    async with asyncio.timeout(BOUND):
        await sink.aclose()

    assert await _finish(task) == [None]
    assert db.calls[-2:] == ["committed", "close"]
    with pytest.raises(AuditWriteError):
        await sink.record([_record(2)], strict=True, deadline=time.monotonic() + 2.0)


@pytest.mark.asyncio
async def test_aclose_with_nothing_written_does_nothing():
    db = FakeDb()
    sink = _sink(db)
    async with asyncio.timeout(BOUND):
        await sink.aclose()
    assert db.calls == []


@pytest.mark.asyncio
async def test_a_cancelled_aclose_fails_what_is_queued_and_a_sent_commit_still_answers():
    db = FakeDb()
    db.commit_gate = asyncio.Event()
    sink = _sink(db)
    first = _call(sink, 1)
    await _until(lambda: "commit" in db.calls)
    queued = _call(sink, 2)
    await asyncio.sleep(0)
    closing = asyncio.create_task(sink.aclose())
    await asyncio.sleep(0.02)

    closing.cancel()
    (queued_result,) = await _finish(queued)
    assert isinstance(queued_result, AuditWriteError)
    assert not first.done()

    db.commit_gate.set()
    assert await _finish(first) == [None]
    await _until(lambda: db.calls[-1] == "close")
    assert [r.request_id for insert in db.inserts for r in insert[0]] == ["q-1"]


@pytest.mark.asyncio
async def test_the_held_connection_commits_while_the_rest_of_the_pool_is_busy():
    db = FakeDb(pool=1)
    sink = _sink(db)

    assert await _finish(_call(sink, 1)) == [None]
    other = db.connect()  # the rest of the pool: every other connection waits in start
    waiting = asyncio.create_task(other.start())
    assert await _finish(_call(sink, 2)) == [None]

    assert db.calls.count("committed") == 2
    assert db.connects == 2  # the writer's own one plus the waiting one above: the writer took no new connection
    waiting.cancel()
    await sink.aclose()
