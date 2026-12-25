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

"""Read-scoped, O(1) batched SQL queries for CodeMinions admin APIs."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy import Engine, func
from sqlmodel import Session, select

from codemie.core.db_utils import escape_like_wildcards
from codemie.core.models import Application
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SnapshotRowState,
    utcnow,
)
from codemie.rest_api.models.codeminions_admin import (
    AdminAccessCodeminion,
    AdminAccessProject,
    AdminAccessResponse,
    AdminSessionItem,
    AdminSessionListResponse,
    AdminSnapshotItem,
    AdminSnapshotListResponse,
)
from codemie.rest_api.models.user_management import UserDB
from codemie.service.codeminions.sessions.session_eligibility import (
    can_revoke_session,
    can_stop_session,
    is_shutdown_confirmed,
)
from codemie.service.codeminions.sessions.user_kinds import status_of, status_sql_predicate

if TYPE_CHECKING:
    from codemie.rest_api.security.codeminions_admin_access import AdminAccessContext

# Lightweight SQLAlchemy table reference so codeminions-core stays decoupled from rest_api.models.assistant.
_ASSISTANTS_TABLE = sa.table(
    "assistants",
    sa.column("id", sa.String),
    sa.column("name", sa.String),
)

_NON_DELETABLE_SNAPSHOT_STATES = frozenset({SnapshotRowState.TAKING.value, SnapshotRowState.DELETED.value})


def total_pages_for(total: int, per_page: int) -> int:
    """Compute total page count for 0-indexed pagination."""
    if total <= 0:
        return 0
    return (total + per_page - 1) // per_page


def _to_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _strip_optional(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _scope_and_project_conditions(
    access: AdminAccessContext,
    project: str | None,
    unassigned: bool | None,
) -> list[sa.ColumnElement[bool]] | None:
    if not access.can_read:
        return None

    conditions: list[sa.ColumnElement[bool]] = []
    if access.read_scope == "project":
        if not access.admin_projects:
            return None
        conditions.append(CodeMinionsSession.project.in_(access.admin_projects))

    normalized_project = _strip_optional(project)
    if unassigned is True:
        if not access.can_view_unassigned or normalized_project is not None:
            return None
        conditions.append(CodeMinionsSession.project.is_(None))
    elif unassigned is False:
        conditions.append(CodeMinionsSession.project.is_not(None))

    if normalized_project is not None:
        if not access.can_read_project(normalized_project):
            return None
        conditions.append(CodeMinionsSession.project == normalized_project)

    return conditions


def _initiator_condition(normalized_initiator: str) -> sa.ColumnElement[bool]:
    escaped = escape_like_wildcards(normalized_initiator)
    pattern = f"%{escaped}%"
    matching_users = select(UserDB.id).where(
        UserDB.deleted_at.is_(None),
        sa.or_(
            UserDB.email.ilike(pattern, escape="\\"),
            UserDB.name.ilike(pattern, escape="\\"),
        ),
    )
    return sa.or_(
        CodeMinionsSession.user_id == normalized_initiator,
        CodeMinionsSession.user_id.in_(matching_users),
    )


def build_session_filter_conditions(  # noqa: PLR0913
    access: AdminAccessContext,
    *,
    project: str | None = None,
    unassigned: bool | None = None,
    initiator: str | None = None,
    codeminion: str | None = None,
    statuses: Sequence[str] | None = None,
    revoked: bool | None = None,
    started_from: datetime | None = None,
    started_to: datetime | None = None,
    session_id: str | None = None,
) -> list[sa.ColumnElement[bool]] | None:
    """Build SQL WHERE clauses for ``CodeMinionsSession`` within ``access`` read scope.

    Returns ``None`` when the filter set is guaranteed to match zero rows (e.g. unauthorized project,
    ``unassigned=True`` for a project-scoped admin, or mutually exclusive ``project`` + ``unassigned=True``).
    """
    conditions = _scope_and_project_conditions(access, project, unassigned)
    if conditions is None:
        return None

    normalized_codeminion = _strip_optional(codeminion)
    if normalized_codeminion is not None:
        conditions.append(CodeMinionsSession.assistant_id == normalized_codeminion)

    normalized_session_id = _strip_optional(session_id)
    if normalized_session_id is not None:
        conditions.append(CodeMinionsSession.id == normalized_session_id)

    normalized_initiator = _strip_optional(initiator)
    if normalized_initiator is not None:
        conditions.append(_initiator_condition(normalized_initiator))

    if statuses:
        predicates = [status_sql_predicate(s) for s in statuses]
        conditions.append(sa.or_(*predicates))

    if revoked is not None:
        conditions.append(CodeMinionsSession.revoked.is_(revoked))

    if started_from is not None:
        conditions.append(CodeMinionsSession.created_at >= _to_naive_utc(started_from))

    if started_to is not None:
        conditions.append(CodeMinionsSession.created_at <= _to_naive_utc(started_to))

    return conditions


def apply_session_filters[_SelectT: sa.sql.Selectable](  # noqa: PLR0913
    stmt: _SelectT,
    access: AdminAccessContext,
    *,
    project: str | None = None,
    unassigned: bool | None = None,
    initiator: str | None = None,
    codeminion: str | None = None,
    statuses: Sequence[str] | None = None,
    revoked: bool | None = None,
    started_from: datetime | None = None,
    started_to: datetime | None = None,
    session_id: str | None = None,
) -> _SelectT | None:
    """Apply ``build_session_filter_conditions`` to *stmt*, or return ``None`` if statically empty."""
    conditions = build_session_filter_conditions(
        access,
        project=project,
        unassigned=unassigned,
        initiator=initiator,
        codeminion=codeminion,
        statuses=statuses,
        revoked=revoked,
        started_from=started_from,
        started_to=started_to,
        session_id=session_id,
    )
    if conditions is None:
        return None
    if conditions:
        return stmt.where(*conditions)
    return stmt


def build_session_item(  # noqa: PLR0913
    session: CodeMinionsSession,
    access: AdminAccessContext,
    *,
    has_open_binding: bool,
    latest_snapshot: tuple[str, str] | None,
    project_name: str | None,
    codeminion_name: str | None,
    initiator_name: str | None,
    initiator_email: str | None,
    now: datetime | None = None,
) -> AdminSessionItem:
    """Build an ``AdminSessionItem`` with computed action flags and no sensitive session fields."""
    current_time = _to_naive_utc(now) if now is not None else utcnow()
    state = session.state
    revoked = bool(session.revoked)
    shutdown_confirmed = is_shutdown_confirmed(state, has_open_binding)
    write_allowed = access.can_write_project(session.project)

    can_stop = write_allowed and can_stop_session(state, revoked, has_open_binding)
    can_revoke = write_allowed and can_revoke_session(
        state,
        revoked,
        has_open_binding,
        continue_until=session.continue_until,
        now=current_time,
    )

    latest_state, latest_reason = latest_snapshot if latest_snapshot is not None else (None, None)

    return AdminSessionItem(
        id=session.id,
        project=session.project,
        project_name=project_name,
        assistant_id=session.assistant_id,
        codeminion_name=codeminion_name,
        initiator_id=session.user_id,
        initiator_name=initiator_name,
        initiator_email=initiator_email,
        status=status_of(session.state, session.recovery_snapshot_time, session.recovered_at),
        state=session.state,
        revoked=revoked,
        revoked_at=session.revoked_at,
        stop_reason=session.stop_reason,
        shutdown_confirmed=shutdown_confirmed,
        created_at=session.created_at,
        updated_at=session.updated_at,
        continue_until=session.continue_until,
        latest_snapshot_state=latest_state,
        latest_snapshot_reason=latest_reason,
        can_stop=can_stop,
        can_revoke=can_revoke,
    )


def _batch_load_latest_snapshots(db: Session, session_ids: Sequence[str]) -> dict[str, tuple[str, str]]:
    if not session_ids:
        return {}
    row_num = (
        func.row_number()
        .over(
            partition_by=CodeMinionsSessionSnapshot.session_id,
            order_by=(CodeMinionsSessionSnapshot.taken_at.desc(), CodeMinionsSessionSnapshot.id.desc()),
        )
        .label("rn")
    )
    ranked = (
        select(
            CodeMinionsSessionSnapshot.session_id,
            CodeMinionsSessionSnapshot.state,
            CodeMinionsSessionSnapshot.reason,
            row_num,
        )
        .where(CodeMinionsSessionSnapshot.session_id.in_(session_ids))
        .subquery()
    )
    rows = db.exec(select(ranked.c.session_id, ranked.c.state, ranked.c.reason).where(ranked.c.rn == 1)).all()
    return {row[0]: (row[1], row[2]) for row in rows}


def _batch_load_reference_maps(
    db: Session,
    sessions: Sequence[CodeMinionsSession],
) -> tuple[dict[str, str | None], dict[str, str | None], dict[str, tuple[str | None, str | None]]]:
    """Batch-load active application display names, assistant names, and active user (name, email)."""
    project_names_needed = {s.project for s in sessions if s.project is not None}
    assistant_ids_needed = {s.assistant_id for s in sessions if s.assistant_id is not None}
    user_ids_needed = {s.user_id for s in sessions if s.user_id is not None}

    project_map: dict[str, str | None] = {}
    if project_names_needed:
        app_rows = db.exec(
            select(Application.name, Application.display_name).where(
                Application.name.in_(project_names_needed),
                Application.deleted_at.is_(None),
            )
        ).all()
        project_map = {name: (display_name or name) for name, display_name in app_rows}

    assistant_map: dict[str, str | None] = {}
    if assistant_ids_needed:
        asst_rows = db.exec(
            select(_ASSISTANTS_TABLE.c.id, _ASSISTANTS_TABLE.c.name).where(
                _ASSISTANTS_TABLE.c.id.in_(assistant_ids_needed)
            )
        ).all()
        assistant_map = dict(asst_rows)

    user_map: dict[str, tuple[str | None, str | None]] = {}
    if user_ids_needed:
        user_rows = db.exec(
            select(UserDB.id, UserDB.name, UserDB.email).where(
                UserDB.id.in_(user_ids_needed),
                UserDB.deleted_at.is_(None),
            )
        ).all()
        user_map = {uid: (name, email) for uid, name, email in user_rows}

    return project_map, assistant_map, user_map


class AdminQueryService:
    """Read-scoped, O(1) batched query service for CodeMinions admin endpoints."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._sessions = CodeMinionsSessionRepository(engine=engine)

    def get_access(self, access: AdminAccessContext) -> AdminAccessResponse:
        """Return effective capabilities plus read-scoped projects and codeminions filter options."""
        projects: list[AdminAccessProject] = []
        codeminions: list[AdminAccessCodeminion] = []

        if access.can_read and (access.read_scope == "global" or access.admin_projects):
            with Session(self._engine) as db:
                app_stmt = select(Application.name, Application.display_name).where(Application.deleted_at.is_(None))
                cm_stmt = (
                    select(CodeMinionsSession.assistant_id, _ASSISTANTS_TABLE.c.name)
                    .outerjoin(_ASSISTANTS_TABLE, _ASSISTANTS_TABLE.c.id == CodeMinionsSession.assistant_id)
                    .where(CodeMinionsSession.assistant_id.is_not(None))
                )
                if access.read_scope != "global":
                    app_stmt = app_stmt.where(Application.name.in_(access.admin_projects))
                    cm_stmt = cm_stmt.where(CodeMinionsSession.project.in_(access.admin_projects))

                app_rows = db.exec(app_stmt.order_by(Application.name.asc())).all()
                projects = [
                    AdminAccessProject(
                        name=name,
                        display_name=display_name,
                        can_write=access.can_write_project(name),
                    )
                    for name, display_name in app_rows
                ]

                cm_rows = db.exec(cm_stmt.distinct().order_by(CodeMinionsSession.assistant_id.asc())).all()
                codeminions = [AdminAccessCodeminion(id=asst_id, name=asst_name) for asst_id, asst_name in cm_rows]

        return AdminAccessResponse(
            feature_enabled=access.feature_enabled,
            show_nav_entry=access.feature_enabled and access.can_read,
            read_scope=access.read_scope,
            write_scope=access.write_scope,
            can_read=access.can_read,
            can_write=access.can_write,
            can_bulk_all=access.can_bulk_all,
            can_view_unassigned=access.can_view_unassigned,
            can_manage_unassigned=access.can_manage_unassigned,
            projects=projects,
            codeminions=codeminions,
        )

    def hydrate_sessions(
        self,
        db: Session,
        access: AdminAccessContext,
        sessions: Sequence[CodeMinionsSession],
    ) -> list[AdminSessionItem]:
        """Hydrate ``CodeMinionsSession`` rows into ``AdminSessionItem`` in O(1) SQL queries."""
        if not sessions:
            return []
        session_ids = [s.id for s in sessions]
        open_bindings = self._sessions.open_session_binding_ids(session_ids, db=db)
        latest_snapshots = _batch_load_latest_snapshots(db, session_ids)
        project_map, assistant_map, user_map = _batch_load_reference_maps(db, sessions)
        now = utcnow()
        items: list[AdminSessionItem] = []
        for s in sessions:
            user_name, user_email = user_map.get(s.user_id, (None, None))
            items.append(
                build_session_item(
                    s,
                    access,
                    has_open_binding=s.id in open_bindings,
                    latest_snapshot=latest_snapshots.get(s.id),
                    project_name=project_map.get(s.project) if s.project is not None else None,
                    codeminion_name=assistant_map.get(s.assistant_id) if s.assistant_id is not None else None,
                    initiator_name=user_name,
                    initiator_email=user_email,
                    now=now,
                )
            )
        return items

    def list_sessions(  # noqa: PLR0913
        self,
        access: AdminAccessContext,
        *,
        page: int = 0,
        per_page: int = 20,
        project: str | None = None,
        unassigned: bool | None = None,
        initiator: str | None = None,
        codeminion: str | None = None,
        statuses: Sequence[str] | None = None,
        revoked: bool | None = None,
        started_from: datetime | None = None,
        started_to: datetime | None = None,
        session_id: str | None = None,
    ) -> AdminSessionListResponse:
        """List sessions within ``access`` read scope with O(1) batched hydration."""
        conditions = build_session_filter_conditions(
            access,
            project=project,
            unassigned=unassigned,
            initiator=initiator,
            codeminion=codeminion,
            statuses=statuses,
            revoked=revoked,
            started_from=started_from,
            started_to=started_to,
            session_id=session_id,
        )
        if conditions is None:
            return AdminSessionListResponse(
                items=[],
                total=0,
                page=page,
                per_page=per_page,
                total_pages=0,
                feature_enabled=access.feature_enabled,
            )

        with Session(self._engine) as db:
            count_stmt = select(func.count()).select_from(CodeMinionsSession)
            if conditions:
                count_stmt = count_stmt.where(*conditions)
            total = int(db.exec(count_stmt).one())

            if total == 0:
                return AdminSessionListResponse(
                    items=[],
                    total=0,
                    page=page,
                    per_page=per_page,
                    total_pages=0,
                    feature_enabled=access.feature_enabled,
                )

            page_stmt = (
                select(CodeMinionsSession)
                .order_by(CodeMinionsSession.created_at.desc(), CodeMinionsSession.id.desc())
                .offset(page * per_page)
                .limit(per_page)
            )
            if conditions:
                page_stmt = page_stmt.where(*conditions)
            rows = list(db.exec(page_stmt).all())
            items = self.hydrate_sessions(db, access, rows)

        return AdminSessionListResponse(
            items=items,
            total=total,
            page=page,
            per_page=per_page,
            total_pages=total_pages_for(total, per_page),
            feature_enabled=access.feature_enabled,
        )

    def get_session(self, access: AdminAccessContext, session_id: str) -> AdminSessionItem | None:
        """Return a single ``AdminSessionItem`` if it exists and is within ``access`` read scope."""
        if not access.can_read:
            return None
        with Session(self._engine) as db:
            row = db.get(CodeMinionsSession, session_id)
            if row is None or not access.can_read_project(row.project):
                return None
            return self.hydrate_sessions(db, access, [row])[0]

    def _hydrate_snapshots(
        self,
        db: Session,
        access: AdminAccessContext,
        pairs: Sequence[tuple[CodeMinionsSessionSnapshot, CodeMinionsSession]],
    ) -> list[AdminSnapshotItem]:
        if not pairs:
            return []
        sessions = [session for _, session in pairs]
        project_map, assistant_map, user_map = _batch_load_reference_maps(db, sessions)
        items: list[AdminSnapshotItem] = []
        for snap, session in pairs:
            user_name, user_email = user_map.get(session.user_id, (None, None))
            write_allowed = access.can_write_project(session.project)
            is_in_progress = session.snapshot_in_progress == snap.id
            can_delete = write_allowed and snap.state not in _NON_DELETABLE_SNAPSHOT_STATES and not is_in_progress
            items.append(
                AdminSnapshotItem(
                    id=snap.id,
                    session_id=snap.session_id,
                    project=session.project,
                    project_name=project_map.get(session.project) if session.project is not None else None,
                    assistant_id=session.assistant_id,
                    codeminion_name=assistant_map.get(session.assistant_id)
                    if session.assistant_id is not None
                    else None,
                    initiator_id=session.user_id,
                    initiator_name=user_name,
                    initiator_email=user_email,
                    taken_at=snap.taken_at,
                    reason=snap.reason,
                    state=snap.state,
                    tag_name=snap.tag_name,
                    uid=snap.uid,
                    template_name=snap.template_name,
                    can_delete=can_delete,
                )
            )
        return items

    def list_snapshots(  # noqa: PLR0913
        self,
        access: AdminAccessContext,
        *,
        page: int = 0,
        per_page: int = 20,
        project: str | None = None,
        unassigned: bool | None = None,
        initiator: str | None = None,
        session_id: str | None = None,
        states: Sequence[str] | None = None,
    ) -> AdminSnapshotListResponse:
        """List snapshots within ``access`` read scope with O(1) batched hydration."""
        conditions = build_session_filter_conditions(
            access,
            project=project,
            unassigned=unassigned,
            initiator=initiator,
            session_id=session_id,
        )
        if conditions is None:
            return AdminSnapshotListResponse(
                items=[],
                total=0,
                page=page,
                per_page=per_page,
                total_pages=0,
                feature_enabled=access.feature_enabled,
            )

        if states:
            conditions.append(CodeMinionsSessionSnapshot.state.in_(states))

        with Session(self._engine) as db:
            count_stmt = (
                select(func.count())
                .select_from(CodeMinionsSessionSnapshot)
                .join(CodeMinionsSession, CodeMinionsSession.id == CodeMinionsSessionSnapshot.session_id)
            )
            if conditions:
                count_stmt = count_stmt.where(*conditions)
            total = int(db.exec(count_stmt).one())

            if total == 0:
                return AdminSnapshotListResponse(
                    items=[],
                    total=0,
                    page=page,
                    per_page=per_page,
                    total_pages=0,
                    feature_enabled=access.feature_enabled,
                )

            page_stmt = (
                select(CodeMinionsSessionSnapshot, CodeMinionsSession)
                .join(CodeMinionsSession, CodeMinionsSession.id == CodeMinionsSessionSnapshot.session_id)
                .order_by(CodeMinionsSessionSnapshot.taken_at.desc(), CodeMinionsSessionSnapshot.id.desc())
                .offset(page * per_page)
                .limit(per_page)
            )
            if conditions:
                page_stmt = page_stmt.where(*conditions)
            pairs = list(db.exec(page_stmt).all())
            items = self._hydrate_snapshots(db, access, pairs)

        return AdminSnapshotListResponse(
            items=items,
            total=total,
            page=page,
            per_page=per_page,
            total_pages=total_pages_for(total, per_page),
            feature_enabled=access.feature_enabled,
        )

    def get_snapshot(self, access: AdminAccessContext, snapshot_id: str) -> AdminSnapshotItem | None:
        """Return a single ``AdminSnapshotItem`` if it exists and is within ``access`` read scope."""
        if not access.can_read:
            return None
        with Session(self._engine) as db:
            stmt = (
                select(CodeMinionsSessionSnapshot, CodeMinionsSession)
                .join(CodeMinionsSession, CodeMinionsSession.id == CodeMinionsSessionSnapshot.session_id)
                .where(CodeMinionsSessionSnapshot.id == snapshot_id)
            )
            row = db.exec(stmt).first()
            if row is None:
                return None
            snap, session = row
            if not access.can_read_project(session.project):
                return None
            return self._hydrate_snapshots(db, access, [(snap, session)])[0]
