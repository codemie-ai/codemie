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

"""The fence of a send against a Clear (EPMCDME-19144): an input carries the epoch it was admitted at and is 409
``stale_after_reset`` when a Clear committed since. Stop never waits."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.service.codeminions.sessions.refusals import QuestionClosed, StaleAfterReset
from codemie.service.codeminions_chat.http_errors import http_error
from codemie.service.codeminions_chat.user_sessions import CodeMinionUserSessions


def _sessions(epoch: int = 0) -> CodeMinionUserSessions:
    """A user API whose marker store answers ``epoch`` for every session."""
    service = CodeMinionUserSessions(MagicMock(), MagicMock(engine=None), MagicMock(), MagicMock())
    service._marks = SimpleNamespace(epoch=lambda session_id: epoch)
    service._repo = SimpleNamespace(list=lambda **kw: [SimpleNamespace(id="s-1")])
    return service


def test_a_decision_a_clear_closed_is_told_apart_from_any_other_closed_decision():
    from codemie.repository.conversation_decision_repository import CLOSED_BY_RESET  # noqa: PLC0415
    from codemie.service.codeminions_chat.feed_minion_decisions import MinionDecisionHooks  # noqa: PLC0415

    hooks = MinionDecisionHooks()

    assert hooks.not_pending_reason(SimpleNamespace(decided_by=CLOSED_BY_RESET)) == StaleAfterReset.reason
    assert hooks.not_pending_reason(SimpleNamespace(decided_by="session-stopped")) is None


def test_the_service_asks_the_hooks_of_the_items_source_for_the_reason():
    from codemie.repository.conversation_decision_repository import CLOSED_BY_RESET  # noqa: PLC0415
    from codemie.service.codeminions_chat.feed_minion_decisions import MinionDecisionHooks  # noqa: PLC0415
    from codemie.service.conversation import decisions  # noqa: PLC0415
    from codemie.service.conversation.decisions import DecisionService, ResolvedItem  # noqa: PLC0415

    rows = {"d-reset": SimpleNamespace(decided_by=CLOSED_BY_RESET)}
    service = DecisionService()
    item = lambda decision_id, source: ResolvedItem("c-1", decision_id, source, "a-1")  # noqa: E731

    with (
        patch.object(service, "_repository", return_value=SimpleNamespace(get=rows.get)),
        patch.dict(decisions._HOOKS, {"codeminion": MinionDecisionHooks(), "plain": SimpleNamespace()}),
    ):
        assert service.not_pending_reason(item("d-reset", "codeminion")) == "stale_after_reset"
        assert service.not_pending_reason(item("gone", "codeminion")) is None
        assert service.not_pending_reason(item("d-reset", "plain")) is None


@pytest.mark.asyncio
async def test_stop_does_not_wait_for_a_clear():
    service = _sessions()
    service._owned = lambda user, session_id: None
    service._view_by_id = lambda session_id: None
    service._sessions = MagicMock(stop=AsyncMock())

    await asyncio.wait_for(service.stop(SimpleNamespace(id="u1"), "s-1"), timeout=1)

    service._sessions.stop.assert_awaited_once()


def test_stale_after_reset_is_a_409_conflict_that_is_not_a_closed_question():
    assert not issubclass(StaleAfterReset, QuestionClosed)
    answer = http_error(StaleAfterReset("cleared"))
    assert (answer.code, answer.details) == (409, {"reason": "stale_after_reset"})


@pytest.mark.asyncio
async def test_input_epoch_is_the_sessions_epoch():
    assert await _sessions(3).input_epoch("s-1") == 3
    assert await _sessions().input_epoch("s-1") == 0


def _acting(epoch: int = 0) -> CodeMinionUserSessions:
    service = _sessions(epoch)
    service._owned_readable = lambda user, session_id, **kw: SimpleNamespace(state="work")
    service._view_by_id = lambda session_id: None
    service._messages = MagicMock(send_message=AsyncMock(), send_answer=AsyncMock())
    service._sessions = MagicMock(continue_session=AsyncMock())
    return service


@pytest.mark.asyncio
async def test_message_and_answer_and_continue_carry_the_epoch_captured_at_their_first_read():
    user, content = SimpleNamespace(id="u1"), MagicMock()
    service = _acting(4)

    await service.message(user, "s-1", content)
    await service.answer(user, "s-1", "q-1", "yes")
    await service.continue_(user, "s-1", content)

    service._messages.send_message.assert_awaited_once_with("s-1", content, record=True, epoch=4)
    service._messages.send_answer.assert_awaited_once_with("s-1", "q-1", "yes", record=True, epoch=4)
    service._sessions.continue_session.assert_awaited_once_with("s-1", content, epoch=4, apply_answers=True)


@pytest.mark.asyncio
async def test_an_epoch_the_caller_captured_earlier_is_not_read_again():
    user, content = SimpleNamespace(id="u1"), MagicMock()
    service = _acting(9)

    await service.message(user, "s-1", content, epoch=2)

    service._messages.send_message.assert_awaited_once_with("s-1", content, record=True, epoch=2)
