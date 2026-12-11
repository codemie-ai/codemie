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

"""The Postgres audit sink: deadline up to COMMIT, a sent COMMIT awaited and shielded, failures by type name."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

import pytest

from codemie.service.integration_audit import sink as sink_module
from codemie.service.integration_audit.sink import COMMIT_FLOOR_SECONDS, AuditWriteError, PostgresAuditSink
from codemie.service.integration_gateway.seams import AuditRecord


def _record() -> AuditRecord:
    return AuditRecord("a-1", "2026-11-19T10:00:00Z", "authz", None, "GET", "https://h/p", "r", "q-1", "t-1", "allow")


class FakeTransaction:
    def __init__(
        self,
        calls: list[str],
        commit_error: Exception | None = None,
        commit_delay: float = 0.0,
        rollback_delay: float = 0.0,
    ):
        self._calls = calls
        self._commit_error = commit_error
        self._commit_delay = commit_delay
        self._rollback_delay = rollback_delay

    async def commit(self) -> None:
        self._calls.append("commit")
        if self._commit_delay:
            await asyncio.sleep(self._commit_delay)
        if self._commit_error is not None:
            raise self._commit_error
        self._calls.append("committed")

    async def rollback(self) -> None:
        self._calls.append("rollback")
        if self._rollback_delay:
            await asyncio.sleep(self._rollback_delay)
        self._calls.append("rolled back")


class FakeConnection:
    def __init__(
        self,
        calls: list[str],
        transaction: FakeTransaction,
        start_delay: float = 0.0,
        close_error: Exception | None = None,
        close_delay: float = 0.0,
    ):
        self._calls = calls
        self._transaction = transaction
        self._start_delay = start_delay
        self._close_error = close_error
        self._close_delay = close_delay

    async def start(self) -> FakeConnection:
        self._calls.append("start")
        if self._start_delay:
            await asyncio.sleep(self._start_delay)
        return self

    async def begin(self) -> FakeTransaction:
        self._calls.append("begin")
        return self._transaction

    async def invalidate(self) -> None:
        self._calls.append("invalidate")

    async def close(self) -> None:
        self._calls.append("close")
        if self._close_delay:
            await asyncio.sleep(self._close_delay)
        if self._close_error is not None:
            raise self._close_error


class FakeEngine:
    def __init__(
        self,
        commit_error: Exception | None = None,
        commit_delay: float = 0.0,
        start_delay: float = 0.0,
        rollback_delay: float = 0.0,
        close_error: Exception | None = None,
        close_delay: float = 0.0,
    ):
        self.calls: list[str] = []
        self._transaction = FakeTransaction(self.calls, commit_error, commit_delay, rollback_delay)
        self._start_delay = start_delay
        self._close_error = close_error
        self._close_delay = close_delay

    def connect(self) -> FakeConnection:
        self.calls.append("connect")
        return FakeConnection(self.calls, self._transaction, self._start_delay, self._close_error, self._close_delay)


class FakeRepository:
    def __init__(self, calls: list[str], delay: float = 0.0, error: Exception | None = None):
        self._calls = calls
        self._delay = delay
        self._error = error
        self.timeouts: list[int] = []
        self.records: list = []

    async def insert(self, conn, records, statement_timeout_ms: int) -> None:
        self._calls.append("insert")
        self.timeouts.append(statement_timeout_ms)
        self.records.append(list(records))
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._error is not None:
            raise self._error


@pytest.mark.asyncio
async def test_strict_write_below_floor_opens_no_connection_and_raises():
    fake = FakeEngine()

    with pytest.raises(AuditWriteError):
        await PostgresAuditSink(engine=fake).record([_record()], strict=True, deadline=time.monotonic() + 0.01)

    assert "connect" not in fake.calls
    assert "commit" not in fake.calls


@pytest.mark.asyncio
async def test_non_strict_write_below_floor_logs_type_name_and_returns():
    fake = FakeEngine()

    with patch.object(sink_module, "logger") as logger:
        await PostgresAuditSink(engine=fake).record([_record()], strict=False, deadline=time.monotonic() + 0.01)

    assert fake.calls == []
    logger.warning.assert_called_once()
    assert logger.warning.call_args.args[1:] == ("TimeoutError",)


@pytest.mark.asyncio
async def test_a_write_in_time_inserts_then_commits_and_closes():
    fake = FakeEngine()
    repo = FakeRepository(fake.calls)

    await PostgresAuditSink(engine=fake, repository=repo).record(
        [_record()], strict=True, deadline=time.monotonic() + 2.0
    )

    assert fake.calls == ["connect", "start", "begin", "insert", "commit", "committed", "close"]
    assert repo.records == [[_record()]]


@pytest.mark.asyncio
async def test_statement_timeout_is_the_remaining_time_before_the_floor():
    fake = FakeEngine()
    repo = FakeRepository(fake.calls)

    await PostgresAuditSink(engine=fake, repository=repo).record(
        [_record()], strict=True, deadline=time.monotonic() + 2.0
    )

    (timeout_ms,) = repo.timeouts
    assert type(timeout_ms) is int
    assert 1_800 < timeout_ms <= round((2.0 - COMMIT_FLOOR_SECONDS) * 1000)


@pytest.mark.asyncio
async def test_statements_past_the_deadline_roll_back_and_never_commit():
    fake = FakeEngine()
    repo = FakeRepository(fake.calls, delay=1.0)

    with pytest.raises(AuditWriteError):
        await PostgresAuditSink(engine=fake, repository=repo).record(
            [_record()], strict=True, deadline=time.monotonic() + 0.2
        )

    assert "commit" not in fake.calls
    assert fake.calls[-3:] == ["rollback", "rolled back", "close"]


@pytest.mark.asyncio
async def test_a_slow_pool_wait_counts_against_the_deadline():
    fake = FakeEngine(start_delay=1.0)
    started = time.monotonic()

    with pytest.raises(AuditWriteError):
        await PostgresAuditSink(engine=fake, repository=FakeRepository(fake.calls)).record(
            [_record()], strict=True, deadline=time.monotonic() + 0.2
        )

    assert time.monotonic() - started < 0.5
    assert "insert" not in fake.calls and "commit" not in fake.calls


@pytest.mark.asyncio
async def test_a_failing_insert_rolls_back_and_raises_when_strict():
    fake = FakeEngine()
    repo = FakeRepository(fake.calls, error=RuntimeError("boom"))

    with pytest.raises(AuditWriteError):
        await PostgresAuditSink(engine=fake, repository=repo).record(
            [_record()], strict=True, deadline=time.monotonic() + 2.0
        )

    assert "commit" not in fake.calls
    assert fake.calls[-3:] == ["rollback", "rolled back", "close"]


@pytest.mark.asyncio
async def test_a_failing_commit_raises_when_strict():
    fake = FakeEngine(commit_error=ConnectionError("lost"))

    with pytest.raises(AuditWriteError):
        await PostgresAuditSink(engine=fake, repository=FakeRepository(fake.calls)).record(
            [_record()], strict=True, deadline=time.monotonic() + 2.0
        )

    assert "commit" in fake.calls and "committed" not in fake.calls
    assert fake.calls[-1] == "close"


@pytest.mark.asyncio
async def test_a_sent_commit_is_awaited_past_the_deadline_and_its_outcome_is_the_result():
    fake = FakeEngine(commit_delay=0.3)

    await PostgresAuditSink(engine=fake, repository=FakeRepository(fake.calls)).record(
        [_record()], strict=True, deadline=time.monotonic() + 0.2
    )

    assert fake.calls[-2:] == ["committed", "close"]


@pytest.mark.asyncio
async def test_the_commit_runs_through_asyncio_shield():
    fake = FakeEngine()

    with patch.object(sink_module.asyncio, "shield", wraps=asyncio.shield) as shield:
        await PostgresAuditSink(engine=fake, repository=FakeRepository(fake.calls)).record(
            [_record()], strict=True, deadline=time.monotonic() + 2.0
        )

    shield.assert_called_once()


@pytest.mark.asyncio
async def test_a_cancelled_caller_still_lets_a_sent_commit_finish():
    fake = FakeEngine(commit_delay=0.2)
    sink = PostgresAuditSink(engine=fake, repository=FakeRepository(fake.calls))
    task = asyncio.create_task(sink.record([_record()], strict=True, deadline=time.monotonic() + 2.0))

    while "commit" not in fake.calls:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.4)

    assert fake.calls[-2:] == ["committed", "close"]


@pytest.mark.asyncio
async def test_non_strict_failure_logs_type_name_only():
    fake = FakeEngine()
    repo = FakeRepository(fake.calls, error=RuntimeError("secret detail"))

    with patch.object(sink_module, "logger") as logger:
        await PostgresAuditSink(engine=fake, repository=repo).record(
            [_record()], strict=False, deadline=time.monotonic() + 2.0
        )

    logger.warning.assert_called_once()
    logged = repr(logger.warning.call_args)
    assert "RuntimeError" in logged
    assert "secret detail" not in logged


@pytest.mark.asyncio
async def test_strict_failure_carries_type_name_only():
    fake = FakeEngine()
    repo = FakeRepository(fake.calls, error=RuntimeError("secret detail"))

    with pytest.raises(AuditWriteError) as raised:
        await PostgresAuditSink(engine=fake, repository=repo).record(
            [_record()], strict=True, deadline=time.monotonic() + 2.0
        )

    assert str(raised.value) == "RuntimeError"


def test_constructing_with_no_engine_resolves_none_until_the_first_write():
    with patch.object(sink_module.PostgresClient, "get_integration_gateway_audit_async_engine") as get_engine:
        PostgresAuditSink(pool_size=1)

    get_engine.assert_not_called()


@pytest.mark.asyncio
async def test_the_default_engine_is_the_dedicated_audit_engine_of_the_given_pool_size():
    fake = FakeEngine()
    with patch.object(
        sink_module.PostgresClient, "get_integration_gateway_audit_async_engine", return_value=fake
    ) as get_engine:
        await PostgresAuditSink(repository=FakeRepository(fake.calls), pool_size=11).record(
            [_record()], strict=True, deadline=time.monotonic() + 2.0
        )

    get_engine.assert_called_once_with(pool_size=11, pool_timeout=3.0)
    assert sink_module.ALERT_MAX_IN_FLIGHT == 2


def test_a_sink_with_neither_an_engine_nor_a_pool_size_is_refused():
    with pytest.raises(ValueError, match="pool_size"):
        PostgresAuditSink()


@pytest.mark.asyncio
async def test_a_close_failure_after_a_good_commit_is_logged_not_raised():
    fake = FakeEngine(close_error=ConnectionResetError("gone"))

    with patch.object(sink_module, "logger") as logger:
        await PostgresAuditSink(engine=fake, repository=FakeRepository(fake.calls)).record(
            [_record()], strict=True, deadline=time.monotonic() + 2.0
        )

    assert fake.calls[-2:] == ["committed", "close"]
    assert "ConnectionResetError" in repr(logger.warning.call_args)


@pytest.mark.asyncio
async def test_a_slow_rollback_invalidates_and_closes_with_the_original_error():
    fake = FakeEngine(rollback_delay=1.0)
    repo = FakeRepository(fake.calls, error=RuntimeError("boom"))
    started = time.monotonic()

    with pytest.raises(AuditWriteError) as raised:
        await PostgresAuditSink(engine=fake, repository=repo).record(
            [_record()], strict=True, deadline=time.monotonic() + 2.0
        )

    assert str(raised.value) == "RuntimeError"
    assert fake.calls[-3:] == ["rollback", "invalidate", "close"]
    assert time.monotonic() - started < 0.5


@pytest.mark.asyncio
async def test_an_abandon_close_is_bounded_and_its_failure_keeps_the_original_error():
    for engine in (FakeEngine(close_error=OSError("close")), FakeEngine(close_delay=1.0)):
        repo = FakeRepository(engine.calls, error=RuntimeError("boom"))
        started = time.monotonic()

        with pytest.raises(AuditWriteError) as raised:
            await PostgresAuditSink(engine=engine, repository=repo).record(
                [_record()], strict=True, deadline=time.monotonic() + 2.0
            )

        assert str(raised.value) == "RuntimeError"
        assert engine.calls[-1] == "close"
        assert time.monotonic() - started < 0.5
