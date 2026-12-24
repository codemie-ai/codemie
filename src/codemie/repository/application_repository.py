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

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Optional
from uuid import UUID

from sqlalchemy import false, literal, union_all, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import BooleanClauseList, ColumnElement
from sqlalchemy.sql.selectable import Select
from sqlmodel import Session, and_, case, func, or_, select

from codemie.configs.logger import logger
from codemie.core.db_utils import escape_like_wildcards
from codemie.core.models import Application, CostCenter
from codemie.rest_api.models.user_management import UserProject
from codemie.service.budget.budget_models import ProjectBudgetAssignment
from codemie.utils.shared_database_read import SharedDatabaseRead


@dataclass(frozen=True)
class CliAnalyticsFilter:
    """Keep only projects whose CLI analytics setting is `enabled`, limited to the projects the viewer may see.

    The scope (`global_view`, `project_names`) is part of the filter, so a filter without a scope cannot be built.
    """

    enabled: bool
    global_view: bool
    project_names: frozenset[str]


@dataclass(frozen=True)
class ProjectListFilters:
    """Which projects a listing returns."""

    search: str | None = None
    has_assigned_budgets: bool = False
    budget_category: str | None = None
    cost_center_ids: list[UUID] | None = None
    cli_analytics: CliAnalyticsFilter | None = None


@dataclass(frozen=True)
class ProjectListPage:
    """Which slice of a listing to return, in what order, and whether its rows carry resource counters.

    The repository reads the slice and the order; `include_counters` is read by the service that enriches the rows.
    """

    page: int = 0
    per_page: int = 20
    sort_by: str | None = None
    sort_order: str | None = None
    include_counters: bool = True


def _personal_projects_named(names: list[str]) -> tuple[ColumnElement[bool], ...]:
    """Which applications are personal projects named in `names` - one definition for every lookup by name."""
    return (
        Application.name.in_(names),
        Application.project_type == Application.ProjectType.PERSONAL.value,
    )


class ApplicationRepository:
    """Repository for application/project management (sync SQLModel)"""

    def __init__(self) -> None:
        self._active_project_reads = SharedDatabaseRead[str, Application | None]()

    @staticmethod
    def _build_visibility_condition(user_id: str) -> BooleanClauseList:
        """Build SQL condition for non-super-admin project visibility.

        Visibility source of truth:
        - Personal project visibility is based on `applications.created_by`.
        - Shared project visibility is based on membership in `user_projects`.
        - Soft-deleted projects (deleted_at IS NOT NULL) are excluded.

        Args:
            user_id: User ID to build visibility condition for

        Returns:
            SQLAlchemy BooleanClauseList (AND clause)
        """
        user_memberships = select(UserProject.project_name).where(UserProject.user_id == user_id)
        return and_(
            Application.deleted_at.is_(None),
            or_(
                and_(Application.project_type == "personal", Application.created_by == user_id),
                and_(Application.project_type == "shared", Application.name.in_(user_memberships)),
            ),
        )

    @staticmethod
    def _apply_search_filters(
        statement: Select[tuple[Application]], search: Optional[str]
    ) -> Select[tuple[Application]]:
        """Apply search WHERE conditions without ordering.

        Code Review R4: Separated from _apply_search to allow count queries without ORDER BY.

        OR-matches both COALESCE(display_name, name) and the raw technical name so a
        project is discoverable by either field (EPMCDME-13637). Also matches description.

        Args:
            statement: Base SELECT statement
            search: Optional search string (substring match on display_name, name, description)

        Returns:
            Modified SELECT statement with search filters only (no ordering)
        """
        if not search:
            return statement

        escaped_query = escape_like_wildcards(search)
        display_or_name = func.coalesce(Application.display_name, Application.name)
        return statement.where(
            or_(
                display_or_name == search,
                display_or_name.ilike(f"%{escaped_query}%", escape="\\"),
                Application.name == search,
                Application.name.ilike(f"%{escaped_query}%", escape="\\"),
                Application.description.ilike(f"%{escaped_query}%", escape="\\"),
            )
        )

    @staticmethod
    def _apply_search(statement: Select[tuple[Application]], search: Optional[str]) -> Select[tuple[Application]]:
        """Apply exact-first + wildcard-safe search conditions with ordering.

        Code Review R4: Now delegates to _apply_search_filters + adds ordering.
        Code Review R1: Ordering is composed to ensure stability:
        - When search is provided: exact match first, then fuzzy matches
        - Stable secondary ordering (date desc, name asc) applied by caller

        Args:
            statement: Base SELECT statement
            search: Optional search string (substring match on name)

        Returns:
            Modified SELECT statement with search filters and ordering
        """
        statement = ApplicationRepository._apply_search_filters(statement, search)
        if not search:
            return statement

        display_or_name = func.coalesce(Application.display_name, Application.name)
        return statement.order_by(case((or_(display_or_name == search, Application.name == search), 1), else_=2))

    @staticmethod
    def _apply_assigned_budget_filter(
        statement: Select[tuple[Application]],
        has_assigned_budgets: bool = False,
        budget_category: str | None = None,
    ) -> Select[tuple[Application]]:
        """Filter projects by active assigned project budgets when requested."""
        if not has_assigned_budgets and budget_category is None:
            return statement

        conditions = [
            ProjectBudgetAssignment.project_name == Application.name,
            ProjectBudgetAssignment.deleted_at.is_(None),
        ]
        if budget_category is not None:
            conditions.append(ProjectBudgetAssignment.budget_category == budget_category)

        assigned_budget_exists = select(ProjectBudgetAssignment.id).where(*conditions).exists()
        return statement.where(assigned_budget_exists)

    @staticmethod
    def _apply_cost_center_filter(
        statement: Select[tuple[Application]], cost_center_ids: list[UUID] | None
    ) -> Select[tuple[Application]]:
        """Filter projects assigned to any selected cost center."""
        if not cost_center_ids:
            return statement
        return statement.where(Application.cost_center_id.in_(cost_center_ids))

    @staticmethod
    def _apply_cli_analytics_filter(
        statement: Select[tuple[Application]], cli_analytics: CliAnalyticsFilter | None
    ) -> Select[tuple[Application]]:
        """Filter by the CLI analytics setting, limited to projects whose setting the viewer may see.

        No-op only without a filter. A non-global scope with no projects matches nothing.
        """
        if cli_analytics is None:
            return statement
        statement = statement.where(Application.cli_analytics_enabled.is_(cli_analytics.enabled))
        if cli_analytics.global_view:
            return statement
        if cli_analytics.project_names:
            return statement.where(Application.name.in_(cli_analytics.project_names))
        return statement.where(false())

    def get_by_name(self, session: Session, name: str) -> Optional[Application]:
        """Get application by name

        Args:
            session: Database session
            name: Application/project name

        Returns:
            Application or None
        """
        statement = select(Application).where(Application.name == name)
        return session.exec(statement).first()

    def get_active_by_name(self, session: Session, name: str) -> Optional[Application]:
        """Get a non-soft-deleted application by name.

        Unlike get_by_name, this excludes soft-deleted projects (deleted_at IS NOT NULL).
        Use when a project must be usable, not merely present in the table.

        Args:
            session: Database session
            name: Application/project name

        Returns:
            Application if it exists and is not soft-deleted, otherwise None
        """
        statement = select(Application).where(Application.name == name, Application.deleted_at.is_(None))
        return session.exec(statement).first()

    def get_by_project_instance_id(self, session: Session, project_instance_id: UUID) -> Application | None:
        return session.exec(select(Application).where(Application.project_instance_id == project_instance_id)).first()

    def get_by_name_case_insensitive(self, session: Session, name: str) -> Optional[Application]:
        """Get application by name using case-insensitive lookup."""
        statement = select(Application).where(func.lower(Application.name) == name.lower())
        return session.exec(statement).first()

    def exists_by_name(self, session: Session, name: str) -> bool:
        """Check if application exists

        Args:
            session: Database session
            name: Application/project name

        Returns:
            True if exists, False otherwise
        """
        return self.get_by_name(session, name) is not None

    def exists_by_name_case_insensitive(self, session: Session, name: str) -> bool:
        """Check if application exists using case-insensitive lookup."""
        return self.get_by_name_case_insensitive(session, name) is not None

    def create(
        self,
        session: Session,
        name: str,
        description: Optional[str] = None,
        project_type: str = "shared",
        created_by: Optional[str] = None,
        cost_center_id: UUID | None = None,
        display_name: Optional[str] = None,
        cli_analytics_enabled: bool | None = None,
    ) -> Application:
        """Create new application

        Args:
            session: Database session
            name: Application/project name
            description: Project description
            project_type: Project type ('shared' or 'personal')
            created_by: Creator user ID
            display_name: Human-friendly display name for the project

        Returns:
            Created Application record

        Note:
            Caller should handle duplicate check or rely on DB unique constraint
            This method flushes/refreshed entity but does not commit; caller controls
            transaction boundaries and must commit/rollback atomically with related writes.
        """
        now = datetime.now()
        application = Application(
            id=name,
            name=name,
            description=description,
            project_type=project_type,
            created_by=created_by,
            cost_center_id=cost_center_id,
            display_name=display_name,
            cli_analytics_enabled=bool(cli_analytics_enabled),
            date=now,
            update_date=now,
        )
        session.add(application)
        session.flush()
        session.refresh(application)
        logger.debug(f"Created application: name={name}, project_type={project_type}, created_by={created_by}")
        return application

    def get_or_create(self, session: Session, name: str) -> Application:
        """Get existing application or create if doesn't exist

        Uses case-insensitive lookup to prevent creating duplicate applications
        that differ only in casing. Returns existing record if found (regardless
        of casing), only creates a new record when no match exists at all.

        Handles race condition where another process creates the same application
        between the check and the create operation.

        Args:
            session: Database session
            name: Application/project name

        Returns:
            Application record (existing or newly created)

        Note:
            Thread-safe implementation that handles concurrent creation attempts
        """
        # First attempt: check if exists (case-insensitive to prevent duplicate casings)
        existing = self.get_by_name_case_insensitive(session, name)
        if existing:
            return existing

        # Try to create - may fail if another process creates it concurrently
        try:
            return self.create(session, name)
        except IntegrityError as e:
            # Unique constraint violation - another process created it
            logger.debug(f"Application already exists (created by another process): name={name}")
            session.rollback()  # Rollback failed transaction

            # Retry get operation - should now exist
            existing = self.get_by_name(session, name)
            if existing:
                return existing

            # Still not found - unexpected error, re-raise original
            logger.error(f"Failed to create or retrieve application: name={name}, error={e}", exc_info=True)
            raise

    def delete_by_name(self, session: Session, name: str) -> bool:
        """Delete application by name

        Args:
            session: Database session
            name: Application/project name

        Returns:
            True if deleted, False if not found
        """
        application = self.get_by_name(session, name)
        if not application:
            return False

        session.delete(application)
        session.flush()
        logger.debug(f"Deleted application: name={name}")
        return True

    def is_personal_project(self, session: Session, project_name: str) -> bool:
        """Check if project is personal type

        Args:
            session: Database session
            project_name: Project name

        Returns:
            True if project_type='personal', False otherwise (including non-existent projects)
        """
        application = self.get_by_name(session, project_name)
        return application is not None and application.project_type == "personal"

    def list_visible_projects(
        self,
        session: Session,
        user_id: str,
        is_admin: bool,
        search: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> list[Application]:
        """List projects visible to a user, with optional search.

        - Super admins: all non-deleted projects.
        - Non-super-admins:
          - Personal projects created by the user (non-deleted).
          - Shared projects where user has membership in `user_projects` (non-deleted).
        """
        statement = select(Application)
        statement = self._apply_search(statement, search)

        if is_admin:
            statement = statement.where(Application.deleted_at.is_(None))
        else:
            statement = statement.where(self._build_visibility_condition(user_id))

        if limit is not None:
            statement = statement.limit(limit)

        return list(session.exec(statement).all())

    _SORT_COLUMN_MAP: dict = {
        "name": Application.name,
        "created_at": Application.date,
    }

    def _visible_projects_statement(
        self, user_id: str, is_admin: bool, filters: ProjectListFilters
    ) -> Select[tuple[Application]]:
        """The projects a user may see that match `filters`: no ordering, no paging."""
        statement = self._apply_search_filters(select(Application), filters.search)
        if is_admin:
            statement = statement.where(Application.deleted_at.is_(None))
        else:
            statement = statement.where(self._build_visibility_condition(user_id))
        statement = self._apply_assigned_budget_filter(
            statement,
            has_assigned_budgets=filters.has_assigned_budgets,
            budget_category=filters.budget_category,
        )
        statement = self._apply_cost_center_filter(statement, filters.cost_center_ids)
        return self._apply_cli_analytics_filter(statement, filters.cli_analytics)

    def list_visible_projects_paginated(
        self,
        session: Session,
        user_id: str,
        is_admin: bool,
        filters: ProjectListFilters | None = None,
        paging: ProjectListPage | None = None,
    ) -> tuple[list[Application], int]:
        """List projects visible to a user with pagination.

        Story 16: Project list endpoint with pagination support.

        Code Review R4: Count query uses filter-only path (no ORDER BY at all).
        Code Review R2: Ordering separated from count query for performance.
        Code Review R1: Deterministic ordering applied for stable pagination:
        - Search results: exact match first, then fuzzy matches (via _apply_search); sort_by ignored.
        - Explicit sort: sort_by/sort_order applied when no search is active.
        - Default: date desc (newest first), name asc (alphabetical tiebreaker).

        Args:
            session: Database session
            user_id: Requesting user ID
            is_admin: Whether user is super admin
            filters: Which projects to return (search, budget, cost center, CLI analytics)
            paging: Which slice to return and in what order; sort_by is 'name' or 'created_at' and is ignored
                when a search is active, sort_order is 'asc' (default) or 'desc'

        Returns:
            Tuple of (projects, total_count) where total_count reflects filtered results
        """
        filters = filters or ProjectListFilters()
        paging = paging or ProjectListPage()
        search, sort_by, sort_order = filters.search, paging.sort_by, paging.sort_order
        statement = self._visible_projects_statement(user_id, is_admin, filters)

        # Count total (with filters applied, without ANY ordering for performance)
        count_statement = select(func.count()).select_from(statement.subquery())
        total_count = session.exec(count_statement).one()

        # Data statement: the same filters + ordering
        data_statement = statement  # order_by/offset/limit return new statements; the count above is unaffected

        if sort_by and sort_by in self._SORT_COLUMN_MAP:
            col = self._SORT_COLUMN_MAP[sort_by]
            order_expr = col.desc() if sort_order == "desc" else col.asc()
            data_statement = data_statement.order_by(order_expr, Application.name.asc())
        elif search:
            # Relevance ordering takes precedence over caller-provided sort when search is active.
            # Exact match covers both COALESCE(display_name, name) and the raw technical name,
            # keeping priority consistent with _apply_search_filters' OR logic (EPMCDME-13637).
            display_or_name = func.coalesce(Application.display_name, Application.name)
            data_statement = data_statement.order_by(
                case((or_(display_or_name == search, Application.name == search), 1), else_=2),
                Application.date.desc(),
                Application.name.asc(),
            )
        else:
            data_statement = data_statement.order_by(Application.date.desc(), Application.name.asc())

        # Paginate results
        offset = paging.page * paging.per_page
        paginated_statement = data_statement.offset(offset).limit(paging.per_page)
        projects = list(session.exec(paginated_statement).all())

        return projects, int(total_count)

    def get_project_member_counts_bulk(self, session: Session, project_names: list[str]) -> dict[str, tuple[int, int]]:
        """Get user_count and admin_count for multiple projects in single query.

        Story 16: Aggregate member counts for project list response.

        Args:
            session: Database session
            project_names: List of project names to query

        Returns:
            Dict mapping project_name -> (user_count, admin_count)
        """
        if not project_names:
            return {}

        statement = (
            select(
                UserProject.project_name,
                func.count(UserProject.id).label("user_count"),
                func.sum(case((UserProject.is_project_admin, 1), else_=0)).label("admin_count"),
            )
            .where(UserProject.project_name.in_(project_names))
            .group_by(UserProject.project_name)
        )

        results = session.exec(statement).all()

        return {project_name: (int(user_count), int(admin_count)) for project_name, user_count, admin_count in results}

    def get_visible_project(
        self,
        session: Session,
        project_name: str,
        user_id: str,
        is_admin: bool,
    ) -> Optional[Application]:
        """Get a visible project by name for a user (case-insensitive match)."""
        statement = select(Application).where(func.lower(Application.name) == project_name.lower())

        if is_admin:
            statement = statement.where(Application.deleted_at.is_(None))
        else:
            statement = statement.where(self._build_visibility_condition(user_id))

        return session.exec(statement).first()

    def get_project_owner(self, session: Session, project_name: str) -> Optional[str]:
        """Get project owner (created_by field)

        Args:
            session: Database session
            project_name: Project name

        Returns:
            User ID of project creator, or None if project doesn't exist
        """
        application = self.get_by_name(session, project_name)
        return application.created_by if application else None

    def can_user_see_project(self, session: Session, project_name: str, user_id: str, is_admin: bool) -> bool:
        """Check if user can see project based on visibility rules

        Story 11 Visibility Rules:
        - Super admin can see all projects
        - Personal projects visible only to creator
        - Shared projects visible only to members

        Args:
            session: Database session
            project_name: Project name
            user_id: User ID
            is_admin: Whether user is super admin

        Returns:
            True if user can see project, False otherwise
        """
        return self.get_visible_project(session, project_name, user_id, is_admin) is not None

    def get_project_types_bulk(self, session: Session, project_names: list[str]) -> dict[str, tuple[str, str | None]]:
        """Get project types and creators for multiple projects in single query

        Story 10: Optimization to avoid N+1 queries in visibility filtering.

        Args:
            session: Database session
            project_names: List of project names

        Returns:
            Dict mapping project_name -> (project_type, created_by)
            Missing projects are excluded from result
        """
        if not project_names:
            return {}

        statement = select(Application.name, Application.project_type, Application.created_by).where(
            Application.name.in_(project_names)
        )
        results = session.exec(statement).all()

        return {name: (project_type, created_by) for name, project_type, created_by in results}

    def list_shared_projects_for_users(self, session: Session, user_ids: list[str]) -> list[Application]:
        """List distinct, non-deleted shared projects that any of the given users belong to.

        Args:
            session: Database session
            user_ids: User IDs whose project memberships are considered

        Returns:
            Applications ordered by name
        """
        if not user_ids:
            return []

        statement = (
            select(Application)
            .join(UserProject, UserProject.project_name == Application.name)
            .where(
                UserProject.user_id.in_(user_ids),  # type: ignore[attr-defined]
                Application.project_type == "shared",
                Application.deleted_at.is_(None),
            )
            .distinct()
            .order_by(Application.name)
        )
        return list(session.exec(statement).all())

    def count_shared_projects_created_by_user(self, session: Session, user_id: str) -> int:
        """Count shared projects created by a user for project_limit enforcement.

        Args:
            session: Database session
            user_id: User ID (creator)

        Returns:
            Count of user-created shared projects.
        """
        statement = (
            select(func.count(Application.id))
            .where(Application.created_by == user_id)
            .where(Application.project_type == "shared")
            .where(Application.deleted_at.is_(None))
        )

        result = session.exec(statement).one()
        return int(result)

    def update_fields(
        self,
        session: Session,
        project_name: str,
        new_name: str | None = None,
        new_description: str | None = None,
    ) -> Application:
        """Update mutable fields of an Application record.

        Args:
            session: Database session
            project_name: Current project name (used to load the record)
            new_name: If provided, sets Application.name (not the PK id column)
            new_description: If provided, sets Application.description

        Returns:
            Updated Application instance (flushed, not committed)

        Note:
            For renames, caller must cascade UserProject.project_name before calling this.
        """
        project = self.get_by_name(session, project_name)
        if new_name is not None:
            project.name = new_name
        if new_description is not None:
            project.description = new_description
        project.update_date = datetime.now(UTC)
        session.add(project)
        session.flush()
        session.refresh(project)
        logger.debug(f"Updated application fields: name={project.name}")
        return project

    def get_project_entity_counts_bulk(self, session: Session, project_names: list[str]) -> dict[str, dict]:
        """Bulk-count the assets of each project.

        Hosted applications are counted in every lifecycle state except purged. Runs a single UNION ALL
        query across all entity types instead of one query per type. Lazy imports are used to avoid
        circular-import risk.

        Args:
            session: Database session
            project_names: List of project names to query

        Returns:
            Dict mapping project_name -> {"assistants_count": N, "workflows_count": N,
            "integrations_count": N, "datasources_count": N, "skills_count": N,
            "budgets_count": N, "budget_groups_count": N, "hosted_applications_count": N,
            "guardrails_count": N}
        """
        if not project_names:
            return {}

        from codemie.core.workflow_models.workflow_config import WorkflowConfig
        from codemie.rest_api.models.assistant import Assistant
        from codemie.rest_api.models.guardrail import Guardrail
        from codemie.rest_api.models.hosted_application import HostedApplications
        from codemie.rest_api.models.index import IndexInfo
        from codemie.rest_api.models.settings import Settings, SettingType
        from codemie.rest_api.models.skill import Skill
        from codemie.service.budget.budget_models import Budget, ProjectBudgetGroup

        result: dict[str, dict] = {
            name: {
                "assistants_count": 0,
                "workflows_count": 0,
                "integrations_count": 0,
                "datasources_count": 0,
                "skills_count": 0,
                "budgets_count": 0,
                "budget_groups_count": 0,
                "hosted_applications_count": 0,
                "guardrails_count": 0,
            }
            for name in project_names
        }

        assistants_q = (
            select(
                Assistant.project.label("proj"),
                literal("assistants").label("entity_type"),
                func.count(Assistant.id).label("cnt"),
            )
            .where(Assistant.project.in_(project_names))
            .group_by(Assistant.project)
        )
        workflows_q = (
            select(
                WorkflowConfig.project.label("proj"),
                literal("workflows").label("entity_type"),
                func.count(WorkflowConfig.id).label("cnt"),
            )
            .where(WorkflowConfig.project.in_(project_names))
            .group_by(WorkflowConfig.project)
        )
        skills_q = (
            select(
                Skill.project.label("proj"),
                literal("skills").label("entity_type"),
                func.count(Skill.id).label("cnt"),
            )
            .where(Skill.project.in_(project_names))
            .group_by(Skill.project)
        )
        datasources_q = (
            select(
                IndexInfo.project_name.label("proj"),
                literal("datasources").label("entity_type"),
                func.count(IndexInfo.id).label("cnt"),
            )
            .where(IndexInfo.project_name.in_(project_names))
            .group_by(IndexInfo.project_name)
        )
        integrations_q = (
            select(
                Settings.project_name.label("proj"),
                literal("integrations").label("entity_type"),
                func.count(Settings.id).label("cnt"),
            )
            .where(
                Settings.project_name.in_(project_names),
                Settings.setting_type == SettingType.PROJECT.value,
            )
            .group_by(Settings.project_name)
        )
        budgets_q = (
            select(
                Budget.project_name.label("proj"),
                literal("budgets").label("entity_type"),
                func.count(Budget.budget_id).label("cnt"),
            )
            .where(Budget.project_name.in_(project_names), Budget.deleted_at.is_(None))
            .group_by(Budget.project_name)
        )
        budget_groups_q = (
            select(
                ProjectBudgetGroup.project_name.label("proj"),
                literal("budget_groups").label("entity_type"),
                func.count(ProjectBudgetGroup.id).label("cnt"),
            )
            .where(
                ProjectBudgetGroup.project_name.in_(project_names),
                ProjectBudgetGroup.deleted_at.is_(None),
            )
            .group_by(ProjectBudgetGroup.project_name)
        )

        hosted_applications_q = (
            select(
                HostedApplications.project.label("proj"),
                literal("hosted_applications").label("entity_type"),
                func.count(HostedApplications.id).label("cnt"),
            )
            .where(HostedApplications.project.in_(project_names), HostedApplications.lifecycle_state != "purged")
            .group_by(HostedApplications.project)
        )
        guardrails_q = (
            select(
                Guardrail.project_name.label("proj"),
                literal("guardrails").label("entity_type"),
                func.count(Guardrail.id).label("cnt"),
            )
            .where(Guardrail.project_name.in_(project_names))
            .group_by(Guardrail.project_name)
        )

        combined = union_all(
            assistants_q,
            workflows_q,
            skills_q,
            datasources_q,
            integrations_q,
            budgets_q,
            budget_groups_q,
            hosted_applications_q,
            guardrails_q,
        )
        for proj, entity_type, cnt in session.exec(combined).all():  # type: ignore[call-overload]
            if proj in result:
                result[proj][f"{entity_type}_count"] = int(cnt)

        return result

    def get_project_members(self, session: Session, project_name: str) -> list[UserProject]:
        """Get all members for a project.

        Story 16: Project detail endpoint includes member list.

        Args:
            session: Database session
            project_name: Project name

        Returns:
            List of UserProject records for the project
        """
        statement = select(UserProject).where(UserProject.project_name == project_name)
        return list(session.exec(statement).all())

    def update_project(
        self,
        session: Session,
        application: Application,
        *,
        name: Optional[str] = None,
        display_name: Optional[str] = None,
        description: Optional[str] = None,
        clear_description: bool = False,
        cost_center_id: UUID | None = None,
        chargeback_enabled: bool | None = None,
        chargeback_attribution: str | None = None,
        created_by: str | None = None,
        cli_analytics_enabled: bool | None = None,
    ) -> Application:
        """Update mutable project fields."""
        if name is not None:
            application.id = name
            application.name = name
        application.display_name = display_name
        if clear_description:
            application.description = None
        elif description is not None:
            application.description = description
        application.cost_center_id = cost_center_id
        if chargeback_enabled is not None:
            application.chargeback_enabled = chargeback_enabled
        if chargeback_attribution is not None:
            application.chargeback_attribution = chargeback_attribution
        if created_by is not None:
            application.created_by = created_by
        if cli_analytics_enabled is not None:
            application.cli_analytics_enabled = cli_analytics_enabled
        application.update_date = datetime.now()
        session.add(application)
        session.flush()
        session.refresh(application)
        return application

    def set_cost_center_if_unset(self, session: Session, project_id: str, cost_center_id: UUID) -> bool:
        """Link a cost center only while the project has no active one: none, or a deleted one.

        The guard lets exactly one of several concurrent links win. The loaded Application is not
        synchronized: refresh it to read the link actually stored. Does not commit.

        Returns:
            True if this call set the link, False if the project has an active link (or is deleted or gone)
        """
        deleted_cost_center_ids = select(CostCenter.id).where(CostCenter.deleted_at.is_not(None))
        result = session.execute(
            update(Application)
            .where(
                Application.id == project_id,
                Application.deleted_at.is_(None),
                or_(Application.cost_center_id.is_(None), Application.cost_center_id.in_(deleted_cost_center_ids)),
            )
            .values(cost_center_id=cost_center_id, update_date=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    def list_projects_by_cost_center_id(self, session: Session, cost_center_id: UUID) -> list[Application]:
        """Return active projects linked to the given cost center."""
        statement = (
            select(Application)
            .where(Application.cost_center_id == cost_center_id)
            .where(Application.deleted_at.is_(None))
            .order_by(Application.date.desc(), Application.name.asc())
        )
        return list(session.exec(statement).all())

    def count_active_projects_by_cost_center_id(self, session: Session, cost_center_id: UUID) -> int:
        """Count active projects linked to the given cost center."""
        statement = (
            select(func.count(Application.id))
            .where(Application.cost_center_id == cost_center_id)
            .where(Application.deleted_at.is_(None))
        )
        return int(session.exec(statement).one())

    # ===========================================
    # Async methods (AsyncSession)
    # ===========================================

    async def aget_by_name(self, session: AsyncSession, name: str) -> Optional[Application]:
        """Get application by name (async)"""
        statement = select(Application).where(Application.name == name)
        result = await session.execute(statement)
        return result.scalars().first()

    async def aget_by_name_case_insensitive(self, session: AsyncSession, name: str) -> Optional[Application]:
        """Get application by name using case-insensitive lookup (async)"""
        statement = select(Application).where(func.lower(Application.name) == name.lower())
        result = await session.execute(statement)
        return result.scalars().first()

    async def aget_active_by_name_case_insensitive(self, session: AsyncSession, name: str) -> Optional[Application]:
        """Non-soft-deleted application by case-insensitive name (async), the exact-case name first.

        Names are not unique case-insensitively in the database, so the order makes the pick deterministic.
        """
        statement = (
            select(Application)
            .where(func.lower(Application.name) == name.lower(), Application.deleted_at.is_(None))
            .order_by(case((Application.name == name, 0), else_=1), Application.name)
            .limit(1)
        )
        result = await session.execute(statement)
        return result.scalars().first()

    async def aget_active_project_for_read(self, session: AsyncSession, name: str) -> Application | None:
        """Share overlapping live lookups of the same spelling for read-only CLI requests."""
        return await self._active_project_reads.read(
            name, lambda: self.aget_active_by_name_case_insensitive(session, name)
        )

    async def aget_active_personal_by_creator_case_insensitive(
        self, session: AsyncSession, name: str, created_by: str
    ) -> Application | None:
        """Non-soft-deleted personal application of the given creator, by case-insensitive name (async)."""
        statement = (
            select(Application)
            .where(
                func.lower(Application.name) == name.lower(),
                Application.deleted_at.is_(None),
                Application.project_type == Application.ProjectType.PERSONAL,
                Application.created_by == created_by,
            )
            .order_by(Application.name)
        )
        result = await session.execute(statement)
        return result.scalars().first()

    async def acreate(
        self,
        session: AsyncSession,
        name: str,
        description: Optional[str] = None,
        project_type: str = "shared",
        created_by: Optional[str] = None,
        cost_center_id: UUID | None = None,
    ) -> Application:
        """Create new application (async)"""
        now = datetime.now()
        application = Application(
            id=name,
            name=name,
            description=description,
            project_type=project_type,
            created_by=created_by,
            cost_center_id=cost_center_id,
            date=now,
            update_date=now,
        )
        session.add(application)
        await session.flush()
        await session.refresh(application)
        logger.debug(f"Created application: name={name}, project_type={project_type}, created_by={created_by}")
        return application

    async def aget_personal_project_names(self, session: AsyncSession, names: list[str]) -> set[str]:
        """Return which of `names` are non-deleted personal projects.

        Asks only about the given names: picking the personal ones out of every non-deleted
        application loaded ~45k rows and took 18-55 s per user spend read (EPMCDME-15537).

        Args:
            session: Async database session
            names: Project names to check

        Returns:
            The subset of `names` that are non-deleted personal projects; empty, without a query,
            when `names` is empty
        """
        if not names:
            return set()
        statement = select(Application.name).where(*_personal_projects_named(names), Application.deleted_at.is_(None))
        result = await session.execute(statement)
        return set(result.scalars().all())

    async def aget_personal_project_owners(self, session: AsyncSession, names: list[str]) -> set[str | None]:
        """Return the owners (`created_by`) of the personal projects named in `names`, soft-deleted ones included.

        A report asks about the spend a name carried, and an email change soft-deletes the old personal
        project while its history keeps the old name. The owner is `created_by`, never the user whose
        email the name spells: the two part when an email changes.

        Args:
            session: Async database session
            names: Project names to check

        Returns:
            The distinct owner ids, `None` among them for a personal project with no recorded owner;
            empty, without a query, when `names` is empty or none of them is a personal project
        """
        if not names:
            return set()
        statement = select(Application.created_by).where(*_personal_projects_named(names)).distinct()
        result = await session.execute(statement)
        return set(result.scalars().all())

    async def aget_personal_project_owners_by_name(
        self, session: AsyncSession, names: list[str]
    ) -> dict[str, set[str | None]]:
        """`aget_personal_project_owners`, kept apart per name: each personal project's own owners.

        A name that is not a personal project is absent from the result, and a personal project with no
        recorded owner carries `None` among its owners, exactly as in the unkeyed lookup.

        Args:
            session: Async database session
            names: Project names to check

        Returns:
            Owner ids per personal project name; empty, without a query, when `names` is empty
        """
        if not names:
            return {}
        statement = select(Application.name, Application.created_by).where(*_personal_projects_named(names)).distinct()
        result = await session.execute(statement)
        owners: dict[str, set[str | None]] = {}
        for name, created_by in result.all():
            owners.setdefault(name, set()).add(created_by)
        return owners

    async def aget_or_create(self, session: AsyncSession, name: str) -> Application:
        """Get existing application or create if doesn't exist (async)

        Uses case-insensitive lookup to prevent creating duplicate applications
        that differ only in casing. Returns existing record if found (regardless
        of casing), only creates a new record when no match exists at all.

        Handles race condition where another process creates the same application
        between the check and the create operation.
        """
        existing = await self.aget_by_name_case_insensitive(session, name)
        if existing:
            return existing

        try:
            return await self.acreate(session, name)
        except IntegrityError as e:
            logger.debug(f"Application already exists (created by another process): name={name}")
            await session.rollback()

            existing = await self.aget_by_name(session, name)
            if existing:
                return existing

            logger.error(f"Failed to create or retrieve application: name={name}, error={e}", exc_info=True)
            raise

    async def aget_project_names_by_cost_center_name(self, session: AsyncSession, cost_center_name: str) -> list[str]:
        """Return names of non-deleted projects linked to the given cost center name."""
        from codemie.core.models import CostCenter

        statement = (
            select(Application.name)
            .join(CostCenter, CostCenter.id == Application.cost_center_id)
            .where(CostCenter.name == cost_center_name)
            .where(Application.deleted_at.is_(None))
            .order_by(Application.name)
        )
        result = await session.execute(statement)
        return list(result.scalars().all())


# Singleton instance
application_repository = ApplicationRepository()
