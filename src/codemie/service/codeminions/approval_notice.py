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

"""Approval notices to the host (spec "Approval decisions", AC10).

``ApprovalNotices`` is the decision hook of ``ApprovalService``. It writes one ``session.approval`` outbox row per
decision, ``{approval_id, decision, scope_summary}``, whose message id is derived from the approval id
(``approval_message_id``), with on-conflict-do-nothing, so a repeated hook or a recovery writes nothing more. Then it
resumes a ``suspended`` session through the sessions service (the guarded ``suspended -> resuming``), or asks the
channel to deliver. The row stays ``pending`` until the session is deliverable again (``outbox.deliverable``): it is
never sent while ``suspended``.

The reconcile pass recovers a hook that never ran, or that wrote its row and crashed before the resume
(``sessions/reconcile_channel.ChannelSteps``). No host event raises an approval here, and nothing is written into the
event history. Logs carry ids, kinds, states and error type names only; never the scope.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from codemie.clients.postgres import get_session
from codemie.configs.logger import logger
from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.rest_api.models.codeminions import OutboxState, SessionState
from codemie.service.codeminions.channel.outbox import approval_message_id

if TYPE_CHECKING:
    from sqlalchemy import Engine

    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
    from codemie.service.codeminions.sessions.host_channel import HostChannel

APPROVAL_KIND = "session.approval"
MAX_SUMMARY_CHARS = 200
_ELLIPSIS = "..."

Resume = Callable[[str], Awaitable[Any]]


class DecidedApproval(Protocol):
    """What a notice reads from an approval: ``ApprovalView`` and the approval row both fit."""

    id: str
    session_id: str | None
    kind: str
    state: str
    scope: dict[str, Any]


def scope_summary(kind: str, scope: dict[str, Any]) -> str:
    """The approval kind and the scope's top-level keys, never a value (values may carry URLs or secrets)."""
    summary = f"{kind}: {', '.join(sorted(str(key) for key in scope))}" if scope else kind
    if len(summary) <= MAX_SUMMARY_CHARS:
        return summary
    return summary[: MAX_SUMMARY_CHARS - len(_ELLIPSIS)] + _ELLIPSIS


def notice_payload(approval: DecidedApproval) -> dict[str, str]:
    return {
        "approval_id": approval.id,
        "decision": str(approval.state),
        "scope_summary": scope_summary(str(approval.kind), approval.scope),
    }


class ApprovalNotices:
    """Writes the ``session.approval`` row of a decision, then resumes the session or delivers.

    ``resume`` is the sessions service's ``resume`` (``CodeMinionsSessionService.resume``); ``host`` the channel whose
    ``deliver`` sends the session's deliverable rows; ``engine`` None means the application engine.
    """

    def __init__(
        self,
        sessions: CodeMinionsSessionRepository,
        host: HostChannel,
        resume: Resume,
        *,
        engine: Engine | None = None,
    ) -> None:
        self._sessions = sessions
        self._host = host
        self._resume = resume
        self._engine = engine

    async def decided(self, view: DecidedApproval) -> None:
        """The decision hook: write the row, then wake the session while its notice is undelivered: the row was just
        written, or an earlier one is still ``pending`` (a repeat retries a lost notice, never a delivered one)."""
        if view.session_id is None:
            return
        written = await asyncio.to_thread(self.write, view)
        if written or await asyncio.to_thread(self.notice_state, view) == OutboxState.PENDING:
            await self.wake(view.session_id)

    def notice_state(self, approval: DecidedApproval) -> OutboxState | None:
        with get_session(self._engine) as db:
            return outbox_repo.state_of(db, str(approval.session_id), approval_message_id(approval.id))

    def write(self, approval: DecidedApproval) -> bool:
        """Write the approval's row; ``False`` when it already exists (nothing changes then)."""
        message_id = approval_message_id(approval.id)
        with get_session(self._engine) as db:
            written = outbox_repo.insert_message(
                db, str(approval.session_id), message_id, APPROVAL_KIND, notice_payload(approval)
            )
            db.commit()
        if written:
            logger.info(
                f"CodeMinions approval notice written: session={approval.session_id} approval={approval.id} "
                f"message={message_id} state={approval.state}"
            )
        return written

    async def wake(self, session_id: str) -> None:
        """Resume a ``suspended`` session; otherwise deliver its rows (a no-op until it is deliverable)."""
        session = await asyncio.to_thread(self._sessions.get, session_id)
        if session is None:
            return
        if session.state == SessionState.SUSPENDED:
            await self.resume(session_id)
            return
        try:
            await self._host.deliver(UUID(session_id))
        except Exception as exc:
            logger.warning(
                f"CodeMinions approval notice delivery failed: session={session_id} error={type(exc).__name__}"
            )

    async def resume(self, session_id: str) -> bool:
        """Resume through the sessions service; a refusal or a race is logged and left to the reconcile pass."""
        try:
            await self._resume(session_id)
        except Exception as exc:
            logger.warning(
                f"CodeMinions approval notice resume failed: session={session_id} error={type(exc).__name__}"
            )
            return False
        logger.info(f"CodeMinions approval notice resumed session={session_id}")
        return True
