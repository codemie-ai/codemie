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

"""CodeMinion approvals through the conversation's one decision path, over real (sqlite) rows: the spec Part 3 state
table, the open set, ``access`` from the kind, the turn an approval was asked in, and decide with the CodeMinion hooks
(the event, the expiry, the follow-up and the refusal of an ended session; AC16)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel, select

from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    ApprovalKind,
    ApprovalState,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionState,
    utcnow,
)
from codemie.rest_api.models.conversation_decision import ConversationDecision
from codemie.service.codeminions import feature
from codemie.service.codeminions.approvals import ApprovalService
from codemie.service.codeminions_chat import registration
from codemie.service.codeminions_chat.feed_minion_decisions import MINION_DECISIONS, MinionDecisionHooks
from codemie.service.codeminions_chat.no_decisions import NoDecisions
from codemie.service.codeminions_chat.turn_sender import MinionTurnSender
from codemie.service.conversation import decisions
from codemie.service.conversation.decisions import DecisionContext, DecisionNotPending, DecisionService, item_state
from tests.codemie.codeminions_approval_rows import DECISION_TABLES, approval_row
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    *DECISION_TABLES,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
]
_CONVERSATION = SimpleNamespace(id="c-1", user_id="u-1")
_OWNER = SimpleNamespace(id="u-1")
_PUSH = {"ref": "main"}
_TOKEN = "glpat-" + "x" * 20


class _Hook:
    def __init__(self) -> None:
        self.views: list = []

    async def decided(self, view) -> None:
        self.views.append(view)


@pytest.fixture(autouse=True)
def flag_on():
    with patch.object(feature, "codeminions_enabled", return_value=True):
        yield


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    with engine.begin() as connection:
        connection.exec_driver_sql(f"INSERT INTO conversations (id) VALUES ('{_CONVERSATION.id}')")
    yield engine
    engine.dispose()


@pytest.fixture
def sessions(engine):
    return CodeMinionsSessionRepository(engine=engine)


@pytest.fixture
def approvals(engine):
    return CodeMinionsApprovalRepository(engine=engine)


@pytest.fixture
def hook():
    return _Hook()


@pytest.fixture
def service(approvals, sessions, hook):
    return ApprovalService(approvals, sessions, hook)


@pytest.fixture
def sid(sessions):
    session = sessions.insert_session(
        user_id=_OWNER.id,
        task="t",
        configuration={},
        actor_name="cm-a",
        assistant_id="minion-1",
        conversation_id=_CONVERSATION.id,
    )
    with Session(sessions._engine) as db:  # noqa: SLF001 - the test's own engine
        db.exec(
            update(CodeMinionsSession).where(CodeMinionsSession.id == session.id).values(state="work", phase="work")
        )
        db.commit()
    return session.id


@pytest.fixture
def hooks(monkeypatch):
    registered = MinionDecisionHooks()
    monkeypatch.setattr(decisions, "_HOOKS", {**decisions._HOOKS, MINION_DECISIONS: registered})  # noqa: SLF001
    return registered


@pytest.fixture
def reader(approvals, hooks):
    return DecisionService(repository=lambda: approvals.decisions, assistant_name=lambda _: "Builder")


def _request(service, sid, kind=ApprovalKind.GIT_PUSH, scope=None):
    return service.request(sid, "integration-gateway", None, kind, scope or _PUSH)


def _set(engine, approval_id: str, **values) -> None:
    with Session(engine) as db:
        db.exec(update(ConversationDecision).where(ConversationDecision.id == approval_id).values(**values))
        db.commit()


def _events(engine, sid: str) -> list[str]:
    with Session(engine) as db:
        rows = db.exec(select(CodeMinionsSessionEvent).where(CodeMinionsSessionEvent.session_id == sid)).all()
        return [row.kind for row in sorted(rows, key=lambda row: row.ordinal)]


@pytest.mark.parametrize(
    ("stored", "lapsed", "shown"),
    [
        (ApprovalState.PENDING, False, "pending"),
        (ApprovalState.APPROVED, False, "approved"),
        (ApprovalState.APPROVED, True, "expired"),
        (ApprovalState.DENIED, False, "denied"),
        (ApprovalState.CONSUMED, False, "approved"),
        (ApprovalState.CANCELLED, False, "closed"),
    ],
)
def test_item_state_follows_the_spec_state_table(stored, lapsed, shown):
    now = utcnow()
    row = approval_row(state=stored, expires_at=now - timedelta(seconds=1) if lapsed else None)
    assert item_state(row, now) == shown


def test_an_approval_is_a_conversation_decision_of_its_session(service, approvals, sid):
    view = _request(service, sid, ApprovalKind.HTTP_READ, {"url": "u"})

    row = approvals.get(view.id)
    assert (row.conversation_id, row.group_id, row.session_id) == (_CONVERSATION.id, view.id, sid)
    assert (row.source, row.action, row.access, row.assistant_id) == ("codeminion", "http_read", "read", "minion-1")
    assert row.ref("caller") == "integration-gateway"
    assert row.ref("requested_ordinal") is not None
    assert row.turn_index == 0


def test_the_turn_index_counts_the_turns_finished_before_the_request(service, approvals, engine, sid):
    first = _request(service, sid, scope={"ref": "a"})
    with Session(engine) as db:  # a finished turn before the next request (ordinal 0 is never taken by the counter)
        db.add(
            CodeMinionsSessionEvent(
                session_id=sid,
                origin="host",
                generation=1,
                seq=0,
                ordinal=0,
                kind="agent.turn_end",
                source="agent",
                time=utcnow(),
                payload={},
            )
        )
        db.commit()
    second = _request(service, sid, scope={"ref": "b"})

    assert approvals.get(first.id).turn_index == 0
    assert approvals.get(second.id).turn_index == 1


def test_open_items_are_the_pending_and_the_approved_not_yet_expired(service, reader, engine, sid):
    pending = _request(service, sid, scope={"ref": "a"})
    approved = _request(service, sid, scope={"ref": "b"})
    lapsed = _request(service, sid, scope={"ref": "c"})
    denied = _request(service, sid, scope={"ref": "d"})
    _set(engine, approved.id, state=ApprovalState.APPROVED, expires_at=utcnow() + timedelta(minutes=5))
    _set(engine, lapsed.id, state=ApprovalState.APPROVED, expires_at=utcnow() - timedelta(hours=1))
    _set(engine, denied.id, state=ApprovalState.DENIED)

    items = reader.open_items(_CONVERSATION, _OWNER).items

    assert [(item.item_id, item.state) for item in items] == [(pending.id, "pending"), (approved.id, "approved")]
    closed = reader.closed_since(_CONVERSATION, _OWNER, {lapsed.id, denied.id})
    assert {item.item_id: item.state for item in closed} == {lapsed.id: "expired", denied.id: "denied"}


def test_an_item_carries_the_requester_the_card_access_and_the_preview(service, reader, sid):
    view = service.request(
        sid,
        "integration-gateway",
        None,
        ApprovalKind.HTTP_WRITE,
        {"url": "u"},
        display=SimpleNamespace(tool_call_id="tc-1", request={"body": _TOKEN}),
    )

    [item] = reader.open_items(_CONVERSATION, _OWNER).items

    assert item.item_id == view.id
    assert (item.requested_by.kind, item.requested_by.id, item.requested_by.name) == (
        "codeminion",
        "minion-1",
        "Builder",
    )
    assert (item.card.pending_tool_call_id, item.card.tool_name, item.card.tool_args) == (
        view.id,
        "http_write",
        {"url": "u"},
    )
    assert item.access == "write"
    assert item.turn_index == 0
    assert item.preview is not None and _TOKEN not in item.preview  # redacted at read


def test_a_non_owner_gets_no_items(service, reader, sid):
    _request(service, sid)
    assert reader.open_items(_CONVERSATION, SimpleNamespace(id="u-2")).items == []


def test_with_the_flag_off_there_are_no_items_and_nothing_resolves(service, reader, sid):
    view = _request(service, sid)

    with patch.object(feature, "codeminions_enabled", return_value=False):
        assert reader.open_items(_CONVERSATION, _OWNER).items == []
        assert reader.resolve(view.id) is None


def test_resolve_gives_the_conversation_and_the_requesting_assistant(service, reader, sid):
    view = _request(service, sid)

    resolved = reader.resolve(view.id)

    assert (resolved.conversation_id, resolved.source, resolved.assistant_id) == (
        _CONVERSATION.id,
        "codeminion",
        "minion-1",
    )
    assert reader.resolve("apr-missing") is None


@pytest.mark.asyncio
async def test_decide_records_the_event_the_expiry_and_notifies_after(service, reader, approvals, engine, hook, sid):
    view = _request(service, sid)

    outcome = reader.decide(reader.resolve(view.id), "allow", _OWNER.id)

    row = approvals.get(view.id)
    assert (row.state, row.decided_by) == (ApprovalState.APPROVED, _OWNER.id)
    assert row.expires_at is not None and row.expires_at > row.decided_at
    assert _events(engine, sid)[-1] == "approval.decided"
    assert outcome.item.state == "approved" and outcome.group_complete
    assert hook.views == []
    sender = MinionTurnSender(approvals=lambda: service)
    context = DecisionContext(user=_OWNER, request=None, conversation_id=_CONVERSATION.id)
    assert await sender.continue_after(outcome, context) is None
    await asyncio.gather(*list(sender._tasks))  # noqa: SLF001 - the detached notice step
    assert [v.id for v in hook.views] == [view.id]


def test_on_group_complete_returns_none_and_runs_decided_in(service, approvals, engine, sid):
    view = _request(service, sid)

    with Session(engine) as db:
        result = MinionDecisionHooks().on_group_complete(db, [approvals.get(view.id)])
        db.commit()

    assert result is None
    assert _events(engine, sid)[-1] == "approval.decided"


def test_on_group_complete_maps_a_revoked_session_to_not_pending(service, approvals, engine, sid):
    view = _request(service, sid)
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == sid).values(state=SessionState.STOPPED))
        db.commit()

    with Session(engine) as db, pytest.raises(DecisionNotPending):
        MinionDecisionHooks().on_group_complete(db, [approvals.get(view.id)])


def test_no_decisions_reads_nothing():
    reader = NoDecisions()

    opened = reader.open_items(_CONVERSATION, _OWNER)

    assert (opened.items, opened.db_now) == ([], None)
    assert reader.closed_since(_CONVERSATION, _OWNER, {"x"}) == []


def test_deny_records_a_denied_item_without_expiry(service, reader, approvals, sid):
    view = _request(service, sid)

    outcome = reader.decide(reader.resolve(view.id), "deny", _OWNER.id)

    assert outcome.item.state == "denied"
    assert approvals.get(view.id).expires_at is None


def test_deciding_a_decided_item_the_other_way_raises_not_pending(service, reader, sid):
    view = _request(service, sid)
    reader.decide(reader.resolve(view.id), "allow", _OWNER.id)

    with pytest.raises(DecisionNotPending):
        reader.decide(reader.resolve(view.id), "deny", _OWNER.id)


def test_a_stopped_session_refuses_the_decision_and_leaves_it_pending(service, reader, approvals, engine, sid):
    view = _request(service, sid)
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == sid).values(state=SessionState.STOPPED))
        db.commit()

    with pytest.raises(DecisionNotPending):
        reader.decide(reader.resolve(view.id), "allow", _OWNER.id)
    assert approvals.get(view.id).state == ApprovalState.PENDING


def test_a_seen_item_whose_row_is_gone_is_closed_so_it_leaves_the_cursor(reader, sid):
    [item] = reader.closed_since(_CONVERSATION, _OWNER, {"apr-gone"})
    assert (item.item_id, item.state) == ("apr-gone", "closed")


def test_registration_registers_the_minion_decision_hooks(monkeypatch):
    monkeypatch.setattr(decisions, "_HOOKS", {})
    registration.register()
    assert isinstance(decisions.hooks_of(MINION_DECISIONS), MinionDecisionHooks)
