# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""Chat-facing construction on top of the core CodeMinions wiring (``service/codeminions/wiring.py``).

The core wiring holds the channel and the session services; this module adds what only the chat side needs: the user
session API (``CodeMinionUserSessions``, whose events long polls wait on the neutral feed wake hub), the stop of the
sessions of deleted chats (the ``conversation_hooks.on_deleted`` handler and the reconciler's deleted chats step), the
post-commit history pair schedule and the reconciler's history pairs sweep. ``registration.register`` plugs the chat
stops and the sweep into the core wiring's factory slots and registers the delete hook. One ``ChatWiring`` belongs to
one core wiring; ``chat_wiring_for(runtime)`` returns the process's.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
from typing import TYPE_CHECKING, cast
from weakref import WeakKeyDictionary

from codemie.configs.logger import logger
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.service.codeminions import feature, wiring as core_wiring
from codemie.service.codeminions.sessions.errors import SessionNotFound
from codemie.service.codeminions.sessions.messages import SessionMessages
from codemie.service.codeminions.sessions.reconcile import HistoryPairSweep, SweepPosition
from codemie.service.codeminions.sessions.refusals import Busy, Failed, Stopped
from codemie.service.codeminions.sessions.service import STOP_REASON_USER
from codemie.service.codeminions_chat.conversation_lock import (
    ConversationLock,
    NoConversationLock,
    conversation_lock_for,
)
from codemie.service.codeminions_chat.history_pairs import HistoryPairWriter, PairScheduler
from codemie.service.codeminions_chat.history_repair import HistoryPairRepair
from codemie.service.codeminions_chat.turn_end import TurnEndStep
from codemie.service.codeminions_chat.user_sessions import CodeMinionUserSessions
from codemie.service.codeminions_chat.wake import install_pairs, uninstall_pairs

if TYPE_CHECKING:
    from codemie.service.codeminions.runtime import CodeMinionsRuntime
    from codemie.service.codeminions.wiring import CodeMinionsWiring

# Where this process's history pairs sweep stopped; each pass builds a new sweep, so the position lives here.
_PAIR_SWEEP_POSITION = SweepPosition()


class DeletedChatStops:
    """Stops the sessions of deleted chats as a ``user`` stop (which closes their pending approvals).

    The conversation delete hook (``stop_in``) tries each once; the reconciler's deleted chats step (``stop_one``)
    takes the ones that were busy then. A busy session is logged and left; a stopped, failed or gone one is skipped.
    """

    def __init__(self, repository: CodeMinionsSessionRepository, stop: Callable[..., Awaitable[object]]) -> None:
        self._repo = repository
        self._stop = stop

    async def stop_in(self, conversation_ids: Collection[str]) -> None:
        """One stop attempt for each live session of these deleted chats; no error escapes."""
        sessions = await asyncio.to_thread(self._repo.live_in_deleted_chats, list(conversation_ids))
        for session in sessions:
            try:
                await self.stop_one(session.id)
            except Exception as exc:  # noqa: BLE001 - never breaks the delete; the reconciler retries
                logger.warning(f"CodeMinions stop of deleted chat session {session.id} failed: {type(exc).__name__}")

    async def stop_one(self, session_id: str) -> None:
        try:
            await self._stop(session_id, stop_reason=STOP_REASON_USER)
        except Busy:
            logger.info(f"CodeMinions session {session_id} of a deleted chat is busy; the reconciler stops it")
        except (Stopped, Failed, SessionNotFound):
            return


def chat_stops_for(core: CodeMinionsWiring) -> DeletedChatStops:
    """The core wiring's ``chat_stops`` slot: the deleted chats stops over its session service."""
    return DeletedChatStops(core.sessions, core.session_service().stop)


def history_repairs_for(core: CodeMinionsWiring) -> HistoryPairSweep:
    """The core wiring's ``history_repairs`` slot: the pair writer and the turn-end step over its events and sessions,
    behind the repair the reconciler's history pairs step drives (a missing pair, or a turn end with no done
    marker). The lock is chosen by the engine dialect (the PostgreSQL advisory lock, or a no-op on any other
    database)."""
    lock = chat_for(core).conversation_lock()
    writer = HistoryPairWriter(core.events, core.sessions.get, lock, engine=core.engine)
    turn_end = TurnEndStep(core.events, core.sessions.get, lock, engine=core.engine)
    repair = HistoryPairRepair(writer, events=core.events, turn_end=turn_end)
    return HistoryPairSweep(repair, position=_PAIR_SWEEP_POSITION)


async def stop_sessions_of_deleted_chats(conversation_ids: list[str]) -> None:
    """The conversation delete hook: while the feature is on, try once to stop the deleted chats' sessions on the
    process's wiring. With no wiring built yet, the reconciler's deleted chats step stops them."""
    if not feature.codeminions_enabled():
        return
    current = core_wiring.current()
    if current is None:
        logger.info("CodeMinions wiring not built; the reconciler stops the sessions of the deleted chats")
        return
    stops = current.chat_stops()
    if stops is None:
        return
    await cast("DeletedChatStops", stops).stop_in(conversation_ids)


class ChatWiring:
    """The chat-facing services of one core wiring: the user session API and the post-commit history pair schedule.

    The wake hub, the commit hook and the cross-process listener are the neutral feed wake (``service/live_wake``),
    started by the app whatever the CodeMinions flag says; this wiring only adds the pair schedule to its commits.
    """

    def __init__(self, core: CodeMinionsWiring) -> None:
        self.core = core
        self._pair_schedule: PairScheduler | None = None

    def conversation_lock(self) -> ConversationLock | NoConversationLock:
        """The lock of the history writers and of the Clear's emptying (by the engine dialect)."""
        return conversation_lock_for(self.core.database_engine())

    def _pair_scheduler(self) -> PairScheduler:
        """The post-commit history pair writer and the turn-end step behind one per-session scheduler."""
        core = self.core
        lock = self.conversation_lock()
        writer = HistoryPairWriter(core.events, core.sessions.get, lock, engine=core.engine)
        return PairScheduler(writer, turn_end=TurnEndStep(core.events, core.sessions.get, lock, engine=core.engine))

    # must run on the event loop: calls get_running_loop / create_task
    async def start_pairs(self) -> None:  # NOSONAR(S7503)
        """Install the history pair schedule on the running loop for the commit hook."""
        if self._pair_schedule is None:
            self._pair_schedule = self._pair_scheduler()
        install_pairs(self._pair_schedule, asyncio.get_running_loop())

    # awaited counterpart of start_pairs
    async def stop_pairs(self) -> None:  # NOSONAR(S7503)
        """Uninstall the pair schedule (a schedule another wiring installed stays). Safe to call again."""
        schedule, self._pair_schedule = self._pair_schedule, None
        if schedule is not None:
            uninstall_pairs(schedule)

    def user_sessions(self) -> CodeMinionUserSessions:
        """The user API service: the S0 sessions service and messages."""
        core = self.core
        sessions = core.session_service()
        return CodeMinionUserSessions(
            sessions,
            core.sessions,
            core.events,
            core.approvals,
            messages=SessionMessages(core.sessions, core.events, sessions, core.host),
        )


_chats: WeakKeyDictionary[CodeMinionsWiring, ChatWiring] = WeakKeyDictionary()


def chat_for(core: CodeMinionsWiring) -> ChatWiring:
    """The chat wiring of ``core``, built on first use and kept as long as ``core`` lives."""
    chat = _chats.get(core)
    if chat is None:
        chat = _chats[core] = ChatWiring(core)
    return chat


def chat_wiring_for(runtime: CodeMinionsRuntime | None) -> ChatWiring:
    """The chat wiring of the process's core wiring for ``runtime``."""
    return chat_for(core_wiring.wiring_for(runtime))


def user_sessions(runtime: CodeMinionsRuntime | None = None) -> CodeMinionUserSessions:
    """The owner-only user session API service on the process's channel."""
    return chat_wiring_for(runtime).user_sessions()


async def stop_pairs() -> None:
    """Stop the current wiring's pair schedule (lifespan shutdown, before ``close_wiring``); nothing without one."""
    current = core_wiring.current()
    chat = _chats.get(current) if current is not None else None
    if chat is not None:
        await chat.stop_pairs()
