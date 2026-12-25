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

"""Routing of stored channel events to the session lifecycle hooks (spec "Routing", AC5).

The window is the stored rows in (``acked_seq``, ``stored_seq``] of the current generation, read by position in seq
order. Routing a window twice takes effect once: every hook is state-guarded, and a ``checkpoint.done`` whose
(generation, seq) is already recorded on a snapshot row is not offered again (a later snapshot awaiting its own reply
would otherwise take it). Kinds without a hook (``approval.*``, ``setup.failed``, ``checkpoint.failed``, ...) are
only stored. ``setup.done`` passes whether its payload's ``result`` is ``ok``; a ``message.refused`` with code
``busy`` whose message is the session's live checkpoint step message reaches ``checkpoint_busy``.

With ``summaries`` (``gateway_summary.GatewaySummaries``) the window also feeds the ``gateway.summary`` writer: a tool
call's end (``agent.update`` ``tool_call_update`` completed or failed), a background command's end (``process.ended``)
and ``agent.turn_end``; and the first window of a new generation (a changed ``stream``) first closes the background
commands still open in the older ones. The writer drops its own failures, so it never stops a window.

A hook that raises stops the window at that row; ``route_window`` returns the seq of the last row routed, so the caller
acks no further. After ``max_attempts`` failures of the same row it is logged and skipped. A lapsed ownership fence
raises ``OwnershipLapsed`` before the next row.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Protocol

from sqlalchemy import Engine, func
from sqlmodel import select

from codemie.clients.postgres import get_session
from codemie.configs import config
from codemie.configs.logger import logger
from codemie.repository import codeminions_outbox_repository as outbox_repo
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_lease_repository import LeaseLost
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.repository.codeminions_turn_boundaries import ENDED_TURN_KINDS
from codemie.rest_api.models.codeminions import (
    CodeMinionsOutboxMessage,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
)
from codemie.service.codeminions.channel import fence, pending_reset
from codemie.service.codeminions.channel.outbox import BUSY_CODE, CHECKPOINT_KIND, is_checkpoint_step_message
from codemie.service.codeminions.event_kinds import (
    AGENT_START,
    AGENT_TURN_END,
    AGENT_UPDATE,
    BACKGROUND_TASK_ENDED,
    BACKGROUND_TURN_STARTED,
    MESSAGE_REFUSED,
    PROCESS_ENDED,
    RESET_DONE,
    SESSION_STOPPED,
    SETUP_DONE,
)

CHECKPOINT_DONE = "checkpoint.done"

_R = CodeMinionsSessionSnapshot
_M = CodeMinionsOutboxMessage

BackgroundTurnClaimer = Callable[[str, str], None]
_background_turn_claimer: BackgroundTurnClaimer | None = None


def set_background_turn_claimer(fn: BackgroundTurnClaimer | None) -> None:
    """Fill the slot called when a ``background.turn.started`` event is routed (the bridge does, at registration)."""
    global _background_turn_claimer  # noqa: PLW0603  # one slot per process, filled by the bridge
    _background_turn_claimer = fn


class SummaryWriter(Protocol):
    """``gateway_summary.GatewaySummaries``, as routing calls it."""

    async def on_row(self, session_id: str, row: CodeMinionsSessionEvent) -> None: ...

    async def close_previous(self, session_id: str, generation: int) -> None: ...


_SUMMARY_KINDS = frozenset({AGENT_UPDATE, PROCESS_ENDED, BACKGROUND_TASK_ENDED, *ENDED_TURN_KINDS})


class LifecycleHooks(Protocol):
    """The 2a hooks routing calls (``SnapshotEngine``)."""

    async def setup_done(self, actor_name: str, ok: bool = True, result: str | None = None) -> None: ...

    async def checkpoint_done(self, actor_name: str, position: tuple[int, int] | None = None) -> None: ...

    async def session_stopped(self, actor_name: str, position: tuple[int, int] | None = None) -> None: ...

    async def checkpoint_busy(self, actor_name: str, message_id: str) -> None: ...


class NoOpenBinding(Exception):
    """The session has no open binding, so no actor to route a hook for."""


class EventRouter:
    """Routes a session's stored-but-not-acked window to the hooks; one instance per owner process."""

    def __init__(  # noqa: PLR0913  # collaborators injected explicitly
        self,
        hooks: LifecycleHooks,
        events: CodeMinionsEventRepository,
        sessions: CodeMinionsSessionRepository,
        *,
        engine: Engine | None = None,
        max_attempts: int | None = None,
        summaries: SummaryWriter | None = None,
        background_turn_claimer: BackgroundTurnClaimer | None = None,
    ) -> None:
        self._hooks = hooks
        self._events = events
        self._sessions = sessions
        # None means the application engine (``get_session`` default); tests pass their own.
        self._engine = engine
        self._max_attempts = max_attempts or config.CODEMINIONS_OWNER_ROUTE_MAX_ATTEMPTS
        self._attempts: dict[tuple[str, int, int], int] = {}
        self._summaries = summaries
        self._background_turn_claimer = background_turn_claimer
        self._generations: dict[str, int] = {}  # the newest generation whose predecessors were closed, per session
        self._routes: dict[str, Callable[[str, CodeMinionsSessionEvent], Awaitable[None]]] = {
            SETUP_DONE: self._setup_done,
            CHECKPOINT_DONE: self._checkpoint_done,
            SESSION_STOPPED: self._session_stopped,
            MESSAGE_REFUSED: self._message_refused,
            RESET_DONE: self._reset_done,
            AGENT_START: self._agent_start,
            AGENT_TURN_END: self._agent_turn_end,
            BACKGROUND_TURN_STARTED: self._background_turn_started,
        }

    async def route_window(self, session_id: str) -> int | None:
        """Route the rows in (``acked_seq``, ``stored_seq``] in seq order.

        Returns the seq up to which the window was routed (the caller acks it and calls ``mark_acked``), or None when
        no row was routed: an empty window, no position, or a failure on the first row.
        """
        position = await asyncio.to_thread(self._events.position, session_id)
        if position is None or position.stored_seq <= position.acked_seq:
            return None
        if self._summaries is not None and self._generations.get(session_id, 0) < position.generation:
            await self._summaries.close_previous(session_id, position.generation)
            self._generations[session_id] = position.generation
        rows = await asyncio.to_thread(
            self._events.events_between, session_id, position.generation, position.acked_seq, position.stored_seq
        )
        routed: int | None = None
        for row in rows:
            # Before the row, not inside _route_row: its catch-all would count a lapse as a routing failure.
            fence.check()
            if not await self._route_row(session_id, row):
                break
            routed = row.seq
        return routed

    async def _route_row(self, session_id: str, row: CodeMinionsSessionEvent) -> bool:
        """True when the row took effect (or needs no hook, or is skipped after its last attempt)."""
        if self._summaries is not None and row.kind in _SUMMARY_KINDS:
            await self._summaries.on_row(session_id, row)  # drops its own failures; a LeaseLost still propagates
        route = self._routes.get(row.kind)
        if route is None:
            return True
        key = (session_id, row.generation, row.seq)
        try:
            await route(session_id, row)
        except LeaseLost:  # a refused commit is a lost lease, not a routing failure: the next owner routes the row
            raise
        except Exception as exc:
            attempts = self._attempts.get(key, 0) + 1
            if attempts < self._max_attempts:
                self._attempts[key] = attempts
                logger.warning(
                    f"CodeMinions session {session_id} routing {row.kind} seq {row.seq} failed "
                    f"(attempt {attempts}): {type(exc).__name__}"
                )
                return False
            self._attempts.pop(key, None)
            logger.error(
                f"CodeMinions session {session_id} skipped {row.kind} seq {row.seq} after {attempts} failed "
                f"attempts: {type(exc).__name__}"
            )
            return True
        self._attempts.pop(key, None)
        return True

    async def _actor(self, session_id: str) -> str:
        binding = await asyncio.to_thread(self._sessions.open_binding, session_id)
        if binding is None:
            raise NoOpenBinding(session_id)
        return binding.actor_name

    async def _setup_done(self, session_id: str, row: CodeMinionsSessionEvent) -> None:
        # The contract's ``result`` is "ok" or "failed: <reason>": only "ok" is a successful setup.
        result = (row.payload or {}).get("result")
        if not isinstance(result, str):
            result = None
        await self._hooks.setup_done(await self._actor(session_id), ok=result == "ok", result=result)

    async def _reset_done(self, session_id: str, row: CodeMinionsSessionEvent) -> None:
        """``session.reset.done`` confirms the reset by the ``reset_id`` of an epoch row and the ``reset_epoch`` it
        echoes (``pending_reset.on_reset_done``)."""
        await asyncio.to_thread(pending_reset.on_reset_done, self._engine, session_id, row.payload)

    async def _agent_start(self, session_id: str, row: CodeMinionsSessionEvent) -> None:
        """``agent.start`` names the command it answers (``input_message_id``): ``ready`` for a new agent session
        settles the agent start of a Clear, ``failed`` ends its row (``pending_reset.on_agent_start``)."""
        await asyncio.to_thread(pending_reset.on_agent_start, self._engine, session_id, row.payload)

    async def _agent_turn_end(self, session_id: str, row: CodeMinionsSessionEvent) -> None:
        """The turn end naming the recorded agent start ends the wait for ``agent.start`` (it failed, or was lost)."""
        input_id = (row.payload or {}).get("input_message_id")
        stop_reason = (row.payload or {}).get("stopReason")
        await asyncio.to_thread(pending_reset.on_turn_end, self._engine, session_id, input_id, stop_reason)

    async def _background_turn_started(self, session_id: str, row: CodeMinionsSessionEvent) -> None:
        """Best-effort claim of the conversation's turn row when a background turn starts."""
        claimer = self._background_turn_claimer or _background_turn_claimer
        if claimer is None:
            return
        session = await asyncio.to_thread(self._sessions.get, session_id)
        if session is None or not session.conversation_id:
            return
        await asyncio.to_thread(claimer, session.conversation_id, session_id)

    async def _message_refused(self, session_id: str, row: CodeMinionsSessionEvent) -> None:
        """A refusal naming the session's pending ``session.reset`` is the reset's (``pending_reset.on_refused``). Else
        a ``busy`` refusal of the live checkpoint step message (``is_checkpoint_step_message``, the rule the
        reconciler's redrive shares) reaches ``checkpoint_busy``; any other refusal (``stopped`` included: final, not
        retried) is only stored."""
        payload = row.payload or {}
        code = pending_reset.refusal_code(payload)
        message_id = payload.get("message_id")
        if await asyncio.to_thread(
            partial(
                pending_reset.on_refused,
                self._engine,
                session_id,
                message_id,
                code,
                cause=pending_reset.refusal_cause(payload),
            )
        ):
            return
        if await asyncio.to_thread(pending_reset.on_agent_refused, self._engine, session_id, message_id, code):
            return
        if code != BUSY_CODE:
            return
        session = await asyncio.to_thread(self._sessions.get, session_id)
        if session is not None and is_checkpoint_step_message(session, message_id):
            await self._hooks.checkpoint_busy(await self._actor(session_id), message_id)

    async def _session_stopped(self, session_id: str, row: CodeMinionsSessionEvent) -> None:
        await asyncio.to_thread(self._release_agent_start, session_id)
        await self._hooks.session_stopped(await self._actor(session_id), position=(row.generation, row.seq))

    async def _checkpoint_done(self, session_id: str, row: CodeMinionsSessionEvent) -> None:
        position = (row.generation, row.seq)
        if await asyncio.to_thread(self._snapshot_at, session_id, position) is None:
            await self._hooks.checkpoint_done(await self._actor(session_id), position=position)
        covered = await asyncio.to_thread(self._cover, session_id, position)
        if covered:
            logger.info(f"CodeMinions session {session_id} covered {covered} outbox rows at seq {row.seq}")

    def _release_agent_start(self, session_id: str) -> None:
        with get_session(self._engine) as db:
            pending_reset.release_agent_start(db, session_id)
            db.commit()

    def _snapshot_at(self, session_id: str, position: tuple[int, int]) -> str | None:
        """Id of the session's snapshot row whose checkpoint is ``position``, or None."""
        generation, seq = position
        statement = select(_R.id).where(
            _R.session_id == session_id, _R.checkpoint_generation == generation, _R.checkpoint_seq == seq
        )
        with get_session(self._engine) as db:
            return db.exec(statement).first()

    def _cover(self, session_id: str, position: tuple[int, int]) -> int:
        """Cover the ``accepted`` rows up to the newest ``session.checkpoint`` attempt of the snapshot checkpointed
        at ``position`` (attempt 0 is its control row; a busy retry adds later ones, all answered by one reply)."""
        snapshot_id = self._snapshot_at(session_id, position)
        if snapshot_id is None:
            return 0
        statement = select(func.max(_M.ordinal)).where(
            _M.session_id == session_id, _M.snapshot_id == snapshot_id, _M.kind == CHECKPOINT_KIND
        )
        with get_session(self._engine) as db:
            ordinal = db.exec(statement).first()
            if ordinal is None:
                return 0
            covered = outbox_repo.cover_accepted(db, session_id, ordinal, *position)
            db.commit()
        return covered
