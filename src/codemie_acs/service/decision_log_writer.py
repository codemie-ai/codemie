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

from __future__ import annotations

import contextvars
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy.engine import Connection, Engine

from codemie.configs.logger import logger
from codemie_acs.repository import decision_log_store
from codemie_acs.repository.decision_log_event import DecisionLogEvent
from codemie_acs.repository.mode import read_mode_row
from codemie_acs.repository.sqlstate import is_temporary, sqlstate_of
from codemie_acs.service.alarm import alarm
from codemie_acs.service.decision_log_queue import DecisionLogQueue, Loss
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.rule_revision import RULE_REVISION

THREAD_NAME: Final = "acs-decision-log-writer"
BATCH_SIZE: Final = 500
FLUSH_INTERVAL_SECONDS: Final = 2.0
REFRESH_INTERVAL_SECONDS: Final = 10.0
STOP_TIMEOUT_SECONDS: Final = 10.0
LOCK_TIMEOUT_MS: Final = 10_000
STATEMENT_TIMEOUT_MS: Final = 20_000
LONGEST_DECISION: Final = timedelta(seconds=60)
QUEUE_FULL_EVENT: Final = "decision_log_queue_full"
BATCH_LOST_EVENT: Final = "decision_log_batch_lost"
STOP_UNFLUSHED_EVENT: Final = "decision_log_stop_unflushed"


class _BatchRefusedError(Exception):
    pass


class DecisionLogWriter:
    def __init__(self, queue: DecisionLogQueue, engine: Engine) -> None:
        self._queue = queue
        self._engine = engine
        self._batch: list[DecisionLogEvent] = []
        self._loss: Loss | None = None
        self._session_id: str | None = None
        self._refresh_at = 0.0
        self._stopping = threading.Event()
        self._thread = threading.Thread(
            target=contextvars.Context().run, args=(self._run,), name=THREAD_NAME, daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        self._thread.join(STOP_TIMEOUT_SECONDS)
        if self._thread.is_alive():
            self._alarm_unflushed()

    def _run(self) -> None:
        while not self._stopping.is_set():
            succeeded = self.run_pass()
            if not succeeded or self._queue.size() < BATCH_SIZE:
                self._stopping.wait(FLUSH_INTERVAL_SECONDS)
        self.finish()

    def finish(self) -> None:
        succeeded = True
        while succeeded and self._oldest_unwritten() is not None:
            succeeded = self.run_pass()
        if self._oldest_unwritten() is not None:
            self._alarm_unflushed()
        elif self._session_id is not None:
            self._succeeds(self._close_session)

    def _alarm_unflushed(self) -> None:
        loss = self._loss
        count = len(self._batch) + self._queue.size() + (loss.count if loss else 0)
        alarm(STOP_UNFLUSHED_EVENT, session_id=self._session_id, count=count)

    def run_pass(self) -> bool:
        steps = (self._refresh_session, self._write_loss, self._write_batch)
        failed = [step for step in steps if not self._succeeds(step)]
        return not failed

    def _succeeds(self, step: Callable[[], None]) -> bool:
        try:
            step()
        except Exception as error:
            logger.warning(
                f"acs_decision_log_writer_failed: step={step.__name__.lstrip('_')}, error_type={type(error).__name__}, "
                f"sqlstate={sqlstate_of(error)}, domain=acs"
            )
            return False
        return True

    def _refresh_session(self) -> None:
        opens = self._session_id is None and self._oldest_unwritten() is not None
        if not opens and time.monotonic() < self._refresh_at:
            return
        session_id = self._session_id
        with self._transaction() as connection:
            if opens or session_id is not None or _has_left_legacy(connection):
                session_id = self._stamp_session(connection)
        self._session_id = session_id
        self._refresh_at = time.monotonic() + REFRESH_INTERVAL_SECONDS

    def _write_loss(self) -> None:
        drops = self._queue.take_drops()
        if drops is not None:
            self._lose(QUEUE_FULL_EVENT, drops)
        if self._loss is None:
            return
        with self._transaction() as connection:
            session_id = self._stamp_session(connection)
            decision_log_store.insert_gap_row(
                connection, session_id, self._loss.starts_at, self._loss.ends_at, self._loss.count
            )
        self._session_id = session_id
        self._loss = None

    def _write_batch(self) -> None:
        self._batch = self._batch or self._queue.take(BATCH_SIZE)
        if not self._batch:
            return
        try:
            with self._transaction() as connection:
                self._insert_batch(connection)
                session_id = self._stamp_session(connection)
            self._session_id = session_id
        except _BatchRefusedError as refusal:
            times = [event.occurred_at for event in self._batch]
            self._batch = []
            loss = Loss(min(times), max(times), len(times))
            self._lose(BATCH_LOST_EVENT, loss, sqlstate=sqlstate_of(refusal.__cause__))
        self._batch = []

    def _insert_batch(self, connection: Connection) -> None:
        try:
            decision_log_store.insert_events(connection, self._batch)
        except Exception as error:
            if is_temporary(error):
                raise
            raise _BatchRefusedError from error

    def _lose(self, event: str, loss: Loss, **details: object) -> None:
        self._loss = loss.joined_with(self._loss)
        alarm(event, session_id=self._session_id, count=loss.count, **details)

    def _stamp_session(self, connection: Connection) -> str:
        stored_up_to = self._stored_up_to()
        if self._session_id is not None and decision_log_store.stamp_session(
            connection, self._session_id, stored_up_to
        ):
            return self._session_id
        return decision_log_store.insert_session(connection, RULE_REVISION, stored_up_to)

    def _close_session(self) -> None:
        with self._transaction() as connection:
            decision_log_store.close_session(connection, self._session_id)

    def _stored_up_to(self) -> datetime:
        now = datetime.now(UTC)
        return min(now, self._oldest_unwritten() or now) - LONGEST_DECISION

    def _oldest_unwritten(self) -> datetime | None:
        starts = [
            self._queue.oldest(),
            self._batch[0].occurred_at if self._batch else None,
            self._loss.starts_at if self._loss else None,
        ]
        return min((start for start in starts if start is not None), default=None)

    @contextmanager
    def _transaction(self) -> Iterator[Connection]:
        with self._engine.begin() as connection:
            decision_log_store.limit_waits(connection, LOCK_TIMEOUT_MS, STATEMENT_TIMEOUT_MS)
            yield connection


def _has_left_legacy(connection: Connection) -> bool:
    row = read_mode_row(connection)
    return row is not None and row.mode != AcsMode.LEGACY
