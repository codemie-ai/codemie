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
from datetime import UTC, datetime, timedelta
from types import TracebackType

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from codemie_acs.repository.decision_log_event import DecisionLogEvent
from codemie_acs.repository.decision_log_partitions import ensure_partitions
from codemie_acs.repository.decision_log_store import insert_events
from codemie_acs.service.rule_revision import RULE_REVISION

POLL_LIMIT_SECONDS = 60
COVERED_TABLES = ("acs_history_event", "acs_decision_event", "acs_delegated_use_event")

INSERT_HISTORY_EVENT = text(
    "INSERT INTO acs_history_event (event_id, event_type, occurred_at, xact_id, reason_id) "
    "VALUES (:event_id, 'change.recorded', :occurred_at, pg_current_xact_id(), :note)"
)
INSERT_DIGEST = text(
    "INSERT INTO acs_history_digest (chain, snapshot, previous_digest, digest, row_count) "
    "VALUES ('acs_history_event', pg_current_snapshot(), '', 'digest-under-test', 0)"
)


def decision_event(event_id: str, occurred_at: datetime, **fields) -> DecisionLogEvent:
    return DecisionLogEvent(
        event_id=event_id,
        event_type="decision.made",
        occurred_at=occurred_at,
        table="decision",
        **{"rule_revision": RULE_REVISION, "native_verdict": "allow", **fields},
    )


def delegated_use_event(event_id: str, occurred_at: datetime, **fields) -> DecisionLogEvent:
    return DecisionLogEvent(
        event_id=event_id,
        event_type="credential.used",
        occurred_at=occurred_at,
        table="delegated_use",
        **{"rule_revision": RULE_REVISION, "execution_type": "workflow", **fields},
    )


def utc_now() -> datetime:
    return datetime.now(UTC)


def wait_until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + POLL_LIMIT_SECONDS
    while time.monotonic() < deadline and not condition():
        time.sleep(0.01)
    assert condition()


def scalar(engine: Engine, sql: str, **params):
    with engine.connect() as connection:
        return connection.execute(text(sql), params).scalar_one()


def session_rows(engine: Engine) -> list:
    with engine.connect() as connection:
        return connection.execute(
            text(
                "SELECT id, started_at, rule_revision, last_seen_at, last_flush_at, stopped_at "
                "FROM acs_writer_session ORDER BY started_at"
            )
        ).all()


def age_the_sessions(engine: Engine, by: timedelta) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE acs_writer_session SET last_seen_at = last_seen_at - :by, last_flush_at = last_flush_at - :by"
            ),
            {"by": by},
        )


def gap_rows(engine: Engine) -> list:
    with engine.connect() as connection:
        return connection.execute(
            text(
                "SELECT rule::text AS rule, subject_id, row_table, row_key, window_starts_at, window_ends_at, "
                "writer_session_id, missed_count, metric_sent_at FROM acs_evidence_gap ORDER BY alarm_at"
            )
        ).all()


def refuse_all_inserts(engine: Engine, month_of: datetime) -> str:
    partition = f"acs_decision_event_{month_of:%Y_%m}"
    with engine.begin() as connection:
        connection.execute(text(f"ALTER TABLE {partition} ADD CONSTRAINT refuse_all CHECK (false) NOT VALID"))
    return partition


def allow_inserts(engine: Engine, partition: str) -> None:
    with engine.begin() as connection:
        connection.execute(text(f"ALTER TABLE {partition} DROP CONSTRAINT refuse_all"))


def refuse_gap_rows(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE acs_evidence_gap ADD CONSTRAINT refuse_gaps CHECK (false) NOT VALID"))


def allow_gap_rows(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE acs_evidence_gap DROP CONSTRAINT refuse_gaps"))


def make_partitions(engine: Engine) -> None:
    with engine.begin() as connection:
        ensure_partitions(connection, (utc_now() - timedelta(days=1)).date())


class PartitionLock:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._connection: Connection | None = None

    def __enter__(self) -> PartitionLock:
        return self

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None
    ) -> None:
        self.release()

    def lock(self) -> None:
        self._connection = self._engine.connect()
        self._connection.execute(text(f"LOCK TABLE acs_decision_event_{utc_now():%Y_%m} IN ACCESS EXCLUSIVE MODE"))

    def release(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            connection.close()


def add_covered_row(
    connection: Connection, table: str, event_id: str, occurred_at: datetime | None = None, note: str | None = None
) -> None:
    at = occurred_at or utc_now()
    if table == "acs_history_event":
        connection.execute(INSERT_HISTORY_EVENT, {"event_id": event_id, "occurred_at": at, "note": note})
    elif table == "acs_decision_event":
        insert_events(connection, [decision_event(event_id, at, cause=note)])
    elif table == "acs_delegated_use_event":
        insert_events(connection, [delegated_use_event(event_id, at, cause=note)])
    else:
        raise ValueError(f"{table} is not covered by a digest chain")


def add_digest_row(connection: Connection) -> None:
    connection.execute(INSERT_DIGEST)


def add_one_row_to_each_history_table(engine: Engine) -> None:
    make_partitions(engine)
    with engine.begin() as connection:
        for table in COVERED_TABLES:
            add_covered_row(connection, table, f"{table}-1")
        add_digest_row(connection)
