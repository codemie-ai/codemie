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

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from codemie.clients.postgres import PostgresClient
from codemie.configs import config
from codemie_acs.repository import history_digest
from codemie_acs.service.background_jobs import jobs, run_job
from codemie_acs.service.history_digest import history_digest_job, verify_digest
from tests.codemie_acs.evidence_rows import COVERED_TABLES, add_covered_row, make_partitions

LINE_PREFIX = "acs_history_digest: "
FAILURE_PREFIX = "acs_history_digest_failed: "
JOB_NAME = "history_digest"
DIGESTS = text(
    "SELECT digest_id, chain, snapshot::text AS snapshot, previous_digest, digest, row_count "
    "FROM acs_history_digest ORDER BY digest_id"
)


def _run() -> None:
    history_digest_job(PostgresClient.get_engine(), timedelta(0))


def _digests(engine: Engine, chain: str | None = None) -> list:
    with engine.connect() as connection:
        return [row for row in connection.execute(DIGESTS) if chain in (None, row.chain)]


def _add(engine: Engine, table: str, event_id: str, note: str | None = None) -> None:
    with engine.begin() as connection:
        add_covered_row(connection, table, event_id, note=note)


@contextmanager
def _reject_trigger_off(engine: Engine, table: str) -> Iterator[None]:
    trigger = f"{table}_reject_change"
    with engine.begin() as connection:
        connection.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER {trigger}"))
    try:
        yield
    finally:
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE {table} ENABLE ALWAYS TRIGGER {trigger}"))


def _execute(engine: Engine, statement) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement) if isinstance(statement, str) else statement)


def _change_a_row(engine: Engine, event_id: str) -> None:
    with _reject_trigger_off(engine, "acs_history_event"):
        _execute(engine, f"UPDATE acs_history_event SET reason_id = 'changed' WHERE event_id = '{event_id}'")


def _delete_a_row(engine: Engine, event_id: str) -> None:
    with _reject_trigger_off(engine, "acs_history_event"):
        _execute(engine, f"DELETE FROM acs_history_event WHERE event_id = '{event_id}'")


def test_digest_covers_rows_of_every_read_batch_by_time_and_byte_order_of_id_as_fixed_json_lines(
    sync_engine: Engine, monkeypatch
) -> None:
    monkeypatch.setattr(history_digest, "READ_BATCH", 3)
    later = datetime(2026, 12, 1, 10, 0, 0, 123456, tzinfo=UTC)
    earlier = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    with sync_engine.begin() as connection:
        for event_id, occurred_at in (("b", later), ("B", later), ("a", later), ("z", earlier)):
            add_covered_row(connection, "acs_history_event", event_id, occurred_at)

    _run()

    [stored] = _digests(sync_engine, "acs_history_event")
    with sync_engine.connect() as connection:
        xact_id = connection.execute(text("SELECT DISTINCT xact_id::text FROM acs_history_event")).scalar_one()
    lines = [
        f'{{"xact_id": "{xact_id}", "event_id": "{event_id}", "event_type": "change.recorded", '
        f'"occurred_at": "{occurred_at}"}}\n'
        for event_id, occurred_at in (
            ("z", "2026-12-01T09:00:00+00:00"),
            ("B", "2026-12-01T10:00:00.123456+00:00"),
            ("a", "2026-12-01T10:00:00.123456+00:00"),
            ("b", "2026-12-01T10:00:00.123456+00:00"),
        )
    ]
    expected = f"acs_history_event\n\n{stored.snapshot}\n" + "".join(lines)
    assert stored.row_count == 4
    assert stored.digest == sha256(expected.encode()).hexdigest()


def _digest_lines(records) -> list[str]:
    return [record.message for record in records if record.message.startswith(LINE_PREFIX)]


def test_each_table_has_its_own_chain_with_a_stored_and_logged_digest_for_an_empty_window_too(
    sync_engine: Engine, captured_logs
) -> None:
    make_partitions(sync_engine)
    _run()
    for table in COVERED_TABLES:
        _add(sync_engine, table, f"{table}-1")
    _run()
    _run()

    rows = _digests(sync_engine)
    assert [row.chain for row in rows] == list(COVERED_TABLES) * 3
    for row in rows[: len(COVERED_TABLES)]:
        assert row.digest == sha256(f"{row.chain}\n\n{row.snapshot}\n".encode()).hexdigest(), row.chain
    for chain in COVERED_TABLES:
        first, second, third = [row for row in rows if row.chain == chain]
        assert [first.previous_digest, second.previous_digest, third.previous_digest] == [
            "",
            first.digest,
            second.digest,
        ], chain
        assert [first.row_count, second.row_count, third.row_count] == [0, 1, 0], chain
    assert _digest_lines(captured_logs) == [
        f"{LINE_PREFIX}chain={row.chain}, digest={row.digest}, previous={row.previous_digest or 'none'}, "
        f"rows={row.row_count}, snapshot={row.snapshot}, domain=acs"
        for row in rows
    ]


def test_row_of_an_open_transaction_is_in_the_next_digest_only(sync_engine: Engine) -> None:
    chains = ("acs_history_event", "acs_decision_event")
    make_partitions(sync_engine)
    with sync_engine.connect() as open_writer, sync_engine.connect() as rolled_back_writer:
        open_transaction = open_writer.begin()
        rolled_back = rolled_back_writer.begin()
        for chain in chains:
            add_covered_row(open_writer, chain, "open")
            add_covered_row(rolled_back_writer, chain, "rolled-back")
            _add(sync_engine, chain, "committed")
        rolled_back.rollback()

        _run()
        open_transaction.commit()
    _run()
    _run()

    for chain in chains:
        digests = _digests(sync_engine, chain)
        assert [row.row_count for row in digests] == [1, 1, 0], chain
        assert all(verify_digest(PostgresClient.get_engine(), row.digest_id).matches for row in digests), chain


def test_changed_and_deleted_covered_rows_are_found_and_the_chain_goes_on(sync_engine: Engine) -> None:
    for run, tamper in enumerate((_change_a_row, _delete_a_row), start=1):
        _add(sync_engine, "acs_history_event", f"first-{run}")
        _add(sync_engine, "acs_history_event", f"second-{run}")
        _run()
        covering = _digests(sync_engine, "acs_history_event")[-1]
        tamper(sync_engine, f"second-{run}")

        check = verify_digest(PostgresClient.get_engine(), covering.digest_id)
        _run()

        assert check.stored == covering.digest, tamper.__name__
        assert check.recomputed != covering.digest, tamper.__name__
        assert check.matches is False, tamper.__name__
        assert _digests(sync_engine, "acs_history_event")[-1].previous_digest == covering.digest, tamper.__name__


def test_missing_previous_digest_is_a_mismatch(sync_engine: Engine) -> None:
    _run()
    _run()
    first, second = _digests(sync_engine, "acs_history_event")
    with _reject_trigger_off(sync_engine, "acs_history_digest"):
        _execute(sync_engine, f"DELETE FROM acs_history_digest WHERE digest_id = {first.digest_id}")

    check = verify_digest(PostgresClient.get_engine(), second.digest_id)

    assert (check.stored, check.recomputed, check.matches) == (second.digest, None, False)


@pytest.fixture
def engine_with_other_session_settings(sync_engine: Engine) -> Iterator[Engine]:
    engine = create_engine(
        sync_engine.url,
        connect_args={
            "options": f"-c search_path={config.DEFAULT_DB_SCHEMA},public -c TimeZone=Asia/Tokyo -c DateStyle=German"
        },
    )
    yield engine
    engine.dispose()


def test_recomputed_value_ignores_session_settings_and_a_later_nullable_column(
    sync_engine: Engine, engine_with_other_session_settings: Engine
) -> None:
    _add(sync_engine, "acs_history_event", "first", note="first line\nsecond line, Zürich, Київ")
    _run()
    [stored] = _digests(sync_engine, "acs_history_event")

    before = verify_digest(engine_with_other_session_settings, stored.digest_id)
    _execute(sync_engine, "ALTER TABLE acs_history_event ADD COLUMN added_later text")
    after = verify_digest(engine_with_other_session_settings, stored.digest_id)

    assert stored.row_count == 1
    assert before.matches is True
    assert after.matches is True


def _run_the_scheduled_digest() -> None:
    [job] = [job for job in jobs() if job.name == JOB_NAME]
    run_job(job, PostgresClient.get_engine())


def test_failing_chains_are_logged_and_do_not_stop_the_others_and_the_next_scheduled_run_works(
    sync_engine: Engine, captured_logs
) -> None:
    _execute(sync_engine, "ALTER TABLE acs_history_event RENAME COLUMN xact_id TO taken_away")
    _execute(sync_engine, "ALTER TABLE acs_decision_event RENAME COLUMN writer_xact_id TO taken_away")

    _run_the_scheduled_digest()

    messages = [record.message for record in captured_logs]
    assert [message for message in messages if message.startswith(FAILURE_PREFIX)] == [
        f"{FAILURE_PREFIX}chain={chain}, error_type=ProgrammingError, sqlstate=42703, domain=acs"
        for chain in ("acs_history_event", "acs_decision_event")
    ]
    assert "acs_job_failed: job=history_digest, error_type=ProgrammingError, sqlstate=42703, domain=acs" in messages
    assert [row.chain for row in _digests(sync_engine)] == ["acs_delegated_use_event"]

    _execute(sync_engine, "ALTER TABLE acs_history_event RENAME COLUMN taken_away TO xact_id")
    _execute(sync_engine, "ALTER TABLE acs_decision_event RENAME COLUMN taken_away TO writer_xact_id")
    _run_the_scheduled_digest()

    assert _digest_counts(sync_engine) == dict.fromkeys(COVERED_TABLES, 1)


def _age_the_digests(engine: Engine, chain: str, minutes: int) -> None:
    with _reject_trigger_off(engine, "acs_history_digest"):
        _execute(
            engine,
            f"UPDATE acs_history_digest SET created_at = clock_timestamp() - interval '{minutes} minutes' "
            f"WHERE chain = '{chain}'",
        )


def _digest_counts(engine: Engine) -> dict[str, int]:
    return {chain: len(_digests(engine, chain)) for chain in COVERED_TABLES}


def test_scheduled_run_skips_only_a_chain_with_a_last_digest_between_now_and_the_interval_ago(
    sync_engine: Engine,
) -> None:
    _run_the_scheduled_digest()

    for age_minutes, stored in ((50, 1), (57, 2), (-1440, 3)):
        _age_the_digests(sync_engine, "acs_history_event", age_minutes)
        _run_the_scheduled_digest()

        assert _digest_counts(sync_engine) == {
            **dict.fromkeys(COVERED_TABLES, 1),
            "acs_history_event": stored,
        }, age_minutes
