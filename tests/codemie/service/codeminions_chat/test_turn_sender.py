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

"""The CodeMinion turn sender: which delivery a session gets, its refusals (an unsupported message part among them),
the turn's frames as NDJSON lines with the same ``frame_id`` as on the conversation event stream, and where the turn's
stream ends."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from codemie.chains.base import StreamedGenerationResult
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.tool_call_pending import ToolCallPendingEvent
from codemie.core.models import AssistantChatRequest
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.routers.conversation import events as events_router
from codemie.rest_api.security.user import User
from codemie.service.codeminions.channel.content import FilePart, MessageContent, TextPart
from codemie.rest_api.models.codeminions import CodeMinionsSession, SessionState
from codemie.service.codeminions.sessions.events import append_llm_refused
from codemie.service.codeminions.sessions.refusals import StaleAfterReset
from codemie.service.codeminions.sessions.user_kinds import AgentContext
from codemie.configs import config
from codemie.service.codeminions.sessions.refusals import (
    AlreadyStopping,
    Busy,
    QuestionClosed,
    RetentionOver,
    Stopped,
    StopRequested,
)
from codemie.service.codeminions.sessions.snapshots import SnapshotEngine
from codemie.service.codeminions.sessions.service import MAX_START_BYTES
from codemie.service.codeminions_chat import turn_claim, turn_sender as sender_module
from codemie.service.codeminions_chat.feed_minion_decisions import MINION_DECISIONS
from codemie.service.codeminions_chat.feed_minion_source import minion_state
from codemie.service.codeminions_chat.turn_sender import MinionTurnSender, _Pick
from codemie.service.codeminions_chat.workspace_sync import TurnSync
from codemie.service.conversation import feed_service as feed_service_module
from codemie.service.conversation.feed_service import KEEP_ALIVE_LINE
from codemie.service.codeminions_chat.user_sessions import UserSessionView, session_views
from codemie.service.conversation import decisions, feed_sources
from codemie.service.live_wake import hub as live_hub
from codemie.service.conversation.feed_cursor import FeedCursor
from codemie.service.conversation.feed_sources import SourcePage, SourceState, TurnFramesItem
from codemie.service.conversation.decisions import (
    DecideOutcome,
    DecisionContext,
    PendingDecision,
    RequestedBy,
)
from codemie.repository.agent_workspace_repository import AgentWorkspaceRepository
from codemie.service.conversation import turn_senders, turns
from codemie.service.conversation.turn_senders import TurnMessage
from codemie.service.conversation.turns import TurnRunning
from tests.codemie.service.codeminions.sessions import test_messages_user as stored

engine = stored.engine
events = stored.events
sessions = stored.sessions
sid = stored.sid

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def no_sandbox_workspace(monkeypatch):
    """No conversation has a sandbox file workspace here: the sender's turn is not bound to one, so the stream is the
    frames as before. The workspace sync and its turn pump have their own tests (test_turn_sync, test_workspace_*)."""
    monkeypatch.setattr(AgentWorkspaceRepository, "get_by_conversation_for_user", lambda self, *_: None)
    # and a turn does not create one either (the sync-in's first-message workspace, AC2)
    monkeypatch.setattr(
        "codemie.service.agent_workspace_service.AgentWorkspaceService.get_or_create_workspace_for_conversation",
        lambda self, *_: None,
    )


USER = User(id="u-1", username="u1", name="U1")
ASSISTANT = SimpleNamespace(id="a-minion", type="CodeMinion")


def _view(**changes) -> UserSessionView:
    now = datetime.now(UTC)
    fields = {
        "id": "s-1",
        "assistant_id": "a-minion",
        "conversation_id": "c-1",
        "project": "p",
        "status": "idle",
        "state": "idle",
        "phase": "work",
        "created_at": now,
        "updated_at": now,
        "status_since": now,
        "failure": None,
        "stop_reason": None,
        "continue_until": None,
        "unpushed_work_notice": False,
        "recovered_from": None,
        "pending_approvals": 0,
        "open_question_id": None,
        "last_seq": 12,
        "model": "start-model",  # the model the session was started with
    }
    return UserSessionView(**{**fields, **changes})


class FakeUserSessions:
    def __init__(
        self, found: list[UserSessionView], exc: Exception | None = None, fail: dict[str, Exception] | None = None
    ) -> None:
        self.found = found
        self.exc = exc
        self.fail = fail or {}
        self.calls: list[tuple] = []
        self.reads: list[str] = []
        self.holds: list[bool] = []
        self.accepting = True
        self.order: list[str] = []
        self.released: list[tuple[str, str | None]] = []
        self.start_models: list[str | None] = []
        self.epoch = 3  # the Clear epoch the session is at
        self.epochs: list[int | None] = []  # the epoch each delivery carried
        self.stale: set[str] = set()  # the questions asked before a Clear
        self.fall_back = False  # an answer after sleep whose host does not ask the question again: a message goes

    async def wait_accepting(self, session_id, timeout_s=30.0):
        self.order.append("wait")
        return self.accepting

    async def release_first_task(self, session_id, task=None):
        self.order.append("release")
        self.released.append((session_id, task))

    def _go(self, *call):
        self.calls.append(call)
        if call[0] in self.fail:
            raise self.fail[call[0]]
        if self.exc is not None:
            raise self.exc
        return _view()

    def list(self, user, conversation_id=None, assistant_id=None):
        self.reads.append("list")
        return self.found

    def live_in_chat(self, user, conversation_id):
        self.reads.append("live_in_chat")
        live = [view for view in self.found if view.state not in ("stopped", "failed")]
        return live[0].id if live else None

    async def start(self, user, assistant_id, content, conversation_id, hold=False, model=None):
        self.holds.append(hold)
        self.start_models.append(model)
        return self._go("start", assistant_id, content, conversation_id)

    async def refuse_stale(self, session_id, question_id):
        self.reads.append(f"refuse_stale:{question_id}")
        if question_id in self.stale:
            raise StaleAfterReset("asked before the Clear")

    async def input_epoch(self, session_id):
        self.reads.append("input_epoch")
        return self.epoch

    async def message(self, user, session_id, content, epoch=None):
        self.epochs.append(epoch)
        return self._go("message", session_id, content)

    async def answer_after_sleep(self, user, session_id, question_id, answer, fallback, epoch=None):
        self.epochs.append(epoch)
        if self.fall_back and callable(fallback):  # the host did not ask the question again: a message goes
            fallback = await fallback()
        return self._go("answer_after_sleep", session_id, question_id, answer, fallback)

    async def answer(self, user, session_id, question_id, answer, epoch=None):
        self.epochs.append(epoch)
        return self._go("answer", session_id, question_id, answer)

    async def continue_(self, user, session_id, content=None, epoch=None, apply_answers=True):
        self.epochs.append(epoch)
        return self._go("continue", session_id, content)

    async def stop(self, user, session_id, *, after_step=False):
        self.after_step = after_step
        return self._go("stop", session_id)

    async def send_interrupt(self, session_id):
        return self._go("send_interrupt", session_id)


CONTENT = MessageContent.of_text("fix the test")
CONTENT_WITH_MODEL = CONTENT.with_options({"model": "assistant-default"})  # every message carries the model
_RUNNING = SourceState(reply="running", can_stop=True, input="message", status="work")


class ScriptedSource:
    """A live source that hands out one scripted page per call: ``(kind, [chunks])`` items, with ``state`` as the
    session's state on every page (a running session unless told otherwise; None: no session)."""

    def __init__(
        self,
        pages: list[list[tuple[str, list[StreamedGenerationResult]]]],
        state: SourceState | None = _RUNNING,
    ):
        self.pages = pages
        self.state = state
        self.positions: list[int | None] = []

    def wake_keys(self, conversation):
        return []

    def page(self, conversation, reader, position, limit):
        self.positions.append(position)
        page = self.pages.pop(0) if self.pages else []
        items = []
        for kind, chat in page:
            position = (position or 0) + 1
            items.append(
                TurnFramesItem(
                    source="codeminion",
                    history_ref={"kind": "codeminion", "ref": "s-1:0"},
                    seq=position,
                    time="2026-12-01T00:00:00Z",
                    kind=kind,
                    origin="agent",
                    chat=chat,
                )
            )
        return SourcePage(items=items, position=position, state=self.state)


def _message(text: str = "fix the test", **parts) -> TurnMessage:
    chat = AssistantChatRequest(text=text, **parts)
    return TurnMessage(conversation_id="c-1", assistant=ASSISTANT, user=USER, chat=chat, request=SimpleNamespace())


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(sender_module.feature, "codeminions_enabled", lambda: True)
    monkeypatch.setattr(feed_service_module, "KEEP_ALIVE_S", 0.0)  # one scan a page (the shared follow_turn)
    monkeypatch.setattr(live_hub, "_hub", live_hub.WakeHub())  # the feed serves only with a reliable hub (no listener)


def _pick() -> _Pick:
    return _Pick(model="m-1", explicit=False, stored=None)


class FakeClaim:
    """The bridge's turn claim: records each claimed conversation in ``log``; ``error`` makes it raise instead."""

    def __init__(self, log: list) -> None:
        self.log = log
        self.error: Exception | None = None

    def __call__(self, conversation_id: str) -> None:
        if self.error is not None:
            raise self.error
        self.log.append(("claim", conversation_id))


@pytest.fixture(autouse=True)
def no_files_to_send(monkeypatch) -> None:
    """No database here: a new session's first message has no files unless a test says so."""
    monkeypatch.setattr(sender_module, "_has_files_to_send", lambda message: False)


class FakeModels:
    """The chat's stored pick and the model resolver, without a database or a catalog: ``allowed`` are the models the
    resolver keeps as they are (it returns each one's canonical id, ``canonical``), ``default`` the assistant's."""

    def __init__(self) -> None:
        self.stored: str | None = None
        self.written: list[str] = []
        self.allowed = {"gpt-4o", "claude-4", "stored-pick"}
        self.canonical = {"gpt-4o-alias": "gpt-4o"}
        self.default = "assistant-default"


@pytest.fixture(autouse=True)
def models(monkeypatch) -> FakeModels:
    """No database and no catalog here: the stored pick, its write and the resolver are ``FakeModels``."""
    from codemie.service.assistant_service import AssistantService  # noqa: PLC0415

    fake = FakeModels()
    monkeypatch.setattr(Conversation, "read_llm_model", classmethod(lambda cls, id_: fake.stored))
    monkeypatch.setattr(
        Conversation, "write_llm_model", classmethod(lambda cls, id_, model: fake.written.append(model))
    )
    monkeypatch.setattr(
        AssistantService,
        "resolve_requested_model",
        classmethod(
            lambda cls, assistant, name, user=None: fake.canonical.get(name, name)
            if fake.canonical.get(name, name) in fake.allowed
            else None
        ),
    )
    monkeypatch.setattr(
        AssistantService, "resolve_default_model", classmethod(lambda cls, assistant, user=None: fake.default)
    )
    return fake


@pytest.fixture(autouse=True)
def claims(monkeypatch) -> FakeClaim:
    """No database here: every sender built in a test claims through ``FakeClaim``."""
    fake = FakeClaim([])
    monkeypatch.setattr(turn_claim, "claim", fake)
    return fake


def _sender(service: FakeUserSessions, source: ScriptedSource | None = None) -> MinionTurnSender:
    return MinionTurnSender(
        user_sessions=lambda message: service, source=source or ScriptedSource([]), shutdown=asyncio.Event
    )


async def _read(lines) -> list[str]:
    """The NDJSON lines of a stream, whatever its chunking."""
    body = "".join([chunk async for chunk in lines])
    return [f"{line}\n" for line in body.splitlines()]


# --- delivery --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("found", "call", "after"),
    [
        ([], ("start", "a-minion", CONTENT, "c-1"), 0),
        ([_view()], ("message", "s-1", CONTENT_WITH_MODEL), 12),
        ([_view(open_question_id="q-1")], ("answer", "s-1", "q-1", "fix the test"), 12),
        ([_view(state="stopped", status="stopped")], ("continue", "s-1", CONTENT_WITH_MODEL), 12),
    ],
)
async def test_the_session_decides_the_delivery_and_the_start_position(found, call, after, monkeypatch):
    service = FakeUserSessions(found)
    sender = _sender(service)
    positions = []
    monkeypatch.setattr(sender, "frames", lambda message, start: positions.append(start) or "stream")

    assert await sender.send(_message()) == "stream"
    assert service.calls == [call]
    assert positions == [after]


@pytest.mark.parametrize(
    "found",
    [
        [_view()],
        [_view(open_question_id="q-1")],
        [_view(asleep_question_id="q-1", state="suspended")],
        [_view(state="stopped", status="stopped")],
    ],
)
async def test_every_delivery_of_an_existing_session_carries_the_epoch_read_before_the_files(found, monkeypatch):
    service = FakeUserSessions(found)
    sender = _sender(service)
    monkeypatch.setattr(sender, "frames", lambda message, start: "stream")

    async def delivery(user_sessions, user, session_id, conversation_id, text, **_):
        assert service.reads == ["list", "input_epoch"]  # captured before the files are put
        return MessageContent.of_text(text)

    monkeypatch.setattr(sender_module, "deliver_before_message", delivery)

    await sender.send(_message())

    assert service.epochs == [3]


async def test_a_clear_that_committed_at_capture_refuses_the_input_and_delivers_nothing(monkeypatch):
    service = FakeUserSessions([_view()])
    sender = _sender(service)

    async def running(session_id):
        raise StaleAfterReset("cleared")

    service.input_epoch = running

    with pytest.raises(ExtendedHTTPException) as raised:
        await sender.send(_message())

    assert (raised.value.code, raised.value.details) == (409, {"reason": "stale_after_reset"})
    assert service.calls == []


async def test_a_form_answer_is_409_stale_after_reset_when_a_clear_committed():
    service = FakeUserSessions([_view(open_question_id="q-1")])

    async def running(session_id):
        raise StaleAfterReset("cleared")

    service.input_epoch = running

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(_form_answer("q-1"))

    assert (raised.value.code, raised.value.details) == (409, {"reason": "stale_after_reset"})
    assert service.calls == []


async def test_the_message_goes_with_the_content_the_workspace_delivery_returns(monkeypatch):
    service = FakeUserSessions([_view()])
    sender = _sender(service)
    delivered = MessageContent(
        parts=(TextPart("fix the test"), FilePart(path="/var/work/workspace/a.txt", name="a.txt"))
    )

    async def fake_delivery(user_sessions, user, session_id, conversation_id, text, **_):
        assert (session_id, conversation_id, text) == ("s-1", "c-1", "fix the test")
        return delivered

    monkeypatch.setattr(sender_module, "deliver_before_message", fake_delivery)
    monkeypatch.setattr(sender, "frames", lambda message, start: "stream")

    assert await sender.send(_message()) == "stream"
    assert service.calls == [("message", "s-1", delivered.with_options({"model": "assistant-default"}))]


class _SleptEvents:
    """The stored reads of a session whose host asked q-1 in generation 1, then slept: state ``suspended``."""

    def last_ordinals(self, session_ids):
        return dict.fromkeys(session_ids, 12)

    def latest_of_kinds(self, session_ids, kinds, skip=None):
        return {}

    def agent_contexts(self, session_ids):
        snapshot = SimpleNamespace(
            generation=1, seq=2, payload={"state": "work", "turn": "awaiting_reply", "open_question_ids": ["q-1"]}
        )
        context = AgentContext(
            state=SessionState.SUSPENDED, generation=1, retired=None, snapshot=snapshot, answered=frozenset()
        )
        return dict.fromkeys(session_ids, context)


class _NoApprovals:
    def pending_counts(self, session_ids):
        return {}


class _AskedThenSleptEvents(_SleptEvents):
    """The journal of that session: the newest of its question, message, answer and turn-end events is ``kind``."""

    def __init__(self, kind: str, payload: dict | None = None) -> None:
        self.kind = kind
        self.payload = {"question_id": "q-1"} if payload is None else payload

    def latest_of_kinds(self, session_ids, kinds, skip=None):
        if self.kind not in kinds:
            return {}
        row = SimpleNamespace(kind=self.kind, payload=self.payload)
        if skip is not None and skip(row):
            row = SimpleNamespace(kind="agent.question", payload={"question_id": "q-1"})  # the question under it
        return dict.fromkeys(session_ids, row)


def _slept_view(kind: str, state: str = "suspended", payload: dict | None = None):
    slept = CodeMinionsSession(
        size="standard", id="s-1", user_id="u-1", task="t", assistant_id="a-minion", conversation_id="c-1", state=state
    )
    return session_views(_NoApprovals(), _AskedThenSleptEvents(kind, payload), [slept])[0]


def test_the_question_a_session_fell_asleep_on_is_still_asked_of_the_user():
    """Question, sleep, answer: the host is gone, but the journal says the newest thing is the unanswered question."""
    for state in ("suspended", "resuming"):
        view = _slept_view("agent.question", state)
        assert (view.open_question_id, view.asleep_question_id) == (None, "q-1")  # the host holds nothing: no answer
        assert view.agent is None


@pytest.mark.parametrize("kind", ["user.message", "user.answer", "agent.turn_end"])
def test_a_question_that_was_answered_or_whose_turn_moved_on_is_not_asked_again(kind):
    assert _slept_view(kind).asleep_question_id is None


def test_a_shutdown_turn_end_leaves_the_question_asked_of_a_limit_stopped_session():
    for stop_reason, expected in (("cancelled", "q-1"), ("end_turn", None)):
        view = _slept_view("agent.turn_end", "suspended", {"stopReason": stop_reason})
        assert view.asleep_question_id == expected


@pytest.mark.parametrize("state", ["work", "stopped", "failed"])
def test_only_a_sleeping_session_asks_the_question_from_the_journal(state):
    assert _slept_view("agent.question", state).asleep_question_id is None


def test_the_chat_state_of_the_slept_question_is_waiting_for_an_answer():
    state = minion_state(_slept_view("agent.question"), [])

    assert (state.reply, state.input, state.status) == ("waiting", "answer", "sleeping")
    assert minion_state(_slept_view("user.message"), []).input == "message"


async def test_a_text_reply_to_the_slept_question_wakes_the_session_and_answers_it():
    service = FakeUserSessions([_slept_view("agent.question")])
    service.fall_back = True

    await _sender(service).send(_message("go with a"))

    [(call, session_id, question_id, answer, fallback)] = service.calls
    assert (call, session_id, question_id, answer) == ("answer_after_sleep", "s-1", "q-1", "go with a")
    assert fallback.text == "go with a"  # the message it falls back to when the host does not ask the question again


async def test_a_reply_to_the_slept_question_delivers_the_pending_files_first(monkeypatch):
    service = FakeUserSessions([_slept_view("agent.question")])
    service.fall_back = True
    delivered = MessageContent(parts=(TextPart("go with a"), TextPart("Workspace files:\n- b.txt was delivered")))
    order = []

    async def fake_delivery(user_sessions, user, session_id, conversation_id, text, **_):
        order.append("delivery")
        return delivered

    monkeypatch.setattr(sender_module, "deliver_before_message", fake_delivery)

    await _sender(service).send(_message("go with a"))

    [(call, _session, _question, answer, fallback)] = service.calls
    assert order == ["delivery"] and call == "answer_after_sleep"
    assert "b.txt was delivered" in answer and "b.txt was delivered" in fallback.text


async def test_a_second_reply_while_the_first_wakes_the_session_is_a_422_and_sends_nothing():
    service = FakeUserSessions([_slept_view("agent.question")], fail={"answer_after_sleep": QuestionClosed("busy")})

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(_message("go with a"))

    assert (raised.value.code, raised.value.details) == (422, {"reason": "question_not_open"})
    assert [call[0] for call in service.calls] == ["answer_after_sleep"]


async def test_a_form_answer_of_a_waking_session_whose_question_is_still_asked_is_answered_after_the_wake():
    service = FakeUserSessions([_slept_view("agent.question", "resuming")])
    service.fall_back = True

    await _sender(service).send(_form_answer("q-1"))

    [(call, _, question_id, answer, fallback)] = service.calls
    assert (call, question_id, answer) == ("answer_after_sleep", "q-1", "Yes")
    assert fallback.display == "Yes" and fallback.text.startswith("Yes\n\n[Structured response")


async def test_a_form_of_another_surface_than_the_slept_question_is_a_422():
    service = FakeUserSessions([_slept_view("agent.question")])

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(_form_answer("other"))

    assert (raised.value.code, raised.value.details) == (422, {"reason": "question_not_open"})
    assert service.calls == []


async def test_a_reply_to_a_slept_sessions_question_is_sent_as_a_message(monkeypatch):
    """EPMCDME-17754 AC1: the view of a slept session shows no open question, so the text goes as session.message
    (the restored host would refuse session.answer with unknown_question)."""
    slept = CodeMinionsSession(
        size="standard",
        id="s-1",
        user_id="u-1",
        task="t",
        assistant_id="a-minion",
        conversation_id="c-1",
        state="suspended",
    )
    [view] = session_views(_NoApprovals(), _SleptEvents(), [slept])
    service = FakeUserSessions([view])
    sender = _sender(service)
    monkeypatch.setattr(sender, "frames", lambda message, start: "stream")

    await sender.send(_message())

    assert view.open_question_id is None
    assert [call[0] for call in service.calls] == ["message"]


async def test_an_answer_to_a_question_that_closed_before_the_send_is_sent_as_a_message(monkeypatch):
    """The question closed between the session read and the send: the text goes as session.message, not a 409."""
    service = FakeUserSessions([_view(open_question_id="q-1")], fail={"answer": QuestionClosed("closed")})
    sender = _sender(service)
    positions = []
    monkeypatch.setattr(sender, "frames", lambda message, start: positions.append(start) or "stream")

    assert await sender.send(_message()) == "stream"
    assert service.calls == [("answer", "s-1", "q-1", "fix the test"), ("message", "s-1", CONTENT_WITH_MODEL)]
    assert positions == [12]


async def test_another_refusal_of_an_answer_is_the_http_answer_with_no_retry():
    service = FakeUserSessions([_view(open_question_id="q-1")], fail={"answer": Busy("busy")})

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(_message())

    assert (raised.value.code, raised.value.details) == (409, {"reason": Busy("busy").reason})
    assert [call[0] for call in service.calls] == ["answer"]


def _form_answer(surface_id: str = "q-1", answers=(["Yes"],), name: str = "answer", **over) -> TurnMessage:
    """The answer of the question card a2ui form: the action of its submit button plus the filled data model."""
    action = {"version": "v0.9", "action": {"name": name, "surfaceId": surface_id, "sourceComponentId": "submit"}}
    return _message("", a2ui_action=action, a2ui_data_model={"answers": list(answers)}, **over)


async def test_the_answer_of_a_question_form_is_the_answer_to_the_open_question():
    service = FakeUserSessions([_view(open_question_id="q-1")])

    await _sender(service).send(_form_answer(answers=(["a", "b"], ["c"])))

    [(call, session_id, question_id, text)] = service.calls
    assert (call, session_id, question_id) == ("answer", "s-1", "q-1")
    assert text == "a, b\nc"  # the chosen options as the user sees them, for the agent and for the journal


async def test_a_form_of_a_reserved_question_id_carries_the_agent_prefix_of_its_surface():
    service = FakeUserSessions([_view(open_question_id="gw:7")])

    await _sender(service).send(_form_answer("agent:gw:7"))

    assert [call[:3] for call in service.calls] == [("answer", "s-1", "gw:7")]


@pytest.mark.parametrize(
    "view",
    [_view(open_question_id="other"), _view(open_question_id=None)],
    ids=["another question", "no open question (answered already)"],
)
async def test_a_form_for_a_surface_that_is_not_the_open_question_is_a_422_and_sends_nothing(view):
    service = FakeUserSessions([view])

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(_form_answer("q-1"))

    assert raised.value.code == 422
    assert raised.value.details == {"reason": "question_not_open"}
    assert service.calls == []


@pytest.mark.parametrize("surface", ["q-old", "agent:q-old"])
@pytest.mark.parametrize("view", [_view(open_question_id=None), _view(state="suspended", open_question_id=None)])
async def test_a_form_of_a_question_asked_before_a_clear_is_409_stale_and_sends_nothing(view, surface):
    service = FakeUserSessions([view])
    service.stale = {"q-old"}

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(_form_answer(surface))

    assert (raised.value.code, raised.value.details) == (409, {"reason": "stale_after_reset"})
    assert service.calls == []


async def test_a_form_answered_after_the_session_fell_asleep_wakes_it_with_the_answer_as_a_message():
    """Question, sleep, answer: a suspended host holds no question (the view shows none), so the form's answer is a
    message that wakes the session, like the text reply to a slept session's question; it is not a dead form."""
    service = FakeUserSessions([_view(state="suspended", open_question_id=None)])

    await _sender(service).send(_form_answer(answers=(["a", "b"],)))

    [(call, session_id, content)] = service.calls
    assert (call, session_id) == ("message", "s-1")
    assert content.text.startswith("a, b\n\n[Structured response to surface q-1]")  # what the agent is told
    assert content.display == "a, b"  # what the journal and the chat keep
    assert content.stored()["text"] == "a, b"
    assert "Structured" not in json.dumps(content.stored())
    assert content.stored()["a2ui_data_model"] == {"answers": [["a", "b"]]}
    assert content.payload()["content"][0]["text"].startswith("a, b\n\n[Structured response")


@pytest.mark.parametrize("state", ["resuming", "stopped", "failed", "work", "idle"])
async def test_a_form_without_an_open_question_of_a_session_that_is_not_asleep_is_still_a_422(state):
    """After the first click the session is resuming: a second click sends nothing."""
    service = FakeUserSessions([_view(state=state, open_question_id=None)])

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(_form_answer())

    assert (raised.value.code, raised.value.details) == (422, {"reason": "question_not_open"})
    assert service.calls == []


async def test_a_form_for_a_chat_with_no_session_is_a_422():
    service = FakeUserSessions([])

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(_form_answer())

    assert (raised.value.code, raised.value.details) == (422, {"reason": "question_not_open"})
    assert service.calls == []


async def test_a_form_that_closes_while_it_is_sent_is_a_422_not_a_free_message():
    service = FakeUserSessions([_view(open_question_id="q-1")], fail={"answer": QuestionClosed("closed")})

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(_form_answer())

    assert (raised.value.code, raised.value.details) == (422, {"reason": "question_not_open"})
    assert [call[0] for call in service.calls] == ["answer"]


@pytest.mark.parametrize(
    "message",
    [
        _message("", a2ui_data_model={"answers": [["x"]]}),
        _form_answer(name="open"),
        _message("", a2ui_action={"version": "v0.9", "action": {"name": "answer"}}, a2ui_data_model={}),
        _message("", a2ui_action={"nope": 1}, a2ui_data_model={}),
    ],
    ids=["model without action", "not the answer event", "no surface", "no action"],
)
async def test_a_malformed_form_is_a_422_and_sends_nothing(message):
    service = FakeUserSessions([_view(open_question_id="q-1")])

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(message)

    assert raised.value.code == 422
    assert service.calls == []


@pytest.mark.parametrize(("exc", "code"), [(Busy("busy"), 409), (RetentionOver("over"), 410)])
async def test_a_refused_delivery_is_the_user_api_http_answer(exc, code):
    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(FakeUserSessions([_view()], exc=exc)).send(_message())

    assert raised.value.code == code
    assert raised.value.details == {"reason": exc.reason}


@pytest.mark.parametrize(("text", "code"), [("   ", 422), ("x" * (MAX_START_BYTES + 1), 413)])
async def test_blank_or_oversized_text_is_refused_before_delivery(text, code):
    service = FakeUserSessions([_view()])

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(_message(text))

    assert raised.value.code == code
    assert service.calls == []


@pytest.mark.parametrize(
    ("parts", "refused"),
    [
        ({"file_names": ["report.pdf"]}, ["attachments"]),
        ({"file_names": ["report.pdf"], "llm_model": "gpt-4o"}, ["attachments"]),
    ],
)
async def test_a_part_other_than_text_is_refused_not_dropped(parts, refused, monkeypatch):
    monkeypatch.setattr(sender_module, "sandbox_takes_files", lambda conversation_id: False)
    service = FakeUserSessions([_view()])

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(_message(**parts))

    assert raised.value.code == 422
    expected = {"reason": "unsupported", "parts": refused}
    if "attachments" in refused:  # a file the old runtime cannot take: the typed refusal the companion locks on (AC18)
        expected["refusal"] = "old_runtime"
    assert raised.value.details == expected
    assert service.calls == []


@pytest.mark.parametrize(
    ("parts", "refused"),
    [
        ({"save_history": False}, ["save_history"]),
        ({"version": 3}, ["version"]),
        ({"a2ui_data_model": {"answers": []}, "version": 2}, ["version"]),
        ({"enable_web_search": True, "skill_ids": ["s-1"]}, ["enable_web_search", "skill_ids"]),
    ],
)
async def test_every_other_field_the_client_set_is_a_part_refused_by_name(parts, refused):
    """AR-10: a field the client set that asks for something is a part; the CodeMinion refuses all but text."""
    service = FakeUserSessions([_view()])

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(_message(**parts))

    assert raised.value.details == {"reason": "unsupported", "parts": refused}
    assert service.calls == []


async def test_the_chat_ui_default_body_is_not_refused(monkeypatch):
    """The fields the chat UI sends with every message at their do-nothing values, its context (history, position,
    A2UI catalogs) and the route's own fields are no part."""
    body = {
        "text": "fix the test",
        "contentRaw": "fix the test",
        "file_names": [],
        "llmModel": None,
        "history": [{"role": "User", "message": "earlier"}],
        "historyIndex": 1,
        "mcpServerSingleUsage": False,
        "workflowExecutionId": None,
        "topK": 10,
        "systemPrompt": "",
        "metadata": None,
        "toolsConfig": [],
        "outputSchema": None,
        "a2uiSupportedCatalogs": ["catalog"],
        "conversation_id": "c-1",
        "stream": True,
        "background_task": False,
    }
    chat = AssistantChatRequest.model_validate(body)
    message = TurnMessage(conversation_id="c-1", assistant=ASSISTANT, user=USER, chat=chat, request=SimpleNamespace())
    service = FakeUserSessions([_view()])
    sender = _sender(service)
    monkeypatch.setattr(sender, "frames", lambda message, start: "stream")

    assert await sender.send(message) == "stream"
    assert service.calls == [("message", "s-1", CONTENT_WITH_MODEL)]


async def test_a_message_to_another_codeminion_than_the_chats_is_refused():
    """AR-12: one CodeMinion per chat; the chat's own session never takes a message addressed to another."""
    service = FakeUserSessions([_view(assistant_id="a-other")])

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(_message())

    assert (raised.value.code, raised.value.details) == (422, {"reason": "other_codeminion"})
    assert service.calls == []


async def test_the_flag_off_is_404(monkeypatch):
    monkeypatch.setattr(sender_module.feature, "codeminions_enabled", lambda: False)
    service = FakeUserSessions([_view()])

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(_message())

    assert raised.value.code == 404
    assert service.calls == []


async def test_a_message_after_a_stored_llm_refusal_is_delivered(engine, events, sessions, sid):
    """AC14: a stored ``llm.refused`` changes no session state, so the next message is accepted (the real recorded
    message path over a real database; only the owner checks around it are out of the picture)."""
    assert await append_llm_refused(sid, {"reason": "budget_exceeded", "scope": None, "model": "m"}, events=events)
    messages = stored._messages(sessions, events, stored.IngestingChannel(engine, events))

    class _Real(FakeUserSessions):
        async def message(self, user, session_id, content, epoch=None):
            await messages.send_message(session_id, content, record=True)
            return _view()

    sender = _sender(_Real([_view(id=sid, last_seq=1)]))
    sender.frames = lambda message, start: start

    assert await sender.send(_message("go on")) == 1
    assert [r.kind for r in stored._events(engine, sid)] == ["llm.refused", "user.message", "agent.update"]


# --- the turn's frames -----------------------------------------------------------------------------------------------


def _chunk(text: str, **extra) -> StreamedGenerationResult:
    return StreamedGenerationResult(generated_chunk=text, **extra)


@pytest.mark.parametrize("kind", ["agent.turn_end", "approval.requested", "agent.question", "message.refused"])
async def test_the_stream_ends_after_the_page_that_ends_or_pauses_the_turn(kind):
    source = ScriptedSource(
        [[("agent.update", [_chunk("a")])], [(kind, [_chunk("b")])], [("agent.update", [_chunk("c")])]]
    )
    sender = _sender(FakeUserSessions([]), source)

    lines = await _read(sender.frames(_message(), 4))

    shown = [json.loads(line) for line in lines]
    assert [line["generated_chunk"] for line in shown] == ["a", "b"]
    assert [line["frame_id"] for line in shown] == ["codeminion:5:0", "codeminion:6:0"]
    assert source.positions[0] == 4


async def test_a_last_frame_ends_the_stream():
    source = ScriptedSource([[("llm.refused", [_chunk("refused", last=True)])], [("agent.update", [_chunk("x")])]])

    lines = await _read(_sender(FakeUserSessions([]), source).frames(_message(), 0))

    assert [json.loads(line)["generated_chunk"] for line in lines] == ["refused"]


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(SourceState(can_stop=False, input="continue", status="stopped"), id="stopped"),
        pytest.param(SourceState(can_stop=False, input="closed", status="failed"), id="failed"),
        pytest.param(None, id="no_session"),
    ],
)
async def test_a_session_with_nothing_left_to_stop_ends_the_stream(state):
    source = ScriptedSource([[("session.status", [_chunk("stopped")])], [("agent.update", [_chunk("x")])]], state=state)

    lines = await _read(_sender(FakeUserSessions([]), source).frames(_message(), 0))

    assert [json.loads(line)["generated_chunk"] for line in lines] == ["stopped"]


async def test_a_waiting_session_keeps_the_stream_until_the_turn_ends():
    waiting = SourceState(reply="waiting", can_stop=True, input="message", status="work")
    source = ScriptedSource([[("agent.update", [_chunk("a")])], [("agent.turn_end", [_chunk("b")])]], state=waiting)

    lines = await _read(_sender(FakeUserSessions([]), source).frames(_message(), 0))

    assert [json.loads(line)["generated_chunk"] for line in lines] == ["a", "b"]


async def test_a_page_with_no_frame_sends_a_keep_alive_frame():
    source = ScriptedSource([[], [("agent.turn_end", [_chunk("", last=True)])]])

    lines = await _read(_sender(FakeUserSessions([]), source).frames(_message(), 0))

    assert lines[0] == KEEP_ALIVE_LINE
    keep_alive = json.loads(KEEP_ALIVE_LINE)
    assert keep_alive["last"] is False
    assert not any(keep_alive[field] for field in ("generated", "generated_chunk", "thought", "a2ui"))
    assert json.loads(lines[1])["last"] is True


async def test_a_frame_has_the_same_id_on_the_send_stream_and_the_event_stream(monkeypatch):
    """The dedup rule: the UI may read one stored frame from both streams and drops the second by ``frame_id``."""
    page = [("agent.update", [_chunk("a"), _chunk("b")]), ("agent.turn_end", [_chunk("", last=True)])]
    sent = await _read(_sender(FakeUserSessions([]), ScriptedSource([list(page)])).frames(_message(), 9))

    shutdown = asyncio.Event()
    shutdown.set()
    monkeypatch.setattr(feed_sources, "_SOURCES", {"codeminion": ScriptedSource([list(page)])})
    monkeypatch.setattr(
        decisions.DecisionService,
        "open_items",
        lambda self, conversation, reader: decisions.OpenItems([], db_now=None, read_at=0.0),
    )
    monkeypatch.setattr(
        decisions.DecisionService, "closed_since", lambda self, conversation, reader, seen, db_now=None: []
    )
    monkeypatch.setattr(events_router.live_runtime, "shutdown", lambda: shutdown)
    conversation = Conversation(id="c-1", conversation_id="c-1")
    cursor = FeedCursor(positions={"codeminion": 9})
    body = "".join([chunk async for chunk in events_router.conversation_events(conversation, USER, cursor)])
    data = [json.loads(line.removeprefix("data: ")) for line in body.splitlines() if line.startswith("data: ")]
    streamed = [frame["frame_id"] for item in data if item["type"] == "turn_frames" for frame in item["chat"]]

    assert (
        [json.loads(line)["frame_id"] for line in sent]
        == streamed
        == [
            "codeminion:10:0",
            "codeminion:10:1",
            "codeminion:11:0",
        ]
    )


# --- stop --------------------------------------------------------------------------------------------------------------


async def test_stop_stops_the_live_session():
    service = FakeUserSessions([_view()])

    await _sender(service).stop("c-1", USER, SimpleNamespace())

    assert service.calls == [("stop", "s-1")]


async def test_stop_finds_the_session_by_one_lookup_with_no_session_view():
    """The stop route asks this sender for every conversation: no session list or view for it."""
    service = FakeUserSessions([])

    await _sender(service).stop("c-1", USER, SimpleNamespace())

    assert service.reads == ["live_in_chat"]
    assert service.calls == []


@pytest.mark.parametrize("found", [[], [_view(state="stopped")], [_view(state="failed")]])
async def test_nothing_live_is_nothing_to_stop(found):
    service = FakeUserSessions(found)

    await _sender(service).stop("c-1", USER, SimpleNamespace())

    assert service.calls == []


async def test_a_session_that_stopped_meanwhile_is_no_error():
    await _sender(FakeUserSessions([_view()], exc=Stopped("stopped"))).stop("c-1", USER, SimpleNamespace())


async def test_a_busy_session_stop_is_409():
    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(FakeUserSessions([_view()], exc=Busy("busy"))).stop("c-1", USER, SimpleNamespace())

    assert (raised.value.code, raised.value.details) == (409, {"reason": "busy"})


async def test_the_chat_stop_asks_for_the_stop_after_a_live_step():
    service = FakeUserSessions([_view()])

    await _sender(service).stop("c-1", USER, SimpleNamespace())

    assert service.after_step is True


@pytest.mark.parametrize(
    "exc", [StopRequested("after step"), AlreadyStopping("stopping")], ids=["requested", "stopping"]
)
async def test_a_stop_recorded_for_after_the_step_or_already_stopping_is_success(exc):
    await _sender(FakeUserSessions([_view()], exc=exc)).stop("c-1", USER, SimpleNamespace())


class HangingStop(FakeUserSessions):
    """A stop that hangs (a sandbox delete, a replace or the admission settle's delete) until ``release`` is set."""

    def __init__(self) -> None:
        super().__init__([_view()])
        self.release = asyncio.Event()
        self.finished = False

    async def stop(self, user, session_id, *, after_step=False):
        await self.release.wait()
        self.finished = True
        return _view()


async def test_a_hanging_stop_answers_success_at_the_deadline_and_finishes_in_the_tracked_task(monkeypatch):
    monkeypatch.setattr(config, "CODEMINIONS_CHAT_STOP_DEADLINE_S", 0.05)
    service = HangingStop()
    tracked: list[asyncio.Task] = []

    def track(coro):
        task = asyncio.get_running_loop().create_task(coro)
        tracked.append(task)
        return task

    sender = MinionTurnSender(user_sessions=lambda request: service, source=ScriptedSource([]), track=track)

    await asyncio.wait_for(sender.stop("c-1", USER, SimpleNamespace()), timeout=2)

    [task] = tracked
    assert not task.done()
    service.release.set()
    await task
    assert service.finished


async def test_the_stop_past_its_deadline_is_a_step_of_the_core_snapshot_engine(monkeypatch):
    monkeypatch.setattr(config, "CODEMINIONS_CHAT_STOP_DEADLINE_S", 0.05)
    snapshots = SnapshotEngine(SimpleNamespace(engine=None), None, None)
    monkeypatch.setattr(sender_module.core_wiring, "current", lambda: SimpleNamespace(snapshots=snapshots))
    service = HangingStop()

    await asyncio.wait_for(_sender(service).stop("c-1", USER, SimpleNamespace()), timeout=2)

    assert await snapshots.drain(0) == 1
    service.release.set()
    assert await snapshots.drain(2) == 0
    assert service.finished


async def test_a_refusal_within_the_deadline_is_still_the_user_api_http_answer(monkeypatch):
    monkeypatch.setattr(config, "CODEMINIONS_CHAT_STOP_DEADLINE_S", 5)
    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(FakeUserSessions([_view()], exc=RetentionOver("over"))).stop("c-1", USER, SimpleNamespace())

    assert raised.value.code == 410


async def test_stop_with_the_flag_off_has_nothing_to_stop(monkeypatch):
    """The stop route asks every sender, so a switched-off CodeMinion sender must not refuse it."""
    monkeypatch.setattr(sender_module.feature, "codeminions_enabled", lambda: False)
    service = FakeUserSessions([_view()])

    await _sender(service).stop("c-1", USER, SimpleNamespace())

    assert service.calls == []


async def test_interrupt_sends_turn_only_interrupt_without_stopping_session():
    service = FakeUserSessions([_view()])

    await _sender(service).interrupt("c-1", USER, SimpleNamespace())

    assert service.calls == [("send_interrupt", "s-1")]


async def test_interrupt_with_no_live_session_is_noop():
    service = FakeUserSessions([_view(state="stopped")])

    await _sender(service).interrupt("c-1", USER, SimpleNamespace())

    assert service.calls == []


async def test_interrupt_with_flag_off_is_noop(monkeypatch):
    monkeypatch.setattr(sender_module.feature, "codeminions_enabled", lambda: False)
    service = FakeUserSessions([_view()])

    await _sender(service).interrupt("c-1", USER, SimpleNamespace())

    assert service.calls == []


@pytest.mark.parametrize(
    "exc",
    [Stopped("already stopped"), AlreadyStopping("stopping"), RuntimeError("not wired")],
    ids=["stopped", "stopping", "unwired"],
)
async def test_interrupt_ignores_already_stopped_or_unwired_session(exc):
    service = FakeUserSessions([_view()], exc=exc)

    await _sender(service).interrupt("c-1", USER, SimpleNamespace())

    assert service.calls == [("send_interrupt", "s-1")]


async def test_interrupt_translates_session_error_to_http():
    service = FakeUserSessions([_view()], exc=Busy("busy"))

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).interrupt("c-1", USER, SimpleNamespace())

    assert (raised.value.code, raised.value.details) == (409, {"reason": "busy"})


# --- continue_after: the step after a decided CodeMinion item (AC3, AC5) ------------------------------------------


class FakeApprovals:
    """``notify_decided`` records the approval id; ``error`` makes it raise, ``gate`` makes it wait."""

    def __init__(self, error: Exception | None = None, gate: asyncio.Event | None = None) -> None:
        self.error = error
        self.gate = gate
        self.notified: list[str] = []

    async def notify_decided(self, approval_id: str) -> None:
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        self.notified.append(approval_id)


def _outcome(kind: str = MINION_DECISIONS) -> DecideOutcome:
    item = PendingDecision(
        item_id="apr-1",
        requested_by=RequestedBy(kind=kind, id="a-minion", name="Builder"),
        card=ToolCallPendingEvent(pending_tool_call_id="apr-1", tool_name="git_push", tool_args={}),
        state="approved",
        updated_at="2026-12-01T00:00:00+00:00",
    )
    return DecideOutcome(item=item, group_complete=True)


@pytest.fixture
def warnings(monkeypatch) -> list[str]:
    logged: list[str] = []
    monkeypatch.setattr(sender_module.logger, "warning", logged.append)
    return logged


_CONTEXT = DecisionContext(user=USER, request=SimpleNamespace(), conversation_id="c-1")


async def _settle(sender: MinionTurnSender) -> None:
    await asyncio.gather(*list(sender._tasks), return_exceptions=True)  # noqa: SLF001 - the detached notice steps


async def test_continue_after_starts_the_notice_and_streams_nothing():
    approvals = FakeApprovals(gate=asyncio.Event())
    sender = MinionTurnSender(approvals=lambda: approvals)

    result = await sender.continue_after(_outcome(), _CONTEXT)

    assert result is None
    assert approvals.notified == []  # the answer does not wait for the notice step
    approvals.gate.set()
    await _settle(sender)
    assert approvals.notified == ["apr-1"]
    assert sender._tasks == set()  # noqa: SLF001 - a finished step is not kept


async def test_continue_after_returns_none_when_notify_decided_raises(warnings):
    sender = MinionTurnSender(approvals=lambda: FakeApprovals(error=RuntimeError("secret-token")))

    assert await sender.continue_after(_outcome(), _CONTEXT) is None
    await _settle(sender)

    [logged] = warnings
    assert "RuntimeError" in logged and "secret-token" not in logged


async def test_continue_after_returns_none_when_the_wiring_lookup_raises(monkeypatch, warnings):
    def broken():
        raise RuntimeError("secret-token")

    monkeypatch.setattr(sender_module.core_wiring, "current", broken)

    assert await MinionTurnSender().continue_after(_outcome(), _CONTEXT) is None
    [logged] = warnings
    assert "RuntimeError" in logged and "secret-token" not in logged


async def test_continue_after_returns_none_without_core_wiring(monkeypatch):
    monkeypatch.setattr(sender_module.core_wiring, "current", lambda: None)

    assert await MinionTurnSender().continue_after(_outcome(), _CONTEXT) is None


async def test_continue_after_ignores_an_item_of_another_kind():
    approvals = FakeApprovals()
    sender = MinionTurnSender(approvals=lambda: approvals)

    assert await sender.continue_after(_outcome(kind="assistant"), _CONTEXT) is None
    await _settle(sender)
    assert approvals.notified == []


# --- the conversation's one turn: the bridge's claim (F1) -----------------------------------------------------------


def test_the_turn_id_is_one_stable_uuid_per_conversation():
    first = turn_claim.turn_id_for("c-1")

    assert first == turn_claim.turn_id_for("c-1")
    assert first != turn_claim.turn_id_for("c-2")
    assert str(uuid.UUID(first)) == first


def test_registration_judges_the_minions_turns_and_lets_it_decide_during_them():
    assert turns._LIVENESS["codeminion"] is turn_claim.turn_alive  # noqa: SLF001 - the registered check
    assert turn_senders.decides_during_own_turn("codeminion") is True
    assert turn_senders.decides_during_own_turn("assistant") is False


def test_the_source_names_of_the_codeminion_are_one_string_and_the_allowance_is_found_by_it():
    from codemie.rest_api.models.assistant import AssistantType
    from codemie.rest_api.models.conversation_decision import DecisionSource
    from codemie.service.codeminions_chat.feed_minion_source import MINION_SOURCE

    assert AssistantType.CODEMINION.value == MINION_SOURCE == DecisionSource.CODEMINION.value
    assert turn_senders.decides_during_own_turn(DecisionSource.CODEMINION) is True


class _Logged(FakeUserSessions):
    def __init__(self, found, log: list) -> None:
        super().__init__(found)
        self.log = log

    def _go(self, *call):
        self.log.append(call[0])
        return super()._go(*call)


@pytest.mark.parametrize(
    ("found", "delivery"),
    [
        ([], "start"),
        ([_view()], "message"),
        ([_view(open_question_id="q-1")], "answer"),
        ([_view(state="stopped")], "continue"),
    ],
)
async def test_every_delivery_claims_the_conversations_turn_before_it(claims, monkeypatch, found, delivery):
    service = _Logged(found, claims.log)
    sender = _sender(service)
    monkeypatch.setattr(sender, "frames", lambda message, start: "stream")

    assert await sender.send(_message()) == "stream"

    assert claims.log == [("claim", "c-1"), delivery]


async def test_a_running_turn_of_another_source_refuses_the_message_with_409(claims):
    claims.error = TurnRunning("busy")
    service = FakeUserSessions([_view()])

    with pytest.raises(ExtendedHTTPException) as raised:
        await _sender(service).send(_message())

    assert (raised.value.code, raised.value.details) == (409, {"reason": "turn_running"})
    assert service.calls == []


async def test_a_refused_message_claims_nothing(claims):
    with pytest.raises(ExtendedHTTPException):
        await _sender(FakeUserSessions([_view()])).send(_message("   "))

    assert claims.log == []


async def test_continue_after_claims_the_conversations_turn_before_the_notice(claims):
    approvals = FakeApprovals()
    sender = MinionTurnSender(approvals=lambda: approvals)

    assert await sender.continue_after(_outcome(), _CONTEXT) is None
    await _settle(sender)

    assert claims.log == [("claim", "c-1")]
    assert approvals.notified == ["apr-1"]


async def test_continue_after_raises_turn_running_and_starts_no_notice_while_another_turn_runs(claims):
    claims.error = TurnRunning("busy")
    approvals = FakeApprovals()
    sender = MinionTurnSender(approvals=lambda: approvals)

    with pytest.raises(TurnRunning):
        await sender.continue_after(_outcome(), _CONTEXT)
    await _settle(sender)

    assert approvals.notified == []


async def test_continue_after_claims_nothing_for_an_item_of_another_kind(claims):
    await MinionTurnSender(approvals=FakeApprovals).continue_after(_outcome(kind="assistant"), _CONTEXT)

    assert claims.log == []


# --- sandbox files of a message: the refusal, the form answer, a new sandbox, the sync notes (EPMCDME-18557, AC5-AC7,
# AC15, AC18) -----------------------------------------------------------------------------------------------------------


def _pending_files(monkeypatch, *, takes_files: bool) -> None:
    monkeypatch.setattr(sender_module, "has_pending_workspace_files", lambda conversation_id, user_id: True)
    monkeypatch.setattr(sender_module, "sandbox_takes_files", lambda conversation_id: takes_files)


async def test_a_message_with_pending_files_to_a_sandbox_without_the_file_part_is_refused_and_nothing_is_sent(
    monkeypatch,
):
    _pending_files(monkeypatch, takes_files=False)
    service = FakeUserSessions([_view()])

    with pytest.raises(ExtendedHTTPException) as refused:
        await _sender(service).send(_message())

    assert refused.value.code == 422
    assert service.calls == []  # the text is kept by the client; no delivery and no message went out


async def test_a_message_with_no_pending_file_is_not_refused_by_the_file_rule(monkeypatch):
    monkeypatch.setattr(sender_module, "has_pending_workspace_files", lambda conversation_id, user_id: False)
    monkeypatch.setattr(sender_module, "sandbox_takes_files", lambda conversation_id: False)

    MinionTurnSender._refuse_file_parts(_message())  # no raise


async def test_the_form_answer_carries_the_notes_of_the_files_the_delivery_sent(monkeypatch):
    delivered = MessageContent(
        parts=(
            TextPart("Yes"),
            TextPart("Workspace files:\n- a.txt is in the workspace at /var/work/workspace/a.txt"),
        )
    )
    service = FakeUserSessions([_view(open_question_id="q-1")])

    async def fake_delivery(user_sessions, user, session_id, conversation_id, text, **_):
        assert (session_id, conversation_id, text) == ("s-1", "c-1", "Yes")
        return delivered

    monkeypatch.setattr(sender_module, "deliver_before_message", fake_delivery)

    await MinionTurnSender._deliver_form(service, _form_answer(), "q-1")

    assert service.calls == [("answer", "s-1", "q-1", delivered.text)]


async def test_a_new_sandbox_gets_its_pending_files_after_the_start_and_their_notes_are_shown(monkeypatch):
    delivered = MessageContent(
        parts=(
            TextPart("fix the test"),
            TextPart("Workspace files:\n- b.txt was refused by the sandbox; it stays pending"),
        )
    )
    service = FakeUserSessions([])

    async def fake_delivery(user_sessions, user, session_id, conversation_id, text, **_):
        assert (session_id, text) == ("s-1", "fix the test")
        return delivered

    monkeypatch.setattr(sender_module, "deliver_before_message", fake_delivery)
    turn = sender_module.TurnSync("c-1", USER.id)

    after, _ = await MinionTurnSender._deliver(service, _message(), None, turn, _pick())
    assert after == 0

    assert service.calls == [("start", "a-minion", CONTENT, "c-1")]
    assert turn.take_notices() == ["b.txt was refused by the sandbox; it stays pending"]


async def test_a_sync_note_reaches_the_stream_as_a_thought_before_the_line_that_follows_it():
    class Turn:
        def __init__(self) -> None:
            self.notes = ["a.txt was not synced: it is over the 5-byte sync limit"]
            self.closed = 0

        async def drain(self) -> None:
            return None

        def take_notices(self) -> list[str]:
            notes, self.notes = self.notes, []
            return notes

        def close(self) -> None:
            self.closed += 1

    async def lines():
        yield "line-1\n"
        yield "line-2\n"

    turn = Turn()
    out = [chunk async for chunk in MinionTurnSender._pumped(lines(), turn)]

    assert "a.txt was not synced: it is over the 5-byte sync limit" in out[0]
    assert out[1:] == ["line-1\n", "line-2\n"]
    assert turn.closed == 1


# --- attachments of a minion message (EPMCDME-18557, AC4-AC6, AC18) ----------------------------------------------------


async def test_attachments_are_accepted_when_the_sandbox_takes_files(monkeypatch):
    monkeypatch.setattr(sender_module, "sandbox_takes_files", lambda conversation_id: True)

    MinionTurnSender._refuse_file_parts(_message(file_names=["report.pdf"]))  # no raise


async def test_attachments_are_registered_as_workspace_files_before_the_delivery(monkeypatch):
    from codemie.service import agent_workspace_service as workspace_module

    order: list[str] = []

    class FakeWorkspaceService:
        def sync_uploaded_files(self, conversation_id, file_urls, user):
            order.append("register")
            assert (conversation_id, list(file_urls), user.id) == ("c-1", ["report.pdf"], "u-1")

    async def fake_delivery(user_sessions, user, session_id, conversation_id, text, **_):
        order.append("deliver")
        return MessageContent.of_text(text)

    monkeypatch.setattr(workspace_module, "AgentWorkspaceService", FakeWorkspaceService)
    monkeypatch.setattr(sender_module, "deliver_before_message", fake_delivery)
    service = FakeUserSessions([_view()])

    await MinionTurnSender._deliver(
        service, _message(file_names=["report.pdf"]), None, TurnSync("c-1", USER.id), _pick()
    )

    assert order == ["register", "deliver"]
    # the stored message keeps the attachment names, so the chat shows them again when it is reopened (AC4)
    assert service.calls == [
        (
            "message",
            "s-1",
            MessageContent.of_text("fix the test")
            .with_extra({"file_names": ["report.pdf"]})
            .with_options({"model": "m-1"}),
        )
    ]


async def test_a_resumed_session_settles_its_snapshot_before_the_first_delivery(monkeypatch):
    order: list[str] = []

    async def fake_settle(self):
        order.append("settle")

    async def fake_delivery(user_sessions, user, session_id, conversation_id, text, **_):
        order.append("deliver")
        return MessageContent.of_text(text)

    monkeypatch.setattr(TurnSync, "settle_resume", fake_settle)
    monkeypatch.setattr(sender_module, "deliver_before_message", fake_delivery)
    service = FakeUserSessions([_view(state=SessionState.SUSPENDED)])
    turn = TurnSync("c-1", USER.id)

    await MinionTurnSender._deliver(service, _message(), None, turn, _pick())

    assert order == ["settle", "deliver"]


async def test_the_first_message_after_a_stopped_session_is_delivered_before_it_continues(monkeypatch):
    delivered = MessageContent(
        parts=(TextPart("fix the test"), FilePart(path="/var/work/workspace/a.txt", name="a.txt"))
    )
    order: list[str] = []

    async def fake_delivery(user_sessions, user, session_id, conversation_id, text, **_):
        order.append("deliver")
        return delivered

    monkeypatch.setattr(sender_module, "deliver_before_message", fake_delivery)
    service = FakeUserSessions([_view(state=SessionState.STOPPED)])

    await MinionTurnSender._deliver(service, _message(), None, TurnSync("c-1", USER.id), _pick())

    assert order == ["deliver"]
    assert service.calls == [("continue", "s-1", delivered.with_options({"model": "m-1"}))]


async def test_a_new_session_whose_first_message_has_files_is_started_to_take_files_first(monkeypatch):
    monkeypatch.setattr(sender_module, "_has_files_to_send", lambda message: True)
    service = FakeUserSessions([])

    async def fake_delivery(user_sessions, user, session_id, conversation_id, text, **_):
        return MessageContent.of_text(text)

    monkeypatch.setattr(sender_module, "deliver_before_message", fake_delivery)

    await MinionTurnSender._deliver(service, _message(), None, sender_module.TurnSync("c-1", "u-1"), _pick())

    assert service.holds == [True]


async def test_a_new_session_with_no_files_is_started_without_the_hold():
    service = FakeUserSessions([])

    await MinionTurnSender._deliver(service, _message(), None, sender_module.TurnSync("c-1", "u-1"), _pick())

    assert service.holds == [False]


async def test_a_files_first_start_puts_the_files_after_the_sandbox_is_ready_and_before_the_task_is_released(
    monkeypatch,
):
    monkeypatch.setattr(sender_module, "_has_files_to_send", lambda message: True)
    service = FakeUserSessions([])

    async def fake_delivery(user_sessions, user, session_id, conversation_id, text, **_):
        service.order.append("deliver")
        return MessageContent(
            parts=(
                TextPart(text),
                TextPart("Workspace files:\n- a.txt is in the workspace at /var/work/workspace/a.txt"),
            )
        )

    monkeypatch.setattr(sender_module, "deliver_before_message", fake_delivery)
    turn = sender_module.TurnSync("c-1", "u-1")

    await MinionTurnSender._deliver(service, _message(), None, turn, _pick())

    assert service.order == ["wait", "deliver", "release"]  # the files go in while the task is held
    [(session_id, task)] = service.released
    assert session_id == "s-1"
    assert task is not None and task.startswith("fix the test") and "/var/work/workspace/a.txt" in task


async def test_a_sandbox_not_ready_in_time_releases_the_task_and_keeps_the_files_pending(monkeypatch):
    monkeypatch.setattr(sender_module, "_has_files_to_send", lambda message: True)
    service = FakeUserSessions([])
    service.accepting = False

    async def fake_delivery(*args, **kwargs):
        raise AssertionError("nothing is put into a sandbox that does not take messages")

    monkeypatch.setattr(sender_module, "deliver_before_message", fake_delivery)
    turn = sender_module.TurnSync("c-1", "u-1")

    await MinionTurnSender._deliver(service, _message(), None, turn, _pick())

    assert service.order == ["wait", "release"]
    assert service.released == [("s-1", None)]
    assert any("not ready" in note for note in turn.take_notices())


async def test_a_failing_delivery_still_releases_the_task(monkeypatch):
    monkeypatch.setattr(sender_module, "_has_files_to_send", lambda message: True)
    service = FakeUserSessions([])

    async def fake_delivery(*args, **kwargs):
        raise RuntimeError("blob store down")

    monkeypatch.setattr(sender_module, "deliver_before_message", fake_delivery)

    with pytest.raises(RuntimeError):
        await MinionTurnSender._deliver(service, _message(), None, sender_module.TurnSync("c-1", "u-1"), _pick())

    assert service.released == [("s-1", None)]
