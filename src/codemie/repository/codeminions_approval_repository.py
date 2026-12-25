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

"""The CodeMinion-only reads of approvals (spec "Approvals (C119)").

An approval is a ``conversation_decisions`` row of source ``codeminion`` (``models/conversation_decision.py``): the
approval kind is its ``action``, the scope its ``subject``, the scope hash its ``subject_key``, the request preview its
``preview``; the gateway caller, route, tool call id and request ordinal are in ``source_ref``. Its writes (request,
decide, consume, release, cancel) go through ``ConversationDecisionRepository``, the one store both kinds share; this
module keeps the session-scoped reads only the CodeMinion side needs. Returned models are read before the session
closes, so they are safe to use detached.

Two reads serve the reconcile pass's approval-notice recovery: decided approvals of live sessions that have no
``session.approval`` outbox row, and decided approvals whose row is still ``pending`` on a ``suspended`` session and
was queued after its suspend began, so a decision landing while the session was ``suspending`` is recovered too.
"After" is outbox order, never a time: the notice row's ``ordinal`` is greater than that of the session's newest
suspend checkpoint row (the ``session.checkpoint`` row written with the ``suspend`` snapshot row in one transaction).
Ordinals come from one sequence, so no database time is compared with a pod time. A ``suspended`` session with no
such row keeps every pending notice: it is woken rather than a notice lost. The row of an approval is found by its
derived message id.

Expiry is judged on the database clock (``decision_expiry``): ``list`` and ``find_usable`` return their rows with the
database time read in the same statement, and a view is shown at that time.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, Engine, and_, func, or_, update
from sqlmodel import Session, select

from codemie.clients.postgres import get_session
from codemie.repository.conversation_decision_repository import ConversationDecisionRepository, mark_changed
from codemie.repository.decision_expiry import AtDbTime, lapsed, lapsed_sql, read_at_db_time, unexpired_sql
from codemie.rest_api.models.codeminions import (
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    OutboxState,
    SessionState,
    SnapshotReason,
    utcnow,
)
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionSource, DecisionState
from codemie.service.codeminions.channel.outbox import CHECKPOINT_KIND, approval_message_id

_A = ConversationDecision
_S = CodeMinionsSession
_M = CodeMinionsOutboxMessage
_N = CodeMinionsSessionSnapshot
_DECIDED = (DecisionState.APPROVED, DecisionState.DENIED)
_MINION = _A.source == DecisionSource.CODEMINION
NOTICE_KIND = "session.approval"


class CodeMinionsApprovalRepository:
    """The CodeMinion-only reads of approvals. Stateless."""

    def __init__(self, engine: Engine | None = None) -> None:
        # None means the application engine (``get_session`` default); tests pass their own.
        self._engine = engine
        self._decisions = ConversationDecisionRepository(engine=engine)

    @property
    def engine(self) -> Engine | None:
        return self._engine

    @property
    def decisions(self) -> ConversationDecisionRepository:
        """The shared store the approvals' writes go through."""
        return self._decisions

    def get(self, approval_id: str) -> ConversationDecision | None:
        """The approval row of ``approval_id``; None for a missing id or a decision of another kind."""
        with get_session(self._engine) as db:
            row = db.get(_A, approval_id)
            return row if row is not None and row.source == DecisionSource.CODEMINION else None

    def by_ids(self, session_id: str, approval_ids: list[str]) -> dict[str, ConversationDecision]:
        """The session's approval rows among ``approval_ids``, keyed by id, in one query; an empty list gives ``{}``
        with no query. An id of another session is left out."""
        if not approval_ids:
            return {}
        statement = select(_A).where(_MINION, _A.session_id == session_id, _A.id.in_(approval_ids))
        with get_session(self._engine) as db:
            return {row.id: row for row in db.exec(statement).all()}

    def pending_for(self, session_id: str, scope_hash: str) -> ConversationDecision | None:
        """The ``pending`` approval of this session and scope hash, if any."""
        statement = select(_A).where(
            _MINION, _A.session_id == session_id, _A.subject_key == scope_hash, _A.state == DecisionState.PENDING
        )
        with get_session(self._engine) as db:
            return db.exec(statement).first()

    def list(self, session_id: str, state: str | None = None) -> AtDbTime[list[ConversationDecision]]:
        """The session's approvals shown in ``state`` at the database's time, oldest first, with that time; ``state``
        None means every state. The filter is the state ``shown_state`` shows (AR-16): ``approved`` leaves out an
        approved row past its expiry, which ``expired`` includes."""

        def where(now: Any) -> list[Any]:
            found = [_MINION, _A.session_id == session_id]
            return found if state is None else [*found, _shown_in(state, now)]

        with get_session(self._engine) as db:
            return read_at_db_time(db, where, order_by=[_A.created_at, _A.id])

    def pending_counts(self, session_ids: list[str]) -> dict[str, int]:
        """The number of ``pending`` approvals per session, in one grouped query; a session with none is absent."""
        if not session_ids:
            return {}
        statement = (
            select(_A.session_id, func.count())
            .where(_MINION, _A.session_id.in_(session_ids), _A.state == DecisionState.PENDING)
            .group_by(_A.session_id)
        )
        with get_session(self._engine) as db:
            return dict(db.exec(statement).all())

    def find_usable(self, session_id: str, scope_hash: str) -> AtDbTime[ConversationDecision | None]:
        """The newest ``approved``, unused approval of ``session_id`` and ``scope_hash`` whose ``expires_at`` is after
        the database's time, if any, with that time, read in a session of its own. Another session's approval of the
        same scope is never returned."""

        def where(now: Any) -> list[Any]:
            return [
                _MINION,
                _A.session_id == session_id,
                _A.subject_key == scope_hash,
                _A.state == DecisionState.APPROVED,
                _A.consumed_at.is_(None),
                _A.expires_at.is_not(None),
                unexpired_sql(now),
            ]

        with get_session(self._engine) as db:
            read = read_at_db_time(db, where, order_by=[_A.decided_at.desc(), _A.id.desc()], limit=1)
        return AtDbTime(rows=read.rows[0] if read.rows else None, db_now=read.db_now)

    def close_pending(self, session_id: str, decided_by: str) -> int:
        """Every ``pending`` approval of ``session_id`` -> ``cancelled`` (``ConversationDecisionRepository
        .cancel_pending``); the number closed."""
        return self._decisions.cancel_pending(decided_by, session_id=session_id)

    def close_pending_many(
        self,
        session_ids: Sequence[str],
        *,
        decided_by: str,
        now: datetime | None = None,
    ) -> int:
        """Batch-cancel pending CodeMinions approvals across ``session_ids``; returns count updated."""
        if not session_ids:
            return 0
        ts = now if now is not None else utcnow()
        chunk_size = 500
        total = 0
        for start in range(0, len(session_ids), chunk_size):
            chunk = list(session_ids[start : start + chunk_size])
            guard = (_MINION, _A.session_id.in_(chunk), _A.state == DecisionState.PENDING)
            with get_session(self._engine) as db:
                rows = list(db.exec(select(_A).where(*guard)).all())
                if not rows:
                    continue
                result = db.exec(
                    update(_A)
                    .where(*guard)
                    .values(
                        state=DecisionState.CANCELLED,
                        decided_by=decided_by,
                        decided_at=ts,
                    )
                    .execution_options(synchronize_session=False)
                )
                mark_changed(db, rows)
                db.commit()
                total += int(result.rowcount or 0)
        return total

    # --- notice recovery (the reconcile pass reads these each pass) ---------------------------------------------------

    def decided_without_notice(self, session_states: Iterable[str]) -> list[ConversationDecision]:
        """Decided (``approved``/``denied``) approvals of sessions in ``session_states`` with no ``session.approval``
        outbox row, oldest decision first."""
        statement = (
            select(_A)
            .join(_S, _S.id == _A.session_id)
            .where(_MINION, _A.state.in_(_DECIDED), _S.state.in_(list(session_states)))
            .order_by(_A.decided_at, _A.id)
        )
        with get_session(self._engine) as db:
            decided = list(db.exec(statement).all())
            written = _notices(db, {a.session_id for a in decided}, states=None)
        return [a for a in decided if approval_message_id(a.id) not in written]

    def pending_notice_since_suspended(self) -> list[ConversationDecision]:
        """Decided approvals of ``suspended`` sessions whose ``session.approval`` row is still ``pending`` and was
        queued after the suspend began: its ``ordinal`` is greater than that of the session's newest suspend
        checkpoint row. Event order, not time, so no database time meets a pod time. A session with no suspend
        checkpoint row keeps every pending notice (an extra resume, never a lost notice)."""
        statement = (
            select(_A)
            .join(_S, _S.id == _A.session_id)
            .where(_MINION, _A.state.in_(_DECIDED), _S.state == SessionState.SUSPENDED)
            .order_by(_A.decided_at, _A.id)
        )
        with get_session(self._engine) as db:
            decided = list(db.exec(statement).all())
            session_ids = {a.session_id for a in decided}
            pending = _notices(db, session_ids, states=(OutboxState.PENDING,))
            began = _suspend_began(db, session_ids)
        return [
            a for a in decided if _queued_after_suspend(pending.get(approval_message_id(a.id)), began.get(a.session_id))
        ]


def shown_state(row: ConversationDecision, now: datetime | None = None) -> str:
    """The state an approval is shown in at ``now`` (database time, naive UTC): an approved row past its expiry is
    ``expired``, computed on read and never rewritten (AR-1); ``ValueError`` when that needs ``now`` and there is none.
    ``_shown_in`` is the same rule in SQL; keep the two together."""
    if lapsed(row, now):
        return DecisionState.EXPIRED
    return row.state


def _shown_in(state: str, now_expr: Any) -> ColumnElement[bool]:
    """The rows ``shown_state`` shows in ``state`` at the database clock ``now_expr``, as a SQL predicate."""
    if state == DecisionState.APPROVED:
        return and_(_A.state == DecisionState.APPROVED, unexpired_sql(now_expr))
    if state == DecisionState.EXPIRED:
        return or_(_A.state == DecisionState.EXPIRED, lapsed_sql(now_expr))
    return _A.state == state


def _notices(db: Session, session_ids: set[str | None], states: tuple[str, ...] | None) -> dict[str, int]:
    """The ``session.approval`` rows of ``session_ids`` (in ``states``, or any state when None): message id ->
    ordinal."""
    if not session_ids:
        return {}
    statement = select(_M.message_id, _M.ordinal).where(_M.session_id.in_(_ids(session_ids)), _M.kind == NOTICE_KIND)
    if states is not None:
        statement = statement.where(_M.state.in_(list(states)))
    return dict(db.exec(statement).all())


def _suspend_began(db: Session, session_ids: set[str | None]) -> dict[str, int]:
    """Session id -> ordinal of its newest suspend checkpoint row (the ``session.checkpoint`` row of a ``suspend``
    snapshot row); a session with none is absent."""
    if not session_ids:
        return {}
    statement = (
        select(_M.session_id, func.max(_M.ordinal))
        .join(_N, _N.id == _M.snapshot_id)
        .where(_M.session_id.in_(_ids(session_ids)), _M.kind == CHECKPOINT_KIND, _N.reason == SnapshotReason.SUSPEND)
        .group_by(_M.session_id)
    )
    return dict(db.exec(statement).all())


def _queued_after_suspend(notice: int | None, suspend: int | None) -> bool:
    """A pending notice (its ordinal; None when not pending) counts when no suspend is recorded or it is newer."""
    return notice is not None and (suspend is None or notice > suspend)


def _ids(session_ids: set[str | None]) -> list[str]:
    return sorted(s for s in session_ids if s)
