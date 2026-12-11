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

"""Append-only storage of gateway audit rows: insert, the age-based purge and one read, the per-tool-call decision
counts of one sandbox session (``decision_counts``, for its ``gateway.summary``)."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple

from sqlalchemy import delete, func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlmodel import Session

from codemie.rest_api.models.integration_gateway_audit import IntegrationGatewayAudit
from codemie.service.integration_gateway.lanes import LaneName
from codemie.service.integration_gateway.seams import AuditRecord

# Leader-lock id of the daily purge; distinct from the other schedulers' advisory-lock ids.
INTEGRATION_GATEWAY_AUDIT_PURGE_LOCK_ID = 987654342


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def rows_for(records: Sequence[AuditRecord], lane: LaneName = LaneName.INTEGRATION) -> list[dict[str, Any]]:
    """Map records to table rows keyed by column name, all in `lane`; a record without a caller gets null caller
    columns."""
    rows: list[dict[str, Any]] = []
    for record in records:
        caller = record.caller
        principal = caller.principal if caller else None
        rows.append(
            {
                "id": record.id,
                "time": _parse_time(record.time),
                "source": record.source,
                "decision": record.decision,
                "reason": record.reason,
                "caller_kind": caller.kind if caller else None,
                "caller_iss": caller.iss if caller else None,
                "caller_sub": caller.sub if caller else None,
                "user_id": principal.user_id if principal else None,
                "project": principal.project if principal else None,
                "caller_attributes": dict(caller.attributes) if caller else {},
                "method": record.method,
                "url": record.url,
                "route": record.route,
                "request_id": record.request_id,
                "trace_id": record.trace_id,
                "approval_id": record.approval_id,
                "credential_id": record.credential_id,
                "credential_fp": record.credential_fp,
                "tool_call_id": record.tool_call_id,
                "lane": str(lane),
            }
        )
    return rows


class DecisionCount(NamedTuple):
    """Audit rows of one shape: the request's tool-call tag (None: untagged), its audited url, the row's decision,
    whether it names an approval and a credential, and how many such rows there are."""

    tool_call_id: str | None
    url: str | None
    decision: str
    gated: bool  # approval_id set
    credentialed: bool  # credential_id set
    count: int


class IntegrationGatewayAuditRepository:
    def decision_counts(  # noqa: PLR0913  # the session, the time window and the two tag filters
        self,
        session: Session,
        *,
        caller_kind: str,
        session_id: str,
        since: datetime,
        until: datetime | None = None,
        tags: Collection[str] | None = None,
    ) -> list[DecisionCount]:
        """The audit rows of one session's caller (``caller_kind``, ``caller_attributes.session``) with ``since`` <=
        time (< ``until`` when given), tagged with one of ``tags`` (None: every row, untagged ones included), counted
        by (tag, url, decision, gated, credentialed). The time bounds keep the read on the time index. PostgreSQL
        only."""
        table = IntegrationGatewayAudit.__table__
        if tags is not None and not tags:
            return []
        gated = table.c.approval_id.is_not(None)
        credentialed = table.c.credential_id.is_not(None)
        conditions = [
            table.c.time >= since,
            table.c.caller_kind == caller_kind,
            table.c.caller_attributes["session"].astext == session_id,
        ]
        if tags is not None:
            conditions.append(table.c.tool_call_id.in_(list(tags)))
        if until is not None:
            conditions.append(table.c.time < until)
        statement = (
            select(table.c.tool_call_id, table.c.url, table.c.decision, gated, credentialed, func.count())
            .where(*conditions)
            .group_by(table.c.tool_call_id, table.c.url, table.c.decision, gated, credentialed)
        )
        return [DecisionCount(*row) for row in session.execute(statement).all()]

    async def insert(
        self,
        conn: AsyncConnection,
        records: Sequence[AuditRecord],
        statement_timeout_ms: int,
        lane: LaneName = LaneName.INTEGRATION,
    ) -> None:
        """Bound the transaction's statements, then write all rows in one INSERT; the caller commits."""
        if type(statement_timeout_ms) is not int:
            raise TypeError("statement_timeout_ms must be an int")
        await conn.execute(text(f"SET LOCAL statement_timeout = {statement_timeout_ms}"))
        await conn.execute(insert(IntegrationGatewayAudit.__table__), rows_for(records, lane))

    def delete_older_than(self, cutoff: datetime, session: Session, *, lane: LaneName, limit: int | None = None) -> int:
        """Delete the lane's rows with `time` before the cutoff, at most `limit` of them when given; returns the count.
        The caller commits."""
        table = IntegrationGatewayAudit.__table__
        expired = (table.c.lane == str(lane)) & (table.c.time < cutoff)
        if limit is not None:
            # PostgreSQL has no DELETE ... LIMIT, so the batch is picked by a subquery of its own.
            expired = table.c.id.in_(select(table.c.id).where(expired).limit(limit).correlate(None))
        return session.execute(delete(table).where(expired)).rowcount
