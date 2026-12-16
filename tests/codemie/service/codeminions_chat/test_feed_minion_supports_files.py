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

"""The capability flag ``supports_files`` on the minion's state detail (EPMCDME-18557, decision 4).

It is read where the UI reads the minion session: ``state.sources.codeminion.detail`` of the conversation state. The
value is ``takes_files`` of the session's binding: a binding that said hello without the ``file`` part is false; no
binding, or one not yet heard from, is true (CR-025).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from codemie.service.codeminions import feature
from codemie.service.codeminions_chat.feed_minion_source import MinionFeedDeps, MinionFeedSource
from tests.codemie.service.codeminions_chat.test_feed_minion_source import (
    _CONVERSATION,
    _OWNER,
    _Approvals,
    _Events,
    _session,
    _two_turns,
)


class _SessionsWithBinding:
    def __init__(self, sessions: list, binding: SimpleNamespace | None) -> None:
        self.sessions = sessions
        self._binding = binding

    def list(self, conversation_id: str | None = None, **_: object) -> list:
        return [row for row in self.sessions if row.conversation_id == conversation_id]

    def binding(self, session_id: str) -> SimpleNamespace | None:
        return self._binding


def _detail(binding: SimpleNamespace | None) -> dict:
    deps = MinionFeedDeps(
        events=_Events(_two_turns()),
        approvals=_Approvals(),
        sessions=_SessionsWithBinding([_session()], binding),
        aliases=lambda ids: {},
    )
    with patch.object(feature, "codeminions_enabled", return_value=True):
        page = MinionFeedSource(lambda: deps).page(_CONVERSATION, _OWNER, None, 100)
    return page.state.detail


@pytest.fixture(autouse=True)
def flag_on():
    with patch.object(feature, "codeminions_enabled", return_value=True):
        yield


def test_the_minion_detail_says_the_binding_takes_files():
    binding = SimpleNamespace(supports_files=True, contract_version="1")

    assert _detail(binding)["supports_files"] is True


def test_the_minion_detail_says_an_old_runtime_takes_no_files():
    binding = SimpleNamespace(supports_files=False, contract_version="1")

    assert _detail(binding)["supports_files"] is False


def test_a_session_without_a_binding_takes_files():
    assert _detail(None)["supports_files"] is True


def test_a_binding_not_yet_heard_from_takes_files():
    binding = SimpleNamespace(supports_files=False, contract_version=None)

    assert _detail(binding)["supports_files"] is True
