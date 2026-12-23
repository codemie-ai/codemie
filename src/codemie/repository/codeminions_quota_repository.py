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

"""Writes of the compute-usage counters: one row per project, user, UTC month and session size, added to by upsert."""

from collections.abc import Collection
from datetime import datetime

from sqlalchemy.dialects import postgresql, sqlite
from sqlmodel import Session, select

from codemie.rest_api.models.codeminions import CodeMinionsSession, SessionState
from codemie.rest_api.models.codeminions_quota import (
    CodeMinionsComputeUsage,
    CodeMinionsPendingAnswer,
    CodeMinionsQuotaNotice,
)

_U = CodeMinionsComputeUsage
_PA = CodeMinionsPendingAnswer
_SCOPE = ("project", "user_id", "month_start", "size")


def add_usage(  # noqa: PLR0913  # the row's key columns plus the amount, no natural parameter object
    db: Session, project: str, user_id: str, month_start: datetime, size: str, seconds: float
) -> None:
    """Add ``seconds`` to the (project, user, month, size) row, creating it when absent; one atomic statement, so two
    writers never lose an addition. The project's total is the sum of its users' rows."""
    dialect = db.get_bind().dialect.name
    upsert = (postgresql if dialect == "postgresql" else sqlite).insert
    statement = upsert(_U).values(project=project, user_id=user_id, month_start=month_start, size=size, seconds=seconds)
    db.exec(
        statement.on_conflict_do_update(
            index_elements=list(_SCOPE), set_={"seconds": _U.__table__.c.seconds + statement.excluded.seconds}
        )
    )


def add_notice(db: Session, user_id: str, scope_kind: str, scope_key: str, month: str) -> bool:
    """Record that ``user_id`` was warned for the scope in ``month``; True when the row is new, False when the
    recipient already has it (the unique key), so the caller shows the warning once."""
    dialect = db.get_bind().dialect.name
    upsert = (postgresql if dialect == "postgresql" else sqlite).insert
    statement = upsert(CodeMinionsQuotaNotice).values(
        user_id=user_id, scope_kind=scope_kind, scope_key=scope_key, month=month
    )
    result = db.exec(statement.on_conflict_do_nothing(index_elements=["user_id", "scope_kind", "scope_key", "month"]))
    return bool(result.rowcount)


def existing_notice_keys(db: Session, month: str) -> set[tuple[str, str, str]]:
    """The ``(user_id, scope_kind, scope_key)`` of every notice already recorded for ``month``, in one query."""
    rows = db.exec(
        select(
            CodeMinionsQuotaNotice.user_id, CodeMinionsQuotaNotice.scope_kind, CodeMinionsQuotaNotice.scope_key
        ).where(CodeMinionsQuotaNotice.month == month)
    ).all()
    return set(map(tuple, rows))


def saved_session_ids(db: Session, session_ids: Collection[str]) -> set[str]:
    """The sessions among ``session_ids`` that hold an unapplied pending answer, in one grouped query."""
    if not session_ids:
        return set()
    return set(
        db.exec(
            select(_PA.session_id).where(_PA.session_id.in_(session_ids), _PA.applied_at.is_(None)).distinct()
        ).all()
    )


def stranded_answer_session_ids(db: Session, after: str | None, limit: int) -> list[str]:
    """Ids of ``work`` sessions that hold a kept answer (unapplied, non-null), in id order after ``after``, at most
    ``limit``. The table has no last-attempt column, so the caller rotates through the ids with a cursor instead."""
    query = (
        select(_PA.session_id)
        .join(CodeMinionsSession, CodeMinionsSession.id == _PA.session_id)
        .where(_PA.applied_at.is_(None), _PA.answer.is_not(None), CodeMinionsSession.state == SessionState.WORK)
    )
    if after is not None:
        query = query.where(_PA.session_id > after)
    return list(db.exec(query.distinct().order_by(_PA.session_id).limit(limit)).all())
