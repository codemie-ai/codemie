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

"""User management service for CRUD and admin operations.

Handles user management including:
- User CRUD operations (create, read, update, deactivate)
- User listing with pagination and filters
- SuperAdmin bootstrap
- Admin-level user operations
"""

from __future__ import annotations

from datetime import datetime, UTC
from typing import Literal, Optional
from uuid import uuid4

from sqlmodel import Session

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.core.event_loop import run_coroutine_blocking
from codemie.core.exceptions import ExtendedHTTPException
from codemie.enterprise.mcp_auth.dependencies import enqueue_mcp_auth_cleanup
from codemie.repository.user_repository import user_repository
from codemie.rest_api.security.permissions import is_admin_or_maintainer
from codemie.rest_api.security.user import User, resolve_membership_default
from codemie.rest_api.security.user_type_validator import (
    SERVICE_ACCOUNT_USER_TYPE,
    VALID_USER_TYPES,
    _describe_valid_user_types,
)
from codemie.service.user.active_user import require_active_user
from codemie.service.user.authentication_service import invalidate_user_from_cache
from codemie.rest_api.models.user_management import (
    AdminUserListItem,
    CodeMieUserDetail,
    PaginatedUserListResponse,
    PaginationInfo,
    PlatformRole,
    ProjectInfo,
    UserBudgetAssignmentInfo,
    UserDB,
    UserListFilters,
)
from codemie.service.activity.activity_models import (
    ActivityDomain,
    ActivityEntityType,
    ActivityEventCreate,
    UserManagementEvent,
)
from codemie.service.activity.activity_repository import activity_event_repository
from codemie.service.budget.budget_enums import BudgetCategory
from codemie.service.budget.daily_reset_reconciliation_service import daily_budget_reset_reconciliation_service
from codemie.service.spend.budget_period import budget_period_range
from codemie.service.spend.coverage import SpendResult, TimeRange
from codemie.service.spend.identity_bridge import aliases_for_user
from codemie.service.spend.ledger import PersonalHolder
from codemie.service.spend.rendering import RenderedSpend, render_spend
from codemie.service.spend.spend_service import spend_service


_USER_NOT_FOUND = "User not found"
_ACCESS_DENIED = "Access denied"

#: Identifies one budget assignment in the spend lookup: the same triple the assignment row is
#: keyed by, so a user's per-category figures cannot be confused with one another.
_AssignmentKey = tuple[str, str, str]

#: What an assignment the port never answered for renders as - no figure, and unavailable rather
#: than merely blank, because a blank number alone is what a client shows as "nothing spent".
_NO_SPEND = render_spend(None)


async def _consumed_per_period(
    holders_by_period: dict[TimeRange, list[PersonalHolder]],
) -> dict[TimeRange, dict[PersonalHolder, SpendResult]]:
    """One batched port read per distinct period, all within a single trip onto the app loop."""
    return {
        period: await spend_service.consumed_for_holders(holders, period)
        for period, holders in holders_by_period.items()
    }


def _assignment_holder(user: UserDB, assignment, budget) -> tuple[TimeRange, PersonalHolder] | None:
    """The period and holder one assignment is read under, or None when there is no figure to ask for."""
    try:
        category = BudgetCategory(assignment.category)
    except ValueError:
        logger.warning(
            f"Skipping spend figure for unknown budget category: user_id={user.id}, "
            f"category={assignment.category}, budget_id={assignment.budget_id}"
        )
        return None

    period = (
        budget_period_range(
            budget_reset_at=budget.budget_reset_at,
            budget_duration=budget.budget_duration,
            pinned_reset_at=budget.pinned_reset_at,
            pinned_period_start=budget.pinned_period_start,
            effective_from=assignment.spend_reset_at,
        )
        if budget
        else None
    )
    if period is None:
        # No derivable budget period means no figure to ask for - not a zero.
        return None

    # The user rows are already loaded, so the alias set costs no query.
    holder = PersonalHolder(
        user_id=user.id,
        category=category,
        aliases=aliases_for_user(user.username, user.email),
    )
    return period, holder


def _reconcile_overdue_resets(session: Session, budget_assignments_map: dict[str, list[tuple]]) -> None:
    """Reconcile the listed budgets' overdue reset instants before any period is derived from them.

    Each moved instant is reloaded into the budget already loaded, which both the figure's period and
    the displayed reset date read (see `refresh_overdue`). Synchronous for the reason
    `_current_spending_by_assignment` is.
    """
    budgets = {
        budget.budget_id: budget
        for assignments in budget_assignments_map.values()
        for _, budget in assignments
        if budget is not None
    }
    moved = run_coroutine_blocking(
        daily_budget_reset_reconciliation_service.refresh_overdue(list(budgets.values())),
        on_timeout="admin user list budget reset refresh",
    )
    for budget_id in moved or ():
        session.refresh(budgets[budget_id], ["budget_reset_at"])


def _current_spending_by_assignment(
    users: list[UserDB],
    budget_assignments_map: dict[str, list[tuple]],
) -> dict[_AssignmentKey, RenderedSpend]:
    """What the spend port said per budget assignment: the consumed figure and both annotations.

    A key absent from the result and a key whose figure is None mean the same thing - no figure
    exists - and neither is ever a zero: a measured zero is a real figure and only it may render as
    0. Callers read an absent key as `_NO_SPEND` so the annotation reaches the row too.

    Synchronous because `list_users` and its FastAPI handler are, and making them async would ripple
    through a sync-session call chain; the bridge runs the read on the app's own loop instead.
    """
    holders_by_period: dict[TimeRange, list[PersonalHolder]] = {}
    keys_by_holder: dict[tuple[TimeRange, PersonalHolder], list[_AssignmentKey]] = {}

    for user in users:
        for assignment, budget in budget_assignments_map.get(user.id, []):
            placed = _assignment_holder(user, assignment, budget)
            if placed is None:
                continue
            period, holder = placed
            holders_by_period.setdefault(period, []).append(holder)
            keys_by_holder.setdefault((period, holder), []).append((user.id, assignment.category, assignment.budget_id))

    if not holders_by_period:
        return {}

    results = run_coroutine_blocking(_consumed_per_period(holders_by_period), on_timeout="admin user list spend read")
    if results is None:
        # The bridge timed out, so every figure is absent. Absent is never zero, and the empty map
        # makes every assignment read as unavailable rather than as a silently blank number.
        return {}

    spend_by_assignment: dict[_AssignmentKey, RenderedSpend] = {}
    for (period, holder), keys in keys_by_holder.items():
        rendered = render_spend(results.get(period, {}).get(holder))
        for key in keys:
            spend_by_assignment[key] = rendered
    return spend_by_assignment


class UserManagementService:
    """Service for user management business logic."""

    # ===========================================
    # User CRUD (Core Operations)
    # ===========================================

    @staticmethod
    def create_local_user(
        session: Session,
        email: str,
        username: str,
        password: str,
        name: Optional[str] = None,
        is_admin: bool = False,
        is_maintainer: bool = False,
        is_auditor: bool = False,
        actor: Optional[User] = None,
    ) -> UserDB:
        """Create a local user (admin only)

        Args:
            session: Database session
            email: User email
            username: Username
            password: Plain text password
            name: Display name
            is_admin: Grant admin status
            is_auditor: Grant auditor status
            actor: Admin creating the user; snapshotted on the event. None for system-initiated creation (bootstrap)

        Returns:
            Created UserDB
        """
        from codemie.service.password_service import password_service

        # Validate password
        if len(password) < config.PASSWORD_MIN_LENGTH:
            raise ExtendedHTTPException(
                code=400, message=f"Password must be at least {config.PASSWORD_MIN_LENGTH} characters"
            )

        # Check duplicates
        if user_repository.exists_by_email(session, email):
            raise ExtendedHTTPException(code=409, message="Email already registered")

        if user_repository.exists_by_username(session, username):
            raise ExtendedHTTPException(code=409, message="Username already taken")

        if is_maintainer:
            is_admin = True

        user = UserDB(
            id=str(uuid4()),
            email=email,
            username=username,
            name=name or username,
            password_hash=password_service.hash_password(password),
            auth_source="local",
            email_verified=True,  # Admin-created users are pre-verified
            is_active=True,
            is_admin=is_admin,
            is_maintainer=is_maintainer,
            is_auditor=is_auditor,
            project_limit=None if is_admin else config.USER_PROJECT_LIMIT,  # Admins always have unlimited (NULL)
        )

        user = user_repository.create(session, user)

        activity_event_repository.insert(
            ActivityEventCreate(
                domain=ActivityDomain.USER_MANAGEMENT,
                event_type=UserManagementEvent.USER_CREATED,
                entity_type=ActivityEntityType.USER,
                entity_id=user.id,
                entity_label=user.name or user.email,
                project_name=None,
                actor_id=actor.id if actor else None,
                actor_email=actor.email if actor else None,
                actor_display_name=(actor.name or None) if actor else None,
            ),
            session,
        )

        return user

    @staticmethod
    def get_user_by_id(session: Session, user_id: str) -> Optional[UserDB]:
        """Get user by ID"""
        return user_repository.get_by_id(session, user_id)

    @staticmethod
    def get_user_by_email(session: Session, email: str) -> Optional[UserDB]:
        """Get user by email"""
        return user_repository.get_by_email(session, email)

    @staticmethod
    def get_user_with_relationships(
        session: Session, user_id: str, requesting_user_id: str, is_admin: bool, is_project_admin: bool = False
    ) -> Optional[CodeMieUserDetail]:
        """Get user with full details for admin view

        Story 10: Filters personal projects based on visibility rules.
        Story 18: Filters projects for project admins (only show projects where admin is member).

        Args:
            session: Database session
            user_id: Target user ID
            requesting_user_id: User requesting the detail (for visibility filtering)
            is_admin: Whether requesting user is admin
            is_project_admin: Whether requesting user is project admin (Story 18)

        Returns:
            CodeMieUserDetail or None
        """
        from codemie.repository.user_project_repository import user_project_repository

        user = user_repository.get_by_id(session, user_id)
        if not user:
            return None

        # Story 18: Different filtering for project admins vs admins
        if is_admin:
            # Admins see all projects (Story 10 visibility filtering)
            visible_projects = user_project_repository.get_visible_projects_for_user(
                session, user_id, requesting_user_id, is_admin
            )
        elif is_project_admin:
            # Project admins see only projects where they are members (Story 18)
            visible_projects = user_project_repository.get_admin_visible_projects_for_user(
                session, user_id, requesting_user_id
            )
        else:
            # Regular users should not reach here (caught at API layer)
            visible_projects = []

        # The default comes from all memberships: a hidden personal project still outranks visible ones.
        default_project = resolve_membership_default(
            user_project_repository.get_by_user_id(session, user_id), user.email
        )
        projects = [
            ProjectInfo(
                name=up.project_name,
                is_project_admin=up.is_project_admin,
                is_default=up.project_name == default_project,
            )
            for up in visible_projects
        ]

        # Fetch user's knowledge bases (no filtering - shown in full)
        knowledge_bases = user_repository.get_user_knowledge_bases(session, user_id)

        return CodeMieUserDetail(
            id=user.id,
            username=user.username,
            email=user.email,
            name=user.name,
            picture=user.picture,
            user_type=user.user_type,
            is_active=user.is_active and user.deleted_at is None,
            is_admin=user.is_admin,
            is_maintainer=user.is_maintainer,
            is_auditor=user.is_auditor,
            auth_source=user.auth_source,
            email_verified=user.email_verified,
            last_login_at=user.last_login_at,
            projects=projects,
            project_limit=user.project_limit,
            knowledge_bases=knowledge_bases,
            date=user.date,
            update_date=user.update_date,
            deleted_at=user.deleted_at,
        )

    @staticmethod
    def update_user(session: Session, user_id: str, actor_user: User, **fields) -> Optional[UserDB]:
        """Update user fields (admin action)

        Args:
            session: Database session
            user_id: Target user UUID
            actor_user: User performing the action (for audit)
            **fields: Fields to update

        Returns:
            Updated UserDB or None
        """
        user = user_repository.update(session, user_id, **fields)

        if user:
            role_fields = {k: fields[k] for k in ("is_admin", "is_maintainer", "project_limit") if k in fields}
            role_detail = ", ".join(f"{k}={v}" for k, v in role_fields.items())
            suffix = f", {role_detail}" if role_detail else ""
            logger.info(
                f"user_updated: actor_user_id={actor_user.id}, target_user_id={user_id}{suffix}, domain=user_management"
            )
            activity_event_repository.insert(
                ActivityEventCreate(
                    domain=ActivityDomain.USER_MANAGEMENT,
                    event_type=UserManagementEvent.USER_UPDATED,
                    entity_type=ActivityEntityType.USER,
                    entity_id=user_id,
                    entity_label=user.name or user.email,
                    actor_id=actor_user.id,
                    attributes=dict(fields) or None,
                    project_name=None,
                    actor_email=actor_user.email,
                    actor_display_name=actor_user.name or None,
                ),
                session,
            )

        return user

    @staticmethod
    def deactivate_user(session: Session, user_id: str, actor_user: User) -> UserDB:
        """Deactivate (soft delete) user

        Args:
            session: Database session
            user_id: Target user UUID
            actor_user: User performing the action

        Returns:
            Deactivated UserDB

        Raises:
            ExtendedHTTPException: 404 if not found, 403 if self, rank, last admin or last maintainer
        """
        user = user_repository.get_by_id(session, user_id)
        if not user:
            raise ExtendedHTTPException(code=404, message=_USER_NOT_FOUND)

        UserManagementService._check_status_change_allowed(session, user, actor_user.id, "deactivate")

        if user.is_maintainer and user_repository.count_active_maintainers(session) <= 1:
            logger.warning(
                f"blocked_last_maintainer_deactivation: actor_user_id={actor_user.id}, "
                f"target_user_id={user_id}, action=deactivate, domain=user_management"
            )
            raise ExtendedHTTPException(
                code=403,
                message="Cannot deactivate last maintainer - assign another maintainer first",
            )

        # Last admin protection
        if user.is_admin:
            count = user_repository.count_active_admins(session)
            if count <= 1:
                msg = (
                    f"blocked_last_admin_deactivation: actor_user_id={actor_user.id}, "
                    f"target_user_id={user_id}, action=deactivate, "
                    f"timestamp={datetime.now(UTC)}, domain=user_management"
                )
                logger.warning(msg)
                raise ExtendedHTTPException(
                    code=403, message="Cannot deactivate last admin - system must have at least one admin"
                )

        # Soft delete
        user_repository.soft_delete(session, user_id)

        activity_event_repository.insert(
            ActivityEventCreate(
                domain=ActivityDomain.USER_MANAGEMENT,
                event_type=UserManagementEvent.USER_DEACTIVATED,
                entity_type=ActivityEntityType.USER,
                entity_id=user_id,
                entity_label=user.name or user.email,
                actor_id=actor_user.id,
                project_name=None,
                actor_email=actor_user.email,
                actor_display_name=actor_user.name or None,
            ),
            session,
        )

        # Refresh user
        return user_repository.get_by_id(session, user_id)

    @staticmethod
    def _enforce_list_users_visibility(
        session: Session, requesting_user_id: str, resolved_filters: UserListFilters
    ) -> bool:
        """Apply non-privileged visibility rules for list_users.

        Returns:
            True if service accounts must be excluded from the query (user_type left unset and the
            caller is not admin of every listed project).

        Raises:
            ExtendedHTTPException: 403 if the caller filters by a project they are not a member of,
                or lists service accounts by project without being that project's admin
        """
        from codemie.repository.user_project_repository import user_project_repository

        admin_projects = (
            {up.project_name for up in user_project_repository.get_admin_projects(session, requesting_user_id)}
            if resolved_filters.projects
            else set()
        )
        listed_projects = set(resolved_filters.projects or [])

        if resolved_filters.user_type == SERVICE_ACCOUNT_USER_TYPE:
            if not listed_projects or not listed_projects <= admin_projects:
                raise ExtendedHTTPException(
                    code=403,
                    message="Access denied: service accounts can only be listed by project admins of that project",
                )
            return False

        if listed_projects:
            member_projects = user_project_repository.get_project_names_for_user(session, requesting_user_id)
            if not listed_projects <= member_projects:
                raise ExtendedHTTPException(
                    code=403, message="Access denied: you can only list members of your projects"
                )

        if resolved_filters.user_type is not None:
            return False

        # Leaving user_type unset must not silently surface service accounts (and their
        # budget_assignments) to a caller who never asked for, or was vetted for, them.
        # A project admin listing only projects they administer already sees those members.
        return not (listed_projects and listed_projects <= admin_projects)

    @staticmethod
    def reactivate_user(session: Session, user_id: str, actor_user_id: str) -> None:
        """Reactivate a deactivated user.

        Stages the reactivation and the user's missing project budget shares in the session
        only: no event, no log, no commit.

        Args:
            session: Database session
            user_id: Target user UUID
            actor_user_id: User performing the action

        Raises:
            ExtendedHTTPException: 404 if not found, 403 if self or rank, 409 if the user is already fully active
        """
        from codemie.repository.user_project_repository import user_project_repository
        from codemie.service.project.project_assignment_service import ProjectAssignmentService

        user = user_repository.get_by_id(session, user_id)
        if not user:
            raise ExtendedHTTPException(code=404, message=_USER_NOT_FOUND)

        UserManagementService._check_status_change_allowed(session, user, actor_user_id, "reactivate")

        # Either flag indicating deactivation makes the user reactivatable
        if user.is_active and user.deleted_at is None:
            raise ExtendedHTTPException(code=409, message="User is already active")

        user_repository.reactivate(session, user_id)

        # Shares are split among active members only, so a budget created while the user was
        # deactivated has none for them; this is what adding them to the project would do.
        for membership in user_project_repository.get_by_user_id(session, user_id):
            ProjectAssignmentService._sync_project_budget_member_added(
                session, membership.project_name, user_id, actor_user_id
            )

    @staticmethod
    def list_users(  # noqa: PLR0913 - flat keyword args mirror the call sites; a wrapper only moves the count
        session: Session,
        requesting_user_id: str,
        is_project_admin: bool,
        page: int = 0,
        per_page: int = 20,
        search: Optional[str] = None,
        filters: Optional[UserListFilters] = None,
        *,
        is_privileged: bool = False,
        sort_by: Literal["name"] | None = None,
        sort_order: Literal["asc", "desc"] = "asc",
    ) -> PaginatedUserListResponse:
        """List users with pagination and filters

        Args:
            session: Database session
            requesting_user_id: User requesting the list (for visibility filtering)
            is_project_admin: Whether requesting user is admin or project admin
            page: Page number (0-indexed)
            per_page: Items per page
            search: Search term
            filters: Structured filter object (projects, user_type, platform_role)
            is_privileged: Whether requesting user is admin, maintainer or auditor (may list any project)
            sort_by: Optional sort field ("name"); default is A to Z by name (falls back to username),
                ties broken by email then id
            sort_order: Direction for sort_by ("asc" or "desc"); ignored without sort_by

        Returns:
            PaginatedUserListResponse

        Raises:
            ExtendedHTTPException: 403 if a non-privileged caller filters by a project they are not a member of,
                or lists service accounts by project without being that project's admin
        """
        from codemie.repository.user_project_repository import user_project_repository

        resolved_filters = filters or UserListFilters()
        if not resolved_filters.user_type:
            # An empty string must be treated like an unset filter, not like a distinct type that
            # skips both the explicit service-account guard and the exclusion default below.
            resolved_filters = resolved_filters.model_copy(update={"user_type": None})
        exclude_service_accounts = False

        if not is_privileged:
            exclude_service_accounts = UserManagementService._enforce_list_users_visibility(
                session, requesting_user_id, resolved_filters
            )

        # With projects present, the membership guard above has already run.
        if (
            not is_project_admin
            and resolved_filters.platform_role == PlatformRole.ADMIN
            and not resolved_filters.projects
        ):
            raise ExtendedHTTPException(code=403, message="Access denied: only admins can filter by admin role")

        total = user_repository.count_users(
            session, search, resolved_filters, exclude_service_accounts=exclude_service_accounts
        )
        users = user_repository.query_users(
            session,
            search,
            resolved_filters,
            page,
            per_page,
            sort_by=sort_by,
            sort_order=sort_order,
            exclude_service_accounts=exclude_service_accounts,
        )

        if not users:
            return PaginatedUserListResponse(
                data=[], pagination=PaginationInfo(total=total, page=page, per_page=per_page)
            )

        user_ids = [u.id for u in users]
        projects_map = user_repository.fetch_projects_map(session, user_ids)
        budget_assignments_map = user_repository.fetch_budget_assignments_map(session, user_ids)
        _reconcile_overdue_resets(session, budget_assignments_map)
        spend_by_assignment = _current_spending_by_assignment(users, budget_assignments_map)
        # Every assignment row is paired with what the port said about it, so the response model reads
        # the figure and both its annotations from one lookup and cannot emit the figure without them.
        annotated_assignments = {
            u.id: [
                (a, b, spend_by_assignment.get((u.id, a.category, a.budget_id), _NO_SPEND))
                for a, b in budget_assignments_map.get(u.id, [])
            ]
            for u in users
        }

        # Story 10 Code Review R2: Filter pre-fetched projects_map instead of re-querying per user
        # This prevents per-user query amplification while applying visibility rules
        filtered_projects_map = user_project_repository.filter_visible_projects_from_map(
            session, projects_map, requesting_user_id, is_project_admin
        )

        # Defaults come from the unfiltered memberships, so hidden projects still decide them.
        default_projects = {u.id: resolve_membership_default(projects_map.get(u.id, []), u.email) for u in users}

        items = [
            AdminUserListItem(
                id=u.id,
                username=u.username,
                email=u.email,
                name=u.name,
                user_type=u.user_type,
                is_active=u.is_active and u.deleted_at is None,
                is_admin=u.is_admin,
                is_maintainer=u.is_maintainer,
                is_auditor=u.is_auditor,
                auth_source=u.auth_source,
                last_login_at=u.last_login_at,
                projects=[
                    ProjectInfo(
                        name=up.project_name,
                        is_project_admin=up.is_project_admin,
                        is_default=up.project_name == default_projects[u.id],
                    )
                    for up in filtered_projects_map.get(u.id, [])
                ],
                budget_assignments=[
                    UserBudgetAssignmentInfo(
                        category=a.category,
                        budget_id=a.budget_id,
                        budget_name=b.name if b else None,
                        max_budget=b.max_budget if b else None,
                        budget_duration=b.budget_duration if b else None,
                        budget_reset_at=b.budget_reset_at if b else None,
                        # Absent by default: no figure is a real answer and must not become 0.
                        current_spending=spend.figure,
                        spend_unavailable=spend.unavailable,
                        spend_partial=spend.partial,
                        spend_missing_amount=spend.missing_amount,
                    )
                    for a, b, spend in annotated_assignments[u.id]
                ],
                date=u.date,
            )
            for u in users
        ]

        return PaginatedUserListResponse(
            data=items, pagination=PaginationInfo(total=total, page=page, per_page=per_page)
        )

    # ===========================================
    # Bootstrap
    # ===========================================

    @staticmethod
    def bootstrap_superadmin(session: Session, email: str, password: str) -> Optional[UserDB]:
        """Bootstrap SuperAdmin if none exists

        Args:
            session: Database session
            email: SuperAdmin email
            password: SuperAdmin password

        Returns:
            Created UserDB or None if already exists
        """
        superadmin_name = "System Administrator"

        count = user_repository.count_active_admins(session)
        if count > 0:
            existing = user_repository.get_by_email(session, email)
            if existing and existing.name != superadmin_name:
                user_repository.update(session, str(existing.id), name=superadmin_name)
            return None

        return UserManagementService.create_local_user(
            session,
            email=email,
            username="admin",
            password=password,
            name=superadmin_name,
            is_admin=True,
            is_maintainer=True,
        )

    @staticmethod
    def bootstrap_superadmin_startup(email: str, password: str) -> Optional[UserDB]:
        """Bootstrap SuperAdmin during application startup

        Manages database session internally.
        Used by application startup code, not routers.

        Args:
            email: SuperAdmin email
            password: SuperAdmin password

        Returns:
            Created UserDB or None if already exists

        Raises:
            Exception: Propagates any errors to caller (caller decides how to handle)
        """
        from codemie.clients.postgres import get_session

        with get_session() as session:
            superadmin = UserManagementService.bootstrap_superadmin(session, email, password)

            if superadmin:
                superadmin_id = superadmin.id
                # Expunge before commit to preserve loaded attributes for the caller
                # It is legitimate, because flush/refresh is called inside bootstrap_superadmin...create() method
                session.expunge(superadmin)
                session.commit()
                logger.info(f"superadmin_bootstrapped: target_user_id={superadmin_id}, domain=user_management")
                return superadmin
            else:
                logger.info("superadmin_bootstrap_skipped: domain=user_management")
                return None

    @staticmethod
    def count_active_admins(session: Session) -> int:
        """Count active admins"""
        return user_repository.count_active_admins(session)

    @staticmethod
    def update_last_login(session: Session, user_id: str) -> bool:
        """Update user's last login timestamp"""
        return user_repository.update_last_login(session, user_id)

    # ===========================================
    # Router-Facing Flows (Admin User Management)
    # ===========================================

    @staticmethod
    def restrict_deactivated_visibility(user: User, filters: UserListFilters) -> UserListFilters:
        """Force active-only for callers who may not see deactivated accounts.

        Super admins, maintainers and auditors keep the inclusive default, and so do project
        admins filtering by projects they all administer (they clean up deactivated members).
        """
        if user.is_admin_or_maintainer or getattr(user, "is_auditor", False):
            return filters
        if filters.projects and all(p in user.admin_project_names for p in filters.projects):
            return filters
        return filters.model_copy(update={"is_active": True})

    @staticmethod
    def list_users_with_flow(  # noqa: PLR0913 - flat keyword args mirror the call sites
        requesting_user_id: str,
        is_project_admin: bool,
        page: int = 0,
        per_page: int = 20,
        search: Optional[str] = None,
        filters: Optional[UserListFilters] = None,
        *,
        is_privileged: bool = False,
        sort_by: Literal["name"] | None = None,
        sort_order: Literal["asc", "desc"] = "asc",
    ) -> PaginatedUserListResponse:
        """List users with pagination and filters

        Handles complete flow with session management.

        Story 10: Requires user context for visibility filtering.

        Args:
            requesting_user_id: User requesting the list (for visibility filtering)
            is_project_admin: Whether requesting user is admin or project admin
            page: Page number (0-indexed)
            per_page: Items per page
            search: Search term
            filters: Structured filter object (projects, user_type, platform_role)
            is_privileged: Whether requesting user is admin, maintainer or auditor (may list any project)
            sort_by: Optional sort field ("name"); default is A to Z by name (falls back to username),
                ties broken by email then id
            sort_order: Direction for sort_by ("asc" or "desc"); ignored without sort_by

        Returns:
            PaginatedUserListResponse
        """
        from codemie.clients.postgres import get_session

        with get_session() as session:
            return UserManagementService.list_users(
                session,
                requesting_user_id=requesting_user_id,
                is_project_admin=is_project_admin,
                page=page,
                per_page=per_page,
                search=search,
                filters=filters,
                is_privileged=is_privileged,
                sort_by=sort_by,
                sort_order=sort_order,
            )

    @staticmethod
    def get_user_detail(
        user_id: str, requesting_user_id: str, is_admin: bool, is_project_admin: bool = False
    ) -> CodeMieUserDetail:
        """Get user detail by ID

        Handles complete flow with session management.

        Story 10: Requires user context for visibility filtering.
        Story 18: Project admin can view users in projects they admin (with filtered response).

        Args:
            user_id: Target user UUID
            requesting_user_id: User requesting the detail (for visibility filtering)
            is_admin: Whether requesting user is admin
            is_project_admin: Whether requesting user is project admin (Story 18)

        Returns:
            CodeMieUserDetail

        Raises:
            ExtendedHTTPException: If user not found
        """
        from codemie.clients.postgres import get_session

        with get_session() as session:
            user_detail = UserManagementService.get_user_with_relationships(
                session, user_id, requesting_user_id, is_admin, is_project_admin
            )

            if not user_detail:
                raise ExtendedHTTPException(code=404, message=_USER_NOT_FOUND)

            return user_detail

    @staticmethod
    def create_local_user_with_flow(  # noqa: PLR0913 - flat keyword args mirror the call sites; a wrapper only moves the count
        email: str,
        username: str,
        password: str,
        name: Optional[str] = None,
        is_admin: bool = False,
        is_maintainer: bool = False,
        is_auditor: bool = False,
        actor_user_id: str = "system",
        actor: Optional[User] = None,
    ) -> CodeMieUserDetail:
        """Create local user (admin action)

        Handles complete user creation flow with session management.
        Manages database session internally.

        Args:
            email: User email
            username: Username
            password: Plain text password
            name: Display name
            is_admin: Grant admin status
            is_auditor: Grant auditor status
            actor_user_id: User performing the action
            actor: The acting admin, snapshotted on the USER_CREATED event

        Returns:
            CodeMieUserDetail with full user information

        Raises:
            ExtendedHTTPException: Various error conditions
        """
        from codemie.clients.postgres import get_session

        with get_session() as session:
            is_admin, is_maintainer = UserManagementService._validate_role_change_permissions(
                session, actor_user_id, is_admin, is_maintainer
            )

            new_user = UserManagementService.create_local_user(
                session,
                email=email,
                username=username,
                password=password,
                name=name,
                is_admin=is_admin,
                is_maintainer=is_maintainer,
                is_auditor=is_auditor,
                actor=actor,
            )

            # Extract values before commit to avoid expired attribute access
            new_user_id = new_user.id

            session.commit()

            from codemie.service.budget.budget_service import budget_service

            budget_service.schedule_default_budget_provisioning(new_user_id, username)

            logger.info(
                f"user_created: actor_user_id={actor_user_id}, target_user_id={new_user_id}, domain=user_management"
            )

            # Story 10: Get actor's admin status for visibility filtering
            actor = user_repository.get_by_id(session, actor_user_id)
            actor_is_admin = is_admin_or_maintainer(actor) if actor else False

            return UserManagementService.get_user_with_relationships(
                session, new_user_id, actor_user_id, actor_is_admin
            )

    # ===========================================
    # Private Helper Methods (Complexity Reduction)
    # ===========================================

    @staticmethod
    def _validate_admin_revocation(
        session: Session, user: UserDB, user_id: str, actor_user_id: str, is_admin: Optional[bool]
    ) -> None:
        """Validate admin revocation attempt (Story 5).

        Args:
            session: Database session (needed for count_active_admins)
            user: Current user object (already fetched)
            user_id: Target user UUID
            actor_user_id: User performing the action
            is_admin: New admin status

        Raises:
            ExtendedHTTPException: 403 if self-revocation or last admin revocation
        """
        if is_admin is not None and not is_admin and user.is_admin:
            # Attempting to revoke admin status from current admin
            # Rule 1: Self-revocation blocked
            if actor_user_id == user_id:
                msg = (
                    f"blocked_self_revocation: actor_user_id={actor_user_id}, "
                    f"target_user_id={user_id}, action=revoke_self, "
                    f"timestamp={datetime.now(UTC)}, domain=user_management"
                )
                logger.warning(msg)
                raise ExtendedHTTPException(code=403, message="Cannot revoke own admin status")

            # Rule 2: Last admin protection
            count = user_repository.count_active_admins(session)
            if count <= 1:
                msg = (
                    f"blocked_last_admin_revocation: actor_user_id={actor_user_id}, "
                    f"target_user_id={user_id}, action=revoke_last, "
                    f"timestamp={datetime.now(UTC)}, domain=user_management"
                )
                logger.warning(msg)
                raise ExtendedHTTPException(
                    code=403,
                    message="Cannot revoke last admin - system must have at least one admin",
                )

    @staticmethod
    def _normalize_role_updates(
        is_admin: Optional[bool], is_maintainer: Optional[bool]
    ) -> tuple[Optional[bool], Optional[bool]]:
        """Normalize role updates while enforcing maintainer implies admin."""
        if is_maintainer:
            is_admin = True

        if is_admin is False and is_maintainer:
            raise ExtendedHTTPException(code=400, message="Maintainers must also be admins")

        return is_admin, is_maintainer

    @staticmethod
    def _reject_idp_admin_change(
        session: Session, user_id: str, requested_is_admin: bool | None, requested_is_maintainer: bool | None = None
    ) -> None:
        """In IDP managed mode the Admin role comes from the identity provider and cannot be changed here.

        Not rejected: a value equal to the stored one (clients echo the current flags back), and
        is_admin=True for a user who is or becomes a maintainer, since a maintainer is always an admin.
        Maintainer and Auditor stay editable: they are platform roles.
        """
        if not config.IDP_MANAGED_ENABLED or requested_is_admin is None:
            return
        target = user_repository.get_by_id(session, user_id)
        if target is None or bool(target.is_admin) == requested_is_admin:
            return
        will_be_maintainer = bool(target.is_maintainer) if requested_is_maintainer is None else requested_is_maintainer
        if requested_is_admin and will_be_maintainer:
            return
        raise ExtendedHTTPException(
            code=403,
            message="The Admin role is controlled by the identity provider.",
            details="Change the user's admin role in the identity provider instead.",
        )

    @staticmethod
    def _validate_role_change_permissions(
        session: Session,
        actor_user_id: str,
        is_admin: bool | None,
        is_maintainer: bool | None,
    ) -> tuple[bool | None, bool | None]:
        """Require maintainer privileges for admin/maintainer role changes."""
        is_admin, is_maintainer = UserManagementService._normalize_role_updates(is_admin, is_maintainer)

        if is_admin is None and is_maintainer is None:
            return None, None

        actor_user = user_repository.get_by_id(session, actor_user_id)
        if not actor_user:
            raise ExtendedHTTPException(
                code=403,
                message=_ACCESS_DENIED,
                details="Actor user not found in database",
            )

        if not actor_user.is_maintainer:
            raise ExtendedHTTPException(
                code=403,
                message=_ACCESS_DENIED,
                details="Only maintainers can modify admin or maintainer roles",
                help="Contact a maintainer to request platform role changes",
            )

        return is_admin, is_maintainer

    @staticmethod
    def _check_status_change_allowed(session: Session, target: UserDB, actor_user_id: str, action: str) -> None:
        """Rules shared by deactivation and reactivation, whichever route reaches them.

        Nobody changes their own status, and only a maintainer acts on a maintainer account
        (same rank rule as role changes). Admin accounts are open to admins and maintainers.
        """
        if target.id == actor_user_id:
            # A deactivated admin can still hold a cached session on another instance for the cache TTL
            raise ExtendedHTTPException(code=403, message=f"You cannot {action} your own account")
        if not target.is_maintainer:
            return
        actor = user_repository.get_by_id(session, actor_user_id)
        if not actor or not actor.is_maintainer:
            raise ExtendedHTTPException(
                code=403,
                message=_ACCESS_DENIED,
                details=f"Only maintainers can {action} a maintainer",
                help=f"Contact a maintainer to {action} this account",
            )

    @staticmethod
    def _auto_manage_project_limit(user: UserDB, user_id: str, is_admin: Optional[bool]) -> tuple[bool, Optional[int]]:
        """Auto-manage project_limit on role changes (Story 6).

        Args:
            user: Current user object (already fetched)
            user_id: Target user UUID
            is_admin: New admin status (None if not changing)

        Returns:
            Tuple of (auto_set_limit: bool, auto_limit_value: Optional[int])
        """
        auto_set_limit = False
        auto_limit_value = None

        if is_admin is not None and user.is_admin != is_admin:
            # Role is changing
            auto_set_limit = True
            if is_admin:
                # Promotion: set to NULL (unlimited)
                auto_limit_value = None
                logger.info(
                    f"project_limit_auto_management: target_user_id={user_id},"
                    f" action=promotion, limit=NULL, domain=user_management"
                )
            else:
                # Demotion: set to default (3)
                auto_limit_value = 3
                logger.info(
                    f"project_limit_auto_management: target_user_id={user_id},"
                    f" action=demotion, limit=3, domain=user_management"
                )

        return auto_set_limit, auto_limit_value

    @staticmethod
    def _build_updates_dict(
        name: Optional[str],
        picture: Optional[str],
        email: Optional[str],
        user_type: Optional[str],
        is_admin: Optional[bool],
        is_maintainer: Optional[bool],
        is_auditor: Optional[bool],
        project_limit: Optional[int],
        auto_set_limit: bool,
        auto_limit_value: Optional[int],
        user_id: str,
        project_limit_provided: bool = False,
    ) -> dict:
        """Build update dictionary with project_limit and user_type handling (Story 6, 8, F-15).

        Args:
            name: New name
            picture: New picture URL
            email: New email
            user_type: New user type (Story 8)
            is_admin: New admin status
            is_maintainer: New maintainer status
            is_auditor: New auditor status
            project_limit: Explicit project_limit value
            auto_set_limit: Whether auto-management triggered
            auto_limit_value: Auto-managed limit value
            user_id: Target user UUID (for logging)
            project_limit_provided: Whether project_limit was explicitly in request body (F-15)

        Returns:
            Dict of fields to update
        """
        updates = {}
        if name is not None:
            updates["name"] = name
        if picture is not None:
            updates["picture"] = picture
        if email is not None:
            updates["email"] = email
        if user_type is not None:
            updates["user_type"] = user_type
        if is_admin is not None:
            updates["is_admin"] = is_admin
        if is_maintainer is not None:
            updates["is_maintainer"] = is_maintainer
        if is_auditor is not None:
            updates["is_auditor"] = is_auditor

        # Story 6 + F-15: Apply project_limit changes
        # INVARIANT: Super admins MUST have project_limit=NULL (unlimited)
        # Priority: auto-management for admin promotion > explicit > auto-management for demotion
        if auto_set_limit and auto_limit_value is None:
            # Promotion to admin: FORCE project_limit=None (invariant enforcement)
            updates["project_limit"] = None
            if project_limit is not None:
                logger.warning(
                    f"project_limit_override_ignored: target_user_id={user_id},"
                    f" value={project_limit}, domain=user_management"
                )
        elif project_limit is not None:
            # Explicit non-None project_limit provided (validated above)
            updates["project_limit"] = project_limit
        elif project_limit_provided:
            # F-15: Explicit null sent (validated above — only admins allowed)
            updates["project_limit"] = None
        elif auto_set_limit:
            # Auto-managed demotion (project_limit=3)
            updates["project_limit"] = auto_limit_value

        return updates

    @staticmethod
    def _validate_project_limit(
        user: UserDB,
        user_id: str,
        actor_user_id: str,
        project_limit: Optional[int],
        project_limit_provided: bool = False,
    ) -> None:
        """Validate manual project_limit modification (Story 6, F-15).

        Args:
            user: Current user object (already fetched)
            user_id: Target user UUID
            actor_user_id: User performing the action
            project_limit: New project_limit value
            project_limit_provided: Whether project_limit was explicitly in request body

        Raises:
            ExtendedHTTPException: 403 if admin modifying own limit
            ExtendedHTTPException: 400 if negative value or invalid null for non-super-admin
        """
        if project_limit is not None:
            # Rule 1: Super admin cannot modify own project_limit
            if actor_user_id == user_id and is_admin_or_maintainer(user):
                raise ExtendedHTTPException(
                    code=403, message="Super admins cannot modify their own project limit (always unlimited)"
                )

            # Rule 2: Validate negative values
            if project_limit < 0:
                raise ExtendedHTTPException(
                    code=400, message="Invalid project_limit: must be non-negative integer or NULL"
                )
        elif project_limit_provided:
            # F-15: Explicit null sent — only admins may have unlimited
            if not user.is_admin:
                raise ExtendedHTTPException(code=400, message="Only admins can have unlimited project_limit (NULL)")

    @staticmethod
    def _resolve_actor_admin_status(session: Session, actor_user_id: str, user_type: Optional[str]) -> bool:
        """Resolve actor's admin status for user_type validation (Story 8).

        Args:
            session: Database session
            actor_user_id: Actor user UUID
            user_type: New user_type value (triggers actor lookup if not None)

        Returns:
            True if actor is admin, False otherwise

        Raises:
            ExtendedHTTPException: 403 if actor not found when user_type change requested
        """
        if user_type is None:
            return False
        actor_user = user_repository.get_by_id(session, actor_user_id)
        if not actor_user:
            raise ExtendedHTTPException(
                code=403,
                message=_ACCESS_DENIED,
                details="Actor user not found in database",
            )
        return is_admin_or_maintainer(actor_user)

    @staticmethod
    def _validate_user_and_auto_manage(
        session: Session,
        user_id: str,
        actor_user_id: str,
        is_admin: Optional[bool],
        project_limit: Optional[int],
        project_limit_provided: bool,
    ) -> tuple[bool, Optional[int]]:
        """Validate user changes and auto-manage project limits (Stories 5, 6, F-15).

        Args:
            session: Database session
            user_id: Target user UUID
            actor_user_id: Actor user UUID
            is_admin: New admin status
            project_limit: Explicit project_limit value
            project_limit_provided: Whether project_limit was in request body

        Returns:
            Tuple of (auto_set_limit, auto_limit_value)

        Raises:
            ExtendedHTTPException: 404 if user not found, 403 on validation failures
        """
        user = user_repository.get_by_id(session, user_id)
        if not user:
            raise ExtendedHTTPException(code=404, message=_USER_NOT_FOUND)

        UserManagementService._validate_admin_revocation(session, user, user_id, actor_user_id, is_admin)

        if project_limit is not None or project_limit_provided:
            UserManagementService._validate_project_limit(
                user, user_id, actor_user_id, project_limit, project_limit_provided
            )

        auto_set_limit, auto_limit_value = (False, None)
        if is_admin is not None:
            auto_set_limit, auto_limit_value = UserManagementService._auto_manage_project_limit(user, user_id, is_admin)

        return auto_set_limit, auto_limit_value

    @staticmethod
    def _validate_conditional_field_editability(
        username: Optional[str], email: Optional[str], user_type: Optional[str], actor_is_admin: bool
    ) -> None:
        """Validate conditional field editability based on system auth mode and actor role (Story 8).

        Args:
            username: New username value (should always be None)
            email: New email value (conditional: local mode only)
            user_type: New user_type value (conditional: admin in local mode only)
            actor_is_admin: Whether the actor performing the action is an admin

        Raises:
            ExtendedHTTPException: 400 if field cannot be edited, 403 if insufficient permissions
        """
        # Rule 1: username is immutable - cannot be changed by anyone (Story 8)
        if username is not None:
            raise ExtendedHTTPException(
                code=400,
                message="Username cannot be changed",
                details="Username is an immutable identifier and cannot be modified",
            )

        # Rule 2: email is conditional - editable only in local auth mode (Story 8)
        if email is not None and config.IDP_PROVIDER != "local":
            raise ExtendedHTTPException(
                code=400,
                message="Email cannot be changed in IDP mode",
                details=f"Email is managed by identity provider ({config.IDP_PROVIDER}). "
                "Only local auth mode allows email changes.",
            )

        # Rule 3: user_type is conditional - editable by admin only (all auth modes)
        if user_type is not None and not actor_is_admin:
            raise ExtendedHTTPException(
                code=403,
                message="Insufficient permissions to change user type",
                details="Only admins can modify user_type field",
                help="Contact an admin to request user type changes",
            )

    @staticmethod
    def _validate_username_and_email_editability(username: Optional[str], email: Optional[str]) -> None:
        """Validate field editability checks that must run before user_type validation."""
        UserManagementService._validate_conditional_field_editability(
            username=username,
            email=email,
            user_type=None,
            actor_is_admin=True,
        )

    @staticmethod
    def _validate_user_type(user_type: Optional[str]) -> Optional[str]:
        """Validate and normalize user_type value (Story 8).

        Args:
            user_type: User type value to validate

        Returns:
            Normalized user_type (lowercase) or None

        Raises:
            ExtendedHTTPException: 400 if invalid user_type
        """
        if user_type is None:
            return None

        # Normalize to lowercase
        normalized = user_type.lower().strip()

        # Validate allowed values
        if normalized not in VALID_USER_TYPES:
            raise ExtendedHTTPException(
                code=400,
                message="Invalid user_type",
                details=f"user_type must be one of {_describe_valid_user_types()}",
            )

        return normalized

    @staticmethod
    def _handle_deactivation_flow(session: Session, user_id: str, actor_user: User) -> CodeMieUserDetail:
        """Handle user deactivation as separate flow (complexity reduction).

        Args:
            session: Database session
            user_id: Target user UUID
            actor_user: User performing the action

        Returns:
            CodeMieUserDetail after deactivation

        Raises:
            ExtendedHTTPException: 404, 403 from deactivate_user
        """
        UserManagementService.deactivate_user(session, user_id, actor_user)
        session.commit()
        UserManagementService._after_status_change(user_id, actor_user.id, "user_deactivated", cleanup_mcp=True)

        # Story 10: Get actor's admin status for visibility filtering
        actor = user_repository.get_by_id(session, actor_user.id)
        actor_is_admin = actor.is_admin if actor else False

        return UserManagementService.get_user_with_relationships(session, user_id, actor_user.id, actor_is_admin)

    @staticmethod
    def update_user_fields(
        user_id: str,
        actor_user: User,
        name: Optional[str] = None,
        picture: Optional[str] = None,
        email: Optional[str] = None,
        username: Optional[str] = None,
        user_type: Optional[str] = None,
        is_admin: Optional[bool] = None,
        is_maintainer: Optional[bool] = None,
        is_auditor: Optional[bool] = None,
        is_active: bool | None = None,
        project_limit: int | None = None,
        project_limit_provided: bool = False,
    ) -> CodeMieUserDetail:
        """Update user fields (admin action)

        Handles complete user update flow with session management.
        Special handling for is_active: deactivation only; reactivation is done via
        POST /v1/admin/users/{user_id}/reactivate.

        Admin Protection:
        - Self-revocation blocked: admin cannot revoke own status
        - Last admin protection: cannot revoke last admin's status

        Conditional Field Editability (Story 8):
        - username: Immutable - cannot be changed by anyone
        - email: Editable only in local auth mode (IDP mode: error)
        - user_type: Editable by admin in all auth modes

        Args:
            user_id: Target user UUID
            actor_user: User performing the action
            name: New name
            picture: New picture URL
            email: New email (Story 8: local mode only)
            username: Username cannot be changed (Story 8: always rejected)
            user_type: New user type (Story 8: local mode only, 'regular', 'external', or 'service_account')
            is_admin: New admin status
            is_maintainer: New maintainer status
            is_auditor: New auditor status
            is_active: Deactivation only (False allowed, True raises 400 pointing to the reactivate endpoint)
            project_limit: Max shared projects (Story 6). Auto-managed on role changes.
                NULL/unlimited for admins, non-negative integers for regular users

        Returns:
            CodeMieUserDetail with updated information

        Raises:
            ExtendedHTTPException: Various error conditions (400, 403, 404)
        """
        from codemie.clients.postgres import get_session

        actor_user_id = actor_user.id
        with get_session() as session:
            # Handle deactivation as separate flow (early exit reduces complexity)
            if is_active is not None:
                if is_active:
                    raise ExtendedHTTPException(
                        code=400,
                        message="Cannot reactivate user via update. Use POST /v1/admin/users/{user_id}/reactivate.",
                    )
                return UserManagementService._handle_deactivation_flow(session, user_id, actor_user)

            # Granting a platform role to a deactivated user is refused; revoking stays allowed for cleanup
            if is_admin or is_maintainer or is_auditor:
                require_active_user(session, user_id, user_repository)

            # Story 8: Resolve actor's admin status for user_type validation
            actor_is_admin = UserManagementService._resolve_actor_admin_status(session, actor_user_id, user_type)

            UserManagementService._reject_idp_admin_change(session, user_id, is_admin, is_maintainer)

            is_admin, is_maintainer = UserManagementService._validate_role_change_permissions(
                session, actor_user_id, is_admin, is_maintainer
            )

            # Story 8: Validate immutable/IDP-constrained fields first so they win precedence
            UserManagementService._validate_username_and_email_editability(username, email)

            # Story 8: Validate and normalize user_type
            normalized_user_type = UserManagementService._validate_user_type(user_type)

            # Story 8: Validate conditional field editability (auth mode and role dependent)
            UserManagementService._validate_conditional_field_editability(None, None, user_type, actor_is_admin)

            # Run validations and auto-management (Stories 5, 6, F-15)
            auto_set_limit, auto_limit_value = (False, None)
            if is_admin is not None or project_limit is not None or project_limit_provided:
                auto_set_limit, auto_limit_value = UserManagementService._validate_user_and_auto_manage(
                    session, user_id, actor_user_id, is_admin, project_limit, project_limit_provided
                )

            # Build and apply updates
            updates = UserManagementService._build_updates_dict(
                name=name,
                picture=picture,
                email=email,
                user_type=normalized_user_type,
                is_admin=is_admin,
                is_maintainer=is_maintainer,
                is_auditor=is_auditor,
                project_limit=project_limit,
                auto_set_limit=auto_set_limit,
                auto_limit_value=auto_limit_value,
                user_id=user_id,
                project_limit_provided=project_limit_provided,
            )

            if not updates:
                raise ExtendedHTTPException(
                    code=400,
                    message="No fields to update",
                    details="At least one field must be provided for update operation",
                    help=(
                        "Provide one or more fields: name, picture, email, "
                        "user_type, is_admin, is_maintainer, project_limit"
                    ),
                )

            updated_user = UserManagementService.update_user(session, user_id, actor_user, **updates)

            if not updated_user:
                raise ExtendedHTTPException(code=404, message=_USER_NOT_FOUND)

            session.commit()

            invalidate_user_from_cache(user_id)

            # Story 10: Get actor's admin status for visibility filtering
            actor = user_repository.get_by_id(session, actor_user_id)
            actor_is_admin = is_admin_or_maintainer(actor) if actor else False

            return UserManagementService.get_user_with_relationships(session, user_id, actor_user_id, actor_is_admin)

    @staticmethod
    def deactivate_user_flow(user_id: str, actor_user: User) -> dict[str, str]:
        """Deactivate user (admin action)

        Handles complete user deactivation flow with session management.

        Args:
            user_id: Target user UUID
            actor_user: User performing the action

        Returns:
            Dict with "message"

        Raises:
            ExtendedHTTPException: Various error conditions
        """
        from codemie.clients.postgres import get_session

        with get_session() as session:
            UserManagementService.deactivate_user(session, user_id, actor_user)
            session.commit()
            UserManagementService._after_status_change(user_id, actor_user.id, "user_deactivated", cleanup_mcp=True)

            return {"message": "User deactivated successfully"}

    @staticmethod
    def reactivate_user_flow(user_id: str, actor_user: User) -> CodeMieUserDetail:
        """Reactivate user (admin action)

        The USER_REACTIVATED event is staged in the same session as the reactivation and
        committed atomically with it. Logging and cache invalidation happen only after a
        successful commit.

        Args:
            user_id: Target user UUID
            actor_user: User performing the action

        Returns:
            CodeMieUserDetail of the reactivated user

        Raises:
            ExtendedHTTPException: 404 if not found, 403 if self or rank, 409 if already active
        """
        from codemie.clients.postgres import get_session

        with get_session() as session:
            UserManagementService.reactivate_user(session, user_id, actor_user.id)
            target = user_repository.get_by_id(session, user_id)

            activity_event_repository.insert(
                ActivityEventCreate(
                    domain=ActivityDomain.USER_MANAGEMENT,
                    event_type=UserManagementEvent.USER_REACTIVATED,
                    entity_type=ActivityEntityType.USER,
                    entity_id=user_id,
                    entity_label=target.name or target.email,
                    project_name=None,
                    actor_id=actor_user.id,
                    actor_email=actor_user.email,
                    actor_display_name=actor_user.name or None,
                ),
                session,
            )
            session.commit()
            UserManagementService._after_status_change(user_id, actor_user.id, "user_reactivated")

            actor = user_repository.get_by_id(session, actor_user.id)
            actor_is_admin = is_admin_or_maintainer(actor) if actor else False

            return UserManagementService.get_user_with_relationships(session, user_id, actor_user.id, actor_is_admin)

    @staticmethod
    def _after_status_change(user_id: str, actor_user_id: str, event: str, *, cleanup_mcp: bool = False) -> None:
        """Post-commit steps shared by deactivation and reactivation; must never fail the request."""
        if cleanup_mcp:
            UserManagementService._schedule_mcp_auth_cleanup_after_commit(user_id)
        try:
            invalidate_user_from_cache(user_id)
        except Exception:
            logger.exception(f"Failed to invalidate auth cache: target_user_id={user_id}")
        logger.info(f"{event}: actor_user_id={actor_user_id}, target_user_id={user_id}, domain=user_management")

    @staticmethod
    def _schedule_mcp_auth_cleanup_after_commit(user_id: str) -> None:
        # Story 1.8 approved deviation from architecture.md#Credential Lifecycle Trigger Architecture
        # (NFR29, NFR30, FR53): that design assumed an existing reusable user-lifecycle hook
        # registry, but current code inspection found no such shared hook in this codebase, so
        # MCP auth cleanup is scheduled directly from the committed deactivation paths here.
        enqueue_mcp_auth_cleanup(user_id)


# Singleton instance
user_management_service = UserManagementService()
