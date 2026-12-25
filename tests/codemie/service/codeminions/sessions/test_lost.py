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

"""Binding-checked ``actor_lost`` and the shared confirm-gone read (``SnapshotEngine.reads_gone``)."""

from __future__ import annotations

import dataclasses
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from sqlmodel import SQLModel

from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsOutboxMessage,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
)
from codemie.configs import config
from codemie.rest_api.security.user import User
from codemie.service.codeminions.channel.outbox import STOP_KIND
from codemie.service.codeminions.sessions.refusals import RetentionOver
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
from codemie.service.codeminions.sessions.snapshots import LostContext, SnapshotEngine
from codemie.service.codeminions.sandbox.values import SandboxState
from tests.codemie.service.codeminions.sessions.conftest import (
    CRASHED,
    RUNNING,
    SUSPENDED,
    DrainingSnapshotEngine,
    watch_policy,
)
from tests.codemie.service.codeminions.loop_guard import watch_loop
from tests.codemie.sqlite_harness import constrained_sqlite_engine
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
def snapshots(repo, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host)


async def _lost_in_work(service, repo, snapshots, fake_port, fake_host, ready: bool = True) -> tuple[str, str]:
    """A ``work`` session whose actor is gone; its ``phase_switch`` row is ready when ``ready`` (else failed).
    Returns (id, binding id)."""
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    session = repo.get(view.id)
    assert session.state == SessionState.WORK
    assert session.snapshot_in_progress is None
    row = repo.latest_snapshot(view.id, reason=SnapshotReason.PHASE_SWITCH)
    repo.set_row_state(row.id, SnapshotRowState.READY if ready else SnapshotRowState.FAILED)
    del fake_port.actors[view.actor_name]
    fake_port.calls.clear()
    fake_host.calls.clear()
    return view.id, repo.open_binding(view.id).id


async def test_actor_lost_with_current_binding_replaces(service, repo, snapshots, fake_port, fake_host):
    session_id, b1 = await _lost_in_work(service, repo, snapshots, fake_port, fake_host)

    await snapshots.actor_lost(session_id, LostContext(binding_id=b1))

    assert fake_port.count("create") == 1
    assert repo.get(session_id).state == SessionState.WORK
    assert repo.open_binding(session_id).id != b1


async def test_actor_lost_with_superseded_binding_does_nothing(service, repo, snapshots, fake_port, fake_host):
    session_id, b1 = await _lost_in_work(service, repo, snapshots, fake_port, fake_host)
    repo.end_binding_by_id(b1)
    b2 = repo.insert_binding(session_id, "other-actor")
    before = repo.get(session_id)

    await snapshots.actor_lost(session_id, LostContext(binding_id=b1))

    after = repo.get(session_id)
    assert (after.state, after.version) == (SessionState.WORK, before.version)
    assert fake_port.count("create") == 0
    assert repo.open_binding(session_id).id == b2.id


async def test_actor_lost_of_a_revoked_session_is_not_replaced(service, repo, snapshots, fake_port, fake_host):
    session_id, b1 = await _lost_in_work(service, repo, snapshots, fake_port, fake_host)
    assert repo.revoke(session_id)
    before = repo.get(session_id)

    await snapshots.actor_lost(session_id, LostContext(binding_id=b1))

    after = repo.get(session_id)
    assert (after.state, after.version) == (SessionState.WORK, before.version)
    assert fake_port.count("create") == 0
    assert repo.open_binding(session_id).id == b1


async def test_actor_lost_when_already_resuming_does_nothing(service, repo, snapshots, fake_port, fake_host):
    session_id, b1 = await _lost_in_work(service, repo, snapshots, fake_port, fake_host)
    session = repo.get(session_id)
    assert repo.transition(session.id, session.version, [SessionState.WORK], SessionState.RESUMING)
    before = repo.get(session_id)

    await snapshots.actor_lost(session_id, LostContext(binding_id=b1))

    after = repo.get(session_id)
    assert (after.state, after.version) == (SessionState.RESUMING, before.version)
    assert fake_port.count("create") == 0
    assert repo.open_binding(session_id).id == b1


async def test_actor_lost_without_ready_row_on_current_binding_fails(service, repo, snapshots, fake_port, fake_host):
    session_id, b1 = await _lost_in_work(service, repo, snapshots, fake_port, fake_host, ready=False)

    await snapshots.actor_lost(session_id, LostContext(binding_id=b1))

    assert repo.get(session_id).state == SessionState.FAILED
    assert fake_port.count("create") == 0


async def test_actor_lost_without_ready_row_on_superseded_binding_does_nothing(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, b1 = await _lost_in_work(service, repo, snapshots, fake_port, fake_host, ready=False)
    repo.end_binding_by_id(b1)
    b2 = repo.insert_binding(session_id, "other-actor")
    before = repo.get(session_id)

    await snapshots.actor_lost(session_id, LostContext(binding_id=b1))

    after = repo.get(session_id)
    assert (after.state, after.version) == (SessionState.WORK, before.version)
    assert repo.open_binding(session_id).id == b2.id


async def test_actor_lost_without_ready_row_when_already_resuming_does_nothing(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, b1 = await _lost_in_work(service, repo, snapshots, fake_port, fake_host, ready=False)
    session = repo.get(session_id)
    assert repo.transition(session.id, session.version, [SessionState.WORK], SessionState.RESUMING)
    before = repo.get(session_id)

    await snapshots.actor_lost(session_id, LostContext(binding_id=b1))

    after = repo.get(session_id)
    assert (after.state, after.version) == (SessionState.RESUMING, before.version)
    assert repo.open_binding(session_id).id == b1


@pytest.mark.parametrize(
    ("status", "gone"),
    [(None, True), (CRASHED, True), (RUNNING, False), (SUSPENDED, False), (SandboxState.UNKNOWN, False)],
)
async def test_reads_gone(status, gone, snapshots, fake_port):
    actor = (await fake_port.create("actor-1", template="tpl-a")).name
    if status is None:
        del fake_port.actors[actor]
    else:
        fake_port.set_actor_status(actor, status)

    assert await snapshots.reads_gone("session-1", actor) is gone


# --- off the event loop (AR-8) --------------------------------------------------------------------------------------


async def test_a_lost_session_pass_keeps_db_work_off_the_loop(service, repo, snapshots, fake_port, fake_host):
    session_id, b1 = await _lost_in_work(service, repo, snapshots, fake_port, fake_host)

    with watch_loop() as guard:
        await snapshots.actor_lost(session_id, LostContext(binding_id=b1))

    guard.assert_clean()
    assert repo.open_binding(session_id).id != b1


async def test_a_lost_session_without_a_ready_row_keeps_db_work_off_the_loop(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, _ = await _lost_in_work(service, repo, snapshots, fake_port, fake_host, ready=False)

    with watch_loop() as guard:
        await snapshots.actor_lost(session_id, LostContext())

    guard.assert_clean()
    assert repo.get(session_id).state == SessionState.FAILED


# --- the egress policy step (AC7) ----------------------------------------------------------------------------------


async def test_lost_actor_replace_applies_the_egress_policy_before_hello(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, b1 = await _lost_in_work(service, repo, snapshots, fake_port, fake_host)
    seen = watch_policy(fake_port, fake_host)

    await snapshots.actor_lost(session_id, LostContext(binding_id=b1))

    actor = repo.open_binding(session_id).actor_name
    assert seen == [(actor, [])]
    assert ("hello", UUID(session_id)) in fake_host.calls


async def test_lost_actor_replace_with_unset_egress_urls_deletes_the_new_actor_and_fails(
    service, repo, snapshots, fake_port, fake_host, monkeypatch
):
    session_id, b1 = await _lost_in_work(service, repo, snapshots, fake_port, fake_host)
    monkeypatch.setattr(config, "CODEMINIONS_GATEWAY_BASE_URL", "")
    monkeypatch.setattr(config, "CODEMINIONS_LLM_BASE_URL", "")

    await snapshots.actor_lost(session_id, LostContext(binding_id=b1))

    assert repo.get(session_id).state == SessionState.FAILED
    [(_, created)] = [c for c in fake_port.calls if c[0] == "create"]
    assert fake_port.count("ensure_egress_policy") == 0
    assert ("delete", created) in fake_port.calls
    assert fake_port.actors == {}
    assert repo.binding_by_actor(created) is None
    assert fake_host.calls == []


@pytest.mark.parametrize("stop_step", [False, True], ids=["pre_stop_snapshot", "stop_step"])
async def test_lost_actor_during_a_work_stop_ends_stopped(stop_step, service, repo, snapshots, fake_port, fake_host):
    """A work stop whose actor is lost in either step ends ``stopped``, never ``failed``, with a window: from the
    tagged stop row in the ``session.stop`` step, else from the pending ``phase_switch`` row (AC7)."""
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    await service.stop(view.id)
    stop_row = repo.get_snapshot(repo.get(view.id).snapshot_in_progress)
    assert stop_row.reason == SnapshotReason.STOP
    if stop_step:
        await snapshots.checkpoint_done(view.actor_name)
        assert repo.get(view.id).step_kind == STOP_KIND
    step = snapshots.current_step(view.id) if not stop_step else None
    tagged_state = repo.get_snapshot(stop_row.id).state
    del fake_port.actors[view.actor_name]
    fake_port.calls.clear()

    await snapshots.actor_lost(view.id, LostContext(step, SnapshotRowState.FAILED))

    session = repo.get(view.id)
    assert session.state == SessionState.STOPPED
    assert session.snapshot_in_progress is None and session.step_kind is None
    assert session.continue_until is not None
    expected_source = stop_row.id if stop_step else repo.latest_snapshot(view.id, SnapshotReason.PHASE_SWITCH).id
    assert repo.continue_source(view.id).id == expected_source
    assert fake_port.count("create") == 0
    expected = tagged_state if stop_step else SnapshotRowState.FAILED
    assert repo.get_snapshot(stop_row.id).state == expected


async def test_lost_actor_during_a_stop_step_without_a_marker_deletes_and_ends_stopped(
    service, repo, snapshots, engine, fake_port, fake_host
):
    """The ``session.stop`` step needs no marker row: a lost actor during it is dispatched on the step's kind, the
    sandbox is deleted (``NotFound`` counting as deleted) and the session ends ``stopped`` with no step left."""
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    await service.stop(view.id)
    await snapshots.checkpoint_done(view.actor_name)
    assert (repo.get(view.id).step_kind, repo.get(view.id).snapshot_in_progress) == (STOP_KIND, None)
    del fake_port.actors[view.actor_name]
    fake_port.calls.clear()

    await snapshots.actor_lost(view.id, LostContext())

    session = repo.get(view.id)
    assert session.state == SessionState.STOPPED
    assert (session.step_kind, session.step_message_id, session.step_since, session.snapshot_step) == (None,) * 4
    assert ("delete", view.actor_name) in fake_port.calls
    assert fake_port.count("create") == 0


# --- the Step handle (spec "Step handle and end writer") -----------------------------------------------------------


async def test_lost_actor_takes_its_row_from_the_step_handle(service, repo, snapshots, fake_port, fake_host):
    """The lost path reads the marker row from the ``Step`` it is given: a suspend step's actor lost ends
    ``suspended`` with no step left, whatever the context carries besides the step."""
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    await service.suspend(view.id)
    step = snapshots.current_step(view.id)
    assert step.row is not None and step.row.reason == SnapshotReason.SUSPEND
    del fake_port.actors[view.actor_name]
    fake_port.calls.clear()

    await snapshots.actor_lost(view.id, LostContext(step=step))

    session = repo.get(view.id)
    assert session.state == SessionState.SUSPENDED
    assert (session.step_kind, session.snapshot_in_progress) == (None, None)
    assert fake_port.count("create") == 0


async def test_lost_context_carries_the_step_not_a_row():
    assert [f.name for f in dataclasses.fields(LostContext)][0] == "step"
    assert "row" not in {f.name for f in dataclasses.fields(LostContext)}


@pytest.mark.parametrize("method", ["fail_snapshot", "finish_snapshot", "finish_stop_row"])
async def test_the_end_paths_take_the_step_handle(method):
    parameters = inspect.signature(getattr(SnapshotEngine, method)).parameters
    assert "step" in parameters and "row" not in parameters


# --- the continue source of a stop whose sandbox was lost (AC7) ----------------------------------------------------


async def _lost_during_a_work_stop(service, repo, snapshots, fake_port, phase_switch_state: str) -> str:
    """A work stop whose actor is lost under its pre-stop snapshot, the ``phase_switch`` row ``phase_switch_state``:
    the lost path ends the stop. Returns the session id."""
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    row = repo.latest_snapshot(view.id, reason=SnapshotReason.PHASE_SWITCH)
    repo.set_row_state(row.id, phase_switch_state)
    await service.stop(view.id)
    step = snapshots.current_step(view.id)
    del fake_port.actors[view.actor_name]
    fake_port.calls.clear()
    await snapshots.actor_lost(view.id, LostContext(step, SnapshotRowState.FAILED))
    return view.id


async def test_a_stop_lost_with_an_older_ready_row_ends_stopped_and_continues_from_that_row(
    service, repo, snapshots, fake_port, fake_host
):
    """AC7: no stop snapshot, but an older ready row: ``stopped`` (never ``failed``) with a window, and continue
    restores that row."""
    session_id = await _lost_during_a_work_stop(service, repo, snapshots, fake_port, SnapshotRowState.READY)
    phase_switch = repo.latest_snapshot(session_id, reason=SnapshotReason.PHASE_SWITCH)

    session = repo.get(session_id)
    assert session.state == SessionState.STOPPED
    assert session.continue_until is not None
    assert repo.continue_source(session_id).id == phase_switch.id

    view = await service.continue_session(session_id)

    assert view.state == SessionState.WORK
    assert fake_port.actors[view.actor_name].source_snapshot == phase_switch.tag_name


async def test_a_stop_lost_without_a_ready_or_pending_row_has_no_window_and_continue_is_410(
    service, repo, snapshots, fake_port, fake_host
):
    session_id = await _lost_during_a_work_stop(service, repo, snapshots, fake_port, SnapshotRowState.FAILED)

    session = repo.get(session_id)
    assert session.state == SessionState.STOPPED
    assert session.continue_until is None
    assert repo.continue_source(session_id) is None
    with pytest.raises(RetentionOver):
        await service.continue_session(session_id)
    assert fake_port.count("create") == 0


# --- the reason dispatch: any reason but stop and suspend takes the phase-switch path (4h AC8) ------------------------


@pytest.mark.parametrize("reason", ["interval", "no-such-reason"])
async def test_actor_lost_sends_any_other_reason_down_the_phase_switch_path(snapshots, reason):
    """A stored legacy ``'interval'`` (a raw string from the DB) is replaced like a phase switch, and is logged."""
    step = SimpleNamespace(kind="session.agent", row=SimpleNamespace(id=7, reason=reason))
    with (
        patch.object(snapshots._loss, "_lost_continue", AsyncMock()) as lost_continue,
        patch.object(snapshots, "finish_stop_row", AsyncMock()) as stop_row,
        patch("codemie.service.codeminions.sessions.lost.logger") as log,
    ):
        await snapshots.actor_lost("sid", LostContext(step=step))

    lost_continue.assert_awaited_once()
    stop_row.assert_not_awaited()
    logged = "\n".join(str(arg) for c in log.method_calls for arg in c.args)
    assert f"reason {reason} is not phase_switch" in logged
