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

"""``initial_assistant_type`` (EPMCDME-19144): the type string the registries are keyed by, None when unknown."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from codemie.rest_api.models.assistant import AssistantType
from codemie.rest_api.routers.conversation import _common
from codemie.service.codeminions_chat.assistant_kind import CODEMINION_KIND


def _type_of(conversation, **find):
    with patch.object(_common.Assistant, "find_by_id", **find):
        return _common.initial_assistant_type(conversation)


def test_a_codeminion_chat_gives_the_registered_type_string():
    chat = SimpleNamespace(initial_assistant_id="a-1")

    assert _type_of(chat, return_value=SimpleNamespace(type=AssistantType.CODEMINION)) == CODEMINION_KIND.name


def test_a_chat_with_no_assistant_id_has_no_type():
    assert _type_of(SimpleNamespace(initial_assistant_id=None)) is None
    assert _common.initial_assistant_type(None) is None


def test_a_virtual_assistant_id_has_no_type():
    assert _type_of(SimpleNamespace(initial_assistant_id="ide"), side_effect=KeyError("ide")) is None


def test_an_assistant_that_is_gone_has_no_type():
    assert _type_of(SimpleNamespace(initial_assistant_id="a-1"), return_value=None) is None
