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

"""The per-person download flag of a hosted application grant (``permissions.can_download``).

Hosted-only: no statement of the shared named-grant service names the column. The flag lives on the person's own
by-name grant row, so removing the person (or their grant) ends their download with it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa

from codemie.core.hosted_applications.access import LINK_GRANT_SOURCE
from codemie.rest_api.models.permission import Permission, PrincipalType, ResourceType
from codemie.rest_api.security.user import User
from codemie.service.activity.activity_models import ActivityEventCreate
from codemie.service.activity.activity_repository import activity_event_repository
from codemie.service.hosted_applications import grant_descriptor


def _dedupe(user_ids: list[str]) -> list[str]:
    return list(dict.fromkeys(user_ids))


def _event(app: Any, actor: User, principal_id: str, allowed: bool) -> ActivityEventCreate:
    return ActivityEventCreate(
        domain=grant_descriptor.DESCRIPTOR.activity_domain,
        event_type=grant_descriptor.EVENT_DOWNLOAD_ALLOWED if allowed else grant_descriptor.EVENT_DOWNLOAD_STOPPED,
        entity_type=grant_descriptor.DESCRIPTOR.activity_entity_type,
        entity_id=str(app.id),
        entity_label=app.name,
        project_name=app.project,
        actor_id=actor.id,
        actor_email=actor.email,
        actor_display_name=actor.name or None,
        attributes={
            "actor_id": actor.id,
            "actor_username": actor.username,
            "principal_type": PrincipalType.USER.name,
            "principal_id": principal_id,
            "resource_type": ResourceType.HOSTED_APPLICATION.value,
            "resource_id": str(app.id),
            "app_id": str(app.id),
            "project": app.project,
            "before": not allowed,
            "after": allowed,
            "occurred_at": datetime.now(UTC).isoformat(),
        },
    )


async def set_flag(session: Any, app: Any, actor: User, user_ids: list[str], allowed: bool) -> list[str]:
    """Set the flag on the listed people's grants of ``app`` and write one event per person it changed.

    People with no grant, or whose flag already has the value, are left alone and write nothing. Returns the ids
    that changed. Runs in the caller's transaction, so the change and its events commit together.
    """
    ids = _dedupe(user_ids)
    if not ids:
        return []
    table = Permission.__table__
    changed = (
        await session.execute(
            sa.update(table)
            .where(
                table.c.resource_type == ResourceType.HOSTED_APPLICATION,
                table.c.resource_id == app.id,
                table.c.principal_type == PrincipalType.USER,
                table.c.principal_id.in_(ids),
                table.c.grant_source.is_distinct_from(LINK_GRANT_SOURCE),
                table.c.can_download.is_(not allowed),
            )
            .values(can_download=allowed)
            .returning(table.c.principal_id)
        )
    ).scalars()
    flipped = set(changed)
    people = [uid for uid in ids if uid in flipped]
    if people:
        await activity_event_repository.async_insert_many_strict(
            [_event(app, actor, uid, allowed) for uid in people], session
        )
    return people


async def allowed_ids(session: Any, app_id: Any) -> set[str]:
    """The people holding the download flag on ``app_id``; the shared-with list shows it beside each person."""
    table = Permission.__table__
    found = await session.execute(
        sa.select(table.c.principal_id).where(
            table.c.resource_type == ResourceType.HOSTED_APPLICATION,
            table.c.resource_id == app_id,
            table.c.principal_type == PrincipalType.USER,
            table.c.can_download.is_(True),
        )
    )
    return set(found.scalars())
