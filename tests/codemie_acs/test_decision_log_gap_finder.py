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

import logging
from collections.abc import Callable
from datetime import timedelta

import pytest
from sqlalchemy.engine import Engine

from codemie_acs.repository import decision_log_store
from codemie_acs.service import background_jobs
from codemie_acs.service.background_jobs import SESSION_STALENESS, gap_job
from codemie_acs.service.decision_log_queue import DecisionLogQueue
from codemie_acs.service.decision_log_writer import LONGEST_DECISION, DecisionLogWriter
from tests.codemie_acs.capture import Logged
from tests.codemie_acs.evidence_rows import (
    age_the_sessions,
    decision_event,
    gap_rows,
    scalar,
    session_rows,
    utc_now,
)

REVISION = "revision-under-test"
SECOND = timedelta(seconds=1)


def _open_session(engine: Engine) -> str:
    with engine.begin() as connection:
        return decision_log_store.insert_session(connection, REVISION, utc_now() - LONGEST_DECISION)


def test_a_dead_session_is_closed_with_one_closed_gap_row_and_one_warning(
    sync_engine: Engine, alarms: Callable[[], list[str]], captured_logs
) -> None:
    dead = _open_session(sync_engine)
    age_the_sessions(sync_engine, SESSION_STALENESS + SECOND)
    [before] = session_rows(sync_engine)

    gap_job(sync_engine)
    gap_job(sync_engine)

    [after] = session_rows(sync_engine)
    [row] = gap_rows(sync_engine)
    assert (row.rule, row.writer_session_id, row.missed_count) == ("DECISION_LOG_WRITER", dead, None)
    assert row.window_starts_at == before.last_flush_at
    assert row.window_ends_at == after.stopped_at
    assert (row.subject_id, row.row_table, row.row_key, row.metric_sent_at) == (None, None, None, None)
    assert alarms() == []
    assert [record for record in captured_logs if "acs_decision_log_writer_stale" in record.message] == [
        Logged(f"acs_decision_log_writer_stale: session_id={dead}, domain=acs", logging.WARNING)
    ]


def test_the_gap_of_a_writer_with_a_clock_ahead_does_not_end_before_it_starts(sync_engine: Engine) -> None:
    with sync_engine.begin() as connection:
        decision_log_store.insert_session(connection, REVISION, utc_now() + timedelta(hours=1))
    age_the_sessions(sync_engine, SESSION_STALENESS + SECOND)

    gap_job(sync_engine)

    [row] = gap_rows(sync_engine)
    assert row.window_ends_at == row.window_starts_at


def test_a_live_session_with_an_old_backlog_and_a_stopped_session_get_no_gap_row(sync_engine: Engine) -> None:
    stopped = _open_session(sync_engine)
    with sync_engine.begin() as connection:
        decision_log_store.close_session(connection, stopped)
    age_the_sessions(sync_engine, SESSION_STALENESS * 3)
    live = _open_session(sync_engine)
    with sync_engine.begin() as connection:
        assert decision_log_store.stamp_session(connection, live, utc_now() - timedelta(hours=1))
    age_the_sessions(sync_engine, SESSION_STALENESS / 2)

    gap_job(sync_engine)

    assert gap_rows(sync_engine) == []
    assert [row.id for row in session_rows(sync_engine) if row.stopped_at is None] == [live]


def test_a_writer_that_finds_its_session_closed_opens_a_new_one_that_covers_its_unwritten_events(
    partitioned: Engine,
) -> None:
    queue = DecisionLogQueue(10)
    writer = DecisionLogWriter(queue, partitioned)
    queue.put(decision_event("d-1", utc_now()))
    assert writer.run_pass()
    held_since = utc_now() - timedelta(minutes=10)
    queue.put(decision_event("d-2", held_since))
    age_the_sessions(partitioned, SESSION_STALENESS + SECOND)
    gap_job(partitioned)

    assert writer.run_pass()

    closed, opened = session_rows(partitioned)
    assert (closed.stopped_at is None, opened.stopped_at) == (False, None)
    assert opened.last_flush_at == held_since - LONGEST_DECISION
    assert scalar(partitioned, "SELECT count(*) FROM acs_decision_event") == 2
    assert [row.writer_session_id for row in gap_rows(partitioned)] == [closed.id]


def test_a_failing_search_for_dead_writers_does_not_stop_the_alarms_of_open_gaps(
    sync_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    alarmed: list[Engine] = []

    def fail(connection, staleness) -> None:
        raise RuntimeError("the search failed")

    monkeypatch.setattr(background_jobs, "close_dead_sessions", fail)
    monkeypatch.setattr(background_jobs, "_alarm_open_gaps", alarmed.append)

    with pytest.raises(RuntimeError, match="the search failed"):
        gap_job(sync_engine)

    assert alarmed == [sync_engine]
