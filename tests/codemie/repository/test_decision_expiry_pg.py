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

"""Decision expiry on a real PostgreSQL clock, with the pod clock a day off (AC7).

Rows expire two seconds either side of ``timezone('UTC', now())``; every read and write that judges or stamps expiry
must split them by the database's time, never the pod's. Each test runs in a throwaway schema holding the stub
``conversations`` table and ``conversation_decisions``. Needs
``HOSTED_TEST_DATABASE_URL``.
"""

from __future__ import annotations

import os
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, text

from codemie.repository.conversation_decision_repository import ConversationDecisionRepository, is_open
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionState
from codemie.service.conversation import decisions
from codemie.service.conversation.decisions import DecisionService
from tests.codemie.decision_rows import DECISION_TABLES, PAUSE_TABLE_SQL
from tests.codemie.decision_clock import SKEWS, skew_pod_clock

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

CONVERSATION = SimpleNamespace(id="c-1", user_id="u-1")
OWNER = SimpleNamespace(id="u-1")
# Not the assistant: its rows count only under a pause, and expiry is judged the same for every source.
REQUESTER = "requester"


class _Hooks:
    display_name = "Requester"

    def enabled(self) -> bool:
        return True

    def on_group_complete(self, db, group):  # noqa: ARG002
        return None


@pytest.fixture
def engine(monkeypatch):
    schema = f"expiry_{uuid.uuid4().hex[:12]}"
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])

    @event.listens_for(engine, "connect")
    def _search_path(dbapi_connection, _record):
        with dbapi_connection.cursor() as cursor:
            cursor.execute(f"SET search_path TO {schema}")

    with engine.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
        conn.execute(text(f"SET search_path TO {schema}"))
        for table in DECISION_TABLES:
            table.create(conn)
        conn.execute(text(PAUSE_TABLE_SQL))
        conn.execute(text("INSERT INTO conversations (id) VALUES ('c-1')"))
    hooks = _Hooks()
    monkeypatch.setattr(decisions, "_HOOKS", {REQUESTER: hooks})
    yield engine
    with engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    engine.dispose()


@pytest.fixture
def repo(engine):
    return ConversationDecisionRepository(engine=engine)


def _call(key: str) -> ConversationDecision:
    return ConversationDecision(
        conversation_id="c-1",
        group_id=key,
        source=REQUESTER,
        action="write_file",
        subject={"path": key},
        subject_key=key,
    )


def _expire(engine, decision_id: str, seconds: int) -> None:
    """The row expires ``seconds`` from the database's now (negative: in the past)."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE conversation_decisions SET expires_at = timezone('UTC', now()) + make_interval(secs => :s) "
                "WHERE id = :id"
            ),
            {"s": seconds, "id": decision_id},
        )


def _approved_pair(engine, repo, rows):
    """Approve two requested rows; the first expires 2 s after the database's now, the second 2 s before it."""
    ahead, past = repo.request(rows)
    for row in (ahead, past):
        repo.decide(row.id, DecisionState.APPROVED, "u")
    _expire(engine, ahead.id, 2)
    _expire(engine, past.id, -2)
    return ahead, past


def _db_now(engine):
    with engine.connect() as conn:
        return conn.execute(text("SELECT timezone('UTC', now())")).scalar_one()


@pytest.mark.parametrize("skew", SKEWS)
def test_consume_and_the_open_set_split_at_the_database_clock(engine, repo, monkeypatch, skew):
    ahead, past = _approved_pair(engine, repo, [_call("t1"), _call("t2")])
    skew_pod_clock(monkeypatch, skew)

    read = repo.open_for("c-1")
    found = repo.by_ids([ahead.id, past.id])

    assert [row.id for row in read.rows] == [ahead.id]
    assert is_open(found.rows[ahead.id], found.db_now) is True
    assert is_open(found.rows[past.id], found.db_now) is False
    assert repo.consume(past.id, "req") is False
    assert repo.consume(ahead.id, "req") is True


@pytest.mark.parametrize("skew", SKEWS)
def test_the_decision_service_splits_open_and_closed_at_the_database_clock(engine, repo, monkeypatch, skew):
    ahead, past = _approved_pair(engine, repo, [_call("t1"), _call("t2")])
    service = DecisionService(repository=lambda: repo, owner_of=lambda _: OWNER.id, assistant_name=lambda _: None)
    skew_pod_clock(monkeypatch, skew)

    opened = service.open_items(CONVERSATION, OWNER)
    closed = service.closed_since(CONVERSATION, OWNER, {past.id}, db_now=opened.db_now)

    assert [(item.item_id, item.state) for item in opened.items] == [(ahead.id, "approved")]
    assert [(item.item_id, item.state) for item in closed] == [(past.id, "expired")]


@pytest.mark.parametrize("skew", SKEWS)
def test_decide_stamps_the_database_time(engine, repo, monkeypatch, skew):
    [row] = repo.request([_call("t1")])
    skew_pod_clock(monkeypatch, skew)

    decided = repo.decide(row.id, DecisionState.APPROVED, "u", lifetime=lambda _row: timedelta(minutes=5))
    now = _db_now(engine)

    assert abs((now - decided.row.decided_at).total_seconds()) < 1
    assert decided.row.expires_at == decided.row.decided_at + timedelta(minutes=5)


def test_an_approval_past_its_database_expiry_decided_again_is_expired(engine, repo, monkeypatch):
    """The pod clock is a day behind, so by the pod the approval would still be valid; the database says it lapsed."""
    [row] = repo.request([_call("t1")])
    repo.decide(row.id, DecisionState.APPROVED, "u")
    _expire(engine, row.id, -2)
    service = DecisionService(
        repository=lambda: repo,
        owner_of=lambda _: OWNER.id,
        assistant_name=lambda _: None,
        pause_group=lambda _: row.group_id,  # the item is of the conversation's current pause
    )
    skew_pod_clock(monkeypatch, -timedelta(days=1))

    again = service.decide(service.resolve(row.id), "allow", "u")

    assert again.item.state == "expired"
