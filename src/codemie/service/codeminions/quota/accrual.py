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

"""Compute accrual: the one writer of ``CodeMinionsSession.usage_cursor`` and of the usage counters.

``accrue`` adds the seconds since the session's cursor to the (project, user) usage row, split at UTC month
boundaries, and moves the cursor with ``UPDATE ... WHERE usage_cursor = :old``. A second pass for the same ``now``, or
one after a restart, finds the cursor already moved and adds nothing. Compute accrues only while the session's state
is in ``COMPUTE_STATES`` (a sleeping session with an open binding accrues nothing); when the state is outside them
the same update sets the cursor to null, so a stale cursor is picked up by the next pass (which selects sessions by
``usage_cursor IS NOT NULL``). A project's usage is the sum of its users' rows. Usage is kept per session size as
plain running seconds; the size's compute coefficient is applied when the usage is read.
"""

from datetime import datetime

from sqlalchemy import update
from sqlmodel import Session, select

from codemie.repository.codeminions_quota_repository import add_usage
from codemie.rest_api.models.codeminions import CodeMinionsSession
from codemie.service.codeminions.quota.policy import COMPUTE_STATES, as_utc, utc_month_start

_S = CodeMinionsSession


_DECEMBER = 12


def _next_month(month_start: datetime) -> datetime:
    year, month = (
        (month_start.year + 1, 1) if month_start.month == _DECEMBER else (month_start.year, month_start.month + 1)
    )
    return month_start.replace(year=year, month=month)


def _add_run(  # noqa: PLR0913  # the usage row's key plus the run's bounds, no natural parameter object
    db: Session, project: str, user_id: str, size: str, start: datetime, end: datetime
) -> None:
    """Add the run ``start``..``end`` to the usage rows of the months it covers."""
    while start < end:
        month = utc_month_start(start)
        stop = min(end, _next_month(month))
        add_usage(db, project, user_id, month, size, (stop - start).total_seconds())
        start = stop


def accrue(db: Session, session_id: str, now: datetime) -> None:
    """Bring the session's usage up to ``now`` on ``db`` (the caller commits). A session with no project accrues
    nothing; one in a compute state with no cursor gets its first cursor; one that left the compute states gets its
    final seconds and a null cursor."""
    row = db.exec(select(_S.project, _S.user_id, _S.size, _S.state, _S.usage_cursor).where(_S.id == session_id)).first()
    if row is None or row.project is None:
        return
    computing = row.state in COMPUTE_STATES
    old = row.usage_cursor
    if old is None and not computing:
        return
    now = as_utc(now)
    start = as_utc(old) if old is not None else now
    end = max(now, start)  # a clock behind the cursor adds nothing and never moves the cursor back
    guard = _S.usage_cursor.is_(None) if old is None else _S.usage_cursor == old
    moved = db.exec(
        update(_S)
        .where(_S.id == session_id, guard)
        .values(usage_cursor=end if computing else None)
        .execution_options(synchronize_session=False)
    )
    if moved.rowcount:
        _add_run(db, row.project, row.user_id, row.size, start, end)
