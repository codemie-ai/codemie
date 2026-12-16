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

"""A user message's content: the runtime payload (contract 257a937) and the stored ``user.message`` shape."""

from __future__ import annotations

from codemie.service.codeminions.channel.content import MessageContent
from codemie.service.codeminions.channel.outbox import text_content


def test_text_is_the_one_text_part_with_no_option():
    content = MessageContent.of_text("fix it")

    assert content.text == "fix it"
    assert content.payload() == {"content": [{"type": "text", "text": "fix it"}], "options": {}}
    assert text_content("fix it") == content.payload()


def test_the_stored_event_keeps_text_and_carries_the_same_parts():
    assert MessageContent.of_text("fix it").stored() == {
        "text": "fix it",
        "content": [{"type": "text", "text": "fix it"}],
    }


def test_a_displayed_message_stores_what_the_user_saw_and_sends_the_agent_its_full_text():
    action = {"version": "v0.9", "action": {"name": "answer", "surfaceId": "q-1"}}
    content = MessageContent.of_text("Yes\n\n[Structured response to surface q-1]\n{}").shown_as(
        "Yes", {"a2ui_action": action, "a2ui_data_model": {"answers": [["Yes"]]}}
    )

    assert content.payload()["content"] == [{"type": "text", "text": "Yes\n\n[Structured response to surface q-1]\n{}"}]
    assert content.stored() == {
        "text": "Yes",
        "content": [{"type": "text", "text": "Yes"}],
        "a2ui_action": action,
        "a2ui_data_model": {"answers": [["Yes"]]},
    }


# --- the file part (EPMCDME-18557, AC18) -----------------------------------------------------------------------------


def test_a_file_part_travels_in_the_payload_and_text_is_unchanged():
    from codemie.service.codeminions.channel.content import FilePart, MessageContent, TextPart

    content = MessageContent(parts=(TextPart("see it"), FilePart(path="/var/work/workspace/a.txt", name="a.txt")))

    assert content.text == "see it"
    assert content.payload()["content"] == [
        {"type": "text", "text": "see it"},
        {"type": "file", "path": "/var/work/workspace/a.txt", "name": "a.txt"},
    ]
    assert content.stored()["content"][1] == {"type": "file", "path": "/var/work/workspace/a.txt", "name": "a.txt"}


def test_a_file_part_with_no_fields_is_a_bare_file_part():
    from codemie.service.codeminions.channel.content import FilePart

    assert FilePart().wire() == {"type": "file"}
