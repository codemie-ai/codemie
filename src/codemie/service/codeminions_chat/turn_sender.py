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

A message may carry text and a model (``llm_model``, EPMCDME-19144); every other part the client set (history saving
off, a version, an A2UI action, ...) is refused (``refuse_unsupported``, 422 ``unsupported`` with the parts), never
dropped (AR-10).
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
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from codemie.chains.base import ThoughtAuthorType
from codemie.configs import config
from codemie.configs.logger import logger
from codemie.core.exceptions import ExtendedHTTPException, ModelNotWhitelistedException, NoDefaultModelException
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.models.codeminions import SessionState
from codemie.service.codeminions import feature, wiring as core_wiring
from codemie.service.codeminions.channel.content import MessageContent
from codemie.service.codeminions.event_kinds import AGENT_QUESTION, AGENT_TURN_END, APPROVAL_REQUESTED, MESSAGE_REFUSED
from codemie.service.codeminions.sessions.errors import CodeMinionsSessionError
from codemie.service.codeminions.sessions.refusals import (
    AlreadyStopping,
    Failed,
    QuestionClosed,
    QuestionUnknown,
    StopRequested,
    Stopped,
)
from codemie.service.codeminions.sessions.service import MAX_START_BYTES
from codemie.service.codeminions.sessions.user_kinds import LIMIT_REASON
from codemie.service.codeminions_chat.feed_minion_decisions import MINION_DECISIONS
from codemie.service.codeminions_chat.feed_minion_source import MINION_SOURCE, MinionFeedSource
from codemie.service.codeminions_chat.history_pairs import ConversationLockPort
from codemie.service.codeminions_chat.http_errors import http_error
from codemie.service.codeminions_chat import turn_claim
from codemie.service.codeminions_chat import model_pick
from codemie.service.codeminions_chat.model_pick import ModelReport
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
    PART_MODEL,
    PART_TEXT,
    TurnMessage,
    message_parts,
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


_NOT_READ: Any = object()  # `_deliver`'s session when the caller has not read it


@dataclass(frozen=True)
class _Pick:
    """The model a send names or the chat stores, resolved strictly: ``model`` is its canonical id, ``explicit`` that
    this send named it (a stored pick is re-checked on every send but not written again), ``stored`` the chat's
    stored pick before this send (None for none)."""

    model: str
    explicit: bool
    stored: str | None


@dataclass
class _PickSlot:
    """Captures the model pick resolved inside a deferred fallback once that fallback actually runs."""

    pick: _Pick | None = None


def default_user_sessions(request: Request) -> CodeMinionUserSessions:
    """The process's user session API on the runtime the lifespan stored on the application."""
    runtime = getattr(request.app.state, "codeminions", None)
    return chat_for(core_wiring.wiring_for(runtime)).user_sessions()


def default_approvals() -> ApprovalService | None:
    """The process's approval service; None when the CodeMinions core is not wired."""
    core = core_wiring.current()
    return core.approval_service() if core is not None else None


def default_conversation_lock() -> ConversationLockPort | None:
    """The history writers' conversation lock of the process's core wiring; None when it is not wired."""
    core = core_wiring.current()
    return chat_for(core).conversation_lock() if core is not None else None


_PART_FORM_ACTION = "a2ui_action"
_PART_FORM_MODEL = "a2ui_data_model"
_NOTICE_AUTHOR = "CodeMinion"  # the author of the sync-in notes the stream shows
_ANSWER_EVENT = "answer"
_AGENT_SURFACE_PREFIX = "agent:"  # the card of a question id with a reserved prefix is shown under this prefix


def _surface_questions(surface_id: str) -> set[str]:
    """The question ids a card's surface id can name: the id itself, and without the reserved ``agent:`` prefix (one
    id when it has none)."""
    return {surface_id, surface_id.removeprefix(_AGENT_SURFACE_PREFIX)}


_FORM_MAX_BYTES = 20_000


def _model_not_allowed(name: str) -> ExtendedHTTPException:
    return ExtendedHTTPException(
        code=422,
        message=f"The model {name} is not available for this chat",
        details={"reason": "model_not_allowed", "model": name},
    )


def _with_options(content: MessageContent, options: dict) -> MessageContent:
    return content.with_options(options) if options else content


PENDING_ANSWER_NOTICE = "Your answer is saved and goes to the session when you continue it"
NOT_KEPT_NOTICE = "An answer is already saved, so this message was not kept: send it again once the session continues"


def _limit_question(session: UserSessionView) -> str | None:
    """The question a session stopped by a limit still waits on (open, or asleep before the stop), else None."""
    if session.stop_reason != LIMIT_REASON:
        return None
    return session.open_question_id or session.asleep_question_id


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


def _answers(session: UserSessionView | None, message: TurnMessage) -> bool:
    """Whether the send is the answer to a question of the chat's session of this assistant that is open or asleep."""
    return (
        session is not None
        and session.assistant_id == message.assistant.id
        and session.state != SessionState.STOPPED
        and (session.open_question_id is not None or session.asleep_question_id is not None)
    )


def _check_text(text: str) -> None:
    """A message is not blank (422) and not above ``MAX_START_BYTES`` (413)."""
    if not text.strip():
        raise ExtendedHTTPException(code=422, message="Text must not be blank")
    if len(text.encode("utf-8")) > MAX_START_BYTES:
        raise ExtendedHTTPException(code=413, message=f"Text exceeds {MAX_START_BYTES} bytes")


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
        except Exception as exc:  # noqa: BLE001  # the decision is recorded: the reconcile pass recovers the notice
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
        if not await feature.codeminions_enabled_fresh_async():
            raise ExtendedHTTPException(code=404, message="Not found")
        await asyncio.to_thread(self._refuse_file_parts, message)
        form = _form_surface(message)
        service = self._user_sessions(message.request)
        # The session is read once, before the claim, to tell an answer from a message: an answer to a pending
        # question runs no model pick (a revoked stored pick must not refuse it), a message does.
        session = None if form is not None else await self._current_session(service, message)
        pick = None if form is not None or _answers(session, message) else await self._pick_of(message)
        if form is None:
            _check_text(message.text)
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
            after, used_pick = await self._deliver(service, message, form, turn, pick, session)
        except CodeMinionsSessionError as exc:
            raise http_error(exc) from exc
        if used_pick is not None and used_pick.explicit:
            # Written on every explicit pick after delivery (even when it matches the pre-delivery stored value, so an
            # overlapping send from another tab cannot leave the earlier pick behind).
            await asyncio.to_thread(Conversation.write_llm_model, message.conversation_id, used_pick.model)
        stream = self.frames(message, after)
        return self._pumped(stream, turn) if turn.active else stream

    @staticmethod
    async def _current_session(service: CodeMinionUserSessions, message: TurnMessage) -> UserSessionView | None:
        found = await asyncio.to_thread(service.list, message.user, message.conversation_id)
        return found[0] if found else None

    async def _pick_of(self, message: TurnMessage) -> _Pick:
        return await asyncio.to_thread(self._pick_model, message)  # 422 model_not_allowed, before any claim

    @staticmethod
    def _pick_model(message: TurnMessage) -> _Pick:
        """The model of this send: the one the request names, else the chat's stored pick, else the assistant's own
        through the user's override and the project's policy. It is resolved strictly (the user's override, then the
        project's policy, then the platform's availability) and never substituted: a model that is unknown, disabled,
        not allowed or resolved to another one, or a default the project's policy refuses, is 422
        ``model_not_allowed``."""
        from codemie.service.assistant_service import AssistantService  # noqa: PLC0415  # heavy, lazy

        chat = message.chat
        requested = chat.llm_model if PART_MODEL in message_parts(chat) else None
        stored = Conversation.read_llm_model(message.conversation_id)
        name = requested or stored
        if not name:
            try:
                resolved = AssistantService.resolve_default_model(message.assistant, message.user)
            except (ModelNotWhitelistedException, NoDefaultModelException) as exc:
                raise _model_not_allowed(getattr(message.assistant, "llm_model_type", None) or "") from exc
            return _Pick(model=resolved, explicit=False, stored=stored)
        resolved = AssistantService.resolve_requested_model(message.assistant, name, message.user)
        if resolved is None:
            raise _model_not_allowed(name)
        return _Pick(model=resolved, explicit=requested is not None, stored=stored)

    @staticmethod
    def _deferred_message(
        message: TurnMessage, content: MessageContent, slot: _PickSlot | None = None
    ) -> Callable[[], Awaitable[MessageContent]]:
        """The fallback of an answer to a slept question: built only when the answer becomes a new message, which picks
        its model as every message does (``_pick_model``: a revoked one is the 422 ``model_not_allowed``). When
        ``slot`` is given, records the resolved pick so the sender persists an explicit choice after delivery."""

        async def build() -> MessageContent:
            pick = await asyncio.to_thread(MinionTurnSender._pick_model, message)
            if slot is not None:
                slot.pick = pick
            return _with_options(content, MinionTurnSender._model_options(pick))

        return build

    @staticmethod
    def _model_options(pick: _Pick) -> dict[str, str]:
        """The ``options`` a message or continue carries: ``{"model": ...}``, on every send. An answer carries none."""
        return {"model": pick.model}

    @staticmethod
    def _refuse_file_parts(message: TurnMessage) -> None:
        """AC4, AC18: attachments and pending workspace file changes are accepted by a sandbox that takes files, and
        refused (422, the restart message, the text kept) by one that said hello without the file part. A sandbox not
        heard from yet is never refused. Reads the stored state only."""
        pending = has_pending_workspace_files(message.conversation_id, message.user.id)
        takes_files = sandbox_takes_files(message.conversation_id)
        supported = {PART_TEXT, PART_MODEL, _PART_FORM_ACTION, _PART_FORM_MODEL} | (
            {PART_FILE, PART_ATTACHMENTS} if takes_files else set()
        )
        refuse_unsupported(message, supported, carried={PART_FILE} if pending else set(), old_runtime=not takes_files)

    async def stop(self, conversation_id: str, user: User, request: Request) -> None:
        """The session stop of the conversation's session (``stop_reason = user``, ``after_step``); no session, one
        already stopped, failed or stopping, or a stop recorded for after a live step, is success. Other refusals are
        the user API's HTTP answer. The call is a tracked step awaited for at most the configured deadline; past it
        the answer is success and the step goes on."""
        if not await feature.codeminions_enabled_fresh_async():
            return
        service = self._user_sessions(request)
        live = await asyncio.to_thread(service.live_in_chat, user, conversation_id)
        if live is None:
            return
        await self._run_bounded(conversation_id, "stop", self._stop(service, user, live))

    async def interrupt(self, conversation_id: str, user: User, request: Request) -> None:
        """Turn-only interrupt of the conversation's live session (unrecorded ``session.interrupt`` with
        ``stop_background=False``): cancels only the active foreground reply while keeping the sandbox and running
        background tasks/monitors alive. No live session, feature off, or an already-stopped session is a no-op."""
        if not await feature.codeminions_enabled_fresh_async():
            return
        service = self._user_sessions(request)
        live = await asyncio.to_thread(service.live_in_chat, user, conversation_id)
        if live is None:
            return
        await self._run_bounded(conversation_id, "interrupt", self._interrupt(service, live))

    async def _run_bounded(self, conversation_id: str, action: str, coro: Coroutine[Any, Any, Any]) -> None:
        task = self._track(coro)
        task.add_done_callback(self._stop_done)
        done, _ = await asyncio.wait({task}, timeout=config.CODEMINIONS_CHAT_STOP_DEADLINE_S)
        if not done:
            logger.warning(
                f"CodeMinion {action} of conversation {conversation_id} passed its deadline; "
                "it goes on in the background"
            )
            return
        task.result()

    @staticmethod
    def effective_model(assistant: Any, stored: str | None, user: Any) -> ModelReport:
        """The model the next turn of the chat would use (``ConversationResponse.effective_model``)."""
        return model_pick.effective_model(assistant, stored, user)

    @staticmethod
    async def _stop(service: CodeMinionUserSessions, user: User, session_id: str) -> None:
        try:
            await service.stop(user, session_id, after_step=True)
        except _STOP_DONE:
            return
        except CodeMinionsSessionError as exc:
            raise http_error(exc) from exc

    @staticmethod
    async def _interrupt(service: CodeMinionUserSessions, session_id: str) -> None:
        try:
            await service.send_interrupt(session_id)
        except _STOP_DONE:
            return
        except CodeMinionsSessionError as exc:
            raise http_error(exc) from exc
        except RuntimeError as exc:
            logger.warning(f"CodeMinion interrupt skipped for session {session_id}: {exc}")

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
    async def _deliver(  # noqa: PLR0913  # the session was read once before the claim, with the pick
        service: CodeMinionUserSessions,
        message: TurnMessage,
        form: str | None,
        turn: TurnSync,
        pick: _Pick | None,
        session: UserSessionView | None | object = _NOT_READ,
    ) -> tuple[int, _Pick | None]:
        """Deliver the message's content; returns ``(after_ordinal, used_pick)`` where ``after_ordinal`` is the last
        event ordinal before delivery (0 for a new session) and ``used_pick`` is the pick actually used for a new turn
        (None when delivered as an answer to an open/slept question). A session of another CodeMinion in the chat
        refuses it (422 ``other_codeminion``). An answer refused as ``QuestionClosed`` is retried once as a message:
        the question closed between the read and the send, so the text is sent as a message.

        ``form`` is the surface id of a question card's answer (``_form_surface``): it is the answer to that open
        question and nothing else: a card for a question that is not open (answered, slept, another one) or one that
        closes meanwhile is a 422 ``question_not_open``, never a free message, so a second click sends nothing."""
        user = message.user
        if form is not None:
            return await MinionTurnSender._deliver_form(service, message, form, turn)
        if session is _NOT_READ:  # a caller that did not read the session before (it then ran the pick as well)
            session = await MinionTurnSender._current_session(service, message)
        if session is None:
            return await MinionTurnSender._start_first(service, message, turn, pick)
        if session.assistant_id != message.assistant.id:
            raise ExtendedHTTPException(code=422, message=OTHER_CODEMINION_MSG, details={"reason": "other_codeminion"})
        epoch = await service.input_epoch(session.id)  # the input's Clear epoch: before any wake, file or wait
        answering = _answers(session, message)
        # An answer is a string: it carries no option and ran no pick (a message does both).
        options = {}
        used_pick: _Pick | None = None
        if not answering:
            pick = pick or await asyncio.to_thread(MinionTurnSender._pick_model, message)
            options = MinionTurnSender._model_options(pick)
            used_pick = pick
        # The turn's sync-in is bound before any delivery; a session asleep before this turn is resumed by it, and its
        # snapshot is applied before the delivery so the first message already sees the restored files (AC14).
        await turn.bind(SessionFileOps(service, user, session.id), resumed=_was_asleep(session), user=user)
        await turn.settle_resume()
        await asyncio.to_thread(_register_attachments, message)
        if session.state == SessionState.STOPPED:
            await MinionTurnSender._deliver_stopped(service, session, message, turn, epoch, options)
        elif session.open_question_id is not None:
            used_pick = await MinionTurnSender._deliver_open_question(service, session, message, turn, epoch, pick)
        elif session.asleep_question_id is not None:
            used_pick = await MinionTurnSender._deliver_asleep_question(service, session, message, turn, epoch)
        else:
            content = await deliver_before_message(
                service, user, session.id, message.conversation_id, message.text, turn=turn
            )
            await service.message(user, session.id, _with_options(_attached(content, message), options), epoch=epoch)
        return session.last_seq, used_pick

    @staticmethod
    async def _start_first(
        service: CodeMinionUserSessions, message: TurnMessage, turn: TurnSync, pick: _Pick | None
    ) -> tuple[int, _Pick]:
        """The first message of a chat: the session is started with it; the last event ordinal before it (0) and the
        pick used."""
        user = message.user
        content = _attached(MessageContent.of_text(message.text), message)
        if pick is None:  # the session went away since it was read: this is a first message
            pick = await asyncio.to_thread(MinionTurnSender._pick_model, message)
        hold = await asyncio.to_thread(_has_files_to_send, message)
        started = await service.start(
            user,
            message.assistant.id,
            content,
            message.conversation_id,
            hold=hold,
            model=pick.model,
        )
        await turn.bind(SessionFileOps(service, user, started.id), resumed=False, cursor=0, user=user)  # new sandbox
        await asyncio.to_thread(_register_attachments, message)
        # Files put into Browse Files before this first message were never in a sandbox: they are queued too.
        await asyncio.to_thread(_queue_local_files, message)
        # The workspace's pending files go to the new sandbox once it exists (CR-013). The start already carries the
        # task, so what the delivery reports is shown as the turn's notices, not in the start message.
        delivered = await MinionTurnSender._deliver_first_files(service, user, started.id, message, turn, hold)
        turn.add_notices(notes_of(delivered))
        return 0, pick

    @staticmethod
    async def _deliver_stopped(  # noqa: PLR0913  # session, message, turn sync, Clear epoch and model options
        service: CodeMinionUserSessions,
        session: UserSessionView,
        message: TurnMessage,
        turn: TurnSync,
        epoch: int,
        options: dict,
    ) -> None:
        if _limit_question(session) is not None:
            await MinionTurnSender._answer_limit_stopped(service, message.user, session, message, turn, epoch, options)
            return
        await MinionTurnSender._continue_stopped(service, message.user, session, message, turn, epoch, options)

    @staticmethod
    async def _deliver_open_question(  # noqa: PLR0913  # session, message, turn sync, Clear epoch and fallback pick
        service: CodeMinionUserSessions,
        session: UserSessionView,
        message: TurnMessage,
        turn: TurnSync,
        epoch: int,
        pick: _Pick | None,
    ) -> _Pick | None:
        user = message.user
        content = await deliver_before_message(
            service, user, session.id, message.conversation_id, message.text, turn=turn
        )
        try:
            await service.answer(user, session.id, session.open_question_id, content.text, epoch=epoch)
        except QuestionClosed:  # the text goes as a message, which carries the option
            used_pick = pick or await asyncio.to_thread(MinionTurnSender._pick_model, message)
            fallback = _with_options(_attached(content, message), MinionTurnSender._model_options(used_pick))
            await service.message(user, session.id, fallback, epoch=epoch)
            return used_pick
        return None

    @staticmethod
    async def _deliver_asleep_question(
        service: CodeMinionUserSessions,
        session: UserSessionView,
        message: TurnMessage,
        turn: TurnSync,
        epoch: int,
    ) -> _Pick | None:
        user = message.user
        content = await deliver_before_message(
            service, user, session.id, message.conversation_id, message.text, turn=turn
        )
        slot = _PickSlot()
        try:  # the only QuestionClosed that escapes is "this question is being answered already"
            await service.answer_after_sleep(
                user,
                session.id,
                session.asleep_question_id,
                content.text,
                MinionTurnSender._deferred_message(message, _attached(content, message), slot),
                epoch=epoch,
            )
        except QuestionClosed as exc:
            raise _question_not_open() from exc
        return slot.pick

    @staticmethod
    async def _continue_stopped(  # noqa: PLR0913  # session, message, turn sync, Clear epoch and model options
        service: CodeMinionUserSessions,
        user: User,
        session: UserSessionView,
        message: TurnMessage,
        turn: TurnSync,
        epoch: int,
        options: dict,
    ) -> None:
        """The stopped session takes the pending files before the message goes on, as every other branch does (AC5)."""
        content = await deliver_before_message(
            service, user, session.id, message.conversation_id, message.text, turn=turn
        )
        await service.continue_(user, session.id, _with_options(_attached(content, message), options), epoch=epoch)

    @staticmethod
    async def _answer_limit_stopped(  # noqa: PLR0913  # session, message, turn sync, Clear epoch and model options
        service: CodeMinionUserSessions,
        user: User,
        session: UserSessionView,
        message: TurnMessage,
        turn: TurnSync | None,
        epoch: int,
        options: dict,
    ) -> None:
        """The message to a limit-stopped session that holds a question. While the limit refuses a turn it is kept as
        the answer (AC7, AC9) with its attachment names; a message sent after an answer was already kept does not
        overwrite it: the notice says it was not kept. Once the limit allows a turn the session is continued, which
        restores the sandbox without replaying the kept answer; the pending files are put into it, and only then is
        the answer replayed (its put rows precede the answer row in the outbox, so the files are there when the
        agent reads it). A message that was not kept goes on as an ordinary turn."""
        refused = await service.limit_refuses(user, session.id)
        kept = bool(session.answer_saved)
        if refused:
            if not kept:
                await MinionTurnSender._keep_answer(service, user, session, message.text, turn, message.chat.file_names)
            elif turn is not None:
                turn.add_notices([NOT_KEPT_NOTICE])
            return
        if not kept:
            await MinionTurnSender._keep_answer(service, user, session, message.text, None, message.chat.file_names)
        await service.continue_(user, session.id, epoch=epoch, apply_answers=False)
        content = await deliver_before_message(
            service, user, session.id, message.conversation_id, message.text, turn=turn
        )
        await service.apply_pending_answers(user, session.id)
        if kept:
            await service.message(user, session.id, _with_options(_attached(content, message), options), epoch=epoch)

    @staticmethod
    async def _keep_answer(  # noqa: PLR0913  # the session, the answer, its files and the turn that shows the notice
        service: CodeMinionUserSessions,
        user: User,
        session: UserSessionView,
        text: str,
        turn: TurnSync | None,
        file_names: Sequence[str] | None = None,
    ) -> None:
        """The answer to the question a ``limit``-stopped session waits on is kept, not delivered: no sandbox starts
        and the session gets it when the user continues it (AC9). A question that is not open any more is a 422."""
        try:
            stored = await service.store_pending_answer(
                user, session.id, _limit_question(session) or "", text, list(file_names or [])
            )
        except (QuestionClosed, QuestionUnknown) as exc:
            raise _question_not_open() from exc
        if stored is False:  # the kept answer was already applied: the question is answered
            raise _question_not_open()
        if turn is not None:
            turn.add_notices([PENDING_ANSWER_NOTICE])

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
        service: CodeMinionUserSessions,
        message: TurnMessage,
        surface_id: str,
        turn: TurnSync | None = None,
    ) -> tuple[int, _Pick | None]:
        found = await asyncio.to_thread(service.list, message.user, message.conversation_id)
        if not found:
            raise _question_not_open()
        session: UserSessionView = found[0]
        epoch = await service.input_epoch(session.id)  # the input's Clear epoch: before any wake, file or wait
        if session.assistant_id != message.assistant.id:
            raise ExtendedHTTPException(code=422, message=OTHER_CODEMINION_MSG, details={"reason": "other_codeminion"})
        if turn is not None:
            await turn.bind(SessionFileOps(service, message.user, session.id), resumed=_was_asleep(session))
        for named in _surface_questions(surface_id):  # a question a Clear closed: stale, whatever else is open
            await service.refuse_stale(session.id, named)
        question_id = session.open_question_id
        shown = _form_display(message.text, message.chat.a2ui_data_model)
        asked = session.asleep_question_id
        if session.state == SessionState.STOPPED and _limit_question(session) is not None:
            waited = _limit_question(session)
            if surface_id not in (waited, f"{_AGENT_SURFACE_PREFIX}{waited}"):
                raise _question_not_open()
            await MinionTurnSender._keep_answer(service, message.user, session, shown, turn)
            return session.last_seq
        if question_id is None and (asked is not None or session.state == SessionState.SUSPENDED):
            used_pick = await MinionTurnSender._deliver_form_after_sleep(
                service, message, session, shown, surface_id, turn, epoch
            )
            return session.last_seq, used_pick
        if question_id is None or surface_id not in (question_id, f"{_AGENT_SURFACE_PREFIX}{question_id}"):
            raise _question_not_open()
        # The workspace's pending files go to the sandbox before the answer, which names them (CR-012): an answer is a
        # string, so the delivery's notes are carried in its text.
        content = await deliver_before_message(
            service, message.user, session.id, message.conversation_id, shown, turn=turn
        )
        try:
            await service.answer(message.user, session.id, question_id, content.text, epoch=epoch)
        except QuestionClosed as exc:
            raise _question_not_open() from exc
        return session.last_seq, None

    @staticmethod
    async def _deliver_form_after_sleep(  # noqa: PLR0913
        service: CodeMinionUserSessions,
        message: TurnMessage,
        session: UserSessionView,
        shown: str,
        surface_id: str,
        turn: TurnSync | None = None,
        epoch: int | None = None,
    ) -> _Pick | None:
        """Question, sleep, answer: the host is gone, the journal still shows the question. The answer wakes the
        session and goes to the question when the host asks it again; else it goes as a message."""
        chat = message.chat
        asked = session.asleep_question_id
        if asked is not None and surface_id not in (asked, f"{_AGENT_SURFACE_PREFIX}{asked}"):
            raise _question_not_open()
        told = materialize_a2ui_action_text(shown, chat.a2ui_action or {}, chat.a2ui_data_model)
        # The workspace's pending files go to the sandbox before the answer or message that wakes it (AC5).
        delivered = await deliver_before_message(
            service, message.user, session.id, message.conversation_id, told, turn=turn
        )
        content = delivered.shown_as(shown, {"a2ui_action": chat.a2ui_action, "a2ui_data_model": chat.a2ui_data_model})
        if asked is None:
            pick = await asyncio.to_thread(MinionTurnSender._pick_model, message)
            await service.message(
                message.user,
                session.id,
                _with_options(content, MinionTurnSender._model_options(pick)),
                epoch=epoch,
            )
            return pick
        slot = _PickSlot()
        try:
            await service.answer_after_sleep(
                message.user,
                session.id,
                asked,
                shown,
                MinionTurnSender._deferred_message(message, content, slot),
                epoch=epoch,
            )
        except QuestionClosed as exc:  # being answered already: a second click sends nothing
            raise _question_not_open() from exc
        return slot.pick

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
                except Exception as exc:  # noqa: BLE001  # the chat stream never fails for a file sync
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
