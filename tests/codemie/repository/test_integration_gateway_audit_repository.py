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

"""The gateway audit repository: record-to-row mapping, the insert statements and the age-based purge."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, SQLModel

from codemie.repository.integration_gateway_audit_repository import IntegrationGatewayAuditRepository, rows_for
from codemie.rest_api.models.integration_gateway_audit import IntegrationGatewayAudit
from codemie.service.integration_gateway.callers import Principal
from codemie.service.integration_gateway.lanes import LaneName
from codemie.service.integration_gateway.seams import AuditCaller, AuditRecord
from tests.codemie.sqlite_harness import constrained_sqlite_engine

COLUMNS = {
    "id", "time", "source", "decision", "reason", "caller_kind", "caller_iss", "caller_sub", "user_id", "project",
    "caller_attributes", "method", "url", "route", "request_id", "trace_id", "approval_id", "credential_id",
    "credential_fp", "tool_call_id", "lane",
}  # fmt: skip


def _release() -> AuditRecord:
    caller = AuditCaller("sandbox", "iss-1", "sub-1", Principal("u-1", "proj"), {"session_id": "s-1"})
    return AuditRecord(
        "a-1", "2026-11-19T10:00:00Z", "platform", caller, "GET", "https://h/p", "r", "req-1", "tr-1", "release",
        credential_id="cred-1", credential_fp="fp-1", tool_call_id="tc-1",
    )  # fmt: skip


def _deny() -> AuditRecord:
    return AuditRecord("a-2", "2026-11-19T10:00:01+00:00", "authz", None, None, None, None, None, None, "deny", "bad")


def test_rows_for_maps_record_to_columns():
    release, deny = rows_for([_release(), _deny()])

    assert set(release) == COLUMNS == set(deny)
    assert release["time"] == datetime(2026, 11, 19, 10, 0, tzinfo=UTC)
    assert release["caller_attributes"] == {"session_id": "s-1"}
    assert (release["caller_kind"], release["user_id"], release["project"]) == ("sandbox", "u-1", "proj")
    assert (release["credential_id"], release["credential_fp"]) == ("cred-1", "fp-1")
    assert deny["time"].tzinfo is not None
    assert deny["caller_attributes"] == {}
    for column in ("caller_kind", "caller_iss", "caller_sub", "user_id", "project"):
        assert deny[column] is None
    assert deny["reason"] == "bad"
    assert (release["tool_call_id"], deny["tool_call_id"]) == ("tc-1", None)
    assert (release["lane"], deny["lane"]) == ("integration", "integration")


def test_rows_for_puts_every_row_in_the_given_lane():
    assert [r["lane"] for r in rows_for([_release(), _deny()], lane=LaneName.FAST)] == ["fast", "fast"]


def test_public_methods_are_insert_delete_older_than_and_one_read():
    """Append-only: no method changes a stored row; the one read counts a session's decisions (gateway.summary)."""
    public = {n for n in vars(IntegrationGatewayAuditRepository) if not n.startswith("_")}
    assert public == {"insert", "delete_older_than", "decision_counts"}


NOW = datetime(2026, 11, 19, tzinfo=UTC)


@pytest.fixture
def session():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=[IntegrationGatewayAudit.__table__])
    with Session(engine) as session:
        yield session
    engine.dispose()


def _store(session: Session, row_id: str, age_days: int, lane: LaneName = LaneName.INTEGRATION) -> None:
    time = NOW - timedelta(days=age_days)
    session.add(IntegrationGatewayAudit(id=row_id, time=time, source="authz", decision="deny", lane=lane))
    session.commit()


def _ids(session: Session) -> set[str]:
    return {row.id for row in session.query(IntegrationGatewayAudit).all()}


@pytest.mark.parametrize(("lane", "kept"), [(LaneName.INTEGRATION, "fast"), (LaneName.FAST, "integration")])
def test_delete_older_than_removes_only_older_rows_of_the_lane(session, lane, kept):
    for each in LaneName:
        _store(session, f"{each}-old", 10, each)
        _store(session, f"{each}-new", 1, each)

    deleted = IntegrationGatewayAuditRepository().delete_older_than(NOW - timedelta(days=5), session, lane=lane)
    session.commit()

    assert deleted == 1
    assert _ids(session) == {f"{lane}-new", f"{kept}-old", f"{kept}-new"}


def test_delete_older_than_with_a_limit_removes_at_most_that_many_rows(session):
    for i in range(3):
        _store(session, f"old-{i}", 10, LaneName.FAST)
    _store(session, "new", 1, LaneName.FAST)
    _store(session, "other", 10)
    repository = IntegrationGatewayAuditRepository()
    cutoff = NOW - timedelta(days=5)

    deleted = []
    for _ in range(3):
        deleted.append(repository.delete_older_than(cutoff, session, lane=LaneName.FAST, limit=2))
        session.commit()

    assert deleted == [2, 1, 0]
    assert _ids(session) == {"new", "other"}


class _FakeConnection:
    def __init__(self):
        self.statements = []

    async def execute(self, statement, parameters=None):
        self.statements.append((statement, parameters))


def test_insert_sets_local_timeout_then_one_multi_row_insert():
    conn = _FakeConnection()
    asyncio.run(IntegrationGatewayAuditRepository().insert(conn, [_release(), _deny()], 1500))

    assert len(conn.statements) == 2
    assert str(conn.statements[0][0]) == "SET LOCAL statement_timeout = 1500"
    insert, parameters = conn.statements[1]
    assert "INSERT INTO integration_gateway_audit" in str(insert)
    assert [p["id"] for p in parameters] == ["a-1", "a-2"]
    assert [p["lane"] for p in parameters] == ["integration", "integration"]


def test_insert_writes_the_given_lane():
    conn = _FakeConnection()
    asyncio.run(IntegrationGatewayAuditRepository().insert(conn, [_release(), _deny()], 1500, lane=LaneName.FAST))

    _insert, parameters = conn.statements[1]
    assert [p["lane"] for p in parameters] == ["fast", "fast"]


def test_insert_rejects_non_int_timeout():
    with pytest.raises(TypeError):
        asyncio.run(IntegrationGatewayAuditRepository().insert(_FakeConnection(), [_deny()], "1; DROP"))  # type: ignore[arg-type]
