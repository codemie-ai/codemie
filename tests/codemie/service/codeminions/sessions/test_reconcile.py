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

"""One reconcile pass (``Reconciler.run_pass``): gating, per-item isolation, settle, diff, lost sandboxes, orphans,
failed sessions' actors and the snapshot-row steps (retention, pending, delete failed, uncertain)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import UUID

import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel

from codemie.configs import config
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository, SnapshotStart
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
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
from codemie.rest_api.models.codeminions_quota import CodeMinionsPendingAnswer
from codemie.rest_api.security.user import User
from codemie.service.codeminions.channel.outbox import checkpoint_retry_message_id, control_message_id
from codemie.service.codeminions.sessions.reconcile import PendingAnswerSweep, Reconciler
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
from codemie.service.codeminions.sandbox.errors import NotFound, OutcomeUnknown, ProviderError, ProviderUnavailable
from codemie.service.codeminions.sandbox.values import Actor, Diff, Readiness, Snapshot
from tests.codemie.service.codeminions.sessions.conftest import (
    CRASHED,
    RUNNING,
    SUSPENDED,
    DrainingSnapshotEngine,
    outbox_rows,
)
from tests.codemie.service.codeminions.loop_guard import watch_loop
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
    CodeMinionsPendingAnswer.__table__,
]
USER = User(id="admin-1", username="admin")
FLAG = "codemie.configs.customer_config.CustomerConfig.is_feature_enabled"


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


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(engine=engine)


@pytest.fixture
def service(repo, fake_runtime, fake_host):
    return CodeMinionsSessionService(repo, fake_runtime, fake_host)


@pytest.fixture
def snapshots(repo, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host)


@pytest.fixture
def reconciler(repo, fake_runtime, snapshots):
    return Reconciler(repo, fake_runtime, snapshots)


def _clear(fake_port, fake_host) -> None:
    fake_port.calls.clear()
    fake_host.calls.clear()


def _age(engine, session_id: str, seconds: int) -> None:
    """Move the session's state clock (and step clock, under a marker) ``seconds`` into the past."""
    past = utcnow() - timedelta(seconds=seconds)
    with Session(engine) as db:
        session = db.get(CodeMinionsSession, session_id)
        values = {"state_since": past}
        if session.step_since is not None:
            values["step_since"] = past
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(**values))
        db.commit()


async def _in_work(service, repo, snapshots, fake_port, fake_host, ready: bool = True) -> tuple[str, str]:
    """A ``work`` session with no marker; its ``phase_switch`` row is ``ready`` when ``ready``. Returns (id, actor)."""
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    session = repo.get(view.id)
    assert session.state == SessionState.WORK
    assert session.snapshot_in_progress is None
    row = repo.latest_snapshot(view.id, reason=SnapshotReason.PHASE_SWITCH)
    repo.set_row_state(row.id, SnapshotRowState.READY if ready else SnapshotRowState.FAILED)
    _clear(fake_port, fake_host)
    return view.id, view.actor_name


def _assert_replaced(repo, fake_port, session_id: str, old_binding_id: str) -> None:
    session = repo.get(session_id)
    assert session.state == SessionState.WORK
    binding = repo.open_binding(session_id)
    assert binding.id != old_binding_id
    source = repo.newest_restorable(session_id)
    assert fake_port.actors[binding.actor_name].source_snapshot == source.tag_name


def _assert_untouched(repo, fake_port, session_id: str, before: CodeMinionsSession, binding_id: str) -> None:
    after = repo.get(session_id)
    assert (after.state, after.version) == (before.state, before.version)
    assert repo.open_binding(session_id).id == binding_id
    assert fake_port.count("create") == 0


# --- AC2: lost sandboxes are replaced -------------------------------------------------------------------------------


async def test_pass_replaces_work_session_whose_actor_is_missing(
    service, repo, snapshots, reconciler, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    old_binding = repo.open_binding(session_id).id
    del fake_port.actors[actor]

    await reconciler.run_pass()

    _assert_replaced(repo, fake_port, session_id, old_binding)
    assert fake_port.count("create") == 1


async def test_pass_replaces_work_session_whose_actor_is_crashed(
    service, repo, snapshots, reconciler, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    old_binding = repo.open_binding(session_id).id
    fake_port.set_actor_status(actor, CRASHED)

    await reconciler.run_pass()

    _assert_replaced(repo, fake_port, session_id, old_binding)
    assert fake_port.count("create") == 1


async def test_pass_leaves_a_healthy_work_session_alone(service, repo, snapshots, reconciler, fake_port, fake_host):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    before = repo.get(session_id)
    binding = repo.open_binding(session_id).id

    await reconciler.run_pass()

    _assert_untouched(repo, fake_port, session_id, before, binding)
    assert fake_port.count("diff") == 1


# --- AC3: what the loop leaves alone, and a loss with no restore point ----------------------------------------------


async def test_pass_leaves_suspended_session_with_missing_actor(
    service, repo, snapshots, reconciler, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    await snapshots.checkpoint_done(actor)
    assert repo.get(session_id).state == SessionState.SUSPENDED
    before = repo.get(session_id)
    binding = repo.open_binding(session_id).id
    del fake_port.actors[actor]
    _clear(fake_port, fake_host)

    await reconciler.run_pass()

    _assert_untouched(repo, fake_port, session_id, before, binding)
    assert fake_port.count("get") == 0


async def test_pass_leaves_work_session_with_a_marker_to_settle(
    service, repo, snapshots, reconciler, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    session = repo.get(session_id)
    assert repo.begin_snapshot(
        session.id, session.version, SnapshotReason.PHASE_SWITCH, "tag-phase-switch", SnapshotStart()
    )
    before = repo.get(session_id)
    binding = repo.open_binding(session_id).id
    del fake_port.actors[actor]

    await reconciler.run_pass()

    _assert_untouched(repo, fake_port, session_id, before, binding)
    assert repo.get(session_id).snapshot_in_progress is not None


async def test_pass_fails_work_session_whose_actor_is_missing_and_has_no_ready_row(
    service, repo, snapshots, reconciler, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host, ready=False)
    del fake_port.actors[actor]

    await reconciler.run_pass()

    assert repo.get(session_id).state == SessionState.FAILED
    assert fake_port.count("create") == 0


async def test_pass_skips_session_whose_actor_reads_running_on_the_fresh_read(
    service, repo, snapshots, reconciler, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    before = repo.get(session_id)
    binding = repo.open_binding(session_id).id

    async def stale_diff(known_actors, known_snapshots):
        fake_port.calls.append(("diff",))
        return Diff((), (), frozenset({actor}), frozenset())

    with patch.object(fake_port, "diff", stale_diff):
        await reconciler.run_pass()

    _assert_untouched(repo, fake_port, session_id, before, binding)
    assert fake_port.count("get") == 1


async def test_pass_skips_session_whose_open_binding_changed_since_the_diff(
    service, repo, snapshots, reconciler, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    old_binding = repo.open_binding(session_id).id
    del fake_port.actors[actor]
    original = fake_port.diff
    rebound = {}

    async def diff_then_rebind(known_actors, known_snapshots):
        result = await original(known_actors, known_snapshots)
        repo.end_binding_by_id(old_binding)
        rebound["binding"] = repo.insert_binding(session_id, "cm-rebound")
        await fake_port.create("cm-rebound", template="tpl-a")
        return result

    with patch.object(fake_port, "diff", diff_then_rebind):
        before = repo.get(session_id)
        await reconciler.run_pass()

    after = repo.get(session_id)
    assert (after.state, after.version) == (SessionState.WORK, before.version)
    assert repo.open_binding(session_id).id == rebound["binding"].id
    assert fake_port.count("create") == 1  # the rebind's own create only


# --- AC8: settle candidates ---------------------------------------------------------------------------------------


async def test_pass_settles_an_expired_resuming_with_a_uid_less_binding(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    source = repo.newest_restorable(session_id)
    session = repo.get(session_id)
    assert repo.transition(session_id, session.version, [SessionState.WORK], SessionState.RESUMING)
    old = repo.open_binding(session_id)
    repo.end_binding_by_id(old.id)
    del fake_port.actors[actor]
    binding = repo.insert_binding(session_id, "cm-in-flight")
    await fake_port.create(binding.actor_name, template=source.template_name, snapshot=source.tag_name)
    _age(engine, session_id, config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S + 60)
    _clear(fake_port, fake_host)

    await reconciler.run_pass()

    assert repo.get(session_id).state == SessionState.WORK
    finished = repo.open_binding(session_id)
    assert finished.id == binding.id
    assert finished.actor_uid == fake_port.actors["cm-in-flight"].uid
    assert fake_port.count("create") == 0


async def test_pass_settles_a_starting_session_past_the_start_deadline(
    service, repo, reconciler, engine, fake_port, fake_host
):
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    _age(engine, view.id, config.CODEMINIONS_START_DEADLINE_S + 60)
    _clear(fake_port, fake_host)

    await reconciler.run_pass()

    assert repo.get(view.id).state == SessionState.FAILED


async def test_pass_settles_an_expired_marker(service, repo, snapshots, reconciler, engine, fake_port, fake_host):
    session_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    session = repo.get(session_id)
    assert repo.begin_snapshot(
        session.id, session.version, SnapshotReason.PHASE_SWITCH, "tag-phase-switch", SnapshotStart()
    )
    _age(engine, session_id, config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S + 60)

    await reconciler.run_pass()

    assert repo.get(session_id).snapshot_in_progress is None


# --- AC1: gating ------------------------------------------------------------------------------------------------------


async def test_refused_attempt_redriven_after_restart(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host
):
    """A busy refusal of the pre-stop checkpoint was stored and acked, but its retry row was never written (the
    process restarted in between): a pass writes it from the stored refusal, and a second pass writes nothing more."""
    session_id, _actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    stop_row = repo.get(session_id).snapshot_in_progress
    events = CodeMinionsEventRepository(engine=engine)
    events.open_generation(session_id, 0, "st-1", 0)
    error = {"code": "busy", "message": "agent is busy", "retryable": True}
    refused = {"message_id": control_message_id(stop_row), "error": error}
    events.store_events(
        session_id,
        1,
        [{"seq": 1, "time": "2026-11-19T00:00:01Z", "kind": "message.refused", "source": "host", "payload": refused}],
    )
    events.mark_acked(session_id, 1, 1)
    _clear(fake_port, fake_host)

    await reconciler.run_pass()
    await reconciler.run_pass()

    rows = [r for r in outbox_rows(engine, session_id, kind="session.checkpoint") if r.snapshot_id == stop_row]
    first = control_message_id(stop_row)
    assert [r.message_id for r in rows] == [first, checkpoint_retry_message_id(first)]
    assert rows[1].state == OutboxState.PENDING
    assert ("deliver", UUID(session_id)) in fake_host.calls
    assert repo.get(session_id).state == SessionState.STOPPING


async def test_refused_pause_redriven_after_restart_is_aborted(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host
):
    """CR-009: a busy refusal of a pause's checkpoint was stored and acked, but the abort was never written
    (a restart in between): a pass reads the stored refusal and the session is back in ``work``."""
    session_id, _actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    suspend_row = repo.get(session_id).snapshot_in_progress
    events = CodeMinionsEventRepository(engine=engine)
    events.open_generation(session_id, 0, "st-1", 0)
    error = {"code": "busy", "message": "agent is busy", "retryable": True}
    refused = {"message_id": control_message_id(suspend_row), "error": error}
    events.store_events(
        session_id,
        1,
        [{"seq": 1, "time": "2026-11-19T00:00:01Z", "kind": "message.refused", "source": "host", "payload": refused}],
    )
    events.mark_acked(session_id, 1, 1)
    _clear(fake_port, fake_host)

    await reconciler.run_pass()
    await snapshots.drain()

    session = repo.get(session_id)
    assert (session.state, session.snapshot_in_progress) == (SessionState.WORK, None)
    assert fake_port.count("snapshot") == 0


@pytest.mark.parametrize("off", ["flag", "runtime"])
async def test_pass_makes_no_port_call_when_flag_off_or_unavailable(
    off, service, repo, snapshots, reconciler, fake_runtime, fake_port, fake_host, flag_on
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    del fake_port.actors[actor]
    if off == "flag":
        flag_on.return_value = False
    else:
        fake_runtime.available = False

    await reconciler.run_pass()

    assert fake_port.calls == []
    assert repo.get(session_id).state == SessionState.WORK
    flag_on.assert_called_with("codeminions")


async def test_provider_unavailable_ends_the_pass_quietly(service, repo, snapshots, reconciler, fake_port, fake_host):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    del fake_port.actors[actor]
    fake_port.fail("diff", ProviderUnavailable("down"))

    await reconciler.run_pass()

    assert fake_port.count("get") == 0
    assert fake_port.count("create") == 0
    assert repo.get(session_id).state == SessionState.WORK


# --- AC10: per-item and per-step isolation ------------------------------------------------------------------------


async def test_failure_on_one_lost_session_does_not_stop_the_others(
    service, repo, snapshots, reconciler, fake_port, fake_host
):
    first, first_actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    second, second_actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    second_binding = repo.open_binding(second).id
    del fake_port.actors[first_actor]
    del fake_port.actors[second_actor]
    original = snapshots.actor_lost

    async def actor_lost(session_id, context):
        if session_id == first:
            raise RuntimeError("boom")
        await original(session_id, context)

    with patch.object(snapshots, "actor_lost", actor_lost):
        await reconciler.run_pass()

    assert repo.get(first).state == SessionState.WORK
    _assert_replaced(repo, fake_port, second, second_binding)


async def test_failing_settle_items_do_not_stop_the_later_steps(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host
):
    expired = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    _age(engine, expired.id, config.CODEMINIONS_START_DEADLINE_S + 60)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    binding = repo.open_binding(session_id).id
    del fake_port.actors[actor]

    async def settle(_session_id):
        raise RuntimeError("boom")

    with patch.object(snapshots, "settle", settle):
        await reconciler.run_pass()

    assert repo.get(expired.id).state == SessionState.STARTING
    _assert_replaced(repo, fake_port, session_id, binding)


async def test_failed_diff_step_still_runs_the_later_steps(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host
):
    failed_id, actor = await _failed_session(
        service, repo, snapshots, engine, fake_port, fake_host, config.CODEMINIONS_RETENTION_S + 60
    )
    stopped_id = _session_in(repo, engine, SessionState.STOPPED)
    row = _tag_row(engine, fake_port, stopped_id, "cm-stop-1")
    _stamp_as_source(engine, stopped_id, row)
    fake_port.calls.clear()
    fake_port.fail("diff", ProviderError("boom"))

    await reconciler.run_pass()

    assert repo.get_snapshot(row.id).state == SnapshotRowState.DELETED
    assert repo.open_binding(failed_id) is None
    assert actor not in fake_port.actors
    assert fake_port.count("create") == 0


async def test_failed_step_raising_does_not_stop_retention(reconciler, repo, engine, fake_port):
    session_id = _session_in(repo, engine, SessionState.STOPPED)
    row = _tag_row(engine, fake_port, session_id, "cm-stop-1")
    _stamp_as_source(engine, session_id, row)  # the window passed with the source's stamp

    def boom(_before):
        raise RuntimeError("boom")

    with patch.object(repo, "failed_with_open_binding", boom):
        await reconciler.run_pass()

    assert repo.get_snapshot(row.id).state == SnapshotRowState.DELETED


# --- AC4-AC5: orphans ---------------------------------------------------------------------------------------------


def _ago(seconds: int):
    return utcnow() - timedelta(seconds=seconds)


def _orphan_actor(fake_port, name: str, age_s: int | None) -> Actor:
    actor = Actor(name, f"uid-{name}", RUNNING, None if age_s is None else _ago(age_s), "tpl-a", None)
    fake_port.actors[name] = actor
    return actor


def _orphan_tag(fake_port, name: str, age_s: int | None) -> Snapshot:
    created = None if age_s is None else _ago(age_s)
    snap = Snapshot(name, f"uid-{name}", Readiness.READY, "tpl-a", "tpl-uid-a", created)
    fake_port.snapshots[name] = snap
    return snap


def _deletes(fake_port, method: str) -> list[str]:
    return [c[1] for c in fake_port.calls if c[0] == method]


@pytest.mark.usefixtures("orphan_delete_on")
async def test_orphan_actor_older_than_grace_is_deleted_by_uid(reconciler, fake_port):
    _orphan_actor(fake_port, "cm-old", 601)
    _orphan_actor(fake_port, "cm-young", 10)
    _orphan_actor(fake_port, "cm-no-time", None)
    seen: list[tuple[str, str | None]] = []
    original = fake_port.delete

    async def delete(name, uid=None):
        seen.append((name, uid))
        await original(name, uid=uid)

    with patch.object(fake_port, "delete", delete):
        await reconciler.run_pass()

    assert seen == [("cm-old", "uid-cm-old")]
    assert set(fake_port.actors) == {"cm-young", "cm-no-time"}


@pytest.mark.usefixtures("orphan_delete_on")
async def test_orphan_tag_older_than_grace_is_deleted_by_uid(reconciler, fake_port):
    _orphan_tag(fake_port, "cm-old-tag", 601)
    _orphan_tag(fake_port, "cm-young-tag", 10)
    _orphan_tag(fake_port, "cm-no-time-tag", None)
    seen: list[tuple[str, str | None]] = []
    original = fake_port.delete_snapshot

    async def delete_snapshot(name, uid=None):
        seen.append((name, uid))
        await original(name, uid=uid)

    with patch.object(fake_port, "delete_snapshot", delete_snapshot):
        await reconciler.run_pass()

    assert seen == [("cm-old-tag", "uid-cm-old-tag")]
    assert set(fake_port.snapshots) == {"cm-young-tag", "cm-no-time-tag"}


@pytest.mark.usefixtures("orphan_delete_on")
async def test_orphan_not_found_counts_as_deleted_and_the_others_go_on(reconciler, fake_port):
    _orphan_actor(fake_port, "cm-a", 601)
    _orphan_tag(fake_port, "cm-t", 601)
    fake_port.fail("delete", NotFound("cm-a"))

    await reconciler.run_pass()

    assert _deletes(fake_port, "delete") == ["cm-a"]
    assert "cm-t" not in fake_port.snapshots


@pytest.fixture
def orphan_delete_on():
    with patch.object(config, "CODEMINIONS_ORPHAN_DELETE", True):
        yield


METRIC = "codeminions_orphans_observed"


def _metric_calls(send) -> list[tuple[dict, int]]:
    return [(c.kwargs["attributes"], c.kwargs.get("count", 1)) for c in send.call_args_list if c.args[0] == METRIC]


async def test_orphans_are_report_only_by_default_and_counted_per_kind_per_pass(reconciler, fake_port):
    _orphan_actor(fake_port, "cm-old", 601)
    _orphan_tag(fake_port, "cm-old-tag", 601)

    with patch("codemie.service.codeminions.sessions.reconcile.BaseMonitoringService.send_count_metric") as send:
        await reconciler.run_pass()
        await reconciler.run_pass()

    assert fake_port.count("delete") == 0
    assert fake_port.count("delete_snapshot") == 0
    assert set(fake_port.actors) == {"cm-old"}
    calls = _metric_calls(send)
    assert len(calls) == 4
    for kind in ("actor", "snapshot"):
        assert calls.count(({"kind": kind, "reason": "report_only"}, 1)) == 2


async def test_orphans_over_the_brake_are_counted_with_reason_brake(reconciler, fake_port):
    for i in range(11):
        _orphan_actor(fake_port, f"cm-a{i}", 601)

    with (
        patch.object(config, "CODEMINIONS_ORPHAN_BRAKE", 10),
        patch("codemie.service.codeminions.sessions.reconcile.BaseMonitoringService.send_count_metric") as send,
    ):
        await reconciler.run_pass()

    assert fake_port.count("delete") == 0
    assert _metric_calls(send) == [({"kind": "actor", "reason": "brake"}, 11)]


@pytest.mark.usefixtures("orphan_delete_on")
async def test_orphan_delete_on_deletes_logs_precondition_and_sends_no_metric(reconciler, fake_port, fake_runtime):
    _orphan_actor(fake_port, "cm-old", 601)
    fake_runtime.scope = "my-space"

    with (
        patch("codemie.service.codeminions.sessions.reconcile.BaseMonitoringService.send_count_metric") as send,
        patch("codemie.service.codeminions.sessions.reconcile.logger") as log,
    ):
        await reconciler.run_pass()

    assert fake_port.actors == {}
    assert _metric_calls(send) == []
    infos = [c.args[0] for c in log.info.call_args_list]
    assert any("my-space" in m and "one CodeMie database" in m for m in infos)


async def _loop_infos(switch: bool) -> list[str]:
    import asyncio
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, MagicMock

    from codemie.service.codeminions import wiring

    @asynccontextmanager
    async def lock(_lock_id):
        yield False

    with (
        patch.object(config, "CODEMINIONS_ORPHAN_DELETE", switch),
        patch.object(config, "CODEMINIONS_RECONCILE_INTERVAL_S", 0),
        patch.object(wiring, "async_leader_lock", lock),
        patch.object(wiring, "reconciler", lambda _runtime: MagicMock(run_pass=AsyncMock())),
        patch.object(wiring, "logger") as log,
    ):
        task = asyncio.create_task(wiring.reconcile_forever(MagicMock(scope="my-space")))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    return [c.args[0] for c in log.info.call_args_list]


async def test_reconcile_forever_logs_the_precondition_once_when_delete_is_on():
    infos = await _loop_infos(True)
    assert len([m for m in infos if "my-space" in m and "one CodeMie database" in m]) == 1


async def test_reconcile_forever_logs_no_precondition_when_delete_is_off():
    assert not [m for m in await _loop_infos(False) if "one CodeMie database" in m]


async def test_orphans_over_the_brake_delete_none_and_warn(reconciler, fake_port):
    for i in range(6):
        _orphan_actor(fake_port, f"cm-a{i}", 601)
    for i in range(5):
        _orphan_tag(fake_port, f"cm-t{i}", 601)

    with (
        patch.object(config, "CODEMINIONS_ORPHAN_BRAKE", 10),
        patch("codemie.service.codeminions.sessions.reconcile.logger") as log,
    ):
        await reconciler.run_pass()

    assert fake_port.count("delete") == 0
    assert fake_port.count("delete_snapshot") == 0
    warnings = [c.args[0] for c in log.warning.call_args_list]
    assert any("11" in w and "10" in w and "CODEMINIONS_ORPHAN_BRAKE" in w for w in warnings)


@pytest.mark.usefixtures("orphan_delete_on")
async def test_orphans_at_the_brake_are_deleted(reconciler, fake_port):
    for i in range(10):
        _orphan_actor(fake_port, f"cm-a{i}", 601)

    with patch.object(config, "CODEMINIONS_ORPHAN_BRAKE", 10):
        await reconciler.run_pass()

    assert fake_port.actors == {}


@pytest.mark.usefixtures("orphan_delete_on")
async def test_ended_binding_actor_and_failed_row_tag_are_orphans(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    live_tag = repo.newest_restorable(session_id).tag_name
    stale = repo.open_binding(session_id)
    repo.end_binding_by_id(stale.id)
    repo.insert_binding(session_id, "cm-new")
    await fake_port.create("cm-new", template="tpl-a")
    fake_port.actors[actor] = replace(fake_port.actors[actor], create_time=_ago(601))
    failed_tag = "cm-failed-tag"
    _orphan_tag(fake_port, failed_tag, 601)
    _orphan_tag(fake_port, live_tag, 601)  # a ready row's tag: known to the database, so kept
    with Session(engine) as db:
        db.add(
            CodeMinionsSessionSnapshot(
                session_id=session_id,
                tag_name=failed_tag,
                reason=SnapshotReason.PHASE_SWITCH,
                state=SnapshotRowState.FAILED,
            )
        )
        db.commit()
    _clear(fake_port, fake_host)

    await reconciler.run_pass()

    assert actor not in fake_port.actors
    assert failed_tag not in fake_port.snapshots
    assert "cm-new" in fake_port.actors
    assert live_tag in fake_port.snapshots


# --- AC6: a failed session's live actor -----------------------------------------------------------------------------


async def _failed_session(service, repo, snapshots, engine, fake_port, fake_host, age_s: int) -> tuple[str, str]:
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    session = repo.get(session_id)
    assert repo.transition(session_id, session.version, [SessionState.WORK], SessionState.FAILED)
    _age(engine, session_id, age_s)
    _clear(fake_port, fake_host)
    return session_id, actor


async def test_failed_session_actor_deleted_and_binding_ended_past_retention(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host
):
    session_id, actor = await _failed_session(
        service, repo, snapshots, engine, fake_port, fake_host, config.CODEMINIONS_RETENTION_S + 60
    )
    uid = fake_port.actors[actor].uid
    seen: list[tuple[str, str | None]] = []
    original = fake_port.delete

    async def delete(name, uid=None):
        seen.append((name, uid))
        await original(name, uid=uid)

    with patch.object(fake_port, "delete", delete):
        await reconciler.run_pass()

    assert seen == [(actor, uid)]
    assert actor not in fake_port.actors
    assert repo.open_binding(session_id) is None


async def test_failed_session_actor_kept_within_retention(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host
):
    session_id, actor = await _failed_session(service, repo, snapshots, engine, fake_port, fake_host, 60)

    await reconciler.run_pass()

    assert actor in fake_port.actors
    assert fake_port.count("delete") == 0
    assert repo.open_binding(session_id) is not None


async def test_failed_session_actor_not_found_ends_the_binding(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host
):
    session_id, actor = await _failed_session(
        service, repo, snapshots, engine, fake_port, fake_host, config.CODEMINIONS_RETENTION_S + 60
    )
    del fake_port.actors[actor]

    await reconciler.run_pass()

    assert repo.open_binding(session_id) is None


async def test_failed_session_delete_error_leaves_the_binding(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host
):
    session_id, actor = await _failed_session(
        service, repo, snapshots, engine, fake_port, fake_host, config.CODEMINIONS_RETENTION_S + 60
    )
    fake_port.fail("delete", OutcomeUnknown(actor))

    await reconciler.run_pass()

    assert actor in fake_port.actors
    assert repo.open_binding(session_id) is not None


# --- stand fix 1: a stopped session whose actor delete was never confirmed -----------------------------------------


async def _stopped_with_open_binding(service, repo, snapshots, engine, fake_port, fake_host) -> tuple[str, str]:
    """A session that ended ``stopped`` past its stop deadline without a confirmed delete: its binding stays open."""
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    session = repo.get(session_id)
    assert repo.transition(session_id, session.version, [SessionState.WORK], SessionState.STOPPING)
    session = repo.get(session_id)
    assert repo.transition(session_id, session.version, [SessionState.STOPPING], SessionState.STOPPED)
    _clear(fake_port, fake_host)
    return session_id, actor


async def test_stopped_session_actor_deleted_and_binding_ended(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host
):
    session_id, actor = await _stopped_with_open_binding(service, repo, snapshots, engine, fake_port, fake_host)
    uid = fake_port.actors[actor].uid
    seen: list[tuple[str, str | None]] = []
    original = fake_port.delete

    async def delete(name, uid=None):
        seen.append((name, uid))
        await original(name, uid=uid)

    with patch.object(fake_port, "delete", delete):
        await reconciler.run_pass()

    assert seen == [(actor, uid)]
    assert actor not in fake_port.actors
    assert repo.open_binding(session_id) is None
    assert repo.get(session_id).state == SessionState.STOPPED


async def test_stopped_session_delete_error_leaves_the_binding_for_the_next_pass(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host
):
    session_id, actor = await _stopped_with_open_binding(service, repo, snapshots, engine, fake_port, fake_host)
    fake_port.fail("delete", OutcomeUnknown(actor))

    await reconciler.run_pass()

    assert actor in fake_port.actors
    assert repo.open_binding(session_id) is not None

    await reconciler.run_pass()

    assert actor not in fake_port.actors
    assert repo.open_binding(session_id) is None


# --- AC7, AC9: snapshot rows ----------------------------------------------------------------------------------------


def _session_in(repo, engine, state: str, continue_until: bool = False, stop_reason: str | None = None) -> str:
    """A session put straight into ``state`` (no binding), optionally with ``continue_until`` and ``stop_reason``."""
    session = repo.insert_session(user_id="u-1", task="t", configuration={})
    values: dict = {"state": state, "phase": SessionPhase.WORK, "stop_reason": stop_reason}
    if continue_until:
        values["continue_until"] = utcnow() + timedelta(hours=1)
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session.id).values(**values))
        db.commit()
    return session.id


def _tag_row(
    engine,
    fake_port,
    session_id: str,
    tag: str,
    *,
    state: str = SnapshotRowState.READY,
    reason: str = SnapshotReason.STOP,
    taken_s_ago: int = 600,
    expired: bool = True,
    on_port: bool = True,
) -> CodeMinionsSessionSnapshot:
    """A row holding ``tag`` (also present on the port when ``on_port``), its ``retain_until`` past when ``expired``."""
    if on_port:
        _orphan_tag(fake_port, tag, 3600)
    retain = timedelta(seconds=-60 if expired else 3600)
    with Session(engine) as db:
        row = CodeMinionsSessionSnapshot(
            session_id=session_id,
            tag_name=tag,
            reason=reason,
            state=state,
            uid=f"uid-{tag}" if on_port else None,
            taken_at=_ago(taken_s_ago),
            retain_until=utcnow() + retain,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row


async def test_retention_deletes_expired_stop_row_of_stopped_session(reconciler, repo, engine, fake_port):
    session_id = _session_in(repo, engine, SessionState.STOPPED)
    row = _tag_row(engine, fake_port, session_id, "cm-stop-1")
    _stamp_as_source(engine, session_id, row)  # the window passed with the source's stamp
    fake_port.calls.clear()

    await reconciler.run_pass()

    assert repo.get_snapshot(row.id).state == SnapshotRowState.DELETED
    assert fake_port.count("delete_snapshot") == 1
    assert "cm-stop-1" not in fake_port.snapshots


async def test_retention_port_error_ends_the_row_delete_failed(reconciler, repo, engine, fake_port):
    session_id = _session_in(repo, engine, SessionState.STOPPED)
    row = _tag_row(engine, fake_port, session_id, "cm-stop-1")
    _stamp_as_source(engine, session_id, row)  # the window passed with the source's stamp
    fake_port.fail("delete_snapshot", ProviderError("boom"), always=True)

    await reconciler.run_pass()

    assert repo.get_snapshot(row.id).state == SnapshotRowState.DELETE_FAILED
    assert "cm-stop-1" in fake_port.snapshots


async def test_retention_deletes_expired_stop_row_of_failed_session_with_stop_reason(
    reconciler, repo, engine, fake_port
):
    session_id = _session_in(repo, engine, SessionState.FAILED, stop_reason="user")
    row = _tag_row(engine, fake_port, session_id, "cm-stop-1")

    await reconciler.run_pass()

    assert repo.get_snapshot(row.id).state == SnapshotRowState.DELETED


@pytest.mark.parametrize("state", [SessionState.WORK, SessionState.SUSPENDED, SessionState.RESUMING])
async def test_retention_keeps_stop_row_of_a_session_that_may_restore(reconciler, repo, engine, fake_port, state):
    session_id = _session_in(repo, engine, state, continue_until=True)
    row = _tag_row(engine, fake_port, session_id, "cm-stop-1")
    before = repo.get(session_id)

    await reconciler.run_pass()

    assert repo.get_snapshot(row.id).state == SnapshotRowState.READY
    assert "cm-stop-1" in fake_port.snapshots
    assert fake_port.count("delete_snapshot") == 0
    after = repo.get(session_id)
    assert (after.version, after.continue_until) == (before.version, before.continue_until)


async def test_retention_continue_that_wins_the_fence_keeps_its_tag(reconciler, repo, engine, fake_port, monkeypatch):
    session_id = _session_in(repo, engine, SessionState.STOPPED, continue_until=True)
    row = _tag_row(engine, fake_port, session_id, "cm-stop-1")
    real_clear = repo.clear_continue_until

    def continue_first(sid: str, version: int) -> bool:
        real_clear(sid, version)  # a continue moves the version before the loop's guarded write
        return real_clear(sid, version)

    monkeypatch.setattr(repo, "clear_continue_until", continue_first)

    await reconciler.run_pass()

    assert repo.get_snapshot(row.id).state == SnapshotRowState.READY
    assert "cm-stop-1" in fake_port.snapshots
    assert fake_port.count("delete_snapshot") == 0


async def test_retention_newest_stop_row_clears_continue_until(reconciler, repo, engine, fake_port):
    session_id = _session_in(repo, engine, SessionState.STOPPED)
    _stamp_as_source(engine, session_id, _tag_row(engine, fake_port, session_id, "cm-stop-1"))
    before = repo.get(session_id)

    await reconciler.run_pass()

    after = repo.get(session_id)
    assert after.continue_until is None
    assert after.version == before.version + 1


async def test_retention_inside_the_window_keeps_an_earlier_stop_s_stale_stamp(reconciler, repo, engine, fake_port):
    """CR-001: retention reads the continue source. A row an earlier stop stamped, past that stamp, is kept while
    the latest stop's window is open; the session and its window are left alone."""
    session_id = _session_in(repo, engine, SessionState.STOPPED)
    old = _tag_row(engine, fake_port, session_id, "cm-stop-old", taken_s_ago=900)
    new = _tag_row(engine, fake_port, session_id, "cm-stop-new", taken_s_ago=300, expired=False)
    _stamp_as_source(engine, session_id, new)
    before = repo.get(session_id)

    await reconciler.run_pass()

    assert repo.get_snapshot(old.id).state == SnapshotRowState.READY
    assert repo.get_snapshot(new.id).state == SnapshotRowState.READY
    after = repo.get(session_id)
    assert (after.version, after.continue_until) == (before.version, before.continue_until)


async def test_retention_past_the_window_deletes_every_tag_and_the_source_last(reconciler, repo, engine, fake_port):
    """CR-001/CR-002: once the window passes, every tag of the session goes, an earlier stamp and a stop row that
    turned ``ready`` after the stop unstamped included; the source's fenced delete clears the window."""
    session_id = _session_in(repo, engine, SessionState.STOPPED)
    source = _tag_row(engine, fake_port, session_id, "cm-stop-source", taken_s_ago=900)
    _stamp_as_source(engine, session_id, source)
    late = _tag_row(engine, fake_port, session_id, "cm-stop-late", taken_s_ago=300)
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSessionSnapshot).where(CodeMinionsSessionSnapshot.id == late.id).values(retain_until=None)
        )
        db.commit()
    before = repo.get(session_id)

    await reconciler.run_pass()

    assert repo.get_snapshot(source.id).state == SnapshotRowState.DELETED
    assert repo.get_snapshot(late.id).state == SnapshotRowState.DELETED
    after = repo.get(session_id)
    assert (after.version, after.continue_until) == (before.version + 1, None)


def _stamp_as_source(engine, session_id: str, row: CodeMinionsSessionSnapshot) -> None:
    """Make ``row`` the continue source as ``_stamp_stop`` does: the session's ``continue_until`` is its stamp."""
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == session_id)
            .values(continue_until=row.retain_until)
        )
        db.commit()


async def test_retention_keeps_a_non_stop_continue_source_within_its_window(reconciler, repo, engine, fake_port):
    """4g AC7: a fallback source (a suspend row) inside ``continue_until`` is neither expired nor deleted."""
    session_id = _session_in(repo, engine, SessionState.STOPPED)
    row = _tag_row(engine, fake_port, session_id, "cm-suspend-1", reason=SnapshotReason.SUSPEND, expired=False)
    _stamp_as_source(engine, session_id, row)
    before = repo.get(session_id)

    await reconciler.run_pass()

    assert repo.get_snapshot(row.id).state == SnapshotRowState.READY
    assert "cm-suspend-1" in fake_port.snapshots
    after = repo.get(session_id)
    assert (after.version, after.continue_until) == (before.version, before.continue_until)


async def test_retention_deletes_a_non_stop_continue_source_past_its_window(reconciler, repo, engine, fake_port):
    """4g AC7: once the window passes the fallback source expires: its tag is deleted through the continue fence."""
    session_id = _session_in(repo, engine, SessionState.STOPPED)
    row = _tag_row(engine, fake_port, session_id, "cm-suspend-1", reason=SnapshotReason.SUSPEND)
    _stamp_as_source(engine, session_id, row)
    before = repo.get(session_id)

    await reconciler.run_pass()

    assert repo.get_snapshot(row.id).state == SnapshotRowState.DELETED
    assert "cm-suspend-1" not in fake_port.snapshots
    after = repo.get(session_id)
    assert (after.version, after.continue_until) == (before.version + 1, None)


async def test_pending_rows_are_reread(reconciler, repo, engine, fake_port):
    session_id = _session_in(repo, engine, SessionState.WORK)
    ready = _tag_row(
        engine, fake_port, session_id, "cm-p-ready", state=SnapshotRowState.PENDING, reason=SnapshotReason.PHASE_SWITCH
    )
    gone = _tag_row(
        engine,
        fake_port,
        session_id,
        "cm-p-gone",
        state=SnapshotRowState.PENDING,
        reason=SnapshotReason.PHASE_SWITCH,
        on_port=False,
    )

    await reconciler.run_pass()

    assert repo.get_snapshot(ready.id).state == SnapshotRowState.READY
    assert repo.get_snapshot(gone.id).state == SnapshotRowState.FAILED


async def test_delete_failed_row_is_retried_whatever_the_session_state(reconciler, repo, engine, fake_port):
    session_id = _session_in(repo, engine, SessionState.WORK)
    row = _tag_row(
        engine,
        fake_port,
        session_id,
        "cm-df",
        state=SnapshotRowState.DELETE_FAILED,
        reason=SnapshotReason.PHASE_SWITCH,
        expired=False,
    )

    await reconciler.run_pass()

    assert repo.get_snapshot(row.id).state == SnapshotRowState.DELETED
    assert "cm-df" not in fake_port.snapshots


async def test_uncertain_row_with_no_tag_ends_failed(reconciler, repo, engine, fake_port):
    session_id = _session_in(repo, engine, SessionState.WORK)
    row = _tag_row(
        engine,
        fake_port,
        session_id,
        "cm-u",
        state=SnapshotRowState.UNCERTAIN,
        reason=SnapshotReason.PHASE_SWITCH,
        on_port=False,
    )

    await reconciler.run_pass()

    assert repo.get_snapshot(row.id).state == SnapshotRowState.FAILED
    assert fake_port.count("delete_snapshot") == 0


async def test_uncertain_row_whose_tag_exists_is_deleted(reconciler, repo, engine, fake_port):
    session_id = _session_in(repo, engine, SessionState.WORK)
    row = _tag_row(
        engine, fake_port, session_id, "cm-u", state=SnapshotRowState.UNCERTAIN, reason=SnapshotReason.PHASE_SWITCH
    )

    await reconciler.run_pass()

    assert repo.get_snapshot(row.id).state == SnapshotRowState.DELETED
    assert "cm-u" not in fake_port.snapshots


async def test_uncertain_row_read_error_leaves_the_row_and_the_others_go_on(reconciler, repo, engine, fake_port):
    session_id = _session_in(repo, engine, SessionState.WORK)
    first = _tag_row(
        engine,
        fake_port,
        session_id,
        "cm-u1",
        state=SnapshotRowState.UNCERTAIN,
        reason=SnapshotReason.PHASE_SWITCH,
        taken_s_ago=900,
    )
    second = _tag_row(
        engine, fake_port, session_id, "cm-u2", state=SnapshotRowState.UNCERTAIN, reason=SnapshotReason.PHASE_SWITCH
    )
    fake_port.fail("get_snapshot", ProviderError("boom"))

    await reconciler.run_pass()

    assert repo.get_snapshot(first.id).state == SnapshotRowState.UNCERTAIN
    assert "cm-u1" in fake_port.snapshots
    assert repo.get_snapshot(second.id).state == SnapshotRowState.DELETED


async def test_uncertain_read_provider_unavailable_ends_the_pass(reconciler, repo, engine, fake_port):
    session_id = _session_in(repo, engine, SessionState.WORK)
    first = _tag_row(
        engine,
        fake_port,
        session_id,
        "cm-u1",
        state=SnapshotRowState.UNCERTAIN,
        reason=SnapshotReason.PHASE_SWITCH,
        taken_s_ago=900,
    )
    second = _tag_row(
        engine, fake_port, session_id, "cm-u2", state=SnapshotRowState.UNCERTAIN, reason=SnapshotReason.PHASE_SWITCH
    )
    fake_port.fail("get_snapshot", ProviderUnavailable("down"))

    await reconciler.run_pass()

    assert repo.get_snapshot(first.id).state == SnapshotRowState.UNCERTAIN
    assert repo.get_snapshot(second.id).state == SnapshotRowState.UNCERTAIN
    assert fake_port.count("get_snapshot") == 1


# --- stray wake (A8, AC7) ---------------------------------------------------------------------------------------------


def _set_state(engine, session_id: str, state: str) -> None:
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(state=state))
        db.commit()


def _spy_durable(fake_port) -> list[tuple[str, bool]]:
    calls: list[tuple[str, bool]] = []
    original = fake_port.suspend

    async def suspend(name: str, durable: bool = False):
        calls.append((name, durable))
        return await original(name, durable=durable)

    fake_port.suspend = suspend
    return calls


async def test_stray_wake_suspends_again_a_suspended_session_whose_actor_runs(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _set_state(engine, session_id, SessionState.SUSPENDED)
    before = repo.get(session_id)
    durable = _spy_durable(fake_port)

    await reconciler.run_pass()

    assert durable == [(actor, True)]
    after = repo.get(session_id)
    assert (after.state, after.version, after.state_since) == (before.state, before.version, before.state_since)


async def test_stray_wake_leaves_a_suspended_actor_alone(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _set_state(engine, session_id, SessionState.SUSPENDED)
    fake_port.set_actor_status(actor, SUSPENDED)

    await reconciler.run_pass()

    assert fake_port.count("suspend") == 0


async def test_stray_wake_leaves_a_running_work_session_alone(
    service, repo, snapshots, reconciler, fake_port, fake_host
):
    await _in_work(service, repo, snapshots, fake_port, fake_host)

    await reconciler.run_pass()

    assert fake_port.count("suspend") == 0


async def test_stray_wake_skips_a_session_that_changed_since_the_read(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host, monkeypatch
):
    session_id, _actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _set_state(engine, session_id, SessionState.SUSPENDED)
    original = snapshots.reads_suspended

    async def read_then_resume(sid: str, name: str):
        result = await original(sid, name)
        current = repo.get(sid)
        assert repo.transition(sid, current.version, [SessionState.SUSPENDED], SessionState.RESUMING)
        return result

    monkeypatch.setattr(snapshots, "reads_suspended", read_then_resume)

    await reconciler.run_pass()

    assert fake_port.count("suspend") == 0
    assert repo.get(session_id).state == SessionState.RESUMING


# --- no blocking call on the event loop -------------------------------------------------------------------------------


async def test_a_full_pass_runs_no_blocking_call_on_the_event_loop(
    service, repo, snapshots, reconciler, engine, fake_port, fake_host
):
    """Every step is exercised (settle, lost, failed, the four row steps, stray wake); the setup runs outside the watch."""
    lost_id, lost_actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    del fake_port.actors[lost_actor]
    failed_id, _ = await _failed_session(
        service, repo, snapshots, engine, fake_port, fake_host, config.CODEMINIONS_RETENTION_S + 60
    )
    stray_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _set_state(engine, stray_id, SessionState.SUSPENDED)
    stopped = _session_in(repo, engine, SessionState.STOPPED)
    stop_row = _tag_row(engine, fake_port, stopped, "cm-w-stop")
    _stamp_as_source(engine, stopped, stop_row)
    work = _session_in(repo, engine, SessionState.WORK)
    pending = _tag_row(
        engine, fake_port, work, "cm-w-p", state=SnapshotRowState.PENDING, reason=SnapshotReason.PHASE_SWITCH
    )
    retry = _tag_row(
        engine,
        fake_port,
        work,
        "cm-w-df",
        state=SnapshotRowState.DELETE_FAILED,
        reason=SnapshotReason.PHASE_SWITCH,
        expired=False,
    )
    uncertain = _tag_row(
        engine,
        fake_port,
        work,
        "cm-w-u",
        state=SnapshotRowState.UNCERTAIN,
        reason=SnapshotReason.PHASE_SWITCH,
        on_port=False,
    )

    with watch_loop() as guard:
        await reconciler.run_pass()

    assert guard.hits == [], "\n\n".join(f"{hit.what}\n{hit.stack}" for hit in guard.hits)
    assert repo.open_binding(lost_id) is not None
    assert repo.open_binding(failed_id) is None
    assert repo.get_snapshot(stop_row.id).state == SnapshotRowState.DELETED
    assert repo.get_snapshot(pending.id).state == SnapshotRowState.READY
    assert repo.get_snapshot(retry.id).state == SnapshotRowState.DELETED
    assert repo.get_snapshot(uncertain.id).state == SnapshotRowState.FAILED


class _RecordingRevokedStops:
    def __init__(self) -> None:
        self.stopped: list[str] = []

    async def stop_one(self, session_id: str) -> None:
        self.stopped.append(session_id)


def _revoke(engine, session_id: str) -> None:
    with Session(engine) as db:
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(revoked=True))
        db.commit()


async def test_reconcile_revoked_step_stops_live_revoked_sessions_before_lost_and_idle(
    service, repo, snapshots, engine, fake_runtime, fake_port, fake_host
):
    revoked_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    other_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    _revoke(engine, revoked_id)
    stops = _RecordingRevokedStops()
    reconciler = Reconciler(repo, fake_runtime, snapshots, revoked_stops=stops)

    assert [name for name, _ in reconciler._after_diff()][0] == "revoked"
    await reconciler.run_pass()

    assert stops.stopped == [revoked_id]
    assert other_id not in stops.stopped


async def test_quota_and_limit_steps_run_before_the_idle_step(reconciler):
    names = [name for name, _ in reconciler._after_diff()]

    assert names.index("quota") < names.index("limit") < names.index("idle")


async def test_the_stop_intents_step_runs_after_the_limit_step_it_honours(reconciler):
    names = [name for name, _ in reconciler._after_diff()]

    assert names[:2] == ["revoked", "lost"]
    assert names.index("quota") < names.index("limit") < names.index("stop_intents") < names.index("idle")


async def test_the_failed_and_stopped_steps_run_before_the_slow_stop_intents_step(reconciler):
    names = [name for name, _ in reconciler._after_diff()]

    assert names.index("limit") < names.index("failed") < names.index("stopped") < names.index("stop_intents")


async def test_a_revoked_session_with_a_missing_actor_is_not_nominated_as_lost(
    service, repo, snapshots, engine, reconciler, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    old_binding = repo.open_binding(session_id).id
    _revoke(engine, session_id)
    del fake_port.actors[actor]

    await reconciler.run_pass()

    assert repo.open_binding(session_id).id == old_binding  # the lost path did not replace the actor
    assert fake_port.count("create") == 0


# --- the limit-pending warning compares naive and aware times ------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("aware_stamp", [True, False])
async def test_count_pending_limits_accepts_mixed_naive_and_aware_times(reconciler, aware_stamp):
    from types import SimpleNamespace
    from unittest.mock import patch

    from codemie.service.codeminions.sessions.user_kinds import LIMIT_REASON

    naive_old = datetime(2020, 1, 1)
    stamp = naive_old.replace(tzinfo=UTC) if aware_stamp else naive_old
    now = naive_old.replace(year=2026) if aware_stamp else naive_old.replace(year=2026, tzinfo=UTC)
    session = SimpleNamespace(
        id="s1", state=SessionState.WORK, stop_requested_reason=LIMIT_REASON, stop_requested_at=stamp
    )
    with (
        patch.object(reconciler._repo, "get", return_value=session),
        patch("codemie.service.codeminions.sessions.reconcile.utcnow", return_value=now),
        patch("codemie.service.codeminions.sessions.reconcile.logger") as log,
    ):
        await reconciler._count_pending_limits(["s1"])

    assert [c for c in log.warning.call_args_list if "s1" in str(c)]


# --- the answers step: kept answers a lost race left unapplied ------------------------------------------------------


def _keep_answer(engine, session_id: str, answer: str | None = "a") -> None:
    with Session(engine) as db:
        db.add(CodeMinionsPendingAnswer(session_id=session_id, question_id="q-1", question_text="", answer=answer))
        db.commit()


def _work_row(engine, session_id: str, state: str = "work") -> None:
    phase = SessionPhase.WORK if state == "work" else None
    with Session(engine) as db:
        db.add(CodeMinionsSession(id=session_id, user_id="u", task="t", state=state, phase=phase, size="standard"))
        db.commit()


class _Applier:
    """Stands for ``apply_pending_answers``: marks the session's rows applied; ``failing`` ids raise."""

    def __init__(self, engine, failing: frozenset[str] = frozenset()) -> None:
        self.engine = engine
        self.failing = failing
        self.calls: list[str] = []

    async def __call__(self, session_id: str) -> None:
        self.calls.append(session_id)
        if session_id in self.failing:
            raise RuntimeError("boom")
        with Session(self.engine) as db:
            for row in db.exec(
                CodeMinionsPendingAnswer.__table__.select().where(CodeMinionsPendingAnswer.session_id == session_id)
            ).all():
                db.exec(
                    update(CodeMinionsPendingAnswer)
                    .where(CodeMinionsPendingAnswer.id == row.id)
                    .values(applied_at=utcnow())
                )
            db.commit()


def _with_answers(repo, fake_runtime, snapshots, apply) -> Reconciler:
    return Reconciler(repo, fake_runtime, snapshots, pending_answers=PendingAnswerSweep(apply))


async def test_the_answers_step_runs_after_the_stop_intents_step(reconciler):
    names = [name for name, _ in reconciler._after_diff()]

    assert names.index("stop_intents") < names.index("answers") < names.index("idle")


async def test_a_stranded_answer_in_a_work_session_is_applied_once_across_passes(engine, repo, fake_runtime, snapshots):
    _work_row(engine, "w-1")
    _keep_answer(engine, "w-1")
    apply = _Applier(engine)
    reconciler = _with_answers(repo, fake_runtime, snapshots, apply)

    await reconciler.run_pass()
    await reconciler.run_pass()

    assert apply.calls == ["w-1"]


async def test_null_answers_and_sessions_not_in_work_are_never_applied(engine, repo, fake_runtime, snapshots):
    _work_row(engine, "w-null")
    _keep_answer(engine, "w-null", answer=None)
    _work_row(engine, "stopped-1", state="stopped")
    _keep_answer(engine, "stopped-1")
    apply = _Applier(engine)

    await _with_answers(repo, fake_runtime, snapshots, apply).run_pass()

    assert apply.calls == []


async def test_failing_rows_beyond_a_batch_do_not_starve_a_good_one(engine, repo, fake_runtime, snapshots):
    bad = frozenset(f"w-{i:02d}" for i in range(21))
    for name in sorted(bad) + ["w-99"]:
        _work_row(engine, name)
        _keep_answer(engine, name)
    apply = _Applier(engine, failing=bad)
    reconciler = _with_answers(repo, fake_runtime, snapshots, apply)

    for _ in range(3):
        await reconciler.run_pass()

    assert "w-99" in apply.calls
