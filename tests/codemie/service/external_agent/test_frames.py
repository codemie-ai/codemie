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

import ast
import json
import uuid
from pathlib import Path

from codemie.service.external_agent import frames
from codemie.service.external_agent.frames import answer_chunk, error_frame, final_frame, thought_frame


def test_default_thought_dumps_empty_metadata_and_null_input_text():
    dumped = thought_frame("Agent X", "Agent", "hello").model_dump_json()

    assert '"metadata":{}' in dumped
    assert '"input_text":null' in dumped


def test_thought_frame_values_and_defaults():
    result = thought_frame("Agent X", "Agent", "hello")
    thought = result.thought

    assert thought.author_name == "Agent X"
    assert thought.author_type == "Agent"
    assert thought.message == "hello"
    assert thought.in_progress is True
    assert thought.error is False
    assert thought.parent_id is None
    assert str(uuid.UUID(thought.id)) == thought.id
    assert result.generated_chunk is None and result.last is False


def test_thought_frame_overrides_and_fresh_metadata():
    first = thought_frame("a", "Tool", "m", id="t1", parent_id="p", in_progress=False, error=True, input_text="in")
    second = thought_frame("a", "Tool", "m")
    third = thought_frame("a", "Tool", "m")

    assert (first.thought.id, first.thought.parent_id) == ("t1", "p")
    assert first.thought.in_progress is False and first.thought.error is True
    assert first.thought.input_text == "in"
    assert second.thought.id != third.thought.id
    assert second.thought.metadata is not third.thought.metadata


def test_thought_frame_metadata_passthrough():
    assert thought_frame("a", "Tool", "m", metadata={"k": 1}).thought.metadata == {"k": 1}


def test_answer_chunk_plain_and_separated():
    plain = answer_chunk("text", 1.5, separate=False)
    separated = answer_chunk("text", 1.5, separate=True)

    assert plain.generated_chunk == "text"
    assert separated.generated_chunk == "\n\ntext"
    assert plain.time_elapsed == 1.5 and plain.last is False and plain.generated is None
    assert answer_chunk("t", 0.0).generated_chunk == "t"


def test_final_frame():
    result = final_frame("done", 2.0)

    assert (result.generated, result.generated_chunk, result.last, result.time_elapsed) == ("done", "", True, 2.0)


def test_error_frame_text():
    result = error_frame(ValueError("boom"), 3.0)

    assert json.loads(result.model_dump_json())["generated"] == "Error: boom"
    assert result.generated_chunk == "" and result.last is True and result.time_elapsed == 3.0


def test_module_imports_no_a2a_or_langgraph():
    tree = ast.parse(Path(frames.__file__).read_text())
    modules = [
        n.module if isinstance(n, ast.ImportFrom) else a.name
        for n in ast.walk(tree)
        if isinstance(n, (ast.Import, ast.ImportFrom))
        for a in (n.names if isinstance(n, ast.Import) else [n])
    ]

    assert not [m for m in modules if m and ("a2a" in m or "langgraph" in m or "generator" in m)]
