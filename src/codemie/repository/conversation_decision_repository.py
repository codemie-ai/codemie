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

"""The one store of human decisions, for assistant tool calls and CodeMinion approvals alike.

The API is ``request`` (insert pending rows), ``decide`` (one row, under a lock on its whole group), ``consume`` (use
an approved row once, or settle a whole group at a resume), ``open_for`` (what a conversation still waits on) and
``cancel`` (end what can no longer be decided). The per-source behaviour is the ``on_group_complete`` callback a caller
passes to ``decide``, run in the deciding transaction when the decision leaves its group with nothing pending, and, on
PostgreSQL, the orphan rule of assistant rows (``orphan_sql``: an assistant row counts only under its conversation's
current new-form pause).

Every write that changes a row's state marks ``conversation:<id>`` and, for a session's row, ``session:<id>``
(``service/feed_wake.py``), so the conversation stream wakes after the commit. Writes taking a ``db`` join the
caller's transaction; the others open their own short one from ``get_session`` (which joins an ambient
``transactional_session``). Returned rows are refreshed before their session closes, so they are safe detached.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import (
    ColumnElement,
    Engine,
    String,
    and_,
    case,
    column,
    exists,
    false,
    func,
    literal_column,
    or_,
    table,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, array
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased
from sqlmodel import Session, select

from codemie.clients.postgres import get_session
from codemie.core.lease import db_now
from codemie.repository.decision_expiry import AtDbTime, db_time, dialect, lapsed, read_at_db_time, unexpired_sql
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionSource, DecisionState, utcnow
from codemie.service.feed_wake import conversation_key, mark, session_key

_D = ConversationDecision

# ``decided_by`` of a decision a Clear of the chat closed: a later attempt to decide it is ``stale_after_reset``.
CLOSED_BY_RESET = "session-reset"

BeforeCommit = Callable[[Session, list[ConversationDecision]], None]
GroupComplete = Callable[[Session, list[ConversationDecision]], Any]
DecideStatus = Literal["recorded", "repeated", "conflict", "not_found"]


@dataclass(frozen=True)
class Decided:
    """The outcome of ``decide``.

    ``status``: ``recorded`` (written now), ``repeated`` (the row already holds this decision and is unused; nothing
    written), ``conflict`` (the row is past pending in any other way) or ``not_found``. ``row`` is the row as it stands
    after the call (None when not found). ``group_complete``: nothing of the row's group is pending any more. ``extra``:
    what ``on_group_complete`` returned (only on ``recorded`` with the group complete). ``db_now``: the database time
    the decision was judged (and, when recorded, stamped) at; None when not found.
    """

    status: DecideStatus
    row: ConversationDecision | None
    group_complete: bool = False
    extra: Any = None
    db_now: datetime | None = None


def mark_changed(db: Session, rows: Iterable[ConversationDecision]) -> None:
    """Mark the wake keys of ``rows``: their conversations, and the sessions of the CodeMinion ones."""
    for row in rows:
        if row.conversation_id:
            mark(db, conversation_key(row.conversation_id))
        if row.session_id:
            mark(db, session_key(row.session_id))


def is_open(row: ConversationDecision, now: datetime | None) -> bool:
    """The row still waits on someone at ``now`` (database time): pending, or approved, unused and not lapsed.
    ``_open_sql`` in SQL."""
    if row.state == DecisionState.PENDING:
        return True
    return row.state == DecisionState.APPROVED and row.consumed_at is None and not lapsed(row, now)


# A lightweight view of the pause table: its model stays out of this module (and of its metadata).
_PAUSE_COLUMNS = table(
    "conversation_pending_tool_calls",
    column("conversation_id", String),
    column("group_id", String),
    column("items", JSONB),
    column("payload", JSONB),
).c
# The payload key a new-form pause carries its own ``group_id`` under (``new_form_group`` of the pause repository).
PAUSE_GROUP_KEY = "pause_group"
# What an unused decision can still be: the states ``_end_orphans`` (and ``cancel_group``) end.
_UNUSED_STATES = (DecisionState.PENDING, DecisionState.APPROVED, DecisionState.DENIED)


@dataclass(frozen=True)
class OpenFlags:
    """What ``open_for``'s statement saw next to the open rows (PostgreSQL only).

    ``legacy_pause_with_calls``: the pause row is a legacy one with calls (None with no pause row). ``orphans``: the
    conversation has a pending or approved, unused assistant decision outside its current new-form pause
    (``orphan_sql``), which the read left out.
    """

    legacy_pause_with_calls: bool | None
    orphans: bool


def new_form_sql(pause: Any = _PAUSE_COLUMNS) -> ColumnElement[bool]:
    """``new_form_group`` in SQL, the one copy of it: the pause row's ``group_id`` is set and its
    ``payload->>'pause_group'`` equals it. NULL with no group. TO-DO-DROP-ITEMS: goes with the legacy form."""
    return and_(pause.group_id.is_not(None), pause.payload.op("->>")(PAUSE_GROUP_KEY) == pause.group_id)


def orphan_sql(decision: Any = _D) -> ColumnElement[bool]:
    """``decision`` is an unused assistant decision (pending, approved or denied, not used) whose group is not the
    current new-form pause of its conversation: the pause that asked for it is gone, replaced, or overwritten by a pod
    of the previous release. PostgreSQL only (it reads the pause table). The one orphan rule of ``open_for`` and
    ``conversation_pause_repository._end_orphans``. TO-DO-DROP-ITEMS: with ``items`` gone only a replaced or ended
    pause leaves such rows."""
    pause = _PAUSE_COLUMNS
    current = exists().where(
        pause.conversation_id == decision.conversation_id, pause.group_id == decision.group_id, new_form_sql(pause)
    )
    return and_(
        decision.source == DecisionSource.ASSISTANT,
        decision.consumed_at.is_(None),
        decision.state.in_(_UNUSED_STATES),
        ~current,
    )


def _legacy_pause_with_calls(conversation_id: str) -> Any:
    """A scalar subquery: the conversation's pause row has calls in ``items`` and is not new-form (``new_form_sql``);
    NULL with no pause row. TO-DO-DROP-ITEMS: goes with the legacy form."""
    pause = _PAUSE_COLUMNS
    has_calls = (
        func.jsonb_array_length(
            case((func.jsonb_typeof(pause["items"]) == "array", pause["items"]), else_=literal_column("'[]'::jsonb"))
        )
        > 0
    )
    new_form = func.coalesce(new_form_sql(pause), false())
    return select(and_(has_calls, ~new_form)).where(pause.conversation_id == conversation_id).scalar_subquery()


def _open_flags(conversation_id: str) -> Any:
    """One array column: ``[legacy pause with calls, orphans exist]`` (``OpenFlags``)."""
    orphan = aliased(_D)
    orphans = exists().where(
        orphan.conversation_id == conversation_id,
        orphan.state.in_([DecisionState.PENDING, DecisionState.APPROVED]),
        orphan_sql(orphan),
    )
    return array([_legacy_pause_with_calls(conversation_id), orphans])


def _open_sql(now_expr: Any):
    return or_(
        _D.state == DecisionState.PENDING,
        and_(_D.state == DecisionState.APPROVED, _D.consumed_at.is_(None), unexpired_sql(now_expr)),
    )


class ConversationDecisionRepository:
    """Reads and guarded writes of ``conversation_decisions``. Stateless."""

    def __init__(self, engine: Engine | None = None) -> None:
        # None means the application engine (``get_session`` default); tests pass their own.
        self._engine = engine

    @property
    def engine(self) -> Engine | None:
        return self._engine

    # --- reads -------------------------------------------------------------------------------------------------

    def get(self, decision_id: str) -> ConversationDecision | None:
        with get_session(self._engine) as db:
            return db.get(_D, decision_id)

    def by_ids(
        self, decision_ids: Sequence[str], conversation_id: str | None = None
    ) -> AtDbTime[dict[str, ConversationDecision]]:
        """The rows among ``decision_ids`` keyed by id, with the database time, in one query (no rows for an empty
        list); with ``conversation_id`` a row of another conversation is left out."""

        def where(_now: Any) -> list[Any]:
            if not decision_ids:
                return [false()]
            found = [_D.id.in_(list(decision_ids))]
            return found if conversation_id is None else [*found, _D.conversation_id == conversation_id]

        with get_session(self._engine) as db:
            read = read_at_db_time(db, where, order_by=[_D.id])
        return AtDbTime(rows={row.id: row for row in read.rows}, db_now=read.db_now)

    def group(self, group_id: str, db: Session | None = None) -> list[ConversationDecision]:
        """Every row of a group, oldest first."""
        statement = select(_D).where(_D.group_id == group_id).order_by(_D.created_at, _D.id)
        if db is not None:
            return list(db.exec(statement).all())
        with get_session(self._engine) as owned:
            return list(owned.exec(statement).all())

    def open_for(self, conversation_id: str) -> AtDbTime[list[ConversationDecision]]:
        """What the conversation still waits on at the database's time, oldest first, with that time: the pending
        rows, and the approved ones not used and before their expiry.

        On PostgreSQL an assistant row counts only while its group is the conversation's current new-form pause
        (``orphan_sql``), and the same statement reports, as ``AtDbTime.extra`` (``OpenFlags``), whether the pause
        row is a legacy one with calls and whether orphans were left out, so the caller can promote the pause or close
        the orphans without reading the pause row again. Off PostgreSQL the read has no pause check and ``extra`` is
        None.
        """
        with get_session(self._engine) as db:
            if dialect(db) != "postgresql":
                return read_at_db_time(
                    db,
                    lambda now: [_D.conversation_id == conversation_id, _open_sql(now)],
                    order_by=[_D.created_at, _D.id],
                )
            read = read_at_db_time(
                db,
                lambda now: [_D.conversation_id == conversation_id, _open_sql(now), ~orphan_sql()],
                order_by=[_D.created_at, _D.id],
                extra=_open_flags(conversation_id),
            )
        legacy, orphans = read.extra
        return AtDbTime(rows=read.rows, db_now=read.db_now, extra=OpenFlags(legacy, bool(orphans)))

    # --- request -----------------------------------------------------------------------------------------------

    def request(
        self,
        rows: Sequence[ConversationDecision],
        before_commit: BeforeCommit | None = None,
        db: Session | None = None,
    ) -> list[ConversationDecision] | None:
        """Insert ``rows`` (a row with no state is ``pending``) in one transaction.

        ``before_commit(db, rows)`` runs once the rows are flushed and before the commit, so what it writes commits or
        rolls back with them; what it raises is raised after a rollback. None when the insert lost a unique pending
        index (a concurrent request of the same subject won) or a foreign key: nothing is written. With ``db`` the rows
        join the caller's transaction, which then owns the commit (and a lost index raises ``IntegrityError``).
        """
        for row in rows:
            row.state = row.state or DecisionState.PENDING
        if db is not None:
            db.add_all(list(rows))
            db.flush()
            if before_commit is not None:
                before_commit(db, list(rows))
            mark_changed(db, rows)
            return list(rows)
        with get_session(self._engine) as owned:
            try:
                owned.add_all(list(rows))
                owned.flush()
            except IntegrityError:
                owned.rollback()
                return None
            try:
                if before_commit is not None:
                    before_commit(owned, list(rows))
                mark_changed(owned, rows)
                owned.commit()
            except Exception:
                owned.rollback()
                raise
            for row in rows:
                owned.refresh(row)
            return list(rows)

    # --- decide ------------------------------------------------------------------------------------------------

    def decide(  # noqa: PLR0913 - the decision plus its optional guard, lifetime and completion callback
        self,
        decision_id: str,
        to_state: str,
        decided_by: str,
        *,
        session_id: str | None = None,
        lifetime: Callable[[ConversationDecision], timedelta | None] | None = None,
        on_group_complete: GroupComplete | None = None,
    ) -> Decided:
        """Move a ``pending`` row to ``approved`` or ``denied`` in one transaction, its whole group locked.

        The group's rows are taken ``FOR UPDATE`` (in id order), so concurrent decisions on one group run one after
        another and exactly one of them sees the group complete. ``session_id``, when given, must be the row's.
        ``decided_at`` is the database time, read once the group is locked, and ``lifetime(row)`` gives an approved row
        its ``expires_at = decided_at + lifetime``; the outcome carries that time as ``db_now``. ``on_group_complete(db,
        group)`` runs last in the transaction when this decision left nothing of the group pending; what it returns is
        the outcome's ``extra``, and what it raises rolls the decision back and is raised.
        """
        if to_state not in (DecisionState.APPROVED, DecisionState.DENIED):
            raise ValueError(f"Not a decision state: {to_state}")
        with get_session(self._engine) as db:
            found = db.get(_D, decision_id)
            if found is None or (session_id is not None and found.session_id != session_id):
                return Decided("not_found", None)
            group = list(
                db.exec(select(_D).where(_D.group_id == found.group_id).order_by(_D.id).with_for_update()).all()
            )
            row = next((one for one in group if one.id == decision_id), None)
            if row is None:
                return Decided("not_found", None)
            db.refresh(row)
            decided_at = db_time(db)
            if row.state != DecisionState.PENDING:
                repeated = row.state == to_state and row.consumed_at is None
                complete = all(one.state != DecisionState.PENDING for one in group)
                # nothing written; the session closes without a commit, keeping the rows' loaded state
                return Decided("repeated" if repeated else "conflict", row, complete, db_now=decided_at)
            row.state = to_state
            row.decided_by = decided_by
            row.decided_at = decided_at
            span = lifetime(row) if lifetime is not None and to_state == DecisionState.APPROVED else None
            if span is not None:
                row.expires_at = decided_at + span
            db.add(row)
            db.flush()
            complete = all(one.state != DecisionState.PENDING for one in group)
            extra = None
            try:
                if complete and on_group_complete is not None:
                    extra = on_group_complete(db, group)
                mark_changed(db, [row])
                db.commit()
            except Exception:
                db.rollback()
                raise
            db.refresh(row)
            return Decided("recorded", row, complete, extra, db_now=decided_at)

    # --- consume -----------------------------------------------------------------------------------------------

    def consume(self, decision_id: str, consumed_by: str, session_id: str | None = None) -> bool:
        """Use an ``approved`` row once, in one short committed transaction marked with ``consumed_by``.

        The row is locked ``FOR UPDATE NOWAIT`` (a row another consume holds raises the driver's lock-not-available
        error rather than waiting). False when the row is missing, not approved, past its expiry, already used or (with
        ``session_id``) of another session. The expiry is judged on the database clock.
        """
        with get_session(self._engine) as db:
            guard = [
                _D.id == decision_id,
                _D.state == DecisionState.APPROVED,
                _D.consumed_at.is_(None),
                unexpired_sql(db_now(dialect(db))),
            ]
            if session_id is not None:
                guard.append(_D.session_id == session_id)
            locked = db.exec(select(_D.id).where(*guard).with_for_update(nowait=True)).first()
            if locked is None:
                return False
            result = db.exec(
                update(_D)
                .where(*guard)
                .values(state=DecisionState.CONSUMED, consumed_at=utcnow(), consumed_by=consumed_by)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                return False
            db.commit()
        return True

    def release(self, decision_id: str, consumed_by: str, session_id: str | None = None) -> bool:
        """Undo ``consume``: the row used by ``consumed_by`` is ``approved`` and unused again (one short committed
        transaction). False (nothing changed) when the row is not used by ``consumed_by``."""
        guard = [_D.id == decision_id, _D.state == DecisionState.CONSUMED, _D.consumed_by == consumed_by]
        if session_id is not None:
            guard.append(_D.session_id == session_id)
        with get_session(self._engine) as db:
            result = db.exec(
                update(_D)
                .where(*guard)
                .values(state=DecisionState.APPROVED, consumed_at=None, consumed_by=None)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                return False
            db.commit()
        return True

    @staticmethod
    def consume_group(  # noqa: PLR0913 - the group, its consumer, the settlement, its author and the stamp
        db: Session,
        group_id: str,
        consumed_by: str,
        settle: dict[str, str] | None = None,
        decided_by: str = "",
        now: datetime | None = None,
    ) -> list[ConversationDecision]:
        """Settle a whole group in the caller's transaction (a resume): a pending row whose ``subject_key`` is in
        ``settle`` takes that state first (``decided_by``), and a decided, unused row whose state disagrees with
        ``settle`` becomes ``cancelled``, the resume superseding it (it keeps who decided it); then every unused row
        is marked used, an approved row becoming ``consumed`` and a denied one keeping its state. ``now`` is the time
        it stamps (the database-independent clock by default). Returns the group as written."""
        now = now or utcnow()
        settle = settle or {}
        rows = list(db.exec(select(_D).where(_D.group_id == group_id).order_by(_D.id).with_for_update()).all())
        for row in rows:
            wanted = settle.get(row.subject_key)
            if row.state == DecisionState.PENDING and wanted is not None:
                row.state, row.decided_by, row.decided_at = wanted, decided_by, now
            elif (
                wanted is not None
                and row.consumed_at is None
                and row.state in (DecisionState.APPROVED, DecisionState.DENIED)
                and row.state != wanted
            ):
                row.state = DecisionState.CANCELLED
                db.add(row)
                continue
            if row.consumed_at is not None or row.state not in (DecisionState.APPROVED, DecisionState.DENIED):
                continue
            if row.state == DecisionState.APPROVED:
                row.state = DecisionState.CONSUMED
            row.consumed_at, row.consumed_by = now, consumed_by
            db.add(row)
        db.flush()
        mark_changed(db, rows)
        return rows

    @staticmethod
    def release_group(
        db: Session, rows: Sequence[ConversationDecision], consumed_by: str, consumed_at: datetime
    ) -> list[ConversationDecision]:
        """Undo ``consume_group`` for ``rows`` in the caller's transaction: a row of ``rows`` still used by
        ``consumed_by`` at ``consumed_at`` is unused again, ``consumed`` going back to ``approved`` and a denied row
        only losing its marks. A row used before (another consumer or another time) and a cancelled one are left as
        they are. Returns the rows it reopened."""
        ids = [row.id for row in rows]
        if not ids:
            return []
        found = list(
            db.exec(
                select(_D)
                .where(_D.id.in_(ids), _D.consumed_by == consumed_by, _D.consumed_at == consumed_at)
                .order_by(_D.id)
                .with_for_update()
            ).all()
        )
        for row in found:
            if row.state == DecisionState.CONSUMED:
                row.state = DecisionState.APPROVED
            row.consumed_at, row.consumed_by = None, None
            db.add(row)
        db.flush()
        mark_changed(db, found)
        return found

    # --- cancel ------------------------------------------------------------------------------------------------

    @staticmethod
    def cancel_group(db: Session, group_id: str, decided_by: str) -> int:
        """End a group that will never be used, in the caller's transaction: every row not yet used becomes
        ``cancelled`` (a decided row keeps who decided it). The number of rows cancelled."""
        rows = list(
            db.exec(
                select(_D)
                .where(
                    _D.group_id == group_id,
                    _D.consumed_at.is_(None),
                    _D.state.in_([DecisionState.PENDING, DecisionState.APPROVED, DecisionState.DENIED]),
                )
                .with_for_update()
            ).all()
        )
        now = utcnow()
        for row in rows:
            row.state = DecisionState.CANCELLED
            row.decided_by = row.decided_by or decided_by
            row.decided_at = row.decided_at or now
            db.add(row)
        db.flush()
        mark_changed(db, rows)
        return len(rows)

    @staticmethod
    def cancel_pending_in(db: Session, decided_by: str, *, session_id: str, include_approved: bool = False) -> int:
        """Every ``pending`` row of a session -> ``cancelled`` with ``decided_by`` and ``decided_at`` now, in the
        caller's transaction (no commit); with ``include_approved`` also the ``approved`` rows not used yet (a Clear
        must not leave an approval another turn could consume). The number of rows cancelled (0 when none)."""
        states = [DecisionState.PENDING, DecisionState.APPROVED] if include_approved else [DecisionState.PENDING]
        guard = [_D.session_id == session_id, _D.state.in_(states)]
        if include_approved:
            guard.append(_D.consumed_at.is_(None))
        rows = list(db.exec(select(_D).where(*guard)).all())
        if not rows:
            return 0
        result = db.exec(
            update(_D)
            .where(*guard)
            .values(state=DecisionState.CANCELLED, decided_by=decided_by, decided_at=utcnow())
            .execution_options(synchronize_session=False)
        )
        mark_changed(db, rows)
        return result.rowcount or 0

    def cancel_pending(self, decided_by: str, *, session_id: str) -> int:
        """``cancel_pending_in`` in one short transaction of its own."""
        with get_session(self._engine) as db:
            count = self.cancel_pending_in(db, decided_by, session_id=session_id)
            if count:
                db.commit()
            else:
                db.rollback()
            return count
