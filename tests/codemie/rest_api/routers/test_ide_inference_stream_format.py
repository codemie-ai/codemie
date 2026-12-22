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

"""The IDE inference route is NDJSON only: an Accept or stream_format asking for SSE must not reach the shared helper."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.core.models import IdeChatRequest
from codemie.rest_api.routers.ide import inference
from codemie.rest_api.security.user import User
from codemie.rest_api.sse_adapter import negotiate

IDE = "codemie.rest_api.routers.ide"


@pytest.mark.asyncio
@pytest.mark.parametrize("body_format", [None, "sse"])
async def test_inference_forces_ndjson_even_when_sse_is_asked_for(body_format):
    request = IdeChatRequest(text="hi", stream=True, stream_format=body_format)
    ask = AsyncMock(return_value="ok")
    with (
        patch(f"{IDE}.get_assistant_by_id_or_raise", return_value=MagicMock()),
        patch(f"{IDE}.ask_assistant_by_id", ask),
        patch(f"{IDE}.AgentMonitoringService"),
    ):
        await inference(MagicMock(), "a-1", MagicMock(), request, User(id="u"))

    sent = ask.await_args.kwargs["request"]
    assert sent.stream_format == "ndjson"
    assert negotiate(sent.stream, sent.stream_format, "text/event-stream") is False
