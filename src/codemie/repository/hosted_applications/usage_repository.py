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

"""Per-(application, user) last-open records: one upsert on write, batched GROUP BY on read."""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from uuid import UUID

from sqlalchemy import Row, Select, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from codemie.core.hosted_applications import access
from codemie.repository.hosted_applications.repository import set_lock_timeout
from codemie.rest_api.models.hosted_application import (
    HostedApplications as App,
    HostedApplicationUserInteractions as Interactions,
)


async def record_open(
    session: AsyncSession, app_id: UUID, user_id: str, now: datetime, *, lock_timeout_ms: int | None = None
) -> None:
    """Create the user's record, or move ``last_opened_at`` forward (never back).

    ``lock_timeout_ms`` bounds the lock wait of this write only: the caller's own transaction keeps its setting.
    """
    statement = insert(Interactions).values(app_id=app_id, user_id=user_id, last_opened_at=now)
    upsert = statement.on_conflict_do_update(
        index_elements=[Interactions.app_id, Interactions.user_id],
        set_={"last_opened_at": func.greatest(Interactions.last_opened_at, statement.excluded.last_opened_at)},
    )
    if lock_timeout_ms is None:
        await session.execute(upsert)
        return
    previous = (await session.execute(text("SHOW lock_timeout"))).scalar_one()
    await set_lock_timeout(session, lock_timeout_ms)
    await session.execute(upsert)
    await session.execute(text("SELECT set_config('lock_timeout', :previous, true)"), {"previous": previous})


def unique_user_counts_statement(app_ids: Collection[UUID]) -> Select:
    return (
        select(Interactions.app_id, func.count().label("users"))
        .where(Interactions.app_id.in_(list(app_ids)))
        .group_by(Interactions.app_id)
    )


async def unique_user_counts(session: AsyncSession, app_ids: Collection[UUID]) -> dict[UUID, int]:
    """Unique users per application in one statement; applications without opens are absent."""
    if not app_ids:
        return {}
    rows = await session.execute(unique_user_counts_statement(app_ids))
    return dict(rows.all())


async def all_time(session: AsyncSession, app_ids: Collection[UUID]) -> dict[UUID, tuple[int, datetime]]:
    """All-time ``(unique users, latest open)`` per application in one statement; unopened applications are absent."""
    if not app_ids:
        return {}
    statement = unique_user_counts_statement(app_ids).add_columns(func.max(Interactions.last_opened_at))
    return {app_id: (users, last) for app_id, users, last in (await session.execute(statement)).all()}


def page_details_statement(user_id: str, app_ids: Collection[UUID]) -> Select:
    apps = App.__table__
    return select(
        apps.c.id,
        apps.c.name,
        apps.c.project,
        apps.c.created_by,
        access.manageable(apps, user_id).label("manageable"),
        access.readable(apps, user_id).label("readable"),
    ).where(apps.c.id.in_(list(app_ids)), apps.c.lifecycle_state == "active")


async def page_details(session: AsyncSession, user_id: str, app_ids: Collection[UUID]) -> dict[UUID, Row]:
    """Name, project, creator and whether ``user_id`` manages each listed application, in one statement.

    Only active applications are returned: a purging or purged one (or an id the metrics store still knows after
    its row is gone) is absent. ``manageable`` is the access module's term (creator, project admin of the app's
    project, platform admin); an auditor who manages nothing gets ``False``. ``readable`` is the access module's read
    rule (a manager, or a viewer of an app that is not suspended): the viewer may open the app, so who it is is theirs.
    """
    if not app_ids:
        return {}
    return {row.id: row for row in (await session.execute(page_details_statement(user_id, app_ids))).all()}
