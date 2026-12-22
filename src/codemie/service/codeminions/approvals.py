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

"""CodeMinions admin approvals (spec "Approvals (C119)").

``request`` creates a pending approval, or returns the pending one of the same session and scope: the service computes
``scope_hash`` from the canonical JSON of ``scope`` (sorted keys), so key order never makes a second approval, and a
race on the partial unique index returns the winner. ``decide`` is a guarded ``pending`` -> ``approved``/``denied``
update recording ``decided_by``/``decided_at``; it never touches the session row. After the commit it calls the
decision hook, best-effort: a hook that raises is logged (error type only) and does not change the decision.

Validity (AR-1): this service is its only reader. A pending approval never lapses; it ends by a human decision or,
when its session is stopped or revoked, by ``close_pending`` (``expired``, ``decided_by`` naming why). An approval
gets ``expires_at = decided_at +`` its binding's lifetime (``integration_gateway.approvals.lifetime_of``) when it is
approved; ``request(usable=True)`` returns only an approved, unconsumed row before its expiry, and a view shows an
approved row past its expiry as ``expired`` (computed on read, nothing rewritten). An approval of a stopped, failed or
revoked session is closed the same way when it is touched (decide, request, claim, list), best effort, and is never
decided or used. The default hook is a no-op; the wiring passes
``approval_notice.ApprovalNotices``, which writes the ``session.approval`` outbox row and resumes a ``suspended``
session. A hook that never ran, or wrote its row and never resumed, is recovered by the reconcile pass
(``sessions/reconcile_channel.ChannelSteps.approval_notices``).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime
from typing import Any, Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel
from sqlmodel import Session

from codemie.core.tool_call_pending import ToolCallPendingEvent
from codemie.configs.logger import logger
from sqlalchemy import func
from sqlmodel import select

from codemie.repository.conversation_decision_repository import CLOSED_BY_RESET
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository, shown_state
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.repository.codeminions_turn_boundaries import boundary_condition
from codemie.rest_api.models.codeminions import (
    ApprovalKind,
    ApprovalState,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    SessionState,
)
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionAccess, DecisionSource
from codemie.service.codeminions.channel.errors import ContractNotServed
from codemie.service.codeminions.sessions.events import append_backend_event_in
from codemie.service.codeminions.sessions.service import SessionConflict, SessionNotFound, SessionTooLarge
from codemie.service.integration_gateway.approvals import ApprovalDisplay, lifetime_of
from codemie.service.codeminions.event_kinds import APPROVAL_DECIDED, APPROVAL_REQUESTED

# Cap on the canonical JSON of a scope, in bytes.
MAX_SCOPE_BYTES = 16 * 1024

ApprovalAction = Literal["allow", "deny"]
CloseReason = Literal["stopped", "revoked", "reset"]
_SESSION_NOT_FOUND = "Session not found"
_CLOSED_BY: dict[str, str] = {
    "stopped": "session-stopped",
    "revoked": "session-revoked",
    "reset": CLOSED_BY_RESET,
}
_ENDED_STATES = frozenset({SessionState.STOPPED, SessionState.FAILED})
_DECIDED_STATES = frozenset({ApprovalState.APPROVED, ApprovalState.DENIED, ApprovalState.CONSUMED})
_ACCESS: dict[str, str] = {
    ApprovalKind.HTTP_READ: DecisionAccess.READ,
    ApprovalKind.HTTP_WRITE: DecisionAccess.WRITE,
    ApprovalKind.GIT_PUSH: DecisionAccess.WRITE,
}


def new_approval_id() -> str:
    """An approval id; the ``apr-`` prefix marks its card's thought id in the chat projection."""
    return f"apr-{uuid4().hex}"


class ApprovalNotFound(SessionNotFound):
    """No such session, no such approval, or the approval belongs to another session (404)."""


class ApprovalConflict(SessionConflict):
    """The approval is no longer pending, or a race on it was lost (409)."""

    reason = "approval_closed"


class ApprovalSessionEnded(ApprovalConflict):
    """The approval's session has ended or is revoked, so it gets no approval and none is decided (409). Not a race:
    asking again gives the same answer (AR-20)."""


class ApprovalSessionRevoked(ApprovalSessionEnded):
    """The approval's session is revoked (409, ``session_revoked``)."""

    reason = "session_revoked"


class ApprovalTooLarge(SessionTooLarge):
    """The canonical scope exceeds ``MAX_SCOPE_BYTES`` (422)."""


def canonical_scope(scope: dict[str, Any]) -> str:
    return json.dumps(scope, sort_keys=True, separators=(",", ":"))


def scope_hash(scope: dict[str, Any]) -> str:
    """SHA-256 (hex) of the canonical JSON of ``scope``; raises ``ApprovalTooLarge`` above the size cap."""
    canonical = canonical_scope(scope).encode("utf-8")
    if len(canonical) > MAX_SCOPE_BYTES:
        raise ApprovalTooLarge(f"Approval scope exceeds {MAX_SCOPE_BYTES} bytes")
    return hashlib.sha256(canonical).hexdigest()


class ApprovalView(BaseModel):
    """An approval as the admin API returns it, with its card in the chat ``ToolCallPendingEvent`` shape."""

    id: str
    session_id: str | None
    caller: str | None
    route: str | None
    kind: str
    state: str
    scope: dict[str, Any]
    created_at: datetime
    decided_by: str | None
    decided_at: datetime | None
    expires_at: datetime | None
    card: ToolCallPendingEvent

    @classmethod
    def build(cls, row: ConversationDecision, now: datetime | None = None, *, stored: bool = False) -> ApprovalView:
        """The view of an approval row; ``stored`` keeps the stored state (a notice reads it), else an approval lapsed
        at ``now`` (the database time it was read at) is shown expired (the row is not rewritten). An approved row
        with an expiry needs ``now``: there is no pod-clock default."""
        state = row.state if stored else shown_state(row, now)
        return cls(
            id=row.id,
            session_id=row.session_id,
            caller=row.ref("caller"),
            route=row.ref("route"),
            kind=row.action,
            state=state,
            scope=row.subject,
            created_at=row.created_at,
            decided_by=row.decided_by,
            decided_at=row.decided_at,
            expires_at=row.expires_at,
            card=ToolCallPendingEvent(pending_tool_call_id=row.id, tool_name=row.action, tool_args=row.subject),
        )


class ApprovalDecisionHook(Protocol):
    """Called once after a decision commits; ``ApprovalNotices`` writes the notice and resumes the session."""

    async def decided(self, view: ApprovalView) -> None: ...


class NoopDecisionHook:
    """The default hook: does nothing (the reconcile pass recovers the notice when ``ApprovalNotices`` is wired)."""

    # protocol hook, this default ignores the view
    # ApprovalDecisionHook Protocol: async without await, signature fixed by the Protocol it implements
    async def decided(self, view: ApprovalView) -> None:  # noqa: ARG002  # NOSONAR(S7503)
        return None


def _append_requested(db: Session, rows: list[ConversationDecision]) -> None:
    """``approval.requested`` for a new row, with ``parent_id`` the row's tool-call tag (``source_ref.tool_call_id``,
    null when it has none; contract 257a937, the key the event carried before was ``tool_call_id``). The event's
    ordinal is kept on the row as ``source_ref.requested_ordinal`` (a decided card's placement reads it) and the turn
    it falls in (the session's turn boundaries before it) as ``turn_index``."""
    [row] = rows
    payload: dict[str, Any] = {
        "approval_id": row.id,
        "kind": row.action,
        "scope": row.subject,
        "parent_id": row.ref("tool_call_id"),
    }
    event = append_backend_event_in(db, row.session_id, APPROVAL_REQUESTED, payload)
    row.source_ref = {**(row.source_ref or {}), "requested_ordinal": event.ordinal}
    row.turn_index = db.exec(
        select(func.count())
        .select_from(CodeMinionsSessionEvent)
        .where(
            CodeMinionsSessionEvent.session_id == row.session_id,
            CodeMinionsSessionEvent.ordinal < event.ordinal,
            boundary_condition(),
        )
    ).one()
    db.add(row)
    db.flush()


def _append_decided(db: Session, row: ConversationDecision) -> None:
    """``approval.decided`` as the last write of the decision. When the session's binding speaks a contract version
    this build does not serve, the event is skipped and logged and the decision commits (AR-9): a human decision is
    never blocked by it. A refused append writes nothing, so the transaction is left as it was."""
    decision = "approved" if row.state == ApprovalState.APPROVED else "denied"
    try:
        append_backend_event_in(
            db,
            row.session_id,
            APPROVAL_DECIDED,
            {
                "approval_id": row.id,
                "kind": row.action,
                "decision": decision,
                "decided_by": row.decided_by,
                "parent_id": row.ref("tool_call_id"),
            },
        )
    except ContractNotServed as exc:
        logger.warning(
            f"CodeMinions approval.decided not appended: session={row.session_id} approval={row.id} "
            f"error={type(exc).__name__}"
        )


def decided_in(db: Session, row: ConversationDecision) -> ApprovalView:
    """The CodeMinion part of a recorded decision, in the deciding transaction: the session must still be live (else
    ``ApprovalSessionEnded``/``ApprovalNotFound`` rolls the decision back), an approval gets its expiry from its
    binding's lifetime (AR-1), and ``approval.decided`` is appended last. Returns the decided view."""
    session = db.get(CodeMinionsSession, row.session_id) if row.session_id else None
    if session is None:
        raise ApprovalNotFound(_SESSION_NOT_FOUND)
    if session.revoked:
        raise ApprovalSessionRevoked("The session is revoked; its approvals are closed")
    if session.state in _ENDED_STATES:
        raise ApprovalSessionEnded("The session has ended; its approvals are closed")
    if row.state == ApprovalState.APPROVED and row.decided_at is not None:
        row.expires_at = row.decided_at + lifetime_of(row.subject)
        db.add(row)
        db.flush()
    _append_decided(db, row)
    return decided_view(row)


def decided_view(row: ConversationDecision) -> ApprovalView:
    """The view a decision's notice reads: the stored decision at its decision time. A row the gateway already
    consumed is reported ``approved``, so a notice only ever says approved or denied."""
    view = ApprovalView.build(row, row.decided_at)
    if view.state == ApprovalState.CONSUMED:
        return view.model_copy(update={"state": ApprovalState.APPROVED})
    return view


class ApprovalService:
    """Request, list and decide CodeMinions approvals. Holds no state of its own."""

    def __init__(
        self,
        approvals: CodeMinionsApprovalRepository,
        sessions: CodeMinionsSessionRepository,
        hook: ApprovalDecisionHook | None = None,
    ) -> None:
        self._approvals = approvals
        self._sessions = sessions
        self._hook: ApprovalDecisionHook = hook or NoopDecisionHook()

    def request(  # noqa: PLR0913  # the approval's identity plus the optional usable lookup
        self,
        session_id: str | None,
        caller: str | None,
        route: str | None,
        kind: str,
        scope: dict[str, Any],
        usable: bool = False,
        display: ApprovalDisplay | None = None,
    ) -> ApprovalView:
        """Create a pending approval, or return the pending one of the same session and scope.

        With ``usable`` an approved, unconsumed approval of the same session and scope before its expiry is returned
        first (AR-21: a pending card raised while it was claimed does not shadow it). A new pending row appends
        ``approval.requested`` as the last write of its transaction; returning an existing row appends nothing. A
        session that has ended or is revoked gets no approval (``ApprovalSessionEnded``). ``display`` is display
        only: its ``tool_call_id`` and ``request`` preview are stored on a new row, never part of ``scope`` or
        ``scope_hash``; a returned existing row keeps its own.
        """
        if session_id is None:
            raise ValueError("A CodeMinions approval requires a session")
        approval_kind = ApprovalKind(kind)
        digest = scope_hash(scope)
        session = self._require_live(session_id)
        if usable:
            found = self._approvals.find_usable(session_id, digest)
            if found.rows is not None:
                return ApprovalView.build(found.rows, found.db_now)
        existing = self._approvals.pending_for(session_id, digest)
        if existing is not None:
            return ApprovalView.build(existing)
        approval_id = new_approval_id()
        ref = {"caller": caller, "route": route, "tool_call_id": display.tool_call_id if display else None}
        row = ConversationDecision(
            id=approval_id,
            conversation_id=session.conversation_id,
            group_id=approval_id,
            source=DecisionSource.CODEMINION,
            action=approval_kind.value,
            access=_ACCESS.get(approval_kind),
            subject=scope,
            subject_key=digest,
            preview=display.request if display else None,
            session_id=session_id,
            assistant_id=session.assistant_id,
            source_ref={key: value for key, value in ref.items() if value is not None},
        )
        stored = self._approvals.decisions.request([row], before_commit=_append_requested)
        if stored is None:  # a concurrent request won the pending index: return its row
            winner = self._approvals.pending_for(session_id, digest)
            if winner is None:
                raise ApprovalConflict("Approval request lost a race; retry")
            return ApprovalView.build(winner)
        [created] = stored
        logger.info(f"CodeMinions approval requested: session={session_id} approval={created.id} kind={created.action}")
        return ApprovalView.build(created)

    def claim(self, session_id: str, approval_id: str, claim_id: str) -> bool:
        """The gateway's single-use consume (committed, ``CodeMinionsApprovalRepository.claim``); False for an
        approval of a session that has ended or is revoked, which is closed instead. Blocking."""
        session = self._sessions.get(session_id)
        if session is None or self._closed_if_ended(session):
            return False
        return self._approvals.decisions.consume(approval_id, claim_id, session_id=session_id)

    async def close_pending(self, session_id: str, reason: CloseReason) -> int:
        """Close every still-pending approval of a stopped or revoked session as ``expired`` (``decided_by``
        ``session-stopped``/``session-revoked``); no expiry, no ``approval.decided``. Idempotent: the count closed."""
        return await asyncio.to_thread(self._close_pending, session_id, reason)

    def _close_pending(self, session_id: str, reason: CloseReason) -> int:
        closed = self._approvals.close_pending(session_id, _CLOSED_BY[reason])
        if closed:
            logger.info(f"CodeMinions approvals closed: session={session_id} reason={reason} count={closed}")
        return closed

    def _closed_if_ended(self, session: CodeMinionsSession) -> bool:
        """True when the session is revoked or ended; its pending approvals are then closed (best effort)."""
        if not session.revoked and session.state not in _ENDED_STATES:
            return False
        try:
            self._close_pending(session.id, "revoked" if session.revoked else "stopped")
        except Exception as exc:  # noqa: BLE001 - the safety net never fails the read; type name only
            logger.warning(f"CodeMinions approvals not closed: session={session.id} error={type(exc).__name__}")
        return True

    def _require_live(self, session_id: str) -> CodeMinionsSession:
        session = self._sessions.get(session_id)
        if session is None:
            raise ApprovalNotFound(_SESSION_NOT_FOUND)
        if self._closed_if_ended(session):
            if session.revoked:
                raise ApprovalSessionRevoked("The session is revoked; its approvals are closed")
            raise ApprovalSessionEnded("The session has ended; its approvals are closed")
        return session

    def list(self, session_id: str, state: str | None = ApprovalState.PENDING) -> list[ApprovalView]:
        """The session's approvals shown in ``state`` (``None`` for every state), oldest first. The filter and the
        view read validity the same way (AR-16): a lapsed approval is listed and shown ``expired``, never
        ``approved``. An ended or revoked session's pending ones are closed."""
        session = self._sessions.get(session_id)
        if session is None:
            raise ApprovalNotFound(_SESSION_NOT_FOUND)
        self._closed_if_ended(session)
        read = self._approvals.list(session_id, state)
        return [ApprovalView.build(row, read.db_now) for row in read.rows]

    async def notify_decided(self, approval_id: str) -> None:
        """The step after a decision committed on the generic route: notice and wake for the decided approval.

        A same-action repeat on that route returns before the decision hook runs, so the session is checked again
        here, as ``decided_in`` checks it: nothing is sent unless the approval is decided and its session exists, is
        not revoked and has not ended. Blocking reads run off the event loop."""
        view = await asyncio.to_thread(self._decided_view_of_live_session, approval_id)
        if view is not None:
            await self.notify(view)

    def _decided_view_of_live_session(self, approval_id: str) -> ApprovalView | None:
        row = self._approvals.get(approval_id)
        if row is None or row.session_id is None or row.state not in _DECIDED_STATES:
            return None
        session = self._sessions.get(row.session_id)
        if session is None or session.revoked or session.state in _ENDED_STATES:
            return None
        return decided_view(row)

    async def notify(self, view: ApprovalView) -> None:
        """Run the decision hook for a recorded decision, best effort: a hook that raises is logged."""
        try:
            await self._hook.decided(view)
        except Exception as exc:
            logger.warning(
                f"CodeMinions approval hook failed: session={view.session_id} approval={view.id} "
                f"error={type(exc).__name__}"
            )
