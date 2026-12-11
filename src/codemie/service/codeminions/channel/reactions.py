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

"""The owner's reactions to ``409 fenced`` on a send (spec "409 fenced", AC7).

- ``suspended``: a stray wake (A8). The sandbox is suspended again (durable) and the session row is not touched.
- ``work`` with no marker: a resume to finish. ``hello`` becomes due; the owner sends it, then delivers.
- ``resuming`` or under a marker: the row stays ``pending`` until the owner's ``hello`` (the poll-loop rule decides
  whether one may run).

Logs carry ids, states and error type names only.
"""

from __future__ import annotations

import asyncio
from enum import StrEnum
from typing import Any, Protocol

from codemie.configs.logger import logger
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import SessionState


class FencedAction(StrEnum):
    RESUSPEND = "resuspend"  # suspend the sandbox again, no state change
    HELLO = "hello"  # set hello_due: hello, then deliver
    KEEP_PENDING = "keep_pending"  # leave the row pending


class SuspendPort(Protocol):
    """The part of the sandbox port the re-suspend needs."""

    async def suspend(self, name: str, durable: bool = False) -> Any: ...


def fenced_action(session: Any) -> FencedAction:
    """What the owner does about ``409 fenced`` for ``session``. Pure: reads only its argument."""
    if session.state == SessionState.SUSPENDED:
        return FencedAction.RESUSPEND
    if session.state == SessionState.WORK and session.step_kind is None:
        return FencedAction.HELLO
    return FencedAction.KEEP_PENDING


async def react_to_fenced(
    session: Any,
    binding: Any,
    sessions: CodeMinionsSessionRepository,
    port: SuspendPort | None,
) -> FencedAction:
    """Perform the reaction ``fenced_action`` names for ``session`` and its open ``binding``; return it."""
    action = fenced_action(session)
    logger.info(f"CodeMinions fenced: session={session.id} state={session.state} action={action}")
    if action == FencedAction.RESUSPEND:
        await _resuspend(session, binding, port)
    elif action == FencedAction.HELLO:
        await asyncio.to_thread(sessions.mark_hello_due, binding.id)
    return action


async def _resuspend(session: Any, binding: Any, port: SuspendPort | None) -> None:
    if port is None:
        logger.warning(f"CodeMinions re-suspend skipped, no port: session={session.id}")
        return
    try:
        await port.suspend(binding.actor_name, durable=True)
    except Exception as error:  # the next fence or the reconcile pass tries again
        logger.warning(f"CodeMinions re-suspend failed: session={session.id} error={type(error).__name__}")
