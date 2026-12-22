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


"""SSE selection and ordering at the assistant routes (EPMCDME-18266)."""

import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest
from starlette.responses import StreamingResponse

from codemie.core.models import AssistantChatRequest
from codemie.rest_api.models.assistant import Assistant, ToolCallResumeRequest
from codemie.rest_api.routers.assistant._ask import _ask_assistant, _ask_virtual_assistant
from codemie.rest_api.routers.assistant.execution import _ask_assistant_resume
from codemie.rest_api.security.user import User
from codemie.rest_api.sse_adapter import finalize_stream_response

SECRET = "SECRET-TOOL-OUTPUT"


def _line(**kwargs) -> str:
    return json.dumps(kwargs) + "\n"


def _stream() -> StreamingResponse:
    return StreamingResponse(
        iter(
            [
                _line(thought={"id": "1", "message": SECRET}),
                _line(generated_chunk="a"),
                _line(last=True, generated="a", success=True),
            ]
        ),
        media_type="application/x-ndjson",
    )


def _body(resp: StreamingResponse) -> str:
    async def _collect():
        return "".join([c.decode() if isinstance(c, bytes) else c async for c in resp.body_iterator])

    return asyncio.run(_collect())


def _assistant(hide: bool) -> MagicMock:
    assistant = MagicMock(spec=Assistant)
    assistant.id = "assistant-123"
    assistant.project = "test-project"
    assistant.hide_tool_outputs = hide
    return assistant


def _raw_request(accept: str | None = None) -> MagicMock:
    raw = MagicMock(state=MagicMock(uuid="req-1"))
    raw.headers = {"accept": accept} if accept else {}
    return raw


@pytest.fixture
def user():
    return MagicMock(spec=User)


def _ask(assistant, raw_request, user, request, hide=None):
    handler = MagicMock()
    handler.process_request.return_value = _stream()
    with (
        patch("codemie.rest_api.routers.assistant._ask.assistant_user_interaction_service.record_usage"),
        patch("codemie.rest_api.routers.assistant._ask.request_summary_manager.create_request_summary"),
        patch("codemie.rest_api.routers.utils.Ability") as ability,
        patch("codemie.rest_api.routers.assistant._ask.GuardrailService.apply_guardrails_for_entity") as guard,
        patch("codemie.rest_api.routers.assistant._ask.get_request_handler", return_value=handler),
    ):
        ability.return_value.can.return_value = True
        guard.return_value = ("hi", None)
        return _ask_assistant(assistant, raw_request, request, user, MagicMock(), hide_tool_outputs=hide)


def _ask_virtual(assistant, raw_request, user, request):
    handler = MagicMock()
    handler.process_request.return_value = _stream()
    with (
        patch("codemie.rest_api.routers.assistant._ask.request_summary_manager.create_request_summary"),
        patch("codemie.rest_api.routers.assistant._ask.get_request_handler", return_value=handler),
    ):
        return _ask_virtual_assistant(assistant, raw_request, request, user, MagicMock())


def _resume(assistant, raw_request, user, request, version_hides=False):
    handler = MagicMock()
    handler.resume_tool_call.return_value = (_stream(), _assistant(version_hides))
    with patch("codemie.rest_api.handlers.assistant_handlers.get_request_handler", return_value=handler):
        return _ask_assistant_resume(assistant, raw_request, request, user, MagicMock())


def _assert_sse(resp, hidden):
    assert resp.media_type == "text/event-stream"
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["cache-control"] == "no-cache"
    assert resp.headers["x-accel-buffering"] == "no"
    assert resp.headers["vary"] == "Accept"
    body = _body(resp)
    assert body.endswith("data: [DONE]\n\n")
    assert "event: result" in body
    if hidden:
        assert SECRET not in body
        assert "event: thought" not in body
    else:
        assert SECRET in body


ROUTES = ["ask", "virtual", "resume"]


def _call(route, hide, request_kwargs, accept):
    user = MagicMock(spec=User)
    raw = _raw_request(accept)
    assistant = _assistant(hide)
    if route == "ask":
        return _ask(assistant, raw, user, AssistantChatRequest(text="hi", **request_kwargs))
    if route == "virtual":
        return _ask_virtual(assistant, raw, user, AssistantChatRequest(text="hi", **request_kwargs))
    return _resume(assistant, raw, user, ToolCallResumeRequest(conversation_id="c", action="allow", **request_kwargs))


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("hide", [True, False])
def test_sse_by_stream_format_hides_before_converting(route, hide):
    resp = _call(route, hide, {"stream": True, "stream_format": "sse"}, None)
    _assert_sse(resp, hide)


@pytest.mark.parametrize("route", ROUTES)
def test_sse_by_explicit_accept_header(route):
    resp = _call(route, False, {"stream": True}, "text/event-stream")
    _assert_sse(resp, False)


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    "request_kwargs,accept",
    [
        ({"stream": True}, None),
        ({"stream": True}, "*/*"),
        ({"stream": True, "stream_format": "ndjson"}, "text/event-stream"),
    ],
)
def test_ndjson_is_byte_identical_with_only_vary_added(route, request_kwargs, accept):
    resp = _call(route, False, request_kwargs, accept)
    assert resp.media_type == "application/x-ndjson"
    assert resp.headers["vary"] == "Accept"
    assert "x-accel-buffering" not in resp.headers
    assert _body(resp) == _body(_stream())


def test_stream_false_ignores_field_and_header_and_non_streaming_is_returned_as_is():
    plain = MagicMock()
    assert finalize_stream_response(plain, negotiated=False, hide=False) is plain


def test_any_ndjson_stream_is_converted_and_hidden_by_finalize():
    resp = finalize_stream_response(_stream(), negotiated=True, hide=True)
    _assert_sse(resp, True)


def test_closing_sse_response_closes_the_source_so_disconnect_handoff_runs():
    handed_off = []

    async def source():
        try:
            yield _line(generated_chunk="a")
            yield _line(generated_chunk="b")
        finally:
            handed_off.append(True)

    resp = StreamingResponse(source())

    async def go():
        out = finalize_stream_response(resp, negotiated=True, hide=False).body_iterator
        await out.__anext__()
        await out.aclose()

    asyncio.run(go())
    assert handed_off == [True]


def test_vary_is_merged_with_an_existing_header():
    resp = StreamingResponse(iter([]), headers={"Vary": "Origin"})
    finalize_stream_response(resp, negotiated=False, hide=False)
    assert resp.headers["vary"] == "Origin, Accept"
