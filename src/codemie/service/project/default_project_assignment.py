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

"""Flag-on bulk assignment: add missing members and make the project each user's default."""

import re
from datetime import UTC, datetime

from sqlalchemy.exc import DBAPIError
from sqlmodel import Session

from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.user_project_repository import map_default_conflict, user_project_repository
from codemie.rest_api.models.user_management import UserProject
from codemie.rest_api.security.user import User
from codemie.service.activity.activity_models import (
    ActivityDomain,
    ActivityEntityType,
    ActivityEventCreate,
    UserManagementEvent,
)
from codemie.service.activity.activity_repository import activity_event_repository

_MEMBERSHIP_CHANGED_MESSAGE = "Project membership changed concurrently - please retry"
# Matches uix_user_project but not uix_user_projects_one_default.
_MEMBERSHIP_UNIQUE = re.compile(r"uix_user_project(?!s)")


def _service():
    # Deferred import: project_assignment_service imports this module.
    from codemie.service.project.project_assignment_service import ProjectAssignmentService

    return ProjectAssignmentService


def assign_users_as_default(
    session: Session,
    users: list[dict],
    project_name: str,
    actor: User,
    labels: dict[str, str],
) -> list[dict]:
    """Flag-on execution phase: add missing members, then make the project each user's default.

    Existing members keep their stored role. Never commits; the caller owns the transaction.
    """
    user_ids = [u["user_id"] for u in users]
    try:
        existing_assignments = user_project_repository.get_by_users_and_project(session, user_ids, project_name)
        return _write_defaults(session, users, existing_assignments, project_name, actor, labels)
    except DBAPIError as exc:
        map_default_conflict(session, exc)
        if _MEMBERSHIP_UNIQUE.search(str(getattr(exc, "orig", ""))):
            session.rollback()
            raise ExtendedHTTPException(code=409, message=_MEMBERSHIP_CHANGED_MESSAGE) from exc
        raise


def _write_defaults(  # noqa: PLR0913 - mirrors the flag-off loop's activity-event fields, one extra labels arg
    session: Session,
    users: list[dict],
    existing_assignments: dict[str, UserProject],
    project_name: str,
    actor: User,
    labels: dict[str, str],
) -> list[dict]:
    """Add missing members, flush, then set the default for each user in sorted order."""
    user_ids = [u["user_id"] for u in users]
    results = []
    for user_entry in users:
        user_id = user_entry["user_id"]
        existing = existing_assignments.get(user_id)
        if existing is not None:
            action_taken = "updated"
            is_project_admin = existing.is_project_admin
        else:
            is_project_admin = user_entry["is_project_admin"]
            now = datetime.now(UTC)
            session.add(
                UserProject(
                    user_id=user_id,
                    project_name=project_name,
                    is_project_admin=is_project_admin,
                    date=now,
                    update_date=now,
                )
            )
            action_taken = "assigned"
            _service()._sync_project_budget_member_added(session, project_name, user_id, actor.id)
            activity_event_repository.insert(
                ActivityEventCreate(
                    domain=ActivityDomain.USER_MANAGEMENT,
                    event_type=UserManagementEvent.USER_PROJECT_ASSIGNED,
                    entity_type=ActivityEntityType.USER,
                    entity_id=user_id,
                    entity_label=labels.get(user_id, user_id),
                    actor_id=actor.id,
                    attributes={"project_name": project_name, "is_project_admin": is_project_admin},
                    project_name=project_name,
                    actor_email=actor.email,
                    actor_display_name=actor.name or None,
                ),
                session,
            )
        results.append(
            {
                "user_id": user_id,
                "action": action_taken,
                "is_project_admin": is_project_admin,
                "is_default": True,
            }
        )

    session.flush()
    # Sorted order keeps concurrent bulk requests acquiring per-user locks consistently.
    for user_id in sorted(user_ids):
        if user_project_repository.set_default(session, user_id, project_name) is None:
            # The existing_assignments snapshot was stale: the membership was removed meanwhile.
            session.rollback()
            raise ExtendedHTTPException(code=409, message=_MEMBERSHIP_CHANGED_MESSAGE)

    return results
