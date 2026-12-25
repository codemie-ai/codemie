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

"""Approval notices: the decision hook, its recovery by the reconcile pass, and delivery only once the session is
deliverable again (spec "Approval decisions", AC10). Runs the real outbox host channel against the fake host."""

from __future__ import annotations

import base64
from unittest.mock import patch

import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel

from tests.codemie.service.codeminions.approval_decisions import decide
from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository, RowEnd
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    ApprovalKind,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    OutboxState,
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    utcnow,
)
from codemie.service.codeminions.approval_notice import APPROVAL_KIND, ApprovalNotices, scope_summary
from codemie.service.codeminions.approvals import ApprovalConflict, ApprovalService
from codemie.service.codeminions.channel import tokens
from codemie.service.codeminions.channel.host_channel import OutboxHostChannel
from codemie.service.codeminions.channel.outbox import CHECKPOINT_KIND, approval_message_id, control_message_id
from codemie.service.codeminions.sessions.reconcile import Reconciler
from codemie.service.codeminions.sessions.reconcile_channel import ChannelSteps
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService
from codemie.service.codeminions.sessions.snapshots import SnapshotEngine
from codemie.service.codeminions.sandbox.values import Actor
from codemie.service.encryption.encryption_factory import EncryptionFactory
from tests.codemie.service.codeminions.channel.fake_host import FakeRouter
from tests.codemie.service.codeminions.sessions.conftest import RUNNING, SUSPENDED, FakePort, FakeRuntime
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.codeminions_approval_rows import DECISION_TABLES
from tests.codemie.service.codeminions.minion_clock import SKEWS, skew_suspend_clock

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
    CodeMinionsOutboxMessage.__table__,
    *DECISION_TABLES,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
]
ACTOR = "cm-actor-1"
FLAG = "codemie.configs.customer_config.CustomerConfig.is_feature_enabled"


class FakeKms:
    def encrypt(self, data):
        return "kms:" + base64.b64encode(data[::-1].encode()).decode()

    def decrypt(self, data):
        return base64.b64decode(data.removeprefix("kms:").encode()).decode()[::-1]


@pytest.fixture(autouse=True)
def kms(monkeypatch):
    monkeypatch.setattr(EncryptionFactory, "get_current_encryption_service", classmethod(lambda cls: FakeKms()))
    tokens.clear_cache()
    yield
    tokens.clear_cache()


@pytest.fixture(autouse=True)
def flag_on():
    with patch(FLAG, return_value=True) as flag:
        yield flag


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


class HeldResume:
    """A resume that only records the request (the test performs it later, or never)."""

    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[str] = []
        self.error = error

    async def __call__(self, session_id: str) -> None:
        self.calls.append(session_id)
        if self.error is not None:
            raise self.error


class World:
    """One claimed session with its fake host, the real outbox channel, the session service and the approvals."""

    def __init__(self, engine, state: str = SessionState.SUSPENDED, hello_due: bool = False) -> None:
        self.engine = engine
        token = tokens.new_token()
        with Session(engine) as db:
            session = CodeMinionsSession(user_id="u", task="t", state=state, phase=SessionPhase.WORK, size="standard")
            db.add(session)
            db.flush()
            binding = CodeMinionsBinding(
                session_id=session.id,
                actor_name=ACTOR,
                actor_uid="actor-uid-1",
                token_enc=tokens.seal(token),
                bound_session_id=session.id,
                claimed_at=utcnow(),
                hello_due=hello_due,
            )
            db.add(binding)
            db.commit()
            self.sid, self.binding_id = session.id, binding.id
        router = FakeRouter()
        self.host = router.add(ACTOR, self.sid)
        self.host.claim(token)
        with Session(engine) as db:
            db.add(
                CodeMinionsChannelPosition(
                    session_id=self.sid, generation=1, stream=self.host.stream, stored_seq=0, acked_seq=0
                )
            )
            db.commit()
        self.port = FakePort()
        actor_state = SUSPENDED if state == SessionState.SUSPENDED else RUNNING
        self.port.actors[ACTOR] = Actor(
            name=ACTOR, uid="actor-uid-1", state=actor_state, create_time=utcnow(), template="tpl", source_snapshot=None
        )
        self.runtime = FakeRuntime(self.port)
        self.repo = CodeMinionsSessionRepository(engine=engine)
        self.approvals = CodeMinionsApprovalRepository(engine=engine)
        self.channel = OutboxHostChannel(router.client(), router.address_of, engine=engine)
        self.snapshots = SnapshotEngine(self.repo, self.runtime, self.channel)
        self.sessions = CodeMinionsSessionService(self.repo, self.runtime, self.channel, self.snapshots)

    def notices(self, resume=None) -> ApprovalNotices:
        return ApprovalNotices(self.repo, self.channel, resume or self.sessions.resume, engine=self.engine)

    def service(self, notices: ApprovalNotices | None = None) -> ApprovalService:
        return ApprovalService(self.approvals, self.repo, notices)

    def reconciler(self, notices: ApprovalNotices | None = None) -> Reconciler:
        steps = ChannelSteps(self.repo, self.runtime, self.snapshots, notices=notices, approvals=self.approvals)
        return Reconciler(self.repo, self.runtime, self.snapshots, channel=steps)

    def request(self, scope: dict | None = None) -> str:
        view = self.service().request(self.sid, "authz", "/push", ApprovalKind.GIT_PUSH, scope or {"branch": "main"})
        return view.id

    def rows(self) -> list[CodeMinionsOutboxMessage]:
        """The session's approval notice rows in any state (a suspend's checkpoint row is left out)."""
        with Session(self.engine) as db:
            rows = outbox_repo.pending_in_order(db, self.sid, states=list(OutboxState))
        return [r for r in rows if r.kind == APPROVAL_KIND]

    def received(self) -> list[dict]:
        return [m for m in self.host.received if m["kind"] == APPROVAL_KIND]

    def owner_hello(self) -> None:
        """What the owner's ``hello`` leaves behind: the binding with no ``hello`` due."""
        with Session(self.engine) as db:
            db.exec(update(CodeMinionsBinding).where(CodeMinionsBinding.id == self.binding_id).values(hello_due=False))
            db.commit()

    async def suspend(self) -> None:
        """A real suspend: ``work -> suspending`` with its ``suspend`` snapshot row and checkpoint row, then the
        step's end at ``suspended`` with the row ``ready`` (what the host's ``checkpoint_done`` leads to)."""
        await self.sessions.suspend(self.sid)
        s = self.repo.get(self.sid)
        assert self.repo.end_step(
            self.sid, s.step_message_id, SessionState.SUSPENDED, RowEnd(s.snapshot_in_progress, SnapshotRowState.READY)
        )
        self.port.set_actor_status(ACTOR, SUSPENDED)

    def suspend_began(self) -> None:
        """What a suspend's start writes to the outbox: a ``suspend`` snapshot row and its checkpoint row, which ends
        ``lost`` (as an ended snapshot's rows do) so delivery never sends it."""
        with Session(self.engine) as db:
            row = CodeMinionsSessionSnapshot(
                session_id=self.sid, tag_name="tag-suspend", reason=SnapshotReason.SUSPEND, state=SnapshotRowState.READY
            )
            db.add(row)
            db.flush()
            outbox_repo.insert_message(
                db, self.sid, control_message_id(row.id), CHECKPOINT_KIND, {"reason": "suspend"}, snapshot_id=row.id
            )
            [checkpoint] = [r for r in outbox_repo.pending_in_order(db, self.sid) if r.kind == CHECKPOINT_KIND]
            outbox_repo.set_state(db, checkpoint, OutboxState.LOST)
            db.commit()


async def test_decision_on_suspended_session_resumes_then_delivers_once(engine):
    world = World(engine)
    approval_id = world.request()
    held = HeldResume()

    view = await decide(world.service(world.notices(held)), world.sid, approval_id, "allow", "admin-1")
    await world.channel.deliver(world.sid)

    rows = world.rows()
    assert [(r.message_id, r.kind, r.state) for r in rows] == [
        (approval_message_id(approval_id), APPROVAL_KIND, OutboxState.PENDING)
    ]
    assert rows[0].payload == {"approval_id": approval_id, "decision": "approved", "scope_summary": "git_push: branch"}
    assert held.calls == [world.sid]
    assert world.received() == []  # never while suspended

    await world.sessions.resume(world.sid)
    assert world.repo.get(world.sid).state == SessionState.WORK
    await world.channel.deliver(world.sid)
    assert world.received() == []  # hello due: the owner sends it first

    world.owner_hello()
    await world.channel.deliver(world.sid)
    await world.notices().decided(view)  # a repeated hook writes no second row
    await world.channel.deliver(world.sid)

    assert [m["message_id"] for m in world.received()] == [approval_message_id(approval_id)]
    assert [r.state for r in world.rows()] == [OutboxState.ACCEPTED]


async def test_decision_whose_hook_never_ran_is_recovered_by_one_reconcile_pass(engine):
    world = World(engine)
    approval_id = world.request()
    await decide(world.service(), world.sid, approval_id, "deny", "admin-1")  # no-op hook: nothing written
    assert world.rows() == []

    await world.reconciler(world.notices()).run_pass()

    assert world.repo.get(world.sid).state == SessionState.WORK
    assert [(r.message_id, r.state) for r in world.rows()] == [(approval_message_id(approval_id), OutboxState.PENDING)]
    assert world.rows()[0].payload["decision"] == "denied"
    world.owner_hello()
    await world.reconciler(world.notices()).run_pass()  # a second pass writes and resumes nothing more
    await world.channel.deliver(world.sid)
    assert [m["message_id"] for m in world.received()] == [approval_message_id(approval_id)]
    assert len(world.rows()) == 1
    assert world.port.count("resume") == 1


async def test_row_written_but_resume_crashed_is_resumed_by_the_reconcile_pass(engine):
    world = World(engine)
    approval_id = world.request()
    crashed = HeldResume(error=RuntimeError("pod killed"))
    world.suspend_began()  # the suspend began before the decision

    await decide(world.service(world.notices(crashed)), world.sid, approval_id, "allow", "admin-1")
    assert world.repo.get(world.sid).state == SessionState.SUSPENDED
    assert [r.state for r in world.rows()] == [OutboxState.PENDING]

    await world.reconciler(world.notices()).run_pass()

    assert world.repo.get(world.sid).state == SessionState.WORK
    world.owner_hello()
    await world.channel.deliver(world.sid)
    assert [m["message_id"] for m in world.received()] == [approval_message_id(approval_id)]


async def test_pending_row_decided_before_the_suspension_does_not_resume(engine):
    world = World(engine)
    approval_id = world.request()
    await decide(world.service(world.notices(HeldResume())), world.sid, approval_id, "allow", "admin-1")
    world.suspend_began()  # suspended again after the decision

    await world.reconciler(world.notices()).run_pass()

    assert world.repo.get(world.sid).state == SessionState.SUSPENDED
    assert world.port.count("resume") == 0
    assert [r.state for r in world.rows()] == [OutboxState.PENDING]


async def test_decision_while_suspending_is_recovered_once_the_session_is_suspended(engine):
    world = World(engine)
    approval_id = world.request()
    world.suspend_began()  # the suspend began before the decision
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession).where(CodeMinionsSession.id == world.sid).values(state=SessionState.SUSPENDING)
        )
        db.commit()
    held = HeldResume()
    await decide(world.service(world.notices(held)), world.sid, approval_id, "allow", "admin-1")
    assert held.calls == []  # not suspended yet: the hook does not resume
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession).where(CodeMinionsSession.id == world.sid).values(state=SessionState.SUSPENDED)
        )
        db.commit()

    await world.reconciler(world.notices()).run_pass()

    assert world.repo.get(world.sid).state == SessionState.WORK
    assert world.port.count("resume") == 1


@pytest.mark.parametrize("skew", SKEWS)
async def test_decision_after_a_real_suspend_is_recovered_under_pod_skew(engine, monkeypatch, skew):
    skew_suspend_clock(monkeypatch, skew)
    world = World(engine, state=SessionState.WORK)
    approval_id = world.request()
    await world.suspend()
    crashed = HeldResume(error=RuntimeError("pod killed"))
    await decide(world.service(world.notices(crashed)), world.sid, approval_id, "allow", "admin-1")
    assert world.repo.get(world.sid).state == SessionState.SUSPENDED

    await world.reconciler(world.notices()).run_pass()

    assert world.repo.get(world.sid).state == SessionState.WORK
    assert world.port.count("resume") == 1


@pytest.mark.parametrize("skew", SKEWS)
async def test_notice_queued_before_a_real_suspend_does_not_resume_under_pod_skew(engine, monkeypatch, skew):
    skew_suspend_clock(monkeypatch, skew)
    world = World(engine, state=SessionState.WORK, hello_due=True)  # hello due: the notice stays pending
    approval_id = world.request()
    await decide(world.service(world.notices(HeldResume())), world.sid, approval_id, "allow", "admin-1")
    await world.suspend()

    await world.reconciler(world.notices()).run_pass()

    assert world.repo.get(world.sid).state == SessionState.SUSPENDED
    assert world.port.count("resume") == 0
    assert [(r.message_id, r.state) for r in world.rows()] == [(approval_message_id(approval_id), OutboxState.PENDING)]


async def test_decision_on_work_session_is_delivered_at_once_without_resume(engine):
    world = World(engine, state=SessionState.WORK)
    approval_id = world.request()
    held = HeldResume()

    await decide(world.service(world.notices(held)), world.sid, approval_id, "allow", "admin-1")

    assert held.calls == []
    assert [m["message_id"] for m in world.received()] == [approval_message_id(approval_id)]
    assert [r.state for r in world.rows()] == [OutboxState.ACCEPTED]


async def test_reconcile_pass_without_notices_writes_no_row(engine):
    world = World(engine)
    approval_id = world.request()
    await decide(world.service(), world.sid, approval_id, "allow", "admin-1")

    await world.reconciler().run_pass()

    assert world.rows() == []
    assert world.repo.get(world.sid).state == SessionState.SUSPENDED


async def test_decision_of_a_stopped_session_is_not_recovered(engine):
    # Decided while the session was live, then stopped: a stopped session takes no new approval (AR-1).
    world = World(engine, state=SessionState.WORK)
    approval_id = world.request()
    await decide(world.service(), world.sid, approval_id, "allow", "admin-1")
    with Session(engine) as db:
        db.get(CodeMinionsSession, world.sid).state = SessionState.STOPPED
        db.commit()

    await world.reconciler(world.notices()).run_pass()

    assert world.rows() == []


def test_scope_summary_names_kind_and_keys_never_values():
    summary = scope_summary("http_write", {"url": "https://h/?k=secret-value", "method": "POST", "body": {"x": 1}})

    assert summary == "http_write: body, method, url"
    assert "secret-value" not in summary


def test_scope_summary_is_bounded():
    summary = scope_summary("http_write", {f"key-{i:03d}": i for i in range(200)})

    assert len(summary) <= 200
    assert summary.endswith("...")


async def test_a_stopped_session_takes_no_new_approval_or_decision(engine):
    world = World(engine, state=SessionState.WORK)
    approval_id = world.request()
    with Session(engine) as db:
        db.get(CodeMinionsSession, world.sid).state = SessionState.STOPPED
        db.commit()

    with pytest.raises(ApprovalConflict):
        await decide(world.service(), world.sid, approval_id, "allow", "admin-1")
    with pytest.raises(ApprovalConflict):
        world.request()
