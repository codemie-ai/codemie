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

"""``DELETE /conversations/{id}/history`` (EPMCDME-19144): every chat is cleared by the one transaction of
``ConversationService.clear_conversation``, whatever its kind; a finished chat is 409 before anything runs."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.routers.conversation import history

_CHAT = SimpleNamespace(id="c-1", finished_at=None)
_USER = SimpleNamespace(id="u-1")


async def _clear(chat=_CHAT):
    with (
        patch.object(history, "_clearable_conversation", return_value=chat),
        patch.object(history.ConversationService, "clear_conversation", return_value=_CHAT) as clear,
        patch.object(history, "_with_stripped_history", side_effect=lambda conversation: conversation),
    ):
        result = await history.delete_conversation_history(MagicMock(), "c-1", _USER)
    return result, clear


@pytest.mark.asyncio
async def test_a_chat_is_cleared_by_the_one_transaction_of_the_conversation_service_and_its_result_is_returned():
    result, clear = await _clear()

    assert result is _CHAT
    clear.assert_called_once_with("c-1")


@pytest.mark.asyncio
async def test_a_finished_chat_is_409_before_the_clear_runs():
    with pytest.raises(ExtendedHTTPException) as raised:
        await _clear(SimpleNamespace(id="c-1", finished_at="2026-12-17T00:00:00"))

    assert raised.value.code == 409
