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

"""The owner pod's reaction to its turns being stopped or taken over: a turn-stop hint and the reconnect sweep.

Any pod may flag a turn to stop (``turns.request_stop``); only the pod that runs the generation can abort it. Both
paths touch only this pod's claimed turns of one source (``turns.owned_here(source)``, the source given to ``register``
and ``start``) and abort by request id, so a generation that claimed no turn (the legacy route, the public resume) or
another source's turn is never touched.

* ``watch`` is one loop on the hub: each round it arms ``turn-stop:<id>`` for every owned conversation, re-reads by
  primary key the rows that woke and the turns it sees for the first time (a stop that landed before the turn was
  armed), then waits. A wake is only a hint: the owner aborts only when the row is flagged or holds another turn. The
  wait's timeout only re-arms the changed set of owned turns; with nothing woken and no new turn it reads nothing.
  ``wake_all`` after a listener reconnect re-reads every owned row and aborts none that is unchanged. Each round also
  retries the clear of every ``ended`` turn (its end clear failed), each UPDATE under a lock timeout
  (``RETRY_LOCK_TIMEOUT_MS``) so a stuck row cannot hold the round up; the entry goes once a clear commits, whether
  the row still held the turn or not.
* ``sweep`` (run on every listener connect) re-reads every owned row and, beyond the hint's rule, clears the row of a
  request that runs no generation here.
* ``fence_owned`` (run once on every listener connection loss, never on stop) marks every owned turn of the source
  fenced (``turns.fence``) and, on the event loop, aborts the generation (or stream handle) of each by its request id,
  with no database statement: each aborted turn's own end clears its row. A turn still held (starting) has nothing to
  abort yet; its sender aborts it once its generation registered. ``watch`` runs no settle on a detach: the hub's
  ``down`` wakes no waiter.

A flagged row whose request runs no generation here is cleared; a row that holds another turn is never written: its
request is only forgotten here (``turns.clear`` matches the turn id, so it updates nothing).

A request whose turn is ``held`` in the turn registry (``turns.owned``) is left to its sender: neither aborted, cleared
nor forgotten. A ``hold`` claim stays held until its generation registers (then the sender re-reads the row and aborts a
stop that landed meanwhile), or, for a stream that registers no generation (A2A, hedged), until the stream ends and
the sender ends the turn itself.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from codemie.configs.logger import logger
from codemie.service.conversation import turns
from codemie.service.feed_wake import turn_stop_key
from codemie.service.live_wake import hub as live_hub, runtime as live_runtime
from codemie.service.live_wake.hub import WakeHub

if TYPE_CHECKING:
    from codemie.service.generation_manager import GenerationManager

# Seconds a round waits before re-arming the current set of owned turns (no database read on its own).
REARM_SECONDS = 1.0
# The lock timeout of a round's retried end clear: a locked row fails the retry, the next round tries again.
RETRY_LOCK_TIMEOUT_MS = 2000
_TASKS: set[asyncio.Task[None]] = set()
_SWEEPS: dict[str, Callable[[], Awaitable[None]]] = {}
_FENCES: dict[str, Callable[[], Awaitable[None]]] = {}


def _generations() -> GenerationManager:
    from codemie.service.generation_manager import GenerationManager  # noqa: PLC0415 - heavy, lazy

    return GenerationManager()


def _abort_held(generations: GenerationManager, conversation_id: str, request_id: str, row: Any) -> None:
    """A held turn is left to its sender, except one whose generation opted in (``abort_when_held``: an A2A stream
    waits on its first frame inside the start): its stop aborts it now. The turn stays held; the sender releases it."""
    if row.turn_id != request_id or not row.stop_requested:
        return
    generation = generations.by_request(conversation_id, request_id)
    if generation is not None and getattr(generation, "abort_when_held", False):
        generations.abort(conversation_id, request_id=request_id)
        logger.info(f"Held turn stopped by its owner: conversation={conversation_id} turn={request_id}")


def _settle(conversation_id: str, request_ids: list[str], clear_idle: bool) -> None:
    """Re-read the conversation's row and settle this pod's requests in it (blocking)."""
    row = turns.read(conversation_id)
    generations = _generations()
    for request_id in request_ids:
        turn = turns.owned(request_id)
        if turn is None:
            continue
        if turn.state is turns.TurnState.HELD:  # released only once its generation registered
            _abort_held(generations, conversation_id, request_id, row)
            continue
        running = generations.has_request(conversation_id, request_id)
        if row.turn_id == request_id and not row.stop_requested:
            if clear_idle and not running:
                turns.clear(conversation_id, request_id)
            continue
        if running:
            generations.abort(conversation_id, request_id=request_id)
            logger.info(f"Turn stopped by its owner: conversation={conversation_id} turn={request_id}")
        else:
            turns.clear(conversation_id, request_id)


async def _settle_all(owned: dict[str, str], conversations: set[str], clear_idle: bool) -> None:
    by_conversation: dict[str, list[str]] = defaultdict(list)
    for request_id, conversation_id in owned.items():
        if conversation_id in conversations:
            by_conversation[conversation_id].append(request_id)
    for conversation_id, request_ids in by_conversation.items():
        try:
            await asyncio.to_thread(_settle, conversation_id, request_ids, clear_idle)
        except Exception as exc:  # noqa: BLE001 - the next wake or reconnect settles it again
            logger.warning(f"Turn owner check failed: conversation={conversation_id} {type(exc).__name__}")


async def _retry_ended(owned: dict[str, str]) -> None:
    """Clear again every ``ended`` turn of ``owned`` (its end clear failed), under the retry's lock timeout."""
    for request_id, conversation_id in owned.items():
        turn = turns.owned(request_id)
        if turn is None or turn.state is not turns.TurnState.ENDED:
            continue
        try:
            await asyncio.to_thread(
                partial(turns.clear, conversation_id, request_id, lock_timeout_ms=RETRY_LOCK_TIMEOUT_MS)
            )
        except Exception as exc:  # noqa: BLE001 - the entry stays ended; the next round retries it
            logger.warning(f"Turn end clear retry failed: turn={request_id} {type(exc).__name__}")


async def sweep(source: str) -> None:
    """After a listener connect: settle every owned turn of ``source``, clearing the rows whose request runs nothing
    here."""
    owned = turns.owned_here(source)
    await _settle_all(owned, set(owned.values()), clear_idle=True)


async def fence_owned(source: str) -> None:
    """After a listener connection loss: fence every owned turn of ``source`` and abort its generation at once (no
    database statement; each turn's end clears its row)."""
    fenced = turns.fence(source)
    generations = _generations()
    for request_id, conversation_id in fenced.items():
        if generations.abort(conversation_id, request_id=request_id):
            logger.info(f"Turn fenced on a listener connection loss: conversation={conversation_id} turn={request_id}")


async def watch(hub: WakeHub, shutdown: asyncio.Event, source: str, rearm: float = REARM_SECONDS) -> None:
    """Until ``shutdown``: abort this pod's generations of ``source`` whose turn was flagged or taken over, on the
    turn-stop hint, and retry the failed end clears of its ``ended`` turns each round."""
    seen: set[str] = set()
    woken: set[str] = set()
    while not shutdown.is_set():
        owned = turns.owned_here(source)
        await _retry_ended(owned)
        armed = {conversation_id: hub.arm(turn_stop_key(conversation_id)) for conversation_id in set(owned.values())}
        due = woken | {conversation_id for request_id, conversation_id in owned.items() if request_id not in seen}
        seen = set(owned)
        if due:
            await _settle_all(owned, due, clear_idle=False)
        await hub.wait_any(list(armed.values()), rearm, shutdown)
        woken = {conversation_id for conversation_id, one in armed.items() if one.event.is_set()}


def start(source: str) -> asyncio.Task[None] | None:
    """Run ``watch`` for ``source`` on the installed hub until the feed wake stops; none without a hub."""
    hub = live_hub.current()
    if hub is None:
        return None
    task = asyncio.get_running_loop().create_task(watch(hub, live_runtime.shutdown(), source))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task


def register(source: str) -> None:
    """Run ``sweep`` of ``source`` after every connect of the listener and ``fence_owned`` of it on every connection
    loss; registering the source again is a no-op."""
    live_runtime.on_reconnect(_SWEEPS.setdefault(source, partial(sweep, source)))
    live_runtime.on_down(_FENCES.setdefault(source, partial(fence_owned, source)))
