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

"""Messages, answers and the stored event list of a session (spec "Admin endpoints"; S1-3 user API).

A message or answer is one outbox row (``HostChannel.send``). With ``record`` (the user API) it is the outbox row and
its ``user.message``/``user.answer`` event, written in one transaction under the event counter lock and delivered
after the commit; the admission is typed (``refusals.refusal``, busy judged before any wake) and an answer goes only
to the open question (``QuestionClosed``). Without ``record`` (admin and S0 callers) it is as follows.

The channel's pre-write checks (``HostChannel.check``) run first: a refusal surfaces as ``MessageTooBig`` (413) or
``MessageInvalid`` (422), leaves no row and resumes nothing. Then a ``suspended`` session is resumed; a ``stopped`` or
``failed`` one, or one with no claimed binding, answers 409. A binding at a contract version this build does not serve
leaves no row either: a newer one answers 503 (a newer build serves it; retry), a retired one 409 (no build will).
Logs carry ids and kinds only, never the text.

The events list pages over (generation, seq) with an opaque url-safe base64 cursor of that pair.
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import BaseModel

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.rest_api.models.codeminions import SessionState
from codemie.service.codeminions.channel.content import MessageContent
from codemie.service.codeminions.channel.outbox import INTERRUPT_KIND
from codemie.service.codeminions.quota.enforcement import turn_refusal
from codemie.service.codeminions.sessions.errors import MessageInvalid, MessageTooBig, message_refusals
from codemie.service.codeminions.sessions.events import (
    EventRow,
    input_epoch_of,
    open_question_in,
    record_user_input_in,
    refuse_stale_question_in,
)
from codemie.service.codeminions.channel.reset_marks import ResetStore
from codemie.service.codeminions.sessions.refusals import Failed, QuestionClosed, Stopped, refusal
from codemie.service.codeminions.sessions.service import (
    CodeMinionsSessionError,
    CodeMinionsSessionService,
    SessionConflict,
    SessionNotFound,
    SessionView,
)
from codemie.service.codeminions.sessions.user_kinds import USER_ANSWER, USER_MESSAGE, admin_payload

if TYPE_CHECKING:
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
    from codemie.service.codeminions.channel.delivery import DeliveryResult
    from codemie.rest_api.models.codeminions import CodeMinionsBinding, CodeMinionsSession
    from codemie.service.codeminions.sessions.host_channel import HostChannel

_REFUSING_STATES = (SessionState.STOPPED, SessionState.FAILED)
_DEFAULT_LIMIT = 50


__all__ = ["EventPage", "EventRow", "InvalidCursor", "MessageInvalid", "MessageTooBig", "SessionMessages"]


class InvalidCursor(CodeMinionsSessionError):
    """The events cursor is not one this service issued (422)."""


class EventPage(BaseModel):
    events: list[EventRow]
    next: str | None = None


def encode_cursor(ordinal: int) -> str:
    """The opaque cursor after the event with ``ordinal``: url-safe base64 of the JSON ``[ordinal]``, unsigned."""
    raw = json.dumps([ordinal], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> int:
    try:
        value = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except ValueError:  # covers binascii.Error
        raise InvalidCursor("Invalid events cursor") from None
    if (
        not isinstance(value, list)
        or len(value) != 1
        or not isinstance(value[0], int)
        or isinstance(value[0], bool)
        or value[0] < 0
    ):
        raise InvalidCursor("Invalid events cursor")
    return value[0]


class SessionMessages:
    """Sends admin messages and answers to a session's host and pages its stored events."""

    def __init__(
        self,
        repository: CodeMinionsSessionRepository,
        events: CodeMinionsEventRepository,
        sessions: CodeMinionsSessionService,
        host: HostChannel,
    ) -> None:
        self._repo = repository
        self._events = events
        self._sessions = sessions
        self._host = host

    async def send_message(
        self, session_id: str, content: MessageContent, *, record: bool = False, epoch: int | None = None
    ) -> SessionView:
        """Send ``session.message`` with ``content``; with ``record`` also store ``user.message {text, content}`` with
        it (the user API), refused as ``StaleAfterReset`` when a Clear began after ``epoch`` (None: read now)."""
        payload = content.payload()
        if record:
            return await self._record(
                session_id, (USER_MESSAGE, content.stored()), ("session.message", payload), epoch=epoch
            )
        return await self._deliver(session_id, "session.message", payload)

    async def send_file_op(self, session_id: str, kind: str, payload: dict[str, Any]) -> DeliveryResult:
        """One sandbox file message (a put chunk or a delete), unrecorded: the pre-write checks, the admission (a
        suspended session is resumed), then the outbox row's delivery; the delivery result says what the host did."""
        with message_refusals():
            self._host.check(kind, payload)
        await self._admit(session_id)
        with message_refusals():
            return await self._host.send(UUID(session_id), kind, payload)

    async def send_interrupt(
        self,
        session_id: str,
        *,
        stop_background: bool = False,
        stop_reason: str | None = None,
    ) -> None:
        """A ``session.interrupt`` to the host of a live session, unrecorded.

        By default (``stop_background=False``) this cancels only the active foreground turn while keeping background
        tasks and monitors alive. Pass ``stop_background=True`` (with an explicit ``stop_reason``) only for explicit
        teardown paths. A send that is not delivered is lost (best effort): the turn stays open."""
        payload: dict[str, Any] = {}
        if stop_background:
            payload["stop_background"] = True
            if stop_reason is not None:
                payload["stop_reason"] = stop_reason
        await self._host.send_unrecorded(UUID(session_id), INTERRUPT_KIND, payload)

    async def send_answer(
        self, session_id: str, question_id: str, answer: str, *, record: bool = False, epoch: int | None = None
    ) -> SessionView:
        """Send ``session.answer``; with ``record`` only to the open question (else ``QuestionClosed``) and with
        ``user.answer {question_id, answer}`` stored with it (the user API); ``epoch`` as for ``send_message``."""
        payload = {"question_id": question_id, "answer": answer}
        if record:
            return await self._record(
                session_id, (USER_ANSWER, payload), ("session.answer", payload), question_id=question_id, epoch=epoch
            )
        return await self._deliver(session_id, "session.answer", payload)

    def events(self, session_id: str, cursor: str | None, limit: int | None) -> EventPage:
        if self._repo.get(session_id) is None:
            raise SessionNotFound(f"Session {session_id} not found")
        after = decode_cursor(cursor) if cursor else 0
        size = max(1, min(limit or _DEFAULT_LIMIT, config.CODEMINIONS_EVENTS_PAGE_MAX))
        rows = self._events.page_after(session_id, after, size + 1)
        page = rows[:size]
        events = [
            EventRow(
                origin=r.origin,
                generation=r.generation,
                seq=r.seq,
                time=r.time,
                kind=r.kind,
                source=r.source,
                payload=admin_payload(r.kind, r.payload),
            )
            for r in page
        ]
        next_cursor = encode_cursor(page[-1].ordinal) if len(rows) > size else None
        return EventPage(events=events, next=next_cursor)

    async def _deliver(self, session_id: str, kind: str, payload: dict[str, Any]) -> SessionView:
        # The pre-write checks run before the admission, so a refused message never resumes a suspended session.
        with message_refusals():
            self._host.check(kind, payload)
        await self._admit(session_id)
        with message_refusals():
            await self._host.send(UUID(session_id), kind, payload)
        logger.info(f"CodeMinions session {session_id} {kind} sent")
        return await asyncio.to_thread(self._sessions.get, session_id)

    async def _record(
        self,
        session_id: str,
        event: tuple[str, dict[str, Any]],
        message: tuple[str, dict[str, Any]],
        *,
        question_id: str | None = None,
        epoch: int | None = None,
    ) -> SessionView:
        """A user message or answer: the epoch (captured first when the caller has none), the pre-write checks, the
        typed admission (busy judged before any wake), then the ``user.*`` event and the outbox row in one
        transaction (``record_user_input_in``, which refuses an input a Clear overtook), delivered after the
        commit."""
        if epoch is None:
            epoch = await asyncio.to_thread(input_epoch_of, ResetStore(self._repo.engine), session_id)
        with message_refusals():
            self._host.check(*message)
        await self._admit_typed(session_id, question_id)
        with message_refusals():
            await asyncio.to_thread(self._write, session_id, event, message, question_id, epoch)
        await self._host.deliver(UUID(session_id))
        logger.info(f"CodeMinions session {session_id} {message[0]} recorded")
        return await asyncio.to_thread(self._sessions.get, session_id)

    def _write(
        self,
        session_id: str,
        event: tuple[str, dict[str, Any]],
        message: tuple[str, dict[str, Any]],
        question_id: str | None,
        epoch: int | None,
    ) -> None:
        with self._events.unit_of_work() as db:
            record_user_input_in(db, self._host, session_id, event, message, question_id=question_id, epoch=epoch)
            db.commit()

    async def _admit_typed(self, session_id: str, question_id: str | None) -> None:
        """The user API's admission: the typed refusal of a message on the session as read (``refusals.refusal``),
        before any wake, so a session that is suspending, resuming or busy with a step answers ``Busy`` and only a
        ``suspended`` one is woken (AC6); an answer to a question a Clear closed is ``StaleAfterReset`` and one to a
        question that is not the open one is ``QuestionClosed``, before the wake too (re-checked under the lock when
        it is written). After the wake the message is accepted
        unless the wake ended the session or left no binding: it waits in the outbox until the binding is claimed
        (``outbox.deliverable``)."""
        session, binding = await asyncio.to_thread(self._session_and_binding, session_id)
        if session is None:
            raise SessionNotFound(f"Session {session_id} not found")
        if (refused := refusal(session, binding, "message")) is not None:
            raise refused
        if question_id is not None:
            await asyncio.to_thread(self._refuse_stale, session_id, question_id)
        # A new turn (a message, not the answer to the open question) is refused once the scope used its compute.
        if question_id is None and (over := await asyncio.to_thread(turn_refusal, session, engine=self._repo.engine)):
            raise over
        if question_id is not None and question_id not in await asyncio.to_thread(self._open_questions, session_id):
            raise QuestionClosed(f"Question {question_id} of session {session_id} is not open")
        if session.state != SessionState.SUSPENDED:
            return
        await self._sessions.resume(session_id)
        session, binding = await asyncio.to_thread(self._session_and_binding, session_id)
        if session is None:
            raise SessionNotFound(f"Session {session_id} not found")
        if session.state == SessionState.FAILED:
            raise Failed(f"Session {session_id} failed")
        if session.state == SessionState.STOPPED:
            raise Stopped(f"Session {session_id} is stopped")
        if binding is None:
            raise SessionConflict(f"Session {session_id} cannot take messages now")

    async def _admit(self, session_id: str) -> None:
        """Resume a suspended session, then require a live session with an open binding, claimed unless the session
        is in ``work``: after a continue by restore the session is in ``work`` before the new sandbox answers
        ``hello``, and a message then waits in the outbox (``deliverable`` holds it until the binding is claimed)
        instead of being refused."""
        session, binding = await asyncio.to_thread(self._session_and_binding, session_id)
        if session is None:
            raise SessionNotFound(f"Session {session_id} not found")
        if session.state == SessionState.SUSPENDED:
            await self._sessions.resume(session_id)
            session, binding = await asyncio.to_thread(self._session_and_binding, session_id)
        if session is None or session.state in _REFUSING_STATES or binding is None:
            raise SessionConflict(f"Session {session_id} cannot take messages now")
        if binding.claimed_at is None and session.state != SessionState.WORK:
            raise SessionConflict(f"Session {session_id} cannot take messages now")

    def _session_and_binding(self, session_id: str) -> tuple[CodeMinionsSession | None, CodeMinionsBinding | None]:
        """The session row and its open binding, read together (one worker-thread hop)."""
        return self._repo.get(session_id), self._repo.open_binding(session_id)

    def _refuse_stale(self, session_id: str, question_id: str) -> None:
        with self._events.unit_of_work() as db:
            refuse_stale_question_in(db, session_id, question_id)

    def _open_questions(self, session_id: str) -> tuple[str, ...]:
        with self._events.unit_of_work() as db:
            return open_question_in(db, session_id)
