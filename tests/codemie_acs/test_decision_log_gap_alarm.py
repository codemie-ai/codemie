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

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.engine import Engine

from codemie_acs.repository import decision_log_store
from codemie_acs.service.background_jobs import gap_job
from tests.codemie_acs.capture import Logged
from tests.codemie_acs.evidence_rows import gap_rows, scalar, utc_now

REVISION = "revision-under-test"
ALARM_NAME = "acs_evidence_gap_open"


def _gap_rule_row(engine: Engine, key: str, ends_at: datetime | None = None) -> str:
    with engine.begin() as connection:
        return connection.execute(
            text(
                "INSERT INTO acs_evidence_gap (rule, row_table, row_key, window_starts_at, window_ends_at, alarm_at) "
                "VALUES ('GAP_RULE', 'acs_member', :key, :at, :ends_at, :at) RETURNING id"
            ),
            {"key": key, "at": utc_now(), "ends_at": ends_at},
        ).scalar_one()


def _writer_row(engine: Engine) -> None:
    now = utc_now()
    with engine.begin() as connection:
        session_id = decision_log_store.insert_session(connection, REVISION, now)
        decision_log_store.insert_gap_row(connection, session_id, now - timedelta(minutes=2), now, count=None)


def _mark_of(engine: Engine, gap_id: str) -> datetime | None:
    return scalar(engine, f"SELECT metric_sent_at FROM acs_evidence_gap WHERE id = '{gap_id}'")


def _alarm_lines(records: Sequence[Logged]) -> list[str]:
    return [record.message for record in records if record.message.startswith(f"{ALARM_NAME}:")]


def _line_of(gap_id: str, key: str) -> str:
    return f"{ALARM_NAME}: gap_id={gap_id}, table=acs_member, key={key}, domain=acs"


def test_each_new_open_row_of_the_gap_rule_alarms_once_and_closed_and_writer_rows_never(
    sync_engine: Engine, alarms: Callable[[], list[str]], captured_logs
) -> None:
    first = _gap_rule_row(sync_engine, "member-1")
    second = _gap_rule_row(sync_engine, "member-2")
    closed = _gap_rule_row(sync_engine, "member-closed", ends_at=utc_now())
    _writer_row(sync_engine)

    gap_job(sync_engine)

    assert alarms() == [ALARM_NAME] * 2
    assert _alarm_lines(captured_logs) == [_line_of(first, "member-1"), _line_of(second, "member-2")]
    marks = {gap_id: _mark_of(sync_engine, gap_id) for gap_id in (first, second)}
    assert None not in marks.values()

    gap_job(sync_engine)

    assert alarms() == [ALARM_NAME] * 2

    third = _gap_rule_row(sync_engine, "member-3")
    gap_job(sync_engine)

    assert _alarm_lines(captured_logs)[2:] == [_line_of(third, "member-3")]
    assert alarms() == [ALARM_NAME] * 3
    assert {gap_id: _mark_of(sync_engine, gap_id) for gap_id in marks} == marks
    assert _mark_of(sync_engine, closed) is None
    assert [row.metric_sent_at for row in gap_rows(sync_engine) if row.rule == "DECISION_LOG_WRITER"] == [None]
