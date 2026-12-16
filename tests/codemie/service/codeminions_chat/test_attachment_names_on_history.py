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


"""The user's attachments stay on the minion message when the chat is reopened (EPMCDME-18557, AC4)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from codemie.service.codeminions.channel.content import MessageContent
from codemie.service.codeminions_chat import history_pairs
from codemie.service.codeminions_chat.turn_sender import _attached


def _message(names):
    return SimpleNamespace(chat=SimpleNamespace(file_names=names))


def test_the_stored_event_keeps_the_attachment_names_and_the_agent_text_is_unchanged():
    content = _attached(MessageContent.of_text("read it"), _message(["tok-1"]))

    assert content.stored()["file_names"] == ["tok-1"]
    assert content.payload()["content"] == [{"type": "text", "text": "read it"}]


def test_no_attachments_leave_the_stored_event_as_it_was():
    content = _attached(MessageContent.of_text("read it"), _message(None))

    assert "file_names" not in content.stored()


def test_the_attachments_survive_a_displayed_text_too():
    content = MessageContent.of_text("told").shown_as("shown")

    assert _attached(content, _message(["tok-1"])).stored() == {
        "text": "shown",
        "content": [{"type": "text", "text": "shown"}],
        "file_names": ["tok-1"],
    }


def test_the_user_entry_of_a_new_pair_shows_the_attachments():
    row = SimpleNamespace(kind=next(iter(history_pairs.ENTRY_OPENING_KINDS)), payload={"file_names": ["tok-1", 3]})

    assert history_pairs._attachment_names(row) == ["tok-1"]
    pair = history_pairs._missing_roles("ref", {}, history_pairs._PairEntry("read it", 0, datetime.now(UTC), ["tok-1"]))
    by_role = {entry.role.value: entry.file_names for entry in pair}
    assert by_role["User"] == ["tok-1"] and not by_role["Assistant"]
