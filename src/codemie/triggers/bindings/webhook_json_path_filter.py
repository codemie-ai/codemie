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

"""Provider-agnostic JSON-path filter evaluation for webhook payloads.

Wraps ``jsonpath-ng.ext`` with existence-match semantics (`$.draft` matches
`false`), a root-filter-wrap fix for a root-anchored predicate like
`$[?(@.action=='opened')]` (which jsonpath-ng.ext cannot evaluate directly
against a dict root), and an unconditional deep-copy guard against a
confirmed jsonpath-ng 1.8.0 in-place-mutation bug (an array-filter predicate
applied to an object-valued field, e.g. `$.pull_request[?(@.draft==false)]`,
mutates that field from a dict into a list as a side effect of evaluation).
Every expression is evaluated against a copy, not just the ones known to hit
this specific bug, so any other not-yet-found jsonpath-ng mutation quirk is
covered too; `MAX_FILTER_PAYLOAD_BYTES` already bounds the cost this would
otherwise add.

An oversized payload fails *closed*: it is treated as a no-match and not
dispatched (see `evaluate_filter_with_cause`), per the project's fail-closed
default for untrusted input (`security-patterns.md`). The size guard bounds
compile/copy/evaluate cost, and a delivery the filter never got to look at
must not bypass it.

`MAX_FILTER_PAYLOAD_BYTES` is sized at roughly 3x GitHub's own 25,000,000-byte
(decimal MB, not MiB) delivery ceiling, not merely "above" it: a raw JSON body
at that ceiling can grow up to ~3x when GitHub delivers it as
`application/x-www-form-urlencoded` (every reserved JSON character —
`"`, `{`, `}`, `:`, etc. — becomes a 3-character `%XX` escape; see
`_parse_body`). A single-multiplier margin would let a legitimate,
under-the-ceiling delivery trip this guard just because of how GitHub chose
to encode it.

A root-anchored filter predicate combined with a trailing filter, with a
direct index/slice access (e.g. `$[?(@.a)][0]`, `$[?(@.a)][0:1]`), with
another root-anchored filter via a set combinator (union `|`, intersect `&`,
`where`, `wherenot`; e.g. `$[?(@.a)][?(@.b)]` or `$[?(@.a)] & $[?(@.b)]`), or
with a descendants operator (`..`; e.g. `$[?(@.a)]..b`) is rejected at
compile time: wrapping the body cannot make jsonpath_ng.ext evaluate that
shape correctly (confirmed against jsonpath-ng 1.8.0 — the second filter
still yields no matches even wrapped, an index/slice directly after a
root-exposed filter raises instead of indexing the match set, and a
descendants search starting from an unresolved root filter has the same
problem), so — left unrejected — it would compile successfully at
settings-save time and then silently never fire (or raise on every delivery)
at evaluation time. A root-anchored filter that a later field access has
already resolved to real nested data (e.g. `$[?(@.a)].commits[?(@.id==1)]`)
is not affected by this restriction. See `_root_filter_chain_shape`.

More than `MAX_DESCENDANTS_NODES` descendants (`..`) operators in a single
expression is rejected at compile time regardless of where they appear:
jsonpath-ng evaluates each `..` by walking the full subtree of every match
of the previous step, so k chained `..` cost roughly depth^k to evaluate —
confirmed on jsonpath-ng 1.8.0, a second chained `..` already takes multiple
seconds and hundreds of MB on a payload nested a few dozen levels deep. A
single `..` (e.g. `$..draft`, the shape docs/webhook-configuration.md
documents) stays cheap at any realistic depth. See `_count_descendants`.
"""

from __future__ import annotations

import copy
import json
import urllib.parse
from collections.abc import Iterator

from jsonpath_ng import Child, Descendants, Fields, Index, Intersect, Root, Slice, This, Union, Where, WhereNot
from jsonpath_ng.ext import parse as ext_parse
from jsonpath_ng.ext.filter import Expression, Filter
from jsonpath_ng.jsonpath import JSONPath

from codemie.configs import logger

# Bounds the cost of (re)compiling and evaluating a persisted filter expression
# on every webhook delivery. Documented filter examples (docs/webhook-configuration.md)
# are well under 100 characters; this leaves generous headroom for legitimate use.
MAX_FILTER_EXPRESSION_LENGTH = 500

# The only jsonpath_ng(.ext) node types a filter expression may use: plain path
# navigation (Root, This, Fields, Index, Slice, Child, Descendants) and a single
# comparison predicate (Filter, Expression). Everything else jsonpath-ng.ext adds
# — sub()/split()/str() (string.py), len()/keys()/path()/sorted() (iterable.py),
# arithmetic operators (arithmetic.py), and the union/intersect/where/wherenot/
# parent combinators — runs admin-supplied logic against attacker-influenced
# webhook payload data on every delivery and is rejected; see `_find_disallowed_node`.
_ALLOWED_FILTER_NODE_TYPES = frozenset({Root, This, Fields, Index, Slice, Child, Descendants, Filter, Expression})

# Bounds the cost of evaluating a `Descendants` ('..') search. jsonpath-ng
# evaluates each '..' by walking the full subtree of every match of the
# previous step, so k chained '..' cost roughly depth^k; a second chained
# '..' already reaches multi-second/hundreds-of-MB evaluations on a payload
# nested a few dozen levels deep. One '..' (e.g. `$..draft`, the shape
# docs/webhook-configuration.md documents) stays cheap at any realistic depth.
MAX_DESCENDANTS_NODES = 1

# Bounds the cost of evaluating a single delivery. Set to ~3x GitHub's own
# 25,000,000-byte webhook delivery ceiling (docs.github.com/webhooks) so a real
# GitHub payload never trips it even after the up-to-3x growth from
# percent-encoding on an `application/x-www-form-urlencoded` delivery (see the
# module docstring); it exists as a backstop against a misbehaving non-GitHub
# sender. A payload larger than this fails *closed* (not dispatched) — see
# `evaluate_filter_with_cause`.
MAX_FILTER_PAYLOAD_BYTES = 75_000_000


def compile_filter(expression: str) -> JSONPath:
    """Parse `expression` via jsonpath_ng.ext.parse().

    Raises ValueError on bad syntax, on an expression longer than
    `MAX_FILTER_EXPRESSION_LENGTH`, on a structurally unsupported
    root-filter shape (see module docstring), or on use of the `=~`
    regex-match operator.
    """
    if not isinstance(expression, str):
        raise ValueError(f"JSON path filter expression must be a string, got {type(expression).__name__}.")
    if len(expression) > MAX_FILTER_EXPRESSION_LENGTH:
        raise ValueError(
            f"JSON path filter expression exceeds the {MAX_FILTER_EXPRESSION_LENGTH}-character "
            f"limit ({len(expression)} characters)."
        )
    try:
        parsed = ext_parse(expression)
    except Exception as e:
        raise ValueError(f"Invalid JSON path filter expression {expression!r}: {e}") from e

    if _uses_regex_operator(parsed):
        # jsonpath-ng.ext's regex-match operator runs an admin-supplied pattern
        # against attacker-influenced webhook payload data on every delivery; a
        # short, catastrophically-backtracking pattern is a repeatable
        # CPU-exhaustion vector. Rejected outright rather than time-boxed: a
        # per-call timeout can't actually stop a runaway match in Python
        # (threads can't be killed, so the CPU burn continues after the
        # caller stops waiting on it). Detected from the parsed AST, not a
        # raw substring scan, so a literal comparison value containing the
        # text "=~" (e.g. $[?(@.branch=='feature/a=~b')]) is not misflagged.
        raise ValueError(
            "JSON path filter expressions may not use the '=~' regex-match operator "
            "(disallowed to prevent regex-based CPU exhaustion)."
        )

    disallowed = _find_disallowed_node(parsed)
    if disallowed is not None:
        raise ValueError(
            f"JSON path filter expressions may not use the jsonpath-ng.ext "
            f"'{disallowed.__name__}' construct (only path navigation and a single "
            "comparison predicate are allowed, to prevent regex- and arithmetic-based "
            "resource exhaustion from extensions such as sub(), split(), str(), len(), "
            "keys(), path(), sorted(), arithmetic operators, and the union/intersect/"
            "where/wherenot combinators)."
        )

    if _count_descendants(parsed) > MAX_DESCENDANTS_NODES:
        raise ValueError(
            f"JSON path filter expressions may not chain more than {MAX_DESCENDANTS_NODES} "
            "descendants ('..') operator (jsonpath-ng walks the full subtree of every match "
            "of the previous step for each '..', so k chained '..' cost roughly depth^k to "
            "evaluate on every delivery)."
        )

    if _root_filter_chain_shape(parsed) == "unsupported":
        raise ValueError(
            f"Unsupported JSON path filter expression {expression!r}: a root-anchored filter "
            "predicate (e.g. $[?(@.x=='y')]) cannot be combined with a trailing filter, a direct "
            "index/slice access, a set combinator (union, intersect, where, wherenot), or a "
            "descendants operator (..) unless a field access already resolves it to real nested "
            "data first."
        )
    return parsed


def _root_filter_chain_shape(parsed_expr: JSONPath) -> str:
    """Classify how (if at all) a root-anchored filter predicate appears in `parsed_expr`.

    Returns:
        "none"         - no root-anchored filter predicate anywhere; evaluate as-is,
                          no wrap needed (e.g. `$.a.b`, `$.a[?(@.x=='y')]`).
        "root-exposed" - `$[?(...)]` is the directly-exposed last operation (nothing
                          has resolved it to real nested data yet); wrapping the body
                          in a single-element list fixes evaluation, but a *further*
                          trailing filter is still unsupported (see below).
        "resolved"     - a root-anchored filter that a later *field* access has
                          already resolved to real nested data (e.g. `$[?(...)].number`,
                          `$[?(...)].commits[?(@.id==1)]`); wrapping the body still
                          fixes the original root filter, and any filter after the
                          resolving access operates on that real data, so it is
                          supported too.
        "unsupported"  - a root-anchored filter that is still directly exposed,
                          combined with a trailing filter, a direct index/slice access
                          (e.g. `$[?(@.a)][0]`, `$[?(@.a)][0:1]` — jsonpath_ng.ext raises
                          on these instead of indexing the match set, even wrapped), or a
                          set combinator (union, intersect, where, wherenot, descendants).
    """
    if isinstance(parsed_expr, Union | Intersect | Where | WhereNot | Descendants):
        return _combinator_chain_shape(parsed_expr)

    if isinstance(parsed_expr, Child):
        return _child_chain_shape(parsed_expr)

    return "none"


def _combinator_chain_shape(parsed_expr: Union | Intersect | Where | WhereNot | Descendants) -> str:
    """`_root_filter_chain_shape` for a set-combinator or descendants node: "none"
    only if both operands are "none", otherwise "unsupported" (see that function)."""
    left = _root_filter_chain_shape(parsed_expr.left)
    right = _root_filter_chain_shape(parsed_expr.right)
    return "none" if left == "none" and right == "none" else "unsupported"


def _child_chain_shape(parsed_expr: Child) -> str:
    """`_root_filter_chain_shape` for a `Child` node (see that function).

    A direct `Index`/`Slice` right after a root-exposed filter is treated the
    same as a trailing `Filter`: jsonpath_ng.ext raises when asked to index
    into a filter's match set rather than resolving it to real nested data,
    so only a `Fields` access (a genuine field lookup) counts as "resolved".
    """
    left, right = parsed_expr.left, parsed_expr.right
    if isinstance(left, Root) and isinstance(right, Filter):
        return "root-exposed"
    left_shape = _root_filter_chain_shape(left)
    if left_shape == "none":
        return "none"
    if isinstance(right, Filter | Index | Slice):
        return "unsupported" if left_shape == "root-exposed" else left_shape
    return "resolved" if left_shape == "root-exposed" else left_shape


def needs_root_wrap(parsed_expr: JSONPath) -> bool:
    """True when wrapping the body in a single-element list is required (and
    sufficient) for `parsed_expr` to evaluate correctly.

    `compile_filter` has already rejected any shape that would need a wrap it
    cannot provide, so every expression reaching here is "none", "root-exposed",
    or "resolved".
    """
    return _root_filter_chain_shape(parsed_expr) in ("root-exposed", "resolved")


def _iter_nodes(node: JSONPath) -> Iterator[JSONPath]:
    """Yield `node` and every `JSONPath` node in its subtree, depth-first.

    The single recursive walk over `vars(node).values()` that both
    `_uses_regex_operator` and `_find_disallowed_node` need.
    """
    yield node
    for value in vars(node).values():
        for item in value if isinstance(value, list | tuple) else (value,):
            if isinstance(item, JSONPath):
                yield from _iter_nodes(item)


def _uses_regex_operator(node: JSONPath) -> bool:
    """True if `node` or any of its descendants is an `Expression` node using
    the `=~` regex-match operator.

    Walks the parsed AST rather than scanning the expression text, so a
    literal comparison value that happens to contain the substring "=~"
    (e.g. `$[?(@.branch=='feature/a=~b')]`) is not misflagged.
    """
    return any(isinstance(n, Expression) and n.op == "=~" for n in _iter_nodes(node))


def _count_descendants(node: JSONPath) -> int:
    """Count `Descendants` ('..') nodes in `node`'s subtree, including itself."""
    return sum(1 for n in _iter_nodes(node) if isinstance(n, Descendants))


def _find_disallowed_node(node: JSONPath) -> type | None:
    """Walk the parsed AST; return the first node type outside
    `_ALLOWED_FILTER_NODE_TYPES`, or None if every node in the tree is allowed.

    Checked by *exact* type (`type(node) not in ...`), not `isinstance`:
    jsonpath-ng.ext's `Sub`, `Split`, and `Str` (string.py) all subclass the
    allowed `This`, and `SortedThis` (iterable.py) also subclasses `This` — an
    isinstance-based allowlist would wave every one of them straight through
    as a plain `This`.
    """
    for n in _iter_nodes(node):
        if type(n) not in _ALLOWED_FILTER_NODE_TYPES:
            return type(n)
    return None


def _parse_body(raw_payload: bytes | dict) -> dict:
    """Best-effort parse into a dict; never raises. Returns {} on any failure.

    Tries raw JSON first (mirrors GitLabWebhookSecurity._parse_body's contract: a
    decode/parse failure, or a syntactically valid result that isn't a dict, both
    resolve to {} — unless the form-urlencoded fallback below finds a match).

    GitHub's *default* webhook content type is `application/x-www-form-urlencoded`,
    with the event JSON urlencoded under a top-level `payload` field, not sent as
    the raw JSON body (docs.github.com/webhooks: "Content type"). Without this
    fallback, a form-encoded delivery parses to {}, every filter expression then
    reports a clean no-match, and a webhook that dispatches fine with no filter
    configured silently stops triggering anything the moment a filter is added —
    with GitHub seeing a 200 throughout, so nothing looks broken from outside.
    Raw JSON is tried first, so a legitimate JSON body that happens to have a
    top-level "payload" key is never misread as form-encoded.
    """
    if isinstance(raw_payload, dict):
        return raw_payload
    try:
        decoded = raw_payload.decode("utf-8")
    except Exception:
        logger.warning("Webhook JSON path filter could not parse the request body as JSON.")
        return {}

    try:
        parsed = json.loads(decoded)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        logger.debug("Webhook body is not plain JSON; trying form-encoded payload.")

    try:
        # errors="strict" (not the default "replace"): a lossy repair of
        # malformed percent-encoding before the filter decision would make
        # that decision on data that was never actually sent
        # (security-patterns.md "Untrusted Input Handling"). The resulting
        # UnicodeDecodeError is caught below and falls through to the
        # "could not parse" path.
        form_payload = urllib.parse.parse_qs(decoded, errors="strict").get("payload", [None])[0]
        if form_payload:
            parsed = json.loads(form_payload)
            return parsed if isinstance(parsed, dict) else {}
    except Exception:
        logger.debug("Webhook form-encoded payload could not be decoded.")

    logger.warning("Webhook JSON path filter could not parse the request body as JSON.")
    return {}


def evaluate_filter_with_cause(raw_payload: bytes | dict, expression: str) -> tuple[bool, str | None]:
    """Existence-match `expression` against `raw_payload`. Never raises.

    Returns `(matched, error_cause)`. `error_cause` is `None` for a clean
    match or a genuine no-match (including an unparseable body, which folds
    into a no-match by design — see `_parse_body`).

    A non-`None` `error_cause` means the expression could not actually be
    evaluated against this payload. Every such case fails *closed*
    (`matched` is `False`, so the caller does not dispatch):

    - `"payload_too_large"`: the size guard bounds evaluation cost (see
      `MAX_FILTER_PAYLOAD_BYTES`); an unevaluated delivery must not bypass the
      filter.
    - `"compile_error"` / `"evaluation_error"`: the expression itself is broken
      (defensively — settings-save-time validation via `compile_filter` should
      have already rejected it) or evaluation raised unexpectedly.

    `error_cause` lets callers tag the outcome distinctly from a
    legitimate filter match/non-match in metrics/monitoring (see webhook.py's
    `_verify_github_signature`).
    """
    if isinstance(raw_payload, bytes | bytearray) and len(raw_payload) > MAX_FILTER_PAYLOAD_BYTES:
        logger.warning(
            "Webhook JSON path filter payload (%d bytes) exceeds the %d-byte limit; "
            "treating as no match without evaluating the filter.",
            len(raw_payload),
            MAX_FILTER_PAYLOAD_BYTES,
        )
        return False, "payload_too_large"

    body = _parse_body(raw_payload)
    try:
        parsed_expr = compile_filter(expression)
    except ValueError:
        logger.error("Webhook JSON path filter failed to compile at evaluation time: %r", expression)
        return False, "compile_error"

    try:
        # Evaluate against a copy, never the live parsed body (module
        # docstring). The copy itself is inside this try: a pathologically
        # deep payload that still parses as JSON can blow deepcopy's
        # recursion budget (RecursionError/MemoryError), and this function's
        # contract is to never raise.
        data = copy.deepcopy(body)
        target = [data] if needs_root_wrap(parsed_expr) else data
        matches = parsed_expr.find(target)
    except Exception:
        logger.exception("Webhook JSON path filter evaluation raised for expression %r", expression)
        return False, "evaluation_error"
    return len(matches) > 0, None
