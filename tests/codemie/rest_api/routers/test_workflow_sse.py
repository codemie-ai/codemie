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

"""SSE selection for workflow start and resume streams (EPMCDME-18266)."""

import asyncio
import json
import queue as queue_module
from unittest.mock import MagicMock, patch

import pytest

from codemie.rest_api.routers import workflow_executions as router
from codemie.rest_api.routers.utils import _handle_streaming_execution
from codemie.service.workflow_recovery.resume_locally import ResumeLocallyOutcome, ResumeResult

EXECUTION_ID = "exec-1"


class _FakeQueue:
    def __init__(self):
        self.queue = queue_module.Queue()
        self.closed = False

    def close(self):
        self.closed = True
        self.queue.put(StopIteration)

    def is_closed(self):
        return self.closed


def _thought(message: str) -> str:
    return json.dumps({"thought": {"id": "t1", "message": message, "author_type": "System"}})


def _state(event_type: str) -> str:
    return json.dumps({"workflow_state": {"id": "s1", "name": "step", "status": "ok", "event_type": event_type}})


def _resume_locally_stub(execution_id, source, prepare, start, **_kwargs):
    """The recovery service reads the row and claims it; the route's own part is prepare, then start."""
    return ResumeLocallyOutcome(ResumeResult.STARTED, value=start(prepare(MagicMock())))


def _run(negotiated: bool, items: list[str]):
    gen = _FakeQueue()
    raw = MagicMock()
    with patch("codemie.rest_api.routers.utils.ThreadPoolExecutor.submit") as submit:

        def produce(func, *args, **kwargs):
            for item in items:
                gen.queue.put(item)
            gen.close()

        submit.side_effect = produce
        response = _handle_streaming_execution(MagicMock(), raw, gen, EXECUTION_ID, negotiated=negotiated)

        async def collect():
            return "".join([c.decode() if isinstance(c, bytes) else c async for c in response.body_iterator])

        return response, asyncio.run(collect()), raw, gen


def test_sse_workflow_stream_has_steps_result_and_done():
    response, body, _, _ = _run(True, [_state("state_start"), _state("state_finish")])
    assert response.media_type == "text/event-stream"
    assert response.headers["vary"] == "Accept"
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    assert body.index("event: workflow_step_started") < body.index("event: workflow_step_finished")
    assert body.index("event: workflow_step_finished") < body.index("event: result")
    assert body.endswith("data: [DONE]\n\n")
    assert EXECUTION_ID in body


def test_ndjson_workflow_stream_unchanged_except_vary():
    response, body, _, _ = _run(False, [_thought("hello")])
    assert response.media_type == "application/x-ndjson"
    assert response.headers["vary"] == "Accept"
    lines = [json.loads(line) for line in body.splitlines()]
    assert lines[0]["thought"]["message"] == "hello"
    assert lines[-1]["last"] is True


def test_workflow_failure_is_a_thought_and_result_without_error_event():
    _, body, _, _ = _run(True, [_thought("Workflow failed: boom")])
    assert "event: thought" in body
    assert "event: result" in body
    assert "event: error" not in body


def test_disconnect_handler_registered_and_closes_generator():
    _, _, raw, gen = _run(True, [_thought("x")])
    callback = raw.state.on_disconnect.call_args.args[0]
    gen.closed = False
    callback()
    assert gen.closed is True


def _create_request(**kwargs):
    from codemie.core.workflow_models.workflow_execution import CreateWorkflowExecutionRequest

    return CreateWorkflowExecutionRequest(user_input="x", stream=True, **kwargs)


@pytest.mark.parametrize(
    "stream_format,accept,expected",
    [
        ("sse", None, True),
        (None, "text/event-stream", True),
        (None, "*/*", False),
        ("ndjson", "text/event-stream", False),
    ],
)
def test_start_passes_negotiated_flag(stream_format, accept, expected):
    from fastapi import Request

    raw = MagicMock(spec=Request)
    raw.headers = {"accept": accept} if accept else {}
    with (
        patch.object(router, "WorkflowService"),
        patch.object(router, "Ability") as ability,
        patch.object(router, "WorkflowExecutor"),
        patch.object(router, "request_summary_manager_module"),
        patch.object(router, "set_disable_prompt_cache"),
        patch.object(router, "ThreadedGenerator"),
        patch.object(router, "DualQueue"),
        patch.object(router, "_validate_workflow_supports_files_and_raise"),
        patch.object(router, "_validate_remote_entities_and_raise"),
        patch.object(router, "_handle_streaming_execution") as handle,
    ):
        ability.return_value.can.return_value = True
        router.create_workflow_execution(
            request=_create_request(stream_format=stream_format),
            workflow_id="wf",
            background_tasks=MagicMock(),
            raw_request=raw,
            user=MagicMock(),
        )
    assert handle.call_args.kwargs["negotiated"] is expected


@pytest.mark.parametrize(
    "stream_format,accept,expected",
    [
        ("sse", None, True),
        (None, "text/event-stream", True),
        (None, "*/*", False),
        ("ndjson", "text/event-stream", False),
    ],
)
def test_resume_passes_negotiated_flag_from_query_param(stream_format, accept, expected):
    from fastapi import Request

    raw = MagicMock(spec=Request)
    raw.headers = {"accept": accept} if accept else {}
    with (
        patch.object(router, "WorkflowService") as service,
        patch.object(router, "Ability") as ability,
        patch.object(router, "WorkflowExecutor"),
        patch.object(router, "request_summary_manager_module"),
        patch.object(router, "set_disable_prompt_cache"),
        patch.object(router, "ThreadedGenerator"),
        patch.object(router, "ThoughtQueue"),
        patch.object(router, "DualQueue"),
        patch.object(router, "resume_locally", side_effect=_resume_locally_stub),
        patch.object(router, "_handle_streaming_execution") as handle,
    ):
        ability.return_value.can.return_value = True
        service.return_value.get_workflow.return_value = MagicMock(mode="sequential", project="p")
        service.return_value.find_workflow_execution_by_id.return_value = MagicMock(
            execution_id="e", workflow_id="wf", history=[]
        )
        router.resume_workflow_execution(
            workflow_id="wf",
            execution_id="e",
            background_tasks=MagicMock(),
            raw_request=raw,
            user=MagicMock(),
            propagate_headers=False,
            disable_cache=True,
            stream=True,
            stream_format=stream_format,
            body=None,
        )
    assert handle.call_args.kwargs["negotiated"] is expected
