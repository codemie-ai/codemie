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

"""The budget text rule shared by the assistant and the CodeMinion projection.

The assistant shows a budget refusal as two lines: its friendly first line, then LiteLLM's budget context line.
The CodeMinion gateway stores that context line on the refusal only when it is exactly one of LiteLLM's budget
messages within ``BUDGET_LINE_MAX_CHARS``, so both surfaces render the same text.
"""

import re
from collections.abc import Mapping
from typing import Any

from codemie.core.error_constants import BUDGET_MESSAGE_KEY, CURRENT_COST_KEY, MAX_BUDGET_KEY

BUDGET_LINE_MAX_CHARS = 300
# Anchored on LiteLLM's recorded End User sample; the project and key shapes are ASSUMED (see the tests).
_BUDGET_LINE_SHAPES = (
    re.compile(r"ExceededBudget: End User=\S+ over budget\. Spend=[0-9.]+, Budget=[0-9.]+"),
    re.compile(r"Budget has been exceeded! (?:Project=\S+ )?Current cost: [0-9.]+, Max budget: [0-9.]+"),
)


def budget_context_line(details: Mapping[str, Any]) -> str | None:
    """The budget context line the assistant shows under the first line, or None when details carry none."""
    if CURRENT_COST_KEY in details and MAX_BUDGET_KEY in details:
        return (
            f"Budget has been exceeded: Your current spending: {details[CURRENT_COST_KEY]}, "
            f"available budget: {details[MAX_BUDGET_KEY]}"
        )
    return details.get(BUDGET_MESSAGE_KEY) or None


def budget_error_text(message: str, details: Mapping[str, Any]) -> str | None:
    """The assistant's two-line budget text: *message*, then the context line; None without a context line."""
    line = budget_context_line(details)
    return None if line is None else f"{message}\n{line}"


def is_budget_line(value: object) -> bool:
    """True for a string of at most BUDGET_LINE_MAX_CHARS that is exactly one of LiteLLM's budget messages."""
    return (
        isinstance(value, str)
        and len(value) <= BUDGET_LINE_MAX_CHARS
        and any(shape.fullmatch(value) for shape in _BUDGET_LINE_SHAPES)
    )
