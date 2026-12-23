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

"""The monthly compute quota rule in one place: the project scope first, then the member scope.

Unreadable-size contract (``size_factors`` raises ``ValueError`` for an unknown size, fail-fast at the dictionary):

* ``quota_refusal`` lets that ``ValueError`` propagate. Admission and the turn gate use it, so a corrupt size is never
  silently admitted.
* ``quota_refusal_safe`` is for sweeps and re-checks (enforcement, ``still_exhausted``): it logs a warning (exception
  type, project, user) and returns None, so one bad project never stops the pass or the other projects' scopes.
"""

from __future__ import annotations

from datetime import datetime

from sqlmodel import Session

from codemie.configs.logger import logger
from codemie.service.codeminions.quota.policy import Limits, limits_for
from codemie.service.codeminions.quota.usage import usage_per_member
from codemie.service.codeminions.sessions.refusals import MemberQuota, ProjectQuota

_PROJECT_USED = "The project has used its compute for this month"
_MEMBER_USED = "You have used your compute in the project for this month"


def quota_refusal(
    db: Session, project: str, member: str, now: datetime, *, limits: Limits | None = None
) -> ProjectQuota | MemberQuota | None:
    """The quota refusal of ``member`` in ``project`` for the UTC month of ``now``, or None: the project's
    total at or above its limit refuses first, then the member's own usage at or above theirs."""
    limits = limits or limits_for(project)
    used = usage_per_member(db, now, project)
    if sum(used.values()) >= limits.project_compute_seconds:
        return ProjectQuota(_PROJECT_USED)
    if used.get((project, member), 0) >= limits.member_compute_seconds:
        return MemberQuota(_MEMBER_USED)
    return None


def quota_refusal_safe(db: Session, project: str, member: str, now: datetime) -> ProjectQuota | MemberQuota | None:
    """``quota_refusal`` for a sweep: a scope that cannot be evaluated (a usage row of an unknown size) is logged and
    counts as not refused, so it never breaks the pass for other projects."""
    try:
        return quota_refusal(db, project, member, now)
    except ValueError as exc:
        logger.warning(f"CodeMinions quota check skipped for project {project} user {member}: {type(exc).__name__}")
        return None
