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

from types import SimpleNamespace

import pytest

from codemie.service.conversation import clear_participants


@pytest.fixture(autouse=True)
def _empty_registry(monkeypatch):
    monkeypatch.setattr(clear_participants, "_PARTICIPANTS", {})


def test_participants_are_found_in_registration_order_and_a_regular_chat_has_none():
    first, second = object(), object()
    clear_participants.register("a", lambda c: c.kind == "x", first)
    clear_participants.register("b", lambda c: c.kind == "x", second)
    clear_participants.register("c", lambda c: c.kind == "y", object())

    assert clear_participants.participants_for(SimpleNamespace(kind="x")) == [first, second]
    assert clear_participants.participants_for(SimpleNamespace(kind="regular")) == []


def test_registering_a_name_again_replaces_the_participant_and_keeps_its_place():
    old, other, new = object(), object(), object()
    clear_participants.register("a", lambda c: True, old)
    clear_participants.register("b", lambda c: True, other)
    clear_participants.register("a", lambda c: True, new)

    assert clear_participants.participants_for(SimpleNamespace()) == [new, other]
