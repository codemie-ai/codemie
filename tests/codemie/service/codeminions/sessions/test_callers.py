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

"""``caller_by_actor`` (the API EPMCDME-17376 codes against): a caller only for the session's current binding.

Runs under the autouse loop guard, so a DB read on the event loop would fail these.
"""

from __future__ import annotations

import contextvars
import threading
from datetime import timedelta
from uuid import uuid4
from unittest.mock import patch

import pytest
from sqlalchemy import event
from sqlmodel import Session, SQLModel

from codemie.core.thread_context import ContextExecutor
from codemie.core.tool_confirmation_policy import ToolCallPolicy
from codemie.repository.caller_snapshot import CallerRows, ProjectMembership
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
    utcnow,
)
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.rest_api.models.user_management import UserDB
from codemie.service.codeminions.sessions import callers
from codemie.service.codeminions.sessions.callers import (
    CallerSnapshot,
    SessionCaller,
    caller_by_actor,
    caller_snapshot_by_actor,
)
from codemie_tools.base.models import CredentialTypes
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

TABLES = [CodeMinionsSession.__table__, CodeMinionsSessionSnapshot.__table__, CodeMinionsBinding.__table__]


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def tag() -> str:
    """Unique per test: actor names are globally unique and the PostgreSQL run is shared by parallel workers."""
    return uuid4().hex[:12]


@pytest.fixture(autouse=True)
def repository(engine):
    with patch.object(callers, "_repository", lambda: CodeMinionsSessionRepository(engine=engine)):
        yield


def _session(engine, tag, **fields) -> CodeMinionsSession:
    row = CodeMinionsSession(user_id=f"u-{tag}", task="t", **fields, size="standard")
    with Session(engine) as db:
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def _binding(engine, session_id, name, uid="uid-1", **fields) -> CodeMinionsBinding:
    row = CodeMinionsBinding(session_id=session_id, actor_name=name, actor_uid=uid, **fields)
    with Session(engine) as db:
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


async def test_current_binding_gives_the_exact_caller(engine, tag):
    row = _session(
        engine,
        tag,
        project="proj",
        phase="work",
        state="work",
        setting_ids={"setup": ["s1"], "work": ["w1", "w2"]},
        public_hosts={"setup": ["npm"], "work": ["npm", "pip"]},
        revoked=True,
    )
    _binding(engine, row.id, f"actor-1-{tag}")

    assert await caller_by_actor(f"actor-1-{tag}", "uid-1") == SessionCaller(
        session_id=row.id,
        user_id=f"u-{tag}",
        project="proj",
        phase=SessionPhase.WORK,
        setting_ids={"setup": ("s1",), "work": ("w1", "w2")},
        revoked=True,
        state=SessionState.WORK,
        turn_id=row.current_turn_id,
        tool_call_policy=ToolCallPolicy.APPROVE_FOR_ME,
        public_hosts={"setup": ("npm",), "work": ("npm", "pip")},
    )


async def test_defaults_are_enums_and_empty_tuples(engine, tag):
    row = _session(engine, tag)
    _binding(engine, row.id, f"actor-1-{tag}")

    caller = await caller_by_actor(f"actor-1-{tag}", "uid-1")

    assert caller is not None
    assert isinstance(caller.phase, SessionPhase) and isinstance(caller.state, SessionState)
    assert caller.project is None and caller.revoked is False
    assert not hasattr(caller, "auto_approve")
    assert dict(caller.setting_ids) == {"setup": (), "work": ()}
    assert dict(caller.public_hosts) == {"setup": (), "work": ()}


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("auto_approve", ToolCallPolicy.AUTO_APPROVE),
        ("approve_for_me", ToolCallPolicy.APPROVE_FOR_ME),
        (None, ToolCallPolicy.ASK_FOR_APPROVAL),
        ("bogus", ToolCallPolicy.ASK_FOR_APPROVAL),
    ],
)
async def test_caller_resolves_the_stored_policy_strictly(stored, expected):
    row = CodeMinionsSession(user_id="u", task="t", tool_call_policy=stored, size="standard")

    assert callers._caller(row).tool_call_policy is expected


async def test_wrong_uid_null_uid_and_unknown_name_give_none(engine, tag):
    row = _session(engine, tag)
    _binding(engine, row.id, f"actor-1-{tag}")
    _binding(engine, row.id, f"actor-null-{tag}", uid=None, created_at=utcnow() + timedelta(seconds=1))

    assert (
        await caller_by_actor(f"actor-1-{tag}", "other") is None
    )  # the null-uid binding is now the current one anyway
    assert await caller_by_actor(f"actor-null-{tag}", "uid-1") is None
    assert await caller_by_actor(f"nobody-{tag}", "uid-1") is None


async def test_ended_binding_gives_none(engine, tag):
    row = _session(engine, tag)
    _binding(engine, row.id, f"actor-1-{tag}", ended_at=utcnow())

    assert await caller_by_actor(f"actor-1-{tag}", "uid-1") is None


async def test_old_binding_during_replace_gives_none_new_one_resolves(engine, tag):
    row = _session(engine, tag)
    _binding(engine, row.id, f"old-{tag}")
    _binding(engine, row.id, f"new-{tag}", uid="uid-2", created_at=utcnow() + timedelta(seconds=1))

    assert await caller_by_actor(f"old-{tag}", "uid-1") is None
    assert (await caller_by_actor(f"new-{tag}", "uid-2")).session_id == row.id
    # snapshot hooks still resolve the old actor: that is what binding_by_actor is for
    assert CodeMinionsSessionRepository(engine=engine).binding_by_actor(f"old-{tag}") is not None


async def test_two_calls_read_the_database_twice(engine, tag):
    row = _session(engine, tag)
    _binding(engine, row.id, f"actor-1-{tag}")
    selects: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def count(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement)

    await caller_by_actor(f"actor-1-{tag}", "uid-1")
    assert len(selects) == 1
    await caller_by_actor(f"actor-1-{tag}", "uid-1")
    assert len(selects) == 2


# --- caller_snapshot_by_actor: the gateway's one read, mapped (the SELECT itself is PostgreSQL-only) ---------------


class _Rows:
    """A repository stand-in whose ``current_caller_snapshot`` returns ``rows`` and records each call."""

    def __init__(self, rows: CallerRows | None) -> None:
        self.rows = rows
        self.calls: list[tuple[str, str]] = []

    def current_caller_snapshot(self, actor_name: str, actor_uid: str) -> CallerRows | None:
        self.calls.append((actor_name, actor_uid))
        return self.rows


def _setting(setting_id: str, token: str = "stored-secret") -> Settings:
    return Settings(
        id=setting_id,
        user_id="owner",
        project_name="proj",
        alias=setting_id,
        credential_type=CredentialTypes.GIT,
        credential_values=[
            CredentialValues(key="url", value="https://git.example.com"),
            CredentialValues(key="token", value=token),
        ],
        setting_type=SettingType.USER,
    )


def _user_row(**fields) -> UserDB:
    values = {"id": "owner", "username": "owner", "email": "owner@example.com", "is_active": True, **fields}
    return UserDB(**values)


def _rows(**fields) -> CallerRows:
    session = CodeMinionsSession(
        size="standard",
        id="s-1",
        user_id="owner",
        task="t",
        project="proj",
        phase="work",
        state="work",
        setting_ids={"setup": ["setup-1"], "work": ["w1", "w2"]},
        public_hosts={"setup": [], "work": ["npm"]},
    )
    values = {
        "binding": CodeMinionsBinding(id="b-1", session_id="s-1", actor_name="actor", actor_uid="uid-1"),
        "session": session,
        "user": _user_row(),
        "has_user_row": True,
        "memberships": (
            ProjectMembership("proj", is_project_admin=True, is_default=False),
            ProjectMembership("other", is_project_admin=False, is_default=True),
        ),
        "settings": (_setting("w1"), _setting("w2")),
        **fields,
    }
    return CallerRows(**values)


@pytest.fixture
def snapshot_rows():
    """Patch the repository with a stand-in; the test sets ``.rows``."""
    stand_in = _Rows(None)
    with patch.object(callers, "_repository", lambda: stand_in):
        yield stand_in


async def test_snapshot_maps_the_caller_the_active_owner_and_the_phase_settings(snapshot_rows):
    snapshot_rows.rows = _rows()

    snapshot = await caller_snapshot_by_actor("actor", "uid-1")

    assert isinstance(snapshot, CallerSnapshot)
    assert snapshot_rows.calls == [("actor", "uid-1")]
    assert snapshot.binding_id == "b-1"
    assert snapshot.caller == SessionCaller(
        session_id="s-1",
        user_id="owner",
        project="proj",
        phase=SessionPhase.WORK,
        setting_ids={"setup": ("setup-1",), "work": ("w1", "w2")},
        revoked=False,
        state=SessionState.WORK,
        turn_id=snapshot_rows.rows.session.current_turn_id,
        tool_call_policy=ToolCallPolicy.APPROVE_FOR_ME,
        public_hosts={"setup": (), "work": ("npm",)},
    )
    assert snapshot.has_user_row is True
    assert snapshot.user is not None
    assert snapshot.user.id == "owner"
    assert snapshot.user.project_names == ["proj", "other"]
    assert snapshot.user.admin_project_names == ["proj"]
    assert snapshot.user.knowledge_bases == []  # never read on the gateway path: Ability READ on settings needs none
    assert list(snapshot.settings) == ["w1", "w2"]
    assert snapshot.settings["w1"].credential("token") == "stored-secret"


async def test_snapshot_of_an_inactive_owner_has_no_user_but_a_row(snapshot_rows):
    snapshot_rows.rows = _rows(user=None, has_user_row=True)

    snapshot = await caller_snapshot_by_actor("actor", "uid-1")

    assert snapshot.user is None and snapshot.has_user_row is True


async def test_snapshot_of_an_unknown_actor_is_none(snapshot_rows):
    assert await caller_snapshot_by_actor("nobody", "uid-1") is None


async def test_snapshot_is_read_on_every_call(snapshot_rows):
    snapshot_rows.rows = _rows()

    await caller_snapshot_by_actor("actor", "uid-1")
    await caller_snapshot_by_actor("actor", "uid-1")

    assert len(snapshot_rows.calls) == 2


async def test_snapshot_with_an_executor_is_read_on_its_thread_with_the_callers_context(snapshot_rows):
    marker: contextvars.ContextVar[str] = contextvars.ContextVar("marker", default="unset")
    seen: list[tuple[str, str]] = []

    def read(actor_name: str, actor_uid: str) -> CallerRows:
        seen.append((threading.current_thread().name, marker.get()))
        return _rows()

    snapshot_rows.current_caller_snapshot = read
    marker.set("caller")

    with ContextExecutor(max_workers=1, thread_name_prefix="own-db", keep_time=True) as executor:
        snapshot = await caller_snapshot_by_actor("actor", "uid-1", executor=executor)

    assert snapshot is not None and snapshot.binding_id == "b-1"
    [(thread, value)] = seen
    assert thread.startswith("own-db")
    assert value == "caller"


async def test_snapshot_repr_never_shows_a_credential_value(snapshot_rows):
    snapshot_rows.rows = _rows(settings=(_setting("w1", token="do-not-print"),))

    snapshot = await caller_snapshot_by_actor("actor", "uid-1")

    assert "do-not-print" not in repr(snapshot)
    assert "do-not-print" not in repr(snapshot_rows.rows)
