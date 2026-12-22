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

"""The answer to a question a session fell asleep on: wake the session, wait for its host to ask the question again,
then answer it; a message when the host does not (EPMCDME-17754)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.service.codeminions.channel.content import MessageContent
from codemie.service.codeminions.sessions.messages import SessionMessages
from codemie.service.codeminions.sessions.refusals import QuestionClosed

# What goes as a message when the answer cannot: the content, or a coroutine function that builds it once the fallback
# is known to happen (a new message resolves and checks its model then; an answer never does).
Fallback = MessageContent | Callable[[], Awaitable[MessageContent]]


@dataclass(frozen=True)
class SleepReply:
    """An answer to a slept question together with the fallback used if the host does not ask it again."""

    question_id: str
    answer: str
    fallback: Fallback


WAKE_POLL_S = 0.5
_WAKING: set[str] = set()  # sessions an answer to a slept question is waking (this process)


async def answer_after_sleep(  # noqa: PLR0913
    *,
    session_id: str,
    reply: SleepReply,
    messages: SessionMessages,
    resume: Callable[[], Awaitable[object]] | None,
    reported: Callable[[], bool | None],
    epoch: int | None = None,
) -> None:
    """Resume the session (``resume`` is None when it is waking already), wait, at most
    ``CODEMINIONS_CHAT_WAKE_ANSWER_DEADLINE_S``, until ``reported`` says whether the woken host asks
    ``reply.question_id`` (True or False; None while it has not reported), then send ``session.answer`` when it does.
    A question the host does not ask, a silent host or an answer refused as ``QuestionClosed`` send ``reply.fallback``
    as a message instead (built now when deferred, and it may refuse; a message to a host blocked on a question only
    queues). ``epoch`` is the Clear epoch the answer was admitted at: both writes carry it. A second answer while this
    one wakes the session raises ``QuestionClosed`` and sends nothing."""
    if session_id in _WAKING:
        raise QuestionClosed(f"Question {reply.question_id} of session {session_id} is being answered")
    _WAKING.add(session_id)
    try:
        if resume is not None:
            await resume()
        if await _survived(session_id, reported):
            try:
                await messages.send_answer(session_id, reply.question_id, reply.answer, record=True, epoch=epoch)
                return
            except QuestionClosed:
                logger.info(f"CodeMinion question {reply.question_id} closed before its answer: sent as a message")
        content = reply.fallback if isinstance(reply.fallback, MessageContent) else await reply.fallback()
        await messages.send_message(session_id, content, record=True, epoch=epoch)
    finally:
        _WAKING.discard(session_id)


async def _survived(session_id: str, reported: Callable[[], bool | None]) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + config.CODEMINIONS_CHAT_WAKE_ANSWER_DEADLINE_S
    while True:
        asked = await asyncio.to_thread(reported)
        if asked is not None:
            return asked
        if loop.time() >= deadline:
            logger.warning(f"CodeMinion session {session_id} did not report its question after the wake")
            return False
        await asyncio.sleep(WAKE_POLL_S)
