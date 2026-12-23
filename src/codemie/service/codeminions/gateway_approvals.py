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

"""The sandbox session's approval sink and `gateway.decision` hook for the integration gateway (AC3, AC4, AC6, AC7).

`SessionApprovalSink.find_or_create` stores the core's binding as the approval `scope` (also the admin card's
`tool_args`) through `ApprovalService.request`. Logs carry ids, kinds and error type names only.

`claim` (CR-010) is a short committed transaction: the guarded consume marks the row ``consumed`` by a claim id (the
request id, else a generated one) and commits before `claim` returns, so no connection, transaction or row lock is
held while the core writes the strict audit rows. The claim's `commit` is then a no-op, and its `rollback` is a
compensating short transaction that puts the row back to ``approved`` only while it is still consumed by that claim id,
so a failed strict audit write (or an answer given without the step task's result) never burns the approval. The
core runs the rollback off the answer path (AR-14); a release that raises is tried again after each of
`RELEASE_RETRY_DELAYS`, so a short database failover does not consume the approval. A race loser finds the row consumed
(or, with ``NOWAIT``, locked by the winner's short transaction) and gets None at once. An answer cancelled during the
claim's commit releases the claim when the commit ends. Accepted cost (CR-010): a process that dies between the claim
and its release, or a database outage longer than the retry window, leaves the approval consumed without an allow row;
the write stays refused and the agent asks again.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from sqlalchemy import Engine
from sqlalchemy.exc import DBAPIError

from codemie.configs.logger import logger
from codemie.core.thread_context import ContextExecutor
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.service.codeminions.approvals import (
    ApprovalConflict,
    ApprovalService,
    ApprovalSessionEnded,
    ApprovalView,
)
from codemie.service.codeminions.sessions.events import append_backend_event
from codemie.service.integration_gateway.approvals import ApprovalDisplay, ApprovalRef, Binding, binding_scope
from codemie.service.integration_gateway.lanes import LaneName
from codemie.service.integration_gateway.seams import DecisionNote
from codemie.service.integration_gateway.types import Deny, DenyReason
from codemie.service.codeminions.event_kinds import GATEWAY_DECISION

_CALLER = "integration-gateway"
_LOCK_NOT_AVAILABLE = "55P03"
_DECISION_KIND = GATEWAY_DECISION
_SESSION_ENDED = "sandbox session is no longer active"
# Waits before each further release attempt after one that raised (AR-14): three attempts over about three seconds.
RELEASE_RETRY_DELAYS: tuple[float, ...] = (0.5, 2.5)


def _lock_not_available(exc: BaseException) -> bool:
    """A PostgreSQL ``lock_not_available`` error (another claim holds the row), as raised through SQLAlchemy."""
    orig = getattr(exc, "orig", None)
    return (getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)) == _LOCK_NOT_AVAILABLE


class _SessionClaim:
    """A committed consume (CR-010). `commit` keeps it; `rollback` releases it. The first answer ends it."""

    def __init__(self, approvals: CodeMinionsApprovalRepository, session_id: str, approval_id: str, claim_id: str):
        self._approvals = approvals
        self._session_id = session_id
        self.approval_id = approval_id
        self.claim_id = claim_id
        self._done = False

    # ApprovalClaim Protocol: async without await, signature fixed by the Protocol it implements
    async def commit(self) -> None:  # NOSONAR(S7503)
        self._done = True  # the consume is already committed

    async def rollback(self) -> None:
        if self._done:
            return
        self._done = True
        await self.release_with_retry()

    async def release_with_retry(self) -> None:
        """`release` off the loop; one that raises is tried again after each of `RELEASE_RETRY_DELAYS`, and the last
        error is raised (the approval then stays consumed: the CR-010 residual)."""
        for delay in RELEASE_RETRY_DELAYS:
            try:
                await asyncio.to_thread(self.release)
                return
            except Exception as exc:
                logger.warning(
                    f"Gateway approval claim release failed, retrying: session={self._session_id} "
                    f"approval={self.approval_id} error={type(exc).__name__}"
                )
            await asyncio.sleep(delay)
        await asyncio.to_thread(self.release)

    def release(self) -> None:
        """The compensating transaction (blocking); a row no longer consumed by this claim is left as it is."""
        if not self._approvals.decisions.release(self.approval_id, self.claim_id, session_id=self._session_id):
            logger.warning(
                f"Gateway approval claim not released, no longer held: session={self._session_id} "
                f"approval={self.approval_id}"
            )


class SessionApprovalSink:
    """The core's `ApprovalSink` for one sandbox session.

    `executor` is the lane's own, set on the fast lane: `find_or_create` and the claim run on it, so they never wait
    behind the default executor's work. None keeps the default executor."""

    def __init__(self, session_id: str, engine: Engine | None = None, executor: ContextExecutor | None = None) -> None:
        self.session_id = session_id
        self._executor = executor
        self._approvals = CodeMinionsApprovalRepository(engine=engine)
        self._service = ApprovalService(self._approvals, CodeMinionsSessionRepository(engine=engine))

    async def find_or_create(self, binding: Binding, display: ApprovalDisplay | None = None) -> ApprovalRef | Deny:
        """The approval for `binding`; `revoked` when the session has ended (AR-20), which is never asked again.

        `display` is stored on a new row only; a reused row keeps its first tag and preview."""
        scope = binding_scope(binding)
        try:
            view = await self._run(self._request, scope["binding_kind"], scope, display)
        except ApprovalSessionEnded:
            logger.info(f"Gateway approval refused, session ended: session={self.session_id}")
            return Deny(DenyReason.REVOKED, _SESSION_ENDED)
        return ApprovalRef(id=view.id, state=str(view.state))

    async def _run(self, fn: Callable[..., Any], *args: Any) -> Any:
        """`fn` off the loop: on the lane's executor when one is set, else on the default one."""
        if self._executor is None:
            return await asyncio.to_thread(fn, *args)
        return await asyncio.get_running_loop().run_in_executor(self._executor, fn, *args)

    def _request(self, kind: str, scope: dict[str, Any], display: ApprovalDisplay | None) -> ApprovalView:
        """`ApprovalService.request`; a lost insert race is asked once more, which finds the winner. Blocking."""
        try:
            return self._service.request(
                self.session_id,
                _CALLER,
                None,
                kind=kind,
                scope=scope,
                usable=True,
                display=display,
            )
        except ApprovalSessionEnded:
            raise
        except ApprovalConflict:
            return self._service.request(
                self.session_id,
                _CALLER,
                None,
                kind=kind,
                scope=scope,
                usable=True,
                display=display,
            )

    async def claim(self, approval_id: str, request_id: str | None) -> _SessionClaim | None:
        claim = _SessionClaim(self._approvals, self.session_id, approval_id, request_id or f"claim-{uuid4().hex}")
        taken = asyncio.ensure_future(self._run(self._take, claim))
        try:
            won = await asyncio.shield(taken)
        except asyncio.CancelledError:
            taken.add_done_callback(_release_when_won(claim))
            raise
        return claim if won else None

    def _take(self, claim: _SessionClaim) -> bool:
        """The committed consume (blocking); a row locked by another claim counts as a lost race."""
        try:
            won = self._service.claim(self.session_id, claim.approval_id, claim.claim_id)
        except DBAPIError as exc:
            if not _lock_not_available(exc):
                raise
            logger.info(
                f"Gateway approval claim lost, row locked: session={self.session_id} approval={claim.approval_id}"
            )
            return False
        if not won:
            logger.info(f"Gateway approval claim lost: session={self.session_id} approval={claim.approval_id}")
        return won


# Releases of claims whose answer was cancelled, kept referenced until they end.
_RELEASES: set[asyncio.Task[None]] = set()


def _release_when_won(claim: _SessionClaim) -> Callable[[asyncio.Future[bool]], None]:
    """For a claim whose answer was cancelled: once its commit ends, release it if it won (off the loop)."""

    def done(taken: asyncio.Future[bool]) -> None:
        if taken.cancelled() or taken.exception() is not None or not taken.result():
            return
        task = asyncio.ensure_future(_release_quietly(claim))
        _RELEASES.add(task)
        task.add_done_callback(_RELEASES.discard)

    return done


async def _release_quietly(claim: _SessionClaim) -> None:
    try:
        await claim.release_with_retry()
    except Exception as exc:
        logger.warning(f"Gateway approval claim not released: approval={claim.approval_id} error={type(exc).__name__}")


_SETUP_PHASE = "setup"


class SessionDecisionHook:
    """Appends `gateway.decision` for one sandbox session, in a transaction of its own; a failure is logged only.

    A fast-lane note (a public host) is appended when it is a deny, or in the setup phase; a fast-lane allow in the work
    phase appends nothing, so the feed is not flooded by the agent's own package fetches.
    """

    def __init__(self, session_id: str, phase: str, events: CodeMinionsEventRepository | None = None) -> None:
        self.session_id = session_id
        self.phase = phase
        self._events = events

    async def decided(self, note: DecisionNote) -> None:
        if note.lane == LaneName.FAST and note.decision != "deny" and self.phase != _SETUP_PHASE:
            return
        payload: dict[str, Any] = {
            "decision": note.decision,
            "phase": self.phase,
            "route": note.route,
            "method": note.method,
            "url": note.url,
            "parent_id": note.tool_call_id,  # the request's tool-call tag, null when it carried none
        }
        optional = {
            "reason": note.reason,
            "approval_id": note.approval_id,
            "request_id": note.request_id,
            "request": dict(note.request) if note.request is not None else None,
        }
        payload.update({key: value for key, value in optional.items() if value is not None})
        try:
            await append_backend_event(self.session_id, _DECISION_KIND, payload, events=self._events)
        except Exception as exc:
            logger.warning(
                f"Gateway decision event not appended: session={self.session_id} route_class={note.route_class} "
                f"error={type(exc).__name__}"
            )
