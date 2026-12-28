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

"""Repository for user enrichment data access."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import Row, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from codemie.rest_api.models.cohort import CohortMember
from codemie.rest_api.models.user_management import UserDB, UserEnrichment, eligible_internal_user


COHORT_ATTRIBUTES: tuple[str, ...] = ("country", "job_title", "primary_skill", "job_title_group")

_LIKE_ESCAPE = "\\"


def _escape_like(text: str) -> str:
    return (
        text.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2).replace("%", _LIKE_ESCAPE + "%").replace("_", _LIKE_ESCAPE + "_")
    )


def _contains(column, text: str):
    return column.ilike(f"%{_escape_like(text)}%", escape=_LIKE_ESCAPE)


def _column(attribute: str):
    if attribute not in COHORT_ATTRIBUTES:
        raise ValueError(f"Unsupported cohort attribute: {attribute}")
    return getattr(UserEnrichment, attribute)


def _filter_conditions(filters: dict[str, list[str]] | None) -> list:
    """OR within one attribute's values, AND across attributes. Empty value lists are ignored."""
    conditions = []
    for attribute, values in (filters or {}).items():
        column = _column(attribute)
        if values:
            conditions.append(column.in_(values))
    return conditions


def _filtered_users():
    """Enrichment rows joined to their platform user, the same pairing the picker lists."""
    return UserEnrichment.__table__.join(UserDB, UserEnrichment.email == UserDB.email)


def _eligible_filter_conditions(filters: dict[str, list[str]] | None) -> list:
    return [eligible_internal_user(UserDB), *_filter_conditions(filters)]


def _text_conditions(text: str | None, email_column) -> list:
    if not text:
        return []
    return [
        or_(
            _contains(email_column, text),
            _contains(UserDB.id, text),
            _contains(UserDB.username, text),
            _contains(UserDB.name, text),
            _contains(UserEnrichment.first_name, text),
            _contains(UserEnrichment.last_name, text),
        )
    ]


def _profile_columns() -> list:
    return [
        UserDB.name,
        UserEnrichment.first_name,
        UserEnrichment.last_name,
        *(getattr(UserEnrichment, attribute) for attribute in COHORT_ATTRIBUTES),
    ]


@dataclass
class CohortUserSearch:
    """One page of the users offered for a cohort; member_total counts the members among all matching users."""

    rows: list[Row]
    total: int
    member_total: int


class UserEnrichmentRepository:
    """Read-only repository for user enrichment records."""

    async def get_by_emails(self, session: AsyncSession, emails: list[str]) -> dict[str, UserEnrichment]:
        """Fetch enrichment records for a list of emails.

        Returns a mapping of lower-cased email → UserEnrichment.
        Missing emails are simply absent from the result dict.
        """
        if not emails:
            return {}
        normalised = [e.lower() for e in emails]
        statement = select(UserEnrichment).where(UserEnrichment.email.in_(normalised))
        result = await session.execute(statement)
        return {row.email.lower(): row for row in result.scalars().all()}

    async def search_users(
        self,
        session: AsyncSession,
        text: str | None,
        filters: dict[str, list[str]] | None,
        page: int,
        per_page: int,
    ) -> tuple[list[Row], int]:
        """Page through platform users, with their Enrichment attributes where they have them.

        Lists active internal users whether or not Enrichment holds a row for them; attribute filters
        match Enrichment values, so a filter leaves out users without one. Free text matches email,
        user id, username, display name and the Enrichment first and last name.
        `page` is zero-based. Returns (rows ordered by email, total matching rows).
        """
        conditions = [
            eligible_internal_user(UserDB),
            *_filter_conditions(filters),
            *_text_conditions(text, UserDB.email),
        ]
        users = UserDB.__table__.outerjoin(UserEnrichment, UserEnrichment.email == UserDB.email)
        total = (await session.execute(select(func.count()).select_from(users).where(*conditions))).scalar_one()
        statement = (
            select(UserDB.email, *_profile_columns())
            .select_from(users)
            .where(*conditions)
            .order_by(UserDB.email)
            .offset(page * per_page)
            .limit(per_page)
        )
        rows = (await session.execute(statement)).all()
        return list(rows), total

    async def search_users_for_cohort(  # noqa: PLR0913  # search_users plus the cohort
        self,
        session: AsyncSession,
        cohort_id: str,
        text: str | None,
        filters: dict[str, list[str]] | None,
        page: int,
        per_page: int,
    ) -> CohortUserSearch:
        """search_users for editing a cohort: rows carry `in_cohort`, and members come first.

        Every stored member is listed, also an inactive or external one and an email without a platform user.
        """
        members = select(CohortMember.email).where(CohortMember.cohort_id == cohort_id).subquery()
        email = func.coalesce(UserDB.email, members.c.email)
        in_cohort = members.c.email.is_not(None)
        users = UserDB.__table__.join(members, func.lower(UserDB.email) == members.c.email, full=True).outerjoin(
            UserEnrichment, UserEnrichment.email == UserDB.email
        )
        conditions = [
            or_(in_cohort, eligible_internal_user(UserDB)),
            *_filter_conditions(filters),
            *_text_conditions(text, email),
        ]
        totals = select(func.count(), func.count(members.c.email)).select_from(users).where(*conditions)
        total, member_total = (await session.execute(totals)).one()
        statement = (
            select(email.label("email"), in_cohort.label("in_cohort"), *_profile_columns())
            .select_from(users)
            .where(*conditions)
            .order_by(in_cohort.desc(), email)
            .offset(page * per_page)
            .limit(per_page)
        )
        rows = (await session.execute(statement)).all()
        return CohortUserSearch(list(rows), total, member_total)

    async def distinct_values(self, session: AsyncSession, attribute: str, text: str | None, limit: int) -> list[str]:
        """Sorted distinct non-empty values of an allow-listed attribute, optionally containing `text`."""
        column = _column(attribute)
        statement = select(column).where(column.is_not(None), column != "")
        if text:
            statement = statement.where(_contains(column, text))
        statement = statement.distinct().order_by(column).limit(limit)
        return list((await session.execute(statement)).scalars().all())

    async def count_by_filters(self, session: AsyncSession, filters: dict[str, list[str]] | None) -> int:
        """Users the picker lists for these filters: active internal users whose Enrichment values match."""
        statement = select(func.count()).select_from(_filtered_users()).where(*_eligible_filter_conditions(filters))
        return (await session.execute(statement)).scalar_one()

    async def emails_by_filters(self, session: AsyncSession, filters: dict[str, list[str]] | None) -> list[str]:
        """Emails of the users the picker lists for these filters, so a selection never adds a user it hides."""
        statement = (
            select(UserEnrichment.email)
            .select_from(_filtered_users())
            .where(*_eligible_filter_conditions(filters))
            .order_by(UserEnrichment.email)
        )
        return list((await session.execute(statement)).scalars().all())

    async def existing_emails(self, session: AsyncSession, emails: list[str]) -> set[str]:
        """Lower-cased subset of `emails` that belong to a platform user, with or without an enrichment row."""
        if not emails:
            return set()
        normalised = [e.lower() for e in emails]
        statement = select(func.lower(UserDB.email)).where(func.lower(UserDB.email).in_(normalised))
        return set((await session.execute(statement)).scalars().all())

    async def emails_by_attribute_value(self, session: AsyncSession, attribute: str, value: str) -> list[str]:
        column = _column(attribute)
        statement = select(UserEnrichment.email).where(column == value).order_by(UserEnrichment.email)
        return list((await session.execute(statement)).scalars().all())


user_enrichment_repository = UserEnrichmentRepository()
