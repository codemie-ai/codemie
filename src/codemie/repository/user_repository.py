# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

import itertools
import uuid
import asyncio
from dataclasses import dataclass
from datetime import datetime, UTC
from typing import Any, Iterator, Literal, Optional

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import ColumnElement, Result, Row, and_, not_
from sqlmodel import Session, select, func, or_

from codemie.core.constants import MAX_POSTGRES_QUERY_ARGUMENTS
from codemie.core.db_utils import escape_like_wildcards
from codemie.core.models import Application
from codemie.rest_api.security.user_type_validator import SERVICE_ACCOUNT_USER_TYPE
from codemie.rest_api.models.user_management import (
    UserDB,
    UserListFilters,
    PlatformRole,
    UserProject,
    UserKnowledgeBase,
)


# Single definition of "active": a record marked by only one of the two flags counts as deactivated.
_ACTIVE = and_(UserDB.is_active, UserDB.deleted_at.is_(None))


@dataclass(frozen=True)
class _UserFields:
    id: str
    email: str
    username: str
    name: str | None


@dataclass(frozen=True)
class MembershipRow:
    """One user-project membership with the project's personal flag (IdP-sync reads)."""

    project_name: str
    is_project_admin: bool
    is_personal: bool


class UserRepository:
    """Repository for user CRUD operations (sync SQLModel)"""

    # Case-insensitive display name; falls back to username when name is NULL or empty.
    _SORT_COLUMN_MAP: dict[str, ColumnElement[str]] = {
        "name": func.lower(func.coalesce(func.nullif(UserDB.name, ""), UserDB.username)),
    }

    def get_by_id(self, session: Session, user_id: str) -> Optional[UserDB]:
        """Get user by ID

        Args:
            session: Database session
            user_id: User UUID

        Returns:
            UserDB or None if not found
        """
        statement = select(UserDB).where(UserDB.id == user_id)
        return session.exec(statement).first()

    def list_page_including_deleted(self, session: Session, page: int, per_page: int) -> tuple[list[UserDB], int]:
        """One page of all users, deactivated included, in stable ``UserDB.id`` order; page is 0-based.

        Returns:
            (users of the page, total number of users)
        """
        total = session.exec(select(func.count(UserDB.id))).one()
        users = session.exec(select(UserDB).order_by(UserDB.id).offset(page * per_page).limit(per_page)).all()
        return list(users), total

    def fetch_memberships_with_personal(self, session: Session, user_ids: list[str]) -> dict[str, list[MembershipRow]]:
        """Memberships of the given users with the personal-project flag, in one IN-list query.

        Users without memberships map to an empty list.
        """
        result: dict[str, list[MembershipRow]] = {user_id: [] for user_id in user_ids}
        if not user_ids:
            return result
        rows = session.exec(
            select(
                UserProject.user_id, UserProject.project_name, UserProject.is_project_admin, Application.project_type
            )
            .outerjoin(Application, Application.name == UserProject.project_name)
            .where(UserProject.user_id.in_(user_ids))  # type: ignore[attr-defined]
            .order_by(UserProject.user_id, UserProject.project_name)
        ).all()
        for user_id, project_name, is_admin, project_type in rows:
            result[user_id].append(
                MembershipRow(
                    project_name=project_name,
                    is_project_admin=bool(is_admin),
                    is_personal=project_type == Application.ProjectType.PERSONAL,
                )
            )
        return result

    def get_by_email(self, session: Session, email: str) -> Optional[UserDB]:
        """Get user by email (case-insensitive)

        Args:
            session: Database session
            email: User email

        Returns:
            UserDB or None if not found
        """
        statement = select(UserDB).where(func.lower(UserDB.email) == email.lower())
        return session.exec(statement).first()

    def get_by_username(self, session: Session, username: str) -> Optional[UserDB]:
        """Get user by username (case-insensitive)

        Args:
            session: Database session
            username: Username

        Returns:
            UserDB or None if not found
        """
        statement = select(UserDB).where(func.lower(UserDB.username) == username.lower())
        return session.exec(statement).first()

    def get_active_by_id(self, session: Session, user_id: str) -> Optional[UserDB]:
        """Get active user by ID (not deactivated)

        Args:
            session: Database session
            user_id: User UUID

        Returns:
            UserDB or None if not found or deactivated
        """
        statement = select(UserDB).where(UserDB.id == user_id, _ACTIVE)
        return session.exec(statement).first()

    def create(self, session: Session, user: UserDB) -> UserDB:
        """Create a new user

        Args:
            session: Database session
            user: UserDB instance to create

        Returns:
            Created UserDB with ID
        """
        # Set timestamps if not already set
        now = datetime.now(UTC)
        if not user.date:
            user.date = now
        if not user.update_date:
            user.update_date = now

        session.add(user)
        session.flush()
        session.refresh(user)
        return user

    def update(self, session: Session, user_id: str, **fields) -> Optional[UserDB]:
        """Update user fields

        Args:
            session: Database session
            user_id: User UUID
            **fields: Fields to update

        Returns:
            Updated UserDB or None if not found
        """
        user = self.get_by_id(session, user_id)
        if not user:
            return None

        for field, value in fields.items():
            if hasattr(user, field):
                setattr(user, field, value)

        user.update_date = datetime.now(UTC)
        session.add(user)
        session.flush()
        session.refresh(user)
        return user

    def soft_delete(self, session: Session, user_id: str) -> bool:
        """Soft delete user (deactivate)

        Sets is_active=False AND deleted_at=NOW()

        Args:
            session: Database session
            user_id: User UUID

        Returns:
            True if user was deactivated, False if not found
        """
        user = self.get_by_id(session, user_id)
        if not user:
            return False

        user.is_active = False
        user.deleted_at = datetime.now(UTC)
        user.update_date = datetime.now(UTC)
        session.add(user)
        session.flush()
        return True

    def reactivate(self, session: Session, user_id: str) -> bool:
        """Reactivate a deactivated user

        Sets is_active=True AND deleted_at=None

        Args:
            session: Database session
            user_id: User UUID

        Returns:
            True if user was reactivated, False if not found
        """
        user = self.get_by_id(session, user_id)
        if not user:
            return False

        user.is_active = True
        user.deleted_at = None
        user.update_date = datetime.now(UTC)
        session.add(user)
        session.flush()
        return True

    def count_users(
        self,
        session: Session,
        search: Optional[str] = None,
        filters: UserListFilters = UserListFilters(),
        *,
        exclude_service_accounts: bool = False,
    ) -> int:
        """Count users matching search + filters (no pagination)."""
        query = self._apply_filters(select(UserDB), search, filters, exclude_service_accounts=exclude_service_accounts)
        return session.exec(select(func.count()).select_from(query.subquery())).one()

    def query_users(  # noqa: PLR0913 - flat keyword args mirror the call sites
        self,
        session: Session,
        search: Optional[str] = None,
        filters: UserListFilters = UserListFilters(),
        page: int = 0,
        per_page: int = 20,
        *,
        sort_by: Literal["name"] | None = None,
        sort_order: Literal["asc", "desc"] = "asc",
        exclude_service_accounts: bool = False,
    ) -> list[UserDB]:
        """Return a paginated page of users matching search + filters.

        With ``sort_by`` the primary key follows ``sort_order``; ``email`` and ``id`` tie-breakers stay ascending.
        Without it, ``sort_order`` is ignored and users are ordered A to Z by name (falling back to
        username), with ``email`` and ``id`` as ascending tie-breakers.
        """
        query = self._apply_filters(select(UserDB), search, filters, exclude_service_accounts=exclude_service_accounts)
        if sort_by:
            sort_column = self._SORT_COLUMN_MAP[sort_by]
            primary = sort_column.desc() if sort_order == "desc" else sort_column.asc()
            order_by = (primary, UserDB.email.asc(), UserDB.id.asc())
        else:
            order_by = (self._SORT_COLUMN_MAP["name"].asc(), UserDB.email.asc(), UserDB.id.asc())
        return list(session.exec(query.order_by(*order_by).offset(page * per_page).limit(per_page)).all())

    def fetch_projects_map(self, session: Session, user_ids: list[str]) -> dict[str, list[UserProject]]:
        """Bulk-load project memberships for a set of user IDs via a single LEFT JOIN query."""
        if not user_ids:
            return {}

        rows = session.exec(
            select(UserDB, UserProject)
            .outerjoin(UserProject, UserDB.id == UserProject.user_id)
            .where(UserDB.id.in_(user_ids))  # type: ignore[attr-defined]
            .order_by(UserDB.date.desc(), UserProject.project_name)
        ).all()

        projects_map: dict[str, list[UserProject]] = {}
        for user_row, project_row in rows:
            if user_row.id not in projects_map:
                projects_map[user_row.id] = []
            if project_row:
                projects_map[user_row.id].append(project_row)
        return projects_map

    def fetch_budget_assignments_map(self, session: Session, user_ids: list[str]) -> dict[str, list[tuple]]:
        """Bulk-load budget assignments with budget details for a set of user IDs.

        Returns a dict mapping user_id to a list of (UserBudgetAssignment, Budget | None) tuples.
        Budget details are resolved via a LEFT JOIN. Consumed amounts are not joined here: every
        spend read goes through the spend port, so the caller asks it for the figures.
        """
        from codemie.service.budget.budget_models import Budget, UserBudgetAssignment

        if not user_ids:
            return {}

        rows = session.exec(
            select(UserDB, UserBudgetAssignment, Budget)
            .outerjoin(UserBudgetAssignment, UserDB.id == UserBudgetAssignment.user_id)
            .outerjoin(Budget, UserBudgetAssignment.budget_id == Budget.budget_id)
            .where(UserDB.id.in_(user_ids))  # type: ignore[attr-defined]
        ).all()

        assignments_map: dict[str, list[tuple]] = {}
        for user_row, assignment_row, budget_row in rows:
            if user_row.id not in assignments_map:
                assignments_map[user_row.id] = []
            if assignment_row:
                assignments_map[user_row.id].append((assignment_row, budget_row))
        return assignments_map

    def count_active_admins(self, session: Session) -> int:
        """Count active admin users

        Args:
            session: Database session

        Returns:
            Number of active admins
        """
        statement = select(func.count(UserDB.id)).where(UserDB.is_admin, _ACTIVE)
        return session.exec(statement).one()

    def count_active_maintainers(self, session: Session) -> int:
        """Count active maintainer users

        Args:
            session: Database session

        Returns:
            Number of active maintainers
        """
        statement = select(func.count(UserDB.id)).where(UserDB.is_maintainer, _ACTIVE)
        return session.exec(statement).one()

    def lock_and_count_active_admins(self, session: Session) -> int:
        """Count active admins while holding row locks (``SELECT ... FOR UPDATE``) on them.

        A concurrent transaction demoting an admin blocks here until this one ends and then no longer
        matches the predicate, so two parallel demotions cannot both see "another admin remains".
        """
        statement = (
            select(UserDB.id)
            .where(UserDB.is_admin, UserDB.is_active, UserDB.deleted_at.is_(None))
            .order_by(UserDB.id)
            .with_for_update()
        )
        return len(session.exec(statement).all())

    def lock_active_maintainer_ids(self, session: Session) -> list[str]:
        """Ids of the active maintainers, with row locks (``SELECT ... FOR UPDATE``) on them.

        Same idea as :meth:`lock_and_count_active_admins`: a concurrent demotion of another maintainer blocks
        here until this transaction ends, so two parallel demotions cannot both see "another maintainer remains".
        Callers that also lock the administrators take those locks first (maintainers are administrators), so the
        lock order is the same everywhere.
        """
        statement = (
            select(UserDB.id)
            .where(UserDB.is_maintainer, UserDB.is_active, UserDB.deleted_at.is_(None))
            .order_by(UserDB.id)
            .with_for_update()
        )
        return list(session.exec(statement).all())

    def update_last_login(self, session: Session, user_id: str) -> bool:
        """Update user's last login timestamp

        Args:
            session: Database session
            user_id: User UUID

        Returns:
            True if updated, False if user not found
        """
        user = self.get_by_id(session, user_id)
        if not user:
            return False

        now = datetime.now(UTC)
        user.last_login_at = now
        user.update_date = now  # Update modification timestamp
        session.add(user)
        session.flush()
        return True

    def exists_by_email(self, session: Session, email: str) -> bool:
        """Check if user with email exists

        Args:
            session: Database session
            email: Email to check

        Returns:
            True if exists, False otherwise
        """
        return self.get_by_email(session, email) is not None

    def exists_by_username(self, session: Session, username: str) -> bool:
        """Check if user with username exists

        Args:
            session: Database session
            username: Username to check

        Returns:
            True if exists, False otherwise
        """
        return self.get_by_username(session, username) is not None

    def get_by_emails(self, session: Session, emails: list[str], active_only: bool = False) -> dict[str, "UserDB"]:
        """Bulk-fetch users by email (case-insensitive), returning a lower-email → UserDB map.

        Args:
            session: Database session
            emails: List of email addresses to look up
            active_only: Restrict to active, non-deleted users

        Returns:
            Dict mapping lowercased email to UserDB for each found user
        """
        if not emails:
            return {}

        lower_emails = [e.lower() for e in emails]
        statement = select(UserDB).where(
            func.lower(UserDB.email).in_(lower_emails)  # type: ignore[attr-defined]
        )
        if active_only:
            statement = statement.where(_ACTIVE)
        users = session.exec(statement).all()
        return {u.email.lower(): u for u in users}

    def get_existing_user_ids(self, session: Session, user_ids: list[str], *, active_only: bool = False) -> set[str]:
        """Check which user IDs exist in the database.

        Efficient bulk existence check using a single IN query.

        Args:
            session: Database session
            user_ids: List of user UUIDs to check
            active_only: Skip deactivated users

        Returns:
            Set of user IDs that exist in the database
        """
        if not user_ids:
            return set()

        statement = select(UserDB.id).where(
            UserDB.id.in_(user_ids)  # type: ignore[attr-defined]
        )
        if active_only:
            statement = statement.where(_ACTIVE)
        return set(session.exec(statement).all())

    def get_display_labels(self, session: Session, user_ids: list[str]) -> dict[str, str]:
        """Map each existing user id to a readable label: name, else username, else the id."""
        if not user_ids:
            return {}
        statement = select(UserDB.id, UserDB.name, UserDB.username).where(
            UserDB.id.in_(user_ids)  # type: ignore[attr-defined]
        )
        return {uid: name or username or uid for uid, name, username in session.exec(statement).all()}

    def get_inactive_users(self, session: Session, user_ids: list[str]) -> dict[str, tuple[str | None, str | None]]:
        """Map id to (name, email) for the given users that exist but are not active.

        Ids of unknown or active users are absent from the result.
        """
        if not user_ids:
            return {}
        statement = select(UserDB.id, UserDB.name, UserDB.email).where(
            UserDB.id.in_(user_ids),  # type: ignore[attr-defined]
            not_(_ACTIVE),
        )
        return {uid: (name, email) for uid, name, email in session.exec(statement).all()}

    def get_user_projects(self, session: Session, user_id: str) -> list[UserProject]:
        """Get user's project access list

        Args:
            session: Database session
            user_id: User UUID

        Returns:
            List of UserProject objects
        """
        statement = select(UserProject).where(UserProject.user_id == user_id).order_by(UserProject.project_name)
        return list(session.exec(statement).all())

    def get_user_knowledge_bases(self, session: Session, user_id: str) -> list[str]:
        """Get user's knowledge base access list

        Args:
            session: Database session
            user_id: User UUID

        Returns:
            List of knowledge base names
        """
        statement = (
            select(UserKnowledgeBase).where(UserKnowledgeBase.user_id == user_id).order_by(UserKnowledgeBase.kb_name)
        )
        kbs = session.exec(statement).all()
        return [kb.kb_name for kb in kbs]

    def get_projects_for_users(self, session: Session, user_ids: list[str]) -> dict[str, list[UserProject]]:
        """Batch fetch projects for multiple users

        Args:
            session: Database session
            user_ids: List of user UUIDs

        Returns:
            Dict mapping user_id to list of UserProject objects
        """
        if not user_ids:
            return {}

        # Use SQLAlchemy's in_() operator for filtering
        statement = (
            select(UserProject)
            .where(UserProject.user_id.in_(user_ids))  # type: ignore[attr-defined]
            .order_by(UserProject.user_id, UserProject.project_name)
        )
        projects = session.exec(statement).all()

        # Group by user_id
        result: dict[str, list[UserProject]] = {}
        for project in projects:
            if project.user_id not in result:
                result[project.user_id] = []
            result[project.user_id].append(project)

        return result

    # ===========================================
    # Async methods (AsyncSession)
    # ===========================================

    async def query_users_by_uuid(self, session: AsyncSession, uuids: list[str]) -> Result:
        """Query users by UUID list.

        Args:
            session: Async database session
            uuids: List of user UUIDs to query

        Returns:
            SQLAlchemy Result with id, email, username, name columns
        """
        stmt = select(UserDB.id, UserDB.email, UserDB.username, UserDB.name).where(UserDB.id.in_(uuids))
        return await session.execute(stmt)

    async def query_users_by_uuid_batched(
        self, session: AsyncSession, uuids: set[str], batch_size: int
    ) -> Iterator[Row[tuple[str, str, str, str | None]]]:
        """Query users by UUID set in batches to avoid query size limits.

        Args:
            session: Async database session
            uuids: Set of user UUIDs to query
            batch_size: Max UUIDs per batch

        Returns:
            Chain of Result objects from all batches
        """
        uuid_list = list(uuids)
        batches = [uuid_list[i : i + batch_size] for i in range(0, len(uuid_list), batch_size)]
        return itertools.chain(
            *await asyncio.gather(*[self.query_users_by_uuid(session, uuid_batch) for uuid_batch in batches])
        )

    async def query_users_by_name(self, session: AsyncSession, names: list[str], lower_names: list[str]) -> Result:
        """Query users by username, display name, or email (case-insensitive).

        Args:
            session: Async database session
            names: List of exact names (username/display name) to match
            lower_names: List of lowercase emails to match

        Returns:
            SQLAlchemy Result with id, email, username, name columns
        """
        stmt = select(UserDB.id, UserDB.email, UserDB.username, UserDB.name).where(
            or_(
                UserDB.username.in_(names),
                UserDB.name.in_(names),
                func.lower(UserDB.email).in_(lower_names),
            )
        )
        return await session.execute(stmt)

    async def query_users_by_name_batched(
        self, session: AsyncSession, names: set[str], lower_names: set[str], batch_size: int
    ) -> Iterator[Row[tuple[str, str, str, str | None]]]:
        """Query users by name/email in batches to avoid query size limits.

        Args:
            session: Async database session
            names: Set of exact names (username/display name) to match
            lower_names: Set of lowercase emails to match
            batch_size: Max identifiers per batch

        Returns:
            Chain of Result objects from all batches
        """
        names_list = list(names)
        lower_names_list = list(lower_names)
        batches = [
            (names_list[i : i + batch_size], lower_names_list[i : i + batch_size])
            for i in range(0, max(len(names_list), len(lower_names_list)), batch_size)
        ]
        return itertools.chain(
            *await asyncio.gather(
                *[
                    self.query_users_by_name(session, names_batch, lower_names_batch)
                    for names_batch, lower_names_batch in batches
                ]
            )
        )

    async def afind_users_by_identifiers(
        self, session: AsyncSession, identifiers: set[str], batch_size: int = MAX_POSTGRES_QUERY_ARGUMENTS
    ) -> dict[str, "_UserFields"]:
        """Bulk-lookup full user records for a set of raw identifiers (UUIDs, usernames, display names).

        Returns a mapping from each input identifier to a _UserFields record.
        Identifiers that cannot be resolved are omitted from the result.
        """
        uuids = {v for v in identifiers if self._is_uuid(v)}
        names = identifiers - uuids
        mapping: dict[str, _UserFields] = {}

        if uuids:
            rows = await self.query_users_by_uuid_batched(session, uuids, batch_size)
            for r in rows:
                rec = _UserFields(id=r.id, email=r.email, username=r.username, name=r.name)
                mapping[r.id] = rec
        if names:
            lower_names = {n.lower() for n in names}
            # Each name batch produces 3× bind params (username IN, name IN, email IN),
            # so divide by 3 to stay under asyncpg's 32767 hard limit.
            name_batch_size = max(1, batch_size // 3)
            rows = await self.query_users_by_name_batched(session, names, lower_names, name_batch_size)
            for r in rows:
                rec = _UserFields(id=r.id, email=r.email, username=r.username, name=r.name)
                if r.username in names:
                    mapping[r.username] = rec
                if r.name in names:
                    mapping[r.name] = rec
                matched_email = next((n for n in names if n.lower() == r.email.lower()), None)
                if matched_email:
                    mapping[matched_email] = rec

        return mapping

    async def aget_by_id(self, session: AsyncSession, user_id: str) -> Optional[UserDB]:
        """Get user by ID (async)"""
        statement = select(UserDB).where(UserDB.id == user_id)
        result = await session.execute(statement)
        return result.scalars().first()

    async def aget_users_by_ids(self, session: AsyncSession, user_ids: set[str]) -> dict[str, UserDB]:
        """Get non-deleted users by IDs in batched queries (async). Non-UUID ids are ignored."""
        return await self._aget_non_deleted_users_by_ids(session, [uid for uid in user_ids if self._is_uuid(uid)])

    async def aget_users_by_exact_ids(self, session: AsyncSession, user_ids: set[str]) -> dict[str, UserDB]:
        """Get non-deleted users whose stored ``User.id`` equals one of the ids (async), in batched queries.

        Unlike aget_users_by_ids, ids are not checked for UUID format, because local-auth users can be stored
        with non-UUID ids. Matches on ``User.id`` only, never on email or username.
        """
        return await self._aget_non_deleted_users_by_ids(session, list(user_ids))

    async def _aget_non_deleted_users_by_ids(self, session: AsyncSession, ids: list[str]) -> dict[str, UserDB]:
        """Shared chunked ``id IN (...) AND deleted_at IS NULL`` lookup. Runs no query for an empty list."""
        users: dict[str, UserDB] = {}
        for start in range(0, len(ids), MAX_POSTGRES_QUERY_ARGUMENTS):
            chunk = ids[start : start + MAX_POSTGRES_QUERY_ARGUMENTS]
            statement = select(UserDB).where(UserDB.id.in_(chunk), UserDB.deleted_at.is_(None))
            result = await session.execute(statement)
            users.update({u.id: u for u in result.scalars().all()})
        return users

    async def aget_by_email(self, session: AsyncSession, email: str) -> Optional[UserDB]:
        """Get user by email, case-insensitive (async)"""
        statement = select(UserDB).where(func.lower(UserDB.email) == email.lower())
        result = await session.execute(statement)
        return result.scalars().first()

    async def aget_active_by_id(self, session: AsyncSession, user_id: str) -> Optional[UserDB]:
        """Get active user by ID (async)"""
        statement = select(UserDB).where(UserDB.id == user_id, _ACTIVE)
        result = await session.execute(statement)
        return result.scalars().first()

    async def acreate(self, session: AsyncSession, user: UserDB) -> UserDB:
        """Create a new user (async)"""
        now = datetime.now(UTC).replace(tzinfo=None)
        if not user.date:
            user.date = now
        if not user.update_date:
            user.update_date = now

        session.add(user)
        await session.flush()
        await session.refresh(user)
        return user

    async def aupdate(self, session: AsyncSession, user_id: str, **fields) -> Optional[UserDB]:
        """Update user fields (async)"""
        user = await self.aget_by_id(session, user_id)
        if not user:
            return None

        for field, value in fields.items():
            if hasattr(user, field):
                setattr(user, field, value)

        user.update_date = datetime.now(UTC).replace(tzinfo=None)
        session.add(user)
        await session.flush()
        await session.refresh(user)
        return user

    async def aupdate_last_login(self, session: AsyncSession, user_id: str) -> bool:
        """Update user's last login timestamp (async)"""
        user = await self.aget_by_id(session, user_id)
        if not user:
            return False

        now = datetime.now(UTC).replace(tzinfo=None)
        user.last_login_at = now
        user.update_date = now
        session.add(user)
        await session.flush()
        return True

    async def aquery_active_users(
        self,
        session: AsyncSession,
        search: Optional[str] = None,
        projects: Optional[list[str]] = None,
        exclude_user_type: str | None = None,
        limit: int | None = None,
        condition: Any = None,
    ) -> list["UserDB"]:
        """Return active, non-deleted users, optionally filtered by text search and/or projects.

        Args:
            session: Async database session
            search: Optional ILIKE pattern applied to email, username, and name
            projects: Optional list of project names to filter by
            exclude_user_type: If set, exclude users with this user_type from results
            limit: Optional maximum number of rows, applied in SQL
            condition: Optional extra SQL condition on ``UserDB`` (for example a named-grant recipient rule)

        Returns:
            List of UserDB instances ordered by name then username
        """
        from codemie.rest_api.models.user_management import UserProject

        stmt = select(UserDB).where(_ACTIVE)  # noqa: E712
        if exclude_user_type:
            stmt = stmt.where(UserDB.user_type != exclude_user_type)
        if condition is not None:
            stmt = stmt.where(condition)
        if search:
            escaped = escape_like_wildcards(search)
            pattern = f"%{escaped}%"
            stmt = stmt.where(
                or_(
                    UserDB.email.ilike(pattern, escape="\\"),
                    UserDB.username.ilike(pattern, escape="\\"),
                    UserDB.name.ilike(pattern, escape="\\"),
                )
            )
        if projects:
            stmt = stmt.join(UserProject).where(UserProject.project_name.in_(projects)).distinct()
        stmt = stmt.order_by(UserDB.name, UserDB.username)
        if limit is not None:
            stmt = stmt.limit(limit)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    def _apply_filters(
        query, search: Optional[str], filters: UserListFilters, *, exclude_service_accounts: bool = False
    ):
        """Apply search text and structured filters to a UserDB SELECT query.

        Deactivated users are included unless filters.is_active narrows the result.
        """
        if search:
            escaped = escape_like_wildcards(search)
            pattern = f"%{escaped}%"
            query = query.where(
                or_(
                    UserDB.email.ilike(pattern, escape="\\"),
                    UserDB.username.ilike(pattern, escape="\\"),
                    UserDB.name.ilike(pattern, escape="\\"),
                )
            )

        if filters.user_type:
            query = query.where(UserDB.user_type == filters.user_type)
        elif exclude_service_accounts:
            query = query.where(UserDB.user_type != SERVICE_ACCOUNT_USER_TYPE)

        if filters.is_active is not None:
            query = query.where(_ACTIVE if filters.is_active else not_(_ACTIVE))

        if filters.is_auditor is not None:
            query = query.where(UserDB.is_auditor == filters.is_auditor)

        if filters.platform_role == PlatformRole.PLATFORM_ADMIN and filters.projects:
            return UserRepository._apply_platform_admin_project_filter(query, filters.projects)
        elif filters.platform_role == PlatformRole.USER and filters.projects:
            return UserRepository._apply_user_project_filter(query, filters.projects)

        if filters.platform_role:
            query = UserRepository._apply_platform_role_filter(query, filters.platform_role)

        if filters.projects:
            project_exists = (
                select(UserProject.id)
                .where(
                    UserProject.user_id == UserDB.id,
                    UserProject.project_name.in_(filters.projects),  # type: ignore[attr-defined]
                )
                .exists()
            )
            query = query.where(project_exists)

        if filters.budgets:
            from codemie.service.budget.budget_models import UserBudgetAssignment

            budget_exists = (
                select(UserBudgetAssignment.user_id)
                .where(
                    UserBudgetAssignment.user_id == UserDB.id,
                    UserBudgetAssignment.budget_id.in_(filters.budgets),  # type: ignore[attr-defined]
                )
                .exists()
            )
            query = query.where(budget_exists)

        return query

    @staticmethod
    def _apply_platform_role_filter(query, role: PlatformRole):
        """Return query with a WHERE clause matching the given platform role.

        Roles are mutually exclusive:
        - ADMIN           → is_admin = true
        - PLATFORM_ADMIN  → NOT admin AND has at least one project-admin membership
        - USER            → NOT admin AND no project-admin membership
        """
        if role == PlatformRole.ADMIN:
            return query.where(UserDB.is_admin)

        is_project_admin = (
            select(UserProject.id).where(UserProject.user_id == UserDB.id, UserProject.is_project_admin).exists()
        )
        if role == PlatformRole.PLATFORM_ADMIN:
            return query.where(~UserDB.is_admin, is_project_admin)

        return query.where(~UserDB.is_admin, ~is_project_admin)

    @staticmethod
    def _apply_platform_admin_project_filter(query, projects: list[str]):
        """Filter users who are project admin specifically on one of the given projects.

        Used when platform_role=platform_admin and a projects filter are both provided.
        Replaces the independent role + projects filters with a single combined subquery.
        """
        is_admin_on_projects = (
            select(UserProject.id)
            .where(
                UserProject.user_id == UserDB.id,
                UserProject.is_project_admin,
                UserProject.project_name.in_(projects),
            )
            .exists()
        )
        return query.where(is_admin_on_projects)

    @staticmethod
    def _apply_user_project_filter(query, projects: list[str]):
        """Filter users who are regular members (not project admins) in one of the given projects.

        Used when platform_role=user and a projects filter are both provided.
        Replaces the independent role + projects filters with a single combined subquery.
        """
        is_user_on_projects = (
            select(UserProject.id)
            .where(
                UserProject.user_id == UserDB.id,
                UserProject.is_project_admin.is_(False),
                UserProject.project_name.in_(projects),
            )
            .exists()
        )
        return query.where(is_user_on_projects)

    @staticmethod
    def _is_uuid(val: str) -> bool:
        try:
            uuid.UUID(val)
            return True
        except (ValueError, TypeError, AttributeError):
            return False


# Singleton instance
user_repository = UserRepository()
