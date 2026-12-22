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


"""Opt-in OpenAI-style Server-Sent Events encoding for assistant and workflow streams (EPMCDME-18266)."""

# Chunk framing: the assistant stream is bare JSON objects with no separator (and a bare timeout chunk), the workflow
# stream is "<json>\n" lines, and a chunk may hold several objects or half of one. The converter therefore frames by
# JSON object (incremental raw_decode over a buffer); newlines and whitespace are optional separators.

from __future__ import annotations

import codecs
import json
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from starlette.concurrency import iterate_in_threadpool, run_in_threadpool
from starlette.responses import StreamingResponse

from codemie.configs import logger
from codemie.core.errors import ErrorDetailLevel
from codemie.service.assistant.tool_output_visibility import strip_response

SSE_MEDIA_TYPE = "text/event-stream"
DONE_EVENT = "data: [DONE]\n\n"
_MODEL_NAME = "codemie"
_WORKFLOW_STEP_EVENTS = {
    "state_start": "workflow_step_started",
    "state_finish": "workflow_step_finished",
    "state_interrupted": "workflow_step_interrupted",
}
_ERROR_FIELDS = ("agent_error", "tool_errors", "error_details", "execution_error")
_RESULT_FIELDS = (
    "generated",
    "success",
    *_ERROR_FIELDS,
    "time_elapsed",
    "money_spent",
    "workflow_execution_id",
)
# Every StreamedGenerationResult field is either turned into an event or deliberately not emitted. A test pins the
# union, so a new field fails it until a decision is made here.
HANDLED_FIELDS = frozenset(
    {"thought", "a2ui", "tool_call_pending", "workflow_state", "generated_chunk", "last", *_RESULT_FIELDS}
)
NOT_EMITTED_FIELDS = frozenset({"context", "debug", "routing"})


def _accepts_sse(accept: str | None) -> bool:
    """True when `Accept` explicitly lists text/event-stream with q>0; a `*/*` wildcard does not count."""
    for part in (accept or "").split(","):
        media_type, *params = (p.strip() for p in part.split(";"))
        if media_type.lower() != SSE_MEDIA_TYPE:
            continue
        quality = 1.0
        for param in params:
            key, _, value = param.partition("=")
            if key.strip().lower() == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        if quality > 0:
            return True
    return False


def negotiate(stream: bool | None, stream_format: str | None, accept: str | None) -> bool:
    """Decide SSE (True) vs NDJSON (False). `stream` false ignores everything; `stream_format` wins over `Accept`."""
    if not stream:
        return False
    if stream_format:
        return stream_format == "sse"
    return _accepts_sse(accept)


_JSON = json.JSONDecoder()


_LITERALS = ("true", "false", "null")
_NUMBER_TAIL = re.compile(r"-?\d*(\.\d*)?([eE][+-]?\d*)?")


def _is_partial(text: str, exc: ValueError) -> bool:
    """True when a decode error looks like a truncated object (more bytes may complete it), not garbage.

    A cut inside `true`, `null` or a number fails at the start of that token, so the rest of the text is checked
    to be an unfinished literal or number; anything else is garbage.
    """
    if text[0] not in "{[":
        return False
    pos = getattr(exc, "pos", 0)
    if pos >= len(text) or str(getattr(exc, "msg", "")).startswith("Unterminated"):
        return True
    rest = text[pos:]
    return any(lit.startswith(rest) for lit in _LITERALS) or _NUMBER_TAIL.fullmatch(rest) is not None


_FINAL_FIELDS = ("generated", "success", *_ERROR_FIELDS)


def _pending_from_thought(thought: Any) -> dict[str, Any] | None:
    """The pending-confirmation payload of an interrupted (waiting) step, from the thought's own data only."""
    if not isinstance(thought, dict) or thought.get("interrupted") is not True:
        return None
    payload: dict[str, Any] = {
        "thought_id": thought.get("id"),
        "tool_name": thought.get("author_name"),
        "interrupted": True,
    }
    try:
        args = json.loads(thought.get("input_text") or "")
    except ValueError:
        args = None
    if isinstance(args, dict):
        payload["tool_args"] = args
    return {key: value for key, value in payload.items() if value is not None}


def _event(name: str | None, data: Any) -> str:
    prefix = f"event: {name}\n" if name else ""
    return f"{prefix}data: {json.dumps(data)}\n\n"


def _present(data: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {key: data[key] for key in fields if data.get(key) is not None}


class SseConverter:
    """Per-request state: converts NDJSON chunks (str or bytes) into SSE events."""

    def __init__(self) -> None:
        self._buffer = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        self._role_sent = False
        self._delta_sent = False
        self._completion_id = f"chatcmpl-{uuid.uuid4().hex}"
        self._created = int(time.time())
        self.invalid_lines = 0

    def feed(self, chunk: str | bytes) -> list[str]:
        if isinstance(chunk, bytes):
            try:
                chunk = self._decoder.decode(chunk)
            except UnicodeDecodeError:
                return self._decode_failure()
        self._buffer += chunk
        return self._drain()

    def flush(self) -> list[str]:
        try:
            self._buffer += self._decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            return self._decode_failure()
        events = self._drain()
        if self._buffer.strip():
            events.append(self._invalid_line_event())
        self._buffer = ""
        return events

    def _drain(self) -> list[str]:
        """Convert every complete JSON object at the head of the buffer; keep a partial one for more bytes."""
        events: list[str] = []
        while True:
            text = self._buffer.lstrip()
            if not text:
                self._buffer = ""
                return events
            try:
                data, end = _JSON.raw_decode(text)
            except ValueError as exc:
                if _is_partial(text, exc):
                    self._buffer = text
                    return events
                events.append(self._invalid_line_event())
                self._buffer = self._resync(text)
                continue
            self._buffer = text[end:]
            events.extend(self._events(data) if isinstance(data, dict) else [self._invalid_line_event()])

    @staticmethod
    def _resync(text: str) -> str:
        """After garbage, restart at the next line or the next object start, whichever comes first."""
        starts = [i for i in (text.find("\n", 1), text.find("{", 1)) if i >= 0]
        return text[min(starts) :] if starts else ""

    def _decode_failure(self) -> list[str]:
        """Strict decoding: undecodable bytes are reported, never repaired into U+FFFD."""
        self._decoder.reset()
        self._buffer = ""
        return [self._invalid_line_event()]

    def _invalid_line_event(self) -> str:
        self.invalid_lines += 1
        return self.error_event({"error_code": "invalid_stream_line", "message": "Unparseable stream line"})

    def error_event(self, data: dict[str, Any]) -> str:
        return _event("error", data)

    def _events(self, data: dict[str, Any]) -> list[str]:
        return [
            *self._payload_events(data),
            *self._text_events(data),
            *self._error_events(data),
            *self._result_events(data),
        ]

    @staticmethod
    def _payload_events(data: dict[str, Any]) -> list[str]:
        events = [_event(key, data[key]) for key in ("thought", "a2ui") if data.get(key)]
        pending = data.get("tool_call_pending") or _pending_from_thought(data.get("thought"))
        if pending:
            events.append(_event("tool_call_pending", pending))
        state = data.get("workflow_state")
        if isinstance(state, dict):
            event_type = state.get("event_type")
            name = _WORKFLOW_STEP_EVENTS.get(event_type) if isinstance(event_type, str) else None
            if name:
                events.append(_event(name, {**state, "workflow_execution_id": data.get("workflow_execution_id")}))
        return events

    def _text_events(self, data: dict[str, Any]) -> list[str]:
        text = data.get("generated_chunk")
        # A LangGraph run ends with `generated=<answer>, generated_chunk=""`: with no delta sent, that is the answer.
        if not text and data.get("last") and not self._delta_sent:
            text = data.get("generated")
        if not text or not isinstance(text, str):
            return []
        self._delta_sent = True
        delta = {"content": text}
        if not self._role_sent:
            delta = {"role": "assistant", **delta}
            self._role_sent = True
        chunk = {
            "id": self._completion_id,
            "object": "chat.completion.chunk",
            "created": self._created,
            "model": _MODEL_NAME,
            "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
        }
        return [_event(None, chunk)]

    def _error_events(self, data: dict[str, Any]) -> list[str]:
        error = _present(data, _ERROR_FIELDS)
        return [self.error_event(error)] if error else []

    @staticmethod
    def _result_events(data: dict[str, Any]) -> list[str]:
        # A thought-only `last` frame (a confirmation pause, an unavailable step) is not the end of the run.
        if not data.get("last") or not any(data.get(key) is not None for key in _FINAL_FIELDS):
            return []
        return [_event("result", _present(data, _RESULT_FIELDS))]


def source_error_payload(exc: Exception, level: ErrorDetailLevel) -> dict[str, Any]:
    """Error payload for a raising source: never a traceback; the message follows the error detail level.

    Only FULL sends the exception text; every lower level gets a generic message.
    """
    message = f"{type(exc).__name__}: {exc}" if level == ErrorDetailLevel.FULL else "Stream failed"
    return {"error_code": "stream_error", "message": message}


async def _close(iterator: Any) -> None:
    aclose = getattr(iterator, "aclose", None)
    if aclose:
        await aclose()
        return
    close = getattr(iterator, "close", None)
    if close:
        # A sync source may still be running in the threadpool; closing it here must not block the loop.
        await run_in_threadpool(close)


async def _close_quietly(iterator: Any) -> None:
    try:
        await _close(iterator)
    except Exception as exc:
        logger.warning(f"SSE adapter: closing the source stream failed: {type(exc).__name__}")


async def convert(
    body_iterator: Any, error_detail_level: ErrorDetailLevel = ErrorDetailLevel.STANDARD
) -> AsyncIterator[str]:
    """Convert an iterator of NDJSON chunks to SSE events, ending with `data: [DONE]`.

    A raising source yields an `error` event then `[DONE]`; the inner iterator is always closed, so a client
    disconnect (closing this generator) reaches the existing disconnect handling of the source.
    """
    converter = SseConverter()
    source = body_iterator if hasattr(body_iterator, "__aiter__") else iterate_in_threadpool(body_iterator)
    try:
        try:
            async for chunk in source:
                for event in converter.feed(chunk):
                    yield event
            for event in converter.flush():
                yield event
        except Exception as exc:
            logger.error(f"SSE adapter: source stream failed: {type(exc).__name__}", exc_info=True)
            for event in converter.flush():
                yield event
            yield converter.error_event(source_error_payload(exc, error_detail_level))
        if converter.invalid_lines:
            logger.warning(f"SSE adapter: {converter.invalid_lines} unparseable stream line(s) were reported as errors")
        yield DONE_EVENT
    finally:
        await _close_quietly(body_iterator)


def _add_vary_accept(response: StreamingResponse) -> None:
    existing = response.headers.get("vary")
    if not existing:
        response.headers["Vary"] = "Accept"
    elif "accept" not in {v.strip().lower() for v in existing.split(",")}:
        response.headers["Vary"] = f"{existing}, Accept"


def finalize_stream_response(
    response: Any,
    negotiated: bool,
    hide: bool,
    error_detail_level: ErrorDetailLevel = ErrorDetailLevel.STANDARD,
) -> Any:
    """Apply, in order: tool-output hiding, SSE conversion (when negotiated), then headers.

    Each caller decides `hide` itself. A non-streaming response is only hidden, never converted. An NDJSON
    streaming response keeps its body and only gains `Vary: Accept`.
    """
    if hide:
        response = strip_response(response)
    if not isinstance(response, StreamingResponse):
        return response
    if negotiated:
        response.body_iterator = convert(response.body_iterator, error_detail_level)
        response.media_type = SSE_MEDIA_TYPE
        response.headers["content-type"] = f"{SSE_MEDIA_TYPE}; charset=utf-8"
        response.headers["Cache-Control"] = "no-cache"
        response.headers["X-Accel-Buffering"] = "no"
    _add_vary_accept(response)
    return response
