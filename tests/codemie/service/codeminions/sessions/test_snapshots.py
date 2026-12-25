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

"""CodeMinions snapshot engine and hooks (spec "Snapshots", "Hooks", failure table; AC3, AC4, AC5, AC9, AC13)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel, select

from codemie.configs import config
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_session_repository import (
    CodeMinionsSessionRepository,
    ControlMessage,
    SnapshotStart,
)
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsOutboxMessage,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    OutboxState,
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    SnapshotStep,
    utcnow,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.sessions.user_kinds import LIMIT_REASON
from codemie.service.codeminions.sessions.service import (
    CodeMinionsSessionService,
    StartRequest,
)
from codemie.service.codeminions.channel.outbox import (
    agent_message_id,
    control_message_id,
    deliverable,
    interrupt_message_id,
    stop_step_message_id,
)
from codemie.service.codeminions.sessions.settle import ActorUnsettled
from codemie.service.codeminions.sessions.snapshots import (
    KIND_AGENT,
    KIND_CHECKPOINT,
    KIND_STOP,
    ResumeOutcome,
    SnapshotEngine,
    _AwaitedReply,
)
from codemie.service.codeminions.sandbox.capabilities import Capabilities
from codemie.service.codeminions.sandbox.errors import InvalidState, NotFound, OutcomeUnknown, ProviderError
from codemie.service.codeminions.sandbox.naming import is_codemie_name, new_name
from codemie.service.codeminions.sandbox.values import Readiness, SandboxState
from tests.codemie.service.codeminions.sessions.conftest import (
    CRASHED,
    RUNNING,
    SUSPENDED,
    DrainingSnapshotEngine,
    outbox_rows,
)
from tests.codemie.service.codeminions.loop_guard import watch_loop
from tests.codemie.sqlite_harness import constrained_sqlite_engine
from tests.codemie.codeminions_approval_rows import DECISION_TABLES
from codemie.rest_api.models.codeminions_quota import CodeMinionsPendingAnswer

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsPendingAnswer.__table__,
    *DECISION_TABLES,
]
USER = User(id="admin-1", username="admin")


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(engine=engine)


@pytest.fixture
def service(repo, fake_runtime, fake_host):
    return CodeMinionsSessionService(repo, fake_runtime, fake_host)


@pytest.fixture
def snapshots(repo, engine, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host, CodeMinionsApprovalRepository(engine=engine))


async def _started(service, repo, fake_port, fake_host) -> tuple[str, str]:
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    fake_port.calls.clear()
    fake_host.calls.clear()
    return view.id, view.actor_name


async def _in_work(service, repo, snapshots, fake_port, fake_host) -> tuple[str, str]:
    """A session past its phase switch, with the port and host logs cleared."""
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)
    await snapshots.checkpoint_done(actor)
    assert repo.get(session_id).state == SessionState.WORK
    fake_port.calls.clear()
    fake_host.calls.clear()
    return session_id, actor


def _rows(engine, session_id) -> list[CodeMinionsSessionSnapshot]:
    with Session(engine) as db:
        statement = (
            select(CodeMinionsSessionSnapshot)
            .where(CodeMinionsSessionSnapshot.session_id == session_id)
            .order_by(CodeMinionsSessionSnapshot.taken_at)
        )
        return list(db.exec(statement).all())


def _age_rows(engine, session_id, seconds: int) -> None:
    """Move every row of the session back in time (the interval counts from the last attempt)."""
    with Session(engine) as db:
        for row in db.exec(
            select(CodeMinionsSessionSnapshot).where(CodeMinionsSessionSnapshot.session_id == session_id)
        ).all():
            db.exec(
                update(CodeMinionsSessionSnapshot)
                .where(CodeMinionsSessionSnapshot.id == row.id)
                .values(taken_at=row.taken_at - timedelta(seconds=seconds))
            )
        db.commit()


def _ready_on_tag(fake_port) -> None:
    """Make every new tag read READY as soon as it is taken."""
    original = fake_port.snapshot

    async def snapshot(name, actor):
        await original(name, actor)
        fake_port.set_snapshot_readiness(name, Readiness.READY)
        return fake_port.snapshots[name]

    fake_port.snapshot = snapshot


def _port_methods(fake_port) -> list[str]:
    return [c[0] for c in fake_port.calls]


def _mutations(fake_port) -> list[str]:
    """Port calls without the re-reads of older ``pending`` rows that follow the clearing update."""
    return [m for m in _port_methods(fake_port) if m != "get_snapshot"]


def _host_events(fake_host) -> list[str]:
    return [c[2] if c[0] == "send" else c[0] for c in fake_host.calls]


# --- phase switch (AC3) -------------------------------------------------------------------------------------------


async def test_setup_done_switches_phase_and_starts_phase_switch_snapshot(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)

    await snapshots.setup_done(actor)

    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    assert session.phase == SessionPhase.WORK
    assert session.snapshot_step == SnapshotStep.HOST
    [row] = _rows(engine, session_id)
    assert row.reason == SnapshotReason.PHASE_SWITCH
    assert row.state == SnapshotRowState.TAKING
    assert row.template_name == "tpl-a"
    assert is_codemie_name(row.tag_name)
    assert session.snapshot_in_progress == row.id
    assert fake_port.calls == []
    assert _host_events(fake_host) == ["deliver"]
    assert fake_host.calls[0][1] == UUID(session_id)


async def test_setup_done_writes_its_control_row_and_one_agent_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    binding = repo.open_binding(session_id)

    await snapshots.setup_done(actor)

    marker = repo.get(session_id).snapshot_in_progress
    control, agent = outbox_rows(engine, session_id)
    assert (control.kind, control.snapshot_id, control.message_id) == (
        KIND_CHECKPOINT,
        marker,
        control_message_id(marker),
    )
    assert control.payload == {"reason": SnapshotReason.PHASE_SWITCH.value}
    assert (agent.kind, agent.snapshot_id, agent.message_id) == (KIND_AGENT, None, agent_message_id(binding.id))
    assert agent.payload == {"content": [{"type": "text", "text": repo.get(session_id).task}], "options": {}}
    assert fake_host.calls == [("deliver", UUID(session_id))]


async def _started_files_first(service) -> tuple[str, str]:
    view = await service.start(USER, StartRequest("task", {"files_first": True}, template="tpl-a"))
    return view.id, view.actor_name


async def test_a_files_first_session_whose_host_takes_no_files_fails_before_its_task_is_sent(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _started_files_first(service)
    assert repo.record_hello(repo.open_binding(session_id).id, 1, supports_files=False)

    await snapshots.setup_done(actor)

    session = repo.get(session_id)
    assert (session.state, session.failure_reason) == (SessionState.FAILED, "files_unsupported")
    assert not [row for row in outbox_rows(engine, session_id) if row.kind == KIND_AGENT]  # the task never went


async def test_a_files_first_session_whose_host_takes_files_sends_its_task(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _started_files_first(service)
    assert repo.record_hello(repo.open_binding(session_id).id, 1, supports_files=True)

    await snapshots.setup_done(actor)

    assert repo.get(session_id).state == SessionState.WORK
    assert [row for row in outbox_rows(engine, session_id) if row.kind == KIND_AGENT]


async def test_a_files_first_session_with_no_hello_yet_falls_back_to_sending_its_task(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _started_files_first(service)  # no hello: the capability is unknown

    await snapshots.setup_done(actor)

    assert repo.get(session_id).state == SessionState.WORK
    assert [row for row in outbox_rows(engine, session_id) if row.kind == KIND_AGENT]


async def test_a_session_not_started_for_files_is_never_refused_for_them(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    assert repo.record_hello(repo.open_binding(session_id).id, 1, supports_files=False)

    await snapshots.setup_done(actor)

    assert repo.get(session_id).state == SessionState.WORK


async def test_checkpoint_done_records_the_reply_position_on_the_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)

    await snapshots.checkpoint_done(actor, position=(2, 17))

    [row] = _rows(engine, session_id)
    assert (row.checkpoint_generation, row.checkpoint_seq) == (2, 17)


# --- the contract version a snapshot records -------------------------------------------------------------------------


async def test_a_snapshot_records_its_bindings_version(
    service, repo, snapshots, engine, fake_port, fake_host, synthetic_contract
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    assert repo.record_hello(repo.open_binding(session_id).id, synthetic_contract, supports_files=False)

    await snapshots.setup_done(actor)

    [row] = _rows(engine, session_id)
    assert row.contract_version == synthetic_contract
    await snapshots.checkpoint_done(actor)
    [row] = _rows(engine, session_id)
    assert row.contract_version == synthetic_contract


async def test_a_hello_recorded_after_setup_done_reaches_the_snapshot_at_the_backend_step(
    service, repo, snapshots, engine, fake_port, fake_host, synthetic_contract
):
    """``setup_done`` can begin the phase-switch snapshot while the first ``hello`` is held: the row has no version
    at begin, and the backend step records the one the ``hello`` stored meanwhile."""
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)
    [row] = _rows(engine, session_id)
    assert row.contract_version is None
    assert repo.record_hello(repo.open_binding(session_id).id, synthetic_contract, supports_files=False)

    await snapshots.checkpoint_done(actor)

    [row] = _rows(engine, session_id)
    assert row.state == SnapshotRowState.PENDING
    assert row.contract_version == synthetic_contract


async def test_checkpoint_done_runs_durable_suspend_tag_resume_then_hello_and_agent(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)
    fake_host.calls.clear()

    await snapshots.checkpoint_done(actor)

    [row] = _rows(engine, session_id)
    assert _port_methods(fake_port) == ["suspend", "snapshot", "resume"]
    assert fake_port.calls[1] == ("snapshot", row.tag_name)
    assert _host_events(fake_host) == ["hello"]  # session.agent is the outbox row setup_done wrote
    assert len(outbox_rows(engine, session_id, KIND_AGENT)) == 1
    assert row.state == SnapshotRowState.PENDING
    assert row.uid == fake_port.snapshots[row.tag_name].uid
    assert row.template_name == "tpl-a"
    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    assert session.snapshot_in_progress is None
    assert session.snapshot_step is None
    assert fake_port.actors[actor].state == RUNNING


async def test_suspend_is_durable(service, repo, snapshots, fake_port, fake_host):
    seen = {}
    original = fake_port.suspend

    async def suspend(name, durable=False):
        seen["durable"] = durable
        return await original(name, durable=durable)

    fake_port.suspend = suspend
    _session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)
    await snapshots.checkpoint_done(actor)
    assert seen == {"durable": True}


async def test_row_is_ready_when_port_reports_ready(service, repo, snapshots, engine, fake_port, fake_host):
    _ready_on_tag(fake_port)
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)
    await snapshots.checkpoint_done(actor)
    [row] = _rows(engine, session_id)
    assert row.state == SnapshotRowState.READY


# --- replies outside their step (AC13) ----------------------------------------------------------------------------


async def test_repeated_checkpoint_done_makes_no_port_call(service, repo, snapshots, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await snapshots.checkpoint_done(actor)
    assert fake_port.calls == []
    assert fake_host.calls == []


async def test_checkpoint_done_in_backend_step_makes_no_port_call(service, repo, snapshots, fake_port, fake_host):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)
    session = repo.get(session_id)
    assert repo.accept_reply(session_id, session.snapshot_in_progress)
    await snapshots.checkpoint_done(actor)
    assert fake_port.calls == []


async def test_setup_done_outside_starting_makes_no_port_call(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await snapshots.setup_done(actor)
    assert fake_port.calls == []
    assert fake_host.calls == []
    assert len(_rows(engine, session_id)) == 1


# --- failed setup (4h AC11) ----------------------------------------------------------------------------------------

_FAILED_SETUP = "failed: git clone https://u:s3cr3t-tok@h/r exited 128 " + "x" * 300


def _logged(log) -> str:
    return "\n".join(str(arg) for c in log.method_calls for arg in c.args)


async def test_a_failed_setup_deletes_the_sandbox_and_ends_the_session_failed(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    binding = repo.open_binding(session_id)

    with patch("codemie.service.codeminions.sessions.snapshots.logger") as log:
        await snapshots.setup_done(actor, ok=False, result=_FAILED_SETUP)

    session = repo.get(session_id)
    assert session.state == SessionState.FAILED
    assert session.snapshot_in_progress is None
    assert actor not in fake_port.actors
    assert _port_methods(fake_port) == ["delete"]
    assert repo.open_binding(session_id) is None
    ended = repo.binding(session_id)
    assert (ended.id, ended.ended_at is not None) == (binding.id, True)
    assert _rows(engine, session_id) == []
    assert outbox_rows(engine, session_id, KIND_AGENT) == []
    assert outbox_rows(engine, session_id, KIND_CHECKPOINT) == []
    logged = _logged(log)
    redacted = "failed: git clone https://h/r exited 128 " + "x" * 300
    assert redacted[:200] in logged
    assert redacted[:201] not in logged  # cut to 200 characters
    assert "s3cr3t-tok" not in logged


async def test_a_failed_setup_whose_delete_fails_stays_starting(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    binding = repo.open_binding(session_id)
    fake_port.fail("delete", ProviderError("boom"), always=True)

    await snapshots.setup_done(actor, ok=False, result="failed: timeout")

    session = repo.get(session_id)
    assert session.state == SessionState.STARTING
    assert session.snapshot_in_progress is None
    assert repo.open_binding(session_id).id == binding.id
    assert _rows(engine, session_id) == []
    assert outbox_rows(engine, session_id, KIND_AGENT) == []


async def test_a_failed_setup_in_work_is_ignored_and_keeps_the_sandbox(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    binding = repo.open_binding(session_id)

    await snapshots.setup_done(actor, ok=False, result="failed: timeout")

    assert fake_port.calls == []
    assert actor in fake_port.actors
    assert repo.get(session_id).state == SessionState.WORK
    assert repo.open_binding(session_id).id == binding.id


async def test_a_failed_setup_during_a_snapshot_is_ignored_and_keeps_the_sandbox(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)
    in_progress = repo.get(session_id).snapshot_in_progress
    assert in_progress is not None
    with Session(engine) as db:  # a `starting` session with a snapshot in progress
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == session_id)
            .values(state=SessionState.STARTING, phase=SessionPhase.SETUP)
        )
        db.commit()
    binding = repo.open_binding(session_id)
    fake_port.calls.clear()

    await snapshots.setup_done(actor, ok=False, result="failed: timeout")

    assert fake_port.calls == []
    assert actor in fake_port.actors
    session = repo.get(session_id)
    assert (session.state, session.snapshot_in_progress) == (SessionState.STARTING, in_progress)
    assert repo.open_binding(session_id).id == binding.id


async def test_session_stopped_outside_stopping_makes_no_port_call(service, repo, snapshots, fake_port, fake_host):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)
    await snapshots.session_stopped(actor)
    assert fake_port.calls == []
    assert repo.get(session_id).snapshot_step == SnapshotStep.HOST


async def test_hook_for_unknown_actor_is_ignored(snapshots, fake_port, fake_host):
    await snapshots.checkpoint_done("cm-unknown")
    assert fake_port.calls == []
    assert fake_host.calls == []


# --- failure table (AC9) ------------------------------------------------------------------------------------------


async def test_failed_phase_switch_tag_resumes_then_hello_then_agent(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)
    fake_host.calls.clear()
    fake_port.fail("snapshot", ProviderError("boom"))

    await snapshots.checkpoint_done(actor)

    [row] = _rows(engine, session_id)
    assert row.state == SnapshotRowState.FAILED
    assert _port_methods(fake_port) == ["suspend", "snapshot", "resume"]
    assert _host_events(fake_host) == ["hello"]
    assert len(outbox_rows(engine, session_id, KIND_AGENT)) == 1
    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    assert session.snapshot_in_progress is None
    assert fake_port.actors[actor].state == RUNNING


async def test_failed_phase_switch_tag_leaves_row_failed_and_session_work(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _begin_phase_switch(repo, snapshots, session_id)
    fake_host.calls.clear()
    fake_port.fail("snapshot", ProviderError("boom"))

    await snapshots.checkpoint_done(actor)

    rows = _rows(engine, session_id)
    assert rows[1].state == SnapshotRowState.FAILED
    assert repo.get(session_id).state == SessionState.WORK
    assert _host_events(fake_host) == ["hello"]


async def test_unknown_tag_outcome_leaves_row_uncertain_without_uid(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)
    fake_port.fail("snapshot", OutcomeUnknown("tag"))

    await snapshots.checkpoint_done(actor)

    [row] = _rows(engine, session_id)
    assert row.state == SnapshotRowState.UNCERTAIN
    assert row.uid is None
    assert repo.get(session_id).state == SessionState.WORK


async def test_failed_durable_suspend_fails_row_and_keeps_work(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)
    fake_host.calls.clear()
    fake_port.fail("suspend", ProviderError("boom"))

    await snapshots.checkpoint_done(actor)

    [row] = _rows(engine, session_id)
    assert row.state == SnapshotRowState.FAILED
    assert fake_port.count("snapshot") == 0
    assert fake_port.count("resume") == 0  # the actor still reads running
    assert _host_events(fake_host) == ["hello"]
    assert len(outbox_rows(engine, session_id, KIND_AGENT)) == 1
    assert repo.get(session_id).state == SessionState.WORK


async def test_failed_resume_after_phase_switch_tag_fails_session(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _begin_phase_switch(repo, snapshots, session_id)
    fake_host.calls.clear()
    fake_port.fail("resume", ProviderError("boom"))

    await snapshots.checkpoint_done(actor)

    session = repo.get(session_id)
    assert session.state == SessionState.FAILED
    assert session.snapshot_in_progress is None
    assert _rows(engine, session_id)[1].state == SnapshotRowState.PENDING
    assert fake_host.calls == []


async def test_failed_resume_after_failed_tag_fails_session(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)
    fake_host.calls.clear()
    fake_port.fail("snapshot", ProviderError("boom"))
    fake_port.fail("resume", ProviderError("boom"))

    await snapshots.checkpoint_done(actor)

    assert repo.get(session_id).state == SessionState.FAILED
    assert _rows(engine, session_id)[0].state == SnapshotRowState.FAILED
    assert fake_host.calls == []


# --- suspend and stop reasons (backend step for Task 7) -----------------------------------------------------------


def _begin(repo, session_id, reason, to_state) -> str:
    session = repo.get(session_id)
    snapshot_id = repo.begin_snapshot(
        session_id, session.version, reason, f"cm-tag-{reason}", SnapshotStart(to_state=to_state)
    )
    assert snapshot_id is not None
    return snapshot_id


async def _begin_phase_switch(repo, snapshots, session_id) -> str:
    """Begin a phase-switch row directly, without the setup step that normally begins it."""
    session = repo.get(session_id)
    snapshot_id = repo.begin_snapshot(
        session_id,
        session.version,
        SnapshotReason.PHASE_SWITCH,
        new_name(),
        SnapshotStart(template_name=session.template),
        message=ControlMessage(KIND_CHECKPOINT, {"reason": SnapshotReason.PHASE_SWITCH.value}),
    )
    assert snapshot_id is not None
    await snapshots.deliver(session_id)
    return snapshot_id


async def test_suspend_snapshot_leaves_sandbox_suspended_without_hello(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _begin(repo, session_id, SnapshotReason.SUSPEND, SessionState.SUSPENDING)

    await snapshots.checkpoint_done(actor)

    assert _mutations(fake_port) == ["suspend", "snapshot"]
    assert fake_port.actors[actor].state == SUSPENDED
    assert repo.get(session_id).state == SessionState.SUSPENDED
    assert fake_host.calls == []
    assert _rows(engine, session_id)[-1].state == SnapshotRowState.PENDING


async def test_failed_suspend_snapshot_resumes_hello_and_returns_to_work(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _begin(repo, session_id, SnapshotReason.SUSPEND, SessionState.SUSPENDING)
    fake_port.fail("snapshot", ProviderError("boom"))

    await snapshots.checkpoint_done(actor)

    assert _mutations(fake_port) == ["suspend", "snapshot", "resume"]
    assert _host_events(fake_host) == ["hello"]
    assert repo.get(session_id).state == SessionState.WORK
    assert _rows(engine, session_id)[-1].state == SnapshotRowState.FAILED


async def _stop_step(repo, snapshots, fake_port, fake_host, session_id, actor) -> str:
    """Begin the pre-stop snapshot and answer it: the session is in the ``session.stop`` step (no marker, no row).
    Returns the ``stop`` row's id; the port and host logs are cleared."""
    stop_row_id = _begin(repo, session_id, SnapshotReason.STOP, SessionState.STOPPING)
    await snapshots.checkpoint_done(actor)
    session = repo.get(session_id)
    assert (session.step_kind, session.snapshot_in_progress) == (KIND_STOP, None)
    fake_port.calls.clear()
    fake_host.calls.clear()
    return stop_row_id


async def test_idle_work_stop_snapshots_before_session_stop(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    binding = repo.open_binding(session_id)
    assert repo.record_hello(
        binding.id, repo.get(session_id).version, supports_files=False
    )  # a claimed channel, no hello due

    # 1. The pre-stop snapshot: session.checkpoint under the ``stop`` marker, then suspend, tag, resume and hello.
    await service.stop(session_id)
    session = repo.get(session_id)
    stop_row = repo.get_snapshot(session.snapshot_in_progress)
    assert (session.state, stop_row.reason) == (SessionState.STOPPING, SnapshotReason.STOP)
    [checkpoint] = [r for r in outbox_rows(engine, session_id, kind=KIND_CHECKPOINT) if r.snapshot_id == stop_row.id]
    assert (checkpoint.kind, checkpoint.message_id) == (KIND_CHECKPOINT, control_message_id(stop_row.id))
    fake_port.calls.clear()
    fake_host.calls.clear()

    await snapshots.checkpoint_done(actor, position=(1, 5))

    assert _mutations(fake_port) == ["suspend", "snapshot", "resume"]
    assert fake_port.actors[actor].state == RUNNING
    assert "hello" in _host_events(fake_host)
    stop_row = repo.get_snapshot(stop_row.id)
    assert stop_row.state != SnapshotRowState.TAKING
    assert (stop_row.checkpoint_generation, stop_row.checkpoint_seq) == (1, 5)

    # 2. The stop step: no marker and no row; its session.stop is held until the hello lifts the fence.
    session = repo.get(session_id)
    assert session.state == SessionState.STOPPING
    assert session.snapshot_step == SnapshotStep.HOST
    assert (session.step_kind, session.snapshot_in_progress) == (KIND_STOP, None)
    assert _rows(engine, session_id)[-1].id == stop_row.id  # the stop step writes no row
    [stop_message] = [r for r in outbox_rows(engine, session_id) if r.kind == KIND_STOP]
    assert (stop_message.message_id, stop_message.snapshot_id) == (stop_step_message_id(stop_row.id), None)
    assert session.step_message_id == stop_message.message_id
    binding = repo.open_binding(session_id)
    assert binding.hello_due
    assert not deliverable(session, binding, stop_message)
    assert repo.record_hello(binding.id, session.version, supports_files=False)
    assert deliverable(repo.get(session_id), repo.open_binding(session_id), stop_message)

    # 3. session.stopped: its position lands on the ``stop`` row, the one holding the tag.
    fake_port.calls.clear()
    await snapshots.session_stopped(actor, position=(1, 9))

    stop_row = repo.get_snapshot(stop_row.id)
    assert (stop_row.transcript_generation, stop_row.transcript_seq) == (1, 9)

    # 4. The delete, ending ``stopped`` with continue_until.
    assert _mutations(fake_port) == ["delete"]
    assert actor not in fake_port.actors
    session = repo.get(session_id)
    assert session.state == SessionState.STOPPED
    assert session.snapshot_in_progress is None
    assert session.continue_until is not None
    assert stop_row.retain_until == session.continue_until
    assert repo.newest_stop_row(session_id).id == stop_row.id
    assert repo.binding(session_id) is None or repo.binding(session_id).ended_at is not None


async def test_work_stop_writes_an_interrupt_before_its_checkpoint(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """AC1: the stop of a ``work`` session writes ``session.interrupt`` (payload ``{}``) ahead of the pre-stop
    ``session.checkpoint``, in the same snapshot, with the id derived from the checkpoint attempt."""
    session_id, _actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    before = {r.message_id for r in outbox_rows(engine, session_id)}

    await service.stop(session_id)

    stop_row_id = repo.get(session_id).snapshot_in_progress
    interrupt, checkpoint = [r for r in outbox_rows(engine, session_id) if r.message_id not in before]
    assert (checkpoint.kind, checkpoint.message_id) == (KIND_CHECKPOINT, control_message_id(stop_row_id))
    assert (interrupt.kind, interrupt.payload, interrupt.snapshot_id) == (
        "session.interrupt",
        {"stop_background": True, "stop_reason": "session_stopped"},
        stop_row_id,
    )
    assert interrupt.message_id == interrupt_message_id(checkpoint.message_id)
    assert interrupt.ordinal < checkpoint.ordinal  # delivery order is by ordinal


async def test_suspend_and_phase_switch_write_no_interrupt(service, repo, snapshots, engine, fake_port, fake_host):
    """NG4: only the stop of a ``work`` session interrupts; the phase switch and a pause send none."""
    session_id, _actor = await _in_work(service, repo, snapshots, fake_port, fake_host)

    await service.suspend(session_id)

    assert repo.get(session_id).state == SessionState.SUSPENDING
    assert outbox_rows(engine, session_id, kind="session.interrupt") == []


async def test_session_stopped_records_the_reply_position_on_the_stop_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    stop_row_id = await _stop_step(repo, snapshots, fake_port, fake_host, session_id, actor)

    await snapshots.session_stopped(actor, position=(2, 41))

    row = repo.get_snapshot(stop_row_id)
    assert row.reason == SnapshotReason.STOP
    assert (row.transcript_generation, row.transcript_seq) == (2, 41)
    assert (row.checkpoint_generation, row.checkpoint_seq) == (None, None)


async def test_session_stopped_ends_the_stop_step_on_receipt(service, repo, snapshots, engine, fake_port, fake_host):
    """The row-less ``session.stop`` step is accepted on its message id (``host`` -> ``backend``, the stop position
    on the ``stop`` row), then ends through ``end_step``: the session is ``stopped`` with no step fields."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    stop_row_id = await _stop_step(repo, snapshots, fake_port, fake_host, session_id, actor)
    phases: list[str | None] = []
    delete = fake_port.delete

    async def record_phase_then_delete(*args, **kwargs):
        phases.append(repo.get(session_id).snapshot_step)
        return await delete(*args, **kwargs)

    fake_port.delete = record_phase_then_delete

    await snapshots.session_stopped(actor, position=(3, 7))

    assert phases == [SnapshotStep.BACKEND]  # accepted before the delete: a second reply finds no host step
    session = repo.get(session_id)
    assert session.state == SessionState.STOPPED
    assert (session.step_kind, session.step_message_id, session.step_since, session.snapshot_step) == (None,) * 4
    row = repo.get_snapshot(stop_row_id)
    assert (row.transcript_generation, row.transcript_seq) == (3, 7)
    assert actor not in fake_port.actors


async def test_a_second_session_stopped_runs_no_second_delete(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _stop_step(repo, snapshots, fake_port, fake_host, session_id, actor)
    session = repo.get(session_id)
    first = asyncio.to_thread(snapshots._on_reply, session, _stopped_reply(), None, (1, 1))
    second = asyncio.to_thread(snapshots._on_reply, session, _stopped_reply(), None, (1, 2))

    accepted = [step for step in await asyncio.gather(first, second) if step is not None]

    assert len(accepted) == 1
    assert repo.get(session_id).snapshot_step == SnapshotStep.BACKEND


def _stopped_reply() -> _AwaitedReply:
    return _AwaitedReply("session_stopped", states=(SessionState.STOPPING,), kind=KIND_STOP)


async def test_session_stopped_without_a_position_leaves_the_stop_position_null(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    stop_row_id = await _stop_step(repo, snapshots, fake_port, fake_host, session_id, actor)

    await snapshots.session_stopped(actor)

    row = repo.get_snapshot(stop_row_id)
    assert (row.transcript_generation, row.transcript_seq) == (None, None)


async def test_stop_snapshot_deletes_sandbox_and_stops(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    stop_row_id = _begin(repo, session_id, SnapshotReason.STOP, SessionState.STOPPING)

    await snapshots.checkpoint_done(actor)
    assert _mutations(fake_port) == ["suspend", "snapshot", "resume"]
    assert _host_events(fake_host) == ["hello", "deliver"]
    fake_port.calls.clear()
    fake_host.calls.clear()
    await snapshots.session_stopped(actor)

    assert _mutations(fake_port) == ["delete"]  # the stop step takes no suspend and no tag
    assert actor not in fake_port.actors
    assert repo.get(session_id).state == SessionState.STOPPED
    assert repo.binding(session_id).ended_at is not None
    assert fake_host.calls == []
    assert repo.newest_stop_row(session_id).id == stop_row_id
    assert _rows(engine, session_id)[-1].id == stop_row_id  # the stop step writes no row


async def test_a_continue_landing_right_after_the_stop_keeps_its_new_binding_open(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    stop_row_id = await _stop_step(repo, snapshots, fake_port, fake_host, session_id, actor)
    stopped_binding = repo.open_binding(session_id)
    end_step = snapshots._repo.end_step

    def end_then_continue(*args, **kwargs):
        # The session reads ``stopped`` the moment this write commits: a continue's binding writes land here, before
        # the stop step goes on.
        won = end_step(*args, **kwargs)
        if won and repo.get(session_id).state == SessionState.STOPPED:
            repo.end_binding_by_id(stopped_binding.id)
            repo.insert_binding(session_id, "cm-continued", token_enc="sealed", source_snapshot_id=stop_row_id)
        return won

    snapshots._repo.end_step = end_then_continue
    await snapshots.session_stopped(actor)

    assert actor not in fake_port.actors
    assert repo.open_binding(session_id).actor_name == "cm-continued"


async def test_session_stopped_does_not_answer_the_pre_stop_snapshot(service, repo, snapshots, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _begin(repo, session_id, SnapshotReason.STOP, SessionState.STOPPING)
    await snapshots.session_stopped(actor)
    assert fake_port.calls == []
    assert repo.get(session_id).snapshot_step == SnapshotStep.HOST


async def test_checkpoint_done_does_not_answer_the_stop_step(service, repo, snapshots, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _stop_step(repo, snapshots, fake_port, fake_host, session_id, actor)
    await snapshots.checkpoint_done(actor)
    assert fake_port.calls == []
    assert repo.get(session_id).snapshot_step == SnapshotStep.HOST


def _expire_step(engine, session_id) -> None:
    """Move the session's step clock past the step deadline."""
    past = utcnow() - timedelta(seconds=config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S + 60)
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(step_since=past))
        db.commit()


def _stop_messages(engine, session_id) -> list[CodeMinionsOutboxMessage]:
    return [r for r in outbox_rows(engine, session_id) if r.kind == "session.stop"]


async def _answer_the_stop_step(repo, snapshots, session_id, actor) -> None:
    """The post-resume ``hello`` lifts the fence; the host answers ``session.stop`` with ``session.stopped``."""
    session = repo.get(session_id)
    assert (session.step_kind, session.snapshot_in_progress) == (KIND_STOP, None)
    assert repo.record_hello(repo.open_binding(session_id).id, session.version, supports_files=False)
    await snapshots.session_stopped(actor)


def _assert_stopped(repo, fake_port, session_id, actor, *, window: bool) -> None:
    session = repo.get(session_id)
    assert session.state == SessionState.STOPPED
    assert session.snapshot_in_progress is None
    assert (session.continue_until is not None) is window
    assert actor not in fake_port.actors
    assert repo.binding(session_id) is None or repo.binding(session_id).ended_at is not None


@pytest.mark.parametrize(
    ("failure", "row_state"),
    [
        ("suspend", SnapshotRowState.FAILED),
        ("tag", SnapshotRowState.FAILED),
        ("tag_unknown", SnapshotRowState.UNCERTAIN),
        ("tag_reads_failed", SnapshotRowState.FAILED),
    ],
)
async def test_prestop_checkpoint_suspend_or_tag_failure_stops_with_the_fallback_window(
    failure, row_state, service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    stop_row_id = repo.get(session_id).snapshot_in_progress
    if failure == "suspend":
        fake_port.fail("suspend", ProviderError("boom"), always=True)
    elif failure == "tag":
        fake_port.fail("snapshot", ProviderError("boom"))
    elif failure == "tag_unknown":
        fake_port.fail("snapshot", OutcomeUnknown("lost"))
    else:
        original = fake_port.snapshot

        async def failed_tag(name, actor_):
            await original(name, actor_)
            fake_port.set_snapshot_readiness(name, Readiness.FAILED)
            return fake_port.snapshots[name]

        fake_port.snapshot = failed_tag

    await snapshots.checkpoint_done(actor)

    # The host is reachable (running, or resumed after the suspend): session.stop goes, the session reads stopping.
    assert fake_port.actors[actor].state == RUNNING
    assert repo.get(session_id).state == SessionState.STOPPING
    assert len(_stop_messages(engine, session_id)) == 1
    assert repo.get_snapshot(stop_row_id).state == row_state
    await _answer_the_stop_step(repo, snapshots, session_id, actor)

    # AC7 (was: no window): the stop row is no source, the pending phase_switch row is. The re-read before
    # ``stopped`` finds no tag behind an uncertain stop row, so it ends ``failed``.
    _assert_stopped(repo, fake_port, session_id, actor, window=True)
    assert repo.continue_source(session_id).reason == SnapshotReason.PHASE_SWITCH
    assert repo.get_snapshot(stop_row_id).state == SnapshotRowState.FAILED


async def test_the_stop_rereads_an_uncertain_stop_row_before_choosing_the_continue_source(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """AC7: the tag whose outcome was unknown in fact exists and reads ready: the re-read before ``stopped`` makes
    the stop row ``ready`` and it is the continue source."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    stop_row_id = repo.get(session_id).snapshot_in_progress
    original = fake_port.snapshot

    async def tagged_but_unknown(name, actor_):
        await original(name, actor_)
        fake_port.set_snapshot_readiness(name, Readiness.READY)
        raise OutcomeUnknown(name)

    fake_port.snapshot = tagged_but_unknown
    await snapshots.checkpoint_done(actor)
    assert repo.get_snapshot(stop_row_id).state == SnapshotRowState.UNCERTAIN
    await _answer_the_stop_step(repo, snapshots, session_id, actor)

    _assert_stopped(repo, fake_port, session_id, actor, window=True)
    source = repo.continue_source(session_id)
    assert (source.id, source.state) == (stop_row_id, SnapshotRowState.READY)


async def test_prestop_deadline_forces_the_snapshot_and_stops_with_window(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """AC4 (4g D3; was: stop without a window): no ``checkpoint.done`` within the pre-stop deadline, the sandbox
    present: settle forces the snapshot (no position), then the ``session.stop`` step; the stop keeps a window."""
    _ready_on_tag(fake_port)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    stop_row_id = repo.get(session_id).snapshot_in_progress
    _expire_step(engine, session_id)  # no checkpoint.done within the deadline

    assert await snapshots.settle(session_id) is True
    await snapshots.drain()

    assert repo.get(session_id).state == SessionState.STOPPING
    assert len(_stop_messages(engine, session_id)) == 1
    assert fake_port.count("snapshot") == 1
    await _answer_the_stop_step(repo, snapshots, session_id, actor)

    _assert_stopped(repo, fake_port, session_id, actor, window=True)
    stop_row = repo.get_snapshot(stop_row_id)
    assert stop_row.state == SnapshotRowState.READY
    assert (stop_row.checkpoint_generation, stop_row.checkpoint_seq) == (None, None)


def _set_step_left(engine, session_id, seconds_left: int) -> None:
    """Leave ``seconds_left`` before the step deadline (negative: past it)."""
    since = utcnow() - timedelta(seconds=config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S - seconds_left)
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(step_since=since))
        db.commit()


@pytest.mark.parametrize("seconds_left", [30, -60], ids=["inside_quiesce_guard", "past_deadline"])
async def test_busy_prestop_refusal_without_a_retry_forces_the_snapshot(
    seconds_left, service, repo, snapshots, engine, fake_port, fake_host
):
    """AC3 (D3): a pre-stop checkpoint refused ``busy`` once no retry fits before the deadline (AR3-5: less than the
    host's quiesce wait left, or past it) writes no retry; the snapshot is forced through the provider: durable
    suspend, tag, resume, then the ``session.stop`` step. The stop ends ``stopped`` with a ``ready`` stop row without
    a checkpoint position and ``continue_until`` set; continue reaches ``work``."""
    _ready_on_tag(fake_port)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    stop_row_id = repo.get(session_id).snapshot_in_progress
    _set_step_left(engine, session_id, seconds_left)
    fake_port.calls.clear()

    await snapshots.checkpoint_busy(actor, control_message_id(stop_row_id))
    await snapshots.drain()

    checkpoints = [r for r in outbox_rows(engine, session_id, kind=KIND_CHECKPOINT) if r.snapshot_id == stop_row_id]
    assert len(checkpoints) == 1  # no retry
    assert _mutations(fake_port) == ["suspend", "snapshot", "resume"]
    session = repo.get(session_id)
    assert (session.state, session.step_kind, session.snapshot_in_progress) == (SessionState.STOPPING, KIND_STOP, None)
    await _answer_the_stop_step(repo, snapshots, session_id, actor)

    _assert_stopped(repo, fake_port, session_id, actor, window=True)
    stop_row = repo.get_snapshot(stop_row_id)
    assert stop_row.state == SnapshotRowState.READY
    assert (stop_row.checkpoint_generation, stop_row.checkpoint_seq) == (None, None)
    assert stop_row.retain_until == repo.get(session_id).continue_until

    view = await service.continue_session(session_id)
    assert view.state == SessionState.WORK
    assert fake_port.actors[view.actor_name].source_snapshot == stop_row.tag_name


async def _limit_stop_past_its_retry_window(
    service, repo, snapshots, engine, fake_port, fake_host, *, interrupted: bool = False
):
    """A ``limit`` stop whose pre-stop checkpoint is live in phase ``host`` with no retry left before its deadline.
    By default it was begun inside the grace (no ``session.interrupt`` row); ``interrupted`` begins it after the grace."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    if interrupted:
        await service.stop(session_id, LIMIT_REASON)
    else:
        await service._stop_from_work(repo.get(session_id), LIMIT_REASON, interrupt=False)
    session = repo.get(session_id)
    assert (session.state, session.stop_reason) == (SessionState.STOPPING, LIMIT_REASON)
    row_id = session.snapshot_in_progress
    _set_step_left(engine, session_id, -60)
    fake_port.calls.clear()
    return session_id, actor, row_id


def _assert_back_in_work_with_the_limit_intent(repo, fake_port, session_id, row_id) -> None:
    assert _mutations(fake_port) == []  # no suspend, no snapshot: nothing was forced
    session = repo.get(session_id)
    assert (session.state, session.step_kind, session.snapshot_in_progress) == (SessionState.WORK, None, None)
    assert (session.stop_reason, session.stop_requested_reason) == (None, LIMIT_REASON)
    assert repo.get_snapshot(row_id).state == SnapshotRowState.FAILED


async def test_busy_limit_stop_begun_inside_grace_goes_back_to_work_and_is_never_forced(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """A ``limit`` stop begun inside the grace (no interrupt row) is never forced: with no retry left the refused
    checkpoint is given up (``stopping -> work``), the limit intent is recorded again and ``force_snapshot`` is not
    called."""
    session_id, actor, row_id = await _limit_stop_past_its_retry_window(
        service, repo, snapshots, engine, fake_port, fake_host
    )

    with patch.object(snapshots, "force_snapshot", new=AsyncMock()) as force:
        await snapshots.checkpoint_busy(actor, control_message_id(row_id))
        await snapshots.drain()

    force.assert_not_called()
    _assert_back_in_work_with_the_limit_intent(repo, fake_port, session_id, row_id)
    checkpoints = [r for r in outbox_rows(engine, session_id, kind=KIND_CHECKPOINT) if r.snapshot_id == row_id]
    assert len(checkpoints) == 1  # no retry


async def test_redrive_of_a_busy_limit_stop_reaches_the_same_abort(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """Step 4: ``redrive_busy`` goes through ``_checkpoint_busy``, so a stored busy refusal of a limit stop ends the
    same way as the live hook."""
    session_id, _, row_id = await _limit_stop_past_its_retry_window(
        service, repo, snapshots, engine, fake_port, fake_host
    )

    with patch.object(snapshots._events, "busy_refusal_for", return_value=True):
        await snapshots.redrive_busy(session_id)
        await snapshots.drain()

    _assert_back_in_work_with_the_limit_intent(repo, fake_port, session_id, row_id)


async def test_settle_of_an_expired_limit_stop_checkpoint_does_not_force_it(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """Step 4: settle does not reach ``_checkpoint_busy``; it calls ``force_snapshot`` itself, which gives a limit stop
    up (back to work, intent recorded again) instead of forcing it."""
    session_id, _, row_id = await _limit_stop_past_its_retry_window(
        service, repo, snapshots, engine, fake_port, fake_host
    )

    await snapshots.settle(session_id)
    await snapshots.drain()

    _assert_back_in_work_with_the_limit_intent(repo, fake_port, session_id, row_id)


async def test_abort_of_a_limit_stop_keeps_the_original_stop_requested_at(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """The give-up records the limit intent again with the old ``stop_requested_at``, so the grace keeps counting."""
    session_id, actor, row_id = await _limit_stop_past_its_retry_window(
        service, repo, snapshots, engine, fake_port, fake_host
    )
    old = utcnow() - timedelta(hours=3)
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(stop_requested_at=old))
        db.commit()

    await snapshots.checkpoint_busy(actor, control_message_id(row_id))
    await snapshots.drain()

    after = repo.get(session_id)
    assert after.stop_requested_reason == LIMIT_REASON
    assert abs((after.stop_requested_at.replace(tzinfo=None) - old.replace(tzinfo=None)).total_seconds()) < 1


async def test_busy_interrupted_limit_stop_retries_with_an_interrupt(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """A ``limit`` stop begun with an interrupt row retries the refused checkpoint with a new interrupt row."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id, LIMIT_REASON)
    row_id = repo.get(session_id).snapshot_in_progress
    assert len(outbox_rows(engine, session_id, kind="session.interrupt")) == 1

    await snapshots.checkpoint_busy(actor, control_message_id(row_id))
    await snapshots.drain()

    assert len(outbox_rows(engine, session_id, kind="session.interrupt")) == 2
    assert repo.get(session_id).state == SessionState.STOPPING


async def test_busy_limit_stop_without_interrupt_retries_without_one(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """A ``limit`` stop begun inside the grace retries without an interrupt row."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service._stop_from_work(repo.get(session_id), LIMIT_REASON, interrupt=False)
    row_id = repo.get(session_id).snapshot_in_progress

    await snapshots.checkpoint_busy(actor, control_message_id(row_id))
    await snapshots.drain()

    assert outbox_rows(engine, session_id, kind="session.interrupt") == []
    checkpoints = [r for r in outbox_rows(engine, session_id, kind=KIND_CHECKPOINT) if r.snapshot_id == row_id]
    assert len(checkpoints) == 2


@pytest.mark.parametrize("via", ["busy", "settle"])
async def test_interrupted_limit_stop_without_a_retry_is_forced(
    via, service, repo, snapshots, engine, fake_port, fake_host
):
    """A ``limit`` stop that was interrupted is forced like any other stop once no retry fits."""
    _ready_on_tag(fake_port)
    session_id, actor, row_id = await _limit_stop_past_its_retry_window(
        service, repo, snapshots, engine, fake_port, fake_host, interrupted=True
    )

    if via == "busy":
        await snapshots.checkpoint_busy(actor, control_message_id(row_id))
    else:
        await snapshots.settle(session_id)
    await snapshots.drain()

    assert fake_port.count("snapshot") == 1
    assert repo.get(session_id).state == SessionState.STOPPING


async def test_busy_suspend_refusal_aborts_the_sleep_and_returns_to_work(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """A pause the host refuses ``busy`` (a turn is live or an input is queued) is given up: the sandbox is never
    suspended or snapshotted, the row ends ``failed`` and the session is back in ``work`` without a step."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    session = repo.get(session_id)
    row_id = session.snapshot_in_progress
    assert session.state == SessionState.SUSPENDING
    fake_port.calls.clear()

    await snapshots.checkpoint_busy(actor, session.step_message_id)
    await snapshots.drain()

    assert _mutations(fake_port) == []
    assert fake_port.actors[actor].state == RUNNING
    session = repo.get(session_id)
    assert (session.state, session.snapshot_in_progress, session.step_kind) == (SessionState.WORK, None, None)
    assert repo.get_snapshot(row_id).state == SnapshotRowState.FAILED
    checkpoints = [r for r in outbox_rows(engine, session_id, kind=KIND_CHECKPOINT) if r.snapshot_id == row_id]
    assert len(checkpoints) == 1  # a pause is never retried


async def test_a_late_checkpoint_done_after_an_aborted_sleep_starts_no_backend_step(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """The host's late ``checkpoint.done`` for the refused attempt finds no ``host`` step: nothing is suspended and
    its position is not recorded."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    session = repo.get(session_id)
    row_id = session.snapshot_in_progress
    await snapshots.checkpoint_busy(actor, session.step_message_id)
    await snapshots.drain()
    fake_port.calls.clear()

    await SnapshotEngine.checkpoint_done(snapshots, actor, position=(1, 7))
    await snapshots.drain()

    assert _mutations(fake_port) == []
    assert repo.get(session_id).state == SessionState.WORK
    row = repo.get_snapshot(row_id)
    assert (row.checkpoint_generation, row.checkpoint_seq) == (None, None)


# --- parking without memory suspend (AC11, AC14) -----------------------------------------------------------------

NO_MEMORY = Capabilities(suspend_with_memory=False, snapshot_kind="tag")
WITH_MEMORY = Capabilities(suspend_with_memory=True, snapshot_kind="tag")


async def _pause(service, repo, snapshots, fake_port, session_id, actor, how: str) -> str:
    """Pause the session, answered ``checkpoint_done`` (``clean``) or refused ``busy`` and forced (``busy``); returns
    the suspend row id. The port log is cleared once the pause begins."""
    await service.suspend(session_id)
    fake_port.calls.clear()
    session = repo.get(session_id)
    row_id = session.snapshot_in_progress
    if how == "clean":
        await snapshots.checkpoint_done(actor)
    else:
        await snapshots.checkpoint_busy(actor, session.step_message_id)
        await snapshots.drain()
    return row_id


@pytest.mark.parametrize("how", ["clean"])
async def test_pause_without_memory_suspend_parks_a_ready_tag_and_resume_restores(
    how, service, repo, snapshots, fake_runtime, fake_port, fake_host
):
    """AC11, AC9: without memory suspend a pause whose tag reads ``ready`` (answered, or refused ``busy`` and forced)
    deletes the sandbox and keeps the binding; the session ends ``suspended`` and resume restores to ``work``."""
    fake_runtime.capabilities = NO_MEMORY
    _ready_on_tag(fake_port)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)

    row_id = await _pause(service, repo, snapshots, fake_port, session_id, actor, how)

    assert _mutations(fake_port) == ["suspend", "snapshot", "delete"]
    assert actor not in fake_port.actors
    session = repo.get(session_id)
    assert (session.state, session.snapshot_in_progress) == (SessionState.SUSPENDED, None)
    binding = repo.binding(session_id)
    assert binding is not None and binding.actor_name == actor
    row = repo.get_snapshot(row_id)
    assert row.state == SnapshotRowState.READY
    if how == "busy":
        assert (row.checkpoint_generation, row.checkpoint_seq) == (None, None)

    view = await service.resume(session_id)
    assert view.state == SessionState.WORK
    assert fake_port.actors[view.actor_name].source_snapshot == row.tag_name
    assert fake_port.actors[view.actor_name].state == RUNNING


async def test_pause_without_memory_suspend_keeps_a_sandbox_whose_tag_is_not_ready(
    service, repo, snapshots, fake_runtime, fake_port, fake_host
):
    """AC11: a tag not ``ready`` keeps the sandbox; resume resumes it."""
    fake_runtime.capabilities = NO_MEMORY
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)

    await _pause(service, repo, snapshots, fake_port, session_id, actor, "clean")

    assert _mutations(fake_port) == ["suspend", "snapshot"]
    assert fake_port.actors[actor].state == SUSPENDED
    assert repo.get(session_id).state == SessionState.SUSPENDED

    view = await service.resume(session_id)
    assert view.state == SessionState.WORK
    assert view.actor_name == actor
    assert fake_port.actors[actor].state == RUNNING


async def test_pause_with_unknown_capabilities_deletes_nothing(service, repo, snapshots, fake_port, fake_host):
    """Parking only when the provider is known to lack memory suspend: ``capabilities=None`` keeps the sandbox."""
    _ready_on_tag(fake_port)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)

    await _pause(service, repo, snapshots, fake_port, session_id, actor, "clean")

    assert "delete" not in _port_methods(fake_port)
    assert fake_port.actors[actor].state == SUSPENDED


async def test_pause_with_memory_suspend_keeps_the_sandbox_and_resume_resumes_it(
    service, repo, snapshots, fake_runtime, fake_port, fake_host
):
    """AC14: with memory suspend, pause and resume of a quiet host are unchanged."""
    fake_runtime.capabilities = WITH_MEMORY
    _ready_on_tag(fake_port)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)

    await _pause(service, repo, snapshots, fake_port, session_id, actor, "clean")

    assert _mutations(fake_port) == ["suspend", "snapshot"]
    assert fake_port.actors[actor].state == SUSPENDED
    assert repo.get(session_id).state == SessionState.SUSPENDED

    view = await service.resume(session_id)
    assert view.state == SessionState.WORK
    assert view.actor_name == actor
    assert fake_port.actors[actor].state == RUNNING


async def test_a_failed_park_delete_keeps_the_sandbox_suspended(
    service, repo, snapshots, fake_runtime, fake_port, fake_host
):
    """A failed delete while parking logs and keeps the sandbox; the session still ends ``suspended``."""
    fake_runtime.capabilities = NO_MEMORY
    _ready_on_tag(fake_port)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    fake_port.fail("delete", ProviderError("boom"))

    await _pause(service, repo, snapshots, fake_port, session_id, actor, "clean")

    assert fake_port.actors[actor].state == SUSPENDED
    assert repo.get(session_id).state == SessionState.SUSPENDED


def _blocking(method):
    """Wrap an async port method so its calls wait on ``release`` (an ``asyncio.Event``) before running."""
    release = asyncio.Event()

    async def wrapped(*args, **kwargs):
        await release.wait()
        return await method(*args, **kwargs)

    wrapped.release = release
    return wrapped


@pytest.mark.parametrize("failure", ["resume", "hello"])
async def test_resume_or_hello_failure_after_tag_keeps_window(
    failure, service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    stop_row_id = repo.get(session_id).snapshot_in_progress
    if failure == "resume":
        fake_port.fail("resume", ProviderError("boom"), always=True)

    await snapshots.checkpoint_done(actor)
    if failure == "hello":
        # The post-resume hello never succeeds: session.stop stays held, the stop step's deadline ends it.
        assert repo.open_binding(session_id).hello_due
        _expire_step(engine, session_id)
        assert await snapshots.settle(session_id) is True

    _assert_stopped(repo, fake_port, session_id, actor, window=True)
    if failure == "resume":
        assert _stop_messages(engine, session_id) == []  # no session.stop is written at all
    assert all(r.state != OutboxState.ACCEPTED for r in _stop_messages(engine, session_id))
    assert repo.get_snapshot(stop_row_id).state == SnapshotRowState.PENDING
    assert repo.get_snapshot(stop_row_id).retain_until == repo.get(session_id).continue_until


# --- older rows and pending re-reads (AC5) ------------------------------------------------------------------------


async def _phase_switch_snapshot(repo, snapshots, session_id, actor) -> None:
    await _begin_phase_switch(repo, snapshots, session_id)
    await snapshots.checkpoint_done(actor)


async def test_ready_snapshot_deletes_older_rows_by_uid(service, repo, snapshots, engine, fake_port, fake_host):
    _ready_on_tag(fake_port)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    first = _rows(engine, session_id)[0]
    assert first.state == SnapshotRowState.READY

    await _phase_switch_snapshot(repo, snapshots, session_id, actor)

    rows = _rows(engine, session_id)
    assert [r.state for r in rows] == [SnapshotRowState.DELETED, SnapshotRowState.READY]
    assert first.tag_name not in fake_port.snapshots
    assert ("delete_snapshot", first.tag_name) in fake_port.calls
    methods = _port_methods(fake_port)
    assert methods.index("delete_snapshot") > methods.index("resume")


async def test_pending_snapshot_does_not_delete_older_rows(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    # The first row stays pending; take the next one while the port still reads both PENDING.
    await _phase_switch_snapshot(repo, snapshots, session_id, actor)
    assert fake_port.count("delete_snapshot") == 0
    assert [r.state for r in _rows(engine, session_id)] == [SnapshotRowState.PENDING, SnapshotRowState.PENDING]


async def test_older_row_without_uid_is_deleted_by_name_and_notfound_counts(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)
    fake_port.fail("snapshot", OutcomeUnknown("tag"))
    await snapshots.checkpoint_done(actor)  # uncertain row, no uid, no tag at the port
    _ready_on_tag(fake_port)

    await _phase_switch_snapshot(repo, snapshots, session_id, actor)

    rows = _rows(engine, session_id)
    assert [r.state for r in rows] == [SnapshotRowState.DELETED, SnapshotRowState.READY]
    assert ("delete_snapshot", rows[0].tag_name) in fake_port.calls


async def test_failed_older_delete_leaves_delete_failed_and_retries_next_time(
    service, repo, snapshots, engine, fake_port, fake_host
):
    _ready_on_tag(fake_port)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    fake_port.fail("delete_snapshot", ProviderError("boom"))

    await _phase_switch_snapshot(repo, snapshots, session_id, actor)
    rows = _rows(engine, session_id)
    assert [r.state for r in rows] == [SnapshotRowState.DELETE_FAILED, SnapshotRowState.READY]

    await _phase_switch_snapshot(repo, snapshots, session_id, actor)
    rows = _rows(engine, session_id)
    assert [r.state for r in rows] == [SnapshotRowState.DELETED, SnapshotRowState.DELETED, SnapshotRowState.READY]


async def test_pending_row_is_reread_at_next_attempt(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    first = _rows(engine, session_id)[0]
    assert first.state == SnapshotRowState.PENDING
    fake_port.set_snapshot_readiness(first.tag_name, Readiness.READY)

    await _phase_switch_snapshot(repo, snapshots, session_id, actor)

    assert ("get_snapshot", first.tag_name) in fake_port.calls
    assert _rows(engine, session_id)[0].state == SnapshotRowState.READY


async def test_hooks_never_call_port_before_recording_their_step(service, repo, snapshots, fake_port, fake_host):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    original = fake_port.suspend
    seen = {}

    async def suspend(name, durable=False):
        seen["step"] = repo.get(session_id).snapshot_step
        return await original(name, durable=durable)

    fake_port.suspend = suspend
    await snapshots.setup_done(actor)
    await snapshots.checkpoint_done(actor)
    assert seen == {"step": SnapshotStep.BACKEND}


# --- review fixes: hook contract, lost races, marker lookup, actor states ------------------------------------------


async def test_reply_hook_returns_once_the_reply_is_accepted(service, repo, fake_runtime, fake_port, fake_host):
    """Hook contract: the backend step runs outside the hook's await (a tracked background task)."""
    engine_ = SnapshotEngine(repo, fake_runtime, fake_host)
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await engine_.setup_done(actor)
    release = asyncio.Event()
    original = fake_port.suspend

    async def suspend(name, durable=False):
        await release.wait()
        return await original(name, durable=durable)

    fake_port.suspend = suspend

    await asyncio.wait_for(engine_.checkpoint_done(actor), timeout=1)

    assert repo.get(session_id).snapshot_step == SnapshotStep.BACKEND
    release.set()
    await engine_.drain()
    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    assert session.snapshot_in_progress is None


async def _blocked_in_snapshot(service, repo, fake_runtime, fake_port, fake_host):
    """A plain engine whose checkpoint step is parked inside ``port.snapshot``."""
    engine_ = SnapshotEngine(repo, fake_runtime, fake_host)
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await engine_.setup_done(actor)
    entered = asyncio.Event()

    async def snapshot(name, actor_):
        entered.set()
        await asyncio.Event().wait()

    fake_port.snapshot = snapshot
    await engine_.checkpoint_done(actor)
    await asyncio.wait_for(entered.wait(), timeout=1)
    return engine_, session_id


async def test_drain_with_timeout_returns_pending_count_without_cancelling(
    service, repo, fake_runtime, fake_port, fake_host
):
    engine_, session_id = await _blocked_in_snapshot(service, repo, fake_runtime, fake_port, fake_host)
    marker = repo.get(session_id).snapshot_in_progress

    pending = await asyncio.wait_for(engine_.drain(wait_s=0.05), timeout=1)

    assert pending == 1
    assert repo.get(session_id).snapshot_in_progress == marker
    assert all(not task.cancelled() for task in engine_._tasks)
    await engine_.cancel_pending()


async def test_cancel_pending_cancels_and_awaits_the_rest_leaving_row_and_marker(
    service, repo, engine, fake_runtime, fake_port, fake_host
):
    engine_, session_id = await _blocked_in_snapshot(service, repo, fake_runtime, fake_port, fake_host)
    before = repo.get(session_id)
    rows_before = [(r.id, r.state) for r in _rows(engine, session_id)]

    await engine_.cancel_pending()

    assert await engine_.drain(wait_s=0) == 0
    after = repo.get(session_id)
    assert (after.state, after.snapshot_in_progress, after.snapshot_step) == (
        before.state,
        before.snapshot_in_progress,
        before.snapshot_step,
    )
    assert [(r.id, r.state) for r in _rows(engine, session_id)] == rows_before


async def test_drain_without_timeout_waits_for_all_and_returns_zero(service, repo, fake_runtime, fake_port, fake_host):
    engine_ = SnapshotEngine(repo, fake_runtime, fake_host)
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await engine_.setup_done(actor)
    await engine_.checkpoint_done(actor)

    assert await engine_.drain() == 0
    assert repo.get(session_id).state == SessionState.WORK


async def test_setup_done_losing_to_a_stop_during_setup_is_ignored(service, repo, snapshots, fake_port, fake_host):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    original = repo.begin_snapshot

    def begin_snapshot(*args, **kwargs):
        # An admin stop during setup wins between the hook's read and its guarded update.
        current = repo.get(session_id)
        assert repo.transition(current.id, current.version, [SessionState.STARTING], SessionState.STOPPING)
        return original(*args, **kwargs)

    repo.begin_snapshot = begin_snapshot

    await snapshots.setup_done(actor)

    session = repo.get(session_id)
    assert session.state == SessionState.STOPPING
    assert session.snapshot_in_progress is None
    assert fake_port.calls == []
    assert fake_host.calls == []


def _future_row(engine, session_id) -> str:
    """An older failed row whose ``taken_at`` reads newer than every other row (pod clock skew)."""
    with Session(engine) as db:
        row = CodeMinionsSessionSnapshot(
            session_id=session_id,
            tag_name="cm-skewed",
            reason=SnapshotReason.PHASE_SWITCH,
            state=SnapshotRowState.FAILED,
            taken_at=utcnow() + timedelta(hours=1),
        )
        db.add(row)
        db.commit()
        return row.id


async def test_reply_is_matched_to_the_marker_row_not_the_newest_taken_at(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)
    _future_row(engine, session_id)

    await snapshots.checkpoint_done(actor)

    session = repo.get(session_id)
    assert session.snapshot_in_progress is None
    assert session.state == SessionState.WORK
    assert fake_port.count("snapshot") == 1


async def test_resume_invalid_state_counts_as_resumed_only_when_the_actor_reads_running(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)

    fake_port.set_actor_status(actor, SandboxState.UNKNOWN)
    fake_port.fail("resume", InvalidState(actor))
    assert await snapshots.resume_actor(session_id, actor) == ResumeOutcome.REFUSED

    fake_port.set_actor_status(actor, RUNNING)
    fake_port.fail("resume", InvalidState(actor))
    assert await snapshots.resume_actor(session_id, actor) == ResumeOutcome.RESUMED

    fake_port.set_actor_status(actor, CRASHED)
    fake_port.fail("resume", InvalidState(actor))
    assert await snapshots.resume_actor(session_id, actor) == ResumeOutcome.GONE


async def test_reads_suspended_raises_actor_unsettled_for_an_unknown_state(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)

    fake_port.set_actor_status(actor, SandboxState.UNKNOWN, "provider-state-7")

    with pytest.raises(ActorUnsettled, match="provider-state-7"):
        await snapshots.reads_suspended(session_id, actor)


async def test_resume_not_found_is_gone(service, repo, snapshots, fake_port, fake_host):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    fake_port.fail("resume", NotFound(actor))
    assert await snapshots.resume_actor(session_id, actor) == ResumeOutcome.GONE


async def test_delete_tag_returns_the_row_state(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row = _rows(engine, session_id)[0]
    assert await snapshots.delete_tag(session_id, row) == SnapshotRowState.DELETED
    fake_port.fail("delete_snapshot", NotFound(row.tag_name))
    assert await snapshots.delete_tag(session_id, row) == SnapshotRowState.DELETED
    fake_port.fail("delete_snapshot", ProviderError("boom"))
    assert await snapshots.delete_tag(session_id, row) == SnapshotRowState.DELETE_FAILED
    assert _rows(engine, session_id)[0].state == SnapshotRowState.DELETE_FAILED


# --- actor lost at the durable suspend (2b-1 AC4) -----------------------------------------------------------------


async def test_failed_durable_suspend_with_actor_gone_replaces_from_newest_ready_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    _ready_on_tag(fake_port)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    [source] = _rows(engine, session_id)
    assert source.state == SnapshotRowState.READY
    await _begin_phase_switch(repo, snapshots, session_id)
    del fake_port.actors[actor]
    fake_host.calls.clear()

    await snapshots.checkpoint_done(actor)

    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    assert session.snapshot_in_progress is None
    binding = repo.open_binding(session_id)
    assert binding.actor_name != actor
    assert fake_port.actors[binding.actor_name].source_snapshot == source.tag_name
    assert _rows(engine, session_id)[1].state == SnapshotRowState.FAILED
    assert _host_events(fake_host) == ["hello", "deliver"]
    agent_rows = outbox_rows(engine, session_id, KIND_AGENT)
    assert [r.message_id for r in agent_rows][-1] == agent_message_id(binding.id)
    assert len(agent_rows) == 2  # one per binding: the first at setup_done, the new one at the replace


async def test_phase_switch_finish_with_actor_gone_at_resume_replaces_from_newest_ready_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    _ready_on_tag(fake_port)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _begin_phase_switch(repo, snapshots, session_id)
    fake_host.calls.clear()
    fake_port.fail("resume", NotFound(actor))

    await snapshots.checkpoint_done(actor)

    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    assert session.snapshot_in_progress is None
    interval = _rows(engine, session_id)[1]
    assert interval.state == SnapshotRowState.READY
    binding = repo.open_binding(session_id)
    assert binding.actor_name != actor
    assert fake_port.actors[binding.actor_name].source_snapshot == interval.tag_name


async def test_failed_tag_with_actor_gone_at_resume_replaces_from_newest_ready_row(
    service, repo, snapshots, engine, fake_port, fake_host
):
    _ready_on_tag(fake_port)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _begin_phase_switch(repo, snapshots, session_id)
    fake_host.calls.clear()
    fake_port.fail("snapshot", ProviderError("boom"))
    fake_port.fail("resume", NotFound(actor))

    await snapshots.checkpoint_done(actor)

    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    phase_switch, interval = _rows(engine, session_id)
    assert interval.state == SnapshotRowState.FAILED
    binding = repo.open_binding(session_id)
    assert binding.actor_name != actor
    assert fake_port.actors[binding.actor_name].source_snapshot == phase_switch.tag_name


async def test_failed_durable_suspend_with_actor_gone_and_no_ready_row_fails(
    service, repo, snapshots, engine, fake_port, fake_host
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)
    await snapshots.setup_done(actor)
    del fake_port.actors[actor]
    fake_host.calls.clear()

    await snapshots.checkpoint_done(actor)

    assert repo.get(session_id).state == SessionState.FAILED
    assert fake_port.count("create") == 0
    assert fake_host.calls == []


async def test_failed_stop_suspend_with_actor_gone_stops(service, repo, snapshots, engine, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _begin(repo, session_id, SnapshotReason.STOP, SessionState.STOPPING)
    del fake_port.actors[actor]

    await snapshots.checkpoint_done(actor)

    session = repo.get(session_id)
    assert session.state == SessionState.STOPPED
    assert session.snapshot_in_progress is None
    assert repo.binding(session_id).ended_at is not None
    assert fake_port.count("create") == 0


# --- off the event loop (AR-8) --------------------------------------------------------------------------------------
# The guard watches only the engine's own calls: session start and the settler (their own offload tasks) stay outside.


@pytest.fixture
def unsettled(snapshots):
    """The settler is not this task's concern: settle is a no-op for the loop-guard tests."""
    snapshots.settle = AsyncMock(return_value=False)
    return snapshots


async def test_setup_done_and_the_phase_switch_step_keep_db_work_off_the_loop(
    service, repo, unsettled, engine, fake_port, fake_host
):
    session_id, actor = await _started(service, repo, fake_port, fake_host)

    with watch_loop() as guard:
        await unsettled.setup_done(actor)
        await unsettled.checkpoint_done(actor)

    guard.assert_clean()
    assert repo.get(session_id).state == SessionState.WORK
    assert repo.get(session_id).snapshot_in_progress is None


async def test_a_ready_snapshot_deletes_older_tags_off_the_loop(service, repo, unsettled, engine, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, unsettled, fake_port, fake_host)
    _ready_on_tag(fake_port)
    await _begin_phase_switch(repo, unsettled, session_id)

    with watch_loop() as guard:
        await unsettled.checkpoint_done(actor)

    guard.assert_clean()
    assert _rows(engine, session_id)[0].state == SnapshotRowState.DELETED


async def test_the_stop_step_keeps_db_work_off_the_loop(service, repo, unsettled, engine, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, unsettled, fake_port, fake_host)
    _begin(repo, session_id, SnapshotReason.STOP, SessionState.STOPPING)

    with watch_loop() as guard:
        await unsettled.checkpoint_done(actor)
        await unsettled.session_stopped(actor)

    guard.assert_clean()
    assert repo.get(session_id).state == SessionState.STOPPED


# --- the reason dispatch: any reason but stop and suspend takes the phase-switch path (4h AC8) ------------------------


@pytest.mark.parametrize("reason", ["interval", "no-such-reason"])
async def test_finish_snapshot_sends_any_other_reason_down_the_phase_switch_path(snapshots, reason):
    """A stored legacy ``'interval'`` (a raw string from the DB) resumes like a phase switch, and is logged."""
    step = SimpleNamespace(row=SimpleNamespace(id=7, reason=reason))
    with (
        patch.object(snapshots, "_finish_resuming", AsyncMock()) as resuming,
        patch.object(snapshots, "finish_stop_row", AsyncMock()) as stop_row,
        patch("codemie.service.codeminions.sessions.snapshots.logger") as log,
    ):
        await snapshots.finish_snapshot("sid", step, SnapshotRowState.READY, "uid", suspended=True)

    resuming.assert_awaited_once()
    stop_row.assert_not_awaited()
    assert f"reason {reason} is not phase_switch" in _logged(log)


# --- stand fix 1: a stop's delete whose outcome is unknown ---------------------------------------------------------


@pytest.fixture
def no_backoff(monkeypatch):
    """The stop's delete retries back off between attempts; the tests do not wait."""
    monkeypatch.setattr("codemie.service.codeminions.sessions.snapshots.STOP_DELETE_BACKOFF_S", 0)
    monkeypatch.setattr("codemie.service.codeminions.sessions.snapshots.RESUME_BACKOFF_S", 0)


def _age_stop(engine, session_id) -> None:
    """Move the stop's state clock (when the session entered ``stopping``) past the step deadline."""
    past = utcnow() - timedelta(seconds=config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S + 60)
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(state_since=past))
        db.commit()


async def _ready_stop_with_unknown_resume(service, repo, snapshots, fake_port, fake_host) -> tuple[str, str, str]:
    """A ``work`` stop whose pre-stop tag reads ready and whose resume answers ``OutcomeUnknown`` (stand dd10ea5f).
    Returns (session id, actor, stop row id) with the port and host logs cleared, before the checkpoint reply."""
    _ready_on_tag(fake_port)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    stop_row_id = repo.get(session_id).snapshot_in_progress
    fake_port.fail("resume", OutcomeUnknown(actor), always=True)  # every bounded retry stays unknown
    fake_port.calls.clear()
    fake_host.calls.clear()
    return session_id, actor, stop_row_id


# The stop's resume, still unknown after every bounded retry (each one re-reads the actor).
UNKNOWN_RESUMES = ["resume", "get"] * 3


async def test_a_ready_stop_whose_resume_is_unknown_deletes_without_resuming_again(
    service, repo, snapshots, engine, fake_port, fake_host, no_backoff
):
    """The pre-stop resume (retried while unknown) is the stop's only resume; still unknown, it goes straight to the delete -> ``stopped`` with
    the ready stop row as the continue source, and no ``session.stop`` step is begun."""
    session_id, actor, stop_row_id = await _ready_stop_with_unknown_resume(
        service, repo, snapshots, fake_port, fake_host
    )

    await snapshots.checkpoint_done(actor)

    assert _mutations(fake_port) == ["suspend", "snapshot", *UNKNOWN_RESUMES, "delete"]
    _assert_stopped(repo, fake_port, session_id, actor, window=True)
    assert repo.get_snapshot(stop_row_id).state == SnapshotRowState.READY
    assert _stop_messages(engine, session_id) == []


async def test_the_stop_step_after_a_ready_stop_snapshot_makes_no_resume(
    service, repo, snapshots, engine, fake_port, fake_host
):
    _ready_on_tag(fake_port)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    stop_row_id = await _stop_step(repo, snapshots, fake_port, fake_host, session_id, actor)
    assert repo.get_snapshot(stop_row_id).state == SnapshotRowState.READY

    await _answer_the_stop_step(repo, snapshots, session_id, actor)

    assert _mutations(fake_port) == ["delete"]
    _assert_stopped(repo, fake_port, session_id, actor, window=True)


async def test_a_stop_delete_whose_outcome_is_unknown_is_retried_until_it_succeeds(
    service, repo, snapshots, engine, fake_port, fake_host, no_backoff
):
    session_id, actor, _ = await _ready_stop_with_unknown_resume(service, repo, snapshots, fake_port, fake_host)
    fake_port.fail("delete", OutcomeUnknown(actor))

    await snapshots.checkpoint_done(actor)

    assert _mutations(fake_port) == ["suspend", "snapshot", *UNKNOWN_RESUMES, "delete", "get", "delete"]
    _assert_stopped(repo, fake_port, session_id, actor, window=True)


async def test_a_stop_delete_whose_outcome_is_unknown_and_the_actor_reads_gone_stops(
    service, repo, snapshots, engine, fake_port, fake_host, no_backoff
):
    """The unknown delete took effect: the re-read finds no actor, which counts as deleted."""
    session_id, actor, _ = await _ready_stop_with_unknown_resume(service, repo, snapshots, fake_port, fake_host)
    original = fake_port.delete

    async def delete_then_unknown(name, uid=None):
        await original(name, uid=uid)
        raise OutcomeUnknown(name)

    fake_port.delete = delete_then_unknown

    await snapshots.checkpoint_done(actor)

    assert _mutations(fake_port) == ["suspend", "snapshot", *UNKNOWN_RESUMES, "delete", "get"]
    _assert_stopped(repo, fake_port, session_id, actor, window=True)


async def test_a_stop_delete_still_unknown_within_the_deadline_stays_stopping(
    service, repo, snapshots, engine, fake_port, fake_host, no_backoff
):
    """Within the stop deadline an unconfirmed delete leaves ``stopping`` without a step, for settle past it."""
    from codemie.service.codeminions.sessions.snapshots import STOP_DELETE_ATTEMPTS

    session_id, actor, _ = await _ready_stop_with_unknown_resume(service, repo, snapshots, fake_port, fake_host)
    fake_port.fail("delete", OutcomeUnknown(actor), always=True)

    await snapshots.checkpoint_done(actor)

    session = repo.get(session_id)
    assert (session.state, session.step_kind) == (SessionState.STOPPING, None)
    assert fake_port.count("delete") == STOP_DELETE_ATTEMPTS
    assert actor in fake_port.actors
    assert repo.open_binding(session_id) is not None


async def test_a_stop_delete_unconfirmed_past_the_deadline_stops_and_leaves_the_actor_to_the_reconciler(
    service, repo, snapshots, engine, fake_port, fake_host, no_backoff
):
    """Past the stop deadline the session ends ``stopped`` with its ready stop row as the continue source; the
    binding stays open, naming the live actor, so the reconciler deletes it later."""
    session_id, actor, stop_row_id = await _ready_stop_with_unknown_resume(
        service, repo, snapshots, fake_port, fake_host
    )
    fake_port.fail("delete", OutcomeUnknown(actor), always=True)
    _age_stop(engine, session_id)

    await snapshots.checkpoint_done(actor)

    session = repo.get(session_id)
    assert (session.state, session.step_kind, session.snapshot_in_progress) == (SessionState.STOPPED, None, None)
    assert session.continue_until is not None
    assert repo.get_snapshot(stop_row_id).state == SnapshotRowState.READY
    assert actor in fake_port.actors
    assert repo.open_binding(session_id).actor_name == actor


# --- stand fix 5: a phase-switch resume whose outcome is unknown ---------------------------------------------------


@pytest.fixture
def no_resume_backoff(monkeypatch):
    monkeypatch.setattr("codemie.service.codeminions.sessions.snapshots.RESUME_BACKOFF_S", 0)


def _age_row(engine, row_id) -> None:
    """Move the snapshot's ``taken_at`` past the step deadline."""
    past = utcnow() - timedelta(seconds=config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S + 60)
    with Session(engine) as db:
        db.exec(update(CodeMinionsSessionSnapshot).where(CodeMinionsSessionSnapshot.id == row_id).values(taken_at=past))
        db.commit()


async def test_a_phase_switch_resume_unknown_that_landed_goes_on_in_work(
    service, repo, snapshots, engine, fake_port, fake_host, no_resume_backoff
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _begin_phase_switch(repo, snapshots, session_id)
    original = fake_port.resume

    async def resume_then_unknown(name):
        await original(name)
        raise OutcomeUnknown(name)

    fake_port.resume = resume_then_unknown

    await snapshots.checkpoint_done(actor)

    assert repo.get(session_id).state == SessionState.WORK
    assert repo.get(session_id).snapshot_in_progress is None
    assert fake_port.count("resume") == 1
    assert fake_port.actors[actor].state == RUNNING


async def test_a_phase_switch_resume_unknown_is_retried_until_it_resumes(
    service, repo, snapshots, engine, fake_port, fake_host, no_resume_backoff
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await _begin_phase_switch(repo, snapshots, session_id)
    fake_port.fail("resume", OutcomeUnknown(actor))

    await snapshots.checkpoint_done(actor)

    assert repo.get(session_id).state == SessionState.WORK
    assert fake_port.count("resume") == 2
    assert fake_port.actors[actor].state == RUNNING


async def test_a_phase_switch_resume_still_unknown_within_the_deadline_leaves_the_step_for_settle(
    service, repo, snapshots, engine, fake_port, fake_host, no_resume_backoff
):
    from codemie.service.codeminions.sessions.snapshots import RESUME_ATTEMPTS

    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row_id = await _begin_phase_switch(repo, snapshots, session_id)
    fake_port.fail("resume", OutcomeUnknown(actor), always=True)

    await snapshots.checkpoint_done(actor)

    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    assert (session.snapshot_in_progress, session.snapshot_step) == (row_id, SnapshotStep.BACKEND)
    assert fake_port.count("resume") == RESUME_ATTEMPTS


async def test_a_phase_switch_resume_still_unknown_past_the_deadline_fails_the_session(
    service, repo, snapshots, engine, fake_port, fake_host, no_resume_backoff
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row_id = await _begin_phase_switch(repo, snapshots, session_id)
    fake_port.fail("resume", OutcomeUnknown(actor), always=True)
    _age_row(engine, row_id)

    await snapshots.checkpoint_done(actor)

    session = repo.get(session_id)
    assert session.state == SessionState.FAILED
    assert session.snapshot_in_progress is None


async def test_a_phase_switch_resume_still_unknown_is_failed_by_settle_past_the_deadline(
    service, repo, snapshots, engine, fake_port, fake_host, no_resume_backoff
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    row_id = await _begin_phase_switch(repo, snapshots, session_id)
    fake_port.fail("resume", OutcomeUnknown(actor), always=True)
    await snapshots.checkpoint_done(actor)
    _age_row(engine, row_id)
    _expire_step(engine, session_id)

    assert await snapshots.settle(session_id) is True

    assert repo.get(session_id).state == SessionState.FAILED


async def test_an_admin_resume_still_unknown_stays_resuming_for_settle(
    service, repo, snapshots, engine, fake_port, fake_host, no_resume_backoff
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    await snapshots.checkpoint_done(actor)
    assert repo.get(session_id).state == SessionState.SUSPENDED
    fake_port.fail("resume", OutcomeUnknown(actor), always=True)

    view = await service.resume(session_id)

    assert view.state == SessionState.RESUMING


@pytest.fixture
def short_files_wait(monkeypatch):
    from codemie.service.codeminions.sessions import snapshots as snapshots_module

    monkeypatch.setattr(snapshots_module, "FILES_FIRST_WAIT_S", 0.6)
    monkeypatch.setattr(snapshots_module, "_FILES_POLL_S", 0.05)


async def test_a_files_first_task_waits_for_the_chat_to_release_it_and_goes_with_the_released_task(
    service, repo, snapshots, engine, fake_port, fake_host, short_files_wait
):
    import asyncio

    session_id, actor = await _started_files_first(service)
    assert repo.record_hello(repo.open_binding(session_id).id, 1, supports_files=True)

    setup = asyncio.create_task(snapshots.setup_done(actor))
    await asyncio.sleep(0.2)
    assert repo.get(session_id).state == SessionState.STARTING  # held: the files are not in the sandbox yet
    assert repo.release_first_task(session_id, "task\n\nWorkspace files:\n- a.txt is in the workspace at /x/a.txt")
    await setup

    assert repo.get(session_id).state == SessionState.WORK
    [agent] = [row for row in outbox_rows(engine, session_id) if row.kind == KIND_AGENT]
    assert "/x/a.txt" in agent.payload["content"][0]["text"]


async def test_a_files_first_task_that_is_never_released_goes_after_the_bounded_wait(
    service, repo, snapshots, engine, fake_port, fake_host, short_files_wait
):
    session_id, actor = await _started_files_first(service)
    assert repo.record_hello(repo.open_binding(session_id).id, 1, supports_files=True)

    await snapshots.setup_done(actor)

    assert repo.get(session_id).state == SessionState.WORK
    assert [row for row in outbox_rows(engine, session_id) if row.kind == KIND_AGENT]
