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

"""The CodeMinion-only approval reads against a real (sqlite) database; the shared writes are
``test_conversation_decision_repository.py``'s."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import update
from sqlmodel import SQLModel

from codemie.clients.postgres import get_session
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository, shown_state
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    ApprovalKind,
    ApprovalState,
    CodeMinionsBinding,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    utcnow,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from codemie.rest_api.models.conversation_decision import ConversationDecision
from tests.codemie.codeminions_approval_rows import DECISION_TABLES, approval_row
from tests.codemie.service.codeminions.minion_clock import SKEWS, real_utcnow, skew_pod_clock

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    *DECISION_TABLES,
]


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsApprovalRepository(engine=engine)


@pytest.fixture
def sid(engine):
    sessions = CodeMinionsSessionRepository(engine=engine)
    return sessions.insert_session(user_id="u1", task="t", configuration={}, actor_name="cm-a").id


def _row(sid: str, scope_hash: str = "h1") -> ConversationDecision:
    return approval_row(
        session_id=sid, caller="authz", route="/push", kind=ApprovalKind.GIT_PUSH, scope={"a": 1}, scope_hash=scope_hash
    )


_FOREVER = timedelta(minutes=15)


def _pending(repo, sid: str, scope_hash: str = "h1") -> ConversationDecision:
    return repo.decisions.request([_row(sid, scope_hash)])[0]


def _decide(repo, approval_id: str, state=ApprovalState.APPROVED, lifetime=_FOREVER):
    return repo.decisions.decide(approval_id, state, "admin-1", lifetime=lambda row: lifetime)


def _approved(repo, sid, scope_hash="h1", decided_at=None, state=ApprovalState.APPROVED, expires_at=None):
    created = _pending(repo, sid, scope_hash)
    _decide(repo, created.id, state)
    values = {key: value for key, value in (("decided_at", decided_at), ("expires_at", expires_at)) if value}
    if values:
        with get_session(repo._engine) as db:
            db.exec(update(ConversationDecision).where(ConversationDecision.id == created.id).values(**values))
            db.commit()
    return created.id


def test_reads_of_a_pending_approval(repo, sid):
    created = _pending(repo, sid)

    assert created.id.startswith("apr-")
    assert created.state == ApprovalState.PENDING
    assert repo.get(created.id).subject == {"a": 1}
    assert repo.pending_for(sid, "h1").id == created.id
    assert repo.pending_for(sid, "other") is None
    assert repo.get("apr-missing") is None


def test_a_second_pending_request_of_the_same_scope_loses_the_index(repo, sid):
    _pending(repo, sid)
    assert repo.decisions.request([_row(sid)]) is None
    assert len(repo.list(sid).rows) == 1


def test_get_leaves_out_a_decision_of_another_kind(repo, engine):
    from codemie.rest_api.models.conversation_decision import DecisionSource

    row = _row(None)
    row.source = DecisionSource.ASSISTANT
    stored = repo.decisions.request([row])[0]

    assert repo.get(stored.id) is None


def test_list_filters_by_state(repo, sid):
    a = _pending(repo, sid, "h1")
    b = _pending(repo, sid, "h2")
    _decide(repo, a.id)

    assert [r.id for r in repo.list(sid, ApprovalState.PENDING).rows] == [b.id]
    assert [r.id for r in repo.list(sid, ApprovalState.APPROVED).rows] == [a.id]
    assert {r.id for r in repo.list(sid).rows} == {a.id, b.id}
    assert repo.list("missing").rows == []


@pytest.mark.parametrize("skew", SKEWS)
def test_list_state_filter_reads_validity_by_the_database_time(repo, sid, monkeypatch, skew):
    """AR-16: "approved" is approved and not past its expiry; "expired" also covers approved rows past it. Both are
    judged at the database time the list read returns, whatever the pod clock says."""
    live = _pending(repo, sid, "h1")
    lapsed = _pending(repo, sid, "h2")
    closed = _pending(repo, sid, "h3")
    _decide(repo, live.id, lifetime=timedelta(hours=1))
    _decide(repo, lapsed.id, lifetime=timedelta(hours=1))
    repo.close_pending(sid, "session-stopped")
    with get_session(repo._engine) as db:
        earlier = real_utcnow() - timedelta(hours=1)
        db.exec(update(ConversationDecision).where(ConversationDecision.id == lapsed.id).values(expires_at=earlier))
        db.commit()
    skew_pod_clock(monkeypatch, skew)

    approved = repo.list(sid, ApprovalState.APPROVED)
    expired = repo.list(sid, ApprovalState.EXPIRED)

    assert [r.id for r in approved.rows] == [live.id]
    assert [r.id for r in expired.rows] == [lapsed.id]
    assert [r.id for r in repo.list(sid, ApprovalState.CANCELLED).rows] == [closed.id]
    assert abs((approved.db_now - real_utcnow()).total_seconds()) < 5
    assert shown_state(expired.rows[0], expired.db_now) == ApprovalState.EXPIRED
    assert shown_state(approved.rows[0], approved.db_now) == ApprovalState.APPROVED


def test_pending_counts_per_session(repo, sid, engine):
    other = (
        CodeMinionsSessionRepository(engine=engine)
        .insert_session(user_id="u1", task="t", configuration={}, actor_name="cm-b")
        .id
    )
    _pending(repo, sid, "h1")
    _pending(repo, sid, "h2")
    _approved(repo, other, "h1")

    assert repo.pending_counts([sid, other]) == {sid: 2}
    assert repo.pending_counts([]) == {}


def test_find_usable_returns_newest_unconsumed_approved_before_its_expiry(repo, sid):
    now = utcnow()
    _approved(repo, sid, decided_at=now - timedelta(hours=2), expires_at=now - timedelta(hours=1))
    _approved(repo, sid, state=ApprovalState.DENIED, decided_at=now - timedelta(minutes=1))
    consumed = _approved(repo, sid, decided_at=now - timedelta(minutes=2))
    assert repo.decisions.consume(consumed, "req-0", session_id=sid)
    _approved(repo, sid, decided_at=now - timedelta(minutes=5))
    newest = _approved(repo, sid, decided_at=now - timedelta(minutes=3))

    found = repo.find_usable(sid, "h1")

    assert found.rows.id == newest
    assert abs((found.db_now - real_utcnow()).total_seconds()) < 5


def test_find_usable_is_none_without_a_valid_approved_row(repo, sid):
    _approved(repo, sid, scope_hash="other")
    _approved(repo, sid, expires_at=utcnow() - timedelta(hours=1))

    assert repo.find_usable(sid, "h1").rows is None


def test_close_pending_cancels_only_pending_rows_and_is_idempotent(repo, sid):
    pending = _pending(repo, sid, "h1").id
    approved = _approved(repo, sid, scope_hash="h2")

    assert repo.close_pending(sid, "session-stopped") == 1
    assert repo.close_pending(sid, "session-stopped") == 0

    row = repo.get(pending)
    assert (row.state, row.decided_by, row.expires_at) == (ApprovalState.CANCELLED, "session-stopped", None)
    assert row.decided_at is not None
    assert repo.get(approved).state == ApprovalState.APPROVED


def test_find_usable_and_consume_never_cross_sessions(repo, sid, engine):
    other = (
        CodeMinionsSessionRepository(engine=engine)
        .insert_session(user_id="u1", task="t", configuration={}, actor_name="cm-b")
        .id
    )
    approval_id = _approved(repo, sid)

    assert repo.find_usable(other, "h1").rows is None
    assert repo.decisions.consume(approval_id, "req-b", session_id=other) is False

    row = repo.get(approval_id)
    assert row.state == ApprovalState.APPROVED
    assert row.consumed_at is None


def test_by_ids_returns_session_rows_only(repo, sid, engine):
    other = (
        CodeMinionsSessionRepository(engine=engine)
        .insert_session(user_id="u1", task="t", configuration={}, actor_name="cm-c")
        .id
    )
    mine = _pending(repo, sid, "h1")
    theirs = _pending(repo, other, "h1")

    assert set(repo.by_ids(sid, [mine.id, theirs.id, "apr-missing"])) == {mine.id}
    assert repo.by_ids(sid, [mine.id])[mine.id].subject == {"a": 1}
    assert repo.by_ids(sid, []) == {}
