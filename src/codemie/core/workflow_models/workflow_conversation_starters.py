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

"""Conversation starter rules shared by the workflow API models and the YAML/template loaders."""

from __future__ import annotations

from typing import Annotated

from pydantic import BeforeValidator, Field, TypeAdapter


def normalize_conversation_starters(starters: list[object] | None) -> list[object] | None:
    """Trim starters and drop blank/non-string entries; None stays None, anything else is passed through."""
    if not isinstance(starters, list):
        return starters
    return [s.strip() for s in starters if isinstance(s, str) and s.strip()]


MAX_CONVERSATION_STARTERS = 4
MAX_CONVERSATION_STARTER_LENGTH = 200

# The Field limits put the rules in the OpenAPI schema; validate_conversation_starters enforces them
# first, with messages that name the rule.
ConversationStarters = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=MAX_CONVERSATION_STARTER_LENGTH)]],
    Field(max_length=MAX_CONVERSATION_STARTERS),
]


def validate_conversation_starters(starters: object) -> object:
    """Trim request starters and reject invalid ones instead of dropping them, so a bad save changes nothing.

    Rejects more than MAX_CONVERSATION_STARTERS entries, blank entries and entries longer than
    MAX_CONVERSATION_STARTER_LENGTH characters after trimming. Non-list values and non-string
    entries are passed through for Pydantic's own type errors.
    """
    if not isinstance(starters, list):
        return starters
    if len(starters) > MAX_CONVERSATION_STARTERS:
        raise ValueError(f"At most {MAX_CONVERSATION_STARTERS} conversation starters are allowed, got {len(starters)}")
    cleaned: list[object] = []
    for position, starter in enumerate(starters, start=1):
        if not isinstance(starter, str):
            cleaned.append(starter)
            continue
        trimmed = starter.strip()
        if not trimmed:
            raise ValueError(f"Conversation starter {position} is empty: enter text or remove it")
        if len(trimmed) > MAX_CONVERSATION_STARTER_LENGTH:
            raise ValueError(
                f"Conversation starter {position} is {len(trimmed)} characters long, "
                f"the limit is {MAX_CONVERSATION_STARTER_LENGTH}"
            )
        cleaned.append(trimmed)
    return cleaned


_YAML_STARTERS_ADAPTER: TypeAdapter[list[str]] = TypeAdapter(
    Annotated[ConversationStarters, BeforeValidator(validate_conversation_starters)]
)


def parse_yaml_conversation_starters(starters: object) -> list[str]:
    """Apply the REST starter rules to starters read from YAML or a template.

    Missing or empty values give []. Anything else must be a list of at most MAX_CONVERSATION_STARTERS
    non-blank strings of at most MAX_CONVERSATION_STARTER_LENGTH characters; otherwise a ValidationError is
    raised, which the YAML loaders already treat as an invalid config. Unlike normalize_conversation_starters,
    nothing is dropped silently, so an import cannot store what the API would reject.
    """
    if starters is None or starters == []:
        return []
    return _YAML_STARTERS_ADAPTER.validate_python(starters)
