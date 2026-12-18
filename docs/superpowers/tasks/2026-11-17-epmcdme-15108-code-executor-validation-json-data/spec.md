# EPMCDME-15108: code_executor validation must not scan JSON data as code

Scope of this spec: both sandbox modes. `sandbox-jobs` (JOBS, the default) already validated through `check_security_policy`; `sandbox-shared` (SHARED) is moved onto the same checker (user decision, D6 as reversed on 2026-11-25, after review found AC5 unmet for SHARED). Sections written for the earlier JOBS-only scope are marked below.

## Problem

`CodeExecutorTool.execute(code)` receives code that `ToolNode` has already rendered with Jinja (`tool_node.py:286,324`; `dynamic_value_utils.py:460`). The JOBS-mode validator `check_security_policy` (`security_policies.py:305-375`), reached through `_validate_code_security_policy` (`code_executor_tool.py:498,682`), runs every policy regex over the whole text. A string literal such as `json.loads(r""" ... "subprocess.run('ls')" ... """)` is rejected although it is data. Violations carry only a description: `SecurityPattern` has no fragment or location, and the AST layer drops `line_number` (`ast_security_checker.py:162-169`).

Default mode is `sandbox-jobs` (`models.py:213`, `:414`). SHARED is opt-in. README `:49` and `models.py:195` call SHARED "the default"; that is wrong and is corrected (docs only). The statements that SHARED validates through upstream `session.is_safe` (README, `models.py`, `default_security_policies.yaml`) were true before the D6 reversal and are rewritten: both modes validate through `check_security_policy`.

`WorkspaceScriptRunner` (`workspace_script_runner.py:190-219`) called `_validate_code_security_policy` in its JOBS branch and `_validate_code_security` in its SHARED branch. Its SHARED branch now calls `_validate_code_security_policy` too.

## Design

`check_security_policy` is the only validator changed, and both sandbox modes now call it (section 6). Sections 1-5 describe it; where they say JOBS, read both modes.

### 1. Canonical text and positions

The validator first normalizes `\r\n` and lone `\r` to `\n` (Python's own rule), and builds its line table by splitting on `\n` only (never `str.splitlines`; form feed, NEL and U+2028 are not line breaks). Parsing, tokenizing, regexes and reporting all use this canonical text. Reported line is 1-based, column is a 1-based character column. AST `col_offset` is a UTF-8 byte offset, so it is converted to a character column from the line text before reporting. Masking uses tokenizer positions only, never AST offsets.

### 2. Code view for regex rules

`tokenize` finds STRING, COMMENT and (3.12) FSTRING_MIDDLE tokens. Their content (not prefix or quotes) is blanked, giving two same-length views:

- **Check text**: blanked characters become U+0001; `\n` and a backslash directly before `\n` are kept, so single-quoted line continuations still parse.
- **Regex view**: every blanked character, including `\n`, becomes U+0001.

U+0001 is neither `\s` nor `\w`, so masking adds no whitespace runs. The upstream import regexes begin with `\s*` and are quadratic on long whitespace runs; space filler would make the ticket's own large-diff case a hang. Real code is never touched, and a misplaced blank in real code is an invalid character, so it fails the parse check below.

For f-strings only literal text (FSTRING_MIDDLE) is blanked; `{...}` expressions stay code. Default patterns and restricted-module import regexes run on the regex view; custom YAML patterns run on the canonical text (see D13). This replaces `filter_comments` in this layer.

**Fail-closed contract.** Masking is accepted only when all hold: both views have the canonical length; `ast.parse(check text)` succeeds; re-tokenizing the check text gives the same token types and start positions as the original (end positions are not compared, to tolerate the recalled 3.12 `{{` end-position defect). On any failure, any exception from `tokenize`, an unknown token type, or a STRING token with an f-prefix on 3.12+, the regexes run on the unmasked canonical text (stricter, never looser) and a WARNING logs the reason, not the code.

### 3. Performance guard

Masking is one tokenize pass, one parse, and one linear join. Code longer than `MAX_VALIDATED_CODE_CHARS` (4 Mi characters, a constant) is a HIGH violation "Code too large to validate" (fail closed). K8s inline limits are far lower, so no real code is expected to reach it; the number is an assumption. Tests are in AC9.

### 4. Structural layer (AST)

Runs first, unchanged in intent: `__import__`, `exec`/`eval`/`compile`, `getattr(__builtins__, ...)`, `__builtins__.<attr>`. It visits f-string expressions. A syntax error is a HIGH violation with line and column. `RecursionError` or `MemoryError` from parse or visit is also a HIGH violation (fail closed).

Added rule: any string constant whose whole value is exactly `__builtins__`, in any position, is a HIGH violation. This keeps what the old regex gave for `globals().get("__builtins__")`, dict keys and subscripts, and does not flag prose or JSON that merely contains the word. A `__import__` literal-name rule is not added: no YAML pattern ever matched it, so it would be new policy.

Threshold NONE in JOBS is unchanged: AST layer, syntax-error rejection and the literal-name rule stay on, as today. `security_policy is None` keeps returning early in `_validate_code_security_policy`.

### 5. Violation type and message

A violation type that subclasses `SecurityPattern` (`.pattern`, `.description`, `.severity`) and adds `fragment`, `line`, `column`. If the pydantic config rejects extra fields the plan falls back to a duck-typed class. It lives in a leaf module with the masker, neither importing `security_policies`. The fragment is the matched span only (not the line), capped at 80 characters, control characters escaped. First match per pattern is reported. The JOBS method `_validate_code_security_policy` (`:688-693`) uses a new formatter: `[SEVERITY] description at line L, column C (rendered code): <fragment>`; it tolerates violations without location (duck-typed test doubles) by printing the old `[SEVERITY] description`. The SHARED formatting block (`:668-673`) stays as is, so the two blocks remain duplicated by choice. Logs carry description and `line:col`, not the fragment.

### 6. SHARED mode: same checker (reversed D6)

SHARED no longer calls `session.is_safe`. `CodeExecutorTool._execute_sandbox` and `WorkspaceScriptRunner._execute_sandbox_script` call `_validate_code_security_policy` in the SHARED branch, as JOBS does, and the session-based `_validate_code_security` is deleted. SHARED therefore gets masking, the AST layer, syntax-error rejection, located violations and the new wording. Validation stays after session acquisition and file upload, where it already was.

Behavior changes in SHARED: code that does not parse is rejected; the AST sandbox-escape rules apply at every threshold including NONE; custom YAML patterns match raw text, as before. Pooled mode is not deployed in practice (`2026-09-30-script-tool-calls-jobs-mode-bridge/technical-analysis.md`), so no running deployment is affected.

### 7. Custom YAML and docs

When `CODE_EXECUTOR_YAML_POLICY_PATH` is set, loading logs one WARNING that custom patterns are matched on the raw code, string and comment content included. Docs (README, the `models.py` threshold description, the YAML header) state: JOBS is the default; JOBS validates with masking, AST layer and located violations; SHARED validates through upstream `is_safe`, regex-only, with no masking, so the JSON false positive persists there; custom YAML patterns match raw text; the image Python precondition (see Risks); and that `x = "#"; os.system("ls")` is now blocked in JOBS.

## Bypass analysis (JOBS)

- `"""` in the data escapes the literal: the breakout is tokenized as code and blocked; if the code stops parsing it fails closed.
- `exec("...")`/`eval("...")` of a string: blocked, because the call is code.
- Restricted imports, `os.system(`, `os.environ[`, `requests.get(`: code shapes, still match.
- Not closed, as today: computed names (`getattr(os, "sys" + "tem")`), `chr()` assembly. A rendered `{{ data | tojson }}` placed outside a string that yields exactly `"__builtins__"` is blocked by the whole-value rule. The sandbox runtime guard is the backstop.

## Acceptance criteria

1. In JOBS mode (the default), at thresholds LOW, MEDIUM and HIGH, a node that injects data with `tojson` and parses it with `json.loads` runs when the data contains `subprocess.run(...)`, `eval(`, `exec(`, `os.environ[`, `requests.get` or `__builtins__` inside the JSON string. An unrendered `{{ data | tojson }}` left inside a triple-quoted string also passes. The same holds in SHARED (AC6).
2. Real restricted author code stays blocked in JOBS at every threshold that blocked it before: AST escapes at every threshold including NONE, regex rules by severity.
3. In JOBS, `exec`/`eval` of a string payload, a restricted call inside an f-string expression, and a payload that escapes the JSON literal are blocked.
4. In JOBS, every default pattern and restricted-module rule is evaluated on the regex view, and every custom YAML pattern on the canonical text, so a custom rule on a literal argument still blocks.
5. In both modes, every violation carries fragment, line and column, and the message says "(rendered code)".
6. SHARED validates through `check_security_policy`, never `session.is_safe`: JSON data inside a string is accepted, restricted code is denied with a located message before `session.run`, and code that does not parse is denied. Seam tests cover both SHARED entry points (code executor and workspace script runner) in `test_shared_mode_validation.py`.
7. JOBS at NONE is unchanged. Docs, docstrings and the YAML header state that both modes validate through `check_security_policy` with masking, AST and located violations.
8. Masking never leaves real code blanked (JOBS). Each case is followed by a real `os.system("ls")` or `subprocess.run("ls")` that must be blocked, and the data inside the literal must pass: form feed `\x0c`, `\x85`, U+2028 (in a string and in a comment), non-ASCII and astral characters, `\r\n`, lone `\r`, tabs, backslash line continuation, f-string `{{ data }}` and `}}`, `x = "#"; os.system("ls")`, comment containing quotes, `__builtins__` as a whole-value constant anywhere and `globals().get("__builtins__")`. Failure paths: tokenizer raising, unknown token type, length mismatch and masked-parse failure each fall back to unmasked regexes (the old false positive returns, real calls blocked). A deep-expression `RecursionError` is a HIGH violation. `import os, subprocess` is pinned as a known miss. Tests use 3.12-only and 3.13-only constructs where the interpreter allows.
9. Performance (JOBS): a 100 KB and a 1 MB `tojson` literal, and a 1 MB run of spaces inside a string, validate against the real default policy. Assert time(1 MB) under 25 times time(100 KB) and an absolute bound, so a quadratic regression fails. Code over `MAX_VALIDATED_CODE_CHARS` is rejected.
10. Regression tests (pytest, real policy via `get_codemie_security_policy`): the ticket examples, a Jinja `tojson` render fed to the validator, location and wording assertions, a threshold-parametrised matrix for JOBS (NONE, LOW, MEDIUM, HIGH), `security_policy=None` in JOBS, and the SHARED regression of AC6.

## Non-goals

- Editing upstream `llm_sandbox`.
- Closing computed-name bypasses (computed `getattr`, string concatenation, `chr()`).
- Validating the stored un-rendered template, or changing `ToolNode` or `dynamic_value_utils.py` rendering.
- Letting custom YAML patterns opt in to masking. A `scope: code | text` field is a follow-up ticket, owner to be named by the requester.
- Changing threshold semantics (EPMCDME-13877), the default YAML contents, or loosening JOBS at NONE.
- Reporting every match of a pattern.
- Closing the `import os, subprocess` miss of the upstream import regex.

## Decisions

- D1: Validate rendered code over the stored template: the tool only receives rendered text, the agent path has no template, and the template would miss code injected through an unescaped `{{ x }}`.
- D2: Mask string and comment content for regex rules over rewriting each rule as an AST rule: custom regexes cannot be mapped to AST nodes.
- D3: Subclass `SecurityPattern` (duck-type only if impossible) over adding fields upstream: upstream cannot be edited.
- D4: Literal-name AST rule for exactly `__builtins__` in any position over the narrower getattr/subscript form: it matches what the old regex blocked.
- D5: Drop the `__import__` literal-name rule over keeping it: no old coverage, and it would reject `name == "__import__"`.
- D6: Route SHARED through the in-repo checker over leaving it on upstream `session.is_safe` — user, 2026-11-25, reversing the 2026-11-17/18 decision to leave SHARED unchanged. Reason: review found AC5 (located violations) and AC1 (JSON false positive) unmet for SHARED, and the ticket names no sandbox mode.
- D7: SHARED at threshold NONE now behaves as JOBS does: AST layer, syntax-error rejection and the literal-name rule stay on, regexes block nothing.
- D8: Drop `filter_comments` in the in-repo layer: its output may shift offsets.
- D9: Tokenizer positions only, `\n`-only line table and CR normalization over `splitlines` or AST offsets: one consistent coordinate system.
- D10: U+0001 filler over spaces: avoids quadratic import regexes.
- D11: Fall back to unmasked regexes on any masking doubt over failing the run: stricter, never looser.
- D12: 4 Mi character cap with a HIGH violation over no cap: `re` cannot be interrupted.
- D13: Match custom YAML patterns on canonical text over masking them, reversing the 2026-11-17 masked default after review: a rule on a literal argument (a protected file name) would silently stop blocking after the upgrade. Restricted-module rules in a custom YAML stay masked. One load-time warning says so.
- D14: Report first match per pattern, keep fail-closed syntax errors and the Layer 1 early return.
- D15: Log description and `line:col` only, not the fragment.
- D16: Merge the two validate methods into `_validate_code_security_policy` (reversed with D6); the located-violation formatter now serves both modes.
- D17: Correct the "SHARED is the default" docs and keep the "SHARED is regex-only" statements, over rewording both: the first is false, the second remains true.

## Risks

- SHARED now rejects unparseable code and applies the AST rules at every threshold; an operator on `sandbox-shared` who relied on the looser regex-only check sees new denials. Pooled mode is not deployed in practice.
- Custom YAML regexes still reject data inside a string that contains their text (as before this change); only the default policy gets the false-positive fix until the `scope` follow-up.
- The executor image guarantees only Python 3.10 or newer (README `:436`); the mask follows the backend's 3.12 grammar. Believed a superset for f-strings, not verified. Plan checks `python --version` in `codemie/codemie-code-executor:2.58.0`.
- The 3.12 `{{` tokenizer behavior is recalled, not reproduced; the plan probes it on pinned 3.12 and 3.13. Fallback keeps this safe, at the cost of the old false positive for such f-strings.
- Restricted-module import regexes come from upstream; precision not controlled here.
- Tests that mock `check_security_policy` return test doubles without location; the JOBS formatter must tolerate them (`test_sandbox_dispatch.py:293-324`, `:653`, `test_execution_modes.py:207` where they are JOBS tests; verify per file).
- The 4 Mi cap and the 25x ratio are unmeasured assumptions.
