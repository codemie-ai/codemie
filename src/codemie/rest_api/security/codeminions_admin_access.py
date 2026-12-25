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

"""DB-backed role guard and auth-first FastAPI dependencies for CodeMinions admin APIs.

Every CodeMinions admin request resolves ``(is_admin, is_maintainer, is_auditor)`` from
``users`` alongside admin project memberships from ``user_projects`` in a single SQL query,
closing the 30-second ``AuthenticationService._auth_token_cache`` demotion window while
preserving ``User.resolve_is_admin()`` behavior for ``ENV == "local"``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Annotated, Literal

import sqlalchemy as sa
from fastapi import Depends, Request, status
from sqlmodel import Session, select

from codemie.clients.postgres import get_session
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import Application
from codemie.rest_api.models.user_management import UserDB, UserProject
from codemie.rest_api.security.authentication import ACCESS_DENIED_MESSAGE, authenticate
from codemie.rest_api.security.user import User, resolve_effective_global_admin
from codemie.service.codeminions import feature
from codemie.service.codeminions.sessions.admin_audit import emit_codeminions_admin_audit

ReadScope = Literal["global", "project"]
WriteScope = Literal["global", "project", "none"]


@dataclass(frozen=True)
class AdminAccessContext:
    """Effective CodeMinions admin capabilities resolved from the database."""

    user_id: str
    is_global: bool
    is_auditor: bool
    admin_projects: frozenset[str]
    read_scope: ReadScope
    write_scope: WriteScope
    can_read: bool
    can_write: bool
    can_bulk_all: bool
    can_view_unassigned: bool
    can_manage_unassigned: bool
    feature_enabled: bool
    actor_email: str | None = None
    actor_display_name: str | None = None

    def can_read_project(self, project: str | None) -> bool:
        if not self.can_read:
            return False
        if self.read_scope == "global":
            return True
        if project is None:
            return self.can_view_unassigned
        return project in self.admin_projects

    def can_write_project(self, project: str | None) -> bool:
        if not self.can_write:
            return False
        if self.write_scope == "global":
            return True
        if project is None:
            return self.can_manage_unassigned
        return self.write_scope == "project" and project in self.admin_projects


def _load_db_roles_and_admin_projects(session: Session, user_id: str) -> tuple[bool, bool, bool, frozenset[str]]:
    """Load global role flags and active admin project names for ``user_id`` in a single DB query."""
    stmt = (
        select(
            UserDB.is_active,
            UserDB.deleted_at,
            UserDB.is_admin,
            UserDB.is_maintainer,
            UserDB.is_auditor,
            Application.name,
        )
        .outerjoin(
            UserProject,
            sa.and_(
                UserProject.user_id == UserDB.id,
                UserProject.is_project_admin.is_(True),
            ),
        )
        .outerjoin(
            Application,
            sa.and_(
                Application.name == UserProject.project_name,
                Application.deleted_at.is_(None),
            ),
        )
        .where(UserDB.id == user_id)
    )
    rows = list(session.exec(stmt).all())
    if not rows:
        return False, False, False, frozenset()

    first = rows[0]
    is_active = bool(first[0])
    deleted_at = first[1]
    if not is_active or deleted_at is not None:
        return False, False, False, frozenset()

    is_maintainer = bool(first[3])
    is_auditor = bool(first[4])
    is_admin = resolve_effective_global_admin(
        bool(first[2]),
        is_maintainer,
        is_active=is_active,
        is_deleted=deleted_at is not None,
    )

    admin_projects = frozenset(row[5] for row in rows if row[5] is not None)
    return is_admin, is_maintainer, is_auditor, admin_projects


def resolve_admin_access(
    session: Session,
    user_id: str,
    *,
    feature_enabled: bool,
    actor_email: str | None = None,
    actor_display_name: str | None = None,
) -> AdminAccessContext | None:
    """Resolve effective CodeMinions admin capabilities for ``user_id``, or ``None`` for ordinary users."""
    is_admin, is_maintainer, is_auditor, admin_projects = _load_db_roles_and_admin_projects(session, user_id)
    is_global = is_admin or is_maintainer

    if is_global:
        return AdminAccessContext(
            user_id=user_id,
            is_global=True,
            is_auditor=is_auditor,
            admin_projects=admin_projects,
            read_scope="global",
            write_scope="global",
            can_read=True,
            can_write=True,
            can_bulk_all=True,
            can_view_unassigned=True,
            can_manage_unassigned=True,
            feature_enabled=feature_enabled,
            actor_email=actor_email,
            actor_display_name=actor_display_name,
        )

    has_admin_projects = len(admin_projects) > 0
    if is_auditor and has_admin_projects:
        return AdminAccessContext(
            user_id=user_id,
            is_global=False,
            is_auditor=True,
            admin_projects=admin_projects,
            read_scope="global",
            write_scope="project",
            can_read=True,
            can_write=True,
            can_bulk_all=False,
            can_view_unassigned=True,
            can_manage_unassigned=False,
            feature_enabled=feature_enabled,
            actor_email=actor_email,
            actor_display_name=actor_display_name,
        )

    if is_auditor:
        return AdminAccessContext(
            user_id=user_id,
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
            actor_email=actor_email,
            actor_display_name=actor_display_name,
        )

    if has_admin_projects:
        return AdminAccessContext(
            user_id=user_id,
            is_global=False,
            is_auditor=False,
            admin_projects=admin_projects,
            read_scope="project",
            write_scope="project",
            can_read=True,
            can_write=True,
            can_bulk_all=False,
            can_view_unassigned=False,
            can_manage_unassigned=False,
            feature_enabled=feature_enabled,
            actor_email=actor_email,
            actor_display_name=actor_display_name,
        )

    return None


def _request_action(request: Request | None, fallback: str) -> str:
    if request is None:
        return fallback
    route = request.scope.get("route")
    path = getattr(route, "path", None) or request.url.path
    return f"{request.method} {path}" if path else fallback


def _load_admin_access_sync(
    user_id: str,
    *,
    feature_enabled: bool,
    actor_email: str | None = None,
    actor_display_name: str | None = None,
) -> AdminAccessContext | None:
    with get_session() as session:
        return resolve_admin_access(
            session,
            user_id,
            feature_enabled=feature_enabled,
            actor_email=actor_email,
            actor_display_name=actor_display_name,
        )


def _is_db_global_admin_sync(user_id: str) -> bool:
    with get_session() as session:
        is_admin, is_maintainer, _is_auditor, _projects = _load_db_roles_and_admin_projects(session, user_id)
        return is_admin or is_maintainer


async def _resolve_for_request(user: User, request: Request, *, action: str) -> AdminAccessContext:
    feature_enabled = await feature.codeminions_enabled_fresh_async()
    actor_email = user.email or None
    actor_display_name = user.name or None
    ctx = await asyncio.to_thread(
        _load_admin_access_sync,
        user.id,
        feature_enabled=feature_enabled,
        actor_email=actor_email,
        actor_display_name=actor_display_name,
    )

    if not feature_enabled:
        if ctx is not None and ctx.is_global:
            return ctx
        emit_codeminions_admin_audit(
            actor_user_id=user.id,
            actor_email=actor_email,
            actor_display_name=actor_display_name,
            action=_request_action(request, action),
            target_type="codeminions_admin",
            outcome="denied",
            reason="feature_disabled",
        )
        raise ExtendedHTTPException(code=status.HTTP_404_NOT_FOUND, message="Not found")

    if ctx is None or not ctx.can_read:
        emit_codeminions_admin_audit(
            actor_user_id=user.id,
            actor_email=actor_email,
            actor_display_name=actor_display_name,
            action=_request_action(request, action),
            target_type="codeminions_admin",
            outcome="denied",
            reason="insufficient_role",
        )
        raise ExtendedHTTPException(
            code=status.HTTP_403_FORBIDDEN,
            message=ACCESS_DENIED_MESSAGE,
            details="This action requires CodeMinions administrator, maintainer, auditor, or project admin privileges.",
        )

    return ctx


async def require_codeminions_admin_read(
    request: Request,
    user: Annotated[User, Depends(authenticate)],
) -> AdminAccessContext:
    """Auth-first dependency for CodeMinions admin read endpoints."""
    return await _resolve_for_request(user, request, action="codeminions.admin.read")


async def require_codeminions_admin_write(
    request: Request,
    user: Annotated[User, Depends(authenticate)],
) -> AdminAccessContext:
    """Auth-first dependency for CodeMinions admin write endpoints (denies read-only auditors)."""
    ctx = await _resolve_for_request(user, request, action="codeminions.admin.write")
    if not ctx.can_write:
        emit_codeminions_admin_audit(
            actor_user_id=user.id,
            actor_email=ctx.actor_email,
            actor_display_name=ctx.actor_display_name,
            action=_request_action(request, "codeminions.admin.write"),
            target_type="codeminions_admin",
            outcome="denied",
            reason="read_only_role",
        )
        raise ExtendedHTTPException(
            code=status.HTTP_403_FORBIDDEN,
            message=ACCESS_DENIED_MESSAGE,
            details="Write access to CodeMinions admin resources is not permitted for read-only roles.",
        )
    return ctx


async def assert_codeminions_fresh_global_admin(
    user: User,
    request: Request | None = None,
    *,
    action: str = "codeminions.global_admin",
) -> None:
    """Verify DB-fresh global admin/maintainer privileges, closing the 30s auth-cache window."""
    if await asyncio.to_thread(_is_db_global_admin_sync, user.id):
        return
    emit_codeminions_admin_audit(
        actor_user_id=user.id,
        actor_email=user.email or None,
        actor_display_name=user.name or None,
        action=_request_action(request, action),
        target_type="codeminions_admin",
        outcome="denied",
        reason="global_admin_required",
    )
    raise ExtendedHTTPException(
        code=status.HTTP_403_FORBIDDEN,
        message=ACCESS_DENIED_MESSAGE,
        details="This action requires global administrator or maintainer privileges.",
    )


async def require_codeminions_fresh_global_admin(
    request: Request,
    user: Annotated[User, Depends(authenticate)],
) -> User:
    """DB-fresh global-admin dependency for isolated CodeMinions endpoints (no 30s token cache)."""
    await assert_codeminions_fresh_global_admin(user, request, action="codeminions.global_admin")
    return user
