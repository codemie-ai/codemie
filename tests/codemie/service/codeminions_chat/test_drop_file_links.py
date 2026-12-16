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


"""A Markdown link to a file path is shown as its label in a minion's answer (EPMCDME-18557)."""

import pytest

from codemie.service.codeminions_chat.answer_links import drop_file_links
from codemie.service.codeminions_chat.workspace_instructions import workspace_instructions


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("See [report](/var/work/workspace/report.html).", "See report."),
        ("See [report](report.html) now", "See report now"),
        ("[r](./out/report.csv) and [s](../s.txt)", "r and s"),
        ("[r](</var/work/workspace/q3 final.csv>)", "r"),
        ("[r](/var/work/workspace/q3%20final.csv)", "r"),
    ],
)
def test_a_link_to_a_file_path_renders_as_its_label(text, expected):
    assert drop_file_links(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "[doc](https://example.com/a.html)",
        "[doc](http://example.com/a)",
        "[mail](mailto:a@b.c)",
        "[file](sandbox:/v1/files/abc)",
        "[file](/v1/files/abc/download)",
        "[top](#section)",
        "[cdn](//example.com/a.js)",
        "![chart](/var/work/workspace/chart.png)",
        "Saved to /var/work/workspace/report.html and report.html",
        "",
    ],
)
def test_other_links_images_and_bare_paths_stay_as_they_are(text):
    assert drop_file_links(text) == text


def test_the_instructions_tell_the_minion_not_to_link_files():
    block = workspace_instructions()

    assert "do not make a Markdown link" in block
    assert "cards under your answer" in block
    assert "as a Markdown link, for example" not in block


def test_the_closing_frame_carries_the_answer_without_file_links():
    from codemie.service.codeminions_chat.chat_projection import PageContext, project_page
    from tests.codemie.service.codeminions_chat.test_chat_projection_nesting import _event

    chunk = _event(
        1,
        "agent.update",
        {
            "sessionId": "s-1",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "Done: [report](/var/work/workspace/report.html)"},
            },
        },
    )
    turn_end = _event(2, "agent.turn_end", {"stopReason": "end_turn"})

    frames = [frame for frames in project_page([chunk, turn_end], PageContext()) for frame in frames or []]

    assert [frame.generated for frame in frames if frame.last] == ["Done: report"]


def test_a_text_thought_chunk_is_shown_without_a_whole_file_link():
    from codemie.service.codeminions_chat.chat_projection import PageContext, project_page
    from tests.codemie.service.codeminions_chat.test_chat_projection_nesting import _event

    chunk = _event(
        1,
        "agent.update",
        {
            "sessionId": "s-1",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "Saved [a](/var/work/workspace/a.txt)"},
            },
        },
    )

    [frames] = project_page([chunk], PageContext())

    assert [frame.thought.message for frame in frames if frame.thought] == ["Saved a"]


def test_a_stored_text_thought_split_across_chunks_is_shown_without_the_file_link():
    from codemie.service.codeminions_chat.codeminion_turn_materializer import _without_file_links

    thoughts = [
        {"id": "agent:text:3", "message": "Saved [a](/var/work/workspace/a.txt) there"},
        {"id": "agent:thinking:1", "message": "[x](/y.txt)"},
        {"id": "agent:tool1", "message": None},
    ]

    kept = _without_file_links(thoughts)

    assert [thought["message"] for thought in kept] == ["Saved a there", "[x](/y.txt)", None]
