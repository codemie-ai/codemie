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

"""Repository for cohorts, their members and their model assignments.

Every method takes an AsyncSession and commits its own write; `lock` holds the row until the caller's next commit
or rollback.
"""

from __future__ import annotations

from collections.abc import Collection
from itertools import batched

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from codemie.rest_api.models.cohort import (
    Cohort,
    CohortMember,
    CohortModelAssignment,
    CohortStatus,
    _now,
)


_MEMBER_WRITE_BATCH = 1000


def _assignment_key(kind: str, key_a: str, key_b: str | None):
    return (
        CohortModelAssignment.kind == kind,
        CohortModelAssignment.key_a == key_a,
        CohortModelAssignment.key_b.is_(None) if key_b is None else CohortModelAssignment.key_b == key_b,
    )


class CohortRepository:
    async def create(self, session: AsyncSession, name: str) -> Cohort:
        """Insert a cohort in Creating state. Raises IntegrityError when the name exists (case-insensitive)."""
        cohort = Cohort(name=name)
        session.add(cohort)
        try:
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        # The commit expired the instance; reload it while the session is open so callers can read it.
        await session.refresh(cohort)
        return cohort

    async def get(self, session: AsyncSession, cohort_id: str) -> Cohort | None:
        return await session.get(Cohort, cohort_id)

    async def lock(self, session: AsyncSession, cohort_id: str) -> Cohort | None:
        """The cohort as stored now, locked against other edits and deletes until the transaction ends."""
        statement = (
            select(Cohort).where(Cohort.id == cohort_id).with_for_update().execution_options(populate_existing=True)
        )
        return (await session.execute(statement)).scalars().first()

    async def member_emails(self, session: AsyncSession, cohort_id: str) -> set[str]:
        statement = select(CohortMember.email).where(CohortMember.cohort_id == cohort_id)
        return set((await session.execute(statement)).scalars().all())

    async def save_edit(  # noqa: PLR0913  # everything one edit writes, in one transaction
        self,
        session: AsyncSession,
        cohort_id: str,
        *,
        name: str,
        added: Collection[str],
        removed: Collection[str],
        member_count: int,
    ) -> None:
        """Write a locked cohort's new name, count and member changes and commit them together.

        Raises IntegrityError when the name exists (case-insensitive); the caller rolls back.
        """
        await session.execute(
            update(Cohort)
            .where(Cohort.id == cohort_id)
            .values(name=name, member_count=member_count, updated_at=_now())
            .execution_options(synchronize_session=False)
        )
        for emails in batched(removed, _MEMBER_WRITE_BATCH):
            await session.execute(
                delete(CohortMember)
                .where(CohortMember.cohort_id == cohort_id, CohortMember.email.in_(emails))
                .execution_options(synchronize_session=False)
            )
        for emails in batched(added, _MEMBER_WRITE_BATCH):
            await session.execute(insert(CohortMember), [{"cohort_id": cohort_id, "email": email} for email in emails])
        await session.commit()

    async def list(self, session: AsyncSession) -> list[Cohort]:
        result = await session.execute(select(Cohort).order_by(func.lower(Cohort.name)))
        return list(result.scalars().all())

    async def mark_ready(self, session: AsyncSession, cohort_id: str, member_count: int) -> bool:
        """Creating -> Ready. Returns False when the cohort is gone or no longer Creating."""
        return await self._transition(
            session, cohort_id, status=CohortStatus.READY.value, member_count=member_count, failure_reason=None
        )

    async def mark_failed(self, session: AsyncSession, cohort_id: str, reason: str) -> bool:
        """Creating -> Failed. Returns False when the cohort is gone or no longer Creating."""
        return await self._transition(session, cohort_id, status=CohortStatus.FAILED.value, failure_reason=reason)

    async def _transition(self, session: AsyncSession, cohort_id: str, **values) -> bool:
        statement = (
            update(Cohort)
            .where(Cohort.id == cohort_id, Cohort.status == CohortStatus.CREATING.value)
            .values(updated_at=_now(), **values)
        )
        result = await session.execute(statement)
        await session.commit()
        return result.rowcount > 0

    async def add_members_batch(self, session: AsyncSession, cohort_id: str, emails: list[str]) -> None:
        session.add_all(CohortMember(cohort_id=cohort_id, email=email) for email in emails)
        await session.commit()

    async def delete_members(self, session: AsyncSession, cohort_id: str) -> None:
        await session.execute(delete(CohortMember).where(CohortMember.cohort_id == cohort_id))
        await session.commit()

    async def delete(self, session: AsyncSession, cohort_id: str) -> bool:
        """Delete the cohort; members go with it (ON DELETE CASCADE)."""
        result = await session.execute(delete(Cohort).where(Cohort.id == cohort_id))
        await session.commit()
        return result.rowcount > 0

    async def get_assignment(
        self, session: AsyncSession, kind: str, key_a: str, key_b: str | None
    ) -> CohortModelAssignment | None:
        result = await session.execute(select(CohortModelAssignment).where(*_assignment_key(kind, key_a, key_b)))
        return result.scalars().first()

    async def upsert_assignment(  # noqa: PLR0913  # the assignment key and its two values
        self,
        session: AsyncSession,
        kind: str,
        key_a: str,
        key_b: str | None,
        models: list[str],
        default_model: str | None = None,
    ) -> CohortModelAssignment:
        for _ in range(2):
            row = await self.get_assignment(session, kind, key_a, key_b)
            if row is None:
                row = CohortModelAssignment(
                    kind=kind, key_a=key_a, key_b=key_b, models=models, default_model=default_model
                )
            else:
                row.models = models
                row.default_model = default_model
                row.updated_at = _now()
            session.add(row)
            try:
                await session.commit()
                return row
            except IntegrityError:
                # A concurrent writer inserted the row first: retry once, now as an update.
                await session.rollback()
        raise RuntimeError("Could not upsert the model assignment")

    async def delete_assignment(self, session: AsyncSession, kind: str, key_a: str, key_b: str | None) -> bool:
        result = await session.execute(delete(CohortModelAssignment).where(*_assignment_key(kind, key_a, key_b)))
        await session.commit()
        return result.rowcount > 0

    async def list_assignments(self, session: AsyncSession, kind: str | None = None) -> list[CohortModelAssignment]:
        statement = select(CohortModelAssignment).order_by(
            CohortModelAssignment.kind, CohortModelAssignment.key_a, func.coalesce(CohortModelAssignment.key_b, "")
        )
        if kind is not None:
            statement = statement.where(CohortModelAssignment.kind == kind)
        return list((await session.execute(statement)).scalars().all())


cohort_repository = CohortRepository()
