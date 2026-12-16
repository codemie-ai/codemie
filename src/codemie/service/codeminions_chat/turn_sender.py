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

"""The CodeMinion turn sender of ``POST /v1/conversations/{id}/messages`` (the ``turn_senders`` registry entry).

A message may carry only text: every other part the client set (attachments, a model, history saving off, a version,
an A2UI action, ...) is refused (``refuse_unsupported``, 422 ``unsupported`` with the parts), never dropped (AR-10).
The text travels down as one ``MessageContent`` (typed parts, text only today) to the runtime payload (AR-11).

One CodeMinion per chat (a stated limit): a message addressed to a CodeMinion other than the one of the chat's session
is refused, 422 ``other_codeminion``, instead of going to the chat's own (AR-12).

The conversation's one turn (``turn_claim``): before any delivery, and before the step after a decided approval, the
sender claims the conversation's turn row with the CodeMinion's stable id, off the event loop. Another source's live
turn refuses the message with 409 ``turn_running`` (the decision step raises ``TurnRunning``, which the decide route
answers); a message during the CodeMinion's own turn holds the same id and is delivered. Nothing here clears the row:
its liveness releases it.

Delivery, by the conversation's session as the caller may see it: none yet starts one in the conversation with the
text as its task; a stopped one is continued with the content; one with an open question gets the text as the answer
(the runtime's answer is a string); any other gets the content as a message. Each goes through
``CodeMinionUserSessions`` and its checks, and a refusal is the user session API's HTTP answer (``http_errors``),
raised before any byte is streamed.

The response is the turn's frames read from the event log after the session's last event before the delivery, through
``FeedService.page`` over the ``codeminion`` live source only: the same scan, wake and ``frame_id`` as the
conversation's event stream, so a frame on both streams has one id. Each frame is one NDJSON line, the assistant
streaming format plus ``frame_id``. The stream ends after the page that ends the turn (``agent.turn_end``), pauses it
(``approval.requested``, ``agent.question``), refuses the message (``message.refused``), carries a frame with ``last``,
or whose state shows the session ended (nothing left to stop); else after ``TURN_MAX_S`` (shared ``follow_turn``) or at
shutdown. Then the rest of the turn is on the event stream. A page with no frame sends a keep-alive frame (no field
set) so idle proxies keep the connection open.

Stop (``POST /v1/conversations/{id}/stop``) is the session stop with ``stop_reason = user``, asked for after a live
step (``after_step``); a conversation with no live session, or CodeMinions switched off, has nothing to stop. The stop
route asks every sender for every conversation, so finding the live session is one lookup by the unique
``conversation_id`` index with no session view (``live_in_chat``); the view and its reads come only for a conversation
that has one. A stop recorded for after a live step (``StopRequested``) and a session already stopping
(``AlreadyStopping``) are success, as are stopped and failed. The whole session stop call, the admission settle and any
sandbox delete or replace it starts included, runs as a step tracked by the core's ``SnapshotEngine`` and is awaited
for at most ``CODEMINIONS_CHAT_STOP_DEADLINE_S``: past it the answer is success (the intent is recorded before any
sandbox work) and the step finishes outside the request; settle and the reconcile pass recover it if it cannot. A
conversation with no live session starts no step.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from codemie.chains.base import ThoughtAuthorType
from codemie.configs import config
from codemie.configs.logger import logger
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.codeminions import SessionState
from codemie.service.codeminions import feature, wiring as core_wiring
from codemie.service.codeminions.channel.content import MessageContent
from codemie.service.codeminions.event_kinds import AGENT_QUESTION, AGENT_TURN_END, APPROVAL_REQUESTED, MESSAGE_REFUSED
from codemie.service.codeminions.sessions.errors import CodeMinionsSessionError
from codemie.service.codeminions.sessions.refusals import (
    AlreadyStopping,
    Failed,
    QuestionClosed,
    StopRequested,
    Stopped,
)
from codemie.service.codeminions.sessions.service import MAX_START_BYTES
from codemie.service.codeminions_chat.feed_minion_decisions import MINION_DECISIONS
from codemie.service.codeminions_chat.feed_minion_source import MINION_SOURCE, MinionFeedSource
from codemie.service.codeminions_chat.http_errors import http_error
from codemie.service.codeminions_chat import turn_claim
from codemie.service.codeminions_chat.no_decisions import NoDecisions
from codemie.service.codeminions_chat.user_sessions import CodeMinionUserSessions, UserSessionView
from codemie.service.codeminions_chat.wiring import chat_for
from codemie.service.codeminions_chat.workspace_delivery import SessionFileOps, deliver_before_message, notes_of
from codemie.service.codeminions_chat.workspace_sync import TurnSync
from codemie.service.conversation.feed_cursor import FeedCursor
from codemie.service.conversation.feed_service import FeedService, follow_turn, turn_end_rule
from codemie.service.conversation.a2ui_intake import materialize_a2ui_action_text
from codemie.service.conversation.turn_senders import (
    PART_ATTACHMENTS,
    PART_FILE,
    PART_TEXT,
    TurnMessage,
    refuse_unsupported,
)
from codemie.service.conversation.turns import TURN_RUNNING_MSG, TURN_RUNNING_REASON, TurnRunning
from codemie.service.external_agent.frames import thought_frame
from codemie.service.live_wake import runtime as live_runtime
from codemie.service.workspace_source import has_pending_workspace_files, sandbox_takes_files

if TYPE_CHECKING:
    from starlette.requests import Request

    from codemie.rest_api.security.user import User
    from codemie.service.codeminions.approvals import ApprovalService
    from codemie.service.conversation.decisions import DecideOutcome, DecisionContext

TURN_ENDING_KINDS = frozenset({AGENT_TURN_END, APPROVAL_REQUESTED, AGENT_QUESTION, MESSAGE_REFUSED})
OTHER_CODEMINION_MSG = "This chat already works with another CodeMinion; start a new chat to ask this one"
# The stop answers that mean "the stop is done or will be": nothing left for the chat to do.
_STOP_DONE = (Stopped, Failed, AlreadyStopping, StopRequested)
Track = Callable[[Coroutine[Any, Any, Any]], asyncio.Task]


@dataclass
class _Conversation:
    id: str


def default_user_sessions(request: Request) -> CodeMinionUserSessions:
    """The process's user session API on the runtime the lifespan stored on the application."""
    runtime = getattr(request.app.state, "codeminions", None)
    return chat_for(core_wiring.wiring_for(runtime)).user_sessions()


def default_approvals() -> ApprovalService | None:
    """The process's approval service; None when the CodeMinions core is not wired."""
    core = core_wiring.current()
    return core.approval_service() if core is not None else None


_PART_FORM_ACTION = "a2ui_action"
_PART_FORM_MODEL = "a2ui_data_model"
_NOTICE_AUTHOR = "CodeMinion"  # the author of the sync-in notes the stream shows
_ANSWER_EVENT = "answer"
_AGENT_SURFACE_PREFIX = "agent:"  # the card of a question id with a reserved prefix is shown under this prefix
_FORM_MAX_BYTES = 20_000


def _question_not_open() -> ExtendedHTTPException:
    return ExtendedHTTPException(
        code=422, message="The question is not open any more", details={"reason": "question_not_open"}
    )


def _form_display(text: str, data_model: dict[str, Any] | None) -> str:
    """What the user sees as their answer: their text, else the chosen options (the card's values are the option
    labels), one line per question."""
    if text.strip():
        return text.strip()
    answers = (data_model or {}).get("answers")
    lines = []
    for answer in answers if isinstance(answers, list) else []:
        chosen = answer if isinstance(answer, list) else [answer]
        lines.append(", ".join(str(item) for item in chosen))
    return "\n".join(line for line in lines if line) or "(no answer)"


def _form_surface(message: TurnMessage) -> str | None:
    """The surface id of the answer of a question card the message carries; None for a plain text message. A form
    needs its action (the submit button's ``answer`` event, with the surface id) and the filled data model; anything
    else is a 422."""
    chat = message.chat
    action, model = chat.a2ui_action, chat.a2ui_data_model
    if action is None and model is None:
        return None
    inner = action.get("action") if isinstance(action, dict) else None
    surface_id = inner.get("surfaceId") if isinstance(inner, dict) else None
    if (
        model is None
        or not isinstance(surface_id, str)
        or not surface_id
        or inner.get("name") != _ANSWER_EVENT
        or len(json.dumps(action) + json.dumps(model)) > _FORM_MAX_BYTES
    ):
        raise ExtendedHTTPException(
            code=422, message="Invalid question form answer", details={"reason": "invalid_form"}
        )
    return surface_id


_AWAKE_STATES = frozenset({SessionState.STARTING, SessionState.WORK})


def _was_asleep(session: UserSessionView) -> bool:
    """A session that is not working (suspended, stopped, failed, or changing state) comes back by a resume or a
    restore, so its turn reconciles the workspace with the sandbox's snapshot (CR-022)."""
    return session.state not in _AWAKE_STATES


def _notice_line(text: str) -> str:
    """One sync-in note as an NDJSON line: a system thought with no id of the event log (it is not a stored event)."""
    frame = thought_frame(_NOTICE_AUTHOR, ThoughtAuthorType.System, text, id=f"workspace:notice:{uuid4().hex}")
    return frame.model_dump_json() + "\n"


def _queue_local_files(message: TurnMessage) -> None:
    """The workspace's files that were never in a sandbox are queued for the first delivery."""
    from codemie.service.agent_workspace_service import AgentWorkspaceService  # noqa: PLC0415  # heavy, lazy

    AgentWorkspaceService().queue_local_files_for_sandbox(message.conversation_id, message.user.id)


def _attached(content: MessageContent, message: TurnMessage) -> MessageContent:
    """The message's attachments kept on its stored user event, so the chat shows them on the user's message again
    when it is reopened (AC4). The agent is not told them here: the delivery put the files into the sandbox."""
    names = list(message.chat.file_names or [])
    return content.with_extra({"file_names": names}) if names else content


def _task_with_notes(text: str, delivered: MessageContent) -> str | None:
    """The first task with the delivery's notes (each names a file and its path in the workspace); None when there is
    nothing to add."""
    notes = notes_of(delivered)
    if not notes:
        return None
    return f"{text}\n\nWorkspace files:\n" + "\n".join(f"- {note}" for note in notes)


def _has_files_to_send(message: TurnMessage) -> bool:
    """Whether the first message of a new session comes with files (attachments, or files put into Browse Files before
    it): such a session is started to take files first, so a runtime that does not take them is found out before its
    task goes (AC18)."""
    if message.chat.file_names:
        return True
    from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository  # noqa: PLC0415  # heavy, lazy

    repository = AgentWorkspaceRepository()
    workspace = repository.get_by_conversation_for_user(message.conversation_id, message.user.id)
    return workspace is not None and bool(repository.list_files(workspace.id))


def _register_attachments(message: TurnMessage) -> None:
    """AC4, AC5: the message's attachments become workspace files of its conversation (a record each, no copy). In a
    sandbox-backed workspace they wait as pending_put, and the delivery before the message puts them into the sandbox
    folder. Called once the conversation's session exists, so the workspace knows it is sandbox-backed."""
    names = list(message.chat.file_names or [])
    if not names:
        return
    from codemie.service.agent_workspace_service import AgentWorkspaceService  # noqa: PLC0415  # heavy, lazy

    AgentWorkspaceService().sync_uploaded_files(message.conversation_id, names, message.user)


class MinionTurnSender:
    """The CodeMinion sender. Stated limit: one CodeMinion per chat; a message to another is refused (422
    ``other_codeminion``). Every collaborator is injectable: the user session API, the live source, the shutdown
    event, the approval service of the step after a decision and the turn claim (blocking, by conversation id)."""

    def __init__(  # noqa: PLR0913  # collaborators injected explicitly
        self,
        user_sessions: Callable[[Request], CodeMinionUserSessions] = default_user_sessions,
        source: MinionFeedSource | None = None,
        shutdown: Callable[[], asyncio.Event] = live_runtime.shutdown,
        approvals: Callable[[], ApprovalService | None] = default_approvals,
        claim: Callable[[str], None] | None = None,
        track: Track | None = None,
    ) -> None:
        self._user_sessions = user_sessions
        self._source = source or MinionFeedSource()
        self._shutdown = shutdown
        self._approvals = approvals
        self._claim = claim if claim is not None else turn_claim.claim
        self._track = track or self._core_track
        self._tasks: set[asyncio.Task] = set()

    async def continue_after(self, outcome: DecideOutcome, context: DecisionContext) -> None:
        """The step after a CodeMinion decision completed its group on the decide route: start the decided
        approval's notice (``notify_decided``: the notice row, then the wake or resume) as a detached task and return
        at once, so the answer never waits for a resume.

        The conversation's turn is claimed first, in this call (never in the deciding transaction): during the
        CodeMinion's own turn that is a no-op; another source's live turn raises ``TurnRunning`` and no notice step
        starts (the route answers a ``turn_running`` line after the ack).

        Returns None: nothing streams here and the route marks its ack ``last`` (None is the protocol's "nothing
        streams" answer). The decision is already recorded, so no other failure here is raised: a missing core
        wiring, a failed lookup or a failed notice step is logged, and the reconcile pass recovers a lost notice. An
        item of another kind is not this sender's."""
        if outcome.item.requested_by.kind != MINION_DECISIONS:
            return
        await asyncio.to_thread(self._claim, context.conversation_id)
        try:
            service = self._approvals()
            if service is None:
                logger.warning("CodeMinion decision recorded without core wiring: no notice step started")
                return
            task = asyncio.create_task(service.notify_decided(outcome.item.item_id))
            self._tasks.add(task)
            task.add_done_callback(self._notice_done)
        except Exception as exc:  # noqa: BLE001 - the decision is recorded: the reconcile pass recovers the notice
            logger.warning(f"CodeMinion decision recorded but its notice step did not start: {type(exc).__name__}")

    async def drain(self, wait_s: float | None = None) -> int:
        """Wait for the tasks this sender holds (decision notice steps, and stop steps run without core wiring) and
        return how many are still pending. ``wait_s`` is one overall bound; nothing is cancelled when it passes
        (``cancel_pending`` ends those). Tasks started while draining are waited for too, within the same bound."""
        loop = asyncio.get_running_loop()
        deadline = None if wait_s is None else loop.time() + wait_s
        while self._tasks:
            remaining = None if deadline is None else max(0.0, deadline - loop.time())
            await asyncio.wait(list(self._tasks), timeout=remaining)
            if deadline is not None and loop.time() >= deadline:
                break
        return len(self._tasks)

    async def cancel_pending(self) -> None:
        """Cancel the tasks this sender still holds and await them. A cancelled notice step is recovered by the
        reconcile pass (``approval_notices``)."""
        while self._tasks:
            tasks = list(self._tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _notice_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(f"CodeMinion decision notice step failed: {type(exc).__name__}")

    async def send(self, message: TurnMessage) -> AsyncIterator[str]:
        if not feature.codeminions_enabled():
            raise ExtendedHTTPException(code=404, message="Not found")
        await asyncio.to_thread(self._refuse_file_parts, message)
        form = _form_surface(message)
        if form is None:
            if not message.text.strip():
                raise ExtendedHTTPException(code=422, message="Text must not be blank")
            if len(message.text.encode("utf-8")) > MAX_START_BYTES:
                raise ExtendedHTTPException(code=413, message=f"Text exceeds {MAX_START_BYTES} bytes")
        # The pre-delivery claim is the 409 gate. A first message claims again right after its session is inserted
        # (the core's session inserted slot, ``turn_claim.claim_after_insert``); a takeover between the two is logged.
        try:
            await asyncio.to_thread(self._claim, message.conversation_id)
        except TurnRunning as exc:
            raise ExtendedHTTPException(
                code=409, message=TURN_RUNNING_MSG, details={"reason": TURN_RUNNING_REASON}
            ) from exc
        turn = TurnSync(message.conversation_id, message.user.id)
        try:
            after = await self._deliver(self._user_sessions(message.request), message, form, turn)
        except CodeMinionsSessionError as exc:
            raise http_error(exc) from exc
        stream = self.frames(message, after)
        return self._pumped(stream, turn) if turn.active else stream

    @staticmethod
    def _refuse_file_parts(message: TurnMessage) -> None:
        """AC4, AC18: attachments and pending workspace file changes are accepted by a sandbox that takes files, and
        refused (422, the restart message, the text kept) by one that said hello without the file part. A sandbox not
        heard from yet is never refused. Reads the stored state only."""
        pending = has_pending_workspace_files(message.conversation_id, message.user.id)
        takes_files = sandbox_takes_files(message.conversation_id)
        supported = {PART_TEXT, _PART_FORM_ACTION, _PART_FORM_MODEL} | (
            {PART_FILE, PART_ATTACHMENTS} if takes_files else set()
        )
        refuse_unsupported(message, supported, carried={PART_FILE} if pending else set(), old_runtime=not takes_files)

    async def stop(self, conversation_id: str, user: User, request: Request) -> None:
        """The session stop of the conversation's session (``stop_reason = user``, ``after_step``); no session, one
        already stopped, failed or stopping, or a stop recorded for after a live step, is success. Other refusals are
        the user API's HTTP answer. The call is a tracked step awaited for at most the configured deadline; past it
        the answer is success and the step goes on."""
        if not feature.codeminions_enabled():
            return
        service = self._user_sessions(request)
        live = await asyncio.to_thread(service.live_in_chat, user, conversation_id)
        if live is None:
            return
        task = self._track(self._stop(service, user, live))
        task.add_done_callback(self._stop_done)
        done, _ = await asyncio.wait({task}, timeout=config.CODEMINIONS_CHAT_STOP_DEADLINE_S)
        if not done:
            logger.warning(
                f"CodeMinion stop of conversation {conversation_id} passed its deadline; it goes on in the background"
            )
            return
        task.result()

    @staticmethod
    async def _stop(service: CodeMinionUserSessions, user: User, session_id: str) -> None:
        try:
            await service.stop(user, session_id, after_step=True)
        except _STOP_DONE:
            return
        except CodeMinionsSessionError as exc:
            raise http_error(exc) from exc

    def _core_track(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task:
        """Run ``coro`` as a step of the core's ``SnapshotEngine`` (``track``: drained and cancelled at shutdown);
        without core wiring, as a task this sender holds."""
        core = core_wiring.current()
        if core is not None:
            return core.snapshots.track(coro)
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    @staticmethod
    def _stop_done(task: asyncio.Task) -> None:
        """Read the outcome of a stop step, so one that failed after its deadline is logged, never lost."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None and not isinstance(exc, ExtendedHTTPException):
            logger.warning(f"CodeMinion stop step failed: {type(exc).__name__}")

    @staticmethod
    async def _deliver(
        service: CodeMinionUserSessions, message: TurnMessage, form: str | None = None, turn: TurnSync | None = None
    ) -> int:
        """Deliver the message's content; the last event ordinal before it (0 for a new session). A session of another
        CodeMinion in the chat refuses it (422 ``other_codeminion``). An answer refused as ``QuestionClosed`` is retried
        once as a message: the question closed between the read and the send, so the text is sent as a message.

        ``form`` is the surface id of a question card's answer (``_form_surface``): it is the answer to that open
        question and nothing else: a card for a question that is not open (answered, slept, another one) or one that
        closes meanwhile is a 422 ``question_not_open``, never a free message, so a second click sends nothing."""
        user, content = message.user, _attached(MessageContent.of_text(message.text), message)
        turn = turn if turn is not None else TurnSync(message.conversation_id, message.user.id)
        if form is not None:
            return await MinionTurnSender._deliver_form(service, message, form, turn)
        found = await asyncio.to_thread(service.list, user, message.conversation_id)
        session: UserSessionView | None = found[0] if found else None
        if session is None:
            hold = await asyncio.to_thread(_has_files_to_send, message)
            started = await service.start(user, message.assistant.id, content, message.conversation_id, hold=hold)
            await turn.bind(
                SessionFileOps(service, user, started.id), resumed=False, cursor=0, user=user
            )  # new sandbox
            await asyncio.to_thread(_register_attachments, message)
            # Files put into Browse Files before this first message were never in a sandbox: they are queued too.
            await asyncio.to_thread(_queue_local_files, message)
            # The workspace's pending files go to the new sandbox once it exists (CR-013). The start already carries the
            # task, so what the delivery reports is shown as the turn's notices, not in the start message.
            delivered = await MinionTurnSender._deliver_first_files(service, user, started.id, message, turn, hold)
            turn.add_notices(notes_of(delivered))
            return 0
        if session.assistant_id != message.assistant.id:
            raise ExtendedHTTPException(code=422, message=OTHER_CODEMINION_MSG, details={"reason": "other_codeminion"})
        # The turn's sync-in is bound before any delivery; a session asleep before this turn is resumed by it, and its
        # snapshot is applied before the delivery so the first message already sees the restored files (AC14).
        await turn.bind(SessionFileOps(service, user, session.id), resumed=_was_asleep(session), user=user)
        await turn.settle_resume()
        await asyncio.to_thread(_register_attachments, message)
        if session.state == SessionState.STOPPED:
            # The stopped session takes the pending files before the message goes on, as every other branch does (AC5)
            content = await deliver_before_message(
                service, user, session.id, message.conversation_id, message.text, turn=turn
            )
            await service.continue_(user, session.id, _attached(content, message))
        elif session.open_question_id is not None:
            content = await deliver_before_message(
                service, user, session.id, message.conversation_id, message.text, turn=turn
            )
            try:
                await service.answer(user, session.id, session.open_question_id, content.text)
            except QuestionClosed:
                await service.message(user, session.id, _attached(content, message))
        elif session.asleep_question_id is not None:
            content = await deliver_before_message(
                service, user, session.id, message.conversation_id, message.text, turn=turn
            )
            try:  # the only QuestionClosed that escapes is "this question is being answered already"
                await service.answer_after_sleep(user, session.id, session.asleep_question_id, content.text, content)
            except QuestionClosed as exc:
                raise _question_not_open() from exc
        else:
            content = await deliver_before_message(
                service, user, session.id, message.conversation_id, message.text, turn=turn
            )
            await service.message(user, session.id, _attached(content, message))
        return session.last_seq

    @staticmethod
    async def _deliver_first_files(  # noqa: PLR0913
        service: CodeMinionUserSessions,
        user: User,
        session_id: str,
        message: TurnMessage,
        turn: TurnSync,
        hold: bool,
    ) -> MessageContent:
        """The files of a new session's first message. A session started to take files first holds its task until the
        sandbox has said hello; the files are put then, and the task is released with their paths named in it, so the
        minion starts with the files in the folder and knows where they are. A sandbox that is not ready in time takes
        the task as it is: the files stay pending, are named in a notice and go with the next message."""
        if not hold:
            return await deliver_before_message(
                service, user, session_id, message.conversation_id, message.text, turn=turn
            )
        delivered = MessageContent.of_text(message.text)
        task: str | None = None
        try:
            if await service.wait_accepting(session_id):
                delivered = await deliver_before_message(
                    service, user, session_id, message.conversation_id, message.text, turn=turn
                )
                task = _task_with_notes(message.text, delivered)
            else:
                logger.info("CodeMinion session was not ready for the first files; the task goes without them")
                turn.add_notices(["The sandbox was not ready for your files yet: they are sent with your next message"])
        finally:
            await service.release_first_task(session_id, task)
        return delivered

    @staticmethod
    async def _deliver_form(
        service: CodeMinionUserSessions, message: TurnMessage, surface_id: str, turn: TurnSync | None = None
    ) -> int:
        found = await asyncio.to_thread(service.list, message.user, message.conversation_id)
        if not found:
            raise _question_not_open()
        session: UserSessionView = found[0]
        if session.assistant_id != message.assistant.id:
            raise ExtendedHTTPException(code=422, message=OTHER_CODEMINION_MSG, details={"reason": "other_codeminion"})
        if turn is not None:
            await turn.bind(SessionFileOps(service, message.user, session.id), resumed=_was_asleep(session))
        question_id = session.open_question_id
        shown = _form_display(message.text, message.chat.a2ui_data_model)
        asked = session.asleep_question_id
        if question_id is None and (asked is not None or session.state == SessionState.SUSPENDED):
            await MinionTurnSender._deliver_form_after_sleep(service, message, session, asked, shown, surface_id, turn)
            return session.last_seq
        if question_id is None or surface_id not in (question_id, f"{_AGENT_SURFACE_PREFIX}{question_id}"):
            raise _question_not_open()
        # The workspace's pending files go to the sandbox before the answer, which names them (CR-012): an answer is a
        # string, so the delivery's notes are carried in its text.
        content = await deliver_before_message(
            service, message.user, session.id, message.conversation_id, shown, turn=turn
        )
        try:
            await service.answer(message.user, session.id, question_id, content.text)
        except QuestionClosed as exc:
            raise _question_not_open() from exc
        return session.last_seq

    @staticmethod
    async def _deliver_form_after_sleep(  # noqa: PLR0913
        service: CodeMinionUserSessions,
        message: TurnMessage,
        session: UserSessionView,
        asked: str | None,
        shown: str,
        surface_id: str,
        turn: TurnSync | None = None,
    ) -> None:
        """Question, sleep, answer: the host is gone, the journal still shows the question. The answer wakes the
        session and goes to the question when the host asks it again; else it goes as a message."""
        chat = message.chat
        if asked is not None and surface_id not in (asked, f"{_AGENT_SURFACE_PREFIX}{asked}"):
            raise _question_not_open()
        told = materialize_a2ui_action_text(shown, chat.a2ui_action or {}, chat.a2ui_data_model)
        # The workspace's pending files go to the sandbox before the answer or message that wakes it (AC5).
        delivered = await deliver_before_message(
            service, message.user, session.id, message.conversation_id, told, turn=turn
        )
        content = delivered.shown_as(shown, {"a2ui_action": chat.a2ui_action, "a2ui_data_model": chat.a2ui_data_model})
        if asked is None:
            await service.message(message.user, session.id, content)
            return
        try:
            await service.answer_after_sleep(message.user, session.id, asked, shown, content)
        except QuestionClosed as exc:  # being answered already: a second click sends nothing
            raise _question_not_open() from exc

    @staticmethod
    async def _pumped(lines: AsyncIterator[str], turn: TurnSync) -> AsyncIterator[str]:
        """The turn's stream with its sync-in pump: the sandbox events the turn has not read are applied before each
        line, so the stream and the workspace move together. A failed drain is logged and the stream goes on; the
        turn's partial assemblies are dropped when the stream ends, however it ends. The sync-in's notes (a skipped
        file names its limit, a refused change its file) go to the user as thought lines before the line that follows
        them, and the last ones after the final read (AC15)."""
        closed = False
        try:
            async for line in lines:
                try:
                    await turn.drain()
                except Exception as exc:  # noqa: BLE001 - the chat stream never fails for a file sync
                    logger.warning(f"Workspace sync-in drain failed: {type(exc).__name__}")
                for notice in turn.take_notices():
                    yield _notice_line(notice)
                yield line
            turn.close()
            closed = True
            for notice in turn.take_notices():
                yield _notice_line(notice)
        finally:
            if not closed:
                turn.close()

    async def frames(self, message: TurnMessage, after: int) -> AsyncIterator[str]:
        """The turn's frames after ordinal ``after`` as NDJSON lines, until the turn ends or pauses: the shared
        ``follow_turn`` with the CodeMinion's ending kinds (the assistant stream uses the same helper)."""
        feed = FeedService(sources=lambda: {MINION_SOURCE: self._source}, decisions=NoDecisions)
        cursor = FeedCursor(positions={MINION_SOURCE: after})
        rule = turn_end_rule(MINION_SOURCE, TURN_ENDING_KINDS)
        async for line in follow_turn(
            feed, _Conversation(message.conversation_id), message.user, cursor, rule, self._shutdown
        ):
            yield line
