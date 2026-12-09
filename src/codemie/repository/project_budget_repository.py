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

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import text, update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import Session, select

from codemie.service.budget.budget_models import (
    ProjectBudgetAssignment,
    ProjectBudgetGroup,
    ProjectMemberBudgetAssignment,
)


# Active project budget plus a live allocation for the user, per category: the single definition of "funded"
# shared by the web and CLI attribution paths (EPMCDME-16625 D6).
PROJECT_BUDGET_FUNDED_SQL = """
    SELECT pba.budget_category,
           pba.budget_id,
           pmba.id                     AS allocation_id,
           pmba.effective_budget_id    AS effective_budget_id,
           pmba.shared_budget_id       AS shared_budget_id,
           pmba.override_budget_id     AS override_budget_id,
           b.provider_metadata         AS budget_meta,
           pmba.pmba_provider_metadata AS member_meta
    FROM   project_budget_assignments pba
    JOIN   project_member_budget_assignments pmba
             ON  pmba.project_name    = pba.project_name
             AND pmba.budget_category = pba.budget_category
             AND pmba.user_id         = :user_id
             AND pmba.pmba_deleted_at IS NULL
    JOIN   budgets b ON b.budget_id = pba.budget_id
    WHERE  pba.project_name = :project_name
      AND  pba.budget_category = ANY(:categories)
      AND  pba.deleted_at IS NULL
      AND  b.is_active = TRUE
"""

MEMBER_OF_BUDGETED_PROJECT_SQL = """
    SELECT EXISTS (
        SELECT 1
        FROM   users u
        JOIN   user_projects up ON up.user_id = u.id
        JOIN   project_budget_assignments pba ON pba.project_name = up.project_name AND pba.deleted_at IS NULL
        JOIN   budgets b ON b.budget_id = pba.budget_id
        WHERE  u.id = :user_id AND u.user_type = :user_type AND b.is_active = TRUE
    )
"""

PROJECT_ACTIVE_BUDGET_CATEGORIES_SQL = """
    SELECT DISTINCT pba.budget_category
    FROM   project_budget_assignments pba
    JOIN   budgets b ON b.budget_id = pba.budget_id
    WHERE  pba.project_name = :project_name AND pba.deleted_at IS NULL AND b.is_active = TRUE
"""


@dataclass
class ProjectBudgetContext:
    """Flattened result of the project budget JOIN query used by BudgetResolutionService."""

    budget_id: str
    allocation_id: str
    effective_budget_id: str | None = None
    shared_budget_id: str | None = None
    override_budget_id: str | None = None
    budget_provider_metadata: dict = field(default_factory=dict)
    member_provider_metadata: dict = field(default_factory=dict)


@dataclass
class ProjectAssignedBudgetSummaryRow:
    """Compact project budget summary for project list enrichment."""

    project_name: str
    budget_id: str
    name: str
    budget_category: str
    soft_budget: float
    max_budget: float
    budget_duration: str
    budget_reset_at: str | None
    provider_sync_status: str | None
    member_count: int
    allocated_member_budget_total: float
    # Carried for the reset reconciliation a screen runs before deriving a period from this row.
    provider_metadata: dict[str, Any] | None = None
    # When the budget began: a project's periods start no earlier than this (EPMCDME-15236).
    budget_created_at: datetime | None = None
    # When an admin last reset the budget's spend: its periods count from no earlier than this.
    budget_spend_reset_at: datetime | None = None


@dataclass
class ResetWindowMemberAllocationRow:
    """Active member allocation whose linked project budget resets within the requested window."""

    allocation_id: str
    project_name: str
    budget_id: str
    budget_category: str
    user_id: str
    provider_metadata: dict
    budget_reset_at: str


@dataclass
class ParentMemberResetPairRow:
    """Parent/member reset timestamp pair used for drift detection."""

    allocation_id: str
    budget_id: str
    parent_budget_reset_at: str | None
    member_budget_reset_at: str | None


@dataclass(frozen=True)
class MemberAllocationColumnUpdates:
    """Optional columns written with a member's provider sync state; a None field leaves its column unchanged."""

    budget_reset_at: str | None = None
    effective_budget_id: str | None = None


class ProjectBudgetAssignmentRepository:
    """Repository for project_budget_assignments."""

    async def insert(
        self,
        session: AsyncSession,
        assignment: ProjectBudgetAssignment,
    ) -> ProjectBudgetAssignment:
        session.add(assignment)
        await session.flush()
        await session.refresh(assignment)
        return assignment

    async def get_active_by_project_category(
        self,
        session: AsyncSession,
        project_name: str,
        budget_category: str,
    ) -> ProjectBudgetAssignment | None:
        """Return the active assignment for (project_name, budget_category) or None."""
        stmt = select(ProjectBudgetAssignment).where(
            ProjectBudgetAssignment.project_name == project_name,
            ProjectBudgetAssignment.budget_category == budget_category,
            ProjectBudgetAssignment.deleted_at.is_(None),
        )
        result = await session.execute(stmt)
        return result.scalars().first()

    async def get_active_by_budget_id(
        self,
        session: AsyncSession,
        budget_id: str,
    ) -> ProjectBudgetAssignment | None:
        """Return the active assignment for the given budget_id or None."""
        stmt = select(ProjectBudgetAssignment).where(
            ProjectBudgetAssignment.budget_id == budget_id,
            ProjectBudgetAssignment.deleted_at.is_(None),
        )
        result = await session.execute(stmt)
        return result.scalars().first()

    async def get_active_for_project(
        self,
        session: AsyncSession,
        project_name: str,
    ) -> list[ProjectBudgetAssignment]:
        """Return all active assignments for the given project."""
        stmt = select(ProjectBudgetAssignment).where(
            ProjectBudgetAssignment.project_name == project_name,
            ProjectBudgetAssignment.deleted_at.is_(None),
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def soft_delete_by_user(
        self,
        session: AsyncSession,
        project_name: str,
        budget_category: str,
        user_id: str,
    ) -> int:
        """Soft-delete active member allocations for one project/category/user."""
        from datetime import datetime, timezone

        stmt = select(ProjectMemberBudgetAssignment).where(
            ProjectMemberBudgetAssignment.project_name == project_name,
            ProjectMemberBudgetAssignment.budget_category == budget_category,
            ProjectMemberBudgetAssignment.user_id == user_id,
            ProjectMemberBudgetAssignment.deleted_at.is_(None),
        )
        result = await session.execute(stmt)
        rows = list(result.scalars().all())
        now = datetime.now(tz=timezone.utc)
        for row in rows:
            row.deleted_at = now
            session.add(row)
        await session.flush()
        return len(rows)

    async def get_active_for_projects(
        self,
        session: AsyncSession,
        project_names: list[str],
    ) -> list[ProjectBudgetAssignment]:
        """Return all active assignments for the given set of projects."""
        if not project_names:
            return []
        stmt = select(ProjectBudgetAssignment).where(
            ProjectBudgetAssignment.project_name.in_(project_names),
            ProjectBudgetAssignment.deleted_at.is_(None),
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def get_assigned_budget_summaries_for_projects(
        self,
        session: AsyncSession,
        project_names: list[str],
        budget_category: str | None = None,
    ) -> dict[str, list[ProjectAssignedBudgetSummaryRow]]:
        """Return compact budget summaries for the given projects.

        Budget policy only: what was spent is not selected here. A repository whose subject is
        budgets does not read the spend ledger - the caller fills the figure in through the spend
        port, which is the single sanctioned read of consumed amounts.
        """
        if not project_names:
            return {}

        from sqlalchemy import and_, func

        from codemie.service.budget.budget_models import Budget

        stmt = (
            select(
                ProjectBudgetAssignment.project_name,
                Budget.budget_id,
                Budget.name,
                ProjectBudgetAssignment.budget_category,
                Budget.soft_budget,
                Budget.max_budget,
                Budget.budget_duration,
                Budget.budget_reset_at,
                Budget.provider_metadata,
                Budget.created_at.label("budget_created_at"),
                Budget.spend_reset_at.label("budget_spend_reset_at"),
                func.count(ProjectMemberBudgetAssignment.id).label("member_count"),
                func.coalesce(func.sum(ProjectMemberBudgetAssignment.allocated_max_budget), 0.0).label(
                    "allocated_member_budget_total",
                ),
            )
            .join(Budget, Budget.budget_id == ProjectBudgetAssignment.budget_id)
            .outerjoin(
                ProjectMemberBudgetAssignment,
                and_(
                    ProjectMemberBudgetAssignment.project_name == ProjectBudgetAssignment.project_name,
                    ProjectMemberBudgetAssignment.budget_category == ProjectBudgetAssignment.budget_category,
                    ProjectMemberBudgetAssignment.project_budget_id == Budget.budget_id,
                    ProjectMemberBudgetAssignment.deleted_at.is_(None),
                ),
            )
            .where(
                ProjectBudgetAssignment.project_name.in_(project_names),
                ProjectBudgetAssignment.deleted_at.is_(None),
                Budget.deleted_at.is_(None),
            )
            .group_by(
                ProjectBudgetAssignment.project_name,
                Budget.budget_id,
                Budget.name,
                ProjectBudgetAssignment.budget_category,
                Budget.soft_budget,
                Budget.max_budget,
                Budget.budget_duration,
                Budget.budget_reset_at,
                Budget.provider_metadata,
                Budget.created_at,
                Budget.spend_reset_at,
            )
            .order_by(ProjectBudgetAssignment.project_name.asc(), Budget.budget_category.asc())
        )
        if budget_category is not None:
            stmt = stmt.where(ProjectBudgetAssignment.budget_category == budget_category)

        result = await session.execute(stmt)
        summaries: dict[str, list[ProjectAssignedBudgetSummaryRow]] = {}
        for row in result.mappings().all():
            provider_metadata = row["provider_metadata"] or {}
            summary = ProjectAssignedBudgetSummaryRow(
                project_name=row["project_name"],
                budget_id=row["budget_id"],
                name=row["name"],
                budget_category=row["budget_category"],
                soft_budget=row["soft_budget"],
                max_budget=row["max_budget"],
                budget_duration=row["budget_duration"],
                budget_reset_at=row["budget_reset_at"],
                provider_sync_status=provider_metadata.get("sync_status"),
                member_count=row["member_count"],
                allocated_member_budget_total=row["allocated_member_budget_total"],
                provider_metadata=provider_metadata,
                budget_created_at=row["budget_created_at"],
                budget_spend_reset_at=row["budget_spend_reset_at"],
            )
            summaries.setdefault(summary.project_name, []).append(summary)
        return summaries

    async def get_removed_budget_summaries_for_projects(
        self,
        session: AsyncSession,
        project_names: list[str],
    ) -> dict[str, list[ProjectAssignedBudgetSummaryRow]]:
        """The budgets of each project's removed assignments, the latest removal first within each category.

        Removing a category soft-deletes its assignment and budget but keeps the budget's reset
        instant, so a caller can still tell whether the removed budget's period is open
        (EPMCDME-15048) - and, from every removal sharing it, since when the category's project key
        has counted this period. A row is returned whether or not the category was assigned again
        since: that is the caller's call. Budget policy only, like
        `get_assigned_budget_summaries_for_projects`; a removed budget has no members, so its member
        figures are zero.
        """
        if not project_names:
            return {}

        from codemie.service.budget.budget_models import Budget

        stmt = (
            select(
                ProjectBudgetAssignment.project_name,
                Budget.budget_id,
                Budget.name,
                ProjectBudgetAssignment.budget_category,
                Budget.soft_budget,
                Budget.max_budget,
                Budget.budget_duration,
                Budget.budget_reset_at,
                Budget.provider_metadata,
                Budget.created_at.label("budget_created_at"),
                Budget.spend_reset_at.label("budget_spend_reset_at"),
            )
            .join(Budget, Budget.budget_id == ProjectBudgetAssignment.budget_id)
            .where(
                ProjectBudgetAssignment.project_name.in_(project_names),
                ProjectBudgetAssignment.deleted_at.is_not(None),
            )
            .order_by(
                ProjectBudgetAssignment.project_name,
                ProjectBudgetAssignment.budget_category,
                ProjectBudgetAssignment.deleted_at.desc(),
            )
        )

        result = await session.execute(stmt)
        summaries: dict[str, list[ProjectAssignedBudgetSummaryRow]] = {}
        for row in result.mappings().all():
            provider_metadata = row["provider_metadata"] or {}
            summary = ProjectAssignedBudgetSummaryRow(
                project_name=row["project_name"],
                budget_id=row["budget_id"],
                name=row["name"],
                budget_category=row["budget_category"],
                soft_budget=row["soft_budget"],
                max_budget=row["max_budget"],
                budget_duration=row["budget_duration"],
                budget_reset_at=row["budget_reset_at"],
                provider_sync_status=provider_metadata.get("sync_status"),
                member_count=0,
                allocated_member_budget_total=0.0,
                provider_metadata=provider_metadata,
                budget_created_at=row["budget_created_at"],
                budget_spend_reset_at=row["budget_spend_reset_at"],
            )
            summaries.setdefault(summary.project_name, []).append(summary)
        return summaries

    async def get_distinct_member_counts_by_category(
        self,
        session: AsyncSession,
        project_names: list[str],
        budget_ids: list[str] | None = None,
    ) -> dict[str, int]:
        """Return the distinct member count per budget category across the given projects.

        Counts each member once even when they hold active allocations on more than one of
        the given projects, unlike the per-project ``member_count`` on
        ``ProjectAssignedBudgetSummaryRow``, which only reflects a single project's rows and
        double-counts a shared member when summed across projects.

        When ``budget_ids`` is given, the count is scoped to exactly those assignment rows
        instead of every active assignment for ``project_names`` — used by the cost-center
        rollup so the member count describes the same accepted row set as the money totals
        (an assignment whose row was excluded for a sync-status or budget_duration mismatch
        no longer contributes members that the spend totals don't reflect).
        """
        if budget_ids is not None:
            if not budget_ids:
                return {}
        elif not project_names:
            return {}

        from sqlalchemy import and_, func

        conditions = [ProjectBudgetAssignment.deleted_at.is_(None)]
        if budget_ids is not None:
            conditions.append(ProjectBudgetAssignment.budget_id.in_(budget_ids))
        else:
            conditions.append(ProjectBudgetAssignment.project_name.in_(project_names))

        stmt = (
            select(
                ProjectBudgetAssignment.budget_category,
                func.count(func.distinct(ProjectMemberBudgetAssignment.user_id)),
            )
            .join(
                ProjectMemberBudgetAssignment,
                and_(
                    ProjectMemberBudgetAssignment.project_name == ProjectBudgetAssignment.project_name,
                    ProjectMemberBudgetAssignment.budget_category == ProjectBudgetAssignment.budget_category,
                    ProjectMemberBudgetAssignment.project_budget_id == ProjectBudgetAssignment.budget_id,
                    ProjectMemberBudgetAssignment.deleted_at.is_(None),
                ),
            )
            .where(*conditions)
            .group_by(ProjectBudgetAssignment.budget_category)
        )
        result = await session.execute(stmt)
        return dict(result.all())

    async def get_project_budget_context(
        self,
        session: AsyncSession,
        project_name: str,
        budget_category: str,
        user_id: str,
    ) -> ProjectBudgetContext | None:
        """Return all fields needed to build ResolvedBudgetContext in one JOIN query.

        Replaces three sequential SELECTs (project assignment, member allocation,
        budget provider_metadata) with a single round-trip.

        Returns None when no active project assignment + member allocation exists
        for the given (project_name, budget_category, user_id) triple.
        """
        from sqlalchemy import text

        stmt = text(
            """
            SELECT pba.budget_id,
                   pmba.id                     AS allocation_id,
                   pmba.effective_budget_id    AS effective_budget_id,
                   pmba.shared_budget_id       AS shared_budget_id,
                   pmba.override_budget_id     AS override_budget_id,
                   b.provider_metadata         AS budget_meta,
                   pmba.pmba_provider_metadata AS member_meta
            FROM   project_budget_assignments pba
            JOIN   project_member_budget_assignments pmba
                     ON  pmba.project_name    = pba.project_name
                     AND pmba.budget_category = pba.budget_category
                     AND pmba.user_id         = :user_id
                     AND pmba.pmba_deleted_at IS NULL
            JOIN   budgets b ON b.budget_id = pba.budget_id
            WHERE  pba.project_name    = :project_name
              AND  pba.budget_category = :budget_category
              AND  pba.deleted_at IS NULL
              AND  b.is_active = TRUE
            LIMIT 1
            """
        )
        result = await session.execute(
            stmt,
            {"project_name": project_name, "budget_category": budget_category, "user_id": user_id},
        )
        row = result.mappings().first()
        if row is None:
            return None
        return ProjectBudgetContext(
            budget_id=row["budget_id"],
            allocation_id=row["allocation_id"],
            effective_budget_id=row.get("effective_budget_id"),
            shared_budget_id=row.get("shared_budget_id"),
            override_budget_id=row.get("override_budget_id"),
            budget_provider_metadata=row["budget_meta"] or {},
            member_provider_metadata=row["member_meta"] or {},
        )

    async def get_project_budget_categories_batch(
        self,
        session: AsyncSession,
        project_name: str,
        user_id: str,
        categories: list[str],
    ) -> dict[str, ProjectBudgetContext]:
        """Return project budget contexts for all requested categories in one query."""
        if not categories:
            return {}

        stmt = text(PROJECT_BUDGET_FUNDED_SQL)
        result = await session.execute(
            stmt,
            {
                "project_name": project_name,
                "user_id": user_id,
                "categories": categories,
            },
        )

        return {
            row["budget_category"]: ProjectBudgetContext(
                budget_id=row["budget_id"],
                allocation_id=row["allocation_id"],
                effective_budget_id=row.get("effective_budget_id"),
                shared_budget_id=row.get("shared_budget_id"),
                override_budget_id=row.get("override_budget_id"),
                budget_provider_metadata=row["budget_meta"] or {},
                member_provider_metadata=row["member_meta"] or {},
            )
            for row in result.mappings().all()
        }

    async def is_member_of_budgeted_project(self, session: AsyncSession, user_id: str, user_type: str) -> bool:
        """Whether a user of this type belongs to a project with an active budget, whatever its own allocation."""
        params = {"user_id": user_id, "user_type": user_type}
        result = await session.execute(text(MEMBER_OF_BUDGETED_PROJECT_SQL), params)
        return bool(result.scalar())

    def is_member_of_budgeted_project_sync(self, session: Session, user_id: str, user_type: str) -> bool:
        params = {"user_id": user_id, "user_type": user_type}
        return bool(session.execute(text(MEMBER_OF_BUDGETED_PROJECT_SQL), params).scalar())

    async def get_active_budget_categories(self, session: AsyncSession, project_name: str) -> set[str]:
        """Categories in which the project has an active, not deleted budget."""
        result = await session.execute(text(PROJECT_ACTIVE_BUDGET_CATEGORIES_SQL), {"project_name": project_name})
        return set(result.scalars().all())

    def get_active_budget_categories_sync(self, session: Session, project_name: str) -> set[str]:
        result = session.execute(text(PROJECT_ACTIVE_BUDGET_CATEGORIES_SQL), {"project_name": project_name})
        return set(result.scalars().all())

    async def get_active_by_group_id(
        self,
        session: AsyncSession,
        group_id: str,
    ) -> list[ProjectBudgetAssignment]:
        """Return all active assignments belonging to a group."""
        stmt = select(ProjectBudgetAssignment).where(
            ProjectBudgetAssignment.group_id == group_id,
            ProjectBudgetAssignment.deleted_at.is_(None),
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def soft_delete(
        self,
        session: AsyncSession,
        assignment_id: str,
    ) -> None:
        """Soft-delete an assignment by setting deleted_at to now."""
        from datetime import datetime, timezone

        stmt = select(ProjectBudgetAssignment).where(ProjectBudgetAssignment.id == assignment_id)
        result = await session.execute(stmt)
        row = result.scalars().first()
        if row is not None:
            row.deleted_at = datetime.now(tz=timezone.utc)
            session.add(row)
            await session.flush()


class ProjectMemberBudgetAssignmentRepository:
    """Async repository for project_member_budget_assignments."""

    async def insert_many(
        self,
        session: AsyncSession,
        rows: list[ProjectMemberBudgetAssignment],
    ) -> list[ProjectMemberBudgetAssignment]:
        """Persist a list of new member allocation rows."""
        for row in rows:
            session.add(row)
        await session.flush()
        for row in rows:
            await session.refresh(row)
        return rows

    async def get_active_by_project_category(
        self,
        session: AsyncSession,
        project_name: str,
        budget_category: str,
    ) -> list[ProjectMemberBudgetAssignment]:
        """Return all active member allocations for (project_name, budget_category)."""
        stmt = select(ProjectMemberBudgetAssignment).where(
            ProjectMemberBudgetAssignment.project_name == project_name,
            ProjectMemberBudgetAssignment.budget_category == budget_category,
            ProjectMemberBudgetAssignment.deleted_at.is_(None),
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def get_active_by_project(
        self,
        session: AsyncSession,
        project_name: str,
    ) -> list[ProjectMemberBudgetAssignment]:
        """Return all active member allocations for the given project."""
        result = await session.execute(
            select(ProjectMemberBudgetAssignment).where(
                ProjectMemberBudgetAssignment.project_name == project_name,
                ProjectMemberBudgetAssignment.deleted_at.is_(None),
            )
        )
        return list(result.scalars().all())

    async def get_active_by_project_category_user(
        self,
        session: AsyncSession,
        project_name: str,
        budget_category: str,
        user_id: str,
    ) -> ProjectMemberBudgetAssignment | None:
        """Return the active allocation for a specific member or None."""
        stmt = select(ProjectMemberBudgetAssignment).where(
            ProjectMemberBudgetAssignment.project_name == project_name,
            ProjectMemberBudgetAssignment.budget_category == budget_category,
            ProjectMemberBudgetAssignment.user_id == user_id,
            ProjectMemberBudgetAssignment.deleted_at.is_(None),
        )
        result = await session.execute(stmt)
        return result.scalars().first()

    async def get_active_by_budget_id(
        self,
        session: AsyncSession,
        budget_id: str,
        populate_existing: bool = False,
    ) -> list[ProjectMemberBudgetAssignment]:
        """Return all active member allocations for the given project_budget_id."""
        stmt = select(ProjectMemberBudgetAssignment).where(
            ProjectMemberBudgetAssignment.project_budget_id == budget_id,
            ProjectMemberBudgetAssignment.deleted_at.is_(None),
        )
        if populate_existing:
            stmt = stmt.execution_options(populate_existing=True)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def list_overdue_reset_member_allocations(
        self,
        session: AsyncSession,
        now: datetime,
    ) -> list[ProjectMemberBudgetAssignment]:
        """Return active member allocations whose own reset timestamp is overdue."""
        stmt = (
            select(ProjectMemberBudgetAssignment)
            .where(ProjectMemberBudgetAssignment.deleted_at.is_(None))
            .where(ProjectMemberBudgetAssignment.budget_reset_at.is_not(None))
            .where(text("CAST(project_member_budget_assignments.budget_reset_at AS timestamptz) < :now"))
        )
        result = await session.execute(stmt, {"now": now})
        return list(result.scalars().all())

    async def list_parent_member_reset_pairs(
        self,
        session: AsyncSession,
        budget_ids: list[str],
    ) -> list[ParentMemberResetPairRow]:
        """Return active parent/member reset timestamp pairs for the given project budgets."""
        if not budget_ids:
            return []

        stmt = text(
            """
            SELECT pmba.id AS allocation_id,
                   pmba.project_budget_id AS budget_id,
                   b.budget_reset_at AS parent_budget_reset_at,
                   pmba.budget_reset_at AS member_budget_reset_at
            FROM project_member_budget_assignments pmba
            JOIN budgets b
              ON b.budget_id = pmba.project_budget_id
            WHERE pmba.pmba_deleted_at IS NULL
              AND b.deleted_at IS NULL
              AND pmba.project_budget_id = ANY(:budget_ids)
            """
        )
        result = await session.execute(stmt, {"budget_ids": budget_ids})
        return [
            ParentMemberResetPairRow(
                allocation_id=row["allocation_id"],
                budget_id=row["budget_id"],
                parent_budget_reset_at=row["parent_budget_reset_at"],
                member_budget_reset_at=row["member_budget_reset_at"],
            )
            for row in result.mappings().all()
        ]

    async def get_allocations_resetting_within_window(
        self,
        session: AsyncSession,
        window_start: datetime,
        window_end: datetime,
    ) -> list[ResetWindowMemberAllocationRow]:
        """Return active member allocations whose linked budget resets inside the requested window."""
        stmt = text(
            """
            SELECT pmba.id AS allocation_id,
                   pmba.project_name,
                   pmba.project_budget_id AS budget_id,
                   pmba.budget_category,
                   pmba.user_id,
                   pmba.pmba_provider_metadata AS provider_metadata,
                   b.budget_reset_at
            FROM project_member_budget_assignments pmba
            JOIN budgets b
              ON b.budget_id = pmba.project_budget_id
            WHERE pmba.pmba_deleted_at IS NULL
              AND b.deleted_at IS NULL
              AND b.budget_reset_at IS NOT NULL
              AND CAST(b.budget_reset_at AS timestamptz) >= :window_start
              AND CAST(b.budget_reset_at AS timestamptz) <= :window_end
            ORDER BY CAST(b.budget_reset_at AS timestamptz), pmba.project_name, pmba.user_id
            """
        )
        result = await session.execute(stmt, {"window_start": window_start, "window_end": window_end})
        return [
            ResetWindowMemberAllocationRow(
                allocation_id=row["allocation_id"],
                project_name=row["project_name"],
                budget_id=row["budget_id"],
                budget_category=row["budget_category"],
                user_id=row["user_id"],
                provider_metadata=row["provider_metadata"] or {},
                budget_reset_at=row["budget_reset_at"],
            )
            for row in result.mappings().all()
        ]

    async def update_provider_metadata(
        self,
        session: AsyncSession,
        allocation_id: str,
        provider_metadata: dict,
        sync_status: str,
        columns: MemberAllocationColumnUpdates | None = None,
    ) -> None:
        """Update provider_metadata and sync_status for a single allocation, plus any optional columns given."""
        stmt = select(ProjectMemberBudgetAssignment).where(
            ProjectMemberBudgetAssignment.id == allocation_id,
        )
        result = await session.execute(stmt)
        row = result.scalars().first()
        if row is not None:
            row.provider_metadata = provider_metadata
            row.sync_status = sync_status
            columns = columns or MemberAllocationColumnUpdates()
            if columns.budget_reset_at is not None:
                row.budget_reset_at = columns.budget_reset_at
            if columns.effective_budget_id is not None:
                row.effective_budget_id = columns.effective_budget_id
            session.add(row)
            await session.flush()

    async def update_budget_reset_at(
        self,
        session: AsyncSession,
        allocation_id: str,
        budget_reset_at: str,
    ) -> ProjectMemberBudgetAssignment | None:
        """Update only the stored provider reset timestamp for one member allocation."""
        stmt = select(ProjectMemberBudgetAssignment).where(ProjectMemberBudgetAssignment.id == allocation_id)
        result = await session.execute(stmt)
        row = result.scalars().first()
        if row is None:
            return None
        row.budget_reset_at = budget_reset_at
        session.add(row)
        await session.flush()
        await session.refresh(row)
        return row

    async def update_allocation(
        self,
        session: AsyncSession,
        allocation_id: str,
        allocated_max_budget: float,
        allocated_soft_budget: float,
    ) -> ProjectMemberBudgetAssignment | None:
        """Update allocated amounts for a single allocation. Returns the updated row."""
        stmt = select(ProjectMemberBudgetAssignment).where(
            ProjectMemberBudgetAssignment.id == allocation_id,
        )
        result = await session.execute(stmt)
        row = result.scalars().first()
        if row is not None:
            row.allocated_max_budget = allocated_max_budget
            row.allocated_soft_budget = allocated_soft_budget
            session.add(row)
            await session.flush()
            await session.refresh(row)
        return row

    async def update_member_budget_routing(
        self,
        session: AsyncSession,
        *,
        allocation_id: str,
        shared_budget_id: str | None,
        override_budget_id: str | None,
        effective_budget_id: str | None,
        allocation_mode: str,
        override_reason: str | None = None,
    ) -> ProjectMemberBudgetAssignment | None:
        """Update the effective child-budget routing for one member allocation."""
        stmt = select(ProjectMemberBudgetAssignment).where(ProjectMemberBudgetAssignment.id == allocation_id)
        result = await session.execute(stmt)
        row = result.scalars().first()
        if row is None:
            return None
        row.shared_budget_id = shared_budget_id
        row.override_budget_id = override_budget_id
        row.effective_budget_id = effective_budget_id
        row.allocation_mode = allocation_mode
        row.override_reason = override_reason
        session.add(row)
        await session.flush()
        await session.refresh(row)
        return row

    async def update_member_override(
        self,
        session: AsyncSession,
        budget_id: str,
        user_id: str,
        allocated_max_budget: float,
        allocated_soft_budget: float,
        override_reason: str | None,
        assigned_by: str,
    ) -> ProjectMemberBudgetAssignment | None:
        """Set a fixed member allocation override."""
        stmt = select(ProjectMemberBudgetAssignment).where(
            ProjectMemberBudgetAssignment.project_budget_id == budget_id,
            ProjectMemberBudgetAssignment.user_id == user_id,
            ProjectMemberBudgetAssignment.deleted_at.is_(None),
        )
        result = await session.execute(stmt)
        row = result.scalars().first()
        if row is None:
            return None
        row.allocation_mode = "fixed"
        row.allocated_max_budget = allocated_max_budget
        row.allocated_soft_budget = allocated_soft_budget
        row.override_reason = override_reason
        row.assigned_by = assigned_by
        session.add(row)
        await session.flush()
        await session.refresh(row)
        return row

    async def clear_member_override(
        self,
        session: AsyncSession,
        budget_id: str,
        user_id: str,
    ) -> ProjectMemberBudgetAssignment | None:
        """Clear a fixed member allocation override."""
        stmt = select(ProjectMemberBudgetAssignment).where(
            ProjectMemberBudgetAssignment.project_budget_id == budget_id,
            ProjectMemberBudgetAssignment.user_id == user_id,
            ProjectMemberBudgetAssignment.deleted_at.is_(None),
        )
        result = await session.execute(stmt)
        row = result.scalars().first()
        if row is None:
            return None
        row.allocation_mode = "equal"
        row.override_reason = None
        session.add(row)
        await session.flush()
        await session.refresh(row)
        return row

    async def get_active_by_user(
        self,
        session: AsyncSession,
        user_id: str,
    ) -> list[ProjectMemberBudgetAssignment]:
        """Return all active member budget allocations for a user across all projects.

        Used by the /budget_usage endpoint to build the per-project allocation rows.

        Args:
            session: Async database session
            user_id: User whose active allocations to retrieve

        Returns:
            List of active ProjectMemberBudgetAssignment rows (deleted_at IS NULL).
        """
        stmt = select(ProjectMemberBudgetAssignment).where(
            ProjectMemberBudgetAssignment.user_id == user_id,
            ProjectMemberBudgetAssignment.deleted_at.is_(None),
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def soft_delete_missing_members(
        self,
        session: AsyncSession,
        project_name: str,
        budget_category: str,
        active_user_ids: list[str],
    ) -> int:
        """Soft-delete active allocations whose user_id is not in active_user_ids.

        Used after a membership sync to prune stale rows for members who were
        removed outside the normal assignment flow.

        Returns:
            Number of rows soft-deleted.
        """
        from datetime import datetime, timezone

        stmt = select(ProjectMemberBudgetAssignment).where(
            ProjectMemberBudgetAssignment.project_name == project_name,
            ProjectMemberBudgetAssignment.budget_category == budget_category,
            ProjectMemberBudgetAssignment.deleted_at.is_(None),
        )
        result = await session.execute(stmt)
        rows = list(result.scalars().all())
        active_set = set(active_user_ids)
        now = datetime.now(tz=timezone.utc)
        removed = 0
        for row in rows:
            if row.user_id not in active_set:
                row.deleted_at = now
                session.add(row)
                removed += 1
        if removed:
            await session.flush()
        return removed

    async def soft_delete_all_by_budget_id(
        self,
        session: AsyncSession,
        budget_id: str,
    ) -> int:
        """Soft-delete all active member allocations for a project budget. Returns count."""
        from datetime import datetime, timezone

        stmt = select(ProjectMemberBudgetAssignment).where(
            ProjectMemberBudgetAssignment.project_budget_id == budget_id,
            ProjectMemberBudgetAssignment.deleted_at.is_(None),
        )
        result = await session.execute(stmt)
        rows = list(result.scalars().all())
        now = datetime.now(tz=timezone.utc)
        for row in rows:
            row.deleted_at = now
            session.add(row)
        await session.flush()
        return len(rows)


class ProjectBudgetGroupRepository:
    """Async repository for project_budget_groups."""

    async def insert(self, session: AsyncSession, group: ProjectBudgetGroup) -> ProjectBudgetGroup:
        session.add(group)
        await session.flush()
        await session.refresh(group)
        return group

    async def get_by_id(self, session: AsyncSession, group_id: str) -> ProjectBudgetGroup | None:
        stmt = select(ProjectBudgetGroup).where(ProjectBudgetGroup.id == group_id)
        result = await session.execute(stmt)
        return result.scalars().first()

    async def get_active_by_project(
        self, session: AsyncSession, project_name: str, for_update: bool = False
    ) -> ProjectBudgetGroup | None:
        """Return the single active (deleted_at IS NULL) group for a project, or None.

        With ``for_update`` the row stays locked until the session's transaction ends.
        """
        stmt = select(ProjectBudgetGroup).where(
            ProjectBudgetGroup.project_name == project_name,
            ProjectBudgetGroup.deleted_at.is_(None),
        )
        if for_update:
            stmt = stmt.with_for_update()
        result = await session.execute(stmt)
        return result.scalars().first()

    async def list_by_project(self, session: AsyncSession, project_name: str) -> list[ProjectBudgetGroup]:
        """Return all groups for a project ordered newest first (includes soft-deleted)."""
        from sqlalchemy import desc

        stmt = (
            select(ProjectBudgetGroup)
            .where(ProjectBudgetGroup.project_name == project_name)
            .order_by(desc(ProjectBudgetGroup.created_at))
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def update(self, session: AsyncSession, group_id: str, fields: dict) -> ProjectBudgetGroup | None:
        """Partial update: apply provided values in fields dict. Returns None if not found."""
        group = await self.get_by_id(session, group_id)
        if group is None:
            return None
        for key, value in fields.items():
            setattr(group, key, value)
        session.add(group)
        await session.flush()
        await session.refresh(group)
        return group

    async def soft_delete(self, session: AsyncSession, group_id: str) -> None:
        """Soft-delete a group by setting deleted_at to now."""
        from datetime import datetime, timezone

        group = await self.get_by_id(session, group_id)
        if group is not None:
            group.deleted_at = datetime.now(tz=timezone.utc)
            session.add(group)
            await session.flush()

    def clear_project_on_deleted_groups(self, session: Session, project_name: str) -> list[str]:
        """Detach the project's soft-deleted groups from it, returning their ids."""
        group_ids = list(
            session.exec(
                select(ProjectBudgetGroup.id).where(
                    ProjectBudgetGroup.project_name == project_name,
                    ProjectBudgetGroup.deleted_at.is_not(None),
                )
            ).all()
        )
        if group_ids:
            session.execute(
                sa_update(ProjectBudgetGroup).where(ProjectBudgetGroup.id.in_(group_ids)).values(project_name=None)
            )
            session.flush()
        return group_ids


project_budget_group_repository = ProjectBudgetGroupRepository()
project_budget_assignment_repository = ProjectBudgetAssignmentRepository()
project_member_budget_assignment_repository = ProjectMemberBudgetAssignmentRepository()
