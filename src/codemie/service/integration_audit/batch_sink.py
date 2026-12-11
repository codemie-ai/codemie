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

"""The group-commit `AuditSink` of the fast lane: many calls' rows in one INSERT, each answered after its COMMIT.

Each `record` call puts its rows on a bounded queue and waits for the outcome of the batch that takes them; a full
queue or a closed sink fails the call at once. One writer task, started on demand, takes a batch
`FLUSH_INTERVAL_SECONDS` after the first queued row or as soon as `BATCH_MAX_ROWS` rows wait, drops the rows with less
than the commit floor left, and writes the rest in one transaction on a connection of its own that it keeps across
flushes. The transaction runs under the earliest remaining deadline exactly as `PostgresAuditSink` runs one call's
(statement timeout, commit floor, abandon on failure); its COMMIT, once sent, is shielded and its outcome answers
every call in the batch. A call still queued at its deadline is taken out and fails; one already in a batch waits for
that batch. After any failure the writer drops its connection and opens a new one on the next flush; an insert that
fails on a kept connection, which may have gone stale while idle, is retried once on a new one when the deadline
allows. A writer that dies fails everything pending, and the next call starts a new one. Failures are reported by
error type name only.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from codemie.configs import logger
from codemie.service.integration_audit.sink import (
    COMMIT_FLOOR_SECONDS,
    AuditWriteError,
    PostgresAuditSink,
    bounded,
    check_budget,
    insert_before_floor,
)
from codemie.service.integration_gateway.lanes import LaneName
from codemie.service.integration_gateway.seams import AuditRecord

QUEUE_MAX_ROWS = 1000
"""Rows waiting for a batch at most; a call whose rows do not fit fails at once."""

BATCH_MAX_ROWS = 100
"""Rows in one INSERT at most; this many waiting rows flush without waiting for the interval."""

FLUSH_INTERVAL_SECONDS = 0.05
"""How long the first queued row waits for others before its batch is written."""

_QUEUE_FULL = "QueueFull"
_CLOSED = "AuditSinkClosed"
_EXPIRED = "TimeoutError"


@dataclass(eq=False)
class _Item:
    """One call's rows, written together. `outcome` is None once committed, else the failure's type name."""

    records: tuple[AuditRecord, ...]
    deadline: float
    queued_at: float
    outcome: asyncio.Future[str | None]
    queued: bool = True


def _answer(item: _Item, outcome: str | None) -> None:
    if not item.outcome.done():
        item.outcome.set_result(outcome)


class BatchingAuditSink:
    def __init__(self, sink: PostgresAuditSink) -> None:
        """Writes through `sink`'s engine and repository; building it starts no task and opens no connection."""
        self._sink = sink
        self._queue: deque[_Item] = deque()
        self._queued_rows = 0
        self._wakeup = asyncio.Event()
        self._writer: asyncio.Task[None] | None = None
        self._batch: list[_Item] = []  # the batch being written, until its COMMIT is sent
        self._conn: Any = None  # the writer's own connection, kept across flushes
        self._committing: asyncio.Future[None] | None = None
        self._closed = False

    async def record(self, records: Sequence[AuditRecord], *, strict: bool, deadline: float) -> None:
        error = await self._submit(tuple(records), deadline)
        if error is None:
            return
        if strict:
            raise AuditWriteError(error)
        logger.warning("integration gateway audit write failed error=%s", error)

    async def aclose(self) -> None:
        """Write what is queued, then stop the writer and close its connection. Cancelled, it fails what is queued
        and stops the writer; a COMMIT already sent still answers its batch."""
        self._closed = True
        self._wakeup.set()
        writer = self._writer
        if writer is None:
            return
        try:
            await asyncio.wait({writer})
        except asyncio.CancelledError:
            writer.cancel()
            self._fail_queue("CancelledError")
            raise

    async def _submit(self, records: tuple[AuditRecord, ...], deadline: float) -> str | None:
        if self._closed:
            return _CLOSED
        if self._queued_rows + len(records) > QUEUE_MAX_ROWS:
            return _QUEUE_FULL
        item = _Item(records, deadline, time.monotonic(), asyncio.get_running_loop().create_future())
        self._queue.append(item)
        self._queued_rows += len(records)
        self._start_writer()
        self._wakeup.set()
        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                return await asyncio.shield(item.outcome)
        except TimeoutError:
            if self._dequeue(item):
                return _EXPIRED
        except asyncio.CancelledError:
            self._dequeue(item)  # a queued row leaves with its caller; one in a batch is already being written
            raise
        return await asyncio.shield(item.outcome)  # in a batch: that batch's outcome, however long its COMMIT takes

    def _dequeue(self, item: _Item) -> bool:
        if not item.queued:
            return False
        item.queued = False
        self._queue.remove(item)
        self._queued_rows -= len(item.records)
        return True

    def _start_writer(self) -> None:
        if self._writer is None or self._writer.done():
            self._writer = asyncio.create_task(self._run())
            self._writer.add_done_callback(_writer_ended)

    async def _run(self) -> None:
        try:
            while self._queue or not self._closed:
                if not self._queue:
                    self._wakeup.clear()
                    await self._wakeup.wait()
                    continue
                wait = self._queue[0].queued_at + FLUSH_INTERVAL_SECONDS - time.monotonic()
                if wait > 0 and self._queued_rows < BATCH_MAX_ROWS and not self._closed:
                    self._wakeup.clear()
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(wait):
                            await self._wakeup.wait()
                    continue
                await self._flush(self._take_batch())
        except BaseException as exc:
            error = type(exc).__name__
            self._fail_batch(error)
            self._fail_queue(error)
            raise
        finally:
            if self._writer is asyncio.current_task():
                self._writer = None  # a call from here on starts a new writer
            await self._release_connection()

    def _take_batch(self) -> list[_Item]:
        """Whole calls from the head of the queue, up to `BATCH_MAX_ROWS` rows (one call at least)."""
        batch: list[_Item] = []
        rows = 0
        while self._queue and (not batch or rows + len(self._queue[0].records) <= BATCH_MAX_ROWS):
            item = self._queue.popleft()
            item.queued = False
            self._queued_rows -= len(item.records)
            rows += len(item.records)
            batch.append(item)
        return batch

    async def _flush(self, batch: list[_Item]) -> None:
        floor_at = time.monotonic() + COMMIT_FLOOR_SECONDS
        live = [item for item in batch if item.deadline >= floor_at]
        for item in batch:
            if item.deadline < floor_at:
                _answer(item, _EXPIRED)  # never inserted: its caller is answered before a COMMIT could finish
        if not live:
            return
        self._batch = live
        records = [record for item in live for record in item.records]
        try:
            conn, trans = await self._insert(records, min(item.deadline for item in live))
        except Exception as exc:  # noqa: BLE001 - the batch fails by type name; the writer goes on
            self._fail_batch(type(exc).__name__)
            return
        # COMMIT is sent from here on: its outcome answers the batch, even if the writer is cancelled meanwhile.
        self._batch = []
        self._committing = asyncio.ensure_future(self._commit(conn, trans, live))
        await asyncio.shield(self._committing)

    async def _insert(self, records: list[AuditRecord], deadline: float) -> tuple[Any, Any]:
        """Insert on the kept connection; if that one fails (it may have gone stale while idle), retry once on a new
        connection while the deadline allows."""
        reused = self._conn is not None
        try:
            return await self._insert_once(records, deadline)
        except Exception as exc:
            if not reused or isinstance(exc, TimeoutError):
                raise
        return await self._insert_once(records, deadline)  # a TimeoutError here: no budget left for a retry

    async def _insert_once(self, records: list[AuditRecord], deadline: float) -> tuple[Any, Any]:
        start = self._conn is None
        if start:
            check_budget(deadline)
            self._conn = self._sink.connect()
        conn = self._conn
        try:
            trans = await insert_before_floor(
                conn,
                deadline,
                lambda timeout_ms: self._sink.repository.insert(
                    conn, records, statement_timeout_ms=timeout_ms, lane=LaneName.FAST
                ),
                start=start,
            )
        except BaseException:
            self._conn = None  # abandoned (rolled back and closed), or never started
            raise
        return conn, trans

    async def _commit(self, conn: Any, trans: Any, items: list[_Item]) -> None:
        try:
            await trans.commit()
        except BaseException as exc:
            for item in items:
                _answer(item, type(exc).__name__)
            if self._conn is conn:
                self._conn = None
            await bounded("close", conn.close())
            if not isinstance(exc, Exception):
                raise
            return
        for item in items:
            _answer(item, None)
        if self._conn is not conn:  # the writer let go of it while the COMMIT ran
            await bounded("close", conn.close())

    async def _release_connection(self) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        if self._committing is not None and not self._committing.done():
            return  # the COMMIT still running on it closes it when done
        await bounded("close", conn.close())

    def _fail_batch(self, error: str) -> None:
        batch, self._batch = self._batch, []
        for item in batch:
            _answer(item, error)

    def _fail_queue(self, error: str) -> None:
        queue, self._queue = self._queue, deque()
        self._queued_rows = 0
        for item in queue:
            item.queued = False
            _answer(item, error)


def _writer_ended(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and (exc := task.exception()) is not None:
        logger.warning("integration gateway audit writer stopped error=%s", type(exc).__name__)
