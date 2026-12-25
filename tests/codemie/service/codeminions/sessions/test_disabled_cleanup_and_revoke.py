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

"""Tests for dynamic owner startup/claiming, disabled-mode cleanup, revoked marker preemption,
stopped+open-binding inline deletion, and bulk TTL pruning."""

from __future__ import annotations

from datetime import timedelta
import importlib.util
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel

from codemie.repository.codeminions_bulk_repository import CodeMinionsBulkRepository
from codemie.repository.codeminions_lease_repository import CodeMinionsLeaseRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBackgroundTask,
    CodeMinionsBinding,
    CodeMinionsBulkOperation,
    CodeMinionsBulkOperationItem,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsOwnerLease,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    utcnow,
)
from codemie.rest_api.models.codeminions_quota import CodeMinionsPendingAnswer
from codemie.rest_api.security.user import User
from codemie.service.codeminions.channel.owner import OwnerParams, OwnerSupervisor
from codemie.service.codeminions.sessions.wake_policy import cleanup_only_scope
from codemie.service.codeminions.sessions.reconcile import Reconciler
from codemie.service.codeminions.sessions.refusals import refusal
from codemie.service.codeminions.sessions.service import (
    STOP_REASON_REVOKED,
    CodeMinionsSessionService,
    StartRequest,
)
from codemie.service.codeminions.wiring import RevokedStops
from tests.codemie.service.codeminions.sessions.conftest import (
    SUSPENDED,
    DrainingSnapshotEngine,
    outbox_rows,
)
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
    CodeMinionsBulkOperation.__table__,
    CodeMinionsBulkOperationItem.__table__,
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
def bulk_repo(engine):
    return CodeMinionsBulkRepository(engine=engine)


@pytest.fixture
def lease_repo(engine):
    return CodeMinionsLeaseRepository(engine=engine)


@pytest.fixture
def snapshots(repo, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host)


@pytest.fixture
def service(repo, fake_runtime, fake_host, snapshots):
    return CodeMinionsSessionService(repo, fake_runtime, fake_host, snapshots)


@pytest.fixture
def reconciler(repo, bulk_repo, fake_runtime, snapshots, service):
    return Reconciler(
        repo,
        fake_runtime,
        snapshots,
        revoked_stops=RevokedStops(service.stop),
        bulk_repo=bulk_repo,
    )


def _clear(fake_port, fake_host) -> None:
    fake_port.calls.clear()
    fake_host.calls.clear()


def _age(engine, session_id: str, seconds: int) -> None:
    past = utcnow() - timedelta(seconds=seconds)
    with Session(engine) as db:
        session = db.get(CodeMinionsSession, session_id)
        values = {"state_since": past}
        if session.step_since is not None:
            values["step_since"] = past
        db.exec(update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(**values))
        db.commit()


async def _in_work(
    service, repo, snapshots, fake_port, fake_host, ready: bool = True, user: User = USER
) -> tuple[str, str]:
    view = await service.start(user, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    session = repo.get(view.id)
    assert session.state == SessionState.WORK
    assert session.snapshot_in_progress is None
    row = repo.latest_snapshot(view.id, reason=SnapshotReason.PHASE_SWITCH)
    repo.set_row_state(row.id, SnapshotRowState.READY if ready else SnapshotRowState.FAILED)
    _clear(fake_port, fake_host)
    return view.id, view.actor_name


def _set_binding_token(engine, session_id: str) -> None:
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsBinding)
            .where(CodeMinionsBinding.session_id == session_id, CodeMinionsBinding.ended_at.is_(None))
            .values(token_enc="tok-enc")
        )
        db.commit()


# --- 1. Disabled-boot pairs & OwnerSupervisor init ------------------------------------------------------------------


async def test_start_codeminions_initializes_pairs_and_owner_when_disabled(flag_on):
    stubs = {}
    if importlib.util.find_spec("jsonpath_ng") is None:
        stub = MagicMock()
        stubs = {
            "jsonpath_ng": stub,
            "jsonpath_ng.ext": stub,
            "jsonpath_ng.ext.filter": stub,
            "jsonpath_ng.jsonpath": stub,
            "jsonpath_ng.exceptions": stub,
        }

    with patch.dict(sys.modules, stubs):
        from codemie.rest_api import main as main_module

    flag_on.return_value = False
    app = SimpleNamespace(state=SimpleNamespace())
    fake_rt = MagicMock()
    fake_rt.configured = True
    fake_rt.availability_nowait.return_value = SimpleNamespace(available=True, reason=None)
    fake_rt.availability = AsyncMock(return_value=SimpleNamespace(available=True, reason=None))

    async def _noop_reconcile(_rt):
        return None

    with (
        patch("codemie.service.codeminions.runtime.CodeMinionsRuntime", return_value=fake_rt),
        patch("codemie.service.codeminions.wiring.reconcile_forever", side_effect=_noop_reconcile),
        patch.object(main_module, "_start_codeminions_pairs", new_callable=AsyncMock) as start_pairs,
        patch.object(main_module, "_start_codeminions_owner", new_callable=AsyncMock) as start_owner,
    ):
        await main_module._start_codeminions(app)
        if app.state.codeminions_reconcile is not None:
            await app.state.codeminions_reconcile

    start_pairs.assert_awaited_once_with(fake_rt)
    start_owner.assert_awaited_once_with(app, fake_rt)


# --- 2. Owner dynamic claim gating & runtime re-enable --------------------------------------------------------------


async def test_owner_claims_only_stopping_or_revoked_when_disabled_and_resumes_on_reenable(
    engine, service, repo, snapshots, lease_repo, fake_port, fake_host, flag_on
):
    work_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    stopping_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    revoked_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(stopping_id)
    await service.revoke(revoked_id)
    for sid in (work_id, stopping_id, revoked_id):
        _set_binding_token(engine, sid)

    deps = SimpleNamespace(
        client=SimpleNamespace(timing=SimpleNamespace(pool_size=200)),
        sessions=repo,
    )
    supervisor = OwnerSupervisor(
        deps,
        lease_repo=lease_repo,
        renew_lease_repo=lease_repo,
        params=OwnerParams(ttl_s=30.0, renew_s=10.0, period_s=5.0, max_sessions=10, router_pool_size=200),
    )
    supervisor._owner_id = "test-owner-1"
    supervisor._limit = 10
    started: list[str] = []
    supervisor._start_poller = lambda sid: started.append(sid)

    flag_on.return_value = False
    with patch("codemie.clients.codeminions_contract.contract.current", return_value=1):
        won_disabled = await supervisor._claim(10)
    assert {lease.session_id for lease in won_disabled} == {stopping_id, revoked_id}
    assert work_id not in started

    flag_on.return_value = True
    with patch("codemie.clients.codeminions_contract.contract.current", return_value=1):
        won_reenabled = await supervisor._claim(10)
    assert {lease.session_id for lease in won_reenabled} == {work_id}
    assert work_id in started


# --- 3. allow_wake_or_replace=False ---------------------------------------------------------------------------------


async def test_stop_from_work_allow_wake_or_replace_false_does_not_replace_lost_actor(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    del fake_port.actors[actor]
    _clear(fake_port, fake_host)

    with cleanup_only_scope():
        view = await service.stop(session_id)

    assert view.state == SessionState.STOPPED
    assert repo.open_binding(session_id) is None
    assert fake_port.count("create") == 0
    assert fake_port.count("resume") == 0


async def test_finish_pre_stop_allow_wake_or_replace_false_deletes_without_resume_or_session_stop(
    engine, service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    assert repo.get(session_id).state == SessionState.STOPPING
    _age(engine, session_id, 600)
    _clear(fake_port, fake_host)

    with cleanup_only_scope():
        await snapshots.settle(session_id)
        await snapshots.drain()

    assert repo.get(session_id).state == SessionState.STOPPED
    assert repo.open_binding(session_id) is None
    assert fake_port.count("resume") == 0
    assert fake_port.count("delete") == 1
    assert not any(row.kind == "session.stop" for row in outbox_rows(engine, session_id))


# --- 4. Revoked preemption of live stopping/suspending markers ------------------------------------------------------


async def test_revoked_hard_stop_preempts_live_stopping_marker_without_snapshot(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    assert repo.get(session_id).state == SessionState.STOPPING
    assert repo.get(session_id).snapshot_in_progress is not None
    await service.revoke(session_id)
    _clear(fake_port, fake_host)

    view = await service.stop(session_id, stop_reason=STOP_REASON_REVOKED)

    assert view.state == SessionState.STOPPED
    assert repo.get(session_id).snapshot_in_progress is None
    assert repo.get(session_id).step_kind is None
    assert repo.open_binding(session_id) is None
    assert actor not in fake_port.actors
    assert fake_port.count("suspend") == 0
    assert fake_port.count("snapshot") == 0
    assert fake_port.count("resume") == 0


async def test_revoked_hard_stop_preempts_live_suspending_marker_without_snapshot(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    assert repo.get(session_id).state == SessionState.SUSPENDING
    assert repo.get(session_id).snapshot_in_progress is not None
    await service.revoke(session_id)
    _clear(fake_port, fake_host)

    view = await service.stop(session_id, stop_reason=STOP_REASON_REVOKED)

    assert view.state == SessionState.STOPPED
    assert repo.get(session_id).snapshot_in_progress is None
    assert repo.get(session_id).step_kind is None
    assert repo.open_binding(session_id) is None
    assert actor not in fake_port.actors
    assert fake_port.count("suspend") == 0
    assert fake_port.count("snapshot") == 0
    assert fake_port.count("resume") == 0


# --- 5. Settler._forceable_step skips revoked rows ------------------------------------------------------------------


@pytest.mark.parametrize("action", ["stop", "suspend"])
async def test_settler_forceable_step_skips_revoked_rows_and_ends_stopped(
    action, engine, service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    if action == "stop":
        await service.stop(session_id)
    else:
        await service.suspend(session_id)
    await service.revoke(session_id)
    _age(engine, session_id, 600)
    _clear(fake_port, fake_host)

    session = repo.get(session_id)
    assert snapshots._settler._forceable_step(session) is None

    await snapshots.settle(session_id)

    assert repo.get(session_id).state == SessionState.STOPPED
    assert repo.open_binding(session_id) is None
    assert actor not in fake_port.actors
    assert fake_port.count("suspend") == 0
    assert fake_port.count("snapshot") == 0
    assert fake_port.count("resume") == 0


# --- 6. stopped + open-binding inline delete ------------------------------------------------------------------------


async def test_stopped_with_open_binding_deleted_inline_on_revoked_stop_and_live_revoked(
    engine, service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.revoke(session_id)
    # Force session into STOPPED while leaving its binding open (unconfirmed delete leftover)
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == session_id)
            .values(state=SessionState.STOPPED, stop_reason=STOP_REASON_REVOKED)
        )
        db.commit()
    _clear(fake_port, fake_host)

    session = repo.get(session_id)
    binding = repo.open_binding(session_id)
    assert binding is not None
    assert refusal(session, binding, "stop") is None
    assert session_id in [s.id for s in repo.live_revoked()]

    view = await service.stop(session_id, stop_reason=STOP_REASON_REVOKED)

    assert view.state == SessionState.STOPPED
    assert repo.open_binding(session_id) is None
    assert actor not in fake_port.actors
    assert session_id not in [s.id for s in repo.live_revoked()]


# --- 7. Disabled Reconciler filtered settle + unaffected sessions untouched -----------------------------------------


async def test_disabled_reconciler_filtered_settle_and_unaffected_untouched(
    engine, service, repo, snapshots, reconciler, fake_port, fake_host, flag_on
):
    users = [User(id=f"user-{i}", username=f"u{i}") for i in range(10)]

    # Eligible 1: unmarked expired STOPPING
    stopping_id, stopping_actor = await _in_work(service, repo, snapshots, fake_port, fake_host, user=users[0])
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == stopping_id)
            .values(state=SessionState.STOPPING, stop_reason="admin")
        )
        db.commit()
    _age(engine, stopping_id, 600)

    # Eligible 2: stop-requested expired RESUMING (actor suspended -> must NOT wake/resume)
    stop_req_resuming_id, stop_req_resuming_actor = await _in_work(
        service, repo, snapshots, fake_port, fake_host, user=users[1]
    )
    fake_port.set_actor_status(stop_req_resuming_actor, SUSPENDED)
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == stop_req_resuming_id)
            .values(state=SessionState.RESUMING, stop_requested_reason="user")
        )
        db.commit()
    _age(engine, stop_req_resuming_id, 600)

    # Eligible 3: revoked RESUMING
    revoked_resuming_id, revoked_resuming_actor = await _in_work(
        service, repo, snapshots, fake_port, fake_host, user=users[2]
    )
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == revoked_resuming_id)
            .values(state=SessionState.RESUMING, revoked=True)
        )
        db.commit()

    # Eligible 4: revoked expired STARTING
    revoked_starting_view = await service.start(users[3], StartRequest("task", {"k": "v"}, template="tpl-a"))
    revoked_starting_id = revoked_starting_view.id
    await service.revoke(revoked_starting_id)
    _age(engine, revoked_starting_id, 600)

    # Eligible 5: stop-requested expired SUSPENDING
    stop_req_suspending_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host, user=users[4])
    await service.suspend(stop_req_suspending_id)
    repo.request_stop(stop_req_suspending_id, "user")
    _age(engine, stop_req_suspending_id, 600)

    # Unaffected 1: WORK with missing actor
    work_id, work_actor = await _in_work(service, repo, snapshots, fake_port, fake_host, user=users[5])
    del fake_port.actors[work_actor]

    # Unaffected 2: expired non-revoked STARTING
    starting_view = await service.start(users[6], StartRequest("task", {"k": "v"}, template="tpl-a"))
    starting_id = starting_view.id
    _age(engine, starting_id, 600)

    # Unaffected 3: expired non-stop-requested, non-revoked SUSPENDING
    suspending_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host, user=users[7])
    await service.suspend(suspending_id)
    _age(engine, suspending_id, 600)

    # Unaffected 4: expired non-stop-requested, non-revoked RESUMING
    resuming_id, _ = await _in_work(service, repo, snapshots, fake_port, fake_host, user=users[8])
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession).where(CodeMinionsSession.id == resuming_id).values(state=SessionState.RESUMING)
        )
        db.commit()
    _age(engine, resuming_id, 600)

    _clear(fake_port, fake_host)
    flag_on.return_value = False

    await reconciler.run_pass()
    await snapshots.drain()

    # Eligible rows settled/cleaned without wake/replace/diff
    assert repo.get(stopping_id).state == SessionState.STOPPED
    assert stopping_actor not in fake_port.actors
    assert repo.get(stop_req_resuming_id).state == SessionState.FAILED
    assert stop_req_resuming_actor not in fake_port.actors
    assert repo.get(revoked_resuming_id).state == SessionState.FAILED
    assert revoked_resuming_actor not in fake_port.actors
    assert repo.get(revoked_starting_id).state in (SessionState.FAILED, SessionState.STOPPED)
    assert repo.get(stop_req_suspending_id).state == SessionState.SUSPENDED
    assert fake_port.count("diff") == 0
    assert fake_port.count("create") == 0
    assert fake_port.count("resume") == 0

    # Unaffected rows untouched
    assert repo.get(work_id).state == SessionState.WORK
    assert repo.get(starting_id).state == SessionState.STARTING
    assert repo.get(suspending_id).state == SessionState.SUSPENDING
    assert repo.get(resuming_id).state == SessionState.RESUMING


# --- 8. Provider outage skip & retry on recovery/restart + bulk TTL pruning -----------------------------------------


async def test_disabled_reconciler_skips_port_on_provider_outage_and_retries_on_recovery(
    engine, service, repo, bulk_repo, snapshots, reconciler, fake_runtime, fake_port, fake_host, flag_on
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession).where(CodeMinionsSession.id == session_id).values(state=SessionState.STOPPED)
        )
        db.commit()
    _clear(fake_port, fake_host)

    flag_on.return_value = False
    fake_runtime.available = False

    await reconciler.run_pass()

    assert fake_port.calls == []
    assert repo.open_binding(session_id) is not None
    assert actor in fake_port.actors

    # Simulate provider recovery and pod restart (fresh Reconciler instance)
    fake_runtime.available = True
    restarted = Reconciler(
        repo,
        fake_runtime,
        snapshots,
        revoked_stops=RevokedStops(service.stop),
        bulk_repo=bulk_repo,
    )
    await restarted.run_pass()

    assert repo.open_binding(session_id) is None
    assert actor not in fake_port.actors


async def test_bulk_ttl_pruning_runs_in_both_enabled_and_disabled_passes(bulk_repo, reconciler, flag_on):
    now = utcnow()
    expired_enabled = bulk_repo.create_operation(
        actor_user_id="admin-1",
        action="stop",
        scope="all",
        eligible_count=0,
        ineligible_count=0,
        items=[],
        expires_at=now - timedelta(minutes=10),
    )
    live_op = bulk_repo.create_operation(
        actor_user_id="admin-1",
        action="stop",
        scope="all",
        eligible_count=0,
        ineligible_count=0,
        items=[],
        expires_at=now + timedelta(hours=1),
    )

    flag_on.return_value = True
    await reconciler.run_pass()

    assert bulk_repo.get_operation(expired_enabled.id) is None
    assert bulk_repo.get_operation(live_op.id) is not None

    expired_disabled = bulk_repo.create_operation(
        actor_user_id="admin-1",
        action="revoke",
        scope="all",
        eligible_count=0,
        ineligible_count=0,
        items=[],
        expires_at=now - timedelta(minutes=10),
    )

    flag_on.return_value = False
    await reconciler.run_pass()

    assert bulk_repo.get_operation(expired_disabled.id) is None
    assert bulk_repo.get_operation(live_op.id) is not None


# --- 9. Additional review-fix regression tests (CR-022, CR-024..CR-028) ---------------------------------------------


async def test_disabled_stop_intents_drains_non_step_stop_requested_session(
    service, repo, snapshots, reconciler, fake_port, fake_host, flag_on
):
    snapshots.honour_stops_with(service.honour_stop_intent)
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    repo.request_stop(session_id, "admin")
    _clear(fake_port, fake_host)

    flag_on.return_value = False
    await reconciler.run_pass()
    await snapshots.drain()

    stored = repo.get(session_id)
    assert stored.state in (SessionState.STOPPING, SessionState.STOPPED)
    assert fake_port.count("resume") == 0
    assert fake_port.count("create") == 0


async def test_fail_snapshot_suspended_true_with_allow_wake_or_replace_false_fails_session(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, _actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    session = repo.get(session_id)
    step = snapshots.step_of(session)
    assert step is not None
    _clear(fake_port, fake_host)

    with cleanup_only_scope():
        await snapshots.fail_snapshot(
            session_id,
            step,
            SnapshotRowState.FAILED,
            suspended=True,
        )

    assert repo.get(session_id).state == SessionState.FAILED
    assert fake_port.count("resume") == 0


async def test_settle_revoked_marker_returns_cleanly_on_disallowed_transition_after_race(
    engine, service, repo, snapshots, fake_port, fake_host, monkeypatch
):
    session_id, _actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    await service.revoke(session_id)
    session = repo.get(session_id)
    step = snapshots.step_of(session)
    assert step is not None

    # Simulate end_step losing a race leaving session in SUSPENDING (which cannot transition directly to STOPPING)
    monkeypatch.setattr(snapshots, "end_step", lambda *_a, **_kw: False)

    # Must not raise ValueError from _require_allowed
    await snapshots._settler._settle_revoked_marker(session, step)


async def test_settle_resuming_with_in_flight_replace_gives_up_when_wake_disabled(
    engine, service, repo, snapshots, fake_port, fake_host
):
    session_id, _actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    # Put session into RESUMING with an in-flight replace binding (actor_uid is None)
    with Session(engine) as db:
        row = db.get(CodeMinionsSession, session_id)
        row.state = SessionState.RESUMING
        db.add(row)
        b = (
            db.query(CodeMinionsBinding)
            .filter(CodeMinionsBinding.session_id == session_id, CodeMinionsBinding.ended_at.is_(None))
            .first()
        )
        b.actor_uid = None
        db.add(b)
        db.commit()
    _clear(fake_port, fake_host)

    with cleanup_only_scope():
        await snapshots._settler._settle_resuming(repo.get(session_id))

    assert repo.get(session_id).state == SessionState.FAILED
    assert fake_port.count("create") == 0
    assert fake_port.count("resume") == 0


async def test_checkpoint_busy_and_force_snapshot_never_snapshot_revoked_session(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    await service.revoke(session_id)
    session = repo.get(session_id)
    step = snapshots.step_of(session)
    assert step is not None
    _clear(fake_port, fake_host)

    # Calling force_snapshot on a revoked session must return False and take no snapshot
    forced = await snapshots.force_snapshot(session_id, step, session.step_message_id, None)
    assert forced is False
    assert fake_port.count("snapshot") == 0

    # Calling _checkpoint_busy on a revoked session must not retry or force a snapshot
    await snapshots._checkpoint_busy(session, session.step_message_id)
    await snapshots.drain()
    assert fake_port.count("snapshot") == 0
    assert fake_port.count("suspend") == 0
    assert repo.get(session_id).state == SessionState.STOPPED
    assert actor not in fake_port.actors


async def test_after_hook_does_not_wake_or_replace_when_feature_disabled(
    service, repo, snapshots, fake_port, fake_host, flag_on
):
    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.stop(session_id)
    _clear(fake_port, fake_host)

    # Feature turned off before host checkpoint_done reply arrives
    flag_on.return_value = False
    await snapshots.checkpoint_done(actor)
    await snapshots.drain()

    assert repo.get(session_id).state == SessionState.STOPPED
    assert repo.open_binding(session_id) is None
    assert fake_port.count("resume") == 0
    assert fake_port.count("create") == 0


async def test_after_failed_suspend_and_fail_snapshot_do_not_call_actor_lost_when_wake_disabled(
    service, repo, snapshots, fake_port, fake_host
):
    # Case 1: _after_failed_suspend with missing actor and allow_wake_or_replace=False
    s1, actor1 = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(s1)
    step1 = snapshots.step_of(repo.get(s1))
    del fake_port.actors[actor1]
    _clear(fake_port, fake_host)

    with cleanup_only_scope():
        await snapshots._after_failed_suspend(s1, step1, actor1)
    assert repo.get(s1).state == SessionState.FAILED
    assert fake_port.count("create") == 0

    # Case 2: fail_snapshot with suspended=None, missing actor, cleanup_only_scope
    s2, actor2 = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(s2)
    step2 = snapshots.step_of(repo.get(s2))
    del fake_port.actors[actor2]
    _clear(fake_port, fake_host)

    with cleanup_only_scope():
        await snapshots.fail_snapshot(s2, step2, SnapshotRowState.FAILED, suspended=None)
    assert repo.get(s2).state == SessionState.FAILED
    assert fake_port.count("create") == 0


async def test_settle_marker_lost_actor_during_phase_switch_while_disabled_does_not_replace(
    service, repo, snapshots, fake_port, fake_host, flag_on
):
    """AR-5 regression (settle.py:324): lost actor during backend phase_switch settlement while disabled
    must NOT launch a replacement sandbox even when a ready snapshot exists."""
    from datetime import datetime

    from codemie.rest_api.models.codeminions import CodeMinionsSessionSnapshot, SnapshotStep

    session_id, actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    # Seed a ready snapshot so ActorLoss._lost_continue WOULD replace if wake/replace were allowed.
    with Session(repo.engine) as db:
        ready_row = CodeMinionsSessionSnapshot(
            session_id=session_id,
            reason=SnapshotReason.PHASE_SWITCH,
            state=SnapshotRowState.READY,
            tag_name=f"tag-{session_id}-ready",
            uid="uid-ready",
        )
        ps_row = CodeMinionsSessionSnapshot(
            session_id=session_id,
            reason=SnapshotReason.PHASE_SWITCH,
            state=SnapshotRowState.TAKING,
            tag_name=f"tag-{session_id}-ps",
        )
        db.add(ready_row)
        db.add(ps_row)
        db.flush()
        s = db.get(CodeMinionsSession, session_id)
        s.step_kind = "session.checkpoint"
        s.step_message_id = "msg-ps"
        s.snapshot_step = SnapshotStep.BACKEND
        s.snapshot_in_progress = ps_row.id
        s.step_since = datetime(2020, 1, 1)
        db.add(s)
        db.commit()

    # Actor vanishes before settle runs, and feature flag is turned off.
    del fake_port.actors[actor]
    _clear(fake_port, fake_host)
    flag_on.return_value = False

    await snapshots.settle(session_id)

    assert fake_port.count("create") == 0
    assert repo.get(session_id).state == SessionState.FAILED


async def test_run_backend_step_aborts_before_snapshot_when_session_revoked(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, _actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    step = snapshots.step_of(repo.get(session_id))
    assert step is not None and step.row is not None
    await service.revoke(session_id)
    _clear(fake_port, fake_host)

    await snapshots.run_backend_step(session_id, step)

    assert fake_port.count("snapshot") == 0
    assert step.row.tag_name not in fake_port.snapshots


async def test_run_backend_step_deletes_tag_when_revocation_wins_while_snapshot_in_flight(
    service, repo, snapshots, fake_port, fake_host
):
    session_id, _actor = await _in_work(service, repo, snapshots, fake_port, fake_host)
    await service.suspend(session_id)
    step = snapshots.step_of(repo.get(session_id))
    assert step is not None and step.row is not None
    _clear(fake_port, fake_host)

    original_snapshot = fake_port.snapshot

    async def _revoke_mid_snapshot(name, actor_obj):
        snap = await original_snapshot(name, actor_obj)
        repo.revoke(session_id)
        return snap

    fake_port.snapshot = _revoke_mid_snapshot
    await snapshots.run_backend_step(session_id, step)

    assert fake_port.count("snapshot") == 1
    assert fake_port.count("delete_snapshot") == 1
    assert step.row.tag_name not in fake_port.snapshots


async def test_finish_resuming_allows_in_flight_phase_switch_when_flag_disabled_but_respects_cleanup_scope(
    service, repo, snapshots, fake_port, fake_host, flag_on
):
    from codemie.service.codeminions.sessions.settle import ResumeOutcome

    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    _clear(fake_port, fake_host)

    # Flag flips off mid-setup while the already-admitted phase_switch checkpoint is finishing.
    flag_on.return_value = False
    await snapshots.checkpoint_done(view.actor_name)

    after = repo.get(view.id)
    assert after is not None
    assert after.state == SessionState.WORK
    assert after.snapshot_in_progress is None
    assert fake_port.count("resume") == 1

    # cleanup_only_scope() must STILL suppress resume_actor even with allow_in_flight_checkpoint=True.
    _clear(fake_port, fake_host)
    with cleanup_only_scope():
        outcome = await snapshots.resume_actor(view.id, view.actor_name, allow_in_flight_checkpoint=True)
    assert outcome == ResumeOutcome.REFUSED
    assert fake_port.count("resume") == 0


async def test_finish_resuming_pending_stop_mid_setup_checkpoint_while_disabled_stops_without_wake(
    service, repo, snapshots, fake_port, fake_host, flag_on
):
    from codemie.service.codeminions.sessions.refusals import StopRequested
    from codemie.service.codeminions.sessions.service import STOP_REASON_USER

    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    with pytest.raises(StopRequested):
        await service.stop(view.id, STOP_REASON_USER, after_step=True)
    _clear(fake_port, fake_host)

    # CodeMinions flips disabled while the phase_switch checkpoint is finishing with a pending Stop.
    flag_on.return_value = False
    await snapshots.checkpoint_done(view.actor_name)

    after = repo.get(view.id)
    assert after is not None
    assert after.state == SessionState.STOPPED
    assert after.failure_reason is None
    assert after.stop_reason == STOP_REASON_USER
    assert after.stop_requested_reason is None
    assert after.stop_requested_at is None
    assert after.snapshot_in_progress is None
    assert after.continue_until is not None
    assert repo.open_binding(view.id) is None
    assert fake_port.count("resume") == 0
    assert fake_port.count("delete") == 1

    latest = repo.latest_snapshot(view.id)
    assert latest is not None
    assert latest.reason == SnapshotReason.PHASE_SWITCH
    assert latest.state in (SnapshotRowState.READY, SnapshotRowState.PENDING)
    assert latest.retain_until is not None


async def test_finish_resuming_quota_stop_intent_while_disabled_preserves_grace_and_restored_quota(
    service, repo, snapshots, fake_port, fake_host, flag_on
):
    from codemie.service.codeminions.sessions.user_kinds import LIMIT_REASON

    snapshots.honour_stops_with(service.honour_stop_intent)

    # 1. Quota stop intent set during setup checkpoint (even past grace), then quota is restored before checkpoint
    #    finishes (project=None -> still_exhausted is False, so honour_stop_intent withdraws the intent).
    view_restored = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view_restored.actor_name)
    assert repo.request_stop(view_restored.id, LIMIT_REASON, at=utcnow() - timedelta(hours=1)) is True
    _clear(fake_port, fake_host)

    with patch.object(repo, "is_quiet", return_value=True):
        flag_on.return_value = False
        await snapshots.checkpoint_done(view_restored.actor_name)

    after_restored = repo.get(view_restored.id)
    assert after_restored is not None
    assert after_restored.state == SessionState.WORK
    assert after_restored.stop_requested_reason is None
    assert fake_port.count("resume") == 1
    assert fake_port.count("delete") == 0

    # 2. Quota stop intent set during setup checkpoint with grace not elapsed (session not quiet -> WAIT):
    #    _finish_resuming must NOT unconditionally delete the sandbox while disabled.
    flag_on.return_value = True
    view_grace = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view_grace.actor_name)
    assert repo.request_stop(view_grace.id, LIMIT_REASON) is True
    _clear(fake_port, fake_host)

    with (
        patch.object(repo, "is_quiet", return_value=False),
        patch.object(repo, "has_foreground_turn", return_value=True),
    ):
        flag_on.return_value = False
        await snapshots.checkpoint_done(view_grace.actor_name)

    after_grace = repo.get(view_grace.id)
    assert after_grace is not None
    assert after_grace.state == SessionState.WORK
    assert after_grace.stop_requested_reason == LIMIT_REASON
    assert fake_port.count("resume") == 1
    assert fake_port.count("delete") == 0

    # 3. Explicit admin Stop still finishes cleanly without waking while disabled.
    from codemie.service.codeminions.sessions.refusals import StopRequested
    from codemie.service.codeminions.sessions.service import STOP_REASON_ADMIN

    flag_on.return_value = True
    view_admin = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view_admin.actor_name)
    with pytest.raises(StopRequested):
        await service.stop(view_admin.id, STOP_REASON_ADMIN, after_step=True)
    _clear(fake_port, fake_host)

    flag_on.return_value = False
    await snapshots.checkpoint_done(view_admin.actor_name)

    after_admin = repo.get(view_admin.id)
    assert after_admin is not None
    assert after_admin.state == SessionState.STOPPED
    assert after_admin.stop_reason == STOP_REASON_ADMIN
    assert fake_port.count("resume") == 0
    assert fake_port.count("delete") == 1

    # 4. Revoked session (even if LIMIT_REASON was also set) still routes to no-wake pre-stop in _finish_resuming.
    flag_on.return_value = True
    view_revoked = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view_revoked.actor_name)
    assert repo.request_stop(view_revoked.id, LIMIT_REASON) is True
    step = snapshots.current_step(view_revoked.id)
    assert step is not None and step.row is not None
    repo.revoke(view_revoked.id)
    _clear(fake_port, fake_host)

    flag_on.return_value = False
    await snapshots._finish_resuming(view_revoked.id, step, SnapshotRowState.READY, "uid-revoked", suspended=True)

    after_revoked = repo.get(view_revoked.id)
    assert after_revoked is not None
    assert after_revoked.state == SessionState.STOPPED
    assert after_revoked.revoked is True
    assert fake_port.count("resume") == 0
    assert fake_port.count("delete") == 1
