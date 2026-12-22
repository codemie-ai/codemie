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

"""``send_interrupt``: the bare ``session.interrupt`` the Clear sends to end a running turn."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from codemie.service.codeminions.channel.outbox import INTERRUPT_KIND
from codemie.service.codeminions.sessions.messages import SessionMessages
from codemie.service.codeminions_chat.user_sessions import CodeMinionUserSessions

pytestmark = pytest.mark.asyncio


async def test_send_interrupt_sends_a_bare_unrecorded_interrupt():
    host = MagicMock()
    host.send_unrecorded = AsyncMock()
    messages = SessionMessages(MagicMock(), MagicMock(), MagicMock(), host)
    session_id = uuid4()

    await messages.send_interrupt(str(session_id))

    host.send_unrecorded.assert_awaited_once_with(session_id, INTERRUPT_KIND, {})


async def test_user_sessions_send_interrupt_delegates_to_the_messages():
    messages = MagicMock()
    messages.send_interrupt = AsyncMock()
    sessions = CodeMinionUserSessions.__new__(CodeMinionUserSessions)
    sessions._require_messages = lambda: messages

    await sessions.send_interrupt("sid")

    messages.send_interrupt.assert_awaited_once_with("sid")
