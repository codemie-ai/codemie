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

"""The CodeMinions approval service against a real (sqlite) database (spec AC11, AC12)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlmodel import Session, SQLModel, select

from tests.codemie.service.codeminions.approval_decisions import decide, record
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository, shown_state
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsOutboxMessage,
    OutboxState,
    ApprovalKind,
    ApprovalState,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
    utcnow,
)
from codemie.service.codeminions.approvals import (
    MAX_SCOPE_BYTES,
    ApprovalConflict,
    ApprovalNotFound,
    ApprovalService,
    ApprovalSessionEnded,
    ApprovalSessionRevoked,
    ApprovalTooLarge,
    ApprovalView,
    scope_hash,
)
from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.service.codeminions.approval_notice import ApprovalNotices
from codemie.service.codeminions.channel.outbox import approval_message_id
from codemie.service.codeminions.sessions.service import SessionConflict, SessionNotFound
from codemie.service.integration_gateway.approvals import ApprovalDisplay, lifetime_of
from codemie.service.integration_gateway.urls import approval_url
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from codemie.rest_api.models.conversation_decision import ConversationDecision
from tests.codemie.codeminions_approval_rows import DECISION_TABLES
from tests.codemie.service.codeminions.minion_clock import SKEWS, real_utcnow, skew_pod_clock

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
    CodeMinionsOutboxMessage.__table__,
]


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def sessions(engine):
    return CodeMinionsSessionRepository(engine=engine)


@pytest.fixture
def service(engine, sessions):
    return ApprovalService(CodeMinionsApprovalRepository(engine=engine), sessions)


@pytest.fixture
def sid(sessions):
    return sessions.insert_session(user_id="u1", task="t", configuration={}, actor_name="cm-a").id


def _rows(engine) -> list[ConversationDecision]:
    with Session(engine) as db:
        return list(db.exec(select(ConversationDecision)).all())


def test_request_same_scope_any_key_order_returns_one_approval(service, engine, sid):
    first = service.request(sid, "authz", "/push", ApprovalKind.GIT_PUSH, scope={"a": 1, "b": 2})
    second = service.request(sid, "authz", "/push", ApprovalKind.GIT_PUSH, scope={"b": 2, "a": 1})

    assert second.id == first.id
    rows = _rows(engine)
    assert len(rows) == 1
    assert rows[0].state == ApprovalState.PENDING


def test_request_accepts_http_read(service, sid):
    view = service.request(sid, "authz", "/x", "http_read", scope={"binding_kind": "http_read", "method": "GET"})

    assert view.kind == "http_read"


class RecordingHook:
    def __init__(self, raises: Exception | None = None) -> None:
        self.views: list = []
        self.raises = raises

    async def decided(self, view) -> None:
        self.views.append(view)
        if self.raises is not None:
            raise self.raises


def _service(engine, sessions, hook) -> ApprovalService:
    return ApprovalService(CodeMinionsApprovalRepository(engine=engine), sessions, hook)


def _pending(service, sid, scope=None):
    return service.request(sid, "authz", "/push", ApprovalKind.GIT_PUSH, scope=scope or {"ref": "main"})


def test_request_different_scope_creates_second_approval(service, engine, sid):
    first = _pending(service, sid, {"ref": "main"})
    second = _pending(service, sid, {"ref": "dev"})

    assert first.id != second.id
    assert len(_rows(engine)) == 2


def test_request_without_session_is_rejected(service, engine):
    with pytest.raises(ValueError):
        service.request(None, "authz", "/push", ApprovalKind.GIT_PUSH, scope={"a": 1})
    assert _rows(engine) == []


def test_request_unknown_session_raises_not_found(service):
    with pytest.raises(ApprovalNotFound):
        _pending(service, "missing")


def test_request_too_large_scope_raises(service, sid):
    with pytest.raises(ApprovalTooLarge):
        _pending(service, sid, {"blob": "x" * (MAX_SCOPE_BYTES + 1)})


def test_request_racing_insert_returns_winner(engine, sessions, sid):
    repo = CodeMinionsApprovalRepository(engine=engine)
    service = ApprovalService(repo, sessions)
    winner = _pending(service, sid)
    # The racing caller read no pending row before the winner committed.
    repo.pending_for = _miss_once(repo.pending_for)

    loser = _pending(service, sid)

    assert loser.id == winner.id
    assert len(_rows(engine)) == 1


def _miss_once(real):
    calls = {"n": 0}

    def wrapper(*args):
        calls["n"] += 1
        return None if calls["n"] == 1 else real(*args)

    return wrapper


def test_scope_hash_ignores_key_order():
    assert scope_hash({"a": 1, "b": {"x": 1, "y": 2}}) == scope_hash({"b": {"y": 2, "x": 1}, "a": 1})


# Golden: (normalized url, scope_hash of the binding scope carrying its approval url). Never edit to match new output.
_BINDING_HASH_GOLDEN = [
    ("https://u:p@h/x?a=1", "124e8b4fdb6ef81e01a8aa1644cafddc171a96bff3e3b07d52f68dfe043dd542"),
    ("https://us'er:p@h/x?a=1", "124e8b4fdb6ef81e01a8aa1644cafddc171a96bff3e3b07d52f68dfe043dd542"),
    ("https://h/x?a", "094deab13be54071501b5aadb91b199b2764a9ab956f7513df5bfc7d5576ba16"),
    ("https://h/x?a=1&b", "124e8b4fdb6ef81e01a8aa1644cafddc171a96bff3e3b07d52f68dfe043dd542"),
    ("https://h/x?service=git-receive-pack", "1341efc3b5d5b3c827e040bc9665967104a91db88fa31b26f85223397215d2f2"),
    ("https://h/x", "094deab13be54071501b5aadb91b199b2764a9ab956f7513df5bfc7d5576ba16"),
    ("https://h/x?a=1&&b=2", "df7fabee8c219e87d017092dceb8881900f1b228fba1eb8b6ca3ae1c564a60d0"),
    ("https://h/x?a=", "124e8b4fdb6ef81e01a8aa1644cafddc171a96bff3e3b07d52f68dfe043dd542"),
    ("https://h/x?=x", "53551b1f373f7512ae1c208eef2d587c8286f86e54644f10d1fefdc607d57758"),
    (
        "https://h/x?a=" + "glpat-" + "abcdefghij0123456789",
        "124e8b4fdb6ef81e01a8aa1644cafddc171a96bff3e3b07d52f68dfe043dd542",
    ),
    (
        "https://h/x?" + "glpat-" + "abcdefghij0123456789",
        "094deab13be54071501b5aadb91b199b2764a9ab956f7513df5bfc7d5576ba16",
    ),
    (
        "https://h/x?" + "glpat-" + "abcdefghij0123456789=1",
        "11e97cbcf771ee95cb1dfd23130fbf82a41b8a7b0891fc35c3828d35252555a9",
    ),
]


@pytest.mark.parametrize(("url", "expected"), _BINDING_HASH_GOLDEN)
def test_scope_hash_of_binding_scope_golden(url, expected):
    scope = {
        "binding_kind": "http_write",
        "integration": "i",
        "method": "POST",
        "url": approval_url(url),
        "body_inspected": False,
    }

    assert scope_hash(scope) == expected


def test_list_returns_pending_with_card(service, sid):
    created = _pending(service, sid, {"ref": "main"})

    views = service.list(sid)

    assert [v.id for v in views] == [created.id]
    card = views[0].card
    assert card.pending_tool_call_id == created.id
    assert card.tool_name == ApprovalKind.GIT_PUSH
    assert card.tool_args == {"ref": "main"}


def test_list_unknown_session_raises_not_found(service):
    with pytest.raises(ApprovalNotFound):
        service.list("missing")


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "state"), [("allow", ApprovalState.APPROVED), ("deny", ApprovalState.DENIED)])
async def test_decide_records_decision_and_calls_hook_once(engine, sessions, sid, action, state):
    hook = RecordingHook()
    service = _service(engine, sessions, hook)
    created = _pending(service, sid)

    view = await decide(service, sid, created.id, action, decided_by="admin-1")

    assert view.state == state
    assert view.decided_by == "admin-1"
    assert view.decided_at is not None
    assert [v.id for v in hook.views] == [created.id]
    assert service.list(sid) == []
    assert [v.state for v in service.list(sid, state)] == [state]


@pytest.mark.asyncio
async def test_raising_hook_leaves_decision_unchanged(engine, sessions, sid):
    hook = RecordingHook(raises=RuntimeError("boom"))
    service = _service(engine, sessions, hook)
    created = _pending(service, sid)

    view = await decide(service, sid, created.id, "allow", decided_by="admin-1")

    assert view.state == ApprovalState.APPROVED
    assert len(hook.views) == 1
    assert _rows(engine)[0].state == ApprovalState.APPROVED


@pytest.mark.asyncio
async def test_decision_leaves_session_row_unchanged(service, sessions, sid):
    before = sessions.get(sid)
    created = _pending(service, sid)

    await decide(service, sid, created.id, "allow", decided_by="admin-1")

    after = sessions.get(sid)
    assert after.model_dump() == before.model_dump()


def test_not_found_and_conflict_map_to_session_errors():
    assert issubclass(ApprovalNotFound, SessionNotFound)
    assert issubclass(ApprovalConflict, SessionConflict)


def test_wiring_builds_service_with_the_approval_notice_hook():
    from codemie.service.codeminions import wiring
    from codemie.service.codeminions.approval_notice import ApprovalNotices

    built = wiring.approval_service()

    assert isinstance(built, ApprovalService)
    assert isinstance(built._hook, ApprovalNotices)
    assert built._hook._host is wiring.wiring_for(None).host


def _events(engine, sid: str) -> list[CodeMinionsSessionEvent]:
    statement = (
        select(CodeMinionsSessionEvent)
        .where(CodeMinionsSessionEvent.session_id == sid)
        .order_by(CodeMinionsSessionEvent.ordinal)
    )
    with Session(engine) as db:
        return list(db.exec(statement).all())


def test_request_appends_approval_requested_as_last_write(service, engine, sid):
    created = _pending(service, sid, {"ref": "main"})

    events = _events(engine, sid)
    assert [e.kind for e in events] == ["approval.requested"]
    assert events[0].payload == {
        "approval_id": created.id,
        "kind": "git_push",
        "scope": {"ref": "main"},
        "parent_id": None,
    }
    with Session(engine) as db:
        assert db.get(ConversationDecision, created.id).ref("requested_ordinal") == events[0].ordinal


def test_request_returning_existing_pending_row_appends_no_event(service, engine, sid):
    _pending(service, sid)
    _pending(service, sid)

    assert [e.kind for e in _events(engine, sid)] == ["approval.requested"]


@pytest.mark.asyncio
async def test_request_returns_usable_approved_row_without_event(service, engine, sid):
    created = _pending(service, sid)
    await decide(service, sid, created.id, "allow", decided_by="admin-1")
    before = len(_events(engine, sid))

    again = service.request(sid, "authz", "/push", ApprovalKind.GIT_PUSH, {"ref": "main"}, usable=True)

    assert again.id == created.id
    assert again.state == ApprovalState.APPROVED
    assert len(_events(engine, sid)) == before
    assert len(_rows(engine)) == 1


@pytest.mark.asyncio
async def test_request_never_returns_another_sessions_approved_row(service, sessions, engine, sid):
    other = sessions.insert_session(user_id="u1", task="t", configuration={}, actor_name="cm-b").id
    created = _pending(service, sid)
    await decide(service, sid, created.id, "allow", decided_by="admin-1")

    again = service.request(other, "authz", "/push", ApprovalKind.GIT_PUSH, {"ref": "main"}, usable=True)

    assert again.id != created.id
    assert again.session_id == other
    assert again.state == ApprovalState.PENDING


@pytest.mark.asyncio
async def test_request_ignores_approved_row_unless_usable_is_asked(service, engine, sid):
    created = _pending(service, sid)
    await decide(service, sid, created.id, "allow", decided_by="admin-1")

    again = _pending(service, sid)

    assert again.id != created.id
    assert again.state == ApprovalState.PENDING


@pytest.mark.asyncio
async def test_request_never_returns_denied_row(service, engine, sid):
    created = _pending(service, sid)
    await decide(service, sid, created.id, "deny", decided_by="admin-1")

    again = service.request(sid, "authz", "/push", ApprovalKind.GIT_PUSH, {"ref": "main"}, usable=True)

    assert again.id != created.id
    assert again.state == ApprovalState.PENDING


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "decision"), [("allow", "approved"), ("deny", "denied")])
async def test_decide_appends_approval_decided(service, engine, sid, action, decision):
    created = _pending(service, sid)

    await decide(service, sid, created.id, action, decided_by="admin-1")

    events = _events(engine, sid)
    assert [e.kind for e in events] == ["approval.requested", "approval.decided"]
    assert events[1].payload == {
        "approval_id": created.id,
        "kind": "git_push",
        "decision": decision,
        "decided_by": "admin-1",
        "parent_id": None,
    }


def test_request_append_refusal_rolls_the_insert_back(service, engine, sid, monkeypatch):
    from codemie.service.codeminions import approvals
    from codemie.service.codeminions.sessions.events import BackendEventRefused

    def refuse(*args, **kwargs):
        raise BackendEventRefused("no")

    monkeypatch.setattr(approvals, "append_backend_event_in", refuse)

    with pytest.raises(BackendEventRefused):
        _pending(service, sid)

    assert _rows(engine) == []


@pytest.mark.asyncio
async def test_decide_keeps_the_decision_when_the_contract_is_not_served(service, engine, sid, monkeypatch):
    """AR-9: a session speaking a version this build no longer serves never blocks a human decision."""
    from codemie.service.codeminions import approvals
    from codemie.service.codeminions.channel.errors import ContractNotServed

    created = _pending(service, sid)
    warnings: list[str] = []

    def refuse(*args, **kwargs):
        raise ContractNotServed(99, newer=True)

    monkeypatch.setattr(approvals, "append_backend_event_in", refuse)
    monkeypatch.setattr(approvals.logger, "warning", warnings.append)

    view = await decide(service, sid, created.id, "allow", decided_by="admin-1")

    assert view.state == ApprovalState.APPROVED
    assert _rows(engine)[0].state == ApprovalState.APPROVED
    assert [e.kind for e in _events(engine, sid)] == ["approval.requested"]
    (line,) = [w for w in warnings if "approval.decided" in w]
    assert "ContractNotServed" in line and created.id in line


def test_service_never_reaches_into_the_repository_engine():
    """AR-12: the usable-approval read is a repository method with its own session."""
    import inspect

    from codemie.service.codeminions import approvals

    assert "._engine" not in inspect.getsource(approvals)


# --- AR-1: validity is written at the decision and read by this service only ----------------------------------------

_PUSH_SCOPE = {"binding_kind": "git_push", "integration": "i", "repo": "r", "refs": {"refs/heads/main": "a" * 40}}
_BODY_SCOPE = {"binding_kind": "http_write", "integration": "i", "method": "POST", "url": "u", "body_inspected": True}
_PARTIAL_SCOPE = {
    "binding_kind": "http_write",
    "integration": "i",
    "method": "POST",
    "url": "u",
    "body_inspected": False,
}


def _set(engine, approval_id: str, **values) -> None:
    with Session(engine) as db:
        row = db.get(ConversationDecision, approval_id)
        for key, value in values.items():
            setattr(row, key, value)
        db.add(row)
        db.commit()


def _row(engine, approval_id: str) -> ConversationDecision:
    with Session(engine) as db:
        return db.get(ConversationDecision, approval_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(("scope", "minutes"), [(_PUSH_SCOPE, 15), (_BODY_SCOPE, 15), (_PARTIAL_SCOPE, 5)])
async def test_approval_writes_expires_at_from_the_binding_lifetime(service, engine, sid, scope, minutes):
    created = _pending(service, sid, scope)

    await decide(service, sid, created.id, "allow", decided_by="admin-1")

    row = _row(engine, created.id)
    assert row.expires_at == row.decided_at + timedelta(minutes=minutes)


@pytest.mark.asyncio
async def test_denied_row_gets_no_expiry(service, engine, sid):
    created = _pending(service, sid, _PUSH_SCOPE)

    view = await decide(service, sid, created.id, "deny", decided_by="admin-1")

    assert _row(engine, created.id).expires_at is None
    assert view.state == ApprovalState.DENIED


def test_a_pending_approval_never_lapses(service, engine, sid):
    created = _pending(service, sid, _PUSH_SCOPE)
    _set(engine, created.id, created_at=utcnow() - timedelta(days=30))

    again = _pending(service, sid, _PUSH_SCOPE)

    assert again.id == created.id and again.state == ApprovalState.PENDING
    assert [v.id for v in service.list(sid)] == [created.id]


@pytest.mark.asyncio
async def test_approved_row_is_usable_until_expires_at_and_shown_expired_after(service, engine, sid):
    created = _pending(service, sid, _PUSH_SCOPE)
    await decide(service, sid, created.id, "allow", decided_by="admin-1")
    usable = service.request(sid, "authz", None, ApprovalKind.GIT_PUSH, _PUSH_SCOPE, usable=True)
    assert (usable.id, usable.state) == (created.id, ApprovalState.APPROVED)

    _set(engine, created.id, expires_at=utcnow() - timedelta(hours=1))

    again = service.request(sid, "authz", None, ApprovalKind.GIT_PUSH, _PUSH_SCOPE, usable=True)
    assert again.id != created.id and again.state == ApprovalState.PENDING
    [shown] = [v for v in service.list(sid, state=None) if v.id == created.id]
    assert shown.state == ApprovalState.EXPIRED
    assert _row(engine, created.id).state == ApprovalState.APPROVED  # computed on read, nothing rewritten


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "by"), [("stopped", "session-stopped"), ("revoked", "session-revoked")])
async def test_close_pending_cancels_pending_rows_with_the_reason(service, engine, sid, reason, by):
    first = _pending(service, sid, {"ref": "a"})
    second = _pending(service, sid, {"ref": "b"})
    approved = _pending(service, sid, _PUSH_SCOPE)
    denied = _pending(service, sid, _BODY_SCOPE)
    await decide(service, sid, approved.id, "allow", decided_by="admin-1")
    await decide(service, sid, denied.id, "deny", decided_by="admin-1")
    events = len(_events(engine, sid))

    assert await service.close_pending(sid, reason) == 2

    for approval_id in (first.id, second.id):
        row = _row(engine, approval_id)
        assert (row.state, row.decided_by, row.expires_at) == (ApprovalState.CANCELLED, by, None)
        assert row.decided_at is not None
    assert _row(engine, approved.id).state == ApprovalState.APPROVED
    assert _row(engine, denied.id).state == ApprovalState.DENIED
    assert len(_events(engine, sid)) == events  # no approval.decided
    shown = {v.id: (v.state, v.decided_by) for v in service.list(sid, state=None)}
    assert shown[first.id] == (ApprovalState.CANCELLED, by)
    assert await service.close_pending(sid, reason) == 0


@pytest.mark.asyncio
async def test_close_pending_runs_off_the_event_loop(service, sid, monkeypatch):
    import threading

    threads = []
    original = CodeMinionsApprovalRepository.close_pending

    def spy(self, *args, **kwargs):
        threads.append(threading.get_ident())
        return original(self, *args, **kwargs)

    monkeypatch.setattr(CodeMinionsApprovalRepository, "close_pending", spy)
    await service.close_pending(sid, "stopped")
    assert threads and threads[0] != threading.get_ident()


@pytest.mark.asyncio
async def test_a_revoked_sessions_pending_approval_is_closed_when_touched(service, sessions, engine, sid):
    """Safety net: close_pending never ran for this revoked session."""
    created = _pending(service, sid, _PUSH_SCOPE)
    other = _pending(service, sid, _BODY_SCOPE)
    sessions.revoke(sid)

    views = service.list(sid, state=None)
    row = _row(engine, created.id)
    assert (row.state, row.decided_by) == (ApprovalState.CANCELLED, "session-revoked")
    assert {v.id: v.state for v in views}[other.id] == ApprovalState.CANCELLED

    with pytest.raises(ApprovalConflict):
        service.request(sid, "authz", None, ApprovalKind.GIT_PUSH, _PUSH_SCOPE, usable=True)


@pytest.mark.asyncio
async def test_a_stopped_sessions_approved_row_cannot_be_claimed(service, engine, sid):
    created = _pending(service, sid, _BODY_SCOPE)
    await decide(service, sid, created.id, "allow", decided_by="admin-1")
    with Session(engine) as db:
        session = db.get(CodeMinionsSession, sid)
        session.state = SessionState.STOPPED
        db.add(session)
        db.commit()

    assert service.claim(sid, created.id, "req-1") is False
    assert _row(engine, created.id).consumed_at is None


def test_a_revoked_sessions_request_raises_session_ended(service, sessions, sid):
    """AR-20: "session ended" is its own conflict, so a sink can tell it from a lost insert race."""
    sessions.revoke(sid)

    with pytest.raises(ApprovalSessionEnded) as raised:
        service.request(sid, "authz", None, ApprovalKind.GIT_PUSH, _PUSH_SCOPE, usable=True)
    assert isinstance(raised.value, ApprovalConflict)
    assert isinstance(raised.value, ApprovalSessionRevoked) and raised.value.reason == "session_revoked"


@pytest.mark.asyncio
async def test_a_usable_approval_is_found_before_a_pending_one_of_the_same_scope(service, engine, sid):
    """AR-21: a card raised while the approval was claimed does not shadow it once the claim is released."""
    approvals = CodeMinionsApprovalRepository(engine=engine)
    created = _pending(service, sid, _BODY_SCOPE)
    await decide(service, sid, created.id, "allow", decided_by="admin-1")
    assert service.claim(sid, created.id, "req-1") is True
    raised = service.request(sid, "authz", None, ApprovalKind.HTTP_WRITE, _BODY_SCOPE, usable=True)
    assert raised.id != created.id and raised.state == ApprovalState.PENDING
    assert approvals.decisions.release(created.id, "req-1", session_id=sid) is True

    again = service.request(sid, "authz", None, ApprovalKind.HTTP_WRITE, _BODY_SCOPE, usable=True)

    assert (again.id, again.state) == (created.id, ApprovalState.APPROVED)
    plain = service.request(sid, "authz", None, ApprovalKind.HTTP_WRITE, _BODY_SCOPE)
    assert plain.id == raised.id  # without usable the pending card is returned, as before


@pytest.mark.asyncio
async def test_the_state_filter_uses_the_validity_the_view_shows(service, engine, sid):
    """AR-16: "approved" lists only rows still usable by time; "expired" also lists approved rows past expiry."""
    live = _pending(service, sid, _PUSH_SCOPE)
    lapsed = _pending(service, sid, _BODY_SCOPE)
    closed = _pending(service, sid, {"ref": "x"})
    for approval in (live, lapsed):
        await decide(service, sid, approval.id, "allow", decided_by="admin-1")
    _set(engine, lapsed.id, expires_at=utcnow() - timedelta(hours=1))
    await service.close_pending(sid, "stopped")

    approved = service.list(sid, ApprovalState.APPROVED)
    expired = service.list(sid, ApprovalState.EXPIRED)
    cancelled = service.list(sid, ApprovalState.CANCELLED)

    assert [(v.id, v.state) for v in approved] == [(live.id, ApprovalState.APPROVED)]
    assert {v.id: v.state for v in expired} == {lapsed.id: ApprovalState.EXPIRED}
    assert [(v.id, v.state) for v in cancelled] == [(closed.id, ApprovalState.CANCELLED)]


def test_request_preview_stored_display_only(service, engine, sessions, sid):
    scope = {"ref": "main"}
    plain = service.request(sid, "authz", "/push", ApprovalKind.GIT_PUSH, scope=scope)
    other = sessions.insert_session(user_id="u1", task="t", configuration={}, actor_name="cm-b").id
    shown = service.request(
        other,
        "authz",
        "/push",
        ApprovalKind.GIT_PUSH,
        scope=scope,
        display=ApprovalDisplay(tool_call_id="toolu_1", request={"body": "preview-text"}),
    )
    again = service.request(
        other,
        "authz",
        "/push",
        ApprovalKind.GIT_PUSH,
        scope=scope,
        display=ApprovalDisplay(tool_call_id="toolu_2", request={"body": "second"}),
    )

    assert again.id == shown.id
    with Session(engine) as db:
        plain_row = db.get(ConversationDecision, plain.id)
        shown_row = db.get(ConversationDecision, shown.id)
    assert plain_row.preview is None
    assert shown_row.preview == {"body": "preview-text"}
    assert shown_row.ref("tool_call_id") == "toolu_1"
    assert shown_row.subject == plain_row.subject
    assert shown_row.subject_key == plain_row.subject_key
    assert shown.model_dump().keys() == plain.model_dump().keys()
    assert shown.scope == plain.scope
    requested = [e.payload for e in _events(engine, other)]
    assert requested == [{"approval_id": shown.id, "kind": "git_push", "scope": scope, "parent_id": "toolu_1"}]
    assert "preview-text" not in repr(ApprovalDisplay(tool_call_id="t", request={"body": "preview-text"}))


@pytest.mark.parametrize("skew", SKEWS)
def test_approvals_are_stamped_listed_and_reused_on_the_database_clock(service, engine, sid, monkeypatch, skew):
    """AC1, AC4, AC6 and AR-16 with the pod clock a day off: the decision is stamped with the database time, and the
    list and the usable lookup judge expiry at the database time they read."""
    live = _pending(service, sid, _PUSH_SCOPE)
    lapsed = _pending(service, sid, _BODY_SCOPE)
    skew_pod_clock(monkeypatch, skew)

    for approval in (live, lapsed):
        record(service, sid, approval.id, "allow", decided_by="admin-1")

    row = _row(engine, live.id)
    assert abs((row.decided_at - real_utcnow()).total_seconds()) < 5
    assert row.expires_at == row.decided_at + lifetime_of(row.subject)
    _set(engine, live.id, expires_at=real_utcnow() + timedelta(hours=1))
    _set(engine, lapsed.id, expires_at=real_utcnow() - timedelta(hours=1))

    approved = service.list(sid, ApprovalState.APPROVED)
    expired = service.list(sid, ApprovalState.EXPIRED)
    usable = service.request(sid, "authz", None, ApprovalKind.GIT_PUSH, _PUSH_SCOPE, usable=True)
    gone = service.request(sid, "authz", None, ApprovalKind.HTTP_WRITE, _BODY_SCOPE, usable=True)

    assert [(v.id, v.state) for v in approved] == [(live.id, ApprovalState.APPROVED)]
    assert [(v.id, v.state) for v in expired] == [(lapsed.id, ApprovalState.EXPIRED)]
    assert (usable.id, usable.state) == (live.id, ApprovalState.APPROVED)
    assert gone.id != lapsed.id and gone.state == ApprovalState.PENDING


def test_an_approved_view_with_an_expiry_needs_a_time(service, engine, sid):
    created = _pending(service, sid, _PUSH_SCOPE)
    record(service, sid, created.id, "allow", decided_by="admin-1")

    with pytest.raises(ValueError):
        shown_state(_row(engine, created.id), None)
    with pytest.raises(ValueError):
        ApprovalView.build(_row(engine, created.id))


class _FakeHost:
    def __init__(self) -> None:
        self.delivered: list = []

    async def deliver(self, session_id) -> None:
        self.delivered.append(session_id)


def _notifying(engine, sessions):
    """A service whose notice step is the real ``ApprovalNotices`` over a fake host and resume."""
    resumed: list[str] = []
    host = _FakeHost()

    async def resume(session_id: str):
        resumed.append(session_id)

    notices = ApprovalNotices(sessions, host, resume, engine=engine)
    return _service(engine, sessions, notices), resumed, host


def _outbox(engine) -> list[CodeMinionsOutboxMessage]:
    with Session(engine) as db:
        return list(db.exec(select(CodeMinionsOutboxMessage)).all())


def _set_session(engine, sid: str, **values) -> None:
    with Session(engine) as db:
        session = db.get(CodeMinionsSession, sid)
        for key, value in values.items():
            setattr(session, key, value)
        db.add(session)
        db.commit()


async def _decided(service, sid, action="allow"):
    created = _pending(service, sid)
    await decide(service, sid, created.id, action, decided_by="admin-1")
    return created.id


@pytest.mark.asyncio
async def test_notify_decided_writes_one_notice_and_resumes_suspended(engine, sessions, sid):
    service, resumed, _ = _notifying(engine, sessions)
    approval_id = await _decided(service, sid)
    with Session(engine) as db:
        for row in db.exec(select(CodeMinionsOutboxMessage)).all():
            db.delete(row)
        db.commit()
    resumed.clear()
    _set_session(engine, sid, state=SessionState.SUSPENDED, phase=SessionPhase.WORK)

    await service.notify_decided(approval_id)

    rows = _outbox(engine)
    assert [(r.kind, r.message_id) for r in rows] == [("session.approval", approval_message_id(approval_id))]
    assert resumed == [sid]


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["revoked", "stopped", "failed", "deleted"])
async def test_notify_decided_skips_revoked_ended_or_missing_session(engine, sessions, sid, ending):
    service, resumed, host = _notifying(engine, sessions)
    approval_id = await _decided(service, sid)
    with Session(engine) as db:
        for row in db.exec(select(CodeMinionsOutboxMessage)).all():
            db.delete(row)
        db.commit()
    resumed.clear()
    host.delivered.clear()
    if ending == "revoked":
        _set_session(engine, sid, state=SessionState.SUSPENDED, phase=SessionPhase.WORK, revoked=True)
    elif ending == "stopped":
        _set_session(engine, sid, state=SessionState.STOPPED)
    elif ending == "failed":
        _set_session(engine, sid, state=SessionState.FAILED)
    else:
        with Session(engine) as db:
            db.delete(db.get(CodeMinionsSession, sid))
            db.commit()

    await service.notify_decided(approval_id)

    assert _outbox(engine) == []
    assert resumed == []
    assert host.delivered == []


@pytest.mark.asyncio
async def test_notify_decided_repeat_wakes_only_while_notice_pending(engine, sessions, sid):
    service, resumed, _ = _notifying(engine, sessions)
    approval_id = await _decided(service, sid)
    _set_session(engine, sid, state=SessionState.SUSPENDED, phase=SessionPhase.WORK)
    resumed.clear()

    await service.notify_decided(approval_id)
    assert resumed == [sid]
    await service.notify_decided(approval_id)
    assert resumed == [sid, sid]
    assert len(_outbox(engine)) == 1

    with Session(engine) as db:
        [row] = db.exec(select(CodeMinionsOutboxMessage)).all()
        assert outbox_repo.set_state(db, row, OutboxState.ACCEPTED)
        db.commit()
    await service.notify_decided(approval_id)

    assert resumed == [sid, sid]
    assert len(_outbox(engine)) == 1


@pytest.mark.asyncio
async def test_notify_decided_after_consume_says_approved(engine, sessions, sid):
    service, _, _ = _notifying(engine, sessions)
    approval_id = await _decided(service, sid)
    with Session(engine) as db:
        for row in db.exec(select(CodeMinionsOutboxMessage)).all():
            db.delete(row)
        db.commit()
    assert service.claim(sid, approval_id, "req-1") is True
    assert _row(engine, approval_id).state == ApprovalState.CONSUMED

    await service.notify_decided(approval_id)

    [row] = _outbox(engine)
    assert row.payload["decision"] == "approved"
