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

"""
Located security violation, canonical text and locator helpers for JOBS-mode validation.

Leaf module: it imports nothing from ``security_policies``. ``LocatedViolation`` subclasses
llm_sandbox's pydantic ``SecurityPattern`` (which accepts the extra fields), so it still
exposes ``.pattern``, ``.description`` and ``.severity``.

Positions are 1-based and refer to the canonical text: ``\\r\\n`` and lone ``\\r`` become
``\\n`` and the line table splits on ``\\n`` only (never ``str.splitlines``).
"""

from __future__ import annotations

import bisect
import re
import unicodedata
from collections.abc import Iterable

from llm_sandbox.security import SecurityPattern

MAX_FRAGMENT_CHARS = 80

_LINE_SEPARATORS = {"\u2028", "\u2029"}


class LocatedViolation(SecurityPattern):
    """A policy violation with the matched span and its position in the rendered code."""

    fragment: str = ""
    line: int = 0
    column: int = 0


def canonicalize(code: str) -> str:
    """Normalize ``\\r\\n`` and lone ``\\r`` to ``\\n`` (Python's own newline rule)."""
    return code.replace("\r\n", "\n").replace("\r", "\n")


def line_starts(text: str) -> list[int]:
    """Offsets at which each line begins; lines are split on ``\\n`` only."""
    starts = [0]
    starts.extend(match.end() for match in re.finditer("\n", text))
    return starts


def offset_to_line_col(starts: list[int], offset: int) -> tuple[int, int]:
    """Map a character offset to a 1-based (line, column) pair."""
    index = bisect.bisect_right(starts, offset) - 1
    return index + 1, offset - starts[index] + 1


def _escape_char(char: str) -> str:
    if unicodedata.category(char) == "Cc":
        return f"\\x{ord(char):02x}"
    if char in _LINE_SEPARATORS:
        return f"\\u{ord(char):04x}"
    return char


def clip_fragment(text: str) -> str:
    """Escape control characters and cap the result at ``MAX_FRAGMENT_CHARS`` characters."""
    out: list[str] = []
    length = 0
    for char in text:
        piece = _escape_char(char)
        if length + len(piece) > MAX_FRAGMENT_CHARS:
            break
        out.append(piece)
        length += len(piece)
    return "".join(out)


def format_violation(violation: SecurityPattern) -> str:
    """Message line for one violation, without bullet decoration.

    Duck-typed doubles that carry no location print the plain ``[SEVERITY] description``.
    """
    base = f"[{violation.severity.name}] {violation.description}"
    if isinstance(violation, LocatedViolation):
        return f"{base} at line {violation.line}, column {violation.column} (rendered code): {violation.fragment}"
    return base


def format_policy_denial(violations: Iterable[SecurityPattern]) -> str:
    """Full POLICY_DENIED error text: header, one bullet per violation, footer."""
    violations = list(violations)
    details = [f"  • {format_violation(v)}" for v in violations]
    return (
        f"Code failed security validation ({len(violations)} violation(s) detected):\n"
        + "\n".join(details)
        + "\n\nPlease review your code and remove any restricted operations."
    )
