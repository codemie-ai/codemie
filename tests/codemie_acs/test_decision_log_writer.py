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
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import NullPool

from codemie.clients.postgres import PostgresClient
from codemie.configs import config
from codemie_acs.service import decision_log_writer
from codemie_acs.service.decision_log_queue import DecisionLogQueue
from codemie_acs.service.decision_log_writer import LONGEST_DECISION, DecisionLogWriter
from codemie_acs.service.rule_revision import RULE_REVISION
from tests.codemie_acs.evidence_rows import (
    PartitionLock,
    allow_gap_rows,
    allow_inserts,
    decision_event,
    delegated_use_event,
    gap_rows,
    refuse_all_inserts,
    refuse_gap_rows,
    scalar,
    session_rows,
    utc_now,
    wait_until,
)


@pytest.fixture
def refresh_in_each_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(decision_log_writer, "REFRESH_INTERVAL_SECONDS", 0.0)


def _stored(engine: Engine) -> int:
    return scalar(engine, "SELECT count(*) FROM acs_decision_event")


def _lines(records, name: str) -> list[str]:
    return [record.message for record in records if record.message.startswith(f"{name}:")]


def test_events_of_both_tables_carry_the_revision_of_the_session_row_and_the_id_of_the_inserting_transaction(
    partitioned: Engine, queue: DecisionLogQueue, writer: DecisionLogWriter
) -> None:
    at = utc_now()
    listed = {"operation": "list", "type": "assistant"}
    queue.put(decision_event("d-1", at, xact_id="4000000000", list_filters=None))
    queue.put(decision_event("d-2", at, xact_id="4000000000", list_filters=listed))
    queue.put(delegated_use_event("u-1", at, xact_id="4000000000"))

    assert writer.run_pass()

    [session] = session_rows(partitioned)
    with partitioned.connect() as connection:
        decision = connection.execute(
            text(
                "SELECT event_id, list_filters, list_filters IS NULL AS missing FROM acs_decision_event ORDER BY event_id"
            )
        ).all()
        delegated = connection.execute(text("SELECT event_id, execution_type FROM acs_delegated_use_event")).all()
        rows = connection.execute(
            text(
                "SELECT rule_revision, writer_xact_id::text AS writer_xact_id, xact_id::text AS xact_id, "
                "writer_xact_id::text::numeric % 4294967296 = xmin::text::numeric AS matches_xmin "
                "FROM (SELECT rule_revision, writer_xact_id, xact_id, xmin FROM acs_decision_event "
                "UNION ALL SELECT rule_revision, writer_xact_id, xact_id, xmin FROM acs_delegated_use_event) AS stored"
            )
        ).all()
    assert session.rule_revision == RULE_REVISION
    assert [row.rule_revision for row in rows] == [session.rule_revision] * 3
    assert [tuple(row) for row in decision] == [("d-1", None, True), ("d-2", listed, False)]
    assert [tuple(row) for row in delegated] == [("u-1", "workflow")]
    assert len({row.writer_xact_id for row in rows}) == 1
    assert [row.xact_id for row in rows] == ["4000000000"] * 3
    assert all(row.writer_xact_id != row.xact_id for row in rows)
    assert all(row.matches_xmin for row in rows)


def test_a_session_starts_before_the_oldest_queued_event_and_then_follows_the_clock(
    partitioned: Engine, queue: DecisionLogQueue, writer: DecisionLogWriter, refresh_in_each_pass
) -> None:
    oldest = utc_now() - timedelta(seconds=30)
    queue.put(decision_event("d-1", oldest))
    queue.put(decision_event("d-2", utc_now()))

    assert writer.run_pass()
    [opened] = session_rows(partitioned)
    before = utc_now()
    assert writer.run_pass()
    [refreshed] = session_rows(partitioned)

    assert opened.last_flush_at == oldest - LONGEST_DECISION
    assert opened.started_at <= opened.last_seen_at
    assert before - LONGEST_DECISION <= refreshed.last_flush_at <= utc_now() - LONGEST_DECISION
    assert refreshed.id == opened.id
    assert refreshed.last_seen_at > opened.last_seen_at


def test_each_run_of_drops_gives_one_gap_row_with_its_window_and_count_and_one_alarm(
    partitioned: Engine, alarms: Callable[[], list[str]], captured_logs
) -> None:
    small_queue = DecisionLogQueue(2)
    writer = DecisionLogWriter(small_queue, partitioned)
    base = utc_now()
    for index in range(5):
        small_queue.put(decision_event(f"d-{index}", base + timedelta(seconds=index)))

    assert writer.run_pass()

    [session] = session_rows(partitioned)
    [row] = gap_rows(partitioned)
    assert row.rule == "DECISION_LOG_WRITER"
    assert row.writer_session_id == session.id
    assert (row.window_starts_at, row.window_ends_at) == (base + timedelta(seconds=2), base + timedelta(seconds=4))
    assert row.missed_count == 3
    assert (row.subject_id, row.row_table, row.row_key) == (None, None, None)
    assert alarms() == ["acs_decision_log_queue_full"]
    assert _lines(captured_logs, "acs_decision_log_queue_full") == [
        f"acs_decision_log_queue_full: session_id={session.id}, count=3, domain=acs"
    ]
    assert _stored(partitioned) == 2
    assert partitioned.pool.checkedout() == 0

    small_queue.count_drop(utc_now())
    assert writer.run_pass()
    assert writer.run_pass()

    assert len(gap_rows(partitioned)) == 2
    assert alarms() == ["acs_decision_log_queue_full"] * 2


def test_losses_whose_gap_row_was_refused_are_written_by_a_later_pass_and_hold_the_stamp_until_then(
    partitioned: Engine, alarms: Callable[[], list[str]], refresh_in_each_pass
) -> None:
    small_queue = DecisionLogQueue(1)
    writer = DecisionLogWriter(small_queue, partitioned)
    base = utc_now()
    times = [base + timedelta(milliseconds=index) for index in range(4)]
    refuse_gap_rows(partitioned)
    for stored, dropped in ((0, 1), (2, 3)):
        small_queue.put(decision_event(f"d-{stored}", times[stored]))
        small_queue.put(decision_event(f"d-{dropped}", times[dropped]))
        assert not writer.run_pass()
    assert not writer.run_pass()

    assert _stored(partitioned) == 2
    assert alarms() == ["acs_decision_log_queue_full"] * 2
    assert gap_rows(partitioned) == []
    assert session_rows(partitioned)[0].last_flush_at == times[1] - LONGEST_DECISION

    allow_gap_rows(partitioned)
    assert writer.run_pass()
    assert writer.run_pass()

    [row] = gap_rows(partitioned)
    assert (row.window_starts_at, row.window_ends_at, row.missed_count) == (times[1], times[3], 2)
    assert alarms() == ["acs_decision_log_queue_full"] * 2
    assert session_rows(partitioned)[0].last_flush_at > times[3] - LONGEST_DECISION


def test_a_session_that_was_rolled_back_with_its_loss_is_opened_by_the_next_pass(
    partitioned: Engine, queue: DecisionLogQueue, writer: DecisionLogWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert writer.run_pass()
    refuse_gap_rows(partitioned)
    take_drops = queue.take_drops

    def take_a_drop_that_came_after_the_refresh():
        queue.count_drop(utc_now())
        return take_drops()

    with monkeypatch.context() as during_the_pass:
        during_the_pass.setattr(queue, "take_drops", take_a_drop_that_came_after_the_refresh)
        assert not writer.run_pass()
    assert session_rows(partitioned) == []

    assert not writer.run_pass()

    assert len(session_rows(partitioned)) == 1


def test_characters_that_the_database_refuses_are_replaced_in_the_text_fields_of_an_event() -> None:
    event = decision_event(
        "e-1", utc_now(), object_id="abc\x00", correlation_id="a\ud800b\udfffc", operation="café \U0001f600"
    )

    assert (event.object_id, event.correlation_id, event.operation) == (
        "abc�",
        "a�b�c",
        "café \U0001f600",
    )


STARTED_FROM: contextvars.ContextVar[str] = contextvars.ContextVar("started_from", default="nowhere")


def test_the_writer_thread_does_not_take_the_context_that_started_it(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(DecisionLogWriter, "run_pass", lambda self: seen.append(STARTED_FROM.get()) or True)
    token = STARTED_FROM.set("a request")
    try:
        writer = DecisionLogWriter(DecisionLogQueue(1), create_engine("postgresql://"))
        writer.start()
    finally:
        STARTED_FROM.reset(token)
    wait_until(lambda: seen != [])
    writer.stop()

    assert seen[0] == "nowhere"


def test_a_refused_batch_is_lost_at_once_with_one_gap_row_and_one_alarm_and_the_next_batch_is_stored(
    partitioned: Engine,
    queue: DecisionLogQueue,
    writer: DecisionLogWriter,
    alarms: Callable[[], list[str]],
    captured_logs,
) -> None:
    at = utc_now()
    partition = refuse_all_inserts(partitioned, at)
    queue.put(decision_event("d-1", at))
    queue.put(decision_event("d-2", at + timedelta(seconds=3)))
    assert writer.run_pass()

    allow_inserts(partitioned, partition)
    queue.put(decision_event("d-3", utc_now()))
    assert writer.run_pass()
    assert writer.run_pass()

    [session] = session_rows(partitioned)
    [row] = gap_rows(partitioned)
    assert row.writer_session_id == session.id
    assert (row.window_starts_at, row.window_ends_at, row.missed_count) == (at, at + timedelta(seconds=3), 2)
    assert alarms() == ["acs_decision_log_batch_lost"]
    assert _lines(captured_logs, "acs_decision_log_batch_lost") == [
        f"acs_decision_log_batch_lost: session_id={session.id}, count=2, sqlstate=23514, domain=acs"
    ]
    assert _stored(partitioned) == 1


@contextmanager
def _admin(engine: Engine) -> Iterator[Connection]:
    admin_engine = create_engine(engine.url.set(database="postgres"), poolclass=NullPool, isolation_level="AUTOCOMMIT")
    with admin_engine.connect() as connection:
        yield connection


def _drop_connections(admin: Connection, engine: Engine) -> None:
    admin.execute(
        text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :name"),
        {"name": engine.url.database},
    )


@contextmanager
def _outage(engine: Engine) -> Iterator[None]:
    allow = f'ALTER DATABASE "{engine.url.database}" ALLOW_CONNECTIONS'
    with _admin(engine) as admin:
        admin.execute(text(f"{allow} false"))
        _drop_connections(admin, engine)
        try:
            yield
        finally:
            admin.execute(text(f"{allow} true"))


def test_a_pass_after_the_database_dropped_the_pooled_connections_stores_the_batch(
    partitioned: Engine, queue: DecisionLogQueue
) -> None:
    writer = DecisionLogWriter(queue, PostgresClient.get_engine())
    queue.put(decision_event("d-1", utc_now()))
    assert writer.run_pass()
    with _admin(partitioned) as admin:
        _drop_connections(admin, partitioned)
    partitioned.dispose()
    queue.put(decision_event("d-2", utc_now()))

    assert writer.run_pass()

    assert _stored(partitioned) == 2


def test_an_outage_loses_no_event(
    partitioned: Engine, queue: DecisionLogQueue, writer: DecisionLogWriter, alarms: Callable[[], list[str]]
) -> None:
    queue.put(decision_event("d-1", utc_now()))

    with _outage(partitioned):
        for _ in range(5):
            assert not writer.run_pass()
        queue.put(decision_event("d-2", utc_now()))

    assert writer.run_pass()
    assert writer.run_pass()
    assert _stored(partitioned) == 2
    assert gap_rows(partitioned) == []
    assert alarms() == []


TEMPORARY_ERRORS = {
    "read-only server after a failover": "25006",
    "deadlock": "40P01",
    "disk full": "53100",
    "lock timeout": "55P03",
    "statement timeout": "57014",
    "shutdown": "57P01",
}


def _fail_inserts_with(engine: Engine, sqlstate: str, after_seconds: int = 0) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE OR REPLACE FUNCTION fail_insert() RETURNS trigger LANGUAGE plpgsql AS "
                f"$$ BEGIN PERFORM pg_sleep({after_seconds}); RAISE EXCEPTION 'failed' USING ERRCODE = '{sqlstate}'; END $$"
            )
        )
        connection.execute(
            text(
                "CREATE OR REPLACE TRIGGER fail_insert BEFORE INSERT ON acs_decision_event "
                "FOR EACH ROW EXECUTE FUNCTION fail_insert()"
            )
        )


def _stop_failing_inserts(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(text("DROP TRIGGER fail_insert ON acs_decision_event"))


def test_a_temporary_error_keeps_the_batch_and_the_session_alive(
    partitioned: Engine,
    queue: DecisionLogQueue,
    writer: DecisionLogWriter,
    alarms: Callable[[], list[str]],
    refresh_in_each_pass,
) -> None:
    for name, sqlstate in TEMPORARY_ERRORS.items():
        _fail_inserts_with(partitioned, sqlstate)
        event = decision_event(name, utc_now())
        queue.put(event)
        assert not writer.run_pass(), name
        [first] = session_rows(partitioned)
        assert not writer.run_pass(), name
        [second] = session_rows(partitioned)
        _stop_failing_inserts(partitioned)

        assert second.last_seen_at > first.last_seen_at, name
        assert second.last_flush_at == event.occurred_at - LONGEST_DECISION, name
        assert writer.run_pass(), name

    assert _stored(partitioned) == len(TEMPORARY_ERRORS)
    assert gap_rows(partitioned) == []
    assert alarms() == []


@contextmanager
def _locked_partition(engine: Engine) -> Iterator[None]:
    with PartitionLock(engine) as lock:
        lock.lock()
        yield


@contextmanager
def _slow_inserts(engine: Engine) -> Iterator[None]:
    _fail_inserts_with(engine, "23514", after_seconds=4)
    yield
    _stop_failing_inserts(engine)


@pytest.mark.parametrize(
    ("block", "sqlstate"), [(_locked_partition, "55P03"), (_slow_inserts, "57014")], ids=["lock", "slow statement"]
)
def test_a_blocked_pass_ends_in_time_to_report_a_full_queue_and_loses_no_queued_event(
    partitioned: Engine,
    monkeypatch: pytest.MonkeyPatch,
    alarms: Callable[[], list[str]],
    captured_logs,
    block,
    sqlstate: str,
) -> None:
    monkeypatch.setattr(decision_log_writer, "LOCK_TIMEOUT_MS", 100)
    monkeypatch.setattr(decision_log_writer, "STATEMENT_TIMEOUT_MS", 200)
    small_queue = DecisionLogQueue(1)
    writer = DecisionLogWriter(small_queue, partitioned)
    small_queue.put(decision_event("held", utc_now()))

    with block(partitioned):
        assert not writer.run_pass()
        small_queue.put(decision_event("queued", utc_now()))
        small_queue.put(decision_event("dropped", utc_now()))
        assert not writer.run_pass()

        assert [row.missed_count for row in gap_rows(partitioned)] == [1]
        assert alarms() == ["acs_decision_log_queue_full"]
        assert (
            _lines(captured_logs, "acs_decision_log_writer_failed")
            == [
                f"acs_decision_log_writer_failed: step=write_batch, error_type=OperationalError, sqlstate={sqlstate}, domain=acs"
            ]
            * 2
        )

    assert writer.run_pass()
    assert writer.run_pass()
    assert _stored(partitioned) == 2
    assert len(gap_rows(partitioned)) == 1


def test_a_batch_that_meets_a_full_pool_is_kept(
    partitioned: Engine, queue: DecisionLogQueue, alarms: Callable[[], list[str]]
) -> None:
    pool_of_one = create_engine(
        partitioned.url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.01,
        connect_args={"options": f"-c search_path={config.DEFAULT_DB_SCHEMA},public"},
    )
    writer = DecisionLogWriter(queue, pool_of_one)
    queue.put(decision_event("d-1", utc_now()))
    queue.put(decision_event("d-2", utc_now()))

    with pool_of_one.connect():
        assert not writer.run_pass()
        assert not writer.run_pass()

    assert writer.run_pass()
    assert _stored(partitioned) == 2
    assert gap_rows(partitioned) == []
    assert alarms() == []
    pool_of_one.dispose()
