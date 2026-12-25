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

"""``stop_background=True`` across all stop paths, Clear interrupts, and busy checkpoint retries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel

from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_quota_repository import add_usage
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsOwnerLease,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SnapshotReason,
    SnapshotRowState,
    utcnow,
)
from codemie.rest_api.models.codeminions_quota import (
    CodeMinionsComputeUsage,
    CodeMinionsPendingAnswer,
    CodeMinionsQuotaNotice,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.channel.outbox import (
    INTERRUPT_KIND,
    OWED_INTERRUPT_PAYLOAD,
    control_message_id,
)
from codemie.service.codeminions.quota.policy import limits_for, period_start
from codemie.service.codeminions.sessions.events import make_status_recorder
from codemie.service.codeminions.sessions.messages import SessionMessages
from codemie.service.codeminions.sessions.service import (
    STOP_REASON_ADMIN,
    STOP_REASON_USER,
    CodeMinionsSessionService,
    StartRequest,
)
from codemie.service.codeminions.sessions.user_kinds import LIMIT_REASON
from tests.codemie.service.codeminions.sessions.conftest import (
    DrainingSnapshotEngine,
    fake_host,
    fake_port,
    fake_runtime,
    outbox_rows,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine

__all__ = ["fake_host", "fake_port", "fake_runtime"]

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
    CodeMinionsComputeUsage.__table__,
    CodeMinionsQuotaNotice.__table__,
    CodeMinionsPendingAnswer.__table__,
]
USER = User(id="u1", username="u1")
FLAG = "codemie.configs.customer_config.CustomerConfig.is_feature_enabled"
QUIET = 30
PROJECT = "p"
LIMITS = limits_for(PROJECT)
MONTH = period_start(datetime.now(UTC))


@pytest.fixture(autouse=True)
def flag_on():
    with patch(FLAG, return_value=True) as flag:
        yield flag


@pytest.fixture
def engine():
    eng = constrained_sqlite_engine()
    SQLModel.metadata.create_all(eng, tables=TABLES)
    yield eng
    eng.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(
        engine=engine, recorder=make_status_recorder(CodeMinionsEventRepository(engine=engine))
    )


@pytest.fixture
def snapshots(repo, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host)


@pytest.fixture
def service(repo, fake_runtime, fake_host, snapshots):
    svc = CodeMinionsSessionService(repo, fake_runtime, fake_host, snapshots)
    snapshots.honour_stops_with(svc.honour_stop_intent)
    return svc


async def _in_work(service, repo, snapshots, engine, *, user: User = USER) -> tuple[str, str]:
    request = StartRequest("task", {"k": "v"}, template="tpl-a", project=PROJECT)
    view = await service.start(user, request)
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    row = repo.latest_snapshot(view.id, reason=SnapshotReason.PHASE_SWITCH)
    repo.set_row_state(row.id, SnapshotRowState.READY)
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSession)
            .where(CodeMinionsSession.id == view.id)
            .values(state_since=utcnow() - timedelta(seconds=QUIET))
        )
        db.commit()
    return view.id, view.actor_name


def _event(engine, session_id: str, kind: str) -> None:
    events = CodeMinionsEventRepository(engine=engine)
    with events.unit_of_work() as db:
        row = events.insert_gateway_event_in(db, session_id, kind, {}, "2026-01-01T00:00:00Z")
        db.commit()
    with Session(engine) as db:
        db.exec(
            update(CodeMinionsSessionEvent)
            .where(CodeMinionsSessionEvent.id == row.id)
            .values(stored_at=utcnow() - timedelta(seconds=QUIET))
        )
        db.commit()


def _use(engine, seconds: float) -> None:
    with Session(engine) as db:
        add_usage(db, PROJECT, "u1", MONTH, "standard", seconds)
        db.commit()


@pytest.mark.asyncio
async def test_stop_background_on_all_stop_paths_clear_and_retry(service, repo, snapshots, engine):
    # 1. Clear's OWED_INTERRUPT_PAYLOAD carries stop_background=True + stop_reason="session_stopped";
    #    SessionMessages.send_interrupt defaults to turn-only (stop_background=False) unless explicitly requested.
    assert OWED_INTERRUPT_PAYLOAD == {
        "drop_approvals": True,
        "stop_background": True,
        "stop_reason": "session_stopped",
    }
    host = MagicMock()
    host.send_unrecorded = AsyncMock()
    messages = SessionMessages(MagicMock(), MagicMock(), MagicMock(), host)
    clear_sid = uuid4()
    await messages.send_interrupt(str(clear_sid))
    host.send_unrecorded.assert_awaited_once_with(clear_sid, INTERRUPT_KIND, {})
    host.send_unrecorded.reset_mock()
    await messages.send_interrupt(str(clear_sid), stop_background=True, stop_reason="session_stopped")
    host.send_unrecorded.assert_awaited_once_with(
        clear_sid, INTERRUPT_KIND, {"stop_background": True, "stop_reason": "session_stopped"}
    )

    # 2. Explicit user stop -> interrupt & checkpoint both carry stop_background=True + stop_reason="session_stopped"
    user_sid, user_actor = await _in_work(service, repo, snapshots, engine)
    await service.stop(user_sid, STOP_REASON_USER)
    user_stop_row = repo.get(user_sid).snapshot_in_progress
    assert [r.payload for r in outbox_rows(engine, user_sid, kind=INTERRUPT_KIND)] == [
        {"stop_background": True, "stop_reason": "session_stopped"}
    ]
    user_cps = [r for r in outbox_rows(engine, user_sid, kind="session.checkpoint") if r.snapshot_id == user_stop_row]
    assert [r.payload for r in user_cps] == [
        {"reason": SnapshotReason.STOP.value, "stop_background": True, "stop_reason": "session_stopped"}
    ]

    # 3. Busy retry of explicit stop -> retried interrupt & checkpoint propagate stop_background & stop_reason
    await snapshots.checkpoint_busy(user_actor, control_message_id(user_stop_row))
    await snapshots.drain()
    retried_interrupts = outbox_rows(engine, user_sid, kind=INTERRUPT_KIND)
    assert len(retried_interrupts) == 2
    assert all(r.payload == {"stop_background": True, "stop_reason": "session_stopped"} for r in retried_interrupts)
    retried_cps = [
        r for r in outbox_rows(engine, user_sid, kind="session.checkpoint") if r.snapshot_id == user_stop_row
    ]
    assert len(retried_cps) == 2
    assert all(
        r.payload == {"reason": SnapshotReason.STOP.value, "stop_background": True, "stop_reason": "session_stopped"}
        for r in retried_cps
    )

    # 4. Explicit admin stop -> interrupt & checkpoint both carry stop_background=True + stop_reason="session_stopped"
    admin_sid, _ = await _in_work(service, repo, snapshots, engine)
    await service.stop(admin_sid, STOP_REASON_ADMIN)
    admin_stop_row = repo.get(admin_sid).snapshot_in_progress
    assert [r.payload for r in outbox_rows(engine, admin_sid, kind=INTERRUPT_KIND)] == [
        {"stop_background": True, "stop_reason": "session_stopped"}
    ]
    admin_cps = [
        r for r in outbox_rows(engine, admin_sid, kind="session.checkpoint") if r.snapshot_id == admin_stop_row
    ]
    assert [r.payload for r in admin_cps] == [
        {"reason": SnapshotReason.STOP.value, "stop_background": True, "stop_reason": "session_stopped"}
    ]

    # 5. Limit STOP_QUIET -> no interrupt, checkpoint carries stop_background=True + stop_reason="quota_limit"
    quiet_sid, _ = await _in_work(service, repo, snapshots, engine, user=User(id="u2", username="u2"))
    bg_sid, _ = await _in_work(service, repo, snapshots, engine, user=User(id="u3", username="u3"))
    _event(engine, quiet_sid, "agent.turn_end")
    _use(engine, LIMITS.project_compute_seconds)
    assert repo.request_stop(quiet_sid, LIMIT_REASON, limit_scope="project")
    await service.honour_stop_intent(quiet_sid)
    quiet_stop_row = repo.get(quiet_sid).snapshot_in_progress
    assert outbox_rows(engine, quiet_sid, kind=INTERRUPT_KIND) == []
    quiet_cps = [
        r for r in outbox_rows(engine, quiet_sid, kind="session.checkpoint") if r.snapshot_id == quiet_stop_row
    ]
    assert [r.payload for r in quiet_cps] == [
        {"reason": SnapshotReason.STOP.value, "stop_background": True, "stop_reason": "quota_limit"}
    ]

    # 6. Limit STOP_INTERRUPT (active background task) -> interrupt & checkpoint both carry stop_reason="quota_limit"
    _event(engine, bg_sid, "agent.turn_end")
    with Session(engine) as db:
        pos = db.get(CodeMinionsChannelPosition, bg_sid)
        if pos is None:
            db.add(
                CodeMinionsChannelPosition(session_id=bg_sid, generation=1, stream="events", stored_seq=0, acked_seq=0)
            )
        db.add(
            CodeMinionsBackgroundTask(
                session_id=bg_sid, generation=1, task_id="bg-1", task_kind="monitor", status="running"
            )
        )
        db.commit()
    assert repo.request_stop(bg_sid, LIMIT_REASON, limit_scope="project")
    await service.honour_stop_intent(bg_sid)
    bg_stop_row = repo.get(bg_sid).snapshot_in_progress
    assert [r.payload for r in outbox_rows(engine, bg_sid, kind=INTERRUPT_KIND)] == [
        {"stop_background": True, "stop_reason": "quota_limit"}
    ]
    bg_cps = [r for r in outbox_rows(engine, bg_sid, kind="session.checkpoint") if r.snapshot_id == bg_stop_row]
    assert [r.payload for r in bg_cps] == [
        {"reason": SnapshotReason.STOP.value, "stop_background": True, "stop_reason": "quota_limit"}
    ]

    # 7. retry_checkpoint derives stop_background=True & stop_reason from first.payload even when kwarg is omitted
    bg_step_msg = repo.get(bg_sid).step_message_id
    retry_msg = repo.retry_checkpoint(bg_sid, bg_stop_row, bg_step_msg, utcnow() - timedelta(minutes=5), interrupt=True)
    assert retry_msg is not None
    bg_retry_interrupts = outbox_rows(engine, bg_sid, kind=INTERRUPT_KIND)
    assert len(bg_retry_interrupts) == 2
    assert all(r.payload == {"stop_background": True, "stop_reason": "quota_limit"} for r in bg_retry_interrupts)
