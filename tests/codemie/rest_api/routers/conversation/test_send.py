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

"""POST /v1/conversations/{conversation_id}/messages and /stop: owner and WRITE, the addressed assistant, the routing
by the turn sender registry (a registered sender, else the default: the assistant chat), and a stop that asks every
sender and then aborts the rest as /abort does (other generations, workflow executions, the interrupted entry)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from codemie.core.ability import Ability
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import app
from codemie.rest_api.models.conversation import Conversation
from codemie.core.thread import ThreadedGenerator
from codemie.rest_api.models.base import ConversationStatus
from codemie.rest_api.routers.conversation import send as send_router, streaming as streaming_router
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.conversation import assistant_turns, turn_senders, turns
from codemie.service.conversation.turns import TurnRow, TurnRunning
from codemie.service.generation_manager import GenerationManager

client = TestClient(app)
OWNER = User(id="u-owner", username="owner", name="Owner")
STRANGER = User(id="u-other", username="other", name="Other")
URL = "/v1/conversations/c-1/messages"
ASSISTANTS = {
    "a-chat": SimpleNamespace(id="a-chat", type="Chat"),
    "a-minion": SimpleNamespace(id="a-minion", type="CodeMinion"),
}
MINION_LINES = [
    {"frame_id": "codeminion:3:0", "generated_chunk": "hi", "last": False},
    {"frame_id": "codeminion:4:0", "last": True},
]


class FakeSender:
    def __init__(self, refuse: ExtendedHTTPException | None = None, lines: list[dict] | None = None) -> None:
        self.refuse = refuse
        self.lines = lines if lines is not None else MINION_LINES
        self.sent = []
        self.stopped = []

    async def stop(self, conversation_id, user, request):
        if self.refuse is not None:
            raise self.refuse
        self.stopped.append((conversation_id, user.id))

    async def send(self, message):
        if self.refuse is not None:
            raise self.refuse
        self.sent.append(message)

        async def lines():
            for line in self.lines:
                yield json.dumps(line) + "\n"

        return lines()


@pytest.fixture
def as_user():
    def _as(user: User) -> None:
        app.dependency_overrides[authenticate] = lambda: user

    yield _as
    app.dependency_overrides = {}


@pytest.fixture
def rows(monkeypatch):
    rows = {
        "c-1": Conversation(id="c-1", conversation_id="c-1", user_id=OWNER.id, initial_assistant_id="a-chat"),
        "c-minion": Conversation(
            id="c-minion", conversation_id="c-minion", user_id=OWNER.id, initial_assistant_id="a-minion"
        ),
        "c-flow": Conversation(
            id="c-flow",
            conversation_id="c-flow",
            user_id=OWNER.id,
            initial_assistant_id="wf-1",
            is_workflow_conversation=True,
        ),
    }
    monkeypatch.setattr(Conversation, "find_owner_ref", classmethod(lambda cls, id_: rows.get(id_)))

    def _assistant(assistant_id):
        if assistant_id not in ASSISTANTS:
            raise ExtendedHTTPException(code=404, message="Assistant not found")
        return ASSISTANTS[assistant_id]

    monkeypatch.setattr(send_router, "get_assistant_by_id_or_raise", _assistant)
    return rows


@pytest.fixture
def chat(monkeypatch):
    """The default sender (the assistant chat), recording what it was sent."""
    sender = FakeSender(lines=[{"frame_id": "assistant:0:0", "generated_chunk": "from the assistant", "last": True}])
    monkeypatch.setattr(turn_senders, "_DEFAULT", [sender])
    return sender


@pytest.fixture
def minion_sender(monkeypatch):
    sender = FakeSender()
    monkeypatch.setattr(turn_senders, "_SENDERS", {"CodeMinion": sender})
    return sender


def _lines(response) -> list[dict]:
    return [json.loads(line) for line in response.text.splitlines() if line]


def test_an_assistant_conversation_goes_to_the_default_sender(as_user, rows, chat, minion_sender):
    as_user(OWNER)

    response = client.post(URL, json={"text": "hello", "conversation_id": "ignored", "stream": False})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    assert _lines(response) == [{"frame_id": "assistant:0:0", "generated_chunk": "from the assistant", "last": True}]
    assert minion_sender.sent == []
    [message] = chat.sent
    assert (message.conversation_id, message.assistant.id, message.user.id) == ("c-1", "a-chat", OWNER.id)
    request = message.chat
    assert (request.conversation_id, request.text, request.stream, request.background_task) == (
        "c-1",
        "hello",
        True,
        False,
    )
    assert not hasattr(request, "assistant_id")


def test_the_whole_chat_request_reaches_the_sender(as_user, rows, chat):
    as_user(OWNER)

    client.post(URL, json={"text": "hi", "file_names": ["a.txt"], "llm_model": "gpt-x"})

    [message] = chat.sent
    assert (message.chat.file_names, message.chat.llm_model, message.text) == (["a.txt"], "gpt-x", "hi")


def test_the_body_assistant_id_picks_the_assistant(as_user, rows, chat, minion_sender):
    as_user(OWNER)
    ASSISTANTS["a-other"] = SimpleNamespace(id="a-other", type="Chat")
    try:
        client.post(URL, json={"text": "hi", "assistant_id": "a-other"})
    finally:
        del ASSISTANTS["a-other"]

    assert chat.sent[0].assistant.id == "a-other"


class Columns:
    """The turn columns of one conversation, in memory; ``log`` records the writes."""

    def __init__(self, busy: bool = False) -> None:
        self.busy = busy
        self.log: list[str] = []
        self.turn_id: str | None = None
        self.request_ids: list[str] = []

    def read(self, conversation_id) -> TurnRow:
        return TurnRow(conversation_id, self.turn_id, "assistant", None, False)

    def claim(self, conversation_id, turn_id, source, owner, *, hold=False) -> None:
        self.log.append("claim")
        if self.busy:
            raise TurnRunning("running")
        self.turn_id = turn_id

    def release(self, turn_id) -> None:
        pass

    def owned(self, turn_id) -> None:
        return None  # never fenced: the sender re-reads the row once the generator registered

    def end(self, conversation_id, turn_id) -> bool:
        return self.clear(conversation_id, turn_id)

    def clear(self, conversation_id, turn_id) -> bool:
        self.log.append("clear")
        return True


@pytest.fixture
def real_chat(monkeypatch):
    """The real default sender over in-memory turn columns and an assistant chat that streams two lines, its
    generator registered under the request id as the handler does."""
    from starlette.datastructures import State

    from codemie.rest_api.routers.assistant import execution

    # The routers' conftest answers every ``state.uuid`` with one fixed id; the sender sets its own on the request.
    conftest_getattr = State.__getattr__
    monkeypatch.setattr(
        State, "__getattr__", lambda self, key: self._state[key] if key in self._state else conftest_getattr(self, key)
    )
    columns = Columns()
    monkeypatch.setattr(assistant_turns, "turns", columns)
    monkeypatch.setattr(assistant_turns.live_runtime, "listens_on_postgres", lambda: False)
    monkeypatch.setattr(turn_senders, "_DEFAULT", [assistant_turns.AssistantTurnSender()])

    async def ask(raw_request, assistant_id, background, chat_request, user, **options):
        generator = ThreadedGenerator(request_uuid=raw_request.state.uuid, conversation_id="c-1")
        GenerationManager().register("c-1", generator)

        async def body():
            try:
                for chunk in ({"generated_chunk": "hi", "last": False}, {"generated": "hi", "last": True}):
                    generator.send(json.dumps(chunk))  # as the agent sends, read back off the generator's queue
                    yield generator.get(timeout=1)
            finally:
                GenerationManager().unregister("c-1", generator)

        columns.request_ids.append(raw_request.state.uuid)
        return SimpleNamespace(body_iterator=body())

    monkeypatch.setattr(execution, "ask_assistant_by_id_admitted", ask)
    return columns


def test_the_default_sender_streams_the_generations_lines(as_user, rows, real_chat):
    """The wire contract (AC10): NDJSON, each line the generation's own result stamped with ``frame_id``
    ``assistant:<turn_id>:<n>``, the first carrying ``history_ref``; no keep-alive, the last ``last``; the turn is
    claimed and cleared."""
    as_user(OWNER)

    response = client.post(URL, json={"text": "hello"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    [turn_id] = real_chat.request_ids
    assert _lines(response) == [
        {
            "generated_chunk": "hi",
            "last": False,
            "frame_id": f"assistant:{turn_id}:0",
            "history_ref": {"kind": "assistant", "ref": turn_id},
        },
        {"generated": "hi", "last": True, "frame_id": f"assistant:{turn_id}:1"},
    ]
    assert real_chat.log == ["claim", "clear"]


def test_a_non_streaming_a2a_reply_is_one_terminal_line(as_user, rows, real_chat, monkeypatch):
    """P6: an A2A assistant answers /send without a stream (a BaseModelResponse): one stamped final line."""
    from codemie.core.models import BaseModelResponse
    from codemie.rest_api.routers.assistant import execution

    async def ask(raw_request, assistant_id, background, chat_request, user, **options):
        real_chat.request_ids.append(raw_request.state.uuid)
        return BaseModelResponse(generated="done", time_elapsed=0.5)

    monkeypatch.setattr(execution, "ask_assistant_by_id_admitted", ask)
    as_user(OWNER)

    response = client.post(URL, json={"text": "hello"})

    assert response.status_code == 200
    [turn_id] = real_chat.request_ids
    [line] = _lines(response)
    assert line["generated"] == "done" and line["last"] is True and line["frame_id"] == f"assistant:{turn_id}:x0"
    assert real_chat.log == ["claim", "clear"]


def test_a_send_while_a_live_turn_runs_is_409_turn_running(as_user, rows, real_chat):
    as_user(OWNER)
    real_chat.busy = True

    response = client.post(URL, json={"text": "hello"})

    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"reason": "turn_running"}


def test_a_malformed_body_is_422(as_user, rows, real_chat):
    as_user(OWNER)

    assert client.post(URL, json={"text": ["not", "text"]}).status_code == 422
    assert real_chat.log == []


class ClosableLines:
    """A sender's lines; records whether the response closed them."""

    def __init__(self) -> None:
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


def test_the_response_closes_the_senders_lines_after_it_ends(as_user, rows, chat, monkeypatch):
    """CR-005: a body the client never read is closed by the response, so the sender ends its turn."""
    lines = ClosableLines()

    async def send(message):
        return lines

    monkeypatch.setattr(chat, "send", send)
    as_user(OWNER)

    response = client.post(URL, json={"text": "hello"})

    assert response.status_code == 200 and lines.closed is True


def test_a_minion_conversation_goes_to_its_registered_sender(as_user, rows, chat, minion_sender):
    as_user(OWNER)

    response = client.post("/v1/conversations/c-minion/messages", json={"text": "fix the test"})

    assert response.status_code == 200
    assert response.headers["x-accel-buffering"] == "no"
    assert [line["frame_id"] for line in _lines(response)] == ["codeminion:3:0", "codeminion:4:0"]
    assert chat.sent == []
    [message] = minion_sender.sent
    assert (message.conversation_id, message.assistant.id, message.user.id, message.text) == (
        "c-minion",
        "a-minion",
        OWNER.id,
        "fix the test",
    )


def test_no_sender_at_all_is_503(as_user, rows, monkeypatch):
    as_user(OWNER)
    monkeypatch.setattr(turn_senders, "_DEFAULT", [])
    monkeypatch.setattr(turn_senders, "_SENDERS", {})

    assert client.post(URL, json={"text": "hi"}).status_code == 503


def test_a_sender_refusal_is_its_http_answer(as_user, rows, chat, monkeypatch):
    as_user(OWNER)
    refusing = FakeSender(refuse=ExtendedHTTPException(code=409, message="busy", details={"reason": "busy"}))
    monkeypatch.setattr(turn_senders, "_SENDERS", {"CodeMinion": refusing})

    response = client.post("/v1/conversations/c-minion/messages", json={"text": "again"})

    assert response.status_code == 409


def test_missing_conversation_is_404(as_user, rows, chat):
    as_user(OWNER)

    assert client.post("/v1/conversations/c-missing/messages", json={"text": "hi"}).status_code == 404
    assert chat.sent == []


def test_non_owner_is_404(as_user, rows, chat, minion_sender):
    as_user(STRANGER)

    assert client.post(URL, json={"text": "hi"}).status_code == 404
    assert client.post("/v1/conversations/c-minion/messages", json={"text": "hi"}).status_code == 404
    assert chat.sent == [] and minion_sender.sent == []


def test_denied_write_is_403(as_user, rows, chat, monkeypatch):
    as_user(OWNER)
    monkeypatch.setattr(Ability, "can", lambda self, action, instance: False)

    assert client.post(URL, json={"text": "hi"}).status_code == 403
    assert chat.sent == []


def test_unknown_assistant_is_404(as_user, rows, chat):
    as_user(OWNER)

    assert client.post(URL, json={"text": "hi", "assistant_id": "a-gone"}).status_code == 404


def test_a_workflow_conversation_without_an_assistant_is_422(as_user, rows, chat):
    as_user(OWNER)

    assert client.post("/v1/conversations/c-flow/messages", json={"text": "hi"}).status_code == 422
    assert chat.sent == []


# --- stop --------------------------------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def the_rest(monkeypatch):
    """What the stop aborts beyond the senders: the workflow executions (recorded) and the stored conversation."""
    aborted_workflows: list[str] = []
    stored: dict[str, Conversation] = {}

    def abort_by_conversation_id(conversation_id, user):
        aborted_workflows.append(conversation_id)
        return (1, 0)

    monkeypatch.setattr(streaming_router.WorkflowExecutionService, "abort_by_conversation_id", abort_by_conversation_id)
    monkeypatch.setattr(streaming_router.Conversation, "find_by_id", classmethod(lambda cls, id_: stored.get(id_)))
    return SimpleNamespace(workflows=aborted_workflows, stored=stored)


def test_stop_of_a_workflow_conversation_aborts_the_workflow_and_marks_the_entry_interrupted(
    as_user, rows, chat, the_rest, monkeypatch
):
    """Review AR-1: /stop does what /abort did (the UI calls /stop for every kind)."""
    as_user(OWNER)
    entry = SimpleNamespace(in_progress=True, status="success")
    flow = SimpleNamespace(history=[entry], updated=0)
    flow.update = lambda: setattr(flow, "updated", flow.updated + 1)
    the_rest.stored["c-flow"] = flow

    response = client.post("/v1/conversations/c-flow/stop")

    assert response.status_code == 200
    assert the_rest.workflows == ["c-flow"]
    assert (entry.in_progress, entry.status, flow.updated) == (False, ConversationStatus.INTERRUPTED.value, 1)
    assert chat.stopped == [("c-flow", OWNER.id)]


def test_stop_aborts_other_generations_but_leaves_a_server_turn_to_its_flag(as_user, rows, chat, monkeypatch):
    """A generation on the routes kept for API clients is aborted here; a turn this pod claimed (``turns.owned_here``)
    stops on its own flag, never cut by the conversation-wide abort."""
    as_user(OWNER)
    old_route = ThreadedGenerator(request_uuid="r-old", conversation_id="c-1")
    server_turn = ThreadedGenerator(request_uuid="r-turn", conversation_id="c-1")
    manager = GenerationManager()
    manager.register("c-1", old_route)
    manager.register("c-1", server_turn)
    monkeypatch.setattr(turns, "_TURNS", {"r-turn": turns.OwnedTurn("c-1", "assistant", turns.TurnState.RUNNING)})
    try:
        assert client.post("/v1/conversations/c-1/stop").status_code == 200

        assert old_route.is_closed() is True
        assert server_turn.is_closed() is False
    finally:
        manager.unregister("c-1", server_turn)


@pytest.mark.parametrize("conversation_id", ["c-1", "c-minion", "c-flow"])
def test_stop_asks_every_registered_sender(as_user, rows, chat, minion_sender, conversation_id):
    as_user(OWNER)

    response = client.post(f"/v1/conversations/{conversation_id}/stop")

    assert response.status_code == 200
    assert chat.stopped == [(conversation_id, OWNER.id)]
    assert minion_sender.stopped == [(conversation_id, OWNER.id)]


def test_stop_does_not_need_the_conversation_assistant(as_user, rows, chat):
    as_user(OWNER)
    rows["c-1"].initial_assistant_id = "a-gone"

    assert client.post("/v1/conversations/c-1/stop").status_code == 200
    assert chat.stopped == [("c-1", OWNER.id)]


def test_a_refused_stop_is_raised_after_every_sender_was_asked(as_user, rows, chat, monkeypatch):
    as_user(OWNER)
    first = ExtendedHTTPException(code=409, message="busy", details={"reason": "busy"})
    later = FakeSender()
    monkeypatch.setattr(
        turn_senders,
        "_SENDERS",
        {
            "CodeMinion": FakeSender(refuse=first),
            "Other": FakeSender(refuse=ExtendedHTTPException(code=423, message="locked")),
            "Third": later,
        },
    )

    response = client.post("/v1/conversations/c-minion/stop")

    assert response.status_code == 409
    assert chat.stopped == [("c-minion", OWNER.id)]
    assert later.stopped == [("c-minion", OWNER.id)]


def test_stop_is_owner_and_write_only(as_user, rows, chat, minion_sender, monkeypatch):
    as_user(STRANGER)
    assert client.post("/v1/conversations/c-1/stop").status_code == 404
    assert client.post("/v1/conversations/c-missing/stop").status_code == 404

    as_user(OWNER)
    monkeypatch.setattr(Ability, "can", lambda self, action, instance: False)
    assert client.post("/v1/conversations/c-minion/stop").status_code == 403
    assert chat.stopped == [] and minion_sender.stopped == []


def test_abort_is_the_same_stop_and_reaches_every_sender(as_user, rows, chat, minion_sender, the_rest):
    """/abort runs the one stop function too: it now stops a CodeMinion's session as /stop does."""
    as_user(OWNER)
    the_rest.stored["c-minion"] = rows["c-minion"]

    response = client.post("/v1/conversations/c-minion/abort")

    assert response.status_code == 200
    assert chat.stopped == [("c-minion", OWNER.id)]
    assert minion_sender.stopped == [("c-minion", OWNER.id)]
    assert the_rest.workflows == ["c-minion"]


class InterruptibleFakeSender(FakeSender):
    def __init__(self, refuse: ExtendedHTTPException | None = None) -> None:
        super().__init__(refuse=refuse)
        self.interrupted: list[tuple[str, str]] = []

    async def interrupt(self, conversation_id, user, request):
        if self.refuse is not None:
            raise self.refuse
        self.interrupted.append((conversation_id, user.id))


@pytest.mark.parametrize("payload", [None, {}, {"scope": "session"}], ids=["no-body", "empty-body", "session"])
def test_stop_default_and_session_scope_calls_stop_not_interrupt(as_user, rows, chat, monkeypatch, payload):
    as_user(OWNER)
    minion = InterruptibleFakeSender()
    monkeypatch.setattr(turn_senders, "_SENDERS", {"CodeMinion": minion})

    kwargs = {"json": payload} if payload is not None else {}
    response = client.post("/v1/conversations/c-minion/stop", **kwargs)

    assert response.status_code == 200
    assert chat.stopped == [("c-minion", OWNER.id)]
    assert minion.stopped == [("c-minion", OWNER.id)]
    assert minion.interrupted == []


def test_stop_turn_scope_calls_interrupt_and_falls_back_to_stop(as_user, rows, chat, monkeypatch):
    as_user(OWNER)
    minion = InterruptibleFakeSender()
    monkeypatch.setattr(turn_senders, "_SENDERS", {"CodeMinion": minion})

    response = client.post("/v1/conversations/c-minion/stop", json={"scope": "turn"})

    assert response.status_code == 200
    assert minion.interrupted == [("c-minion", OWNER.id)]
    assert minion.stopped == []
    # Default sender has no interrupt method -> falls back to stop.
    assert chat.stopped == [("c-minion", OWNER.id)]


def test_stop_invalid_scope_returns_422(as_user, rows, chat, minion_sender):
    as_user(OWNER)

    response = client.post("/v1/conversations/c-minion/stop", json={"scope": "background"})

    assert response.status_code == 422
    assert chat.stopped == [] and minion_sender.stopped == []


@pytest.mark.parametrize(
    "body_extra,headers",
    [({"stream_format": "sse"}, {}), ({}, {"Accept": "text/event-stream"})],
    ids=["body-field", "accept-header"],
)
def test_the_conversation_stream_is_always_ndjson(as_user, rows, chat, body_extra, headers):
    from codemie.rest_api.sse_adapter import negotiate

    as_user(OWNER)

    response = client.post(URL, json={"text": "hello", **body_extra}, headers=headers)

    assert response.headers["content-type"].startswith("application/x-ndjson")
    assert _lines(response)
    [message] = chat.sent
    assert message.chat.stream_format == "ndjson"
    assert negotiate(message.chat.stream, message.chat.stream_format, headers.get("Accept")) is False


def test_the_conversation_request_schema_hides_stream_format():
    from codemie.rest_api.routers.conversation.send import ConversationMessageRequest

    properties = ConversationMessageRequest.model_json_schema(by_alias=True)["properties"]
    assert "streamFormat" not in properties and "stream_format" not in properties
    assert "text" in properties
