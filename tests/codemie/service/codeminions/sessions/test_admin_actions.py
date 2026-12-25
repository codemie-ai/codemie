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

"""Tests for AdminSessionActions: single stop/revoke and bulk preview/execute/status/retry."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlmodel import Session, SQLModel

from codemie.configs import config
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_bulk_repository import CodeMinionsBulkRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    BINDING_KIND_SESSION,
    BulkItemOutcome,
    CodeMinionsBackgroundTask,
    CodeMinionsBinding,
    CodeMinionsBulkOperation,
    CodeMinionsBulkOperationItem,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
    SnapshotStep,
    utcnow,
)
from codemie.rest_api.models.codeminions_admin import AdminSessionFilters
from codemie.rest_api.models.codeminions_quota import CodeMinionsComputeUsage
from codemie.rest_api.models.conversation_decision import (
    ConversationDecision,
    DecisionAccess,
    DecisionSource,
    DecisionState,
)
from codemie.rest_api.models.user_management import UserDB
from codemie.rest_api.security.codeminions_admin_access import AdminAccessContext
from codemie.service.codeminions.approvals import ApprovalService
from codemie.service.codeminions.channel.outbox import CHECKPOINT_KIND, control_message_id
from codemie.service.codeminions.sandbox.errors import ProviderError
from codemie.service.codeminions.sandbox.values import Actor, SandboxState
from codemie.service.codeminions.sessions.admin_actions import AdminSessionActions
from codemie.service.codeminions.sessions.admin_queries import AdminQueryService
from codemie.service.codeminions.sessions.batch_runner import BoundedBatchRunner
from codemie.service.codeminions.sessions.errors import (
    AdminForbidden,
    BulkOperationConflict,
    BulkOperationNotFound,
    CodeMinionsUnavailable,
    SessionNotFound,
)
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService
from codemie.service.codeminions.sessions.snapshots import SnapshotEngine
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

TABLES = [
    UserDB.__table__,
    CodeMinionsSession.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    ConversationDecision.__table__,
    CodeMinionsBulkOperation.__table__,
    CodeMinionsBulkOperationItem.__table__,
    CodeMinionsComputeUsage.__table__,
]


@pytest.fixture(autouse=True)
def _pin_dev_env(monkeypatch):
    monkeypatch.setattr(config, "ENV", "dev")


@pytest.fixture
def engine():
    eng = constrained_sqlite_engine()
    SQLModel.metadata.create_all(eng, tables=TABLES)
    with eng.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE applications ("
                "id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL, display_name VARCHAR, deleted_at DATETIME)"
            )
        )
        conn.execute(text("CREATE TABLE assistants (id VARCHAR PRIMARY KEY, name VARCHAR)"))
        conn.execute(text("CREATE TABLE conversations (id VARCHAR PRIMARY KEY)"))
    yield eng
    eng.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(engine=engine, admit=lambda *_args: None)


@pytest.fixture
def approvals(engine):
    return CodeMinionsApprovalRepository(engine=engine)


@pytest.fixture
def bulk_repo(engine):
    return CodeMinionsBulkRepository(engine=engine)


@pytest.fixture
def queries(engine):
    return AdminQueryService(engine=engine)


@pytest.fixture
def session_service(repo, approvals, fake_runtime, fake_host):
    closer = ApprovalService(approvals, repo)
    snapshots = SnapshotEngine(repo, fake_runtime, fake_host, approvals)
    return CodeMinionsSessionService(repo, fake_runtime, fake_host, snapshots, close_pending=closer.close_pending)


@pytest.fixture
def actions(engine, repo, session_service, bulk_repo, queries, approvals, fake_runtime):
    return AdminSessionActions(
        engine=engine,
        sessions=repo,
        session_service=session_service,
        bulk_repo=bulk_repo,
        queries=queries,
        batch_runner=BoundedBatchRunner(max_concurrency=2, per_target_timeout_s=2.0, budget_s=10.0, headroom_s=0.1),
        approvals=approvals,
        runtime=fake_runtime,
    )


def _global_access(user_id: str = "admin-1", *, feature_enabled: bool = True) -> AdminAccessContext:
    return AdminAccessContext(
        user_id=user_id,
        is_global=True,
        is_auditor=False,
        admin_projects=frozenset(),
        read_scope="global",
        write_scope="global",
        can_read=True,
        can_write=True,
        can_bulk_all=True,
        can_view_unassigned=True,
        can_manage_unassigned=True,
        feature_enabled=feature_enabled,
    )


def _project_access(
    user_id: str = "proj-admin-1",
    projects: tuple[str, ...] = ("proj-a",),
    *,
    hybrid: bool = False,
    feature_enabled: bool = True,
) -> AdminAccessContext:
    return AdminAccessContext(
        user_id=user_id,
        is_global=False,
        is_auditor=hybrid,
        admin_projects=frozenset(projects),
        read_scope="global" if hybrid else "project",
        write_scope="project",
        can_read=True,
        can_write=True,
        can_bulk_all=False,
        can_view_unassigned=hybrid,
        can_manage_unassigned=False,
        feature_enabled=feature_enabled,
    )


def _seed_session(
    engine,
    fake_port,
    *,
    project: str | None = "proj-a",
    state: str = SessionState.WORK.value,
    revoked: bool = False,
    with_actor: bool = True,
    open_binding: bool = True,
    continue_until=None,
    step_kind: str | None = None,
    snapshot_in_progress: str | None = None,
    snapshot_step: str | None = None,
    step_message_id: str | None = None,
    step_since=None,
    suspend_snapshot: bool = False,
) -> CodeMinionsSession:
    now = utcnow()
    with Session(engine) as db:
        sess = CodeMinionsSession(
            user_id="user-1",
            task="test task",
            configuration={},
            project=project,
            state=state,
            phase=SessionPhase.WORK.value if state != SessionState.STARTING.value else SessionPhase.SETUP.value,
            revoked=revoked,
            revoked_at=now if revoked else None,
            continue_until=continue_until,
            step_kind=step_kind,
            snapshot_in_progress=snapshot_in_progress,
            snapshot_step=snapshot_step,
            step_message_id=step_message_id,
            step_since=step_since,
        )
        db.add(sess)
        db.flush()

        if with_actor:
            actor_name = f"actor-{sess.id[:8]}"
            actor_uid = f"uid-{sess.id[:8]}"
            fake_port.actors[actor_name] = Actor(
                name=actor_name,
                uid=actor_uid,
                state=SandboxState.SUSPENDED if state == SessionState.SUSPENDED.value else SandboxState.RUNNING,
                create_time=now,
                template="fake-template",
                source_snapshot=None,
            )
            binding = CodeMinionsBinding(
                session_id=sess.id,
                kind=BINDING_KIND_SESSION,
                actor_name=actor_name,
                actor_uid=actor_uid,
                token_enc="enc",
                ended_at=None if open_binding else now,
            )
            db.add(binding)

        if suspend_snapshot:
            snap = CodeMinionsSessionSnapshot(
                session_id=sess.id,
                tag_name=f"snap-{sess.id[:8]}",
                uid=f"snap-uid-{sess.id[:8]}",
                reason=SnapshotReason.SUSPEND.value,
                state=SnapshotRowState.READY.value,
            )
            db.add(snap)

        db.commit()
        db.refresh(sess)
        return sess


def _seed_pending_approval(engine, session_id: str) -> str:
    with Session(engine) as db:
        dec = ConversationDecision(
            source=DecisionSource.CODEMINION,
            group_id=f"grp-{session_id}",
            session_id=session_id,
            action="http.write",
            access=DecisionAccess.WRITE,
            subject={"url": "https://example.com"},
            subject_key=f"key-{session_id}",
            state=DecisionState.PENDING,
        )
        db.add(dec)
        db.commit()
        db.refresh(dec)
        return dec.id


# ---------------------------------------------------------------------------
# Single stop tests
# ---------------------------------------------------------------------------


async def test_single_stop_out_of_scope_raises_generic_not_found(actions, engine, fake_port):
    sess = _seed_session(engine, fake_port, project="proj-b")
    with pytest.raises(SessionNotFound):
        await actions.stop(_project_access(projects=("proj-a",)), sess.id)


async def test_single_stop_starting_hard_stops_to_completed(actions, engine, repo, fake_port):
    sess = _seed_session(engine, fake_port, state=SessionState.STARTING.value)

    resp = await actions.stop(_global_access(), sess.id)

    assert resp.action == "stop"
    assert resp.outcome == "completed"
    assert resp.shutdown_confirmed is True
    assert resp.retryable is False
    assert repo.get(sess.id).state == SessionState.STOPPED.value
    assert repo.open_binding(sess.id) is None


async def test_single_stop_work_starts_checkpoint_and_returns_pending(actions, engine, repo, fake_port):
    sess = _seed_session(engine, fake_port, state=SessionState.WORK.value)

    resp = await actions.stop(_global_access(), sess.id)

    assert resp.outcome == "pending"
    assert resp.reason == "stop_in_progress"
    assert resp.shutdown_confirmed is False
    assert resp.retryable is True
    assert repo.get(sess.id).state == SessionState.STOPPING.value


async def test_single_stop_suspended_completes_without_waking(actions, engine, repo, fake_port):
    sess = _seed_session(engine, fake_port, state=SessionState.SUSPENDED.value, suspend_snapshot=True)

    resp = await actions.stop(_global_access(), sess.id)

    assert resp.outcome == "completed"
    assert resp.shutdown_confirmed is True
    assert resp.retryable is False
    assert fake_port.count("resume") == 0
    assert repo.get(sess.id).state == SessionState.STOPPED.value


async def test_single_stop_resuming_queues_after_step(actions, engine, repo, fake_port):
    sess = _seed_session(engine, fake_port, state=SessionState.RESUMING.value)

    resp = await actions.stop(_global_access(), sess.id)

    assert resp.outcome == "pending"
    assert resp.reason == "stop_queued_after_step"
    assert resp.shutdown_confirmed is False
    assert resp.retryable is True
    assert repo.get(sess.id).stop_requested_reason == "admin"


async def test_single_stop_work_with_live_checkpoint_records_stop_intent_and_honours_after_step(
    actions, session_service, engine, repo, fake_port
):
    sess = _seed_session(engine, fake_port, state=SessionState.WORK.value)
    with Session(engine) as db:
        snap = CodeMinionsSessionSnapshot(
            session_id=sess.id,
            tag_name="snap-phase-switch",
            reason=SnapshotReason.PHASE_SWITCH.value,
            state=SnapshotRowState.TAKING.value,
        )
        db.add(snap)
        db.flush()
        snap_id = snap.id
        row = db.get(CodeMinionsSession, sess.id)
        row.snapshot_in_progress = snap_id
        row.snapshot_step = SnapshotStep.HOST.value
        row.step_kind = CHECKPOINT_KIND
        row.step_message_id = control_message_id(snap_id)
        row.step_since = utcnow()
        db.add(row)
        db.commit()

    resp = await actions.stop(_global_access(), sess.id)

    assert resp.outcome == "pending"
    assert resp.reason == "stop_queued_after_step"
    assert resp.shutdown_confirmed is False
    assert resp.retryable is True

    after_stop = repo.get(sess.id)
    assert after_stop is not None
    assert after_stop.stop_requested_reason == "admin"
    assert after_stop.stop_requested_at is not None

    # Once the live checkpoint finishes, honour_stop_intent executes the recorded admin stop.
    with Session(engine) as db:
        snap_row = db.get(CodeMinionsSessionSnapshot, snap_id)
        snap_row.state = SnapshotRowState.READY.value
        row = db.get(CodeMinionsSession, sess.id)
        row.snapshot_in_progress = None
        row.snapshot_step = None
        row.step_kind = None
        row.step_message_id = None
        row.step_since = None
        db.add(snap_row)
        db.add(row)
        db.commit()

    await session_service.honour_stop_intent(sess.id)
    honoured = repo.get(sess.id)
    assert honoured is not None
    assert honoured.state == SessionState.STOPPING.value
    assert honoured.stop_reason == "admin"
    assert honoured.stop_requested_reason is None


async def test_single_stop_stopping_with_live_checkpoint_leaves_it_undisturbed(actions, engine, repo, fake_port):
    sess = _seed_session(engine, fake_port, state=SessionState.WORK.value)
    # Put into stopping with a live checkpoint marker
    with Session(engine) as db:
        snap = CodeMinionsSessionSnapshot(
            session_id=sess.id,
            tag_name="snap-live",
            reason=SnapshotReason.STOP.value,
            state=SnapshotRowState.TAKING.value,
        )
        db.add(snap)
        db.flush()
        row = db.get(CodeMinionsSession, sess.id)
        row.state = SessionState.STOPPING.value
        row.snapshot_in_progress = snap.id
        row.snapshot_step = SnapshotStep.HOST.value
        row.step_kind = CHECKPOINT_KIND
        row.step_message_id = control_message_id(snap.id)
        row.step_since = utcnow()
        db.add(row)
        db.commit()

    resp = await actions.stop(_global_access(), sess.id)

    assert resp.outcome == "pending"
    assert resp.reason == "stop_in_progress"
    assert resp.retryable is True
    assert fake_port.count("delete") == 0
    assert repo.get(sess.id).snapshot_in_progress is not None


async def test_single_stop_retries_actor_delete_on_unmarked_stopping(actions, engine, repo, fake_port):
    sess = _seed_session(engine, fake_port, state=SessionState.STOPPING.value)

    resp = await actions.stop(_global_access(), sess.id)

    assert resp.outcome == "completed"
    assert resp.shutdown_confirmed is True
    assert fake_port.count("delete") == 1
    assert repo.get(sess.id).state == SessionState.STOPPED.value
    assert repo.open_binding(sess.id) is None


async def test_single_stop_retries_actor_delete_on_stopped_with_open_binding(actions, engine, repo, fake_port):
    sess = _seed_session(engine, fake_port, state=SessionState.STOPPED.value, open_binding=True)

    resp = await actions.stop(_global_access(), sess.id)

    assert resp.outcome == "completed"
    assert resp.shutdown_confirmed is True
    assert fake_port.count("delete") == 1
    assert repo.open_binding(sess.id) is None


async def test_single_stop_already_stopped_confirmed_is_skipped(actions, engine, fake_port):
    sess = _seed_session(engine, fake_port, state=SessionState.STOPPED.value, open_binding=False)

    resp = await actions.stop(_global_access(), sess.id)

    assert resp.outcome == "skipped"
    assert resp.reason == "already_stopped"
    assert resp.shutdown_confirmed is True
    assert resp.retryable is False


async def test_single_stop_provider_down_raises_unavailable(actions, engine, fake_runtime, fake_port):
    fake_runtime.available = False
    sess = _seed_session(engine, fake_port, state=SessionState.WORK.value)

    with pytest.raises(CodeMinionsUnavailable):
        await actions.stop(_global_access(), sess.id)


# ---------------------------------------------------------------------------
# Single revoke tests
# ---------------------------------------------------------------------------


async def test_single_revoke_already_revoked_and_confirmed_is_skipped(actions, engine, fake_port):
    sess = _seed_session(engine, fake_port, state=SessionState.STOPPED.value, revoked=True, open_binding=False)

    resp = await actions.revoke(_global_access(), sess.id)

    assert resp.outcome == "skipped"
    assert resp.reason == "already_revoked"
    assert resp.shutdown_confirmed is True
    assert resp.retryable is False


async def test_single_revoke_sets_revoked_closes_approvals_and_hard_stops(actions, engine, repo, fake_port):
    sess = _seed_session(engine, fake_port, state=SessionState.WORK.value)
    dec_id = _seed_pending_approval(engine, sess.id)

    resp = await actions.revoke(_global_access(), sess.id)

    assert resp.action == "revoke"
    assert resp.outcome == "completed"
    assert resp.shutdown_confirmed is True
    assert repo.get(sess.id).revoked is True
    assert repo.get(sess.id).state == SessionState.STOPPED.value
    assert repo.open_binding(sess.id) is None
    with Session(engine) as db:
        assert db.get(ConversationDecision, dec_id).state == DecisionState.CANCELLED


async def test_single_revoke_provider_down_still_persists_revoke_and_returns_failed(
    actions, engine, repo, fake_runtime, fake_port
):
    fake_runtime.available = False
    sess = _seed_session(engine, fake_port, state=SessionState.WORK.value)

    resp = await actions.revoke(_global_access(), sess.id)

    assert resp.outcome == "failed"
    assert resp.reason == "provider_unavailable"
    assert resp.retryable is True
    assert resp.shutdown_confirmed is False
    assert repo.get(sess.id).revoked is True


async def test_single_revoke_actor_delete_failure_returns_failed_retryable(actions, engine, repo, fake_port):
    sess = _seed_session(engine, fake_port, state=SessionState.WORK.value)
    fake_port.fail("delete", ProviderError("boom"), always=True)

    resp = await actions.revoke(_global_access(), sess.id)

    assert resp.outcome == "failed"
    assert resp.reason == "actor_delete_failed"
    assert resp.retryable is True
    assert resp.shutdown_confirmed is False
    assert repo.get(sess.id).revoked is True


# ---------------------------------------------------------------------------
# Bulk preview / execute / status / retry tests
# ---------------------------------------------------------------------------


async def test_bulk_preview_all_requires_global_admin(actions):
    with pytest.raises(AdminForbidden):
        await actions.preview_bulk(_project_access(hybrid=True), action="revoke", scope="all")


async def test_bulk_preview_hybrid_scopes_strictly_to_write_projects_and_masks_out_of_scope(actions, engine, fake_port):
    s_in = _seed_session(engine, fake_port, project="proj-a", state=SessionState.WORK.value)
    s_out = _seed_session(engine, fake_port, project="proj-b", state=SessionState.WORK.value)
    hybrid = _project_access(projects=("proj-a",), hybrid=True)

    # Filtered preview only includes proj-a
    filtered = await actions.preview_bulk(hybrid, action="stop", scope="filtered", filters=AdminSessionFilters())
    assert filtered.eligible_count == 1
    assert filtered.ineligible_count == 0

    # Selected preview counts out-of-scope and missing identically as ineligible (zero disclosure)
    selected = await actions.preview_bulk(
        hybrid, action="stop", scope="selected", session_ids=[s_in.id, s_out.id, "missing-id"]
    )
    assert selected.eligible_count == 1
    assert selected.ineligible_count == 2


async def test_bulk_preview_all_revoke_includes_stopped_resumable_and_ignores_filters(actions, engine, fake_port):
    _seed_session(engine, fake_port, project="proj-a", state=SessionState.WORK.value)
    _seed_session(
        engine,
        fake_port,
        project="proj-b",
        state=SessionState.STOPPED.value,
        open_binding=False,
        continue_until=utcnow() + timedelta(hours=2),
    )
    _seed_session(
        engine,
        fake_port,
        project="proj-b",
        state=SessionState.STOPPED.value,
        open_binding=False,
        continue_until=None,
    )

    preview = await actions.preview_bulk(
        _global_access(),
        action="revoke",
        scope="all",
        filters=AdminSessionFilters(project="proj-a"),  # must be ignored for scope="all"
    )
    assert preview.eligible_count == 2


async def test_bulk_execute_two_phase_revoke_marks_100_percent_in_sql_before_provider_calls(
    actions, engine, repo, fake_port, monkeypatch
):
    s1 = _seed_session(engine, fake_port, project="proj-a", state=SessionState.WORK.value)
    s2 = _seed_session(engine, fake_port, project="proj-a", state=SessionState.WORK.value)
    dec1 = _seed_pending_approval(engine, s1.id)
    dec2 = _seed_pending_approval(engine, s2.id)

    seen_revoked_at_first_delete: list[bool] = []
    orig_delete = fake_port.delete

    async def spy_delete(name: str, uid: str | None = None) -> None:
        if not seen_revoked_at_first_delete:
            # At the very first provider call, BOTH sessions must already be revoked in SQL
            seen_revoked_at_first_delete.extend([bool(repo.get(s1.id).revoked), bool(repo.get(s2.id).revoked)])
        await orig_delete(name, uid=uid)

    monkeypatch.setattr(fake_port, "delete", spy_delete)

    access = _global_access()
    preview = await actions.preview_bulk(access, action="revoke", scope="selected", session_ids=[s1.id, s2.id])
    result = await actions.execute_bulk(access, operation_id=preview.operation_id)

    assert seen_revoked_at_first_delete == [True, True]
    assert result.counts.completed == 2
    with Session(engine) as db:
        assert db.get(ConversationDecision, dec1).state == DecisionState.CANCELLED
        assert db.get(ConversationDecision, dec2).state == DecisionState.CANCELLED


async def test_bulk_execute_ownership_and_duplicate_conflict(actions, engine, fake_port):
    s1 = _seed_session(engine, fake_port, project="proj-a", state=SessionState.STARTING.value)
    actor_a = _global_access(user_id="admin-a")
    actor_b = _global_access(user_id="admin-b")

    preview = await actions.preview_bulk(actor_a, action="stop", scope="selected", session_ids=[s1.id])

    with pytest.raises(BulkOperationNotFound):
        await actions.execute_bulk(actor_b, operation_id=preview.operation_id)

    first = await actions.execute_bulk(actor_a, operation_id=preview.operation_id)
    assert first.counts.completed == 1

    with pytest.raises(BulkOperationConflict):
        await actions.execute_bulk(actor_a, operation_id=preview.operation_id)


async def test_bulk_execute_demotion_masks_unauthorized_items_and_blocks_all_scope(actions, engine, fake_port):
    s_a = _seed_session(engine, fake_port, project="proj-a", state=SessionState.STARTING.value)
    s_b = _seed_session(engine, fake_port, project="proj-b", state=SessionState.STARTING.value)

    # Preview with access to both projects
    preview = await actions.preview_bulk(
        _project_access(user_id="u-demote", projects=("proj-a", "proj-b")),
        action="stop",
        scope="selected",
        session_ids=[s_a.id, s_b.id],
    )
    # Execute after demotion from proj-b
    demoted = _project_access(user_id="u-demote", projects=("proj-a",))
    res = await actions.execute_bulk(demoted, operation_id=preview.operation_id)

    by_id = {item.session_id: item for item in res.results}
    assert by_id[s_a.id].outcome == "completed"
    # AR-3 zero-disclosure: unauthorized proj-b item is omitted from both results and counts
    assert s_b.id not in by_id
    assert res.total_results == 1
    assert res.counts.completed == 1
    assert res.counts.skipped == 0

    # Demoted global admin cannot execute or read status of scope="all"
    all_preview = await actions.preview_bulk(_global_access(user_id="u-global"), action="revoke", scope="all")
    demoted_global = _project_access(user_id="u-global", projects=("proj-a",))
    with pytest.raises(AdminForbidden):
        await actions.execute_bulk(demoted_global, operation_id=all_preview.operation_id)
    with pytest.raises(AdminForbidden):
        await actions.get_bulk_status(demoted_global, operation_id=all_preview.operation_id)


async def test_bulk_status_promotes_pending_to_completed_and_masks_demoted(actions, engine, repo, bulk_repo, fake_port):
    s_pending = _seed_session(engine, fake_port, project="proj-a", state=SessionState.WORK.value)
    s_demoted = _seed_session(engine, fake_port, project="proj-b", state=SessionState.STARTING.value)
    full_access = _project_access(user_id="u-stat", projects=("proj-a", "proj-b"))

    preview = await actions.preview_bulk(
        full_access, action="stop", scope="selected", session_ids=[s_pending.id, s_demoted.id]
    )
    exec_res = await actions.execute_bulk(full_access, operation_id=preview.operation_id)
    assert exec_res.counts.pending == 1
    assert exec_res.counts.completed == 1

    # Simulate background completion of s_pending
    with Session(engine) as db:
        row = db.get(CodeMinionsSession, s_pending.id)
        row.state = SessionState.STOPPED.value
        row.step_kind = None
        row.snapshot_in_progress = None
        row.snapshot_step = None
        row.step_message_id = None
        row.step_since = None
        db.add(row)
        db.commit()
    binding = repo.open_binding(s_pending.id)
    if binding is not None:
        repo.end_binding_by_id(binding.id)

    # Check status after demotion from proj-b: s_pending promotes to completed, s_demoted omitted (zero-disclosure)
    demoted_access = _project_access(user_id="u-stat", projects=("proj-a",))
    status_res = await actions.get_bulk_status(demoted_access, operation_id=preview.operation_id)

    by_id = {item.session_id: item for item in status_res.results}
    assert by_id[s_pending.id].outcome == "completed"
    assert by_id[s_pending.id].shutdown_confirmed is True
    assert s_demoted.id not in by_id
    assert status_res.total_results == 1
    assert status_res.counts.completed == 1
    assert status_res.counts.skipped == 0

    # Persisted item for s_pending was also promoted
    persisted, _ = bulk_repo.list_items(preview.operation_id)
    persisted_by_id = {item.session_id: item for item in persisted}
    assert persisted_by_id[s_pending.id].outcome == BulkItemOutcome.COMPLETED


async def test_bulk_retry_retries_only_unfinished_retryable_items(actions, engine, fake_port):
    s_ok = _seed_session(engine, fake_port, project="proj-a", state=SessionState.WORK.value)
    s_fail = _seed_session(engine, fake_port, project="proj-a", state=SessionState.WORK.value)

    # Fail delete only for s_fail's actor on first pass
    fail_actor_name = f"actor-{s_fail.id[:8]}"
    orig_delete = fake_port.delete
    fail_once = {"armed": True}
    delete_calls: list[str] = []

    async def flaky_delete(name: str, uid: str | None = None) -> None:
        delete_calls.append(name)
        if name == fail_actor_name and fail_once["armed"]:
            fail_once["armed"] = False
            raise ProviderError("transient")
        await orig_delete(name, uid=uid)

    fake_port.delete = flaky_delete

    access = _global_access()
    preview = await actions.preview_bulk(access, action="revoke", scope="selected", session_ids=[s_ok.id, s_fail.id])
    first = await actions.execute_bulk(access, operation_id=preview.operation_id)

    assert first.counts.completed == 1
    assert first.counts.failed == 1

    delete_calls.clear()
    retried = await actions.retry_bulk(access, operation_id=preview.operation_id)

    assert retried.counts.completed == 2
    assert retried.counts.failed == 0
    # Confirmed item s_ok must NOT be retried
    assert delete_calls == [fail_actor_name]


async def test_failed_session_with_open_binding_is_consistently_eligible_for_retry(actions, queries, engine, fake_port):
    s_failed = _seed_session(engine, fake_port, project="proj-a", state=SessionState.FAILED.value, open_binding=True)
    access = _global_access()

    item = queries.get_session(access, s_failed.id)
    assert item is not None
    assert item.shutdown_confirmed is False
    assert item.can_stop is True
    assert item.can_revoke is True

    for action in ("stop", "revoke"):
        prev_sel = await actions.preview_bulk(access, action=action, scope="selected", session_ids=[s_failed.id])
        assert prev_sel.eligible_count == 1
        assert prev_sel.ineligible_count == 0

        prev_all = await actions.preview_bulk(access, action=action, scope="all")
        assert prev_all.eligible_count == 1

        prev_filt = await actions.preview_bulk(
            access, action=action, scope="filtered", filters=AdminSessionFilters(project="proj-a")
        )
        assert prev_filt.eligible_count == 1
        assert prev_filt.ineligible_count == 0


async def test_single_revoke_skips_terminal_non_resumable_session_without_mutating(actions, engine, repo, fake_port):
    s_stopped = _seed_session(engine, fake_port, project="proj-a", state=SessionState.STOPPED.value, open_binding=False)
    res = await actions.revoke(_global_access(), s_stopped.id)

    assert res.outcome == "skipped"
    assert res.reason == "already_stopped"
    assert res.shutdown_confirmed is True
    assert repo.get(s_stopped.id).revoked is False


async def test_bulk_execute_crash_finishes_execution_and_items_remain_retryable(
    actions, bulk_repo, engine, fake_port, monkeypatch
):
    from codemie.rest_api.models.codeminions import BulkOperationStatus

    s1 = _seed_session(engine, fake_port, project="proj-a", state=SessionState.WORK.value)
    access = _global_access()
    preview = await actions.preview_bulk(access, action="stop", scope="selected", session_ids=[s1.id])

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("unexpected crash")

    monkeypatch.setattr(actions._bulk, "_execute_phase1", _boom)
    with pytest.raises(RuntimeError, match="unexpected crash"):
        await actions.execute_bulk(access, operation_id=preview.operation_id)

    op = bulk_repo.get_operation(preview.operation_id)
    assert op is not None
    assert op.status == BulkOperationStatus.EXECUTED
    assert [i.session_id for i in bulk_repo.retryable_items(preview.operation_id)] == [s1.id]


async def test_bulk_retry_rejects_executing_and_expired_operations(actions, bulk_repo, engine, fake_port):
    from codemie.rest_api.models.codeminions import BulkOperationStatus

    s1 = _seed_session(engine, fake_port, project="proj-a", state=SessionState.WORK.value)
    access = _global_access()
    preview = await actions.preview_bulk(access, action="stop", scope="selected", session_ids=[s1.id])

    # Mark EXECUTING -> retry must raise BulkOperationConflict
    assert bulk_repo.claim_execution(preview.operation_id, access.user_id) is True
    with pytest.raises(BulkOperationConflict):
        await actions.retry_bulk(access, operation_id=preview.operation_id)

    # Mark EXECUTED + expired -> retry must raise BulkOperationConflict
    assert bulk_repo.finish_execution(preview.operation_id) is True
    with Session(engine) as db:
        op = db.get(CodeMinionsBulkOperation, preview.operation_id)
        op.status = BulkOperationStatus.EXECUTED
        op.expires_at = utcnow() - timedelta(minutes=1)
        db.add(op)
        db.commit()
    with pytest.raises(BulkOperationConflict):
        await actions.retry_bulk(access, operation_id=preview.operation_id)


async def test_live_stop_and_actor_delete_translate_provider_unavailable(actions, engine, fake_port, monkeypatch):
    from codemie.service.codeminions.sandbox.errors import ProviderUnavailable

    # 1. STOPPED + open binding -> _retry_actor_delete raises CodeMinionsUnavailable on single stop
    s1 = _seed_session(engine, fake_port, project="proj-a", state=SessionState.STOPPED.value, open_binding=True)

    async def _fail_delete(*_args, **_kwargs):
        raise ProviderUnavailable("down mid-call")

    monkeypatch.setattr(actions._single._session_service, "retry_actor_delete", _fail_delete)
    with pytest.raises(CodeMinionsUnavailable):
        await actions.stop(_global_access(), s1.id)

    # Bulk stop maps ProviderUnavailable -> failed / provider_unavailable
    outcome = await actions._single.stop_target(s1.id, feature_enabled=True, raise_on_unavailable=False)
    assert outcome.outcome == "failed"
    assert outcome.reason == "provider_unavailable"


async def test_preview_bulk_rejects_excluded_session_ids_for_non_filtered_scope(actions, engine, fake_port):
    s1 = _seed_session(engine, fake_port, project="proj-a", state=SessionState.WORK.value)
    access = _global_access()

    with pytest.raises(ValueError, match="excluded_session_ids"):
        await actions.preview_bulk(access, action="stop", scope="all", excluded_session_ids=[s1.id])

    with pytest.raises(ValueError, match="excluded_session_ids"):
        await actions.preview_bulk(
            access, action="stop", scope="selected", session_ids=[s1.id], excluded_session_ids=[s1.id]
        )


async def test_batch_revoke_sql_writes_naive_decided_at_and_records_status_events(
    engine, bulk_repo, queries, approvals, fake_runtime, fake_host, fake_port
):
    from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
    from codemie.service.codeminions.wiring import make_status_recorder

    ev_repo = CodeMinionsEventRepository(engine=engine)
    rec_repo = CodeMinionsSessionRepository(
        engine=engine, admit=lambda *_args: None, recorder=make_status_recorder(ev_repo)
    )
    sess_svc = CodeMinionsSessionService(
        rec_repo, fake_runtime, fake_host, SnapshotEngine(rec_repo, fake_runtime, fake_host)
    )
    rec_actions = AdminSessionActions(
        engine=engine,
        sessions=rec_repo,
        session_service=sess_svc,
        bulk_repo=bulk_repo,
        queries=queries,
        approvals=approvals,
        runtime=fake_runtime,
    )

    s1 = _seed_session(engine, fake_port, project="proj-a", state=SessionState.WORK.value)
    _seed_pending_approval(engine, s1.id)

    access = _global_access()
    preview = await rec_actions.preview_bulk(access, action="revoke", scope="selected", session_ids=[s1.id])
    res = await rec_actions.execute_bulk(access, operation_id=preview.operation_id)
    assert res.counts.completed == 1

    with Session(engine) as db:
        decisions = list(db.query(ConversationDecision).filter(ConversationDecision.session_id == s1.id).all())
        assert len(decisions) == 1
        assert decisions[0].state == DecisionState.CANCELLED
        assert decisions[0].decided_at is not None
        assert decisions[0].decided_at.tzinfo is None

        events = list(db.query(CodeMinionsSessionEvent).filter(CodeMinionsSessionEvent.session_id == s1.id).all())
        assert len(events) >= 1


async def test_get_bulk_status_on_previewed_operation_does_not_mutate_items(actions, bulk_repo, engine, fake_port):
    s1 = _seed_session(engine, fake_port, project="proj-a", state=SessionState.WORK.value)
    access = _global_access()
    preview = await actions.preview_bulk(access, action="stop", scope="selected", session_ids=[s1.id])

    # Move s1 to STOPPED with no binding before execute_bulk ever runs
    with Session(engine) as db:
        row = db.get(CodeMinionsSession, s1.id)
        row.state = SessionState.STOPPED.value
        db.add(row)
        for b in db.query(CodeMinionsBinding).filter(CodeMinionsBinding.session_id == s1.id).all():
            b.ended_at = utcnow()
            db.add(b)
        db.commit()

    status = await actions.get_bulk_status(access, operation_id=preview.operation_id)
    assert status.counts.completed == 0
    assert status.counts.pending == 0

    persisted, _ = bulk_repo.list_items(preview.operation_id)
    assert persisted[0].outcome is None


async def test_retry_bulk_promotes_confirmed_failed_items_instead_of_skipping(actions, bulk_repo, engine, fake_port):
    s1 = _seed_session(engine, fake_port, project="proj-a", state=SessionState.STOPPED.value, open_binding=True)
    access = _global_access()
    preview = await actions.preview_bulk(access, action="stop", scope="selected", session_ids=[s1.id])

    # Fail actor delete during initial execute -> item recorded FAILED (retryable=True)
    fake_port.fail("delete", ProviderError("transient"))
    executed = await actions.execute_bulk(access, operation_id=preview.operation_id)
    assert executed.counts.failed == 1
    assert executed.results[0].retryable is True

    # Background cleanup confirms shutdown before operator clicks Retry
    with Session(engine) as db:
        for b in db.query(CodeMinionsBinding).filter(CodeMinionsBinding.session_id == s1.id).all():
            b.ended_at = utcnow()
            db.add(b)
        db.commit()

    retried = await actions.retry_bulk(access, operation_id=preview.operation_id)
    assert retried.counts.completed == 1
    assert retried.counts.skipped == 0
    assert retried.counts.failed == 0
    assert retried.results[0].outcome == "completed"
    assert retried.results[0].shutdown_confirmed is True


async def test_bulk_conflict_codes_and_http_error_mapping(actions, bulk_repo, engine, fake_port):
    from codemie.rest_api.models.codeminions import BulkOperationStatus
    from codemie.rest_api.routers.codeminions_admin_errors import map_codeminions_admin_http_error

    s1 = _seed_session(engine, fake_port, project="proj-a", state=SessionState.WORK.value)
    access = _global_access()

    # 1. Retry before execute -> not_executed
    p1 = await actions.preview_bulk(access, action="stop", scope="selected", session_ids=[s1.id])
    with pytest.raises(BulkOperationConflict) as exc_not_exec:
        await actions.retry_bulk(access, operation_id=p1.operation_id)
    assert exc_not_exec.value.code == "not_executed"
    http_not_exec = map_codeminions_admin_http_error(exc_not_exec.value)
    assert http_not_exec.code == 409
    assert http_not_exec.details == {"code": "not_executed"}
    assert "not been executed" in http_not_exec.message

    # 2. Execute expired preview -> expired
    with Session(engine) as db:
        row = db.get(CodeMinionsBulkOperation, p1.operation_id)
        row.expires_at = utcnow() - timedelta(minutes=1)
        db.add(row)
        db.commit()
    with pytest.raises(BulkOperationConflict) as exc_exp_preview:
        await actions.execute_bulk(access, operation_id=p1.operation_id)
    assert exc_exp_preview.value.code == "expired"
    http_exp_preview = map_codeminions_admin_http_error(exc_exp_preview.value)
    assert http_exp_preview.code == 409
    assert http_exp_preview.details == {"code": "expired"}
    assert "expired" in http_exp_preview.message.lower()

    # 3. Execute & retry while in progress -> in_progress
    p2 = await actions.preview_bulk(access, action="stop", scope="selected", session_ids=[s1.id])
    assert bulk_repo.claim_execution(p2.operation_id, access.user_id) is True
    with pytest.raises(BulkOperationConflict) as exc_in_prog_exec:
        await actions.execute_bulk(access, operation_id=p2.operation_id)
    assert exc_in_prog_exec.value.code == "in_progress"
    assert map_codeminions_admin_http_error(exc_in_prog_exec.value).details == {"code": "in_progress"}

    with pytest.raises(BulkOperationConflict) as exc_in_prog_retry:
        await actions.retry_bulk(access, operation_id=p2.operation_id)
    assert exc_in_prog_retry.value.code == "in_progress"
    assert map_codeminions_admin_http_error(exc_in_prog_retry.value).details == {"code": "in_progress"}

    # 4. Execute already-executed -> already_executed
    assert bulk_repo.finish_execution(p2.operation_id) is True
    with pytest.raises(BulkOperationConflict) as exc_already:
        await actions.execute_bulk(access, operation_id=p2.operation_id)
    assert exc_already.value.code == "already_executed"
    assert map_codeminions_admin_http_error(exc_already.value).details == {"code": "already_executed"}

    # 5. Retry expired executed op -> expired
    with Session(engine) as db:
        row = db.get(CodeMinionsBulkOperation, p2.operation_id)
        row.status = BulkOperationStatus.EXECUTED
        row.expires_at = utcnow() - timedelta(minutes=1)
        db.add(row)
        db.commit()
    with pytest.raises(BulkOperationConflict) as exc_exp_retry:
        await actions.retry_bulk(access, operation_id=p2.operation_id)
    assert exc_exp_retry.value.code == "expired"
    assert map_codeminions_admin_http_error(exc_exp_retry.value).details == {"code": "expired"}


async def test_list_bulk_operations_active_excludes_op_with_unfinished_items_only_in_removed_project(
    actions, bulk_repo, engine, fake_port
):
    from codemie.rest_api.models.codeminions import BulkItemOutcome

    s_a = _seed_session(engine, fake_port, project="proj-a", state=SessionState.WORK.value)
    s_b = _seed_session(engine, fake_port, project="proj-b", state=SessionState.WORK.value)

    # Admin initially administers both proj-a and proj-b and starts a mixed-project operation.
    initial_access = _project_access(user_id="proj-admin-mixed", projects=("proj-a", "proj-b"))
    op = bulk_repo.create_operation(
        actor_user_id=initial_access.user_id,
        action="stop",
        scope="selected",
        eligible_count=2,
        ineligible_count=0,
        items=[
            {"session_id": s_a.id, "eligible": True, "outcome": BulkItemOutcome.COMPLETED, "shutdown_confirmed": True},
            {
                "session_id": s_b.id,
                "eligible": True,
                "outcome": BulkItemOutcome.FAILED,
                "reason": "actor_delete_failed",
                "retryable": True,
            },
        ],
    )
    assert bulk_repo.claim_execution(op.id, initial_access.user_id) is True
    assert bulk_repo.finish_execution(op.id) is True

    # While still administering both projects, the operation appears in active list.
    before = await actions.list_bulk_operations(initial_access, active_only=True)
    assert [item.operation_id for item in before.items] == [op.id]

    # After removal from proj-b (for both project admin and hybrid admin), all visible targets are completed,
    # so the operation must be excluded from active_only=True.
    for reduced_access in (
        _project_access(user_id="proj-admin-mixed", projects=("proj-a",), hybrid=False),
        _project_access(user_id="proj-admin-mixed", projects=("proj-a",), hybrid=True),
    ):
        after_active = await actions.list_bulk_operations(reduced_access, active_only=True)
        assert after_active.items == []

        # Non-active history still shows it with counts scoped strictly to proj-a.
        after_all = await actions.list_bulk_operations(reduced_access, active_only=False)
        assert [item.operation_id for item in after_all.items] == [op.id]
        assert after_all.items[0].counts.completed == 1
        assert after_all.items[0].counts.failed == 0


async def test_bulk_retry_scopes_to_allowed_projects_and_leaves_removed_project_items_untouched(
    actions, bulk_repo, engine, repo, fake_port
):
    from codemie.rest_api.models.codeminions import BulkItemOutcome

    s_a = _seed_session(engine, fake_port, project="proj-a", state=SessionState.WORK.value)
    s_b = _seed_session(engine, fake_port, project="proj-b", state=SessionState.WORK.value)

    initial_access = _project_access(user_id="proj-admin-retry", projects=("proj-a", "proj-b"))
    op = bulk_repo.create_operation(
        actor_user_id=initial_access.user_id,
        action="revoke",
        scope="selected",
        eligible_count=2,
        ineligible_count=0,
        items=[
            {
                "session_id": s_a.id,
                "eligible": True,
                "outcome": BulkItemOutcome.FAILED,
                "reason": "actor_delete_failed",
                "retryable": True,
            },
            {
                "session_id": s_b.id,
                "eligible": True,
                "outcome": BulkItemOutcome.FAILED,
                "reason": "actor_delete_failed",
                "retryable": True,
            },
        ],
    )
    assert bulk_repo.claim_execution(op.id, initial_access.user_id) is True
    assert bulk_repo.finish_execution(op.id) is True

    # Caller loses access to proj-b before retrying.
    reduced_access = _project_access(user_id="proj-admin-retry", projects=("proj-a",))
    retried = await actions.retry_bulk(reduced_access, operation_id=op.id)

    # Scoped response shows only proj-a's completed item.
    assert retried.counts.completed == 1
    assert retried.counts.failed == 0
    assert retried.counts.skipped == 0
    assert [item.session_id for item in retried.results] == [s_a.id]
    assert repo.get(s_a.id).revoked is True

    # Out-of-scope proj-b item and session must remain completely untouched.
    all_items, _ = bulk_repo.list_items(op.id, page=0, per_page=10)
    by_id = {item.session_id: item for item in all_items}
    assert by_id[s_b.id].outcome == BulkItemOutcome.FAILED
    assert by_id[s_b.id].reason == "actor_delete_failed"
    assert by_id[s_b.id].retryable is True
    assert repo.get(s_b.id).revoked is False
