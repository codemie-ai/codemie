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

"""Tests for status SQL predicates, admin Pydantic models, and O(1) batched admin queries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlmodel import Session, SQLModel, select

from codemie.configs import config
from codemie.core.models import Application
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
)
from codemie.rest_api.models.codeminions_admin import (
    AdminSessionItem,
    BulkOperationResponse,
    BulkPreviewRequest,
)
from codemie.rest_api.models.user_management import UserDB
from codemie.rest_api.security.codeminions_admin_access import AdminAccessContext
from codemie.service.codeminions.sessions.admin_queries import AdminQueryService
from codemie.service.codeminions.sessions.user_kinds import (
    ADMIN_STATUS_VALUES,
    status_of,
    status_sql_predicate,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [
    UserDB.__table__,
    Application.__table__,
    Assistant.__table__,
    CodeMinionsSession.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsSessionSnapshot.__table__,
]

FORBIDDEN_SESSION_FIELDS = {
    "task",
    "configuration",
    "configuration_version",
    "setting_ids",
    "public_hosts",
    "tool_call_policy",
}


@pytest.fixture(autouse=True)
def _pin_dev_env(monkeypatch):
    monkeypatch.setattr(config, "ENV", "dev")


@pytest.fixture()
def engine():
    eng = constrained_sqlite_engine()
    # SQLite does not support PG GIN trigram or expression indexes; create the tables cleanly.
    with eng.begin() as conn:
        conn.execute(text("PRAGMA foreign_keys=OFF"))
    # Create only the minimal tables needed, stripping PG-only indexes from Application/Assistant if needed.
    _create_tables_for_sqlite(eng)
    with eng.begin() as conn:
        conn.execute(text("PRAGMA foreign_keys=ON"))
    yield eng
    eng.dispose()


def _create_tables_for_sqlite(eng) -> None:
    """Create the 6 tables on SQLite, skipping PostgreSQL-only GIN / partial-expression indexes."""
    # CodeMinions tables and UserDB create cleanly directly.
    SQLModel.metadata.create_all(
        eng,
        tables=[
            UserDB.__table__,
            CodeMinionsSession.__table__,
            CodeMinionsBinding.__table__,
            CodeMinionsSessionSnapshot.__table__,
        ],
    )
    # Application has PG GIN trigram index and cost_centers FK; Assistant has marketplace PG indexes.
    with eng.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE applications (
                    id VARCHAR PRIMARY KEY,
                    name VARCHAR NOT NULL,
                    project_instance_id VARCHAR NOT NULL,
                    display_name VARCHAR,
                    description VARCHAR,
                    git_repos JSON,
                    project_type VARCHAR NOT NULL DEFAULT 'shared',
                    created_by VARCHAR,
                    cost_center_id VARCHAR,
                    deleted_at DATETIME,
                    chargeback_enabled BOOLEAN NOT NULL DEFAULT 0,
                    cli_analytics_enabled BOOLEAN NOT NULL DEFAULT 0,
                    chargeback_attribution VARCHAR NOT NULL DEFAULT 'project',
                    allowed_models JSON,
                    default_model VARCHAR,
                    date DATETIME,
                    update_date DATETIME,
                    owner VARCHAR
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE assistants (
                    id VARCHAR PRIMARY KEY,
                    name VARCHAR NOT NULL,
                    description VARCHAR NOT NULL DEFAULT '',
                    system_prompt VARCHAR NOT NULL DEFAULT '',
                    project VARCHAR NOT NULL DEFAULT 'demo',
                    date DATETIME,
                    update_date DATETIME,
                    owner VARCHAR
                )
                """
            )
        )


def _global_admin(*, feature_enabled: bool = True) -> AdminAccessContext:
    return AdminAccessContext(
        user_id="admin-1",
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


def _auditor(*, feature_enabled: bool = True) -> AdminAccessContext:
    return AdminAccessContext(
        user_id="auditor-1",
        is_global=False,
        is_auditor=True,
        admin_projects=frozenset(),
        read_scope="global",
        write_scope="none",
        can_read=True,
        can_write=False,
        can_bulk_all=False,
        can_view_unassigned=True,
        can_manage_unassigned=False,
        feature_enabled=feature_enabled,
    )


def _hybrid(admin_projects: set[str], *, feature_enabled: bool = True) -> AdminAccessContext:
    return AdminAccessContext(
        user_id="hybrid-1",
        is_global=False,
        is_auditor=True,
        admin_projects=frozenset(admin_projects),
        read_scope="global",
        write_scope="project",
        can_read=True,
        can_write=True,
        can_bulk_all=False,
        can_view_unassigned=True,
        can_manage_unassigned=False,
        feature_enabled=feature_enabled,
    )


def _project_admin(admin_projects: set[str], *, feature_enabled: bool = True) -> AdminAccessContext:
    return AdminAccessContext(
        user_id="padmin-1",
        is_global=False,
        is_auditor=False,
        admin_projects=frozenset(admin_projects),
        read_scope="project",
        write_scope="project",
        can_read=True,
        can_write=True,
        can_bulk_all=False,
        can_view_unassigned=False,
        can_manage_unassigned=False,
        feature_enabled=feature_enabled,
    )


def _seed_user(
    db: Session,
    user_id: str,
    *,
    name: str | None = None,
    email: str | None = None,
    deleted_at: datetime | None = None,
) -> None:
    db.add(
        UserDB(
            id=user_id,
            username=user_id,
            email=email or f"{user_id}@example.com",
            name=name,
            deleted_at=deleted_at,
        )
    )


def _seed_app(
    db: Session,
    name: str,
    *,
    display_name: str | None = None,
    deleted_at: datetime | None = None,
) -> None:
    db.execute(
        text(
            """
            INSERT INTO applications (id, name, project_instance_id, display_name, deleted_at)
            VALUES (:id, :name, :pid, :display_name, :deleted_at)
            """
        ),
        {
            "id": name,
            "name": name,
            "pid": str(uuid4()),
            "display_name": display_name,
            "deleted_at": deleted_at,
        },
    )


def _seed_assistant(db: Session, assistant_id: str, name: str, project: str = "proj-a") -> None:
    db.execute(
        text(
            """
            INSERT INTO assistants (id, name, description, system_prompt, project)
            VALUES (:id, :name, '', '', :project)
            """
        ),
        {"id": assistant_id, "name": name, "project": project},
    )


def _seed_session(
    db: Session,
    session_id: str,
    *,
    user_id: str = "u-alice",
    project: str | None = "proj-a",
    assistant_id: str | None = "asst-1",
    state: str = SessionState.WORK.value,
    phase: str | None = None,
    revoked: bool = False,
    revoked_at: datetime | None = None,
    stop_reason: str | None = None,
    recovery_snapshot_time: datetime | None = None,
    recovered_at: datetime | None = None,
    continue_until: datetime | None = None,
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
    snapshot_in_progress: str | None = None,
) -> CodeMinionsSession:
    if phase is None:
        phase = SessionPhase.SETUP.value if state == SessionState.STARTING.value else SessionPhase.WORK.value
    now = datetime(2026, 6, 1, 12, 0, 0)
    row = CodeMinionsSession(
        id=session_id,
        user_id=user_id,
        task="sensitive-task-prompt",
        configuration={"secret": "do-not-leak"},
        state=state,
        phase=phase,
        revoked=revoked,
        revoked_at=revoked_at,
        stop_reason=stop_reason,
        recovery_snapshot_time=recovery_snapshot_time,
        recovered_at=recovered_at,
        continue_until=continue_until,
        project=project,
        assistant_id=assistant_id,
        created_at=created_at or now,
        updated_at=updated_at or now,
        state_since=created_at or now,
        size="standard",
        snapshot_in_progress=snapshot_in_progress,
    )
    db.add(row)
    db.flush()
    return row


def _seed_binding(db: Session, session_id: str, actor_name: str, *, ended_at: datetime | None = None) -> None:
    db.add(CodeMinionsBinding(session_id=session_id, actor_name=actor_name, ended_at=ended_at))


def _seed_snapshot(
    db: Session,
    snapshot_id: str,
    session_id: str,
    *,
    tag_name: str | None = None,
    state: str = SnapshotRowState.READY.value,
    reason: str = SnapshotReason.STOP.value,
    taken_at: datetime | None = None,
    uid: str | None = "snap-uid-1",
    template_name: str | None = "tpl-1",
) -> CodeMinionsSessionSnapshot:
    row = CodeMinionsSessionSnapshot(
        id=snapshot_id,
        session_id=session_id,
        tag_name=tag_name or f"tag-{snapshot_id}",
        state=state,
        reason=reason,
        taken_at=taken_at or datetime(2026, 6, 1, 12, 30, 0),
        uid=uid,
        template_name=template_name,
    )
    db.add(row)
    db.flush()
    return row


# ---------------------------------------------------------------------------
# 1. status_sql_predicate tests (all 9 statuses + waking/recovering + revoked)
# ---------------------------------------------------------------------------


def test_admin_status_values_contains_exact_nine_statuses():
    assert set(ADMIN_STATUS_VALUES) == {
        "starting",
        "working",
        "falling_asleep",
        "sleeping",
        "waking",
        "recovering",
        "stopping",
        "stopped",
        "failed",
    }
    assert len(ADMIN_STATUS_VALUES) == 9


def test_status_sql_predicate_rejects_unknown_status():
    with pytest.raises(ValueError, match="Unknown"):
        status_sql_predicate("not_a_status")


def test_status_sql_predicate_matches_status_of_for_all_nine_values_and_revoked(engine):
    t1 = datetime(2026, 6, 1, 10, 0, 0)
    t2 = datetime(2026, 6, 1, 10, 5, 0)
    cases = [
        ("s-starting", SessionState.STARTING.value, None, None, False),
        ("s-working", SessionState.WORK.value, None, None, False),
        ("s-working-revoked", SessionState.WORK.value, None, None, True),
        ("s-falling-asleep", SessionState.SUSPENDING.value, None, None, False),
        ("s-sleeping", SessionState.SUSPENDED.value, None, None, False),
        ("s-waking-plain", SessionState.RESUMING.value, None, None, False),
        ("s-waking-after-prior-recovery", SessionState.RESUMING.value, t1, t2, False),
        ("s-waking-revoked", SessionState.RESUMING.value, None, None, True),
        ("s-recovering", SessionState.RESUMING.value, t1, None, False),
        ("s-recovering-revoked", SessionState.RESUMING.value, t1, None, True),
        ("s-stopping", SessionState.STOPPING.value, None, None, False),
        ("s-stopped", SessionState.STOPPED.value, None, None, False),
        ("s-stopped-revoked", SessionState.STOPPED.value, None, None, True),
        ("s-failed", SessionState.FAILED.value, None, None, False),
    ]
    with Session(engine) as db:
        for sid, state, rec_snap, rec_at, revoked in cases:
            _seed_session(
                db,
                sid,
                state=state,
                recovery_snapshot_time=rec_snap,
                recovered_at=rec_at,
                revoked=revoked,
                revoked_at=t2 if revoked else None,
            )
        db.commit()

        all_rows = list(db.exec(select(CodeMinionsSession)).all())
        for status_name in ADMIN_STATUS_VALUES:
            expected_ids = {
                row.id
                for row in all_rows
                if status_of(row.state, row.recovery_snapshot_time, row.recovered_at) == status_name
            }
            matched_ids = set(db.exec(select(CodeMinionsSession.id).where(status_sql_predicate(status_name))).all())
            assert matched_ids == expected_ids, f"Mismatch for status={status_name}"
            assert len(matched_ids) >= 1


# ---------------------------------------------------------------------------
# 2. O(1) SQL query count tests
# ---------------------------------------------------------------------------


def test_list_sessions_executes_o1_sql_queries_regardless_of_page_size(engine):
    with Session(engine) as db:
        _seed_app(db, "proj-a", display_name="Project A")
        _seed_app(db, "proj-b", display_name="Project B")
        _seed_assistant(db, "asst-1", "Minion One", "proj-a")
        _seed_assistant(db, "asst-2", "Minion Two", "proj-b")
        for i in range(15):
            uid = f"u-{i}"
            _seed_user(db, uid, name=f"User {i}", email=f"user{i}@example.com")
            sid = f"sess-{i:02d}"
            _seed_session(
                db,
                sid,
                user_id=uid,
                project="proj-a" if i % 2 == 0 else "proj-b",
                assistant_id="asst-1" if i % 2 == 0 else "asst-2",
                created_at=datetime(2026, 6, 1, 12, i, 0),
            )
            _seed_binding(db, sid, f"actor-{i}")
            _seed_snapshot(db, f"snap-{i}-old", sid, taken_at=datetime(2026, 6, 1, 12, i, 10))
            _seed_snapshot(db, f"snap-{i}-new", sid, taken_at=datetime(2026, 6, 1, 12, i, 20))
        db.commit()

    service = AdminQueryService(engine)
    admin = _global_admin()

    def _count_queries(per_page: int) -> tuple[int, int]:
        queries: list[str] = []

        def _listener(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
            queries.append(statement)

        event.listen(engine, "before_cursor_execute", _listener)
        try:
            res = service.list_sessions(admin, page=0, per_page=per_page)
        finally:
            event.remove(engine, "before_cursor_execute", _listener)
        return len(queries), len(res.items)

    q_small, n_small = _count_queries(2)
    q_large, n_large = _count_queries(15)
    assert n_small == 2
    assert n_large == 15
    assert q_small == q_large
    assert q_large <= 8


def test_list_snapshots_executes_o1_sql_queries_regardless_of_page_size(engine):
    with Session(engine) as db:
        _seed_app(db, "proj-a", display_name="Project A")
        _seed_assistant(db, "asst-1", "Minion One", "proj-a")
        for i in range(12):
            uid = f"u-{i}"
            _seed_user(db, uid, name=f"User {i}")
            sid = f"sess-{i:02d}"
            _seed_session(db, sid, user_id=uid, project="proj-a", assistant_id="asst-1")
            _seed_snapshot(db, f"snap-{i:02d}", sid, taken_at=datetime(2026, 6, 1, 12, i, 0))
        db.commit()

    service = AdminQueryService(engine)
    admin = _global_admin()

    def _count_queries(per_page: int) -> tuple[int, int]:
        queries: list[str] = []

        def _listener(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
            queries.append(statement)

        event.listen(engine, "before_cursor_execute", _listener)
        try:
            res = service.list_snapshots(admin, page=0, per_page=per_page)
        finally:
            event.remove(engine, "before_cursor_execute", _listener)
        return len(queries), len(res.items)

    q_small, n_small = _count_queries(2)
    q_large, n_large = _count_queries(12)
    assert n_small == 2
    assert n_large == 12
    assert q_small == q_large
    assert q_large <= 6


# ---------------------------------------------------------------------------
# 3. Filtering, pagination, ordering, blank project, initiator pre-paging
# ---------------------------------------------------------------------------


def test_list_sessions_filters_and_pre_paging_initiator(engine):
    with Session(engine) as db:
        _seed_app(db, "proj-a", display_name="Alpha")
        _seed_app(db, "proj-b", display_name="Beta")
        _seed_assistant(db, "asst-1", "Alpha Minion", "proj-a")
        _seed_assistant(db, "asst-2", "Beta Minion", "proj-b")
        _seed_user(db, "u-alice", name="Alice Wonder", email="alice.wonder@corp.example")
        _seed_user(db, "u-bob", name="Bob Builder", email="bob@corp.example")

        _seed_session(
            db,
            "s-1",
            user_id="u-alice",
            project="proj-a",
            assistant_id="asst-1",
            state=SessionState.WORK.value,
            created_at=datetime(2026, 6, 1, 10, 0, 0),
        )
        _seed_session(
            db,
            "s-2",
            user_id="u-alice",
            project="proj-b",
            assistant_id="asst-2",
            state=SessionState.STOPPED.value,
            revoked=True,
            revoked_at=datetime(2026, 6, 1, 11, 30, 0),
            created_at=datetime(2026, 6, 1, 11, 0, 0),
        )
        _seed_session(
            db,
            "s-3",
            user_id="u-bob",
            project=None,
            assistant_id="asst-1",
            state=SessionState.RESUMING.value,
            recovery_snapshot_time=datetime(2026, 6, 1, 11, 50, 0),
            recovered_at=None,
            created_at=datetime(2026, 6, 1, 12, 0, 0),
        )
        _seed_session(
            db,
            "s-4",
            user_id="u-alice",
            project="proj-a",
            assistant_id="asst-1",
            state=SessionState.WORK.value,
            created_at=datetime(2026, 6, 1, 13, 0, 0),
        )
        db.commit()

    service = AdminQueryService(engine)
    admin = _global_admin()

    # Blank project ("", "   ") is ignored and does NOT match project IS NULL
    res_blank = service.list_sessions(admin, project="")
    assert res_blank.total == 4
    assert [item.id for item in res_blank.items] == ["s-4", "s-3", "s-2", "s-1"]

    res_ws = service.list_sessions(admin, project="   ")
    assert res_ws.total == 4

    # Whitespace-padded project trims properly
    res_trimmed = service.list_sessions(admin, project="  proj-a  ")
    assert [item.id for item in res_trimmed.items] == ["s-4", "s-1"]

    # Unassigned filter
    res_unassigned = service.list_sessions(admin, unassigned=True)
    assert [item.id for item in res_unassigned.items] == ["s-3"]

    res_assigned = service.list_sessions(admin, unassigned=False)
    assert [item.id for item in res_assigned.items] == ["s-4", "s-2", "s-1"]

    # Project Admin cannot view unassigned or unauthorized project
    padmin = _project_admin({"proj-a"})
    assert service.list_sessions(padmin, unassigned=True).total == 0
    assert service.list_sessions(padmin, project="proj-b").total == 0
    assert [item.id for item in service.list_sessions(padmin).items] == ["s-4", "s-1"]

    # Initiator substring pre-paging: 3 Alice sessions across page=0,1 with per_page=2
    page0 = service.list_sessions(admin, initiator="WONDER", page=0, per_page=2)
    assert page0.total == 3
    assert page0.total_pages == 2
    assert [item.id for item in page0.items] == ["s-4", "s-2"]

    page1 = service.list_sessions(admin, initiator="WONDER", page=1, per_page=2)
    assert page1.total == 3
    assert [item.id for item in page1.items] == ["s-1"]

    # Initiator exact user_id match
    res_uid = service.list_sessions(admin, initiator="u-bob")
    assert [item.id for item in res_uid.items] == ["s-3"]

    # LIKE wildcard escaping: "%" should not match everything
    assert service.list_sessions(admin, initiator="%").total == 0

    # Statuses, revoked, codeminion, session_id, started_from/started_to (aware timezone conversion)
    assert [item.id for item in service.list_sessions(admin, statuses=["recovering"]).items] == ["s-3"]
    assert [item.id for item in service.list_sessions(admin, revoked=True).items] == ["s-2"]
    assert [item.id for item in service.list_sessions(admin, codeminion="asst-2").items] == ["s-2"]
    assert [item.id for item in service.list_sessions(admin, session_id="s-1").items] == ["s-1"]

    # 11:00 UTC == 13:00+02:00; 12:00 UTC inclusive
    tz_plus_2 = timezone(timedelta(hours=2))
    res_window = service.list_sessions(
        admin,
        started_from=datetime(2026, 6, 1, 13, 0, 0, tzinfo=tz_plus_2),
        started_to=datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC),
    )
    assert [item.id for item in res_window.items] == ["s-3", "s-2"]


# ---------------------------------------------------------------------------
# 4. Nullable deleted-ref names, omitted sensitive fields, UTC serialization
# ---------------------------------------------------------------------------


def test_deleted_references_return_none_and_sensitive_fields_omitted(engine):
    deleted_ts = datetime(2026, 5, 1, 0, 0, 0)
    with Session(engine) as db:
        _seed_app(db, "proj-deleted", display_name="Deleted Project", deleted_at=deleted_ts)
        _seed_user(db, "u-deleted", name="Ghost User", email="ghost@example.com", deleted_at=deleted_ts)
        _seed_session(
            db,
            "s-orphan",
            user_id="u-deleted",
            project="proj-deleted",
            assistant_id="asst-missing",
            state=SessionState.WORK.value,
            created_at=datetime(2026, 6, 1, 10, 0, 0),
            updated_at=datetime(2026, 6, 1, 10, 5, 0),
        )
        db.commit()

    service = AdminQueryService(engine)
    item = service.get_session(_global_admin(), "s-orphan")
    assert item is not None
    assert item.project == "proj-deleted"
    assert item.project_name is None
    assert item.assistant_id == "asst-missing"
    assert item.codeminion_name is None
    assert item.initiator_id == "u-deleted"
    assert item.initiator_name is None
    assert item.initiator_email is None

    # Naive UTC datetimes from DB serialize as UTC-aware ISO-8601
    assert item.created_at.tzinfo == UTC
    assert item.updated_at.tzinfo == UTC
    dumped = item.model_dump(mode="json")
    assert dumped["created_at"].endswith("Z") or dumped["created_at"].endswith("+00:00")

    # Sensitive fields strictly omitted from AdminSessionItem schema & output
    assert FORBIDDEN_SESSION_FIELDS.isdisjoint(AdminSessionItem.model_fields.keys())
    assert FORBIDDEN_SESSION_FIELDS.isdisjoint(dumped.keys())


# ---------------------------------------------------------------------------
# 5. Per-row action flags (shutdown_confirmed, can_stop, can_revoke) & get_session
# ---------------------------------------------------------------------------


def test_session_action_flags_and_get_session_scope(engine):
    future = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=2)
    past = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2)
    with Session(engine) as db:
        _seed_session(db, "s-work", project="proj-a", state=SessionState.WORK.value)
        _seed_session(db, "s-stopped-clean", project="proj-a", state=SessionState.STOPPED.value, continue_until=past)
        _seed_session(db, "s-stopped-future", project="proj-a", state=SessionState.STOPPED.value, continue_until=future)
        _seed_session(db, "s-stopped-binding", project="proj-a", state=SessionState.STOPPED.value)
        _seed_binding(db, "s-stopped-binding", "actor-still-open", ended_at=None)
        _seed_session(db, "s-revoked-live", project="proj-a", state=SessionState.WORK.value, revoked=True)
        _seed_session(db, "s-revoked-done", project="proj-a", state=SessionState.STOPPED.value, revoked=True)
        _seed_session(db, "s-other-proj", project="proj-b", state=SessionState.WORK.value)
        db.commit()

    service = AdminQueryService(engine)
    admin = _global_admin()

    by_id = {item.id: item for item in service.list_sessions(admin, per_page=50).items}

    assert (by_id["s-work"].shutdown_confirmed, by_id["s-work"].can_stop, by_id["s-work"].can_revoke) == (
        False,
        True,
        True,
    )
    assert (
        by_id["s-stopped-clean"].shutdown_confirmed,
        by_id["s-stopped-clean"].can_stop,
        by_id["s-stopped-clean"].can_revoke,
    ) == (True, False, False)
    assert (
        by_id["s-stopped-future"].shutdown_confirmed,
        by_id["s-stopped-future"].can_stop,
        by_id["s-stopped-future"].can_revoke,
    ) == (True, False, True)
    assert (
        by_id["s-stopped-binding"].shutdown_confirmed,
        by_id["s-stopped-binding"].can_stop,
        by_id["s-stopped-binding"].can_revoke,
    ) == (False, True, True)
    assert (
        by_id["s-revoked-live"].shutdown_confirmed,
        by_id["s-revoked-live"].can_stop,
        by_id["s-revoked-live"].can_revoke,
    ) == (False, False, True)
    assert (
        by_id["s-revoked-done"].shutdown_confirmed,
        by_id["s-revoked-done"].can_stop,
        by_id["s-revoked-done"].can_revoke,
    ) == (True, False, False)

    # Pure Auditor cannot stop or revoke anything
    auditor_item = service.get_session(_auditor(), "s-work")
    assert auditor_item is not None
    assert auditor_item.can_stop is False
    assert auditor_item.can_revoke is False

    # Hybrid can write in proj-a, read-only in proj-b
    hybrid = _hybrid({"proj-a"})
    h_a = service.get_session(hybrid, "s-work")
    h_b = service.get_session(hybrid, "s-other-proj")
    assert h_a is not None and h_a.can_stop is True and h_a.can_revoke is True
    assert h_b is not None and h_b.can_stop is False and h_b.can_revoke is False

    # Project Admin gets None for out-of-scope session and missing session
    padmin = _project_admin({"proj-a"})
    assert service.get_session(padmin, "s-other-proj") is None
    assert service.get_session(padmin, "does-not-exist") is None


# ---------------------------------------------------------------------------
# 6. Read-scoped get_access (Global, Auditor, Hybrid, Project Admin)
# ---------------------------------------------------------------------------


def test_get_access_read_scoped_projects_and_codeminions(engine):
    with Session(engine) as db:
        _seed_app(db, "proj-a", display_name="Project A")
        _seed_app(db, "proj-b", display_name="Project B")
        _seed_app(db, "proj-deleted", display_name="Gone", deleted_at=datetime(2026, 5, 1, 0, 0, 0))
        _seed_assistant(db, "asst-a", "Minion A", "proj-a")
        _seed_assistant(db, "asst-b", "Minion B", "proj-b")
        _seed_assistant(db, "asst-unassigned", "Minion Unassigned", "proj-a")
        _seed_session(db, "s-a1", project="proj-a", assistant_id="asst-a")
        _seed_session(db, "s-a2", project="proj-a", assistant_id="asst-a")
        _seed_session(db, "s-b1", project="proj-b", assistant_id="asst-b")
        _seed_session(db, "s-u1", project=None, assistant_id="asst-unassigned")
        db.commit()

    service = AdminQueryService(engine)

    # Global Admin: all active apps with can_write=True, all session codeminions
    g = service.get_access(_global_admin(feature_enabled=True))
    assert g.show_nav_entry is True
    assert [(p.name, p.display_name, p.can_write) for p in g.projects] == [
        ("proj-a", "Project A", True),
        ("proj-b", "Project B", True),
    ]
    assert [(c.id, c.name) for c in g.codeminions] == [
        ("asst-a", "Minion A"),
        ("asst-b", "Minion B"),
        ("asst-unassigned", "Minion Unassigned"),
    ]

    # Global Admin with feature_enabled=False -> show_nav_entry=False
    g_off = service.get_access(_global_admin(feature_enabled=False))
    assert g_off.show_nav_entry is False

    # Pure Auditor: all active apps with can_write=False
    a = service.get_access(_auditor())
    assert a.show_nav_entry is True
    assert [(p.name, p.can_write) for p in a.projects] == [("proj-a", False), ("proj-b", False)]
    assert len(a.codeminions) == 3

    # Hybrid (Auditor + Project Admin of proj-a): all active apps, can_write=True ONLY on proj-a
    h = service.get_access(_hybrid({"proj-a"}))
    assert [(p.name, p.can_write) for p in h.projects] == [("proj-a", True), ("proj-b", False)]
    assert len(h.codeminions) == 3

    # Project Admin of proj-a: ONLY proj-a and ONLY codeminions from proj-a sessions (never unassigned)
    pa = service.get_access(_project_admin({"proj-a"}))
    assert [(p.name, p.can_write) for p in pa.projects] == [("proj-a", True)]
    assert [(c.id, c.name) for c in pa.codeminions] == [("asst-a", "Minion A")]


# ---------------------------------------------------------------------------
# 7. Snapshots list/get, filters, and can_delete
# ---------------------------------------------------------------------------


def test_list_and_get_snapshots_filters_and_can_delete(engine):
    with Session(engine) as db:
        _seed_app(db, "proj-a", display_name="Project A")
        _seed_assistant(db, "asst-1", "Minion One", "proj-a")
        _seed_user(db, "u-alice", name="Alice", email="alice@example.com")
        _seed_session(db, "s-a", user_id="u-alice", project="proj-a", assistant_id="asst-1")
        _seed_session(db, "s-b", user_id="u-alice", project="proj-b", assistant_id="asst-1")
        _seed_session(db, "s-u", user_id="u-alice", project=None, assistant_id="asst-1")

        _seed_snapshot(
            db, "snap-ready", "s-a", state=SnapshotRowState.READY.value, taken_at=datetime(2026, 6, 1, 10, 0, 0)
        )
        _seed_snapshot(
            db,
            "snap-delete-failed",
            "s-a",
            state=SnapshotRowState.DELETE_FAILED.value,
            taken_at=datetime(2026, 6, 1, 11, 0, 0),
        )
        _seed_snapshot(
            db, "snap-taking", "s-a", state=SnapshotRowState.TAKING.value, taken_at=datetime(2026, 6, 1, 12, 0, 0)
        )
        _seed_snapshot(
            db, "snap-deleted", "s-a", state=SnapshotRowState.DELETED.value, taken_at=datetime(2026, 6, 1, 13, 0, 0)
        )
        _seed_snapshot(
            db, "snap-marked", "s-b", state=SnapshotRowState.READY.value, taken_at=datetime(2026, 6, 1, 14, 0, 0)
        )
        _seed_snapshot(
            db, "snap-unassigned", "s-u", state=SnapshotRowState.READY.value, taken_at=datetime(2026, 6, 1, 15, 0, 0)
        )
        db.commit()

        # Mark snap-marked as snapshot_in_progress on s-b (via SQL to bypass step invariant for unit test)
        db.execute(
            text(
                "UPDATE codeminions_sessions SET snapshot_in_progress = 'snap-marked', "
                "step_kind = 'session.checkpoint', step_message_id = 'm1', "
                "step_since = '2026-06-01 14:00:00', snapshot_step = 'backend' WHERE id = 's-b'"
            )
        )
        db.commit()

    service = AdminQueryService(engine)
    admin = _global_admin()

    all_snaps = service.list_snapshots(admin, per_page=50)
    assert [s.id for s in all_snaps.items] == [
        "snap-unassigned",
        "snap-marked",
        "snap-deleted",
        "snap-taking",
        "snap-delete-failed",
        "snap-ready",
    ]
    by_id = {s.id: s for s in all_snaps.items}
    assert by_id["snap-ready"].can_delete is True
    assert by_id["snap-delete-failed"].can_delete is True
    assert by_id["snap-taking"].can_delete is False
    assert by_id["snap-deleted"].can_delete is False
    assert by_id["snap-marked"].can_delete is False
    assert by_id["snap-ready"].taken_at.tzinfo == UTC

    # Filter by states
    retryable = service.list_snapshots(admin, states=[SnapshotRowState.DELETE_FAILED.value])
    assert [s.id for s in retryable.items] == ["snap-delete-failed"]

    # Pure Auditor cannot delete
    aud_snap = service.get_snapshot(_auditor(), "snap-ready")
    assert aud_snap is not None and aud_snap.can_delete is False

    # Project Admin cannot see out-of-scope or unassigned snapshots
    padmin = _project_admin({"proj-a"})
    assert service.get_snapshot(padmin, "snap-marked") is None
    assert service.get_snapshot(padmin, "snap-unassigned") is None
    assert service.list_snapshots(padmin, unassigned=True).total == 0


def test_bulk_model_pagination_and_limits():
    req = BulkPreviewRequest(action="stop", scope="selected", session_ids=["s-1"])
    assert req.action == "stop"

    resp = BulkOperationResponse(
        operation_id="op-1",
        action="stop",
        scope="selected",
        feature_enabled=True,
        counts={"completed": 1, "pending": 0, "skipped": 0, "failed": 0},
        results=[],
        total_results=0,
        page=0,
        per_page=100,
        total_pages=0,
    )
    assert resp.per_page == 100
