# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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


import asyncio
import json
from unittest.mock import patch

import pytest

from codemie.chains.base import StreamedGenerationResult, Thought
from codemie.core import tool_step_states as step_states
from codemie.core.models import AssistantChatRequest
from codemie.core.workflow_models.workflow_execution import CreateWorkflowExecutionRequest
from codemie.rest_api.models.assistant import ToolCallResumeRequest, VirtualAssistantChatRequest
from codemie.rest_api import sse_adapter
from codemie.rest_api.sse_adapter import (
    DONE_EVENT,
    HANDLED_FIELDS,
    NOT_EMITTED_FIELDS,
    SseConverter,
    convert,
    negotiate,
)


@pytest.mark.parametrize(
    "stream,stream_format,accept,expected",
    [
        (False, "sse", "text/event-stream", False),
        (None, "sse", None, False),
        (True, "ndjson", "text/event-stream", False),
        (True, "sse", "application/json", True),
        (True, "sse", None, True),
        (True, None, "text/event-stream", True),
        (True, None, "application/json, text/event-stream;q=0.5", True),
        (True, None, "TEXT/EVENT-STREAM", True),
        (True, None, "*/*", False),
        (True, None, "text/event-stream;q=0", False),
        (True, None, "text/event-stream;q=bad", False),
        (True, None, None, False),
        (True, None, "application/json", False),
    ],
)
def test_negotiate(stream, stream_format, accept, expected):
    assert negotiate(stream, stream_format, accept) is expected


def test_request_models_parse_stream_format():
    assert AssistantChatRequest(text="x", stream_format="sse").stream_format == "sse"
    assert AssistantChatRequest(text="x").stream_format is None
    virtual = VirtualAssistantChatRequest(system_prompt="p", text="x", stream_format="ndjson")
    assert virtual.stream_format == "ndjson"
    assert ToolCallResumeRequest(conversation_id="c", stream_format="sse").stream_format == "sse"
    assert ToolCallResumeRequest(conversation_id="c").stream is True
    assert CreateWorkflowExecutionRequest(stream_format="sse").stream_format == "sse"


def test_request_models_reject_unknown_stream_format():
    with pytest.raises(ValueError):
        AssistantChatRequest(text="x", stream_format="xml")


def _ln(**kw) -> str:
    return json.dumps(kw) + "\n"


def _parse(events: list[str]) -> list[tuple[str | None, object]]:
    out = []
    for ev in events:
        name = None
        data = None
        for row in ev.strip("\n").split("\n"):
            if row.startswith("event: "):
                name = row[7:]
            elif row.startswith("data: "):
                data = row[6:] if row[6:] == "[DONE]" else json.loads(row[6:])
        out.append((name, data))
    return out


def _run(chunks, **kw):
    async def go():
        return [e async for e in convert(iter(chunks) if not hasattr(chunks, "__aiter__") else chunks, **kw)]

    return asyncio.run(go())


def test_handled_fields_cover_every_streamed_generation_result_field():
    assert set(StreamedGenerationResult.model_fields) == HANDLED_FIELDS | NOT_EMITTED_FIELDS
    assert not HANDLED_FIELDS & NOT_EMITTED_FIELDS


def test_text_chunk_is_openai_chunk_with_role_on_first_only():
    conv = SseConverter()
    first = _parse(conv.feed(_ln(generated_chunk="Hel")))
    second = _parse(conv.feed(_ln(generated_chunk="lo")))
    assert first[0][0] is None
    data = first[0][1]
    assert data["object"] == "chat.completion.chunk"
    assert data["choices"][0]["delta"] == {"role": "assistant", "content": "Hel"}
    assert data["choices"][0]["finish_reason"] is None
    assert second[0][1]["choices"][0]["delta"] == {"content": "lo"}
    assert second[0][1]["id"] == data["id"]


def test_empty_generated_chunk_emits_nothing():
    assert SseConverter().feed(_ln(generated_chunk="", last=False)) == []


def test_event_order_within_a_line():
    line = _ln(
        thought={"id": "t"},
        a2ui={"x": 1},
        tool_call_pending={"tool_name": "n"},
        workflow_state={"name": "s", "status": "ok", "event_type": "state_start"},
        workflow_execution_id="w1",
        generated_chunk="hi",
        agent_error={"error_code": "e", "message": "m"},
        last=True,
        generated="hi",
        success=False,
        time_elapsed=1.5,
    )
    names = [n for n, _ in _parse(SseConverter().feed(line))]
    assert names == ["thought", "a2ui", "tool_call_pending", "workflow_step_started", None, "error", "result"]


@pytest.mark.parametrize(
    "state,name",
    [("state_start", "started"), ("state_finish", "finished"), ("state_interrupted", "interrupted")],
)
def test_workflow_state_events_carry_execution_id(state, name):
    line = _ln(workflow_state={"name": "s", "status": "x", "event_type": state}, workflow_execution_id="w9")
    [(ev, data)] = _parse(SseConverter().feed(line))
    assert ev == f"workflow_step_{name}"
    assert data["workflow_execution_id"] == "w9" and data["name"] == "s"


def test_result_event_only_on_last_and_omits_nulls():
    events = _parse(SseConverter().feed(_ln(last=True, generated="done", success=True, money_spent=None)))
    assert [n for n, _ in events] == [None, "result"]
    assert events[1][1] == {"generated": "done", "success": True}


def test_error_event_carries_error_fields():
    events = _parse(SseConverter().feed(_ln(execution_error="boom", error_details={"a": 1})))
    assert events == [("error", {"execution_error": "boom", "error_details": {"a": 1}})]


def test_two_lines_in_one_chunk_and_line_split_across_chunks():
    conv = SseConverter()
    assert len(conv.feed(_ln(generated_chunk="a") + _ln(generated_chunk="b"))) == 2
    full = _ln(generated_chunk="c")
    assert conv.feed(full[:7]) == []
    assert len(conv.feed(full[7:])) == 1


def test_bytes_input_with_multibyte_char_split_across_chunks():
    raw = (json.dumps({"generated_chunk": "é"}, ensure_ascii=False) + "\n").encode()
    cut = raw.index("é".encode()) + 1
    conv = SseConverter()
    assert conv.feed(raw[:cut]) == []
    [(_, data)] = _parse(conv.feed(raw[cut:]))
    assert data["choices"][0]["delta"]["content"] == "é"


def test_unterminated_tail_is_flushed():
    conv = SseConverter()
    assert conv.feed('{"generated_chunk": "a"') == []
    assert [n for n, _ in _parse(conv.flush())] == ["error"]
    assert conv.invalid_lines == 1


def test_convert_ends_with_done_after_timeout_chunk_without_newline():
    timeout = json.dumps({"last": True, "generated": "t", "agent_error": {"error_code": "timeout", "message": "m"}})
    events = _run([timeout])
    assert [n for n, _ in _parse(events)] == [None, "error", "result", None]
    assert events[-1] == DONE_EVENT == "data: [DONE]\n\n"


def _waiting_frame() -> str:
    """What `_waiting_chunk` sends: a waiting step as the only content of a `last` frame."""
    step = step_states.waiting(
        {
            "id": "th-1",
            "parent_id": None,
            "author_name": "run_command",
            "author_type": "Tool",
            "input_text": json.dumps({"cmd": "ls"}),
            "metadata": {},
        }
    )
    return StreamedGenerationResult(thought=Thought(**step), last=True).model_dump_json()


def test_convert_pending_confirmation_is_thought_then_pending_without_result_then_done():
    events = _run([_waiting_frame()])
    parsed = _parse(events)
    assert [n for n, _ in parsed] == ["thought", "tool_call_pending", None]
    assert parsed[0][1]["interrupted"] is True
    assert parsed[1][1] == {
        "thought_id": "th-1",
        "tool_name": "run_command",
        "tool_args": {"cmd": "ls"},
        "interrupted": True,
    }
    assert events[-1] == DONE_EVENT


def test_unavailable_step_frame_has_no_result_and_the_later_final_frame_has_one():
    step = step_states.unavailable({"id": "th-2", "author_name": "t", "author_type": "Tool"})
    unavailable = StreamedGenerationResult(thought=Thought(**step), last=True).model_dump_json()
    final = StreamedGenerationResult(generated="done", last=True).model_dump_json()
    parsed = _parse(_run([unavailable, final]))
    names = [n for n, _ in parsed]
    assert names.count("result") == 1
    assert "tool_call_pending" not in names
    assert [d for n, d in parsed if n == "result"] == [{"generated": "done"}]


def test_thought_only_last_frame_emits_no_result():
    assert [n for n, _ in _parse(SseConverter().feed(_ln(thought={"id": "t"}, last=True)))] == ["thought"]


def test_invalid_line_yields_error_and_stream_continues():
    with patch.object(sse_adapter, "logger") as log:
        events = _run(["not json\n", "[1]\n", _ln(generated_chunk="ok", last=False), _ln(last=True, generated="ok")])
    assert [n for n, _ in _parse(events)] == ["error", "error", None, "result", None]
    assert events[-1] == DONE_EVENT
    assert "2" in str(log.warning.call_args)


def test_invalid_lines_counted_on_converter():
    conv = SseConverter()
    conv.feed("bad\n")
    conv.feed("bad2\n")
    assert conv.invalid_lines == 2


def test_raising_source_yields_error_then_done_without_traceback_and_closes_source():
    closed = []

    def source():
        try:
            yield _ln(generated_chunk="a")
            raise RuntimeError("kaboom")
        finally:
            closed.append(True)

    from codemie.core.errors import ErrorDetailLevel

    events = _run(source(), error_detail_level=ErrorDetailLevel.FULL)
    parsed = _parse(events)
    assert [n for n, _ in parsed] == [None, "error", None]
    assert events[-1] == DONE_EVENT
    assert "kaboom" in parsed[1][1]["message"]
    assert "Traceback" not in "".join(events)
    assert closed == [True]


def test_raising_source_default_detail_hides_message():
    def source():
        raise RuntimeError("secret-detail")
        yield

    assert "secret-detail" not in "".join(_run(source()))


def test_raising_source_minimal_detail_hides_message():
    from codemie.core.errors import ErrorDetailLevel

    def source():
        raise RuntimeError("secret-detail")
        yield

    events = _run(source(), error_detail_level=ErrorDetailLevel.MINIMAL)
    assert "secret-detail" not in "".join(events)
    assert _parse(events)[0][0] == "error"


def test_closing_output_closes_inner_iterator():
    closed = []

    async def source():
        try:
            yield _ln(generated_chunk="a")
            yield _ln(generated_chunk="b")
        finally:
            closed.append(True)

    async def go():
        out = convert(source())
        await out.__anext__()
        await out.aclose()

    asyncio.run(go())
    assert closed == [True]


def test_invalid_utf8_bytes_are_reported_not_repaired():
    conv = SseConverter()
    events = conv.feed(b'{"generated_chunk": "\xff"}\n')
    assert conv.invalid_lines == 1
    assert "�" not in "".join(events)
    assert _parse(events)[0][1]["error_code"] == "invalid_stream_line"


def test_unhashable_workflow_event_type_is_skipped():
    events = SseConverter().feed(_ln(workflow_state={"event_type": ["x"]}))
    assert events == []


def test_partial_line_is_flushed_before_error_event_when_source_raises():
    def source():
        yield '{"generated_chunk": "a"'
        raise RuntimeError("boom")

    parsed = _parse(_run(source()))
    assert [n for n, _ in parsed][:2] == ["error", "error"]
    assert parsed[0][1]["error_code"] == "invalid_stream_line"


def test_failing_close_does_not_mask_stream_end():
    class Src:
        def __iter__(self):
            return iter([_ln(generated_chunk="a")])

        def close(self):
            raise ValueError("generator already executing")

    events = _run(Src())
    assert events[-1] == DONE_EVENT


def _bare(**fields):
    return json.dumps(fields)


def test_concatenated_objects_without_newline_in_one_chunk():
    chunk = _bare(generated_chunk="a") + _bare(generated_chunk="b") + _bare(last=True, generated="ab")
    assert [n for n, _ in _parse(SseConverter().feed(chunk))] == [None, None, "result"]


def test_one_object_per_chunk_without_newline():
    conv = SseConverter()
    assert len(conv.feed(_bare(generated_chunk="a"))) == 1
    assert len(conv.feed(_bare(generated_chunk="b"))) == 1
    assert conv.invalid_lines == 0


def test_mixed_newline_and_concatenated_objects():
    chunk = _ln(generated_chunk="a") + _bare(generated_chunk="b") + _bare(generated_chunk="c") + "\n"
    conv = SseConverter()
    assert len(conv.feed(chunk)) == 3
    assert conv.invalid_lines == 0


def test_object_split_across_chunks_without_newline():
    conv = SseConverter()
    full = _bare(generated_chunk="hello") + _bare(generated_chunk="x")
    assert conv.feed(full[:10]) == []
    assert conv.feed(full[10:20]) == []
    assert len(conv.feed(full[20:])) == 2
    assert conv.flush() == []


def test_bare_timeout_chunk_through_convert():
    timeout = _bare(last=True, generated="t", agent_error={"error_code": "timeout", "message": "m"})
    events = _run([_bare(generated_chunk="a"), timeout])
    assert [n for n, _ in _parse(events)] == [None, "error", "result", None]


def test_object_followed_by_garbage():
    conv = SseConverter()
    events = conv.feed(_bare(generated_chunk="a") + "garbage")
    assert [n for n, _ in _parse(events)] == [None, "error"]
    assert conv.invalid_lines == 1
    assert conv.flush() == []


def _stable(events: list[str]) -> list[tuple[str | None, object]]:
    """Parsed events without the per-converter completion id and creation timestamp."""
    parsed = _parse(events)
    return [
        (n, {k: v for k, v in d.items() if k not in ("id", "created")} if isinstance(d, dict) else d) for n, d in parsed
    ]


def _answer_frames() -> str:
    frames = [
        StreamedGenerationResult(thought={"id": "t1", "message": "a"}),
        StreamedGenerationResult(generated_chunk="Hello", last=False),
        StreamedGenerationResult(generated="Hello", generated_chunk="", last=True, time_elapsed=1.5),
    ]
    return "".join(f.model_dump_json() for f in frames)


@pytest.mark.parametrize("marker", ['"last":true', '"last":false', '"time_elapsed":1.5', "null"])
def test_chunk_cut_inside_a_literal_or_number_matches_the_uncut_stream(marker):
    stream = _answer_frames()
    expected = _stable(SseConverter().feed(stream))
    cut = stream.index(marker) + len(marker) - 1
    conv = SseConverter()
    events = conv.feed(stream[:cut]) + conv.feed(stream[cut:]) + conv.flush()
    assert _stable(events) == expected
    assert conv.invalid_lines == 0


def test_chunk_cut_at_every_offset_matches_the_uncut_stream():
    stream = _answer_frames()
    expected = _stable(SseConverter().feed(stream))
    for cut in range(1, len(stream)):
        conv = SseConverter()
        events = conv.feed(stream[:cut]) + conv.feed(stream[cut:]) + conv.flush()
        assert _stable(events) == expected, cut


def test_cut_inside_decimal_point_is_partial():
    conv = SseConverter()
    assert conv.feed('{"time_elapsed": 1.') == []
    assert conv.feed('5, "generated": "x", "last": true}')[-1].startswith("event: result")


def test_garbage_resyncs_at_next_object_without_a_newline():
    conv = SseConverter()
    events = _stable(conv.feed('{bad}{"generated_chunk":"ok"}'))
    assert [n for n, _ in events] == ["error", None]
    assert conv.invalid_lines == 1


def test_final_generated_without_deltas_is_sent_once_before_result():
    conv = SseConverter()
    events = conv.feed(_ln(thought={"id": "1"}) + _ln(thought={"id": "2"}))
    events += conv.feed(_ln(generated="Hello", generated_chunk="", last=True))
    parsed = _stable(events)
    assert [n for n, _ in parsed] == ["thought", "thought", None, "result"]
    assert parsed[2][1]["choices"][0]["delta"] == {"role": "assistant", "content": "Hello"}


def test_final_generated_after_deltas_is_not_sent_twice():
    conv = SseConverter()
    events = _stable(conv.feed(_ln(generated_chunk="Hel") + _ln(generated_chunk="lo")))
    events += _stable(conv.feed(_ln(generated="Hello", generated_chunk="", last=True)))
    assert [n for n, _ in events] == [None, None, "result"]
