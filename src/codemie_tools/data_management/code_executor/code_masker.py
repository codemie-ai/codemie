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
Mask string and comment content so policy regexes see code, not data (JOBS mode).

Leaf module: it imports nothing from ``security_policies``.

``mask_code`` takes canonical text (see ``security_violation.canonicalize``) and returns two
views of the same length: ``check_text`` (blanked characters become U+0001, ``\\n`` and a
backslash directly before ``\\n`` are kept so the text still parses) and ``regex_view`` (every
blanked character, including ``\\n``, becomes U+0001). The filler is U+0001, never a space: it is
neither ``\\s`` nor ``\\w``, and the upstream import regexes (``\\s*(from\\s+X...|import\\s+X...)``)
are quadratic on whitespace runs (1e4 spaces cost about 20 s over the default policy) but linear on
U+0001 (1e6 cost about 40 ms).

U+0001 cannot shrink a whitespace run that is real code: ``import      subprocess`` has to stay
matchable by ``import\\s+subprocess``. ``compact_whitespace`` therefore builds a separate, shorter
text for the regexes, one character per whitespace run, and maps match offsets back to the
canonical text.

Masking uses ``tokenize`` positions only, never AST offsets. Facts measured on CPython 3.12.10,
3.13.14 and 3.14.6 (identical):

* ``tokenize`` emits FSTRING_START, FSTRING_MIDDLE and FSTRING_END. For doubled braces
  (``{{``, ``}}``) FSTRING_MIDDLE.string is the UNESCAPED text and its end is start + len(string),
  so one source character per doubled brace lies in an uncovered gap between consecutive MIDDLE
  tokens (``f"a{{x}}b"`` gives MIDDLE ``'a{'`` (1,2)-(1,4), ``'x}'`` (1,5)-(1,7), ``'b'``
  (1,8)-(1,9); gaps at columns 4 and 7). MIDDLE strings and ends are therefore never used to
  rebuild source. Literal text is blanked from the end of the previous non-MIDDLE token up to the
  start of the next non-MIDDLE token (the ``{`` of a replacement field, a ``}``, or FSTRING_END),
  so the gaps are blanked too while ``{expr}`` tokens stay code.
* tokenize columns are CHARACTER offsets (not bytes), also for non-ASCII text, so (line, col)
  indexes the line table directly with no byte conversion.
* No TSTRING_* token types exist on 3.12-3.14 tokenize; any unknown string-like token type
  triggers the fail-closed fallback.

Fail-closed contract: masking is accepted only when both views have the canonical length,
``ast.parse(check_text)`` succeeds, and re-tokenizing ``check_text`` gives the same token types
and start positions as the original (FSTRING_MIDDLE tokens and end positions are not compared: the
doubled-brace MIDDLE split and end defect above). On any other outcome (tokenize raising, an
unknown token type, a STRING token with an f or t prefix, positions that disagree with the text)
``regex_view`` is the unmasked canonical text, ``masked`` is False, ``reason`` is set and a
WARNING logs the reason, never the code.
"""

from __future__ import annotations

import ast
import io
import logging
import re
import tokenize
from bisect import bisect_left
from dataclasses import dataclass

from codemie_tools.data_management.code_executor.security_violation import line_starts

logger = logging.getLogger(__name__)

MAX_VALIDATED_CODE_CHARS = 4 * 1024 * 1024

BLANK = "\x01"

_FSTRING_MIDDLE = "FSTRING_MIDDLE"
_KNOWN_STRING_TOKENS = {"STRING", "FSTRING_START", "FSTRING_MIDDLE", "FSTRING_END"}
_UNSUPPORTED_PREFIX_CHARS = {"f", "t"}
_TRIPLE_QUOTES = ('"""', "'''")
# Everything except a newline and a backslash that directly precedes a newline.
_BLANKABLE_KEEPING_STRUCTURE = re.compile(r"[^\n\\]|\\(?!\n)")
_WHITESPACE_RUN = re.compile(r"\s{2,}")

Span = tuple[int, int]
Position = tuple[int, int]


@dataclass(frozen=True)
class MaskedViews:
    """Two same-length views of the canonical code; unmasked canonical text on fallback."""

    check_text: str
    regex_view: str
    masked: bool
    reason: str | None


@dataclass(frozen=True)
class CompactView:
    """Text with every whitespace run cut to one character, and the map back to the source offsets."""

    text: str
    _anchors: tuple[int, ...]
    _removed: tuple[int, ...]

    def source_offset(self, offset: int) -> int:
        """Offset in the source text of a position in ``text``; a run's character maps to the run start."""
        runs_before = bisect_left(self._anchors, offset)
        return offset + (self._removed[runs_before - 1] if runs_before else 0)


def compact_whitespace(text: str) -> CompactView:
    """Cut each whitespace run to one character (``\\n`` if the run has one, else a space).

    Equivalent for the policy regexes, which only use ``\\s``, and linear on a long run where
    ``\\s*(from\\s+X...|import\\s+X...)`` is quadratic.
    """
    parts: list[str] = []
    anchors: list[int] = []
    removed: list[int] = []
    position = compact_length = total_removed = 0
    for run in _WHITESPACE_RUN.finditer(text):
        gap = text[position : run.start()]
        parts.append(gap)
        compact_length += len(gap)
        anchors.append(compact_length)
        parts.append("\n" if text.find("\n", run.start(), run.end()) >= 0 else " ")
        compact_length += 1
        total_removed += run.end() - run.start() - 1
        removed.append(total_removed)
        position = run.end()
    parts.append(text[position:])
    return CompactView(text="".join(parts), _anchors=tuple(anchors), _removed=tuple(removed))


class _MaskingDoubt(Exception):
    """Raised when masking cannot be trusted; the message is the loggable reason."""


def _offset(starts: list[int], position: Position) -> int:
    return starts[position[0] - 1] + position[1]


def _string_content_span(token: tokenize.TokenInfo, text: str, starts: list[int]) -> Span | None:
    string = token.string
    quote_at = min((i for i in (string.find('"'), string.find("'")) if i >= 0), default=-1)
    if quote_at < 0:
        raise _MaskingDoubt("STRING token without a quote")
    if _UNSUPPORTED_PREFIX_CHARS & set(string[:quote_at].lower()):
        raise _MaskingDoubt("STRING token with an f or t prefix")
    start = _offset(starts, token.start)
    end = _offset(starts, token.end)
    if text[start:end] != string:
        raise _MaskingDoubt("STRING token position disagrees with the text")
    quote_len = 3 if string[quote_at : quote_at + 3] in _TRIPLE_QUOTES and len(string) >= quote_at + 6 else 1
    content_start, content_end = start + quote_at + quote_len, end - quote_len
    if content_end < content_start:
        raise _MaskingDoubt("STRING token shorter than its quotes")
    return (content_start, content_end) if content_end > content_start else None


def _comment_span(token: tokenize.TokenInfo, text: str, starts: list[int]) -> Span | None:
    start = _offset(starts, token.start)
    end = _offset(starts, token.end)
    if text[start:end] != token.string:
        raise _MaskingDoubt("COMMENT token position disagrees with the text")
    return (start + 1, end) if end > start + 1 else None


def _scan(text: str, starts: list[int]) -> tuple[list[Span], list[tuple[int, Position]]]:
    """One tokenize pass: spans of content to blank and the (type, start) token signature."""
    spans: list[Span] = []
    signature: list[tuple[int, Position]] = []
    literal_from: Position | None = None
    in_literal = False
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        name = tokenize.tok_name.get(token.type)
        if name is None or ("STRING" in name and name not in _KNOWN_STRING_TOKENS):
            raise _MaskingDoubt(f"unsupported token type {name or token.type}")
        if name == _FSTRING_MIDDLE:
            in_literal = True
            continue
        if in_literal:
            if literal_from is None:
                raise _MaskingDoubt("f-string literal outside an f-string")
            begin, finish = _offset(starts, literal_from), _offset(starts, token.start)
            if finish > begin:
                spans.append((begin, finish))
            in_literal = False
        span = None
        if token.type == tokenize.STRING:
            span = _string_content_span(token, text, starts)
        elif token.type == tokenize.COMMENT:
            span = _comment_span(token, text, starts)
        if span:
            spans.append(span)
        signature.append((token.type, token.start))
        literal_from = token.end
    if in_literal:
        raise _MaskingDoubt("f-string literal without a closing token")
    return spans, signature


def _signature(text: str) -> list[tuple[int, Position]]:
    """(type, start) of every token except FSTRING_MIDDLE."""
    return [
        (token.type, token.start)
        for token in tokenize.generate_tokens(io.StringIO(text).readline)
        if tokenize.tok_name.get(token.type) != _FSTRING_MIDDLE
    ]


def _blank_spans(text: str, spans: list[Span], keep_structure: bool) -> str:
    """Replace each span with U+0001 in one linear pass.

    With ``keep_structure`` a ``\\n`` and a backslash directly before ``\\n`` survive, so a
    single-quoted string's line continuation still parses.
    """
    parts: list[str] = []
    position = 0
    for start, end in spans:
        parts.append(text[position:start])
        content = text[start:end]
        if keep_structure and "\n" in content:
            parts.append(_BLANKABLE_KEEPING_STRUCTURE.sub(BLANK, content))
        else:
            parts.append(BLANK * (end - start))
        position = end
    parts.append(text[position:])
    return "".join(parts)


def _build_views(canonical: str) -> MaskedViews:
    starts = line_starts(canonical)
    spans, signature = _scan(canonical, starts)
    check_text = _blank_spans(canonical, spans, keep_structure=True)
    regex_view = _blank_spans(canonical, spans, keep_structure=False)
    if len(check_text) != len(canonical) or len(regex_view) != len(canonical):
        raise _MaskingDoubt("masked view length differs from the canonical text")
    ast.parse(check_text)
    if _signature(check_text) != signature:
        raise _MaskingDoubt("masked text tokenizes differently from the original")
    return MaskedViews(check_text=check_text, regex_view=regex_view, masked=True, reason=None)


def mask_code(canonical: str) -> MaskedViews:
    """Mask string and comment content of canonical text, failing closed on any doubt."""
    try:
        return _build_views(canonical)
    except _MaskingDoubt as exc:
        reason = str(exc)
    except SyntaxError:
        reason = "code does not tokenize or parse (SyntaxError)"
    except Exception as exc:  # noqa: BLE001 - any masking failure must fall back, never raise
        reason = f"masking failed ({type(exc).__name__})"
    logger.warning(f"Code masking disabled, regexes run on unmasked code: {reason}")
    return MaskedViews(check_text=canonical, regex_view=canonical, masked=False, reason=reason)
