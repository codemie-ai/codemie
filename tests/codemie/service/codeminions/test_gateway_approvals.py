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

"""The sandbox approval sink, card and `gateway.decision` hook against a real (sqlite) database (AC3, AC4, AC6, AC7)."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, SQLModel, select

from tests.codemie.service.codeminions.approval_decisions import decide
from codemie.repository.conversation_decision_repository import ConversationDecisionRepository
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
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
)
from codemie.service.codeminions import gateway_approvals as ga
from codemie.service.codeminions.approvals import ApprovalService, ApprovalView
from codemie.service.integration_gateway.approvals import (
    ApprovalDisplay,
    ApprovalRef,
    BodyBinding,
    GitPushBinding,
    PartialBodyBinding,
    binding_scope,
)
from codemie.service.integration_gateway.callers import (
    CallerContext,
    CallerKinds,
    Principal,
)
from codemie.core.tool_confirmation_policy import ToolCallPolicy
from codemie.service.integration_gateway.catalogue import load_catalogue
from codemie.service.integration_gateway.decide import Decider
from codemie.service.integration_gateway.seams import DecisionNote
from codemie_integrations.values import CredentialPlan
from codemie.service.integration_gateway.types import Allow, Deny, DenyReason, E5Request, VerifiedIdentity
from tests.codemie.service.integration_gateway.integrations import gitlab
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from codemie.rest_api.models.conversation_decision import ConversationDecision
from tests.codemie.codeminions_approval_rows import DECISION_TABLES

pytestmark = pytest.mark.asyncio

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

SHA_A = "a" * 40
SHA_B = "b" * 40


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def sid(engine) -> str:
    return (
        CodeMinionsSessionRepository(engine=engine)
        .insert_session(user_id="u1", task="t", configuration={}, actor_name="cm-a")
        .id
    )


@pytest.fixture
def service(engine) -> ApprovalService:
    return ApprovalService(CodeMinionsApprovalRepository(engine=engine), CodeMinionsSessionRepository(engine=engine))


def _push() -> GitPushBinding:
    return GitPushBinding("set-1", "org/repo", {"refs/heads/main": SHA_A, "refs/heads/dev": SHA_B})


def _row(engine, approval_id: str) -> ConversationDecision:
    with Session(engine) as db:
        return db.get(ConversationDecision, approval_id)


def _events(engine, sid: str) -> list[CodeMinionsSessionEvent]:
    statement = (
        select(CodeMinionsSessionEvent)
        .where(CodeMinionsSessionEvent.session_id == sid)
        .order_by(CodeMinionsSessionEvent.ordinal)
    )
    with Session(engine) as db:
        return list(db.exec(statement).all())


# --- find_or_create and the card --------------------------------------------------------------------------------------


async def test_find_or_create_stores_binding_scope(engine, sid, monkeypatch) -> None:
    calls: list[dict] = []
    original = ApprovalService.request

    def spy(self, *args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ApprovalService, "request", spy)
    ref = await ga.SessionApprovalSink(sid, engine=engine).find_or_create(_push())

    assert isinstance(ref, ApprovalRef)
    assert ref.state == "pending"
    (call,) = calls
    assert call["kwargs"]["kind"] == "git_push"
    assert call["kwargs"]["scope"] == binding_scope(_push())
    assert call["kwargs"]["usable"] is True
    card = ApprovalView.build(_row(engine, ref.id)).card
    assert card.tool_args == {
        "binding_kind": "git_push",
        "integration": "set-1",
        "repo": "org/repo",
        "refs": {"refs/heads/dev": SHA_B, "refs/heads/main": SHA_A},
    }


async def test_push_card_shows_a_delete_as_a_delete(engine, sid) -> None:
    binding = GitPushBinding("set-1", "org/repo", {"refs/heads/main": SHA_A}, deletes=("refs/heads/gone",))
    ref = await ga.SessionApprovalSink(sid, engine=engine).find_or_create(binding)

    card = ApprovalView.build(_row(engine, ref.id)).card
    assert card.tool_args["refs"] == {"refs/heads/main": SHA_A}
    assert card.tool_args["deletes"] == ["refs/heads/gone"]
    assert "0" * 40 not in str(card.tool_args)


async def test_api_write_card_shows_method_url_and_body_status(engine, sid) -> None:
    sink = ga.SessionApprovalSink(sid, engine=engine)
    full = await sink.find_or_create(BodyBinding("set-2", "POST", "https://api.example.com/x?a=1", "f" * 64))
    partial = await sink.find_or_create(PartialBodyBinding("set-2", "PUT", "https://api.example.com/y"))

    full_row, partial_row = _row(engine, full.id), _row(engine, partial.id)
    assert full_row.action == ApprovalKind.HTTP_WRITE
    full_args = ApprovalView.build(full_row).card.tool_args
    assert full_args["method"] == "POST"
    assert full_args["url"] == "https://api.example.com/x?a"
    assert full_args["body_inspected"] is True
    partial_args = ApprovalView.build(partial_row).card.tool_args
    assert (partial_args["method"], partial_args["url"], partial_args["body_inspected"]) == (
        "PUT",
        "https://api.example.com/y",
        False,
    )


async def test_repeat_returns_the_pending_row(engine, sid) -> None:
    sink = ga.SessionApprovalSink(sid, engine=engine)
    first = await sink.find_or_create(_push())
    again = await sink.find_or_create(_push())
    assert again.id == first.id


async def test_usable_approved_row_is_returned_as_approved(engine, sid, service) -> None:
    sink = ga.SessionApprovalSink(sid, engine=engine)
    pending = await sink.find_or_create(_push())
    await decide(service, sid, pending.id, "allow", decided_by="admin-1")

    ref = await sink.find_or_create(_push())

    assert ref.id == pending.id
    assert ref.state == "approved"


async def test_another_sessions_approval_is_neither_found_nor_claimable(engine, sid, service) -> None:
    other = (
        CodeMinionsSessionRepository(engine=engine)
        .insert_session(user_id="u1", task="t", configuration={}, actor_name="cm-b")
        .id
    )
    approval_id = await _approved_write(engine, sid, service)
    foreign = ga.SessionApprovalSink(other, engine=engine)

    ref = await foreign.find_or_create(BodyBinding("set-2", "POST", "https://api.example.com/x", "e" * 64))

    assert ref.id != approval_id
    assert ref.state == "pending"
    assert await foreign.claim(approval_id, "req-b") is None
    row = _row(engine, approval_id)
    assert row.state == ApprovalState.APPROVED
    assert row.consumed_at is None


async def test_find_or_create_runs_off_the_loop(engine, sid, monkeypatch) -> None:
    threads: list[int] = []
    original = ApprovalService.request

    def spy(self, *args, **kwargs):
        threads.append(threading.get_ident())
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ApprovalService, "request", spy)
    await ga.SessionApprovalSink(sid, engine=engine).find_or_create(_push())
    assert threads and threads[0] != threading.get_ident()


class _RecordingExecutor(ThreadPoolExecutor):
    """A one-thread executor that counts what is submitted to it."""

    def __init__(self) -> None:
        super().__init__(max_workers=1)
        self.submits = 0

    def submit(self, fn, /, *args, **kwargs):
        self.submits += 1
        return super().submit(fn, *args, **kwargs)


async def test_sink_calls_run_on_the_lane_executor_when_one_is_given(engine, sid, service) -> None:
    executor = _RecordingExecutor()
    try:
        sink = ga.SessionApprovalSink(sid, engine=engine, executor=executor)
        ref = await sink.find_or_create(BodyBinding("set-2", "GET", "https://api.example.com/x", "e" * 64))
        assert executor.submits == 1
        await decide(service, sid, ref.id, "allow", decided_by="admin-1")
        claim = await sink.claim(ref.id, "req-1")
        assert claim is not None
        assert executor.submits == 2
    finally:
        executor.shutdown()


# --- claim ------------------------------------------------------------------------------------------------------------


async def _approved_write(engine, sid, service) -> str:
    sink = ga.SessionApprovalSink(sid, engine=engine)
    ref = await sink.find_or_create(BodyBinding("set-2", "POST", "https://api.example.com/x", "e" * 64))
    await decide(service, sid, ref.id, "allow", decided_by="admin-1")
    return ref.id


class _Checkouts:
    """Counts the engine's connections checked out of its pool right now."""

    def __init__(self, engine) -> None:
        self.out = 0
        self._lock = threading.Lock()  # the pool fires these from worker threads; a bare `+=` can lose an update
        event.listen(engine, "checkout", self._checkout)
        event.listen(engine, "checkin", self._checkin)

    def _checkout(self, *_args) -> None:
        with self._lock:
            self.out += 1

    def _checkin(self, *_args) -> None:
        with self._lock:
            self.out -= 1


async def test_claim_commits_the_consume_at_once_and_holds_no_connection(engine, sid, service) -> None:
    approval_id = await _approved_write(engine, sid, service)
    checkouts = _Checkouts(engine)

    claim = await ga.SessionApprovalSink(sid, engine=engine).claim(approval_id, "req-1")

    assert claim is not None
    assert checkouts.out == 0
    row = _row(engine, approval_id)  # read through a fresh session: the consume is already committed
    assert row.state == ApprovalState.CONSUMED
    assert row.consumed_at is not None
    assert row.consumed_by == "req-1"
    await claim.commit()
    assert _row(engine, approval_id).state == ApprovalState.CONSUMED


async def test_claim_rollback_releases_the_approval_for_the_next_request(engine, sid, service) -> None:
    approval_id = await _approved_write(engine, sid, service)
    sink = ga.SessionApprovalSink(sid, engine=engine)
    claim = await sink.claim(approval_id, "req-1")
    assert claim is not None

    await claim.rollback()
    await claim.rollback()  # a second answer is a no-op

    row = _row(engine, approval_id)
    assert row.state == ApprovalState.APPROVED
    assert row.consumed_at is None
    assert row.consumed_by is None
    assert await sink.claim(approval_id, "req-2") is not None


async def test_rollback_after_commit_changes_nothing(engine, sid, service) -> None:
    approval_id = await _approved_write(engine, sid, service)
    claim = await ga.SessionApprovalSink(sid, engine=engine).claim(approval_id, "req-1")
    await claim.commit()
    await claim.rollback()
    assert _row(engine, approval_id).state == ApprovalState.CONSUMED


async def test_claim_without_a_request_id_is_still_released(engine, sid, service) -> None:
    approval_id = await _approved_write(engine, sid, service)
    claim = await ga.SessionApprovalSink(sid, engine=engine).claim(approval_id, None)
    assert _row(engine, approval_id).consumed_by  # a generated claim id

    await claim.rollback()

    assert _row(engine, approval_id).state == ApprovalState.APPROVED


async def test_claim_of_spent_approval_is_none(engine, sid, service) -> None:
    approval_id = await _approved_write(engine, sid, service)
    sink = ga.SessionApprovalSink(sid, engine=engine)
    first = await sink.claim(approval_id, "req-1")
    await first.commit()

    assert await sink.claim(approval_id, "req-2") is None
    assert _row(engine, approval_id).consumed_by == "req-1"


async def test_claim_of_missing_row_is_none(engine, sid) -> None:
    assert await ga.SessionApprovalSink(sid, engine=engine).claim("no-such-id", "req-1") is None


class _LockNotAvailable(Exception):
    pgcode = "55P03"


async def test_claim_lock_not_available_is_none(engine, sid, service, monkeypatch) -> None:
    approval_id = await _approved_write(engine, sid, service)

    def locked(self, approval_id, claim_id, session_id=None):
        raise OperationalError("SELECT ... FOR UPDATE NOWAIT", {}, _LockNotAvailable())

    monkeypatch.setattr(ConversationDecisionRepository, "consume", locked)

    assert await ga.SessionApprovalSink(sid, engine=engine).claim(approval_id, "req-1") is None


async def test_claim_other_db_error_raises(engine, sid, service, monkeypatch) -> None:
    approval_id = await _approved_write(engine, sid, service)

    def broken(self, approval_id, claim_id, session_id=None):
        raise OperationalError("SELECT", {}, RuntimeError("connection lost"))

    monkeypatch.setattr(ConversationDecisionRepository, "consume", broken)

    with pytest.raises(OperationalError):
        await ga.SessionApprovalSink(sid, engine=engine).claim(approval_id, "req-1")
    assert _row(engine, approval_id).state == ApprovalState.APPROVED


async def test_claim_cancelled_mid_commit_is_released_when_the_commit_ends(engine, sid, service, monkeypatch) -> None:
    approval_id = await _approved_write(engine, sid, service)
    entered, go = threading.Event(), threading.Event()
    original = ConversationDecisionRepository.consume

    def slow(self, approval_id, claim_id, session_id=None):
        entered.set()
        go.wait(5)
        return original(self, approval_id, claim_id, session_id=session_id)

    monkeypatch.setattr(ConversationDecisionRepository, "consume", slow)
    task = asyncio.ensure_future(ga.SessionApprovalSink(sid, engine=engine).claim(approval_id, "req-1"))
    await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    go.set()

    for _ in range(200):
        row = _row(engine, approval_id)
        if row.state == ApprovalState.APPROVED and row.consumed_at is None:
            break
        await asyncio.sleep(0.01)
    assert row.state == ApprovalState.APPROVED
    assert row.consumed_at is None


async def test_failed_release_raises_to_the_decision(engine, sid, service, monkeypatch) -> None:
    approval_id = await _approved_write(engine, sid, service)
    claim = await ga.SessionApprovalSink(sid, engine=engine).claim(approval_id, "req-1")

    def broken(self, approval_id, claim_id, session_id=None):
        raise OperationalError("UPDATE", {}, RuntimeError("connection lost"))

    monkeypatch.setattr(ConversationDecisionRepository, "release", broken)
    monkeypatch.setattr(ga, "RELEASE_RETRY_DELAYS", (0.01,))

    with pytest.raises(OperationalError):
        await claim.rollback()
    assert _row(engine, approval_id).state == ApprovalState.CONSUMED  # the residual: an outage past the retry window


async def test_find_or_create_of_an_ended_session_answers_revoked_without_a_retry(engine, sid, monkeypatch) -> None:
    """AR-20: a session that ended is not a lost insert race: asked once, answered `revoked`."""
    CodeMinionsSessionRepository(engine=engine).revoke(sid)
    calls: list[str] = []
    original = ApprovalService.request

    def spy(self, *args, **kwargs):
        calls.append(args[0])
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ApprovalService, "request", spy)

    answer = await ga.SessionApprovalSink(sid, engine=engine).find_or_create(_push())

    assert isinstance(answer, Deny) and answer.reason is DenyReason.REVOKED
    assert calls == [sid]


async def test_tag_is_stored_on_insert_only_and_never_changes_reuse(engine, sid) -> None:
    sink = ga.SessionApprovalSink(sid, engine=engine)
    preview = {"method": "POST", "url": "https://h.example/g/r.git"}
    first = await sink.find_or_create(_push(), display=ApprovalDisplay(tool_call_id="toolu_1", request=preview))
    again = await sink.find_or_create(
        _push(), display=ApprovalDisplay(tool_call_id="toolu_2", request={"method": "POST", "url": "https://other"})
    )

    assert again.id == first.id
    row = _row(engine, first.id)
    assert row.ref("tool_call_id") == "toolu_1"
    assert row.preview == preview
    assert row.subject == binding_scope(_push())
    [requested] = _events(engine, sid)
    assert requested.kind == "approval.requested"
    assert row.ref("requested_ordinal") == requested.ordinal
    assert requested.payload == {
        "approval_id": first.id,
        "kind": "git_push",
        "scope": binding_scope(_push()),
        "parent_id": "toolu_1",
    }


async def test_an_untagged_request_stores_no_tag(engine, sid) -> None:
    ref = await ga.SessionApprovalSink(sid, engine=engine).find_or_create(_push())

    row = _row(engine, ref.id)
    [requested] = _events(engine, sid)
    assert row.ref("tool_call_id") is None
    assert row.ref("requested_ordinal") == requested.ordinal
    assert requested.payload["parent_id"] is None


# --- CR-010 through the decision: claim, audit, release ---------------------------------------------------------------

_KIND = "test-kind"
_SECRET = "released-" + "value"


class _Verifier:
    async def verify(self, token: str) -> VerifiedIdentity:
        return VerifiedIdentity(kind=_KIND, iss="iss", sub="sub-1", aud=("gw",), exp=1)


class _Kind:
    def __init__(self, sink: ga.SessionApprovalSink) -> None:
        self.sink = sink

    async def resolve(self, identity, *, lane):
        integrations = (gitlab("setting-0", "https://h.example"),)
        return CallerContext(
            Principal("u1", "p1"), integrations, self.sink, tool_call_policy=ToolCallPolicy.APPROVE_FOR_ME
        )


class _Releaser:
    async def release(self, principal, handle, facts) -> CredentialPlan:
        return CredentialPlan.bearer(_SECRET)


class _Audit:
    """A strict audit write that checks what the claim holds while it runs; `error` makes it fail."""

    def __init__(self, engine, checkouts: _Checkouts) -> None:
        self.engine, self.checkouts = engine, checkouts
        self.error: Exception | None = None
        self.seen: list[tuple[int, str]] = []

    async def record(self, records, *, strict, deadline) -> None:
        if strict:
            approval_id = next(r.approval_id for r in records if r.decision == "allow")
            self.seen.append((self.checkouts.out, _row(self.engine, approval_id).state))
            if self.error is not None:
                raise self.error


def _decider(engine, sid) -> tuple[Decider, _Audit]:
    checkouts = _Checkouts(engine)
    audit = _Audit(engine, checkouts)
    kinds = CallerKinds()
    kinds.register(_KIND, _Kind(ga.SessionApprovalSink(sid, engine=engine)))
    decider = Decider(
        catalogue=load_catalogue(),
        verifier=_Verifier(),
        kinds=kinds,
        releaser=_Releaser(),
        audit=audit,
        max_in_flight=4,
    )
    return decider, audit


_WRITE_BODY = b'{"title": "t"}'


def _write_request(request_id: str) -> E5Request:
    return E5Request(
        header_names=(),
        body_prefix=_WRITE_BODY,
        body_complete=True,
        caller_token="caller-" + "token",
        route_id="i",
        method="POST",
        raw_path="/i/h.example/api/v4/projects/1/issues",
        request_id=request_id,
    )


async def _approve_the_write(engine, sid, service, decider) -> str:
    result, _ = await decider.decide(_write_request("req-0"))
    assert isinstance(result, Deny) and result.reason is DenyReason.APPROVAL_REQUIRED
    await decide(service, sid, result.approval_id, "allow", decided_by="admin-1")
    await decider.aclose()  # drain the first decision's background work so it cannot hold a connection later
    return result.approval_id


async def test_the_claim_holds_no_connection_while_the_strict_audit_write_runs(engine, sid, service) -> None:
    decider, audit = _decider(engine, sid)
    approval_id = await _approve_the_write(engine, sid, service, decider)

    result, _ = await decider.decide(_write_request("req-1"))
    await decider.aclose()

    assert isinstance(result, Allow)
    assert audit.seen == [(0, ApprovalState.CONSUMED)]
    assert _row(engine, approval_id).consumed_by == "req-1"


async def test_failed_strict_audit_is_unavailable_and_leaves_the_approval_usable(engine, sid, service) -> None:
    decider, audit = _decider(engine, sid)
    approval_id = await _approve_the_write(engine, sid, service, decider)
    audit.error = OSError("audit db down")

    failed, _ = await decider.decide(_write_request("req-1"))
    await decider.aclose()

    assert isinstance(failed, Deny) and failed.reason is DenyReason.UNAVAILABLE
    row = _row(engine, approval_id)
    assert (row.state, row.consumed_at, row.consumed_by) == (ApprovalState.APPROVED, None, None)
    audit.error = None
    passed, _ = await decider.decide(_write_request("req-2"))
    await decider.aclose()
    assert isinstance(passed, Allow)
    assert _row(engine, approval_id).consumed_by == "req-2"


async def test_a_failed_first_release_is_retried_off_the_answer_path(engine, sid, service, monkeypatch) -> None:
    """AR-14: the audit write fails, the first release attempt fails too; the retry puts the approval back."""
    decider, audit = _decider(engine, sid)
    approval_id = await _approve_the_write(engine, sid, service, decider)
    audit.error = OSError("audit db down")
    monkeypatch.setattr(ga, "RELEASE_RETRY_DELAYS", (0.01, 0.01))
    original = ConversationDecisionRepository.release
    attempts: list[str] = []

    def flaky(self, approval_id, claim_id, session_id=None):
        attempts.append(claim_id)
        if len(attempts) == 1:
            raise OperationalError("UPDATE", {}, RuntimeError("connection lost"))
        return original(self, approval_id, claim_id, session_id=session_id)

    monkeypatch.setattr(ConversationDecisionRepository, "release", flaky)

    failed, _ = await decider.decide(_write_request("req-1"))

    assert isinstance(failed, Deny) and failed.reason is DenyReason.UNAVAILABLE
    await decider.aclose()
    assert attempts == ["req-1", "req-1"]
    row = _row(engine, approval_id)
    assert (row.state, row.consumed_at, row.consumed_by) == (ApprovalState.APPROVED, None, None)


async def test_the_release_does_not_hold_the_answer(engine, sid, service, monkeypatch) -> None:
    """AR-14: the compensating release runs in a tracked task; the answer does not wait for it."""
    decider, audit = _decider(engine, sid)
    approval_id = await _approve_the_write(engine, sid, service, decider)
    audit.error = OSError("audit db down")
    entered, go = threading.Event(), threading.Event()
    original = ConversationDecisionRepository.release

    def slow(self, approval_id, claim_id, session_id=None):
        entered.set()
        go.wait(5)
        return original(self, approval_id, claim_id, session_id=session_id)

    monkeypatch.setattr(ConversationDecisionRepository, "release", slow)

    failed, _ = await decider.decide(_write_request("req-1"))
    assert isinstance(failed, Deny) and failed.reason is DenyReason.UNAVAILABLE
    assert _row(engine, approval_id).state == ApprovalState.CONSUMED  # answered before the release ran
    go.set()
    await decider.aclose()
    assert entered.is_set()
    assert _row(engine, approval_id).state == ApprovalState.APPROVED


async def test_concurrent_identical_writes_pass_exactly_once(engine, sid, service, monkeypatch) -> None:
    decider, _ = _decider(engine, sid)
    approval_id = await _approve_the_write(engine, sid, service, decider)

    # All four requests must see the same approval before any of them can consume it.
    requests = [_write_request(f"req-{i}") for i in range(1, 5)]
    ready = asyncio.Barrier(len(requests))
    claim = ga.SessionApprovalSink.claim

    async def concurrent_claim(self, approval_id, request_id):
        await ready.wait()
        return await claim(self, approval_id, request_id)

    monkeypatch.setattr(ga.SessionApprovalSink, "claim", concurrent_claim)
    try:
        results = await asyncio.gather(*(decider.decide(request) for request in requests))
    finally:
        await decider.aclose()

    answers = [result for result, _ in results]
    assert sum(isinstance(answer, Allow) for answer in answers) == 1
    losers = [answer for answer in answers if isinstance(answer, Deny)]
    assert len(losers) == 3
    assert {(d.reason, d.approval_id) for d in losers} == {(DenyReason.APPROVAL_REQUIRED, approval_id)}
    assert _row(engine, approval_id).state == ApprovalState.CONSUMED


# --- the gateway.decision hook ----------------------------------------------------------------------------------------


def _note(**over) -> DecisionNote:
    values = {
        "decision": "deny",
        "reason": "approval_required",
        "route": "github",
        "method": "POST",
        "url": "https://api.example.com/x?a",
        "approval_id": "ap-1",
        "request_id": "req-1",
    }
    values.update(over)
    return DecisionNote(**values)


async def test_hook_appends_gateway_decision(engine, sid) -> None:
    hook = ga.SessionDecisionHook(sid, "setup", events=CodeMinionsEventRepository(engine=engine))
    await hook.decided(_note())
    await hook.decided(_note(decision="allow", reason=None, approval_id=None, request_id=None))

    events = _events(engine, sid)
    assert [e.kind for e in events] == ["gateway.decision", "gateway.decision"]
    assert events[0].payload == {
        "decision": "deny",
        "phase": "setup",
        "reason": "approval_required",
        "route": "github",
        "method": "POST",
        "url": "https://api.example.com/x?a",
        "parent_id": None,
        "approval_id": "ap-1",
        "request_id": "req-1",
    }
    assert events[1].payload == {
        "decision": "allow",
        "phase": "setup",
        "route": "github",
        "method": "POST",
        "url": "https://api.example.com/x?a",
        "parent_id": None,
    }


async def test_hook_adds_the_request_preview_only_when_the_note_carries_one(engine, sid) -> None:
    hook = ga.SessionDecisionHook(sid, "setup", events=CodeMinionsEventRepository(engine=engine))
    preview = {"method": "POST", "url": "https://api.example.com/x?a", "body": "{}", "body_bytes": 2}
    await hook.decided(_note(request=preview))
    await hook.decided(_note())

    with_preview, without = _events(engine, sid)
    assert with_preview.payload == {
        "decision": "deny",
        "phase": "setup",
        "reason": "approval_required",
        "route": "github",
        "method": "POST",
        "url": "https://api.example.com/x?a",
        "parent_id": None,
        "approval_id": "ap-1",
        "request_id": "req-1",
        "request": preview,
    }
    assert "request" not in without.payload


async def test_hook_writes_its_phase_into_the_payload(engine, sid) -> None:
    """The gateway.decision payload carries the caller's phase, so setup-time records can be grouped."""
    setup = ga.SessionDecisionHook(sid, "setup", events=CodeMinionsEventRepository(engine=engine))
    work = ga.SessionDecisionHook(sid, "work", events=CodeMinionsEventRepository(engine=engine))
    await setup.decided(_note())
    await work.decided(_note())

    assert [e.payload["phase"] for e in _events(engine, sid)] == ["setup", "work"]


async def test_hook_adds_the_tag_only_when_set(engine, sid) -> None:
    hook = ga.SessionDecisionHook(sid, "setup", events=CodeMinionsEventRepository(engine=engine))
    await hook.decided(_note(tool_call_id="toolu_1"))
    await hook.decided(_note())

    tagged, untagged = (e.payload for e in _events(engine, sid))
    assert tagged["parent_id"] == "toolu_1"
    assert {k: v for k, v in tagged.items() if k != "parent_id"} == {
        k: v for k, v in untagged.items() if k != "parent_id"
    }
    assert untagged["parent_id"] is None
    assert "tool_call_id" not in tagged


async def test_a_refused_unknown_host_is_a_gateway_decision_tagged_with_its_tool_call(engine, sid) -> None:
    hook = ga.SessionDecisionHook(sid, "work", events=CodeMinionsEventRepository(engine=engine))
    await hook.decided(_note(reason="no_integration", approval_id=None, request_id=None, tool_call_id="toolu_9"))
    await hook.decided(
        _note(reason="public_host_not_allowed", approval_id=None, request_id=None, tool_call_id="toolu_9")
    )

    first, second = _events(engine, sid)
    assert [(e.kind, e.payload["decision"], e.payload["reason"], e.payload["parent_id"]) for e in (first, second)] == [
        ("gateway.decision", "deny", "no_integration", "toolu_9"),
        ("gateway.decision", "deny", "public_host_not_allowed", "toolu_9"),
    ]


async def _fast_calls(monkeypatch, phase: str, **note_over) -> list[dict]:
    payloads: list[dict] = []

    async def append(session_id, kind, payload, **kwargs):
        payloads.append(payload)

    monkeypatch.setattr(ga, "append_backend_event", append)
    await ga.SessionDecisionHook("s1", phase).decided(_note(lane="fast", **note_over))
    return payloads


async def test_fast_lane_allow_in_setup_appends_a_decision(monkeypatch) -> None:
    (payload,) = await _fast_calls(
        monkeypatch,
        "setup",
        decision="allow",
        reason=None,
        approval_id=None,
        request_id=None,
        method="GET",
        url="https://registry.npmjs.org/left-pad",
        route="public",
    )
    assert payload == {
        "decision": "allow",
        "phase": "setup",
        "route": "public",
        "method": "GET",
        "url": "https://registry.npmjs.org/left-pad",
        "parent_id": None,
    }


async def test_fast_lane_allow_in_work_phase_appends_nothing(monkeypatch) -> None:
    assert await _fast_calls(monkeypatch, "work", decision="allow", reason=None) == []


async def test_fast_lane_deny_is_always_appended(monkeypatch) -> None:
    assert len(await _fast_calls(monkeypatch, "work", decision="deny")) == 1
    assert len(await _fast_calls(monkeypatch, "setup", decision="deny")) == 1


async def test_hook_uses_append_backend_event(monkeypatch) -> None:
    calls: list[tuple] = []

    async def append(session_id, kind, payload, **kwargs):
        calls.append((session_id, kind, payload))

    monkeypatch.setattr(ga, "append_backend_event", append)
    await ga.SessionDecisionHook("s1", "work").decided(_note())
    assert [(c[0], c[1]) for c in calls] == [("s1", "gateway.decision")]


async def test_hook_failure_is_logged_by_type_name_only(monkeypatch) -> None:
    secret_text = "detail-" + "x" * 8

    async def append(*args, **kwargs):
        raise RuntimeError(secret_text)

    warnings: list[str] = []
    monkeypatch.setattr(ga, "append_backend_event", append)
    monkeypatch.setattr(ga.logger, "warning", warnings.append)

    await ga.SessionDecisionHook("s1", "work").decided(_note())

    (line,) = warnings
    assert "RuntimeError" in line
    assert "s1" in line
    assert secret_text not in line
    assert "api.example.com" not in line


def test_core_binding_kinds_are_the_approval_kinds() -> None:
    """AR-10: a binding kind the store does not know would refuse every approval-mode write."""
    from codemie.service.integration_gateway.approvals import BINDING_KINDS

    assert set(BINDING_KINDS) == {kind.value for kind in ApprovalKind}


async def test_a_revoked_sessions_approval_is_never_used_and_ends_expired(engine, sid, service) -> None:
    """AR-1 safety net: close_pending never ran for this revoked session."""
    decider, _ = _decider(engine, sid)
    approved = await _approve_the_write(engine, sid, service, decider)
    pending = await ga.SessionApprovalSink(sid, engine=engine).find_or_create(_push())
    CodeMinionsSessionRepository(engine=engine).revoke(sid)
    released: list[str] = []
    original = _Releaser.release

    async def spy(self, principal, setting_id):
        released.append(setting_id)
        return await original(self, principal, setting_id)

    _Releaser.release = spy
    try:
        result, _ = await decider.decide(_write_request("req-1"))
        await decider.aclose()
    finally:
        _Releaser.release = original

    assert isinstance(result, Deny)
    assert released == []
    assert _row(engine, approved).consumed_at is None
    service.list(sid, state=None)  # touching the revoked session's approvals closes them
    row = _row(engine, pending.id)
    assert (row.state, row.decided_by) == (ApprovalState.CANCELLED, "session-revoked")


async def test_hook_writes_the_masked_note_url_verbatim(engine, sid) -> None:
    """AC8: the payload url is the note's E7 form, written as is."""
    hook = ga.SessionDecisionHook(sid, "setup", events=CodeMinionsEventRepository(engine=engine))
    url = "https://h.example/g/r.git/info/refs?service=git-upload-pack&x=***"
    await hook.decided(_note(decision="allow", reason=None, approval_id=None, url=url))

    assert _events(engine, sid)[0].payload["url"] == url
