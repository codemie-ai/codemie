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

"""Pure builders of the chat stream frames an external (non-LangGraph) agent emits.

No generator, A2A or LangGraph imports: each builder returns a `StreamedGenerationResult` the caller sends.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Literal

from codemie.core.tool_call_pending import ToolCallPendingEvent
from codemie.chains.base import StreamedGenerationResult, Thought, ThoughtAuthorType
from codemie.core import tool_step_states
from codemie.core.a2ui import adapter, catalog

ANSWER_EVENT = "answer"
ANSWERS_PATH = "/answers"


def thought_frame(  # noqa: PLR0913 - explicit collaborators and keyword options, no natural parameter object
    author_name: str,
    author_type: str,
    message: str,
    *,
    id: str | None = None,  # noqa: A002 - mirrors the Thought field name
    parent_id: str | None = None,
    in_progress: bool = True,
    error: bool = False,
    metadata: dict[str, Any] | None = None,
    input_text: str | None = None,
) -> StreamedGenerationResult:
    """A frame carrying one thought; `id` defaults to a fresh uuid4 and `metadata` to a fresh dict."""
    return StreamedGenerationResult(
        thought=Thought(
            id=id if id is not None else str(uuid.uuid4()),
            parent_id=parent_id,
            author_name=author_name,
            author_type=author_type,
            in_progress=in_progress,
            error=error,
            message=message,
            metadata={} if metadata is None else metadata,
            input_text=input_text,
        )
    )


def answer_chunk(text: str, time_elapsed: float, *, separate: bool = False) -> StreamedGenerationResult:
    """An incremental answer chunk; `separate` prefixes a blank line. `last` is sent once, by `final_frame`."""
    return StreamedGenerationResult(
        generated_chunk=f"\n\n{text}" if separate else text,
        time_elapsed=time_elapsed,
        last=False,
    )


def final_frame(generated: str, time_elapsed: float) -> StreamedGenerationResult:
    """The single closing frame: the full answer in `generated`, no chunk, `last=True`."""
    return StreamedGenerationResult(generated=generated, time_elapsed=time_elapsed, generated_chunk="", last=True)


def error_frame(error: Exception | str, time_elapsed: float) -> StreamedGenerationResult:
    """The closing frame for a failed run."""
    return final_frame(f"Error: {error}", time_elapsed)


def failed_frame(message: str, error_code: str, error_details: dict[str, Any]) -> StreamedGenerationResult:
    """The assistant's failed terminal chunk: the message as the chunk, no generated text, no thought."""
    return StreamedGenerationResult(
        generated_chunk=message,
        generated=None,
        last=True,
        success=False,
        execution_error=error_code,
        agent_error=None,
        error_details=error_details,
    )


def _required(mapping: Any, key: str, kind: type, where: str) -> Any:
    if not isinstance(mapping, dict) or not isinstance(mapping.get(key), kind):
        raise ValueError(f"{where} must carry '{key}' as {kind.__name__}")
    return mapping[key]


def _question_components(index: int, question: Any) -> list[dict[str, Any]]:
    where = f"questions[{index}]"
    text = _required(question, "question", str, where)
    header = question.get("header")
    if header is not None and not isinstance(header, str):
        raise ValueError(f"{where}.header must be a string")
    options = question.get("options")
    if options is None:
        options = []
    if not isinstance(options, list):
        raise ValueError(f"{where} must carry 'options' as list")
    heading = [{"id": f"q{index}-header", "component": "Text", "text": header}] if header else []
    if not options:
        # A free-text question (a form field with no choices): its answer is the typed string at /answers/<i>
        field = {
            "id": f"q{index}-text",
            "component": "TextField",
            "label": text,
            "variant": "shortText",
            "value": {"path": f"{ANSWERS_PATH}/{index}"},
        }
        return [*heading, field]
    choices = []
    for position, option in enumerate(options):
        label = _required(option, "label", str, f"{where}.options[{position}]")
        description = option.get("description") or ""
        if not isinstance(description, str):
            raise ValueError(f"{where}.options[{position}].description must be a string")
        if description.strip().casefold() == label.strip().casefold():
            description = ""
        choices.append({"label": f"{label} — {description}" if description else label, "value": label})
    return [
        *heading,
        {
            "id": f"q{index}-choice",
            "component": "ChoicePicker",
            "label": text,
            "variant": "multipleSelection" if question.get("multiSelect") is True else "mutuallyExclusive",
            "options": choices,
            "value": {"path": f"{ANSWERS_PATH}/{index}"},
        },
    ]


def question_card(ask: dict[str, Any]) -> list[dict[str, Any]]:
    """The A2UI surface for an external agent's "ask the user" question (Claude-Code AskUserQuestion shape).

    Input: ``{question_id, questions: [{question, header, options: [{label, description}], multiSelect}]}``;
    ``header``, ``description`` and ``multiSelect`` are optional. A question with no options (empty or absent) is a
    free-text ``TextField`` whose answer is the typed string at ``/answers/<i>``. Returns the wire envelopes of
    ``adapter.build_surface_envelopes`` with ``surfaceId == question_id`` and root ``"root"``; the caller streams
    each one as ``StreamedGenerationResult(a2ui=envelope)``, as the ``request_user_input`` tool does.

    Answer contract: the single submit Button sends ``action.event.name == "answer"``; question *i* binds its
    ChoicePicker ``value`` to the data-model path ``/answers/<i>`` (a list of the chosen option values, each the
    plain option label; the description is only folded into the displayed label). Turning a multiple-selection
    list into the string the external agent expects is S1-4's job.

    Raises ``ValueError`` on a bad input shape, no questions, or a surface that
    does not validate against the catalog.
    """
    question_id = _required(ask, "question_id", str, "question card")
    questions = _required(ask, "questions", list, "question card")
    if not question_id or not questions:
        raise ValueError("question card needs a question_id and at least one question")
    components: list[dict[str, Any]] = []
    for index, question in enumerate(questions):
        components += _question_components(index, question)
    components += [
        {"id": "submit", "component": "Button", "child": "submit-label", "action": {"event": {"name": ANSWER_EVENT}}},
        {"id": "submit-label", "component": "Text", "text": "Submit"},
    ]
    root = {"id": "root", "component": "Column", "children": [c["id"] for c in components if c["id"] != "submit-label"]}
    components, _ = catalog.prune_to_catalog([root, *components])
    envelopes = adapter.build_surface_envelopes(question_id, components)
    errors = catalog.validate_envelopes(envelopes, root_id="root")
    if errors:
        raise ValueError(f"Invalid question card: {'; '.join(errors)}")
    return envelopes


def approval_thought(
    event: ToolCallPendingEvent,
    *,
    author_name: str | None = None,
    author_type: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> StreamedGenerationResult:
    """The waiting step of a tool-approval pause, as the LangGraph confirmation path streams it (`last=True`).

    The step id is `event.pending_tool_call_id`, so a decided frame replaces it by id.
    """
    step = tool_step_states.waiting(
        {
            "id": event.pending_tool_call_id,
            "author_name": author_name or event.tool_name,
            "author_type": author_type or ThoughtAuthorType.Tool,
            "input_text": json.dumps(event.tool_args),
            "metadata": {} if metadata is None else metadata,
        }
    )
    return StreamedGenerationResult(thought=Thought(**step), last=True)


_DECISIONS = {
    "allow": tool_step_states.allowed,
    "deny": tool_step_states.denied,
    "expired": tool_step_states.cancelled,
}


def approval_decided(step: dict[str, Any], outcome: Literal["allow", "deny", "expired"]) -> StreamedGenerationResult:
    """The frame that settles a waiting step (same id) as allowed, denied or cancelled."""
    transform = _DECISIONS.get(outcome)
    if transform is None:
        raise ValueError(f"Unknown approval outcome: {outcome!r}")
    return StreamedGenerationResult(thought=Thought(**transform(step)))
