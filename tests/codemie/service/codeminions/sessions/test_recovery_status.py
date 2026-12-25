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

"""A lost-actor recovery stores ``recovery_snapshot_time`` / ``recovered_at`` and reports ``recovering`` then
``working`` (reason ``recovered``); a user restore reports ``waking`` and clears a stale recovery time."""

from __future__ import annotations

import pytest
from sqlmodel import SQLModel

from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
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
    SessionState,
    SnapshotReason,
    SnapshotRowState,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.sessions.events import make_status_recorder
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
from codemie.service.codeminions.sessions.snapshots import LostContext
from codemie.service.codeminions.sessions.user_kinds import status_of
from tests.codemie.service.codeminions.sessions.conftest import DrainingSnapshotEngine
from tests.codemie.service.codeminions.sessions.test_status_emission import statuses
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
    return CodeMinionsSessionRepository(
        engine=engine, recorder=make_status_recorder(CodeMinionsEventRepository(engine=engine))
    )


@pytest.fixture
def service(repo, fake_runtime, fake_host):
    return CodeMinionsSessionService(repo, fake_runtime, fake_host)


@pytest.fixture
def snapshots(repo, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host)


def view_status(repo, session_id: str) -> str:
    """The user view's status: ``status_of`` over the stored row."""
    row = repo.get(session_id)
    return status_of(row.state, row.recovery_snapshot_time, row.recovered_at)


async def _in_work(service, repo, snapshots) -> str:
    view = await service.start(USER, StartRequest("task", {"k": "v"}, template="tpl-a"))
    await snapshots.setup_done(view.actor_name)
    await snapshots.checkpoint_done(view.actor_name)
    assert repo.get(view.id).state == SessionState.WORK
    repo.set_row_state(repo.latest_snapshot(view.id, reason=SnapshotReason.PHASE_SWITCH).id, SnapshotRowState.READY)
    return view.id


async def _recover(snapshots, repo, fake_port, session_id: str) -> None:
    binding = repo.open_binding(session_id)
    fake_port.actors.pop(binding.actor_name, None)
    await snapshots.actor_lost(session_id, LostContext(binding_id=binding.id))
    assert repo.get(session_id).state == SessionState.WORK


def reasons(engine, session_id: str) -> list[tuple[str, str | None]]:
    return [(event["status"], event.get("reason")) for event in statuses(engine, session_id)]


async def test_two_recoveries_each_report_recovering(service, repo, engine, snapshots, fake_port):
    session_id = await _in_work(service, repo, snapshots)
    source = repo.newest_restorable(session_id)

    await _recover(snapshots, repo, fake_port, session_id)
    first = repo.get(session_id)
    assert first.recovery_snapshot_time == source.taken_at
    assert first.recovered_at is not None
    assert first.resuming_since is not None
    assert view_status(repo, session_id) == "working"

    await _recover(snapshots, repo, fake_port, session_id)
    second = repo.get(session_id)
    assert second.recovered_at is not None
    assert second.resuming_since >= first.resuming_since

    events = statuses(engine, session_id)
    recovering = [event for event in events if event["status"] == "recovering"]
    assert len(recovering) == 2
    assert all(event["snapshot_time"] for event in recovering)
    recovered = [event for event in events if event["status"] == "working" and event.get("reason") == "recovered"]
    assert len(recovered) == 2
    assert "waking" not in [event["status"] for event in events]


async def test_recovering_is_the_view_status_while_resuming(service, repo, snapshots, fake_port):
    session_id = await _in_work(service, repo, snapshots)
    source = repo.newest_restorable(session_id)
    session = repo.get(session_id)

    assert repo.transition(
        session_id,
        session.version,
        [SessionState.WORK],
        SessionState.RESUMING,
        recovery_snapshot_time=source.taken_at,
        recovered_at=None,
    )

    assert view_status(repo, session_id) == "recovering"


async def test_user_restore_after_recovery_reports_waking(service, repo, engine, snapshots, fake_port):
    session_id = await _in_work(service, repo, snapshots)
    await _recover(snapshots, repo, fake_port, session_id)
    fake_port.actors.pop(repo.open_binding(session_id).actor_name)

    await service.restore(session_id)

    row = repo.get(session_id)
    assert row.state == SessionState.WORK
    assert row.recovery_snapshot_time is None
    assert [s for s in reasons(engine, session_id) if s[0] in ("waking", "recovering")] == [
        ("recovering", None),
        ("waking", None),
    ]
