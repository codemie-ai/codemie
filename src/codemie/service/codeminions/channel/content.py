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

"""The content of a user message, from the CodeMinion turn sender down to the runtime payload (contract 257a937).

One ``MessageContent`` travels the whole path: typed parts and options, so a new part type or an option (a model) is
added here and in the sender's ``refuse_unsupported`` set, not in every signature on the way. The part types are text
and the sandbox file part (AC18). ``payload`` is the ``session.agent``/``session.message`` payload,
``{content: [{type, text} | {type, path, name}], options: {}}``; ``stored`` is the ``user.message`` event payload:
``text`` (what every reader of the event takes) plus the same ``content`` parts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from codemie.service.codeminions.channel.files_contract import FILE_PART, file_part

PART_TYPE_TEXT = "text"


@dataclass(frozen=True)
class TextPart:
    text: str
    type: Literal["text"] = PART_TYPE_TEXT

    def wire(self) -> dict[str, Any]:
        return {"type": self.type, "text": self.text}


@dataclass(frozen=True)
class FilePart:
    """A file in the sandbox workspace: ``path`` is the final absolute sandbox path, ``name`` the display name."""

    path: str | None = None
    name: str | None = None
    type: Literal["file"] = FILE_PART

    def wire(self) -> dict[str, Any]:
        return file_part(path=self.path, name=self.name)


@dataclass(frozen=True)
class MessageContent:
    """A user message's typed parts and options."""

    parts: tuple[TextPart | FilePart, ...]
    options: dict[str, Any] = field(default_factory=dict)
    # What the journal and the chat keep when it differs from what the agent is told (the answer of a question form:
    # the agent gets the structured text, the user's history shows the chosen options), and the form's own fields.
    display: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def of_text(cls, text: str) -> MessageContent:
        """``text`` as the one text part, with no option."""
        return cls(parts=(TextPart(text),))

    @property
    def text(self) -> str:
        """The text parts joined by a blank line (the one part's text today)."""
        return "\n\n".join(part.text for part in self.parts if part.type == PART_TYPE_TEXT)

    def payload(self) -> dict[str, Any]:
        """The runtime payload of ``session.agent`` and ``session.message``."""
        return {"content": [part.wire() for part in self.parts], "options": dict(self.options)}

    def with_options(self, options: dict[str, Any]) -> MessageContent:
        """The same message with ``options`` added to its payload (a model)."""
        return MessageContent(
            parts=self.parts,
            options={**self.options, **options},
            display=self.display,
            extra=dict(self.extra),
        )

    def shown_as(self, display: str, extra: dict[str, Any] | None = None) -> MessageContent:
        """The same message, stored as ``display`` (plus the ``extra`` fields) while the agent still gets the text."""
        return MessageContent(parts=self.parts, options=self.options, display=display, extra=dict(extra or {}))

    def stored(self) -> dict[str, Any]:
        """The ``user.message`` event payload: ``text`` and the same ``content`` parts; the displayed text and the
        extra fields when the message has them (never the text only the agent is told); ``options.model`` when the
        message carried a model (``session_model`` reads it back)."""
        model = self.options.get("model")
        carried = {"options": {"model": model}} if isinstance(model, str) and model else {}
        if self.display is None:
            return {
                "text": self.text,
                "content": [part.wire() for part in self.parts],
                **carried,
                **self._stored_extra(),
            }
        return {"text": self.display, "content": [TextPart(self.display).wire()], **carried, **self._stored_extra()}

    def _stored_extra(self) -> dict[str, Any]:
        return {
            key: value
            for key, value in self.extra.items()
            if value is not None and key not in ("text", "content", "options")
        }

    def with_extra(self, extra: dict[str, Any]) -> MessageContent:
        """The same message with more fields kept in its stored event (never sent to the agent)."""
        return MessageContent(
            parts=self.parts, options=self.options, display=self.display, extra={**self.extra, **extra}
        )
