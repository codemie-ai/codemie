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

"""P8: the legacy routes (``POST /assistants/{id}/model`` and ``.../model/tool-call/resume``) admit a turn in the
caller's own conversation the way ``/send`` does: the claim under the request uuid, 409 ``turn_running`` while a live
turn runs there (and ``/send`` loses the same way while a legacy turn runs), the claim released when the turn ends or
its start fails; a foreign or missing conversation is not claimed at all."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import BackgroundTasks
from starlette.requests import Request
from starlette.responses import StreamingResponse

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import AssistantChatRequest, BaseModelResponse
from codemie.core.thread import ThreadedGenerator
from codemie.rest_api.models.assistant import ToolCallResumeRequest
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.routers.assistant import execution
from codemie.rest_api.security.user import User
from codemie.service.conversation import assistant_turns
from codemie.service.conversation.assistant_turns import AssistantTurnSender
from codemie.service.conversation.turn_senders import TurnMessage
from codemie.service.conversation.turns import TURN_RUNNING_MSG, TURN_RUNNING_REASON, TurnRow, TurnRunning
from codemie.service.generation_manager import GenerationManager

pytestmark = pytest.mark.asyncio

OWNER = User(id="u-owner", username="owner", name="Owner")
STRANGER = User(id="u-other", username="other", name="Other")
OWN = "c-own"
FOREIGN = "c-foreign"
MISSING = "c-missing"


class Columns:
    """The ``turns`` module over in-memory rows; ``log`` records the claims and the clears."""

    def __init__(self) -> None:
        self.rows: dict[str, TurnRow] = {}
        self.states: dict[str, str] = {}
        self.log: list[tuple[str, str, str]] = []

    def claim(self, conversation_id, turn_id, source, owner, *, hold=False) -> None:  # noqa: ARG002 - the turns API
        if conversation_id == MISSING:
            raise LookupError(conversation_id)
        self.log.append(("claim", conversation_id, turn_id))
        if conversation_id in self.rows:
            raise TurnRunning("running")
        self.rows[conversation_id] = TurnRow(conversation_id, turn_id, source, owner, False)
        self.states[turn_id] = "held" if hold else "running"

    def release(self, turn_id) -> None:
        if self.states.get(turn_id) == "held":
            self.states[turn_id] = "running"

    def owned(self, turn_id):
        return SimpleNamespace(state=self.states[turn_id], fenced=False) if turn_id in self.states else None

    def read(self, conversation_id) -> TurnRow:
        return self.rows.get(conversation_id) or TurnRow(conversation_id, None, None, None, False)

    def end(self, conversation_id, turn_id) -> bool:
        self.log.append(("clear", conversation_id, turn_id))
        self.states.pop(turn_id, None)
        row = self.rows.get(conversation_id)
        if row is not None and row.turn_id == turn_id:
            del self.rows[conversation_id]
            return True
        return False

    def claims(self) -> list[tuple[str, str, str]]:
        return [entry for entry in self.log if entry[0] == "claim"]


@dataclass
class Executor:
    """``run_in_assistant_chat_executor`` as the legacy handler runs: the generator registers under the request uuid
    and unregisters when its stream ends; ``refuse`` raises before any generator (a guardrail or access error),
    ``plain`` answers without a stream, ``registers=False`` streams with no generator (A2A, hedged), ``starlette``
    answers with a real ``StreamingResponse`` (the handler's)."""

    refuse: Exception | None = None
    plain: bool = False
    registers: bool = True
    starlette: bool = False

    def __post_init__(self) -> None:
        self.request_ids: list[str] = []
        self.generators: list[ThreadedGenerator] = []

    async def __call__(self, fn, assistant, raw_request, request, user, *args: Any) -> Any:  # noqa: ARG002 - the executor's arguments
        request_id = raw_request.state.uuid
        self.request_ids.append(request_id)
        if self.refuse is not None:
            raise self.refuse
        if self.plain:
            return BaseModelResponse(generated="done")
        conversation_id = request.conversation_id
        generator = ThreadedGenerator(request_uuid=request_id, conversation_id=conversation_id)
        self.generators.append(generator)
        registers = self.registers
        if registers:
            GenerationManager().register(conversation_id, generator)

        async def body():
            try:
                yield '{"generated": "done", "last": true}'
            finally:
                if registers:
                    GenerationManager().unregister(conversation_id, generator)

        if self.starlette:
            return StreamingResponse(content=body(), media_type="application/x-ndjson")
        return SimpleNamespace(body_iterator=body())


@pytest.fixture(autouse=True)
def _inject_request_uuid():
    """Overrides the routers conftest's fixed ``request.state.uuid``: the turn id here is each request's own uuid."""


@pytest.fixture
def columns(monkeypatch) -> Columns:
    columns = Columns()
    monkeypatch.setattr(assistant_turns, "turns", columns)
    monkeypatch.setattr(assistant_turns.live_runtime, "listens_on_postgres", lambda: False)
    rows = {
        OWN: Conversation(id=OWN, conversation_id=OWN, user_id=OWNER.id, initial_assistant_id="a-1"),
        FOREIGN: Conversation(id=FOREIGN, conversation_id=FOREIGN, user_id=STRANGER.id, initial_assistant_id="a-1"),
    }
    monkeypatch.setattr(Conversation, "find_owner_ref", classmethod(lambda cls, id_: rows.get(id_)))
    monkeypatch.setattr(
        execution, "get_assistant_by_id_or_raise", lambda assistant_id: SimpleNamespace(id=assistant_id)
    )
    monkeypatch.setattr(execution, "_prepare_assistant_for_execution", lambda assistant, request, user: assistant)
    monkeypatch.setattr(execution, "_effective_hide_tool_outputs", lambda *args: False)
    return columns


@pytest.fixture
def executor(monkeypatch):
    def use(executor_: Executor) -> Executor:
        monkeypatch.setattr(execution, "run_in_assistant_chat_executor", executor_)
        return executor_

    return use


async def _waiting() -> None:
    return None


def _raw(uuid: str = "req-1") -> Request:
    state = {"uuid": uuid, "wait_for_disconnect": _waiting}
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": state})


async def _ask(conversation_id: str = OWN, user: User = OWNER, uuid: str = "req-1", background: Any = None) -> Any:
    request = AssistantChatRequest(text="hi", conversation_id=conversation_id)
    background = SimpleNamespace() if background is None else background
    return await execution.ask_assistant_by_id(_raw(uuid), "a-1", background, request, user, False, "standard")


async def _serve(response: Any, background: BackgroundTasks, *, disconnected: bool) -> list[bytes]:
    """Serve ``response`` as FastAPI and Starlette do (the route's ``background`` attached unless the response has
    its own; ASGI 2.0: the body races the disconnect listener, then the background runs); ``disconnected``: the
    client is gone before the first chunk is sent. The body chunks sent."""
    if response.background is None:
        response.background = background
    sent: list[bytes] = []
    gone = asyncio.Event()

    async def receive() -> dict[str, Any]:
        if not disconnected:
            await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if disconnected:
            await asyncio.Event().wait()  # the response start never goes out: the body is never read
        if message["type"] == "http.response.body":
            sent.append(message["body"])
            if not message.get("more_body"):
                gone.set()

    await asyncio.wait_for(response({"type": "http", "asgi": {"spec_version": "2.0"}}, receive, send), 3)
    return sent


async def _read(response: Any) -> list[Any]:
    return [chunk async for chunk in response.body_iterator]


def _busy(exc: ExtendedHTTPException) -> bool:
    return exc.code == 409 and exc.message == TURN_RUNNING_MSG and exc.details == {"reason": TURN_RUNNING_REASON}


async def test_a_legacy_request_while_a_live_turn_runs_in_its_own_conversation_is_409_turn_running(columns, executor):
    run = executor(Executor())
    columns.rows[OWN] = TurnRow(OWN, "r-live", "assistant", None, False)

    with pytest.raises(ExtendedHTTPException) as refused:
        await _ask()

    assert _busy(refused.value)
    assert run.request_ids == []
    assert columns.rows[OWN].turn_id == "r-live"


async def test_a_send_while_a_legacy_turn_runs_is_409_turn_running(columns, executor):
    executor(Executor())
    response = await _ask()  # the legacy turn holds the conversation until its stream ends
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {"uuid": "req-2"}})
    message = TurnMessage(
        conversation_id=OWN,
        assistant=SimpleNamespace(id="a-1", type="Chat"),
        user=OWNER,
        chat=AssistantChatRequest(text="hi"),
        request=request,
    )

    with pytest.raises(ExtendedHTTPException) as refused:
        await AssistantTurnSender().send(message)

    assert _busy(refused.value)
    await _read(response)
    assert OWN not in columns.rows


async def test_a_streamed_legacy_turn_is_claimed_once_and_released_when_its_generation_ends(columns, executor):
    run = executor(Executor())

    response = await _ask(uuid="req-7")

    assert columns.claims() == [("claim", OWN, "req-7")]
    assert columns.states["req-7"] == "running"  # released from held once its generator registered
    assert await _read(response) == ['{"generated": "done", "last": true}']
    assert columns.log[-1] == ("clear", OWN, "req-7") and OWN not in columns.rows
    assert run.request_ids == ["req-7"]


async def test_a_non_streamed_legacy_turn_releases_its_claim_with_the_answer(columns, executor):
    executor(Executor(plain=True))

    response = await _ask(uuid="req-3")

    assert isinstance(response, BaseModelResponse)
    assert columns.log == [("claim", OWN, "req-3"), ("clear", OWN, "req-3")]


async def test_an_error_before_the_stream_releases_the_claim_and_is_raised(columns, executor):
    """A guardrail or access refusal raised by the handler before any stream."""
    executor(Executor(refuse=ExtendedHTTPException(code=403, message="denied")))

    with pytest.raises(ExtendedHTTPException) as refused:
        await _ask(uuid="req-4")

    assert refused.value.code == 403
    assert columns.log == [("claim", OWN, "req-4"), ("clear", OWN, "req-4")]
    assert "req-4" not in GenerationManager()._on_end


async def test_a_stream_with_no_registered_generator_is_fenced_through_its_start_only(columns, executor):
    executor(Executor(registers=False))

    response = await _ask(uuid="req-5")

    assert columns.log == [("claim", OWN, "req-5"), ("clear", OWN, "req-5")]
    assert await _read(response) == ['{"generated": "done", "last": true}']


async def test_a_legacy_stream_closed_before_its_first_chunk_releases_the_claim_and_unregisters(columns, executor):
    run = executor(Executor(starlette=True))
    background = BackgroundTasks()
    ran: list[str] = []
    background.add_task(ran.append, "route task")

    response = await _ask(uuid="req-10", background=background)
    assert await _serve(response, background, disconnected=True) == []

    assert OWN not in columns.rows
    assert not GenerationManager().has_request(OWN, "req-10")
    assert run.generators[0].is_closed()
    assert "req-10" not in GenerationManager()._on_end
    assert ran == ["route task"]  # the route's own background tasks still run
    executor(Executor(plain=True))
    assert isinstance(await _ask(uuid="req-11"), BaseModelResponse)  # admitted, not 409
    assert columns.claims() == [("claim", OWN, "req-10"), ("claim", OWN, "req-11")]


async def test_a_legacy_stream_read_to_its_end_releases_the_claim_exactly_once(columns, executor):
    executor(Executor(starlette=True))
    background = BackgroundTasks()
    ran: list[str] = []
    background.add_task(ran.append, "route task")

    response = await _ask(uuid="req-12", background=background)
    assert await _serve(response, background, disconnected=False) == [b'{"generated": "done", "last": true}', b""]

    assert [entry for entry in columns.log if entry[0] == "clear"] == [("clear", OWN, "req-12")]
    assert OWN not in columns.rows
    assert not GenerationManager().has_request(OWN, "req-12")
    assert ran == ["route task"]


@pytest.mark.parametrize(("conversation_id", "user"), [(FOREIGN, OWNER), (MISSING, OWNER), (OWN, STRANGER)])
async def test_a_foreign_or_missing_conversation_is_not_claimed_and_the_owners_turn_is_untouched(
    columns, executor, conversation_id, user
):
    run = executor(Executor(plain=True))
    columns.rows[FOREIGN] = TurnRow(FOREIGN, "r-owner", "assistant", None, False)
    columns.rows[OWN] = TurnRow(OWN, "r-owner-own", "assistant", None, False)

    response = await _ask(conversation_id, user, uuid="req-6")

    assert isinstance(response, BaseModelResponse)
    assert columns.log == [] and run.request_ids == ["req-6"]
    assert columns.rows[FOREIGN].turn_id == "r-owner" and columns.rows[OWN].turn_id == "r-owner-own"


async def test_the_public_resume_is_admitted_and_the_internal_one_is_not(columns, executor):
    executor(Executor(plain=True))
    columns.rows[OWN] = TurnRow(OWN, "r-live", "assistant", None, False)
    request = ToolCallResumeRequest(conversation_id=OWN)

    with pytest.raises(ExtendedHTTPException) as refused:
        await execution.resume_assistant_tool_call(_raw("req-8"), "a-1", SimpleNamespace(), request, OWNER)
    admitted = await execution.resume_assistant_tool_call(
        _raw("req-9"), "a-1", SimpleNamespace(), request, OWNER, recorded=True, admitted=True
    )

    assert _busy(refused.value)
    assert isinstance(admitted, BaseModelResponse)
    assert columns.claims() == [("claim", OWN, "req-8")]


async def test_the_sender_claims_once_through_the_internal_chat(columns, monkeypatch):
    """``_chat_start`` runs the internal by-id function: the sender's claim is the only one."""
    calls: list[str] = []

    async def internal(raw_request, assistant_id, background, chat, user, **options):  # noqa: ARG001 - the signature
        calls.append(raw_request.state.uuid)
        return BaseModelResponse(generated="done")

    monkeypatch.setattr(execution, "ask_assistant_by_id_admitted", internal)
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {"uuid": "req-x"}})
    message = TurnMessage(
        conversation_id=OWN,
        assistant=SimpleNamespace(id="a-1", type="Chat"),
        user=OWNER,
        chat=AssistantChatRequest(text="hi", conversation_id=OWN),
        request=request,
    )

    lines = await AssistantTurnSender().send(message)
    await asyncio.wait_for(_read_lines(lines), 3)

    [turn_id] = calls
    assert columns.claims() == [("claim", OWN, turn_id)]


async def _read_lines(lines) -> list[str]:
    return [line async for line in lines]
