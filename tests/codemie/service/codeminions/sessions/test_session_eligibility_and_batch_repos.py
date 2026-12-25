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

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from sqlmodel import Session, SQLModel, select

from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    BINDING_KIND_SESSION,
    CodeMinionsBinding,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionState,
    utcnow,
)
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionSource, DecisionState
from codemie.service.codeminions.sessions import session_eligibility as elig
from tests.codemie.codeminions_approval_rows import DECISION_TABLES
from tests.codemie.sqlite_harness import constrained_sqlite_engine


@pytest.fixture()
def engine():
    eng = constrained_sqlite_engine()
    SQLModel.metadata.create_all(
        eng,
        tables=[
            CodeMinionsSession.__table__,
            CodeMinionsSessionSnapshot.__table__,
            CodeMinionsBinding.__table__,
            *DECISION_TABLES,
        ],
    )
    yield eng
    eng.dispose()


def test_failed_session_with_open_binding_is_eligible_for_stop_and_revoke(engine):
    repo = CodeMinionsSessionRepository(engine=engine)
    now = utcnow()

    assert elig.is_shutdown_confirmed(SessionState.FAILED.value, True) is False
    assert elig.can_stop_session(SessionState.FAILED.value, False, True) is True
    assert elig.can_revoke_session(SessionState.FAILED.value, False, True, now=now) is True
    assert elig.can_revoke_session(SessionState.FAILED.value, True, True, now=now) is True

    assert elig.is_shutdown_confirmed(SessionState.FAILED.value, False) is True
    assert elig.can_stop_session(SessionState.FAILED.value, False, False) is False
    assert elig.can_revoke_session(SessionState.FAILED.value, False, False, now=now) is False

    # Verify SQL expressions match Python predicates and filter kind == BINDING_KIND_SESSION
    s_failed_open = repo.insert_session(user_id="u1", task="t", configuration={})
    s_failed_other_kind = repo.insert_session(user_id="u1", task="t", configuration={})
    with Session(engine) as db:
        for sid in (s_failed_open.id, s_failed_other_kind.id):
            row = db.get(CodeMinionsSession, sid)
            row.state = SessionState.FAILED.value
            db.add(row)
        db.add(CodeMinionsBinding(session_id=s_failed_open.id, actor_name="a-open", kind=BINDING_KIND_SESSION))
        db.add(CodeMinionsBinding(session_id=s_failed_other_kind.id, actor_name="a-other", kind="sidecar"))
        db.commit()

        assert repo.open_session_binding_ids([s_failed_open.id, s_failed_other_kind.id], db=db) == {s_failed_open.id}
        stop_ids = set(db.exec(select(CodeMinionsSession.id).where(elig.eligible_for_stop_expr())).all())
        revoke_ids = set(db.exec(select(CodeMinionsSession.id).where(elig.eligible_for_revoke_expr(now))).all())

    assert stop_ids == {s_failed_open.id}
    assert revoke_ids == {s_failed_open.id}


def test_revoke_many_and_close_pending_many_batch_update(engine):
    repo = CodeMinionsSessionRepository(engine=engine)
    approvals = CodeMinionsApprovalRepository(engine=engine)

    s1 = repo.insert_session(user_id="u1", task="t1", configuration={})
    s2 = repo.insert_session(user_id="u1", task="t2", configuration={})
    with Session(engine) as db:
        db.add(
            ConversationDecision(
                group_id="g1",
                source=DecisionSource.CODEMINION,
                session_id=s1.id,
                action="git_push",
                state=DecisionState.PENDING,
                subject={},
                subject_key="k1",
                expires_at=utcnow() + timedelta(hours=1),
            )
        )
        db.commit()

    revoked_count = repo.revoke_many([s1.id, s2.id])
    assert revoked_count == 2
    assert repo.revoke_many([s1.id, s2.id]) == 0
    assert repo.get(s1.id).revoked is True
    assert repo.get(s2.id).revoked is True

    closed_count = approvals.close_pending_many([s1.id, s2.id], decided_by="session-revoked")
    assert closed_count == 1
    assert approvals.close_pending_many([s1.id, s2.id], decided_by="session-revoked") == 0


def test_close_pending_many_wakes_decision_feeds_before_commit(engine, monkeypatch):
    import codemie.repository.codeminions_approval_repository as approval_repo_mod
    from codemie.repository.conversation_decision_repository import mark_changed as real_mark_changed

    repo = CodeMinionsSessionRepository(engine=engine)
    approvals = CodeMinionsApprovalRepository(engine=engine)

    s1 = repo.insert_session(user_id="u1", task="t1", configuration={})
    s2 = repo.insert_session(user_id="u1", task="t2", configuration={})
    with Session(engine) as db:
        d1 = ConversationDecision(
            group_id="g1",
            source=DecisionSource.CODEMINION,
            session_id=s1.id,
            action="git_push",
            state=DecisionState.PENDING,
            subject={},
            subject_key="k1",
            expires_at=utcnow() + timedelta(hours=1),
        )
        d2 = ConversationDecision(
            group_id="g2",
            source=DecisionSource.CODEMINION,
            session_id=s2.id,
            action="git_push",
            state=DecisionState.PENDING,
            subject={},
            subject_key="k2",
            expires_at=utcnow() + timedelta(hours=1),
        )
        db.add(d1)
        db.add(d2)
        db.commit()
        expected_ids = {d1.id, d2.id}

    observed: list[tuple[bool, set[str]]] = []

    def _spy_mark_changed(db, rows):
        rows_list = list(rows)
        observed.append((db.in_transaction(), {r.id for r in rows_list}))
        real_mark_changed(db, rows_list)

    monkeypatch.setattr(approval_repo_mod, "mark_changed", _spy_mark_changed, raising=False)

    closed_count = approvals.close_pending_many([s1.id, s2.id], decided_by="session-revoked")
    assert closed_count == 2
    assert len(observed) == 1
    in_tx, marked_ids = observed[0]
    assert in_tx is True
    assert marked_ids == expected_ids


def test_admin_action_modules_split_and_do_not_access_private_session_service_internals():
    from codemie.service.codeminions.sessions import admin_bulk_actions, admin_single_actions

    for mod in (admin_single_actions, admin_bulk_actions):
        src = Path(mod.__file__).read_text()
        assert "_snapshots.settle" not in src
        assert "_delete_and_stop" not in src
        assert "_delete_stopped_open_binding" not in src
