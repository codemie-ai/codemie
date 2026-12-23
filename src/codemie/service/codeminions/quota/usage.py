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

"""The one reader of compute usage. Rows store plain seconds per size; the size's compute coefficient is applied here,
at read time, so the admission gate, the limit stop and the warning all see the same numbers."""

from datetime import datetime

from sqlmodel import Session, select

from codemie.rest_api.models.codeminions_quota import CodeMinionsComputeUsage
from codemie.service.codeminions.quota.policy import size_factors, utc_month_start

_U = CodeMinionsComputeUsage


def usage_per_member(db: Session, now: datetime, project: str | None = None) -> dict[tuple[str, str], float]:
    """Weighted seconds used in the UTC month of ``now`` by (project, user), over every size; one project when
    ``project`` is given. A project's usage is the sum of its users'."""
    month = utc_month_start(now)
    query = select(_U.project, _U.user_id, _U.size, _U.seconds).where(_U.month_start == month)
    if project is not None:
        query = query.where(_U.project == project)
    used: dict[tuple[str, str], float] = {}
    for row_project, user_id, size, seconds in db.exec(query).all():
        key = (row_project, user_id)
        used[key] = used.get(key, 0.0) + float(seconds) * size_factors(size).compute_coefficient
    return used


def usage_projects(db: Session, now: datetime) -> list[str]:
    """Projects with a usage row in the UTC month of ``now``, in name order."""
    month = utc_month_start(now)
    return list(db.exec(select(_U.project).where(_U.month_start == month).distinct().order_by(_U.project)).all())
