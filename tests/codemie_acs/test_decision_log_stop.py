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

import time
from collections.abc import Callable
from datetime import timedelta

import pytest
from sqlalchemy.engine import Engine

from codemie_acs.service import decision_log_writer
from codemie_acs.service.decision_log_queue import DecisionLogQueue
from codemie_acs.service.decision_log_writer import DecisionLogWriter
from tests.codemie_acs.evidence_rows import (
    PartitionLock,
    allow_gap_rows,
    decision_event,
    gap_rows,
    refuse_gap_rows,
    scalar,
    session_rows,
    utc_now,
    wait_until,
)


def test_a_clean_stop_stores_everything_left_closes_the_session_and_writes_no_gap_row(
    partitioned: Engine,
    queue: DecisionLogQueue,
    writer: DecisionLogWriter,
    alarms: Callable[[], list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(decision_log_writer, "BATCH_SIZE", 2)
    writer.start()
    for index in range(5):
        queue.put(decision_event(f"d-{index}", utc_now() + timedelta(seconds=index)))

    writer.stop()

    [session] = session_rows(partitioned)
    assert session.stopped_at is not None
    assert scalar(partitioned, "SELECT count(*) FROM acs_decision_event") == 5
    assert gap_rows(partitioned) == []
    assert alarms() == []


def test_a_stop_with_an_empty_queue_writes_the_gap_row_that_an_older_loss_still_needs(
    partitioned: Engine, queue: DecisionLogQueue, writer: DecisionLogWriter, alarms: Callable[[], list[str]]
) -> None:
    dropped_at = utc_now()
    refuse_gap_rows(partitioned)
    queue.count_drop(dropped_at)
    assert not writer.run_pass()
    assert gap_rows(partitioned) == []
    allow_gap_rows(partitioned)

    writer.finish()

    [row] = gap_rows(partitioned)
    assert (row.window_starts_at, row.window_ends_at, row.missed_count) == (dropped_at, dropped_at, 1)
    assert session_rows(partitioned)[0].stopped_at is not None
    assert alarms() == ["acs_decision_log_queue_full"]


def test_a_stop_that_cannot_write_the_gap_row_of_a_loss_alarms_with_the_count_of_the_loss(
    partitioned: Engine, queue: DecisionLogQueue, writer: DecisionLogWriter, captured_logs
) -> None:
    refuse_gap_rows(partitioned)
    queue.count_drop(utc_now())
    queue.count_drop(utc_now())

    writer.finish()

    [session] = session_rows(partitioned)
    assert f"acs_decision_log_stop_unflushed: session_id={session.id}, count=2, domain=acs" in [
        record.message for record in captured_logs
    ]


def test_a_stop_that_cannot_store_the_events_alarms_and_leaves_the_session_open(
    partitioned: Engine,
    queue: DecisionLogQueue,
    writer: DecisionLogWriter,
    alarms: Callable[[], list[str]],
    blocked_partition: PartitionLock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(decision_log_writer, "LOCK_TIMEOUT_MS", 100)
    queue.put(decision_event("d-1", utc_now()))
    blocked_partition.lock()

    writer.finish()

    [session] = session_rows(partitioned)
    assert session.stopped_at is None
    assert alarms() == ["acs_decision_log_stop_unflushed"]


def test_a_stop_alarms_and_does_not_wait_longer_than_its_limit_for_a_blocked_writer(
    partitioned: Engine,
    queue: DecisionLogQueue,
    writer: DecisionLogWriter,
    alarms: Callable[[], list[str]],
    blocked_partition: PartitionLock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue.put(decision_event("d-1", utc_now()))
    blocked_partition.lock()
    writer.start()
    wait_until(lambda: queue.size() == 0)

    with monkeypatch.context() as limited:
        limited.setattr(decision_log_writer, "STOP_TIMEOUT_SECONDS", 0.1)
        started = time.monotonic()
        writer.stop()

    assert time.monotonic() - started < decision_log_writer.LOCK_TIMEOUT_MS / 1000 / 2
    assert session_rows(partitioned)[0].stopped_at is None
    assert alarms() == ["acs_decision_log_stop_unflushed"]
    blocked_partition.release()
    writer.stop()
