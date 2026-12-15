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

import json
import urllib.parse

import pytest

from codemie.triggers.bindings.webhook_json_path_filter import (
    compile_filter,
    evaluate_filter_with_cause,
    needs_root_wrap,
    MAX_FILTER_EXPRESSION_LENGTH,
    MAX_FILTER_PAYLOAD_BYTES,
)


def test_needs_root_wrap_ast_shape_regression():
    """CR-004: pins the jsonpath_ng.ext AST shape needs_root_wrap depends on,
    so a jsonpath-ng upgrade within the pinned range that changes this shape
    fails CI instead of silently breaking root-anchored predicates in prod."""
    parsed = compile_filter("$[?(@.action=='opened')]")
    assert needs_root_wrap(parsed) is True
    assert needs_root_wrap(compile_filter("$.a.b")) is False


def test_evaluate_filter_bare_path_matches_false_value():
    """`$.draft` against `{"draft": false}` must match — existence, not truthy."""
    assert evaluate_filter_with_cause(b'{"draft": false}', "$.draft")[0] is True


def test_evaluate_filter_root_anchored_predicate_requires_wrap():
    """`$[?(@.action=='opened')]` needs the root-wrap fix to match at all."""
    assert evaluate_filter_with_cause(b'{"action": "opened"}', "$[?(@.action=='opened')]")[0] is True


def test_evaluate_filter_array_scoped_predicate_not_wrapped():
    """A predicate scoped under a real array field must not be root-wrapped."""
    assert evaluate_filter_with_cause(b'{"commits": [{"id": 1}]}', "$.commits[?(@.id==1)]")[0] is True


def test_evaluate_filter_object_field_predicate_regression():
    """Confirmed jsonpath-ng 1.8.0 bug: array-filter syntax against an object-valued
    field does not match, and this must not silently regress into a match. The
    deepcopy guard must also leave the caller's original dict untouched, even though
    the library mutates its *copy* of the object field into a list in place.
    """
    original = {"pull_request": {"draft": False, "title": "x"}, "action": "opened"}
    before = json.dumps(original, sort_keys=True)

    result, _ = evaluate_filter_with_cause(original, "$.pull_request[?(@.draft==false)]")

    assert result is False
    after = json.dumps(original, sort_keys=True)
    assert before == after


def test_evaluate_filter_malformed_body_returns_false():
    assert evaluate_filter_with_cause(b"\xff\xfe not json", "$.draft")[0] is False


def test_evaluate_filter_non_dict_json_body_returns_false():
    """A syntactically valid JSON array/scalar body is treated as {} (GitLab-aligned)."""
    assert evaluate_filter_with_cause(b"[1,2,3]", "$[0]")[0] is False


def test_evaluate_filter_no_match_returns_false():
    assert evaluate_filter_with_cause(b'{"action": "closed"}', "$[?(@.action=='opened')]")[0] is False


def test_compile_filter_invalid_syntax_raises_value_error():
    with pytest.raises(ValueError):
        compile_filter("$[?(unterminated")


# ---------------------------------------------------------------------------
# CR-002 — bound expression cost at compile time
# ---------------------------------------------------------------------------


def test_compile_filter_rejects_expression_over_max_length():
    too_long = "$." + "a" * MAX_FILTER_EXPRESSION_LENGTH
    with pytest.raises(ValueError):
        compile_filter(too_long)


def test_compile_filter_accepts_expression_at_max_length():
    # A realistic filter at exactly the boundary must still compile.
    at_limit = "$." + "a" * (MAX_FILTER_EXPRESSION_LENGTH - 2)
    assert len(at_limit) == MAX_FILTER_EXPRESSION_LENGTH
    compile_filter(at_limit)  # must not raise


# ---------------------------------------------------------------------------
# CR-005 — reject root-filter shapes that wrapping cannot fix; correctly wrap
# the shapes that wrapping *does* fix (a trailing segment after a root filter)
# ---------------------------------------------------------------------------


def test_evaluate_filter_root_filter_with_trailing_field_is_wrapped_and_matches():
    """`$[?(@.action=='opened')].number` is a root filter followed by a plain
    field access — wrapping the whole body fixes it, so it must match."""
    payload = b'{"action": "opened", "number": 42}'
    assert evaluate_filter_with_cause(payload, "$[?(@.action=='opened')].number")[0] is True


def test_compile_filter_rejects_root_filter_chained_with_second_filter():
    """`$[?(@.a)][?(@.b)]` combines two root-anchored filters; wrapping the
    body does not make jsonpath_ng.ext evaluate the second filter correctly,
    so this must be rejected at compile time rather than silently never
    matching at evaluation time."""
    with pytest.raises(ValueError):
        compile_filter("$[?(@.a)][?(@.b)]")


def test_validate_github_json_path_filter_rejects_unsupported_chain_via_evaluate_filter_with_cause():
    """The same unsupported shape must fail closed (no match) if it somehow
    reaches evaluate_filter_with_cause without having been compiled first."""
    assert evaluate_filter_with_cause(b'{"a": true, "b": true}', "$[?(@.a)][?(@.b)]")[0] is False


# ---------------------------------------------------------------------------
# CR-006 — a malformed body is logged, not silently swallowed
# ---------------------------------------------------------------------------


def test_evaluate_filter_malformed_body_logs_warning():
    from unittest.mock import patch

    with patch("codemie.triggers.bindings.webhook_json_path_filter.logger") as mock_logger:
        evaluate_filter_with_cause(b"\xff\xfe not json", "$.draft")
    mock_logger.warning.assert_called_once()
    assert "could not parse the request body" in mock_logger.warning.call_args[0][0]


# ---------------------------------------------------------------------------
# CR-007 / CR-009 — compile and evaluation failures carry a distinct cause,
# separate from a genuine no-match
# ---------------------------------------------------------------------------


def test_evaluate_filter_with_cause_genuine_no_match_has_no_cause():
    matched, cause = evaluate_filter_with_cause(b'{"action": "closed"}', "$[?(@.action=='opened')]")
    assert matched is False
    assert cause is None


def test_evaluate_filter_with_cause_compile_error_is_distinct_from_no_match():
    matched, cause = evaluate_filter_with_cause(b'{"action": "opened"}', "$[?(unterminated")
    assert matched is False
    assert cause == "compile_error"


# ---------------------------------------------------------------------------
# An oversized payload short-circuits before the deep-copy guard, but fails
# *open* (dispatched unevaluated) rather than being silently dropped — a
# matching delivery must never be filtered out just because it was too big
# to evaluate.
# ---------------------------------------------------------------------------


def test_evaluate_filter_with_cause_oversized_payload_fails_closed():
    oversized = b'{"a": "' + b"x" * (MAX_FILTER_PAYLOAD_BYTES + 1) + b'"}'
    matched, cause = evaluate_filter_with_cause(oversized, "$.a")
    assert matched is False
    assert cause == "payload_too_large"


def test_evaluate_filter_payload_at_limit_is_still_evaluated():
    # Comfortably under the limit even after JSON framing overhead.
    payload = json.dumps({"a": "x" * (MAX_FILTER_PAYLOAD_BYTES - 1000)}).encode("utf-8")
    assert len(payload) <= MAX_FILTER_PAYLOAD_BYTES
    assert evaluate_filter_with_cause(payload, "$.a")[0] is True


# ---------------------------------------------------------------------------
# The deep-copy guard runs unconditionally, even for expressions with no
# Filter predicate at all — confirm the caller's original dict is untouched.
# ---------------------------------------------------------------------------


def test_evaluate_filter_no_filter_predicate_still_correct_and_no_mutation():
    original = {"pull_request": {"draft": False, "title": "x"}}
    before = json.dumps(original, sort_keys=True)

    assert evaluate_filter_with_cause(original, "$.pull_request.draft")[0] is True

    after = json.dumps(original, sort_keys=True)
    assert before == after


# ---------------------------------------------------------------------------
# CR-005 — the regex-operator ban is AST-based, not a raw substring scan
# ---------------------------------------------------------------------------


def test_compile_filter_rejects_regex_match_operator():
    with pytest.raises(ValueError):
        compile_filter("$[?(@.branch=~'^feature/.*$')]")


def test_compile_filter_accepts_literal_value_containing_regex_operator_substring():
    """A comparison value that merely contains the text "=~" is not the
    regex-match operator and must not be rejected."""
    compile_filter("$[?(@.branch=='feature/a=~b')]")  # must not raise


# ---------------------------------------------------------------------------
# CR-003 — a non-string filter value is rejected with ValueError, not a
# TypeError crash
# ---------------------------------------------------------------------------


def test_compile_filter_rejects_non_string_expression():
    with pytest.raises(ValueError):
        compile_filter(123)


def test_evaluate_filter_non_string_expression_returns_false_not_raise():
    matched, cause = evaluate_filter_with_cause(b'{"a": true}', 123)
    assert matched is False
    assert cause == "compile_error"


# ---------------------------------------------------------------------------
# CR-006 — the root-filter-chain classifier also rejects a union/intersect/
# where/wherenot combination of two root-anchored filters, not just a
# directly-chained second filter
# ---------------------------------------------------------------------------


def test_compile_filter_rejects_root_filter_chained_via_intersect():
    with pytest.raises(ValueError):
        compile_filter("$[?(@.a)] & $[?(@.b)]")


def test_compile_filter_rejects_root_filter_chained_via_union():
    with pytest.raises(ValueError):
        compile_filter("$[?(@.a)] | $[?(@.b)]")


def test_compile_filter_rejects_root_filter_chained_via_where():
    with pytest.raises(ValueError):
        compile_filter("$[?(@.a)] where $[?(@.b)]")


def test_compile_filter_rejects_root_filter_chained_via_wherenot():
    with pytest.raises(ValueError):
        compile_filter("$[?(@.a)] wherenot $[?(@.b)]")


# ---------------------------------------------------------------------------
# CR-002 (verify round) — a root-anchored filter under a descendants (`..`)
# operator must be rejected at compile time rather than silently unwrapped
# and never matched at evaluation time
# ---------------------------------------------------------------------------


def test_compile_filter_rejects_root_filter_under_descendants():
    with pytest.raises(ValueError):
        compile_filter("$[?(@.a)]..b")


def test_evaluate_filter_root_filter_under_descendants_fails_closed():
    """The same unsupported shape must fail closed (no match) if it somehow
    reaches evaluate_filter_with_cause without having been compiled first."""
    assert evaluate_filter_with_cause(b'{"a": true, "b": {"c": 1}}', "$[?(@.a)]..b")[0] is False


# ---------------------------------------------------------------------------
# CR-003 (verify round) — a root-anchored filter already resolved to real
# nested data by an intervening field access must not be over-rejected just
# because a further filter follows it
# ---------------------------------------------------------------------------


def test_compile_filter_accepts_resolved_root_filter_followed_by_nested_filter():
    """`$[?(@.a)].commits[?(@.id==1)]` resolves the root filter via `.commits`
    before the second filter runs on real array data — this must compile and
    match, not be rejected as an unsupported root-filter chain."""
    compile_filter("$[?(@.a)].commits[?(@.id==1)]")  # must not raise


def test_evaluate_filter_resolved_root_filter_followed_by_nested_filter_matches():
    payload = b'{"a": true, "commits": [{"id": 1}, {"id": 2}]}'
    assert evaluate_filter_with_cause(payload, "$[?(@.a)].commits[?(@.id==1)]")[0] is True


# ---------------------------------------------------------------------------
# Code review (MR !4544) — `_child_chain_shape` classified a direct index/slice
# right after a root-exposed filter as "resolved" (same as a field access),
# but jsonpath_ng.ext raises when asked to index into a filter's match set
# instead of resolving it to real nested data. Left unrejected, this would
# compile successfully at save time and then raise on every delivery.
# ---------------------------------------------------------------------------


def test_compile_filter_rejects_root_filter_followed_by_index():
    """`$[?(@.a)][0]` is accepted at save time but fails on every delivery
    unless rejected here — see the discussion thread on MR !4544."""
    with pytest.raises(ValueError):
        compile_filter("$[?(@.a)][0]")


def test_compile_filter_rejects_root_filter_followed_by_slice():
    with pytest.raises(ValueError):
        compile_filter("$[?(@.a)][0:1]")


def test_evaluate_filter_root_filter_followed_by_index_fails_closed_via_compile_error():
    """Rejected at compile time, so this never reaches evaluation (where it
    would otherwise raise) — `evaluate_filter_with_cause` reports a
    `compile_error`, not an `evaluation_error`."""
    matched, cause = evaluate_filter_with_cause(b'{"a": 1}', "$[?(@.a)][0]")
    assert matched is False
    assert cause == "compile_error"


def test_compile_filter_accepts_resolved_root_filter_followed_by_index():
    """An index after a *field* access that already resolved the root filter
    (not directly after the filter itself) is unaffected and stays supported."""
    compile_filter("$[?(@.a)].items[0]")  # must not raise


def test_evaluate_filter_resolved_root_filter_followed_by_index_matches():
    payload = b'{"a": true, "items": [10, 20]}'
    assert evaluate_filter_with_cause(payload, "$[?(@.a)].items[0]")[0] is True


def test_evaluate_filter_with_cause_evaluation_error_is_distinct_from_compile_error():
    """`compile_filter` now rejects every shape known to raise at evaluation
    time, so forcing the `evaluation_error` branch (previously untested)
    needs a failure that isn't a rejectable shape — here, the deep-copy step
    itself raising."""
    from unittest.mock import patch

    with patch(
        "codemie.triggers.bindings.webhook_json_path_filter.copy.deepcopy",
        side_effect=RuntimeError("boom"),
    ):
        matched, cause = evaluate_filter_with_cause(b'{"a": true}', "$.a")
    assert matched is False
    assert cause == "evaluation_error"


# ---------------------------------------------------------------------------
# Code review (MR !4243) — the '=~' ban alone did not close off jsonpath-ng.ext's
# other extensions, which run admin-supplied logic against attacker-influenced
# payload data on every delivery: sub() compiles and runs a user-supplied regex
# (catastrophic backtracking stalls the whole process, since re holds the GIL),
# and arithmetic can allocate unbounded memory from a multiplier applied to a
# payload string. An AST allowlist closes every jsonpath-ng.ext extension, not
# just the ones found so far.
# ---------------------------------------------------------------------------


def test_compile_filter_rejects_sub_regex_extension():
    """CVE-shaped: sub() runs a user-supplied regex via Python's `re` on every
    delivery; a catastrophically-backtracking pattern stalls the process."""
    with pytest.raises(ValueError):
        compile_filter("$.pull_request.title.`sub(/(a+)+$/, x)`")


def test_compile_filter_rejects_arithmetic_extension():
    """A multiplier applied to a payload string can allocate unbounded memory."""
    with pytest.raises(ValueError):
        compile_filter("$.pull_request.title * 1000000 * 10")


def test_compile_filter_rejects_str_extension():
    with pytest.raises(ValueError):
        compile_filter("$.pull_request.title.`str()`")


def test_compile_filter_rejects_len_extension():
    with pytest.raises(ValueError):
        compile_filter("$.commits.`len`")


def test_compile_filter_rejects_keys_extension():
    with pytest.raises(ValueError):
        compile_filter("$.`keys`")


def test_compile_filter_rejects_sorted_extension():
    with pytest.raises(ValueError):
        compile_filter("$.commits.`sorted`")


def test_compile_filter_still_accepts_plain_comparison_predicate():
    """The allowlist must not reject the ordinary, documented filter shapes."""
    compile_filter("$[?(@.pull_request.draft==false)]")  # must not raise
    compile_filter("$.pull_request.draft")  # must not raise


# ---------------------------------------------------------------------------
# Code review (MR !4243) — GitHub's default webhook content type is
# application/x-www-form-urlencoded with the JSON urlencoded under a `payload`
# field, not sent as the raw JSON body. Without decoding it, a form-encoded
# delivery parses to {}, so every filter reports a clean (and wrong) no-match.
# ---------------------------------------------------------------------------


def test_evaluate_filter_form_urlencoded_payload_is_decoded():
    form_body = "payload=" + urllib.parse.quote_plus(json.dumps({"pull_request": {"draft": False}}))
    assert evaluate_filter_with_cause(form_body.encode("utf-8"), "$.pull_request.draft")[0] is True


def test_evaluate_filter_form_urlencoded_payload_respects_no_match():
    form_body = "payload=" + urllib.parse.quote_plus(json.dumps({"action": "closed"}))
    assert evaluate_filter_with_cause(form_body.encode("utf-8"), "$[?(@.action=='opened')]")[0] is False


def test_evaluate_filter_raw_json_body_with_top_level_payload_key_not_misread():
    """Raw JSON is tried first, so a legitimate JSON body that happens to have
    a top-level 'payload' key is never misread as form-encoded."""
    payload = b'{"payload": "not-form-encoded", "action": "opened"}'
    assert evaluate_filter_with_cause(payload, "$[?(@.action=='opened')]")[0] is True


# ---------------------------------------------------------------------------
# Code review (MR !4544) — chained descendants ('..') operators cost roughly
# depth^k to evaluate for k chained '..' (jsonpath-ng walks the full subtree
# of every match of the previous step per '..'), so more than one must be
# rejected at compile time rather than letting an admin-saved filter burn
# seconds-to-minutes of CPU and hundreds of MB per webhook delivery.
# ---------------------------------------------------------------------------


def test_compile_filter_rejects_chained_descendants():
    with pytest.raises(ValueError):
        compile_filter("$..a..a")


def test_compile_filter_rejects_many_chained_descendants():
    with pytest.raises(ValueError):
        compile_filter("$..a..a..a..a")


def test_compile_filter_rejects_chained_descendants_in_predicate():
    """The same cost problem exists inside a filter predicate, not only in the
    top-level path."""
    with pytest.raises(ValueError):
        compile_filter("$[?(@..a..b)]")


def test_compile_filter_accepts_single_descendants():
    """A single '..' (the shape docs/webhook-configuration.md documents, e.g.
    $..draft) must stay accepted — only chaining more than one is rejected."""
    compile_filter("$..draft")  # must not raise


def test_evaluate_filter_chained_descendants_fails_closed():
    """The same unsupported shape must fail closed (no match) if it somehow
    reaches evaluate_filter_with_cause without having been compiled first."""
    assert evaluate_filter_with_cause(b'{"a": {"a": {"a": 1}}}', "$..a..a")[0] is False
