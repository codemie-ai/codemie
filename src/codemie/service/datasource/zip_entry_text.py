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


"""Display escaping for names taken from uploaded ZIP archives."""

from __future__ import annotations

_BIDI_CONTROLS = frozenset({0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)})
_LINE_SEPARATORS = frozenset({0x2028, 0x2029})
_LAST_C0_CONTROL = 0x1F
_DEL = 0x7F
_LAST_C1_CONTROL = 0x9F
_LAST_LATIN1 = 0xFF


def _needs_escape(code: int) -> bool:
    return (
        code <= _LAST_C0_CONTROL
        or _DEL <= code <= _LAST_C1_CONTROL
        or code in _LINE_SEPARATORS
        or code in _BIDI_CONTROLS
    )


def escape_for_display(text: str) -> str:
    """Make an archive or entry name safe for a one-line message and log.

    Control, line-separator and bidi characters become ``\\xNN`` (up to U+00FF) or ``\\uNNNN``; a literal
    backslash becomes ``\\\\`` so the result decodes one way. Other characters stay, and nothing is truncated.
    """
    parts: list[str] = []
    for ch in text:
        code = ord(ch)
        if ch == "\\":
            parts.append("\\\\")
        elif not _needs_escape(code):
            parts.append(ch)
        elif code <= _LAST_LATIN1:
            parts.append(f"\\x{code:02x}")
        else:
            parts.append(f"\\u{code:04x}")
    return "".join(parts)
