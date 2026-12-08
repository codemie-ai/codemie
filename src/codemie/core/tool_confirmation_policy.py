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

"""The tool-call confirmation policy, shared by every layer that decides whether a call needs the user.

A leaf module: it imports the standard library and the pure ``codemie_integrations`` core only, so
``codemie.core.models``, ``codemie_tools`` and the agent confirmation gate can all depend on it without a cycle.
"""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum
from typing import Any

from codemie_integrations.rules.http_methods import SAFE_HTTP_METHODS, http_method_is_safe

__all__ = [
    "SAFE_HTTP_METHODS",
    "ToolCallPolicy",
    "call_is_safe",
    "http_method_is_safe",
    "needs_confirmation",
]


class ToolCallPolicy(str, Enum):
    """How tool calls are confirmed during an assistant conversation."""

    ASK_FOR_APPROVAL = "ask_for_approval"
    AUTO_APPROVE = "auto_approve"
    APPROVE_FOR_ME = "approve_for_me"

    @property
    def strictness(self) -> int:
        """Relative confirmation strictness; higher requires more user approval."""
        match self:
            case ToolCallPolicy.ASK_FOR_APPROVAL:
                return 2
            case ToolCallPolicy.APPROVE_FOR_ME:
                return 1
            case _:
                return 0

    @staticmethod
    def stricter(a: ToolCallPolicy, b: ToolCallPolicy) -> ToolCallPolicy:
        """Return whichever policy requires more confirmation."""
        return a if a.strictness >= b.strictness else b


def call_is_safe(predicate: Any, *args: Any) -> bool:
    """A call is safe only when ``predicate`` is callable and says so; anything else is treated as mutating."""
    return bool(predicate(*args)) if callable(predicate) else False


def needs_confirmation(policy: ToolCallPolicy, is_safe: Callable[[], bool]) -> bool:
    """Whether a call needs the user's confirmation; ``is_safe`` is only called under ``APPROVE_FOR_ME``."""
    if policy == ToolCallPolicy.ASK_FOR_APPROVAL:
        return True
    if policy == ToolCallPolicy.APPROVE_FOR_ME:
        return not is_safe()
    return False
