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

"""The stream-resume route on a conversation whose running turn registered a stream handle (A2A, hedged): the handle
has no live stream to replay, so the route answers an empty stream as it does with no generation."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

from starlette.responses import StreamingResponse

from codemie.rest_api.routers.conversation import streaming
from codemie.service.conversation.assistant_turns import _StreamHandle
from codemie.service.generation_manager import GenerationManager

CONVERSATION = "c-stream-resume"


async def _collect(body) -> list:
    return [chunk async for chunk in body]


def test_resuming_a_turn_with_a_stream_handle_answers_an_empty_stream():
    loop = asyncio.new_event_loop()
    handle = _StreamHandle("r-1", CONVERSATION, loop)
    GenerationManager().register(CONVERSATION, handle)  # type: ignore[arg-type]
    conversation = MagicMock(is_workflow_conversation=False, assistant_ids=[], initial_assistant_id=None)
    try:
        with (
            patch.object(streaming, "refuse_before_expansion"),
            patch.object(streaming.Conversation, "find_by_id", return_value=conversation),
            patch.object(streaming, "Ability") as ability,
        ):
            ability.return_value.can.return_value = True
            response = streaming.get_conversation_stream(CONVERSATION, user=MagicMock())

        assert isinstance(response, StreamingResponse)
        assert loop.run_until_complete(_collect(response.body_iterator)) == []
    finally:
        GenerationManager().unregister(CONVERSATION, handle)  # type: ignore[arg-type]
        loop.close()
