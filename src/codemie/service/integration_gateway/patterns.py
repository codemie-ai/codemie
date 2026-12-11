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

"""Anchored path globs over a normalized remainder (the path after the route prefix, no leading "/").

`*` matches within one segment (never "/"), `**` matches across segments (any characters, "/" included), every other
character is a literal. `%2F` stays a literal three-character text, so it is never a separator.

`may_overlap` and `can_match_final` decide intersection exactly by walking the product of the two globs' automata;
`contains` decides inclusion exactly by running a subset construction of one glob against the other's automaton.
"""

from __future__ import annotations

import re
from functools import lru_cache

_STAR = "*"
_DSTAR = "**"


@lru_cache(maxsize=1024)
def _tokens(pattern: str) -> tuple[str, ...]:
    """The glob as tokens: "**", "*" or one literal character each."""
    tokens: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith(_DSTAR, i):
            tokens.append(_DSTAR)
            i += 2
        else:
            tokens.append(pattern[i])
            i += 1
    return tuple(tokens)


@lru_cache(maxsize=1024)
def _regex(pattern: str) -> re.Pattern[str]:
    parts = {_DSTAR: ".*", _STAR: "[^/]*"}
    return re.compile("".join(parts.get(t) or re.escape(t) for t in _tokens(pattern)), re.DOTALL)


def match(pattern: str, remainder: str) -> bool:
    """True when the whole remainder matches the glob."""
    return _regex(pattern).fullmatch(remainder) is not None


def _wild(token: str) -> bool:
    return token in (_STAR, _DSTAR)


def _compatible(a: str, b: str) -> bool:
    """Whether some single character is accepted by both tokens."""
    if _wild(a) and _wild(b):
        return True
    if _wild(a) or _wild(b):
        literal, wild = (b, a) if _wild(a) else (a, b)
        return wild == _DSTAR or literal != "/"
    return a == b


def _moves(tokens: tuple[str, ...], i: int) -> list[tuple[str, int]]:
    """Character-consuming moves from position i: (token, next position). Wildcards loop on themselves."""
    if i >= len(tokens):
        return []
    token = tokens[i]
    return [(token, i if _wild(token) else i + 1)]


def _closure(tokens: tuple[str, ...], i: int) -> list[int]:
    """Positions reachable from i by letting wildcards match nothing."""
    positions = [i]
    while i < len(tokens) and _wild(tokens[i]):
        i += 1
        positions.append(i)
    return positions


def _intersects(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    seen: set[tuple[int, int]] = set()
    stack = [(i, j) for i in _closure(a, 0) for j in _closure(b, 0)]
    while stack:
        state = stack.pop()
        if state in seen:
            continue
        seen.add(state)
        i, j = state
        if i == len(a) and j == len(b):
            return True
        for ta, ni in _moves(a, i):
            for tb, nj in _moves(b, j):
                if _compatible(ta, tb):
                    stack.extend((ci, cj) for ci in _closure(a, ni) for cj in _closure(b, nj))
    return False


def may_overlap(a: str, b: str) -> bool:
    """True when some remainder matches both globs."""
    return _intersects(_tokens(a), _tokens(b))


def can_match_final(pattern: str, segment: str) -> bool:
    """True when the glob matches some remainder whose final segment is exactly `segment`."""
    literal = tuple(segment)
    tokens = _tokens(pattern)
    return _intersects(tokens, literal) or _intersects(tokens, (_DSTAR, "/", *literal))


_OTHER = None
"""Every character that is neither "/" nor a literal of the containing glob: they all behave alike there."""


def _accepts(token: str, char: str | None) -> bool:
    if token == _DSTAR:
        return True
    if token == _STAR:
        return char != "/"
    return token == char


def _step(tokens: tuple[str, ...], positions: frozenset[int], char: str | None) -> frozenset[int]:
    """The closed set of positions after consuming one character from every position in `positions`."""
    return frozenset(
        c for i in positions for token, ni in _moves(tokens, i) if _accepts(token, char) for c in _closure(tokens, ni)
    )


def _consumed(classes: tuple[str | None, ...], token: str) -> list[str | None]:
    """The character classes the token of `b` can consume: every accepted class for a wildcard, else its own class."""
    if _wild(token):
        return [char for char in classes if _accepts(token, char)]
    return [token if token in classes else _OTHER]


def contains(a: str, b: str) -> bool:
    """True when every remainder matching glob `b` also matches glob `a` (L(b) is a subset of L(a)).

    Exact: the characters split into finitely many classes that `a` cannot tell apart - each literal of `a`, "/", and
    one representative for all other characters. The search walks pairs (position in `b`, set of positions of `a`),
    i.e. `b`'s automaton in product with the subset construction of `a`'s, feeding every class `b` can consume. `b`
    is not contained exactly when some reachable pair has `b` accepting while the set of `a` holds no accepting
    position.
    """
    ta, tb = _tokens(a), _tokens(b)
    classes: tuple[str | None, ...] = (*sorted({t for t in ta if not _wild(t)} | {"/"}), _OTHER)
    start = frozenset(_closure(ta, 0))
    seen: set[tuple[int, frozenset[int]]] = set()
    stack = [(j, start) for j in _closure(tb, 0)]
    while stack:
        state = stack.pop()
        if state in seen:
            continue
        seen.add(state)
        j, positions = state
        if j == len(tb) and len(ta) not in positions:
            return False
        for token, nj in _moves(tb, j):
            for char in _consumed(classes, token):
                after = _step(ta, positions, char)
                stack.extend((cj, after) for cj in _closure(tb, nj))
    return True
