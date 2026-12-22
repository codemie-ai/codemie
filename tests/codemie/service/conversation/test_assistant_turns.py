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

"""Assistant turns: the ``assistant`` live source over in-memory turn columns (no ``turn_frames``; ``running`` while
the turn is alive, ``stopping`` once its stop is requested, idle otherwise, never clearing a dead turn) and the default
turn sender over in-memory turn columns and a stand-in assistant chat (``send`` claims the turn under the generation's request id, streams the
generation's own NDJSON lines and clears the turn when the generation ends, however it ends; 409 while a live turn
runs; ``stop`` flags the turn, or clears a dead one)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.errors import AgentErrorDetails, ToolErrorDetails
from codemie.core.error_constants import ErrorCode
from codemie.core.models import AssistantChatRequest, BaseModelResponse
from codemie.core.thread import ThreadedGenerator
from codemie.service.conversation import assistant_turns
from codemie.service.conversation.assistant_turns import AssistantFeedSource, AssistantTurnSender
from codemie.service.conversation.turn_senders import TurnMessage
from codemie.service.conversation.turns import TurnRow, TurnRunning
from codemie.service.generation_manager import GenerationManager

pytestmark = pytest.mark.asyncio

CONVERSATION = "c-1"


@dataclass
class Ref:
    id: str


# --- the default turn sender -----------------------------------------------------------------------------------------


class FakeColumns:
    """The ``turns`` module over one in-memory row; ``log`` records every write (the claim and the clear)."""

    def __init__(self, live: bool = True) -> None:
        self.row: TurnRow | None = None
        self.live = live
        self.log: list[tuple] = []
        self.checked: list[TurnRow] = []
        self.states: dict[str, str] = {}  # the turn registry: request id -> held, running or ended
        self.fenced: set[str] = set()
        self.reads = 0

    def read(self, conversation_id) -> TurnRow:
        self.reads += 1
        return self.row if self.row is not None else TurnRow(conversation_id, None, None, None, False)

    def claim(self, conversation_id, turn_id, source, owner, *, hold=False) -> None:
        self.log.append(("claim", conversation_id, turn_id, source, owner))
        if self.row is not None:
            raise TurnRunning("running")
        self.row = TurnRow(conversation_id, turn_id, source, owner, False)
        self.states[turn_id] = "held" if hold else "running"

    def release(self, turn_id) -> None:
        if self.states.get(turn_id) == "held":
            self.states[turn_id] = "running"

    def owned(self, turn_id):
        if turn_id not in self.states:
            return None
        return SimpleNamespace(state=self.states[turn_id], fenced=turn_id in self.fenced)

    def fence(self, source) -> dict[str, str]:  # noqa: ARG002 - one source here
        self.fenced |= set(self.states)
        return {turn_id: CONVERSATION for turn_id in self.states}

    def held(self, turn_id) -> bool:
        return self.states.get(turn_id) == "held"

    def end(self, conversation_id, turn_id) -> bool:
        if turn_id in self.states:
            self.states[turn_id] = "ended"
        return self.clear(conversation_id, turn_id)

    def clear(self, conversation_id, turn_id) -> bool:
        self.log.append(("clear", conversation_id, turn_id))
        self.states.pop(turn_id, None)
        if self.row is not None and self.row.turn_id == turn_id:
            self.row = None
            return True
        return False

    def request_stop(self, conversation_id, source=None) -> TurnRow:
        self.log.append(("request_stop", conversation_id))
        if self.row is None:
            return TurnRow(conversation_id, None, None, None, False)
        if source is not None and self.row.source != source:  # another source's turn: unchanged
            return self.row
        self.row = replace(self.row, stop_requested=True)
        return self.row

    def alive(self, row: TurnRow) -> bool:
        self.checked.append(row)
        return row.turn_id is not None and self.live

    def writes(self) -> list[str]:
        return [entry[0] for entry in self.log]


class Chat:
    """The assistant chat as the handler runs it: the generator registers under ``raw_request.state.uuid``, streams
    its chunks and unregisters when its stream ends, however it ends (``_serve_data``'s ``finally``); an abort closes
    it. ``refuse`` raises at the start, before any generator exists; ``plain`` answers with a non-streamed body."""

    def __init__(
        self,
        chunks=(),
        refuse: Exception | None = None,
        plain: bytes | None = None,
        registers: bool = True,
        during_start=None,
        via_generator: bool = False,
        history_key: str | None = None,
        reply: Any = None,
    ) -> None:
        self.reply = reply
        self.chunks = list(chunks)
        self.refuse = refuse
        self.plain = plain
        self.registers = registers
        self.during_start = during_start
        self.via_generator = via_generator
        self.history_key = history_key
        self.request_ids: list[str] = []
        self.on_end_before_start: list[bool] = []
        self.held_during_start: list[bool] = []
        self.generators: list[ThreadedGenerator] = []
        self.after: list[str] = []

    async def __call__(self, raw_request, assistant_id, background, chat, user, **options):
        request_id = raw_request.state.uuid
        self.request_ids.append(request_id)
        self.on_end_before_start.append(request_id in GenerationManager()._on_end)
        self.held_during_start.append(assistant_turns.turns.held(request_id))  # the FakeColumns registry
        if self.during_start is not None:
            self.during_start()
        if self.refuse is not None:
            raise self.refuse
        if self.reply is not None:
            return self.reply
        if self.plain is not None:
            return SimpleNamespace(body=self.plain)
        generator = ThreadedGenerator(request_uuid=request_id, conversation_id=CONVERSATION)
        generator.history_key = self.history_key
        self.generators.append(generator)
        if self.registers:
            GenerationManager().register(CONVERSATION, generator)
        background.add_task(self._after)
        chunks = self.chunks
        registers = self.registers
        via_generator = self.via_generator

        async def body():
            try:
                for chunk in chunks:
                    await asyncio.sleep(0)
                    if generator.is_closed():
                        break
                    if isinstance(chunk, Exception):
                        raise chunk
                    if via_generator:  # sent through the generator, as the agent does, and read back off its queue
                        generator.send(chunk)
                        yield generator.get(timeout=1)
                    else:
                        yield chunk
            finally:
                if registers:
                    GenerationManager().unregister(CONVERSATION, generator)

        return SimpleNamespace(body_iterator=body())

    async def _after(self) -> None:
        self.after.append("after")


def _line(text: str, last: bool = False) -> str:
    return json.dumps({"generated_chunk": text, "last": last})


@pytest.fixture
def columns(monkeypatch) -> FakeColumns:
    columns = FakeColumns()
    monkeypatch.setattr(assistant_turns, "turns", columns)
    monkeypatch.setattr(assistant_turns.live_runtime, "listens_on_postgres", lambda: False)
    return columns


@pytest.fixture
def chat(monkeypatch):
    from codemie.rest_api.routers.assistant import execution

    def use(chat_: Chat) -> Chat:
        monkeypatch.setattr(execution, "ask_assistant_by_id_admitted", chat_)
        return chat_

    return use


def _message(user_id: str = "u-1") -> TurnMessage:
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {"uuid": "req-9"}})
    return TurnMessage(
        conversation_id=CONVERSATION,
        assistant=SimpleNamespace(id="a-1", type="Chat"),
        user=SimpleNamespace(id=user_id),
        chat=AssistantChatRequest(text="hi"),
        request=request,
    )


async def _collect(lines) -> list[str]:
    return [chunk async for chunk in lines]


async def _settled() -> None:
    """Let the work scheduled after a stream (its background tasks) run."""
    for _ in range(5):
        await asyncio.sleep(0)


async def test_send_streams_the_generations_own_lines_and_writes_only_the_claim_and_the_clear(columns, chat):
    """AC1, AC3, AC10: the lines are the generation's, each chunk sent through the generator stamped with
    ``frame_id`` ``assistant:<turn_id>:<n>``, the first carrying ``history_ref``; no keep-alive, the last ``last``;
    the database sees the start and the clear of the turn and nothing else."""
    chunks = [_line("one"), _line("two"), _line("", last=True)]
    assistant = chat(Chat(chunks, via_generator=True))

    lines = await AssistantTurnSender().send(_message())
    sent = await asyncio.wait_for(_collect(lines), 3)

    [request_id] = assistant.request_ids
    frames = [json.loads(line) for line in sent]
    assert all(line.endswith("\n") for line in sent)
    assert [frame["frame_id"] for frame in frames] == [f"assistant:{request_id}:{n}" for n in range(3)]
    assert frames[0]["history_ref"] == {"kind": "assistant", "ref": request_id}
    assert all("history_ref" not in frame for frame in frames[1:])
    assert [frame["generated_chunk"] for frame in frames] == ["one", "two", ""] and frames[-1]["last"] is True
    assert columns.log == [
        ("claim", CONVERSATION, request_id, "assistant", None),
        ("clear", CONVERSATION, request_id),
    ]
    assert columns.row is None


async def test_lines_that_bypassed_the_generator_get_unmirrored_frame_ids(columns, chat):
    """AC10: a line the generator never sent (a timeout-style line of the handler) is not mirrored by the live text:
    it gets ``assistant:<turn_id>:x<k>``."""
    assistant = chat(Chat([_line("one"), _line("", last=True)]))

    sent = await _collect(await AssistantTurnSender().send(_message()))

    [request_id] = assistant.request_ids
    frames = [json.loads(line) for line in sent]
    assert [frame["frame_id"] for frame in frames] == [f"assistant:{request_id}:x0", f"assistant:{request_id}:x1"]
    assert frames[0]["history_ref"] == {"kind": "assistant", "ref": request_id}


async def test_a_line_with_a_frame_id_keeps_it_and_a_non_object_line_passes_unchanged(columns, chat):
    chunks = [json.dumps({"frame_id": "kept", "generated_chunk": "a"}), "not json", _line("", last=True)]
    assistant = chat(Chat(chunks))

    sent = await _collect(await AssistantTurnSender().send(_message()))

    [request_id] = assistant.request_ids
    assert json.loads(sent[0])["frame_id"] == "kept"
    assert sent[1] == "not json\n"
    assert json.loads(sent[2])["frame_id"] == f"assistant:{request_id}:x0"  # k counts the unmirrored frames


async def test_a_non_json_chunk_sent_through_the_generator_passes_unchanged(columns, chat):
    chat(Chat(["plain text", _line("", last=True)], via_generator=True))

    sent = await _collect(await AssistantTurnSender().send(_message()))

    assert sent[0] == "plain text\n"


async def test_the_stamper_sets_the_frame_id_unless_present_and_passes_other_chunks():
    stamp = assistant_turns.frame_stamper("t-1")

    assert json.loads(stamp(_line("a"), 4)) == {"generated_chunk": "a", "last": False, "frame_id": "assistant:t-1:4"}
    assert json.loads(stamp(json.dumps({"frame_id": "kept"}), 4)) == {"frame_id": "kept"}
    assert stamp("not json", 4) == "not json"
    assert stamp("[1, 2]", 4) == "[1, 2]"


async def test_the_history_ref_uses_the_generators_history_key(columns, chat):
    """A resumed turn keeps its own turn id in the frame ids; ``history_ref`` names the paused entry's key."""
    assistant = chat(Chat([_line("one", last=True)], via_generator=True, history_key="paused-req"))

    sent = await _collect(await AssistantTurnSender().send(_message()))

    [request_id] = assistant.request_ids
    frame = json.loads(sent[0])
    assert frame["frame_id"] == f"assistant:{request_id}:0"
    assert frame["history_ref"] == {"kind": "assistant", "ref": "paused-req"}


async def test_the_generator_registration_wakes_local_events_waiters_of_the_conversation(columns, chat, monkeypatch):
    """Behavior 7: the registration wakes local ``/events`` waiters of the conversation, with no NOTIFY."""
    from codemie.service.feed_wake import conversation_key

    woken: list[str] = []
    monkeypatch.setattr(assistant_turns, "wake_local_threadsafe", woken.append)
    chat(Chat([_line("one", last=True)], via_generator=True))

    await _collect(await AssistantTurnSender().send(_message()))

    assert woken == [conversation_key(CONVERSATION)]


async def test_the_turn_id_is_a_fresh_request_id_the_generation_registers_under(columns, chat):
    """The claimed id is the generation's request id (an abort by request id never touches a later turn), not the
    caller's request id, which a client may set (``X-Request-ID``)."""
    assistant = chat(Chat([_line("x", last=True)]))

    await _collect(await AssistantTurnSender().send(_message()))
    await _collect(await AssistantTurnSender().send(_message()))

    first, second = assistant.request_ids
    assert first != second and "req-9" not in (first, second)
    assert [entry[2] for entry in columns.log if entry[0] == "claim"] == [first, second]


async def test_the_clear_is_registered_on_the_generation_end_before_the_start(columns, chat):
    assistant = chat(Chat([_line("x", last=True)]))

    await _collect(await AssistantTurnSender().send(_message()))

    assert assistant.on_end_before_start == [True]


@pytest.mark.parametrize("listens", [True, False])
async def test_the_turn_owner_is_this_process_key_on_postgres_else_none(columns, chat, monkeypatch, listens):
    """AC6: on PostgreSQL the turn starts with this process's key even while the listener does not hold the lock;
    AC7: elsewhere with no owner."""
    monkeypatch.setattr(assistant_turns.live_runtime, "listens_on_postgres", lambda: listens)
    monkeypatch.setattr(assistant_turns.process_lock, "PROCESS_KEY", 4242)
    monkeypatch.setattr(assistant_turns.process_lock, "_held", False)
    chat(Chat([_line("x", last=True)]))

    await _collect(await AssistantTurnSender().send(_message()))

    [claim] = [entry for entry in columns.log if entry[0] == "claim"]
    assert claim[4] == (4242 if listens else None)


async def test_a_start_that_raises_clears_the_turn_and_is_raised(columns, chat):
    """AC16: no generator exists, so its end never comes: the sender clears the turn itself."""
    assistant = chat(Chat(refuse=ExtendedHTTPException(code=403, message="Access denied")))

    with pytest.raises(ExtendedHTTPException) as refused:
        await AssistantTurnSender().send(_message())

    [request_id] = assistant.request_ids
    assert refused.value.code == 403
    assert columns.log[-1] == ("clear", CONVERSATION, request_id) and columns.row is None
    assert request_id not in GenerationManager()._on_end
    assert request_id not in GenerationManager()._on_register


async def test_a_non_streamed_answer_is_one_line_and_clears_the_turn(columns, chat):
    """A start that answers without a stream registered no generator: the turn is cleared at once."""
    assistant = chat(Chat(plain=b'{"generated": "plain", "last": true}'))

    sent = await _collect(await AssistantTurnSender().send(_message()))

    [request_id] = assistant.request_ids
    assert [json.loads(line) for line in sent] == [
        {
            "generated": "plain",
            "last": True,
            "frame_id": f"assistant:{request_id}:x0",
            "history_ref": {"kind": "assistant", "ref": request_id},
        }
    ]
    assert columns.writes() == ["claim", "clear"] and columns.row is None
    assert request_id not in GenerationManager()._on_register


async def test_a_non_streamed_adapter_answer_is_one_stamped_terminal_line(columns, chat):
    """A non-streaming A2A reply (a BaseModelResponse, no body_iterator and no body) is one final line."""
    assistant = chat(Chat(reply=BaseModelResponse(generated="adapter answer", time_elapsed=1.5)))

    sent = await _collect(await AssistantTurnSender().send(_message()))

    [request_id] = assistant.request_ids
    [line] = [json.loads(entry) for entry in sent]
    assert line["generated"] == "adapter answer" and line["last"] is True and line["time_elapsed"] == 1.5
    assert line["frame_id"] == f"assistant:{request_id}:x0"
    assert columns.writes() == ["claim", "clear"] and columns.row is None


async def test_a_failed_adapter_reply_is_one_failed_line_with_the_errors(columns, chat):
    tool_error = ToolErrorDetails(tool_name="jira", error_code=ErrorCode.TOOL_TIMEOUT, message="jira timed out")
    reply = BaseModelResponse(
        success=False,
        agent_error=AgentErrorDetails(error_code=ErrorCode.AGENT_TOKEN_LIMIT, message="token limit"),
        tool_errors=[tool_error],
    )
    chat(Chat(reply=reply))

    sent = await _collect(await AssistantTurnSender().send(_message()))

    [line] = [json.loads(entry) for entry in sent]
    assert line["success"] is False and line["last"] is True and line["generated_chunk"] == "token limit"
    assert line["execution_error"] == "agent_token_limit"
    assert line["error_details"]["agent_error"]["message"] == "token limit"
    assert [e["tool_name"] for e in line["error_details"]["tool_errors"]] == ["jira"]


async def test_a_failed_adapter_reply_without_an_agent_error_takes_the_tool_error(columns, chat):
    tool_error = ToolErrorDetails(tool_name="jira", error_code=ErrorCode.TOOL_TIMEOUT, message="jira timed out")
    chat(Chat(reply=BaseModelResponse(success=False, tool_errors=[tool_error])))

    [line] = [json.loads(entry) for entry in await _collect(await AssistantTurnSender().send(_message()))]

    assert line["execution_error"] == "tool_timeout" and line["generated_chunk"] == "jira timed out"


async def test_a_failed_adapter_reply_without_an_agent_error_carries_the_generated_text(columns, chat):
    tool_error = ToolErrorDetails(tool_name="jira", error_code=ErrorCode.TOOL_TIMEOUT, message="jira timed out")
    chat(Chat(reply=BaseModelResponse(success=False, generated="partial answer", tool_errors=[tool_error])))

    [line] = [json.loads(entry) for entry in await _collect(await AssistantTurnSender().send(_message()))]

    assert line["generated_chunk"] == "partial answer" and line["execution_error"] == "tool_timeout"
    assert [e["tool_name"] for e in line["error_details"]["tool_errors"]] == ["jira"]


async def test_a_failed_adapter_reply_with_no_error_detail_is_an_internal_error(columns, chat):
    chat(Chat(reply=BaseModelResponse(success=False)))

    [line] = [json.loads(entry) for entry in await _collect(await AssistantTurnSender().send(_message()))]

    assert line["execution_error"] == "agent_internal_error" and line["last"] is True and line["generated_chunk"]


async def test_an_adapter_reply_with_an_agent_error_but_success_is_failed(columns, chat):
    reply = BaseModelResponse(
        generated="partial", agent_error=AgentErrorDetails(error_code=ErrorCode.AGENT_TIMEOUT, message="timed out")
    )
    chat(Chat(reply=reply))

    [line] = [json.loads(entry) for entry in await _collect(await AssistantTurnSender().send(_message()))]

    assert line["success"] is False and line["execution_error"] == "agent_timeout"


async def test_a_generation_that_fails_clears_the_turn(columns, chat):
    chat(Chat([_line("one"), RuntimeError("model down")]))

    lines = await AssistantTurnSender().send(_message())
    with pytest.raises(RuntimeError):
        await _collect(lines)

    assert columns.writes() == ["claim", "clear"] and columns.row is None


async def test_an_aborted_generation_clears_the_turn(columns, chat):
    assistant = chat(Chat([_line("one"), _line("two"), _line("three", last=True)]))

    lines = await AssistantTurnSender().send(_message())
    first = await lines.__anext__()
    GenerationManager().abort(CONVERSATION, request_id=assistant.request_ids[0])
    rest = await _collect(lines)

    assert json.loads(first)["generated_chunk"] == "one" and len(rest) < 2
    assert columns.writes() == ["claim", "clear"] and columns.row is None


async def test_a_client_that_disconnects_leaves_the_turn_until_the_generation_ends(columns, chat):
    """The generation runs on after the reader went (as on main); the clear comes from its end."""
    chat(Chat([_line("one"), _line("two", last=True)]))

    lines = await AssistantTurnSender().send(_message())
    await lines.__anext__()
    await lines.aclose()

    assert columns.writes() == ["claim", "clear"] and columns.row is None


async def test_the_generations_background_tasks_run_after_its_stream(columns, chat):
    assistant = chat(Chat([_line("one", last=True)]))

    lines = await AssistantTurnSender().send(_message())
    assert assistant.after == []
    await _collect(lines)
    await _settled()

    assert assistant.after == ["after"]


async def test_a_stream_with_no_registered_generation_clears_the_turn_when_it_ends(columns, chat):
    """CR-004: an A2A or hedged assistant streams without registering a generator, so no generation end comes: the
    turn is cleared when its stream ends and the next send claims the conversation again."""
    assistant = chat(Chat([_line("one"), _line("two", last=True)], registers=False))

    first = await _collect(await AssistantTurnSender().send(_message()))
    assert len(first) == 2 and columns.row is None
    await _collect(await AssistantTurnSender().send(_message()))

    assert columns.writes() == ["claim", "clear", "claim", "clear"] and columns.row is None
    assert GenerationManager()._on_end == {} and GenerationManager()._on_register == {}
    request_id = assistant.request_ids[0]
    frames = [json.loads(line) for line in first]
    assert [frame["frame_id"] for frame in frames] == [f"assistant:{request_id}:x0", f"assistant:{request_id}:x1"]
    assert frames[0]["history_ref"] == {"kind": "assistant", "ref": request_id}


async def test_a_stream_with_no_registered_generation_clears_the_turn_when_its_reader_goes(columns, chat):
    chat(Chat([_line("one"), _line("two", last=True)], registers=False))

    lines = await AssistantTurnSender().send(_message())
    await lines.__anext__()
    await lines.aclose()

    assert columns.writes() == ["claim", "clear"] and columns.row is None


@pytest.mark.parametrize("from_thread", [False, True])
async def test_closing_a_stream_handle_twice_ends_its_stream_cleanly_and_the_turn_once(columns, chat, from_thread):
    """AC11: an A2A or hedged stream registers a stream handle; its ``close`` (from the loop or from a worker thread,
    as ``_settle`` calls it) ends the stream and the turn once, without waiting for the reader. CR-002: the body is
    read in a task of its own, so the task iterating the lines (the HTTP response) is never cancelled: it ends."""
    assistant = chat(Chat([_line("one")] + [_line("more")] * 100_000, registers=False))
    lines = await AssistantTurnSender().send(_message())
    [request_id] = assistant.request_ids
    reader = asyncio.create_task(_collect(lines))
    await _settled()

    def abort_twice() -> None:
        assert GenerationManager().abort(CONVERSATION, request_id=request_id) is True
        assert GenerationManager().abort(CONVERSATION, request_id=request_id) is False

    if from_thread:
        await asyncio.to_thread(abort_twice)
    else:
        abort_twice()
    read = await asyncio.wait_for(reader, 1)  # ends normally: no CancelledError leaves the reader
    await _settled()

    assert not reader.cancelled() and 1 <= len(read) < 100_001

    assert columns.writes() == ["claim", "clear"] and columns.row is None
    assert not GenerationManager().has_request(CONVERSATION, request_id)


async def test_a_stream_handle_closed_twice_directly_ends_the_turn_once(columns):
    handle = assistant_turns._StreamHandle("r-1", CONVERSATION, asyncio.get_running_loop())
    columns.row = TurnRow(CONVERSATION, "r-1", "assistant", None, False)

    handle.close()
    await asyncio.to_thread(handle.close)
    await _settled()
    await asyncio.sleep(0.05)

    assert handle.is_closed() is True
    assert columns.writes() == ["clear"] and columns.row is None


async def test_the_turn_is_held_from_its_claim_until_its_generation_registers(columns, chat):
    """CR-006: the owner neither clears nor forgets a turn whose generation has not registered yet."""
    assistant = chat(Chat([_line("x", last=True)]))

    lines = await AssistantTurnSender().send(_message())

    [request_id] = assistant.request_ids
    assert assistant.held_during_start == [True] and columns.held(request_id) is False
    await _collect(lines)


async def test_a_stream_with_no_registered_generation_is_registered_as_a_handle_and_released(columns, chat):
    """AC11: released like a generator turn, so the owner's stop path ends it; the handle leaves with the stream."""
    assistant = chat(Chat([_line("x", last=True)], registers=False))

    lines = await AssistantTurnSender().send(_message())

    [request_id] = assistant.request_ids
    assert columns.held(request_id) is False
    assert GenerationManager().has_request(CONVERSATION, request_id)
    await _collect(lines)
    assert not GenerationManager().has_request(CONVERSATION, request_id)


async def test_a_stop_that_lands_while_the_turn_starts_aborts_the_generation_once_it_registers(columns, chat):
    """CR-006: the stop flag was set between the claim and the registration: the generation is aborted at once."""
    assistant = chat(
        Chat([_line("one"), _line("two", last=True)], during_start=lambda: columns.request_stop(CONVERSATION))
    )

    lines = await AssistantTurnSender().send(_message())

    [generator] = assistant.generators
    assert generator.is_closed() is True
    await _collect(lines)
    assert columns.row is None


async def test_a_turn_fenced_while_it_starts_aborts_its_generation_once_it_registers_without_a_read(columns, chat):
    """A listener connection loss while the turn was held: the fence found no generation to abort, so the sender
    aborts it after the registration, as a stop, and reads nothing to decide it."""
    assistant = chat(
        Chat(
            [_line("one"), _line("two", last=True)],
            during_start=lambda: columns.fence(assistant_turns.ASSISTANT_SOURCE),
        )
    )

    lines = await AssistantTurnSender().send(_message())

    [generator] = assistant.generators
    assert generator.is_closed() is True
    assert columns.reads == 0
    await _collect(lines)
    assert columns.row is None


async def test_a_turn_taken_over_while_it_starts_aborts_its_generation(columns, chat):
    def take_over() -> None:
        columns.row = TurnRow(CONVERSATION, "r-other", "assistant", 8, False)

    assistant = chat(Chat([_line("one"), _line("two", last=True)], during_start=take_over))

    await AssistantTurnSender().send(_message())

    [generator] = assistant.generators
    assert generator.is_closed() is True


@pytest.mark.parametrize("registers", [True, False])
async def test_lines_closed_before_their_first_read_end_the_generation_and_clear_the_turn(columns, chat, registers):
    """CR-005: the client went before the response body was first read: nothing iterates the generation, so closing
    the lines aborts it, clears the turn and runs its background tasks."""
    assistant = chat(Chat([_line("one"), _line("two", last=True)], registers=registers))

    lines = await AssistantTurnSender().send(_message())
    await lines.aclose()
    await _settled()

    [request_id] = assistant.request_ids
    [generator] = assistant.generators
    assert columns.writes() == ["claim", "clear"] and columns.row is None
    assert generator.is_closed() is registers
    assert not GenerationManager().has_request(CONVERSATION, request_id)
    assert request_id not in GenerationManager()._on_end and columns.held(request_id) is False
    assert assistant.after == ["after"]
    assert await _collect(lines) == []


async def test_a_send_cancelled_during_its_claim_ends_the_turn_once_the_claim_commits(columns, chat):
    """CR-002: the claim's thread commits after its awaiting sender went: the turn is ended, never left held."""
    import threading  # noqa: PLC0415

    entered, proceed = threading.Event(), threading.Event()
    claim = columns.claim

    def slow_claim(*args, **kwargs) -> None:
        entered.set()
        proceed.wait(5)
        claim(*args, **kwargs)

    columns.claim = slow_claim
    chat(Chat([_line("x", last=True)]))

    sending = asyncio.create_task(AssistantTurnSender().send(_message()))
    while not entered.is_set():
        await asyncio.sleep(0.01)
    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sending
    proceed.set()
    for _ in range(300):
        if columns.row is None and columns.writes()[-1:] == ["clear"]:
            break
        await asyncio.sleep(0.01)

    [request_id] = [entry[2] for entry in columns.log if entry[0] == "claim"]
    assert columns.writes() == ["claim", "clear"] and columns.row is None
    assert request_id not in columns.states


async def test_send_while_a_live_turn_runs_is_409_turn_running(columns, chat):
    columns.row = TurnRow(CONVERSATION, "r-other", "assistant", None, False)
    assistant = chat(Chat([_line("x", last=True)]))

    with pytest.raises(ExtendedHTTPException) as refused:
        await AssistantTurnSender().send(_message())

    assert (refused.value.code, refused.value.details) == (409, {"reason": "turn_running"})
    assert assistant.request_ids == [] and columns.writes() == ["claim"]


async def test_stop_flags_a_live_turn(columns):
    columns.row = TurnRow(CONVERSATION, "r-1", "assistant", None, False)

    await AssistantTurnSender().stop(CONVERSATION, SimpleNamespace(id="u-1"), None)

    assert columns.writes() == ["request_stop"] and columns.row.stop_requested is True


async def test_stop_clears_a_dead_turn(columns):
    """AC4: no pod runs the turn any more, so nothing would end it: the stop clears it."""
    columns.row = TurnRow(CONVERSATION, "r-1", "assistant", 7, False)
    columns.live = False

    await AssistantTurnSender().stop(CONVERSATION, SimpleNamespace(id="u-1"), None)

    assert columns.log == [("request_stop", CONVERSATION), ("clear", CONVERSATION, "r-1")]
    assert columns.row is None


async def test_stop_leaves_another_sources_turn_alone_live_or_dead(columns):
    """AC9: a second source's turn is neither flagged nor cleared by the assistant sender."""
    columns.row = TurnRow(CONVERSATION, "r-m", "minion", 7, False)
    columns.live = False

    await AssistantTurnSender().stop(CONVERSATION, SimpleNamespace(id="u-1"), None)

    assert columns.log == [("request_stop", CONVERSATION)]
    assert columns.row == TurnRow(CONVERSATION, "r-m", "minion", 7, False)


async def test_stop_of_an_idle_conversation_writes_nothing_more(columns):
    await AssistantTurnSender().stop(CONVERSATION, SimpleNamespace(id="u-1"), None)

    assert columns.writes() == ["request_stop"]


async def test_register_judges_assistant_turns_by_the_assistant_check(monkeypatch):
    from codemie.service.conversation import turns

    monkeypatch.setattr(turns, "_LIVENESS", {})
    monkeypatch.setattr(assistant_turns.feed_sources, "register", lambda *args: None)
    monkeypatch.setattr(assistant_turns.turn_senders, "set_default", lambda *args: None)

    assistant_turns.register()

    assert turns._LIVENESS == {"assistant": assistant_turns.turn_alive}


# --- continue_after: the resume of a completed decision group ---------------------------------------------------------


class Resume(Chat):
    """The recorded resume as ``/decisions`` starts it: the same generator life as the chat; records its arguments."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.calls: list[tuple] = []

    async def __call__(self, raw_request, assistant_id, background, request, user, *, recorded=False, admitted=False):
        self.calls.append((assistant_id, request, user, recorded, admitted))
        return await super().__call__(raw_request, assistant_id, background, None, user)


@pytest.fixture
def resume(monkeypatch):
    from codemie.rest_api.routers.assistant import execution

    def use(resume_: Resume) -> Resume:
        monkeypatch.setattr(execution, "resume_assistant_tool_call", resume_)
        return resume_

    return use


def _decided(assistant_id: str = "asst-1"):
    from codemie.core.tool_call_pending import ToolCallPendingEvent
    from codemie.service.conversation.decisions import DecideOutcome, DecisionContext, PendingDecision, RequestedBy

    item = PendingDecision(
        item_id="d-1",
        requested_by=RequestedBy(kind="assistant", id=assistant_id, name="Helper"),
        card=ToolCallPendingEvent(pending_tool_call_id="call-1", tool_name="write_file", tool_args={}),
        state="approved",
        updated_at="2026-12-01T00:00:00+00:00",
    )
    user = SimpleNamespace(id="u-1")
    return DecideOutcome(item=item, group_complete=True), DecisionContext(
        user=user, request=_message().request, conversation_id=CONVERSATION
    )


async def test_continue_after_claims_the_turn_and_streams_the_recorded_resume(columns, resume):
    """AC19: the one continuation path: claim like ``send``, resume the decision's assistant from the recorded rows
    (streamed), the resume's own lines stamped (AC10), the turn cleared when the generation ends."""
    from codemie.rest_api.models.assistant import ToolCallResumeRequest

    chunks = [_line("resumed"), _line("", last=True)]
    resumed = resume(Resume(chunks, via_generator=True))
    outcome, context = _decided()

    lines = await AssistantTurnSender().continue_after(outcome, context)
    sent = await asyncio.wait_for(_collect(lines), 3)

    frames = [json.loads(line) for line in sent]
    assert [frame["generated_chunk"] for frame in frames] == ["resumed", ""]
    assert [frame["frame_id"] for frame in frames] == [f"assistant:{resumed.request_ids[0]}:{n}" for n in range(2)]
    assert frames[0]["history_ref"] == {"kind": "assistant", "ref": resumed.request_ids[0]}
    [(assistant_id, request, user, recorded, admitted)] = resumed.calls
    assert (assistant_id, user, recorded, admitted) == ("asst-1", context.user, True, True)  # the sender claimed
    assert (
        request == ToolCallResumeRequest(conversation_id=CONVERSATION, stream_format="ndjson")
        and request.stream is True
    )
    [request_id] = resumed.request_ids
    assert columns.log == [
        ("claim", CONVERSATION, request_id, "assistant", None),
        ("clear", CONVERSATION, request_id),
    ]
    assert resumed.on_end_before_start == [True]


async def test_the_resumed_generation_answers_under_the_turn_id_its_history_entry_is_keyed_by(columns, resume):
    """AR-6: the resume runs under a fresh request id, the claimed turn id; the history entry it writes carries that
    request id, so its entry key is the frames' ``assistant_ref`` of it."""
    from codemie.service.conversation.feed_sources import assistant_ref

    resumed = resume(Resume([_line("x", last=True)]))

    await _collect(await AssistantTurnSender().continue_after(*_decided()))

    [request_id] = resumed.request_ids
    [claim] = [entry for entry in columns.log if entry[0] == "claim"]
    assert claim[2] == request_id != "req-9"
    assert assistant_ref(request_id, claim[2]) == {"kind": "assistant", "ref": request_id}


async def test_continue_after_while_a_live_turn_runs_raises_turn_running(columns, resume):
    """The route turns a claim race lost after recording into an ``execution_error`` line, so no 409 here."""
    columns.row = TurnRow(CONVERSATION, "r-other", "assistant", None, False)
    resumed = resume(Resume([_line("x", last=True)]))

    with pytest.raises(TurnRunning):
        await AssistantTurnSender().continue_after(*_decided())

    assert resumed.calls == [] and columns.writes() == ["claim"]


async def test_a_resume_that_refuses_clears_the_turn_and_is_raised(columns, resume):
    """AC18: the resume refuses a pause of another root assistant before any generator exists."""
    resumed = resume(Resume(refuse=ExtendedHTTPException(code=403, message="Access denied")))

    with pytest.raises(ExtendedHTTPException):
        await AssistantTurnSender().continue_after(*_decided())

    [request_id] = resumed.request_ids
    assert columns.log[-1] == ("clear", CONVERSATION, request_id) and columns.row is None


# --- the live source --------------------------------------------------------------------------------------------------


def _page(position: int | None = None, limit: int = 100):
    return AssistantFeedSource().page(Ref(CONVERSATION), Ref("u-1"), position, limit)


async def test_the_source_is_running_while_the_turn_is_alive(columns):
    columns.row = TurnRow(CONVERSATION, "r-1", "assistant", 7, False)

    page = _page()

    assert (page.state.reply, page.state.can_stop, page.state.status) == ("running", True, "running")
    assert page.state.stop_phase is None


async def test_the_source_is_stopping_once_the_stop_is_requested(columns):
    columns.row = TurnRow(CONVERSATION, "r-1", "assistant", 7, True)

    page = _page()

    assert (page.state.reply, page.state.can_stop, page.state.status) == ("running", False, "stopping")
    assert page.state.stop_phase == "stopping"


async def test_the_source_reports_no_state_for_another_sources_turn(columns):
    """AC9: a registered second source's running turn is not the assistant source's to report."""
    columns.row = TurnRow(CONVERSATION, "r-m", "minion", 7, False)

    page = _page()

    assert page.state is None and columns.log == []


async def test_the_source_has_no_state_for_an_idle_conversation_and_checks_no_liveness(columns):
    """AC10: with ``active_turn_id`` NULL the liveness check is skipped."""
    page = _page()

    assert page.state is None and columns.checked == []


async def test_a_dead_turn_has_no_state_and_is_never_cleared_by_the_source(columns):
    """RUN-8: building the state reads only; a dead turn is cleared on the next send or stop."""
    columns.row = TurnRow(CONVERSATION, "r-1", "assistant", 7, False)
    columns.live = False

    page = _page()

    assert page.state is None
    assert columns.log == [] and columns.row is not None


@pytest.mark.parametrize("position", [None, 0, 12])
async def test_the_source_sends_no_frames_and_keeps_the_position(columns, position):
    """AC10: no assistant ``turn_frames``, whatever the position or the turn."""
    columns.row = TurnRow(CONVERSATION, "r-1", "assistant", 7, False)

    page = _page(position)

    assert (page.items, page.position) == ([], position)


async def test_the_source_wakes_on_the_conversation_key_alone(columns):
    assert AssistantFeedSource().wake_keys(Ref(CONVERSATION)) == []


async def test_a_generation_aborted_while_it_starts_is_not_wrapped_in_a_second_lifecycle(columns, monkeypatch):
    """It registered during the start, so a stop that aborted it (and dropped its registration) leaves no stand-in:
    the turn ends once, with the stream."""
    from codemie.rest_api.routers.assistant import execution

    ids: list[str] = []

    async def start(raw_request, assistant_id, background, chat, user, **options):
        request_id = raw_request.state.uuid
        ids.append(request_id)
        generator = ThreadedGenerator(request_uuid=request_id, conversation_id=CONVERSATION)
        GenerationManager().register(CONVERSATION, generator)
        GenerationManager().abort(CONVERSATION, request_id=request_id)  # a stop during the start

        async def body():
            try:
                yield _line("x", last=True)
            finally:
                GenerationManager().unregister(CONVERSATION, generator)

        return SimpleNamespace(body_iterator=body())

    monkeypatch.setattr(execution, "ask_assistant_by_id_admitted", start)

    lines = await AssistantTurnSender().send(_message())
    await _collect(lines)

    [request_id] = ids
    assert [entry for entry in columns.log if entry[0] == "clear"] == [("clear", CONVERSATION, request_id)]
    assert not GenerationManager().has_request(CONVERSATION, request_id)
