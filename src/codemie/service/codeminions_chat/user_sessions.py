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

"""The owner-only CodeMinions user session API (C66 seam): one service over the S0 session machinery.

``CodeMinionUserSessions`` owns what the S0 services do not know about: the owner, the CodeMinion assistant the
session runs (read access, type), its project's enablement, the live-session cap, the chat (conversation) the session
lives in and the copy of the assistant's configuration into the ``StartRequest``. It answers the §3.2 ``Session``
view, whose derived fields (pending approvals, open question, newest event, failure) are read with one grouped query
each, whatever the number of sessions. ``_owned`` and ``_reaccess`` are the checks every ``/{id}`` operation runs:
messages, answers, approval decisions and continue re-check read access (continue also the project); stop and the
reads check the owner only, so a running session is never stopped on loss of access (admin revoke is the remedy).
The visible events are read through ``visible_page`` by the conversation feed's CodeMinion source.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol, cast

from pydantic import BaseModel, Field

from codemie.chains.base import StreamedGenerationResult
from codemie.clients.postgres import get_session
from codemie.configs import config
from codemie.repository.codeminions_turn_boundaries import open_openers
from codemie.configs.logger import logger
from codemie.core.ability import Ability, Action
from codemie.core.models import ToolCallPolicy
from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository import codeminions_outbox_repository as outbox
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.assistant import Assistant, AssistantType
from codemie.rest_api.models.codeminions import CodeMinionsSession, SessionState
from codemie.service.codeminions.channel.outbox import is_reset_message_id
from codemie.service.codeminions.event_kinds import (
    AGENT_QUESTION,
    AGENT_TURN_END,
    MESSAGE_REFUSED,
    is_shutdown_turn_end,
    USER_ANSWER,
    USER_MESSAGE,
)
from codemie.service.codeminions_chat.workspace_instructions import with_workspace_instructions
from codemie.service import feed_wake
from codemie.service.codeminions_chat import sleep_answer
from codemie.service.codeminions_chat.chat_projection import SETUP_DONE, project_page
from codemie.service.codeminions_chat.page_context import page_context
from codemie.service.codeminions.channel.content import MessageContent
from codemie.service.codeminions.channel.reset_marks import ResetStore
from codemie.service.codeminions.sessions.events import input_epoch_of, refuse_stale_question_in
from codemie.service.codeminions.projects import is_project_enabled
from codemie.service.codeminions.sessions.errors import CodeMinionsSessionError, SessionNotFound
from codemie.service.codeminions.quota import pending_answers
from codemie.service.codeminions.quota.enforcement import turn_refusal
from codemie.service.codeminions.sessions.refusals import (
    ProjectNotEnabled,
    QuestionClosed,
    stop_requested,
)
from codemie.service.codeminions.sessions.messages import SessionMessages
from codemie.service.codeminions.sessions.service import STOP_REASON_USER, CodeMinionsSessionService, StartRequest
from codemie.service.codeminions.sessions.setup_result import bounded_setup_result
from codemie.service.tool_permissions_service import ToolPermissionsService
from codemie.service.codeminions.sessions.user_kinds import (
    FAILURE_MESSAGES,
    AgentContext,
    AgentView,
    LIMIT_REASON,
    FailureReason,
    agent_view,
    revoked_shape,
    status_of,
    user_payload,
)

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User
    from codemie.service.codeminions.channel.delivery import DeliveryResult


_ACCEPTING_POLL_S = 0.25
_EVENT_PAGE = 500  # the stored events one file-confirmation read takes


class AssistantNotFound(SessionNotFound):
    """The assistant is missing, not a CodeMinion, or the caller cannot read it (404, never 401)."""


class ConversationNotFound(SessionNotFound):
    """The given conversation is missing or not the caller's (404)."""


class ConversationOfAnotherAssistant(CodeMinionsSessionError):
    """The given conversation belongs to another assistant (422)."""


class Conversations(Protocol):
    """The chat store start needs: find, create (returns the id) and delete a conversation."""

    def find(self, conversation_id: str) -> Any | None: ...

    def create(self, user: User, assistant_id: str, name: str) -> str: ...

    def delete(self, conversation_id: str) -> None: ...


class ChatConversations:
    """``Conversations`` over the application's conversation store."""

    def find(self, conversation_id: str) -> Any | None:
        from codemie.rest_api.models.conversation import Conversation  # noqa: PLC0415  # keeps the chat models lazy

        return Conversation.find_by_id(conversation_id)

    def create(self, user: User, assistant_id: str, name: str) -> str:
        # heavy, lazy
        from codemie.service.conversation_service import ConversationService  # noqa: PLC0415

        return ConversationService.create_conversation(user, initial_assistant_id=assistant_id, name=name).id

    def delete(self, conversation_id: str) -> None:
        from codemie.rest_api.models.conversation import Conversation  # noqa: PLC0415

        Conversation.delete_by_id(conversation_id)


def chat_name(text: str) -> str:
    """The name of a chat start creates: the conversation service's truncation of the first message."""
    from codemie.service.conversation_service import ConversationService  # noqa: PLC0415

    return ConversationService._truncate_name(text)


def _can_read(user: User, assistant: Assistant) -> bool:
    # What check_user_can_access_assistant (rest_api/routers/utils.py) checks, without importing a router.
    return Ability(user).can(Action.READ, assistant)


class Failure(BaseModel):
    reason: str
    message: str


class UserSessionView(BaseModel):
    """The §3.2 ``Session`` of the user API."""

    id: str
    assistant_id: str
    conversation_id: str | None
    project: str | None
    status: str
    state: str
    phase: str
    created_at: datetime
    updated_at: datetime
    status_since: datetime
    failure: Failure | None
    stop_reason: str | None
    limit_scope: str | None = None
    continue_until: datetime | None
    pending_approvals: int
    open_question_id: str | None
    # Set only while stopped by a limit: whether an answer to the sleeping question is kept for the continue.
    answer_saved: bool | None = None
    # The newest agent.state snapshot as ``agent_view`` accepts it (None when no live host stands behind it); judged
    # at the projected state, so a revoked session not yet stopped has none. Read by the chat state, not part of the
    # user API.
    agent: AgentView | None = Field(default=None, exclude=True)
    # The question a sleeping session (``suspended``, ``resuming``) fell asleep on, read from the event journal because
    # no host holds it: the chat state asks it of the user, and the answer goes as a message that wakes the session
    # (``open_question_id`` stays None, so nothing is sent to a host as ``session.answer``). Read by the chat state.
    asleep_question_id: str | None = Field(default=None, exclude=True)
    last_seq: int
    # A Stop recorded for after the live step (EPMCDME-17754 F3): read by the chat state, not part of the user API.
    stop_requested: bool = Field(default=False, exclude=True)
    # The session's recovery marks (a lost host restored from a snapshot): read by the chat state, not the user API.
    recovery_snapshot_time: datetime | None = Field(default=None, exclude=True)
    recovered_at: datetime | None = Field(default=None, exclude=True)
    # The model the session was started with: read by the chat's send, not part of the user API.
    model: str | None = Field(default=None, exclude=True)
    # Current channel generation: exposed in live SourceState.detail so UI unlatches stopped state on Continue.
    generation: int | None = Field(default=None, exclude=True)


class UserEvent(BaseModel):
    """One visible event of the user events page; ``seq`` is the event's ordinal, ``chat`` its chat frames (the
    ``chat_projection`` of the event), ``None`` when the event shows nothing in the chat."""

    seq: int
    time: str
    kind: str
    source: str
    payload: dict[str, Any]
    chat: list[StreamedGenerationResult] | None = None
    generation: int | None = Field(default=None, exclude=True)


def user_event(row: Any) -> UserEvent:
    """The user-facing event of a stored row. A setup.* payload and a gateway.decision request preview are redacted in
    a copy: the row stays as stored."""
    gen = getattr(row, "generation", None)
    return UserEvent(
        seq=row.ordinal,
        time=row.time,
        kind=row.kind,
        source=row.source,
        payload=user_payload(row.kind, row.payload),
        generation=gen if isinstance(gen, int) else None,
    )


def refuses_a_reset(row: Any) -> bool:
    """A ``message.refused`` that names a ``session.reset`` message (``is_reset_message_id``)."""
    return row.kind == MESSAGE_REFUSED and is_reset_message_id((row.payload or {}).get("message_id"))


# the two repositories, the position and the page's three read options
def visible_page(  # noqa: PLR0913
    events: CodeMinionsEventRepository,
    approvals: CodeMinionsApprovalRepository,
    session_id: str,
    after: int,
    limit: int,
    *,
    aliases: Callable[[Collection[str]], Any],
    with_previews: bool,
    repositories: Callable[[], Sequence[tuple[str, str]]],
    entry_starts: Sequence[int] = (),
) -> tuple[list[UserEvent], int]:
    """Up to ``limit`` visible events after ordinal ``after`` with their chat frames, and the ordinal to continue
    from (``scan_visible``); ``entry_starts`` are the session's history entry starts (the main text resets there).
    One bounded scan; when it read visible events, the turn and setup counts before the page and the page's decided
    approval rows are two more queries, whatever the page's size. A hidden event's response
    copy loses its payload; the stored row keeps the original."""
    rows, cursor = events.scan_visible(session_id, after, limit, config.CODEMINIONS_EVENTS_SCAN_MAX)
    rows = [row for row in rows if not refuses_a_reset(row)]  # a reset's refusal neither ends a stream nor renders
    if not rows:
        return [], cursor
    page = [user_event(row) for row in rows]
    ctx = page_context(
        events,
        approvals,
        session_id,
        rows[0].ordinal,
        page,
        aliases=aliases,
        with_previews=with_previews,
        repositories=repositories,
        entry_starts=entry_starts,
    )
    for event, frames in zip(page, project_page(page, ctx), strict=True):
        event.chat = frames
    page = [event.model_copy(update={"payload": {}}) if event.seq in ctx.hidden else event for event in page]
    return page, cursor


class CodeMinionUserSessions:
    """Owner-scoped sessions of CodeMinion assistants over the S0 services; every collaborator is injectable."""

    # the S0 services, their three repositories and the outside collaborators
    def __init__(  # noqa: PLR0913
        self,
        sessions: CodeMinionsSessionService,
        repository: CodeMinionsSessionRepository,
        events: CodeMinionsEventRepository,
        approvals: CodeMinionsApprovalRepository,
        *,
        assistants: Callable[[str], Assistant | None] | None = None,
        can_read: Callable[[User, Assistant], bool] | None = None,
        conversations: Conversations | None = None,
        project_enabled: Callable[[str], bool] | None = None,
        messages: SessionMessages | None = None,
    ) -> None:
        """``messages`` is the wiring's."""
        self._sessions = sessions
        self._repo = repository
        self._events = events
        self._approvals = approvals
        self._assistants = assistants or Assistant.find_by_id
        self._can_read = can_read or _can_read
        self._conversations = conversations or ChatConversations()
        self._project_enabled = project_enabled or is_project_enabled
        self._messages = messages
        self._marks = ResetStore(getattr(repository, "engine", None))

    # --- start ------------------------------------------------------------------------------------------------------

    async def start(  # noqa: PLR0913
        self,
        user: User,
        assistant_id: str,
        content: MessageContent,
        conversation_id: str | None,
        *,
        hold: bool = False,
        model: str | None = None,
    ) -> UserSessionView:
        """Checks in order: the CodeMinion (404), its project (403), the given chat (404, or 422
        for another assistant's). Then the chat is created when none is given, named from the text, and the S0 start
        runs with the assistant's configuration and the text as its task; a created chat is deleted when no session
        was inserted for it. The task is stored on the session row as text and sent again to every new binding, so a
        first message stays text until that row holds content. ``model`` is the session's start model (the effective
        model of the first send); None starts it on the assistant's own."""
        text = content.text
        assistant = await asyncio.to_thread(self._admit_start, user, assistant_id, conversation_id)
        created: str | None = None
        if conversation_id is None:
            created = conversation_id = await asyncio.to_thread(
                self._conversations.create, user, assistant.id, chat_name(text)
            )
        inserted = False
        try:
            started = await self._sessions.start(
                user, start_request(assistant, text, conversation_id, hold=hold, model=model)
            )
            inserted = True
        finally:
            if created is not None and not inserted:
                await asyncio.to_thread(self._discard_chat, created)
        return await asyncio.to_thread(self._view_by_id, started.id)

    def _admit_start(self, user: User, assistant_id: str, conversation_id: str | None) -> Assistant:
        assistant = self._readable(user, assistant_id)
        self._require_enabled(assistant.project)
        if conversation_id is not None:
            conversation = self._conversations.find(conversation_id)
            if conversation is None or conversation.user_id != user.id:
                raise ConversationNotFound(f"Conversation {conversation_id} not found")
            if conversation.initial_assistant_id != assistant.id:
                raise ConversationOfAnotherAssistant(f"Conversation {conversation_id} belongs to another assistant")
        return assistant

    def _discard_chat(self, conversation_id: str) -> None:
        """Delete the chat start created, unless a session row holds it (the S0 start failed after its insert). A
        failure is logged and swallowed, so it never masks the refusal that led here."""
        try:
            if self._repo.list(conversation_id=conversation_id):
                return
            self._conversations.delete(conversation_id)
        except Exception as exc:  # noqa: BLE001  # the refusal that led here must reach the caller, not this cleanup
            logger.warning(f"CodeMinions chat discard failed: conversation={conversation_id} {type(exc).__name__}")

    # --- owner scope ------------------------------------------------------------------------------------------------

    def _owned(self, user: User, session_id: str) -> CodeMinionsSession:
        """The caller's session started from an assistant; 404 for any other row or none."""
        session = self._repo.get(session_id)
        if session is None or not visible_to(session, user.id):
            raise SessionNotFound(f"Session {session_id} not found")
        return session

    def _reaccess(self, user: User, session: CodeMinionsSession, *, project: bool = False) -> Assistant:
        """Re-check that the caller can still read the session's CodeMinion (404); with ``project`` (continue) also
        that its project is still enabled (403)."""
        assistant = self._readable(user, session.assistant_id)
        if project:
            self._require_enabled(session.project)
        return assistant

    def _readable(self, user: User, assistant_id: str | None) -> Assistant:
        assistant = self._assistants(assistant_id) if assistant_id else None
        if (
            assistant is None
            or assistant.type != AssistantType.CODEMINION
            or assistant.codeminion is None
            or not self._can_read(user, assistant)
        ):
            raise AssistantNotFound(f"Assistant {assistant_id} not found")
        return assistant

    def _require_enabled(self, project: str | None) -> None:
        if project is None or not self._project_enabled(project):
            raise ProjectNotEnabled(f"CodeMinions is not enabled for project {project}")

    def _owned_readable(self, user: User, session_id: str, *, project: bool = False) -> CodeMinionsSession:
        session = self._owned(user, session_id)
        self._reaccess(user, session, project=project)
        return session

    # --- act --------------------------------------------------------------------------------------------------------

    async def input_epoch(self, session_id: str) -> int:
        """The Clear epoch an input is admitted at, to pass to every later write of that input: the session's
        ``reset_epoch``; a Clear that commits after it makes the write ``StaleAfterReset`` (409)."""
        return await asyncio.to_thread(input_epoch_of, self._marks, session_id)

    async def refuse_stale(self, session_id: str, question_id: str) -> None:
        """``StaleAfterReset`` (409) when ``question_id`` was asked before the chat's last Clear: an explicit answer
        to it is refused before any wake or fallback."""

        def check() -> None:
            with self._events.unit_of_work() as db:
                refuse_stale_question_in(db, session_id, question_id)

        await asyncio.to_thread(check)

    async def message(
        self, user: User, session_id: str, content: MessageContent, epoch: int | None = None
    ) -> UserSessionView:
        """Send ``content`` as a message, stored as ``user.message``; a suspended session is woken. ``epoch`` is the
        one the input was admitted at (None: read now); a Clear that began since refuses it."""
        await asyncio.to_thread(self._owned_readable, user, session_id)
        epoch = await self.input_epoch(session_id) if epoch is None else epoch
        await self._require_messages().send_message(session_id, content, record=True, epoch=epoch)
        return await asyncio.to_thread(self._view_by_id, session_id)

    async def answer(
        self, user: User, session_id: str, question_id: str, answer: str, epoch: int | None = None
    ) -> UserSessionView:
        """Answer the open question, stored as ``user.answer``; ``epoch`` as for ``message``. A question asked before
        a Clear is ``StaleAfterReset``."""
        await asyncio.to_thread(self._owned_readable, user, session_id)
        epoch = await self.input_epoch(session_id) if epoch is None else epoch
        await self.refuse_stale(session_id, question_id)
        await self._require_messages().send_answer(session_id, question_id, answer, record=True, epoch=epoch)
        return await asyncio.to_thread(self._view_by_id, session_id)

    async def answer_after_sleep(  # noqa: PLR0913  # the answer, its fallback and the epoch it was admitted at
        self,
        user: User,
        session_id: str,
        question_id: str,
        answer: str,
        fallback: sleep_answer.Fallback,
        epoch: int | None = None,
    ) -> UserSessionView:
        """The answer to a question the session fell asleep on (``sleep_answer.answer_after_sleep``): the session is
        resumed when suspended, and the answer goes to the question once the woken host asks it again, else
        ``fallback`` goes as a message."""
        session = await asyncio.to_thread(self._owned_readable, user, session_id)
        epoch = await self.input_epoch(session_id) if epoch is None else epoch
        await self.refuse_stale(session_id, question_id)  # before the wake and before any fallback message
        await sleep_answer.answer_after_sleep(
            session_id=session_id,
            reply=sleep_answer.SleepReply(question_id=question_id, answer=answer, fallback=fallback),
            messages=self._require_messages(),
            resume=(lambda: self._sessions.resume(session_id)) if session.state == SessionState.SUSPENDED else None,
            reported=lambda: self._question_state(session_id, question_id),
            epoch=epoch,
        )
        return await asyncio.to_thread(self._view_by_id, session_id)

    async def store_pending_answer(
        self, user: User, session_id: str, question_id: str, answer: str, file_names: Sequence[str] = ()
    ) -> bool:
        """Keep the owner's answer to the question a ``limit``-stopped session waits on (``pending_answers.store``): no
        sandbox starts and the answer goes to the session when it continues. A session that is not stopped by the
        limit has no such question (``QuestionClosed``); an unknown id, a closed one and an approval are refused by
        the store."""
        session = await asyncio.to_thread(self._owned_readable, user, session_id)
        if session.state != SessionState.STOPPED or session.stop_reason != LIMIT_REASON:
            raise QuestionClosed(f"Session {session_id} is not stopped by a limit")
        return await asyncio.to_thread(self._store_pending, session_id, question_id, answer, file_names)

    async def limit_refuses(self, user: User, session_id: str) -> bool:
        """Whether a new turn of the session is still refused by a compute limit (``turn_refusal``)."""
        session = await asyncio.to_thread(self._owned_readable, user, session_id)
        return await asyncio.to_thread(turn_refusal, session, engine=self._repo.engine) is not None

    def _store_pending(self, session_id: str, question_id: str, answer: str, file_names: Sequence[str] = ()) -> bool:
        with get_session(self._repo.engine) as db:
            stored = pending_answers.store(db, session_id, question_id, answer, file_names)
            if stored:
                feed_wake.mark(db, feed_wake.session_key(session_id))
            db.commit()
        return stored

    def _question_state(self, session_id: str, question_id: str) -> bool | None:
        """True when the host's current report holds the question as open, False when it does not, None while there is
        none (``agent_view`` drops a report taken before the wake)."""
        session = self._repo.get(session_id)
        if session is None:
            return False
        agent = _agent(session, self._events.agent_contexts([session_id]).get(session_id))
        if agent is None:
            return None
        return question_id in agent.open_question_ids

    async def file_op(self, user: User, session_id: str, kind: str, payload: dict[str, Any]) -> DeliveryResult:
        """One sandbox file message of the session (a put chunk, a delete), unrecorded: the owner's read access is
        checked, then the messages API sends it (``SessionMessages.send_file_op``)."""
        await asyncio.to_thread(self._owned_readable, user, session_id)
        return await self._require_messages().send_file_op(session_id, kind, payload)

    async def wait_accepting(self, session_id: str, timeout_s: float = 30.0) -> bool:
        """Whether the session takes file messages, waited for at most ``timeout_s``: its sandbox has said hello (the
        binding is claimed) or the session is already at work. A session that ended is not waited for."""
        deadline = time.monotonic() + timeout_s
        while True:
            session, binding = await asyncio.to_thread(
                lambda: (self._repo.get(session_id), self._repo.open_binding(session_id))
            )
            if session is None or session.state in (SessionState.FAILED, SessionState.STOPPED):
                return False
            if binding is not None and (binding.claimed_at is not None or session.state == SessionState.WORK):
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(_ACCEPTING_POLL_S)

    async def release_first_task(self, session_id: str, task: str | None = None) -> None:
        """The files of a files-first start are delivered (or could not be): the session may send its first task, with
        ``task`` in place of the stored one when given."""
        await asyncio.to_thread(self._repo.release_first_task, session_id, task)

    def session_in_chat(self, conversation_id: str) -> CodeMinionsSession | None:
        """The chat's session (one per chat), or None."""
        found = self._repo.list(conversation_id=conversation_id)
        return found[0] if found else None

    def session_row(self, session_id: str) -> CodeMinionsSession | None:
        """The session row; None for none."""
        return self._repo.get(session_id)

    def open_turns(self, session_id: str) -> int:
        """How many turn openers of the session are open (a turn runs while there is one)."""
        with self._events.unit_of_work() as db:
            return len(open_openers(db, session_id))

    def host_claimed(self, session_id: str) -> bool:
        """Whether the session's open binding has said hello (the host can be sent to now)."""
        binding = self._repo.open_binding(session_id)
        return binding is not None and binding.claimed_at is not None and not binding.hello_due

    async def send_interrupt(self, session_id: str) -> None:
        """``session.interrupt`` to the session's host (unrecorded): ends the running turn, the session stays."""
        await self._require_messages().send_interrupt(session_id)

    def lose_inputs(self, session_id: str) -> None:
        """Lose the inputs of the session's outbox (pending, accepted and covered messages and answers): a Clear has
        emptied what they belong to, so a later wake or a re-send cannot deliver them."""
        with self._events.unit_of_work() as db:
            outbox.lose_inputs(db, session_id)
            db.commit()

    def host_restarted(self, session_id: str) -> bool:
        """Whether the session's host process restarted since the chat workspace was last mirrored: its binding's start
        id from the last hello differs from the one the mirror was made under. Unknown (a host with no start id, or a
        binding with no baseline yet) is not a restart."""
        binding = self._repo.binding(session_id)
        if binding is None or binding.start_id is None or binding.mirrored_start_id is None:
            return False
        return binding.start_id != binding.mirrored_start_id

    def mark_mirrored(self, session_id: str) -> None:
        """The chat workspace was reconciled with the sandbox: the binding's current start id is the mirror's."""
        binding = self._repo.binding(session_id)
        if binding is not None:
            self._repo.mark_mirrored(binding.id)

    def event_cursor(self, session_id: str) -> int:
        """The ordinal of the session's newest stored event (0 for none): the file confirmations come after it."""
        return self._events.last_ordinals([session_id]).get(session_id, 0)

    def events_after(self, session_id: str, after: int) -> list[tuple[int, str, Any]]:
        """The stored events of the session after ``after``, as (ordinal, kind, payload), one page."""
        return [(row.ordinal, row.kind, row.payload) for row in self._events.page_after(session_id, after, _EVENT_PAGE)]

    async def stop(self, user: User, session_id: str, *, after_step: bool = False) -> UserSessionView:
        """The S0 stop with ``stop_reason = user``; the owner only, never refused on lost access. ``after_step`` (the
        chat Stop) records the stop for after a live step (``CodeMinionsSessionService.stop``)."""
        await asyncio.to_thread(self._owned, user, session_id)
        await self._sessions.stop(session_id, stop_reason=STOP_REASON_USER, after_step=after_step)
        return await asyncio.to_thread(self._view_by_id, session_id)

    async def continue_(
        self,
        user: User,
        session_id: str,
        content: MessageContent | None = None,
        epoch: int | None = None,
        apply_answers: bool = True,
    ) -> UserSessionView:
        """The S0 continue of a stopped session, with ``content`` as its message; also re-checks the project's
        enablement (403). ``epoch`` as for ``message``."""
        await asyncio.to_thread(self._owned_readable, user, session_id, project=True)
        epoch = await self.input_epoch(session_id) if epoch is None else epoch
        await self._sessions.continue_session(session_id, content, epoch=epoch, apply_answers=apply_answers)
        return await asyncio.to_thread(self._view_by_id, session_id)

    async def apply_pending_answers(self, user: User, session_id: str) -> None:
        """Replay the answer kept at a limit stop (the owner only): after ``continue_(apply_answers=False)``."""
        await asyncio.to_thread(self._owned, user, session_id)
        await self._sessions.apply_pending_answers(session_id)

    def _require_messages(self) -> SessionMessages:
        if self._messages is None:
            raise RuntimeError("CodeMinionUserSessions was built without SessionMessages")
        return self._messages

    # --- reads ------------------------------------------------------------------------------------------------------

    def get(self, user: User, session_id: str) -> UserSessionView:
        return self.view(self._owned(user, session_id))

    def list(
        self, user: User, conversation_id: str | None = None, assistant_id: str | None = None
    ) -> list[UserSessionView]:
        """The caller's sessions newest first, narrowed by chat and assistant."""
        rows = self._repo.list(
            user_id=user.id, conversation_id=conversation_id, assistant_id=assistant_id, owned_only=True
        )
        return self.views(rows)

    def live_in_chat(self, user: User, conversation_id: str) -> str | None:
        """The id of the caller's session in the chat when it is neither stopped nor failed: one lookup by the unique
        ``conversation_id`` index and no view (the stop of every conversation asks it)."""
        rows = self._repo.list(user_id=user.id, conversation_id=conversation_id, owned_only=True)
        live = [row for row in rows if row.state not in (SessionState.STOPPED, SessionState.FAILED)]
        return live[0].id if live else None

    def _view_by_id(self, session_id: str) -> UserSessionView:
        session = self._repo.get(session_id)
        if session is None:
            raise SessionNotFound(f"Session {session_id} not found")
        return self.view(session)

    def view(self, session: CodeMinionsSession) -> UserSessionView:
        return self.views([session])[0]

    def views(self, sessions: Sequence[CodeMinionsSession]) -> list[UserSessionView]:
        """The §3.2 views of ``sessions``, in order (``session_views``)."""
        return session_views(self._approvals, self._events, sessions)


def visible_to(session: CodeMinionsSession, reader_id: str) -> bool:
    """The visibility rule of GET session: the owner's session started from an assistant; any other reader or row
    gets 404."""
    return session.user_id == reader_id and session.assistant_id is not None


def session_views(
    approvals: CodeMinionsApprovalRepository,
    events: CodeMinionsEventRepository,
    sessions: Sequence[CodeMinionsSession],
) -> list[UserSessionView]:
    """The §3.2 views of ``sessions``, in order; each derived field is one grouped query over all of them."""
    ids = [session.id for session in sessions]
    failed = [session.id for session in sessions if session.state == SessionState.FAILED]
    pending = approvals.pending_counts(ids)
    last = events.last_ordinals(ids)
    contexts = events.agent_contexts(ids)
    setups = events.latest_of_kinds(failed, (SETUP_DONE,))
    asleep = _asleep_questions(events, [s.id for s in sessions if _waits_for_answer(s)], contexts)
    limited = [s.id for s in sessions if _stopped_by_limit(s)]
    saved = events.saved_answers(limited) if limited else set()
    return [
        _build(
            session,
            pending.get(session.id, 0),
            last.get(session.id, 0),
            _agent(session, contexts.get(session.id)),
            setups,
            asleep.get(session.id),
            session.id in saved,
            contexts[session.id].generation if session.id in contexts else None,
        )
        for session in sessions
    ]


_SLEEPING = (SessionState.SUSPENDED, SessionState.RESUMING)


def _stopped_by_limit(session: CodeMinionsSession) -> bool:
    return session.state == SessionState.STOPPED and session.stop_reason == LIMIT_REASON


def _waits_for_answer(session: CodeMinionsSession) -> bool:
    """No host holds the session's question: it is asleep, or stopped by a limit (its answer is kept)."""
    return session.state in _SLEEPING or _stopped_by_limit(session)


# What closes a question the journal shows as open: the user's reply (a message or an answer) or the agent's turn end.
_QUESTION_CLOSERS = (USER_MESSAGE, USER_ANSWER, AGENT_TURN_END)


def _asleep_questions(
    events: CodeMinionsEventRepository, session_ids: list[str], contexts: Mapping[str, AgentContext]
) -> dict[str, str]:
    """Per sleeping session, the id of the question it fell asleep on: the newest ``agent.question`` when no reply and
    no non-shutdown turn end follows it (one grouped read for sleeping sessions), unless a
    Clear closed it (``contexts``: the same stale rule as the view's open questions)."""
    if not session_ids:
        return {}
    newest = events.latest_of_kinds(
        session_ids, (AGENT_QUESTION, *_QUESTION_CLOSERS), skip=lambda row: is_shutdown_turn_end(row.kind, row.payload)
    )
    asked: dict[str, str] = {}
    for session_id, row in newest.items():
        payload = row.payload if row.kind == AGENT_QUESTION and isinstance(row.payload, dict) else {}
        question_id = payload.get("question_id")
        context = contexts.get(session_id)
        if isinstance(question_id, str) and question_id and not (context is not None and context.is_stale(question_id)):
            asked[session_id] = question_id
    return asked


def reader_view(
    approvals: CodeMinionsApprovalRepository,
    events: CodeMinionsEventRepository,
    session: CodeMinionsSession,
    reader_id: str,
) -> UserSessionView | None:
    """What GET session gives ``reader_id`` for ``session``: the same view, or None where it answers 404. GET session
    is owner-only, so a non-owner gets nothing at all (no partial view exists to leak owner-only fields)."""
    if not visible_to(session, reader_id):
        return None
    return session_views(approvals, events, [session])[0]


def _start_policy(assistant: Assistant, floor: ToolCallPolicy | None) -> ToolCallPolicy:
    """The assistant's effective policy, always resolved through ``ToolPermissionsService`` (so the customer floor and
    the feature-disabled rule apply even to an assistant without permissions), combined with a floor the start
    carries so the stricter of the two wins."""
    policy = ToolPermissionsService().get_effective_permissions(assistant).tool_call_policy
    if assistant.tool_permissions is None:
        # A legacy row (a saved CodeMinion always carries permissions) never runs looser than approve_for_me.
        policy = ToolCallPolicy.stricter(policy, ToolCallPolicy.APPROVE_FOR_ME)
    return policy if floor is None else ToolCallPolicy.stricter(policy, floor)


def start_request(  # noqa: PLR0913
    assistant: Assistant,
    text: str,
    conversation_id: str,
    floor: ToolCallPolicy | None = None,
    *,
    hold: bool = False,
    model: str | None = None,
) -> StartRequest:
    """The S0 start of ``assistant``'s configuration: repositories and setup script, setup and work settings (setup
    falls back to the work ones), setup and work public host group ids (snapshotted as given), project, the tool-call
    policy (``floor`` can only tighten it), the model (``model``, else the assistant's own), the instructions (the
    system prompt) and the plugins; ``text`` is the task and the first ``user.message``."""
    codeminion = assistant.codeminion
    work = list(codeminion.integrations)
    setup = list(codeminion.setup_integrations) if codeminion.setup_integrations is not None else work
    return StartRequest(
        task=text,
        configuration={
            "repositories": [repository.model_dump(exclude_none=True) for repository in codeminion.repositories],
            "setup": codeminion.setup_script,
            **({"files_first": True} if hold else {}),
        },
        project=assistant.project,
        setting_ids={"setup": setup, "work": work},
        public_hosts={"setup": list(codeminion.public_hosts.setup), "work": list(codeminion.public_hosts.work)},
        tool_call_policy=_start_policy(assistant, floor).value,
        assistant_id=assistant.id,
        conversation_id=conversation_id,
        model=model or assistant.llm_model_type,
        first_message=text,
        instructions=with_workspace_instructions(assistant.system_prompt),
        plugins=[plugin.model_dump() for plugin in codeminion.plugins],
    )


def _aware(moment: datetime | None) -> datetime | None:
    """sqlite hands datetimes back naive (UTC); answer them aware."""
    if moment is not None and moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment


def _agent(session: CodeMinionsSession, context: AgentContext | None) -> AgentView | None:
    """``agent_view`` judged at the projected state: a revoked session is stopped to every view, whatever its raw
    ``state`` still says; None when the session has no context row."""
    if context is None:
        return None
    state = SessionState.STOPPED if revoked_shape(session) else session.state
    # dataclasses.replace builds an instance of the argument's own class; the checker only infers DataclassInstance.
    return agent_view(cast(AgentContext, replace(context, state=state)))


def _failure(session: CodeMinionsSession, setups: dict[str, Any]) -> Failure | None:
    if session.state != SessionState.FAILED:
        return None
    setup = setups.get(session.id)
    result = setup.payload.get("result") if setup is not None else None
    setup_result = result if isinstance(result, str) and result != "ok" else None
    stored = _stored_reason(session.failure_reason)
    if stored is None:  # a row from before the reason was stored: derived as before
        if setup_result is not None:
            return Failure(reason=FailureReason.SETUP_FAILED.value, message=bounded_setup_result(setup_result))
        return Failure(reason=FailureReason.UNRECOVERABLE.value, message=FAILURE_MESSAGES[FailureReason.UNRECOVERABLE])
    if stored == FailureReason.SETUP_FAILED and setup_result is not None:
        return Failure(reason=stored.value, message=bounded_setup_result(setup_result))
    return Failure(reason=stored.value, message=FAILURE_MESSAGES[stored])


def _stored_reason(value: str | None) -> FailureReason | None:
    try:
        return FailureReason(value) if value else None
    except ValueError:
        return None


def _build(  # noqa: PLR0913  # the session and what each grouped read says about it
    session: CodeMinionsSession,
    pending: int,
    last_seq: int,
    agent: AgentView | None,
    setups: dict[str, Any],
    asleep_question_id: str | None = None,
    answer_saved: bool = False,
    generation: int | None = None,
) -> UserSessionView:
    revoked = revoked_shape(session)
    stopped = revoked is None and session.state == SessionState.STOPPED
    return UserSessionView(
        id=session.id,
        assistant_id=session.assistant_id or "",
        conversation_id=session.conversation_id,
        project=session.project,
        status=revoked.status
        if revoked
        else status_of(session.state, session.recovery_snapshot_time, session.recovered_at),
        state=session.state,
        phase=session.phase,
        created_at=_aware(session.created_at),
        updated_at=_aware(session.updated_at),
        status_since=_aware(revoked.since if revoked else session.state_since),
        failure=_failure(session, setups),
        stop_reason=revoked.stop_reason if revoked else session.stop_reason,
        limit_scope=(
            None
            if revoked or session.state == SessionState.FAILED or (session.stop_reason not in (None, LIMIT_REASON))
            else session.limit_scope
        ),
        continue_until=_aware(session.continue_until) if stopped else None,
        pending_approvals=pending,
        open_question_id=agent.open_question_ids[0] if agent and agent.open_question_ids else None,
        answer_saved=answer_saved if _stopped_by_limit(session) and revoked is None else None,
        agent=agent,
        asleep_question_id=asleep_question_id,
        last_seq=last_seq,
        stop_requested=stop_requested(session),
        recovery_snapshot_time=_aware(session.recovery_snapshot_time) if session.recovery_snapshot_time else None,
        recovered_at=_aware(session.recovered_at) if session.recovered_at else None,
        model=session.model,
        generation=generation,
    )
