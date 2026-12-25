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

"""The channel steps of the reconcile pass: approval notices, stray wake and stop intents (spec "Approval decisions",
AC7, AC10; EPMCDME-17754 F3).

- ``approval_notices``: a decided approval of a live session with no ``session.approval`` row gets its row
  (``ApprovalNotices.write``), and its session is resumed when ``suspended``. A ``pending`` row on a ``suspended``
  session that was queued after the suspend began (outbox order: after the newest suspend checkpoint row; any pending
  row when there is none) is kept and the session resumed. A notice queued before the suspension waits for the next
  resume. The wake asks the notice gate too and is deferred on a refusal. Skipped when no ``ApprovalNotices`` is wired.
  Before it writes a notice for a session in a conversation it asks the notice gate (``set_notice_gate``, the bridge's
  turn claim, EPMCDME-17754 AR-2): False defers the notice to a later pass; a session with no conversation, or an unset
  gate, writes with no claim. An error on one approval is logged (approval id, error type) and the next goes on.
- ``stray_wake``: a ``suspended`` session whose actor reads running on a fresh read, with the session unchanged since,
  is suspended again (durable). The session row is not touched.
- ``stop_intents``: each session with a recorded stop intent and no live step (``stop_intent_ids``) is settled, and
  settle runs its stop with the stored reason (``SnapshotEngine.settle``). The recovery path of a Stop whose step
  ended where nothing settled it (a process change, an inline resume cut short).

Logs carry ids, states and error type names only.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.rest_api.models.codeminions import SessionState
from codemie.service.codeminions.sessions.settle import ActorUnsettled

if TYPE_CHECKING:
    from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
    from codemie.service.codeminions.approval_notice import ApprovalNotices
    from codemie.service.codeminions.runtime import CodeMinionsRuntime
    from codemie.service.codeminions.sessions.snapshots import SnapshotEngine

# Sessions whose decided approvals still get a notice; a stopping, stopped or failed session gets none.
LIVE_STATES = (
    SessionState.STARTING,
    SessionState.WORK,
    SessionState.SUSPENDING,
    SessionState.SUSPENDED,
    SessionState.RESUMING,
)

# Maximum concurrent stop-intent settlements per pass and per-session initiation timeout ceiling.
STOP_INTENTS_CONCURRENCY = 8
STOP_INTENT_TIMEOUT_CEILING_S = 30.0

# Asked with the conversation id, blocking, before the reconcile pass writes a notice for a session in that
# conversation: True writes it, False defers it to a later pass (another source's live turn holds the conversation).
# The bridge fills it at registration with its turn claim; unset, notices are written with no claim.
NoticeGate = Callable[[str], bool]
_notice_gate: NoticeGate | None = None


def set_notice_gate(fn: NoticeGate) -> None:
    """Fill the slot asked before the reconcile pass writes a notice (the bridge does, at registration)."""
    global _notice_gate  # noqa: PLW0603  # one slot per process, filled by the bridge
    _notice_gate = fn


class ChannelSteps:
    """The approval-notice and stray-wake steps; ``notices``/``approvals`` None skips the approval step."""

    def __init__(
        self,
        repository: CodeMinionsSessionRepository,
        runtime: CodeMinionsRuntime,
        snapshots: SnapshotEngine,
        *,
        notices: ApprovalNotices | None = None,
        approvals: CodeMinionsApprovalRepository | None = None,
    ) -> None:
        self._repo = repository
        self._runtime = runtime
        self._snapshots = snapshots
        self._notices = notices
        self._approvals = approvals

    # --- approval notices -------------------------------------------------------------------------------------------

    async def approval_notices(self) -> None:
        """Write missing notice rows, then resume each ``suspended`` session that has a notice to receive, once."""
        if self._notices is None or self._approvals is None:
            return
        from codemie.service.codeminions.approvals import ApprovalView  # noqa: PLC0415 - approvals imports sessions

        notices, approvals = self._notices, self._approvals
        wake: set[str] = set()
        for approval in await asyncio.to_thread(approvals.decided_without_notice, LIVE_STATES):
            try:
                if not await asyncio.to_thread(self._notice_passes, str(approval.session_id)):
                    continue
                if await asyncio.to_thread(notices.write, ApprovalView.build(approval, stored=True)):
                    wake.add(str(approval.session_id))
            except Exception as exc:  # noqa: BLE001 - one approval's failure must not end the step
                logger.warning(f"CodeMinions reconcile notice of approval {approval.id} failed: {type(exc).__name__}")
        kept = await asyncio.to_thread(approvals.pending_notice_since_suspended)
        wake.update(str(a.session_id) for a in kept)
        for session_id in sorted(wake):
            await self._wake_suspended(session_id)

    def _notice_passes(self, session_id: str, deferred: str = "a notice") -> bool:
        """Whether the notice of the session's approval is written (or its session woken) now: yes with no gate or no
        conversation, else the gate's answer (False defers it to a later pass). ``deferred`` names what is deferred,
        in the log line only."""
        gate = _notice_gate
        if gate is None:
            return True
        session = self._repo.get(session_id)
        if session is None or session.conversation_id is None:
            return True
        if gate(session.conversation_id):
            return True
        logger.info(f"CodeMinions reconcile deferred {deferred} of session {session_id}: another turn holds its chat")
        return False

    async def _wake_suspended(self, session_id: str) -> None:
        """Resume a ``suspended`` session for its approval notice, when the notice gate lets it start now; a refusal
        defers the wake to a later pass. Both wake paths (a notice just written, one kept since the suspend) come
        here. Departure, not fixed: an asleep session reads idle in liveness, and a claim landing between the gate's
        yes and the move to ``resuming`` is not refused."""
        session = await asyncio.to_thread(self._repo.get, session_id)
        if session is None or session.state != SessionState.SUSPENDED or self._notices is None:
            return
        if not await asyncio.to_thread(self._notice_passes, session_id, "the wake"):
            return
        logger.info(f"CodeMinions reconcile resumes session {session_id} for an approval notice")
        await self._notices.resume(session_id)

    # --- stop intents -----------------------------------------------------------------------------------------------

    async def _settle_one_stop_intent(
        self,
        session_id: str,
        sem: asyncio.Semaphore,
        deadline: float,
        clock: Callable[[], float],
        per_session_timeout: float,
    ) -> bool:
        """Settle one session under ``sem`` if ``deadline`` has not passed; returns True when started, False when
        skipped because the pass budget expired."""
        async with sem:
            if clock() >= deadline:
                return False
            try:
                await asyncio.wait_for(self._snapshots.settle(session_id), timeout=per_session_timeout)
            except Exception as exc:  # noqa: BLE001 - one session's failure must not end the step
                logger.warning(f"CodeMinions reconcile stop intent failed for {session_id}: {type(exc).__name__}")
            return True

    async def stop_intents(
        self,
        budget_s: float = math.inf,
        clock: Callable[[], float] = time.monotonic,
        *,
        concurrency: int = STOP_INTENTS_CONCURRENCY,
    ) -> None:
        """Settle sessions holding a stop intent with no live step using bounded concurrency, each bounded by
        ``min(CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S, STOP_INTENT_TIMEOUT_CEILING_S)``. No new stop starts once
        ``budget_s`` is spent (stops already started are not cut), and the rest wait for the next call."""
        deadline = clock() + budget_s
        ids = await asyncio.to_thread(self._repo.stop_intent_ids)
        if not ids:
            return
        per_session_timeout = min(float(config.CODEMINIONS_SNAPSHOT_STEP_DEADLINE_S), STOP_INTENT_TIMEOUT_CEILING_S)
        sem = asyncio.Semaphore(max(1, concurrency))
        results = await asyncio.gather(
            *(self._settle_one_stop_intent(sid, sem, deadline, clock, per_session_timeout) for sid in ids)
        )
        settled = sum(1 for started in results if started)
        unsettled = len(ids) - settled
        if unsettled > 0:
            logger.warning(
                f"CodeMinions reconcile stop intents budget expired: unsettled={unsettled} "
                f"settled={settled} total={len(ids)} budget_s={budget_s}",
                extra={
                    "alert": "codeminions_stop_intents_backlog",
                    "unsettled": unsettled,
                    "settled": settled,
                    "total": len(ids),
                    "budget_s": budget_s,
                },
            )

    # --- stray wake -------------------------------------------------------------------------------------------------

    async def resuspend_if_running(self, session_id: str) -> None:
        """Suspend again (durable) a ``suspended`` session's actor that reads running; the session row is kept."""
        before = await asyncio.to_thread(self._repo.get, session_id)
        if before is None or before.state != SessionState.SUSPENDED:
            return
        binding = await asyncio.to_thread(self._repo.open_binding, session_id)
        if binding is None:
            return
        try:
            suspended = await self._snapshots.reads_suspended(session_id, binding.actor_name)
        except ActorUnsettled:
            return
        if suspended is not False:
            return
        after = await asyncio.to_thread(self._repo.get, session_id)
        if after is None or (after.state, after.version) != (before.state, before.version):
            logger.info(f"CodeMinions reconcile left session {session_id}: changed since the stray-wake read")
            return
        await self._runtime.port.suspend(binding.actor_name, durable=True)
        logger.info(f"CodeMinions reconcile suspended again the running actor of suspended session {session_id}")
