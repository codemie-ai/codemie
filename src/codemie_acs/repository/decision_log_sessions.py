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

from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import func, select, update
from sqlalchemy.engine import Connection

from codemie_acs.models import acs_evidence_gap, acs_writer_session
from codemie_acs.vocabulary import EvidenceGapRule


class DeadSession(NamedTuple):
    session_id: str
    gap_starts_at: datetime
    gap_ends_at: datetime


class OpenGapRow(NamedTuple):
    gap_id: str
    row_table: str | None
    row_key: str | None


def close_dead_sessions(connection: Connection, staleness: timedelta) -> list[DeadSession]:
    session = acs_writer_session.c
    rows = connection.execute(
        update(acs_writer_session)
        .where(session.stopped_at.is_(None), session.last_seen_at < func.clock_timestamp() - staleness)
        .values(stopped_at=func.clock_timestamp())
        .returning(session.id, session.last_flush_at, func.greatest(session.last_flush_at, session.stopped_at))
    )
    return [DeadSession(*row) for row in rows]


def open_unalarmed_gap_rows(connection: Connection) -> list[OpenGapRow]:
    rows = connection.execute(
        select(acs_evidence_gap.c.id, acs_evidence_gap.c.row_table, acs_evidence_gap.c.row_key)
        .where(
            acs_evidence_gap.c.rule == EvidenceGapRule.GAP_RULE,
            acs_evidence_gap.c.window_ends_at.is_(None),
            acs_evidence_gap.c.metric_sent_at.is_(None),
        )
        .order_by(acs_evidence_gap.c.alarm_at, acs_evidence_gap.c.id)
        .with_for_update(skip_locked=True)
    )
    return [OpenGapRow(row.id, row.row_table, row.row_key) for row in rows]


def mark_alarmed(connection: Connection, gap_ids: list[str]) -> None:
    if not gap_ids:
        return
    connection.execute(
        update(acs_evidence_gap).where(acs_evidence_gap.c.id.in_(gap_ids)).values(metric_sent_at=func.now())
    )
