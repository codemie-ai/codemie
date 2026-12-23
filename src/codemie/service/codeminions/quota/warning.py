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

"""The monthly compute warning: one ``quota.warning`` per recipient, scope and UTC month, in the chat of the recipient's
active session.

A project scope warns every member with an active session in the project; a member scope warns only that member. A
scope warns at or above the configured percentage of its cap and below the cap (reaching the cap is the
admission's case). The notice row and the event are written in one transaction, and the event only when the notice
insert was new, so a repeat pass, a second pod or a restart adds nothing.
"""

from collections.abc import Iterable
from datetime import datetime

from sqlmodel import Session, select

from codemie.configs.logger import logger
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_quota_repository import add_notice, existing_notice_keys
from codemie.rest_api.models.codeminions import CodeMinionsSession, SessionState
from codemie.service.codeminions.event_kinds import QUOTA_WARNING
from codemie.service.codeminions.quota.policy import limits_for, utc_month_start
from codemie.service.codeminions.quota.usage import usage_per_member, usage_projects
from codemie.service.codeminions.sessions.events import append_user_event_in

SCOPE_PROJECT = "project"
SCOPE_MEMBER = "member"

_S = CodeMinionsSession
_ENDED = (SessionState.STOPPED, SessionState.FAILED)


def _in_warning_band(used: float, cap: int, ratio: float) -> bool:
    return cap > 0 and ratio * cap <= used < cap


def _active_session(db: Session, project: str, user_id: str) -> str | None:
    """The newest session of ``user_id`` in ``project`` that has not stopped or failed."""
    return db.exec(
        select(_S.id)
        .where(_S.project == project, _S.user_id == user_id, _S.state.not_in(_ENDED))
        .order_by(_S.created_at.desc(), _S.id)
    ).first()


def _project_members(db: Session, project: str) -> Iterable[str]:
    return db.exec(
        select(_S.user_id).where(_S.project == project, _S.state.not_in(_ENDED)).distinct().order_by(_S.user_id)
    ).all()


def _warn_one(  # noqa: PLR0913  # the recipient, the scope and the numbers of one warning
    events: CodeMinionsEventRepository,
    *,
    project: str,
    user_id: str,
    scope: str,
    month: str,
    used: float,
    limit: int,
) -> bool:
    """Notice and event in one transaction; True when the recipient was warned now."""
    with events.unit_of_work() as db:
        session_id = _active_session(db, project, user_id)
        if session_id is None:
            return False
        if not add_notice(db, user_id, scope, project, month):
            return False
        payload = {"scope": scope, "project": project, "month": month, "used_seconds": used, "limit_seconds": limit}
        append_user_event_in(db, session_id, QUOTA_WARNING, payload, events=events)
        db.commit()
        return True


def _members_by_project(db: Session, now: datetime) -> dict[tuple[str, str], float]:
    """Usage per (project, user), read one project at a time: a project whose usage cannot be read (a row of an
    unknown size) is logged and left out, so it never stops the other projects' warnings."""
    members: dict[tuple[str, str], float] = {}
    for project in usage_projects(db, now):
        try:
            members.update(usage_per_member(db, now, project))
        except ValueError as exc:
            logger.warning(f"CodeMinions quota warning skipped for project {project}: {type(exc).__name__}")
    return members


def warn_quota(now: datetime, *, events: CodeMinionsEventRepository | None = None) -> int:
    """Warn every recipient whose scope is in the warning band for the UTC month of ``now``; returns how many were
    warned. Each recipient is its own transaction, so one refusal does not undo the others."""
    repository = events or CodeMinionsEventRepository()
    month_start = utc_month_start(now)
    month = f"{month_start:%Y-%m}"
    with repository.unit_of_work() as db:
        members = _members_by_project(db, now)
        totals: dict[str, float] = {}
        for (project, _user), used in members.items():
            totals[project] = totals.get(project, 0.0) + used
        warned = existing_notice_keys(db, month)
        limits = {project: limits_for(project) for project in totals}
        work = [
            (project, user_id, SCOPE_PROJECT, used, limits[project].project_compute_seconds)
            for project, used in totals.items()
            if _in_warning_band(used, limits[project].project_compute_seconds, limits[project].warning_ratio)
            for user_id in _project_members(db, project)
        ] + [
            (project, user_id, SCOPE_MEMBER, used, limits[project].member_compute_seconds)
            for (project, user_id), used in members.items()
            if _in_warning_band(used, limits[project].member_compute_seconds, limits[project].warning_ratio)
        ]
    return sum(
        _warn_one(repository, project=p, user_id=u, scope=s, month=month, used=used, limit=limit)
        for p, u, s, used, limit in work
        if (u, s, p) not in warned
    )
