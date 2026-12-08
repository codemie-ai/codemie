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

"""When an approved decision lapses, judged on the database clock.

An approved ``conversation_decisions`` row lapses once its ``expires_at`` is at or before the database's time. The
rule has a Python form (``lapsed``, judged at a database time a read returned) and SQL forms (``lapsed_sql``,
``unexpired_sql``, judged at a database clock expression); keep them together. Nothing here falls back to the pod
clock: a judgment that needs a time and has none raises.

``read_at_db_time`` loads rows together with the database time, in one statement: the clock is a one-row subquery
outer-joined to the rows, so the time comes back even when no row matches.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, and_, or_, select
from sqlmodel import Session

from codemie.core.lease import db_now
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionState

_D = ConversationDecision


@dataclass(frozen=True)
class AtDbTime[T]:
    """Rows and the database time they were read at (naive UTC, read in the same statement).

    ``extra`` is the value of the optional column ``read_at_db_time`` was asked to return with them (None without one).
    """

    rows: T
    db_now: datetime
    extra: Any = None


def dialect(db: Session) -> str:
    return db.get_bind().dialect.name


def db_time(db: Session) -> datetime:
    """The database time now (naive UTC), in its own select: for a write that stamps it (``decide``)."""
    return db.execute(select(db_now(dialect(db)))).scalar_one()


def lapsed(row: ConversationDecision, now: datetime | None) -> bool:
    """The row is approved and its expiry is at or before ``now`` (database time, naive UTC). ``lapsed_sql`` in SQL.
    ``ValueError`` when the answer needs ``now`` and there is none."""
    if row.state != DecisionState.APPROVED or row.expires_at is None:
        return False
    if now is None:
        raise ValueError("An approved decision with an expiry is judged at a database time; none was given")
    return row.expires_at <= now


def unexpired_sql(now_expr: Any) -> ColumnElement[bool]:
    """The row has no expiry or expires after ``now_expr``."""
    return or_(_D.expires_at.is_(None), _D.expires_at > now_expr)


def lapsed_sql(now_expr: Any) -> ColumnElement[bool]:
    """``lapsed`` in SQL, at ``now_expr``."""
    return and_(_D.state == DecisionState.APPROVED, _D.expires_at.is_not(None), _D.expires_at <= now_expr)


def read_at_db_time(
    db: Session,
    where: Callable[[Any], list[Any]],
    order_by: Sequence[Any],
    limit: int | None = None,
    extra: ColumnElement[Any] | None = None,
) -> AtDbTime[list[ConversationDecision]]:
    """The decisions matching ``where(db_now_column)`` in ``order_by`` order, with the
    database time, in one statement. ``extra`` is one more column of the same statement (a scalar subquery), returned
    as ``AtDbTime.extra`` (it reads the same on every row, so the first row's is taken)."""
    clock = select(db_now(dialect(db)).label("db_now")).subquery()
    columns = [clock.c.db_now, _D] if extra is None else [clock.c.db_now, _D, extra.label("extra")]
    statement = select(*columns).select_from(clock).outerjoin(_D, and_(*where(clock.c.db_now))).order_by(*order_by)
    if limit is not None:
        statement = statement.limit(limit)
    result = db.execute(statement).all()
    return AtDbTime(
        rows=[row[1] for row in result if row[1] is not None],
        db_now=result[0][0],
        extra=result[0][2] if extra is not None else None,
    )
