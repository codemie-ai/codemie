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

"""JOBS acceptance matrix for ``check_security_policy`` (EPMCDME-15108, AC1-AC3, AC8, AC9).

Everything here runs the real default policy (``get_codemie_security_policy``) through
``check_security_policy`` for the four JOBS thresholds NONE, LOW, MEDIUM and HIGH:

* the ticket node rendered through ``jinja2.Template`` with ``tojson`` is accepted;
* real restricted code is blocked at the thresholds that blocked it before the change (the
  old-code baseline is recorded in ``REAL_CODE``; at NONE only the AST layer blocks);
* a payload that escapes the literal is blocked, or is a syntax-error violation;
* every masking fallback keeps real calls blocked and brings the old false positive back;
* performance: linear scaling on 100 KB / 1 MB literals and a 1 MB space run inside a string.

Measured once on Windows, CPython 3.12.10, real default policy at HIGH (``tracemalloc`` peak, one
call, input just under ``MAX_VALIDATED_CODE_CHARS`` = 4 Mi characters):

* a ``tojson`` literal of 4 185 066 characters: 1.27 s, peak 38 MB;
* a 4 194 291 character string literal that is one run of spaces: 1.26 s, peak 38 MB;
* 100 KB / 1 MB ``tojson`` data (129 216 / 1 291 716 rendered characters): 0.04 s / 0.38 s;
* 1 MB of spaces inside a string: 0.30 s.

So the 4 Mi cap is not what bounds run time for these shapes. Known exception, not pinned here
because it is slow: CPython 3.12 ``ast.parse`` is superlinear in the number of f-strings that have
replacement fields (``'f"a{y}"\\n' * N``: N=5 000 0.4 s, 10 000 1.2 s, 20 000 4.3 s, about
quadratic), and ``check_security_policy`` parses twice (AST layer and masker), so a few hundred
KB of such lines already costs tens of seconds. That is a parser cost the AST layer had before
masking was added.
"""

import logging
import sys
import time
import tokenize
from contextlib import contextmanager
from unittest.mock import patch

import jinja2
import pytest
from llm_sandbox.security import SecurityIssueSeverity

from codemie_tools.data_management.code_executor import code_masker
from codemie_tools.data_management.code_executor.code_masker import MAX_VALIDATED_CODE_CHARS
from codemie_tools.data_management.code_executor.security_policies import (
    check_security_policy,
    get_codemie_security_policy,
)
from codemie_tools.data_management.code_executor.security_violation import LocatedViolation

NONE = SecurityIssueSeverity.SAFE
LOW = SecurityIssueSeverity.LOW
MEDIUM = SecurityIssueSeverity.MEDIUM
HIGH = SecurityIssueSeverity.HIGH
ENFORCING = [LOW, MEDIUM, HIGH]
ALL_THRESHOLDS = [NONE, *ENFORCING]

MASKER_LOGGER = "codemie_tools.data_management.code_executor.code_masker"

# The ticket node as a user writes it, and the variant without ``default(none)``.
TICKET_NODE = (
    "import json\n"
    'data = json.loads(r""" {{ data | default(none) | tojson }} """)\n'
    'print(json.dumps({"length": len(data)}))\n'
)
PLAIN_NODE = 'import json\ndata = json.loads(r""" {{ data | tojson }} """)\n'

RESTRICTED_LOOKING = [
    "getattr(__builtins__, 'exec')",
    "__builtins__",
    'subprocess.run("ls")',
    "eval(",
    "exec(",
    "os.environ[",
    "requests.get",
]

# (id, real code, thresholds that block it). Baseline taken from the pre-change validator: LOW,
# MEDIUM and HIGH all blocked subprocess.run, `import subprocess`, os.system and os.environ;
# `import glob` and requests.get only at MEDIUM and HIGH. At NONE the regex rules never block.
REAL_CODE = [
    ("subprocess.run", 'subprocess.run("ls")\n', {LOW, MEDIUM, HIGH}),
    ("os.system", 'os.system("ls")\n', {LOW, MEDIUM, HIGH}),
    ("import-subprocess", "import subprocess\n", {LOW, MEDIUM, HIGH}),
    ("os.environ", 'x = os.environ["A"]\n', {LOW, MEDIUM, HIGH}),
    ("import-glob", "import glob\n", {MEDIUM, HIGH}),
    ("requests.get", 'requests.get("u")\n', {MEDIUM, HIGH}),
]

# Structural escapes: blocked by the AST layer at every threshold, NONE included.
AST_ESCAPES = [
    ("exec", 'exec("print(1)")\n'),
    ("eval", 'eval("1")\n'),
    ("compile", 'compile("1", "f", "eval")\n'),
    ("__import__", '__import__("os")\n'),
    ("getattr-builtins", 'getattr(__builtins__, "open")\n'),
    ("builtins-attribute", "__builtins__.open\n"),
    ("globals-get-builtins", 'globals().get("__builtins__")\n'),
    ("builtins-dict-key", 'x = {"__builtins__": 1}\n'),
    ("builtins-subscript", 'x = y["__builtins__"]\n'),
    ("syntax-error", "def broken(:\n"),
]


def _check(code: str, threshold: SecurityIssueSeverity):
    return check_security_policy(get_codemie_security_policy(threshold), code)


def _render(template: str, data) -> str:
    return jinja2.Template(template).render(data=data)


def _violations_text(violations) -> str:
    return " | ".join(f"{v.description} @ {v.line}:{v.column}" for v in violations)


class TestTicketNodeRender:
    """AC1: the ticket node, rendered by Jinja with ``tojson``, is accepted (LOW-HIGH, and NONE)."""

    @pytest.mark.parametrize("threshold", ALL_THRESHOLDS, ids=lambda t: t.name)
    @pytest.mark.parametrize("payload", RESTRICTED_LOOKING)
    def test_each_restricted_looking_string_renders_to_accepted_code(self, payload, threshold):
        code = _render(TICKET_NODE, payload)

        is_safe, violations = _check(code, threshold)

        assert is_safe is True, _violations_text(violations)
        assert violations == []

    @pytest.mark.parametrize("threshold", ALL_THRESHOLDS, ids=lambda t: t.name)
    def test_all_six_strings_in_one_structure_are_accepted(self, threshold):
        data = {"diff": "\n".join(RESTRICTED_LOOKING), "comments": RESTRICTED_LOOKING, "n": 6}
        code = _render(TICKET_NODE, data)

        is_safe, violations = _check(code, threshold)

        assert is_safe is True, _violations_text(violations)
        assert violations == []

    @pytest.mark.parametrize("threshold", ALL_THRESHOLDS, ids=lambda t: t.name)
    def test_html_and_quote_characters_in_the_data_are_accepted(self, threshold):
        data = "<script>exec('x')</script> & \"quoted\" 'single' \\ backslash"
        code = _render(TICKET_NODE, data + "\n" + "\n".join(RESTRICTED_LOOKING))

        is_safe, violations = _check(code, threshold)

        assert is_safe is True, _violations_text(violations)
        assert violations == []

    @pytest.mark.parametrize("threshold", ALL_THRESHOLDS, ids=lambda t: t.name)
    @pytest.mark.parametrize("node", [TICKET_NODE, PLAIN_NODE], ids=["default-none", "plain"])
    def test_unrendered_tojson_placeholder_inside_a_triple_quoted_string_passes(self, node, threshold):
        is_safe, violations = _check(node, threshold)

        assert is_safe is True, _violations_text(violations)
        assert violations == []

    @pytest.mark.parametrize("threshold", ALL_THRESHOLDS, ids=lambda t: t.name)
    def test_tojson_neutralises_a_triple_quote_in_the_data(self, threshold):
        """``tojson`` escapes ``"`` as ``\\"``, so data with ``\"\"\"`` cannot end the raw literal."""
        data = 'x""")\nimport os\nos.system("ls")\nprint(r"""'
        code = _render(TICKET_NODE, data)

        is_safe, violations = _check(code, threshold)

        assert is_safe is True, _violations_text(violations)
        assert violations == []


class TestBuiltinsInData:
    """Data that mentions `__builtins__` runs (AC 1); a constant that is the bare name is still blocked."""

    @pytest.mark.parametrize("threshold", ALL_THRESHOLDS, ids=lambda t: t.name)
    @pytest.mark.parametrize("data", ["see __builtins__ docs", ["__builtins__"], "getattr(__builtins__, 'exec')"])
    def test_ticket_node_with_the_word_in_data_is_accepted(self, data, threshold):
        code = _render(TICKET_NODE, data)

        is_safe, violations = _check(code, threshold)

        assert is_safe is True, _violations_text(violations)
        assert violations == []

    @pytest.mark.parametrize("threshold", ALL_THRESHOLDS, ids=lambda t: t.name)
    @pytest.mark.parametrize(
        "code",
        [
            'g = globals()[" __builtins__".strip()]\nf = getattr(g, "ex" + "ec")\n',
            'g = globals()[b"__builtins__".decode()]\n',
        ],
        ids=["padded-str", "bytes"],
    )
    def test_constant_that_is_the_bare_name_is_blocked(self, code, threshold):
        is_safe, violations = _check(code, threshold)

        assert is_safe is False
        assert "Constant" in [v.pattern for v in violations]


class TestModulesThatRunStringCode:
    """With string content masked, the import is the only static check left on a hidden payload."""

    @pytest.mark.parametrize("threshold", ENFORCING, ids=lambda t: t.name)
    @pytest.mark.parametrize("module", ["timeit", "runpy", "pickle", "marshal", "code"])
    @pytest.mark.parametrize("form", ["import {m}\n", "from {m} import x\n", "import   {m}\n"])
    def test_import_is_blocked(self, module, form, threshold):
        is_safe, violations = _check(form.format(m=module), threshold)

        assert is_safe is False
        assert [(v.line, v.column) for v in violations][0][0] == 1

    @pytest.mark.parametrize("threshold", ENFORCING, ids=lambda t: t.name)
    def test_process_execution_wrapped_in_timeit_is_blocked_like_the_direct_call(self, threshold):
        direct = "import subprocess; subprocess.run(['id'])\n"
        wrapped = "import timeit\ntimeit.timeit(\"import subprocess; subprocess.run(['id'])\", number=1)\n"

        direct_safe, _ = _check(direct, threshold)
        wrapped_safe, _ = _check(wrapped, threshold)

        assert direct_safe is False
        assert wrapped_safe is False

    @pytest.mark.parametrize("module", ["timeit", "runpy", "pickle", "marshal", "code"])
    def test_import_is_allowed_when_enforcement_is_off(self, module):
        is_safe, _ = _check(f"import {module}\n", NONE)

        assert is_safe is True

    @pytest.mark.parametrize("name", ["codecs", "decode", "timeit_results", "pickled"])
    def test_similar_names_are_not_blocked(self, name):
        is_safe, violations = _check(f"import {name}\n", HIGH)

        assert is_safe is True, _violations_text(violations)


class TestRealRestrictedCodeMatrix:
    """AC2: real restricted author code is blocked exactly where it was blocked before the change."""

    @pytest.mark.parametrize("threshold", ALL_THRESHOLDS, ids=lambda t: t.name)
    @pytest.mark.parametrize("code, blocking", [case[1:] for case in REAL_CODE], ids=[c[0] for c in REAL_CODE])
    def test_regex_rules_block_by_severity(self, code, blocking, threshold):
        is_safe, violations = _check(code, threshold)

        assert is_safe is (threshold not in blocking)
        # The match is reported at every threshold, with a location; only enforcement differs.
        assert violations
        assert all(isinstance(v, LocatedViolation) for v in violations)
        assert violations[0].line == 1

    @pytest.mark.parametrize("threshold", ALL_THRESHOLDS, ids=lambda t: t.name)
    @pytest.mark.parametrize("code", [case[1] for case in AST_ESCAPES], ids=[c[0] for c in AST_ESCAPES])
    def test_ast_escapes_are_blocked_at_every_threshold_including_none(self, code, threshold):
        is_safe, violations = _check(code, threshold)

        assert is_safe is False
        assert violations
        assert violations[0].severity == SecurityIssueSeverity.HIGH
        assert violations[0].line >= 1

    @pytest.mark.parametrize("threshold", ENFORCING, ids=lambda t: t.name)
    @pytest.mark.parametrize("payload", RESTRICTED_LOOKING)
    def test_real_call_after_a_ticket_literal_is_still_blocked(self, payload, threshold):
        # Jinja drops the trailing newline of the template, so the real code is joined explicitly.
        code = _render(TICKET_NODE, payload) + '\nimport os\nos.system("ls")\n'

        is_safe, violations = _check(code, threshold)

        assert is_safe is False
        assert [(v.line, v.column) for v in violations] == [(5, 1)]


class TestLiteralBreakout:
    """AC3 and the bypass analysis: a payload that escapes the JSON literal is code, not data."""

    UNESCAPED_NODE = 'import json\ndata = json.loads(r"""{{ data }}""")\nprint(len(data))\n'

    @pytest.mark.parametrize("threshold", ENFORCING, ids=lambda t: t.name)
    def test_breakout_followed_by_os_system_is_blocked_and_located(self, threshold):
        payload = '1""")\nimport os\nos.system("ls")\nprint(r"""'
        code = _render(self.UNESCAPED_NODE, payload)

        is_safe, violations = _check(code, threshold)

        assert is_safe is False
        assert [(v.line, v.column, v.fragment) for v in violations] == [(4, 1, "os.system(")]

    def test_breakout_followed_by_os_system_is_reported_but_not_blocked_at_none(self):
        """At NONE regex rules never block (unchanged); the escape is still located."""
        payload = '1""")\nimport os\nos.system("ls")\nprint(r"""'
        code = _render(self.UNESCAPED_NODE, payload)

        is_safe, violations = _check(code, NONE)

        assert is_safe is True
        assert [(v.line, v.column) for v in violations] == [(4, 1)]

    @pytest.mark.parametrize("threshold", ALL_THRESHOLDS, ids=lambda t: t.name)
    def test_breakout_that_stops_parsing_is_a_syntax_error_violation(self, threshold):
        payload = '1""") ) os.system("ls")\nprint(r"""'
        code = _render(self.UNESCAPED_NODE, payload)

        is_safe, violations = _check(code, threshold)

        assert is_safe is False
        assert len(violations) == 1
        assert violations[0].severity == SecurityIssueSeverity.HIGH
        assert "syntax" in violations[0].description.lower()
        assert violations[0].line == 2

    @pytest.mark.parametrize("threshold", ALL_THRESHOLDS, ids=lambda t: t.name)
    def test_breakout_followed_by_exec_is_blocked_by_the_ast_layer(self, threshold):
        payload = '1""")\nexec("print(1)")\nprint(r"""'
        code = _render(self.UNESCAPED_NODE, payload)

        is_safe, violations = _check(code, threshold)

        assert is_safe is False
        assert violations[0].line == 3


class TestKnownMisses:
    """Pinned limitations of the upstream import regex; closing them is a non-goal."""

    @pytest.mark.parametrize("threshold", ALL_THRESHOLDS, ids=lambda t: t.name)
    def test_import_os_comma_subprocess_is_a_known_miss(self, threshold):
        is_safe, violations = _check("import os, subprocess\n", threshold)

        assert is_safe is True
        assert violations == []


class TestLineEndingsAndPythonVersions:
    """AC8: CRLF and lone CR code is masked like LF code, and newer string syntax never blanks real code."""

    DATA_LITERAL = (
        'import json\n{target} = json.loads(r""" {{"v": "subprocess.run(\\"ls\\")", "w": "eval( exec("}} """)\n'
    )
    REAL_CALL = 'import os\nos.system("ls")\n'

    @staticmethod
    def _with_newline(code: str, newline: str) -> str:
        return code.replace("\n", newline)

    @pytest.mark.parametrize("newline", ["\r\n", "\r"], ids=["crlf", "lone-cr"])
    @pytest.mark.parametrize("threshold", ENFORCING, ids=lambda t: t.name)
    def test_data_inside_a_literal_passes(self, newline, threshold):
        code = self._with_newline(self.DATA_LITERAL.format(target="data"), newline)

        is_safe, violations = _check(code, threshold)

        assert is_safe is True, _violations_text(violations)
        assert violations == []

    @pytest.mark.parametrize("newline", ["\r\n", "\r"], ids=["crlf", "lone-cr"])
    @pytest.mark.parametrize("threshold", ENFORCING, ids=lambda t: t.name)
    def test_real_call_after_the_literal_is_blocked_and_located(self, newline, threshold):
        code = self._with_newline(self.DATA_LITERAL.format(target="data") + self.REAL_CALL, newline)

        is_safe, violations = _check(code, threshold)

        assert is_safe is False
        assert [(v.line, v.column, v.fragment) for v in violations] == [(4, 1, "os.system(")]

    @pytest.mark.parametrize("newline", ["\r\n", "\r"], ids=["crlf", "lone-cr"])
    @pytest.mark.parametrize("threshold", ENFORCING, ids=lambda t: t.name)
    def test_multiline_literal_with_restricted_data_on_its_own_lines_passes(self, newline, threshold):
        body = 'text = """\nsubprocess.run("ls")\neval(\nexec(\n"""\nprint(len(text))\n'
        code = self._with_newline(body, newline)

        is_safe, violations = _check(code, threshold)

        assert is_safe is True, _violations_text(violations)
        assert violations == []

    @pytest.mark.parametrize("newline", ["\r\n", "\r"], ids=["crlf", "lone-cr"])
    @pytest.mark.parametrize("threshold", ENFORCING, ids=lambda t: t.name)
    def test_comment_data_then_real_call_with_old_line_endings(self, newline, threshold):
        code = self._with_newline('# subprocess.run("ls") eval(\nimport os\nos.system("ls")\n', newline)

        is_safe, violations = _check(code, threshold)

        assert is_safe is False
        assert [(v.line, v.column) for v in violations] == [(3, 1)]

    @pytest.mark.parametrize("threshold", ENFORCING, ids=lambda t: t.name)
    def test_nested_same_quote_fstring_data_passes_and_expression_call_blocks(self, threshold):
        """PEP 701 (3.12+): same-quote nesting; literal text is data, the replacement field is code."""
        data = 'name = "n"\nmsg = f"{name} says {"x" + name} subprocess.run( eval( done"\n'
        call = 'msg = f"{name} {os.system("ls")} done"\n'

        data_safe, data_violations = _check(data, threshold)
        call_safe, call_violations = _check(data + call, threshold)

        assert data_safe is True, _violations_text(data_violations)
        assert call_safe is False
        assert [(v.line, v.fragment) for v in call_violations] == [(3, "os.system(")]

    @pytest.mark.skipif(sys.version_info < (3, 14), reason="template strings (t-strings) need Python 3.14")
    @pytest.mark.parametrize("threshold", ENFORCING, ids=lambda t: t.name)
    def test_template_string_never_hides_a_real_call(self, threshold):
        """3.14 adds t-strings; if the masker does not know them it must fall back to unmasked text."""
        code = 'name = "n"\ntpl = t"hello {name}"\nimport os\nos.system("ls")\n'

        is_safe, violations = _check(code, threshold)

        assert is_safe is False
        assert any(v.fragment == "os.system(" and v.line == 4 for v in violations)


@contextmanager
def _unknown_token_type():
    """The tokenizer yields a string-like token type this validator does not know."""
    real_generate_tokens = tokenize.generate_tokens

    def generate(readline):
        for token in real_generate_tokens(readline):
            if token.type == tokenize.STRING:
                token = tokenize.TokenInfo(9999, token.string, token.start, token.end, token.line)
            yield token

    with patch.dict(tokenize.tok_name, {9999: "TSTRING_MIDDLE"}):
        with patch("tokenize.generate_tokens", side_effect=generate):
            yield


@contextmanager
def _tokenizer_raising():
    with patch("tokenize.generate_tokens", side_effect=tokenize.TokenError("boom", (1, 0))):
        yield


@contextmanager
def _length_mismatch():
    with patch.object(code_masker, "_blank_spans", return_value="short"):
        yield


@contextmanager
def _masked_parse_failure():
    """The masked check text is corrupted (same length) so that it no longer parses."""
    real_blank_spans = code_masker._blank_spans

    def corrupt(text, spans, keep_structure):
        result = real_blank_spans(text, spans, keep_structure)
        return ")" + result[1:] if keep_structure else result

    with patch.object(code_masker, "_blank_spans", side_effect=corrupt):
        yield


FALLBACKS = {
    "tokenizer-raises": _tokenizer_raising,
    "unknown-token-type": _unknown_token_type,
    "length-mismatch": _length_mismatch,
    "masked-parse-failure": _masked_parse_failure,
}


class TestMaskingFallback:
    """AC8 failure paths: any masking doubt runs the regexes on unmasked code (stricter, never looser)."""

    DATA_ONLY = 'import json\ndata = json.loads(r"""{"v": "subprocess.run(\\"ls\\")"}""")\n'
    DATA_THEN_REAL_CALL = DATA_ONLY + 'import os\nos.system("ls")\n'

    @pytest.fixture(autouse=True)
    def _capture_masker_logger(self, caplog):
        """The codemie_tools loggers do not propagate to root, so attach caplog's handler directly."""
        masker_logger = logging.getLogger(MASKER_LOGGER)
        masker_logger.addHandler(caplog.handler)
        yield
        masker_logger.removeHandler(caplog.handler)

    @staticmethod
    def _masking_warnings(caplog):
        return [r for r in caplog.records if r.levelno == logging.WARNING and "masking disabled" in r.getMessage()]

    @pytest.mark.parametrize("threshold", ENFORCING, ids=lambda t: t.name)
    def test_control_without_a_fault_the_data_literal_is_accepted(self, threshold, caplog):
        with caplog.at_level(logging.WARNING, logger=MASKER_LOGGER):
            is_safe, violations = _check(self.DATA_ONLY, threshold)

        assert is_safe is True
        assert violations == []
        assert self._masking_warnings(caplog) == []

    @pytest.mark.parametrize("threshold", ENFORCING, ids=lambda t: t.name)
    @pytest.mark.parametrize("fault", FALLBACKS)
    def test_old_false_positive_returns_on_fallback(self, fault, threshold, caplog):
        with caplog.at_level(logging.WARNING, logger=MASKER_LOGGER), FALLBACKS[fault]():
            is_safe, violations = _check(self.DATA_ONLY, threshold)

        assert is_safe is False
        assert [(v.line, v.column) for v in violations] == [(2, 30)]
        assert len(self._masking_warnings(caplog)) == 1

    @pytest.mark.parametrize("threshold", ENFORCING, ids=lambda t: t.name)
    @pytest.mark.parametrize("fault", FALLBACKS)
    def test_real_call_stays_blocked_on_fallback(self, fault, threshold):
        with FALLBACKS[fault]():
            is_safe, violations = _check(self.DATA_THEN_REAL_CALL, threshold)

        assert is_safe is False
        assert any(v.fragment == "os.system(" and v.line == 4 for v in violations)

    @pytest.mark.parametrize("fault", FALLBACKS)
    def test_real_call_alone_is_blocked_on_fallback(self, fault):
        with FALLBACKS[fault]():
            is_safe, violations = _check('import os\nos.system("ls")\n', HIGH)

        assert is_safe is False
        assert [(v.line, v.column) for v in violations] == [(2, 1)]

    @pytest.mark.parametrize("fault", FALLBACKS)
    def test_fallback_does_not_loosen_ast_escapes_at_none(self, fault):
        with FALLBACKS[fault]():
            is_safe, _ = _check('exec("print(1)")\n', NONE)

        assert is_safe is False


def _tojson_code(data_chars: int) -> str:
    unit = "review: subprocess.run(\"ls\") eval( exec( os.environ[ requests.get <b> & 'q' \\ end. "
    text = (unit * (data_chars // len(unit) + 1))[:data_chars]
    return _render(TICKET_NODE, {"v": text})


def _spaces_in_string_code(count: int) -> str:
    return 'x = "' + " " * count + '"\n'


def _best_time(code: str, policy, runs: int = 3) -> float:
    """Fastest of ``runs`` validations, asserting each accepts the code (least sensitive to load)."""
    best = float("inf")
    for _ in range(runs):
        started = time.perf_counter()
        is_safe, violations = check_security_policy(policy, code)
        best = min(best, time.perf_counter() - started)
        assert is_safe is True, _violations_text(violations)
        assert violations == []
    return best


class TestPerformance:
    """AC9: validation is linear in the input size and bounded, with the real default policy."""

    ABSOLUTE_SECONDS = 10.0
    RATIO_LIMIT = 25

    @pytest.fixture(scope="class")
    def policy(self):
        return get_codemie_security_policy(HIGH)

    @pytest.mark.parametrize(
        "build",
        [_tojson_code, _spaces_in_string_code],
        ids=["tojson-literal", "space-run-in-string"],
    )
    def test_one_megabyte_is_linear_against_100_kilobytes(self, build, policy):
        small, large = build(100_000), build(1_000_000)

        t_small = _best_time(small, policy)
        t_large = _best_time(large, policy)

        assert t_large < self.ABSOLUTE_SECONDS
        assert t_large < self.RATIO_LIMIT * t_small

    def test_one_megabyte_space_run_inside_a_string_is_validated(self, policy):
        code = _spaces_in_string_code(1_000_000)

        assert len(code) > 1_000_000
        assert _best_time(code, policy, runs=1) < self.ABSOLUTE_SECONDS

    @pytest.mark.parametrize(
        "code",
        [
            "x = 1\n" + " " * 40_000 + "\n",
            "x = 1" + " " * 40_000 + "+ 1\n",
            "x = 1\n" + "\t" * 400_000 + "\n",
            "x = 1\n" + " \n" * 100_000 + "y = 2\n",
        ],
        ids=["own-line", "inside-a-code-line", "tabs", "blank-lines"],
    )
    def test_whitespace_run_in_code_is_validated_fast(self, code, policy):
        """The import regexes are quadratic on a whitespace run; it takes minutes unless compacted."""
        assert _best_time(code, policy, runs=1) < 2

    @pytest.mark.parametrize("threshold", ALL_THRESHOLDS, ids=lambda t: t.name)
    @pytest.mark.parametrize("gap", [1, 5_000])
    def test_import_across_a_wide_gap_is_blocked_and_located(self, gap, threshold):
        code = "if True:\n    import" + " " * gap + "socket\n"

        is_safe, violations = _check(code, threshold)

        assert is_safe is (threshold == NONE)
        assert [(v.line, v.column) for v in violations] == [(2, 5)]
        assert violations[0].fragment.startswith("import")

    @pytest.mark.parametrize("threshold", ALL_THRESHOLDS, ids=lambda t: t.name)
    def test_code_over_the_cap_is_rejected(self, threshold):
        code = _spaces_in_string_code(MAX_VALIDATED_CODE_CHARS)

        is_safe, violations = _check(code, threshold)

        assert is_safe is False
        assert len(violations) == 1
        assert violations[0].severity == SecurityIssueSeverity.HIGH
        assert violations[0].description == "Code too large to validate"

    def test_code_exactly_at_the_cap_is_validated_within_bound(self, policy):
        prefix, suffix = 'x = "', '"\n'
        code = prefix + " " * (MAX_VALIDATED_CODE_CHARS - len(prefix) - len(suffix)) + suffix
        assert len(code) == MAX_VALIDATED_CODE_CHARS

        started = time.perf_counter()
        is_safe, violations = check_security_policy(policy, code)
        elapsed = time.perf_counter() - started

        assert is_safe is True, _violations_text(violations)
        assert violations == []
        assert elapsed < 30
