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


"""READ is checked on the raw conversation row before the expanding loader (fold cache write) runs."""

from unittest.mock import MagicMock, Mock, patch

import pytest

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import AssistantChatRequest
from codemie.rest_api.handlers.assistant_handlers import StandardAssistantHandler
from codemie.rest_api.security.user import User

MODULE = "codemie.rest_api.handlers.assistant_handlers"


@pytest.fixture
def handler():
    user = Mock(spec=User)
    user.id = "user-123"
    user.username = "testuser"
    user.name = "Test User"
    assistant = MagicMock()
    assistant.id = "assistant-123"
    return StandardAssistantHandler(assistant, user, "req-1")


def _request():
    return AssistantChatRequest(text="hi", conversation_id="foreign-conv")


@pytest.mark.parametrize(
    "method",
    ["_populate_conversation_history_legacy", "_guard_conversation_not_finished"],
)
def test_foreign_conversation_refused_before_expanding_loader(handler, method):
    raw = MagicMock(user_id="someone-else")
    with (
        patch(f"{MODULE}.Conversation") as conv_cls,
        patch(f"{MODULE}.Ability") as ability_cls,
    ):
        conv_cls.find_owner_ref.return_value = raw
        ability_cls.return_value.can.return_value = False
        with pytest.raises(ExtendedHTTPException) as exc:
            getattr(handler, method)(_request())

    assert exc.value.code == 403
    conv_cls.find_by_id.assert_not_called()


def test_readable_conversation_is_then_loaded_with_expansion(handler):
    raw = MagicMock(user_id="user-123")
    expanded = MagicMock(user_id="user-123", history=[])
    with (
        patch(f"{MODULE}.Conversation") as conv_cls,
        patch(f"{MODULE}.Ability") as ability_cls,
        patch(f"{MODULE}._guard_finished"),
    ):
        conv_cls.find_owner_ref.return_value = raw
        conv_cls.find_by_id.return_value = expanded
        ability_cls.return_value.can.return_value = True
        handler._populate_conversation_history_legacy(_request())

    conv_cls.find_by_id.assert_called_once_with("foreign-conv")


def test_read_is_checked_on_the_primary_key_row_the_expanding_loader_returns(handler):
    raw = MagicMock(user_id="user-123")
    with (
        patch(f"{MODULE}.Conversation") as conv_cls,
        patch(f"{MODULE}.Ability") as ability_cls,
        patch(f"{MODULE}._guard_finished"),
    ):
        conv_cls.find_owner_ref.return_value = raw
        conv_cls.find_by_id.return_value = MagicMock(user_id="user-123", history=[])
        ability_cls.return_value.can.return_value = True
        handler._populate_conversation_history_legacy(_request())

    conv_cls.find_owner_ref.assert_called_once_with("foreign-conv")
    conv_cls.find_by_conversation_id.assert_not_called()
