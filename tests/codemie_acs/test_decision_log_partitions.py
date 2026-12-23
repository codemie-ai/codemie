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

from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine

from codemie.clients.postgres import PostgresClient
from codemie_acs.repository.decision_log_partitions import ensure_partitions
from codemie_acs.repository.locks import AcsLockKey
from codemie_acs.service import background_jobs
from codemie_acs.service.background_jobs import Job, jobs, partition_job, run_job
from codemie_acs.service.context import get_request_context
from tests.codemie_acs.capture import settings_at_a_write

TABLES = ("acs_decision_event", "acs_delegated_use_event")
TODAY = date(2026, 12, 21)
FIRST_FOUR_MONTHS = [date(2026, 12, 1), date(2027, 1, 1), date(2027, 2, 1), date(2027, 3, 1)]
CHILDREN = text(
    "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
    "WHERE i.inhparent = to_regclass(:table) ORDER BY c.relname"
)


def _children(connection: Connection, table: str) -> list[str]:
    return list(connection.execute(CHILDREN, {"table": table}).scalars())


def _expected(table: str, months: list[date]) -> list[str]:
    return [f"{table}_{month:%Y_%m}" for month in months]


def test_the_current_month_and_three_more_are_made_and_the_next_month_on_a_later_day(sync_engine: Engine) -> None:
    for today, months in ((TODAY, FIRST_FOUR_MONTHS), (date(2027, 1, 2), [*FIRST_FOUR_MONTHS, date(2027, 4, 1)])):
        with sync_engine.begin() as connection:
            assert ensure_partitions(connection, today) == {}
            assert {table: _children(connection, table) for table in TABLES} == {
                table: _expected(table, months) for table in TABLES
            }


def test_each_partition_holds_exactly_the_utc_month(sync_engine: Engine) -> None:
    rows = [
        ("last-of-december", datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc), "2026_12"),
        ("first-of-january", datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc), "2027_01"),
    ]
    with sync_engine.begin() as connection:
        ensure_partitions(connection, TODAY)
        for event_id, occurred_at, _suffix in rows:
            connection.execute(
                text(
                    "INSERT INTO acs_decision_event (event_id, event_type, occurred_at) "
                    "VALUES (:event_id, 'decision.made', :occurred_at)"
                ),
                {"event_id": event_id, "occurred_at": occurred_at},
            )
        stored = dict(
            connection.execute(text("SELECT event_id, tableoid::regclass::text FROM acs_decision_event")).all()
        )

    for event_id, _occurred_at, suffix in rows:
        assert stored[event_id].split(".")[-1] == f"acs_decision_event_{suffix}"


def test_a_partition_that_cannot_be_made_is_reported_and_does_not_stop_the_others(sync_engine: Engine) -> None:
    with sync_engine.begin() as connection:
        connection.execute(text("CREATE TABLE acs_decision_event_2027_02 (id integer)"))
        connection.execute(
            text(
                "CREATE TABLE march PARTITION OF acs_delegated_use_event "
                "FOR VALUES FROM ('2027-03-01 00:00:00+00') TO ('2027-04-01 00:00:00+00')"
            )
        )

    with sync_engine.begin() as connection:
        failed = ensure_partitions(connection, TODAY)

    assert failed == {"acs_decision_event_2027_02": "42P07", "acs_delegated_use_event_2027_03": "42P17"}
    with sync_engine.connect() as connection:
        assert len(_children(connection, "acs_decision_event")) == 3
        assert len(_children(connection, "acs_delegated_use_event")) == 4


def _messages(records, name: str) -> list[str]:
    return [record.message for record in records if record.message.startswith(f"{name}:")]


def test_the_partition_job_alarms_for_each_partition_that_it_cannot_make(
    sync_engine: Engine, monkeypatch: pytest.MonkeyPatch, alarms: Callable[[], list[str]], captured_logs
) -> None:
    monkeypatch.setattr(background_jobs, "ensure_partitions", lambda connection, today: {"a": "42P07", "b": "42P17"})

    partition_job(sync_engine)

    assert alarms() == ["acs_decision_log_partition_create_failed"] * 2
    assert _messages(captured_logs, "acs_decision_log_partition_create_failed") == [
        "acs_decision_log_partition_create_failed: partition=a, sqlstate=42P07, domain=acs",
        "acs_decision_log_partition_create_failed: partition=b, sqlstate=42P17, domain=acs",
    ]


def test_a_job_that_gets_no_connection_alarms_and_does_not_raise(
    alarms: Callable[[], list[str]], captured_logs
) -> None:
    unreachable = create_engine("postgresql://acs@127.0.0.1:1/none")

    run_job(jobs()[0], unreachable)

    assert alarms() == ["acs_job_failed"]
    assert _messages(captured_logs, "acs_job_failed") == [
        "acs_job_failed: job=decision_log_partition, error_type=OperationalError, sqlstate=None, domain=acs"
    ]


def test_a_job_hands_its_actor_to_the_database_and_ends_its_context() -> None:
    seen: list[dict[str, str | None]] = []

    def work(engine: Engine) -> None:
        with engine.begin() as connection:
            seen.append(settings_at_a_write(connection))

    run_job(Job("probe", AcsLockKey.PARTITION, timedelta(hours=1), work), PostgresClient.get_engine())

    [values] = seen
    names = ("acs.actor_id", "acs.subject_id", "acs.channel", "acs.epoch")
    assert [values[name] for name in names] == ["acs-jobs", "acs-jobs", "system", "1"]
    assert values["acs.correlation_id"]
    assert get_request_context() is None
