# EPMCDME-15108 code_executor JOBS validation ignores string/comment content Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** In JOBS mode (default), `check_security_policy` evaluates regex rules on a masked view of the rendered code (string and comment content blanked) and reports fragment, line and column. SHARED mode is not changed.

**Architecture:** Two new leaf modules (violation type, masker) that do not import `security_policies`. `check_security_policy` canonicalizes, runs the AST layer, masks, then runs regexes on the regex view. Only the JOBS method `_validate_code_security_policy` gets a new located-violation formatter. `_validate_code_security` (SHARED, `session.is_safe`) and `workspace_script_runner.py` are not edited. Commit per task using the repository's existing convention.

**Tech Stack:** Python 3.12 `tokenize`/`ast`/`re`, pydantic (`llm_sandbox.security.SecurityPattern`), pytest with `unittest.TestCase` and `MagicMock`.

**Spec:** `spec.md` in this directory (D1-D17, AC1-AC10). Source dir: `src/codemie_tools/data_management/code_executor/` (call it `CE/`); tests: `tests/codemie_tools/data_management/code_executor/` (`T/`). Follow `.ai-run/guides/testing/testing-patterns.md` and `.ai-run/guides/standards/code-quality.md`; shell commands use bash syntax.

## Global Constraints

- Canonical text: `\r\n` and lone `\r` become `\n`; line table splits on `\n` only (never `splitlines`); line and column are 1-based; AST `col_offset` (UTF-8 bytes) converted to a character column.
- Blank filler is U+0001, never space. Check text keeps `\n` and a backslash directly before `\n`; regex view blanks every blanked character including `\n`.
- `MAX_VALIDATED_CODE_CHARS = 4 * 1024 * 1024`: longer code is a HIGH violation "Code too large to validate".
- Fail closed: on any masking doubt run regexes on unmasked canonical text and log a WARNING with the reason, not the code. Log description and `line:col`, never the fragment.
- Message line: `[SEVERITY] description at line L, column C (rendered code): <fragment>`; fragment is the match span only, max 80 characters, control characters escaped; first match per pattern.
- **SHARED is untouched (D6, D16):** no edit to `_validate_code_security` (`code_executor_tool.py:650-680`), its message block, `session.is_safe` usage, `workspace_script_runner.py`, or any existing SHARED test or `is_safe` mock. Existing tests must pass unedited.
- Not in scope: editing `llm_sandbox`, `tool_node.py`, `dynamic_value_utils.py`, default YAML rules or threshold semantics; a `__import__` literal-name rule (D5); per-pattern opt-out for custom YAML; reporting every match; closing `import os, subprocess`; loosening JOBS at NONE.
- Threshold NONE in JOBS is unchanged: AST layer, syntax-error rejection and the whole-value `__builtins__` rule stay on.

## Review Focus

- Form feed, NEL, U+2028 or non-ASCII before a real `os.system("ls")`: the call must still be blocked (Tasks 3, 8).
- A 1 MB run of spaces or a 1 MB `tojson` diff: validation must not stall (Tasks 3, 8).
- `data = json.loads(r""" {{ data | tojson }} """)` left unrendered, and `"""` inside the data: pass, and breakout is blocked (Task 8).
- Deeply nested expression (`a+a+...`): HIGH violation, not an "environment unavailable" error (Task 4).
- SHARED still calls `session.is_safe` and never `check_security_policy`; existing SHARED tests pass unedited (Task 6).

---

### Task 1: Probes and measurements

**Files:** none changed in `src/`; findings go into the docstring of `CE/code_masker.py` (Task 3) and the README note (Task 7).

Test-first: no — measurement only; no code under test.

- [ ] Run `docker run --rm --entrypoint python codemie/codemie-code-executor:2.58.0 --version`. If Docker or the image is unavailable, skip and record "image Python unverified; assumed at least the backend's" for the README (Task 7).
- [ ] With the repo's 3.12 interpreter and a 3.13 one (`python3.13` if installed, else say so), tokenize `f"a{{x}}b subprocess.run"`, `f"{{"`, and `x = "é"; y = "s"` with `tokenize.generate_tokens`. Record: whether FSTRING_MIDDLE end position matches the source slice (the recalled `{{` defect), whether columns are character or byte offsets for non-ASCII, and the token type names present on 3.13.
- [ ] Time `re.search(p, " " * N)` and `re.search(p, "\x01" * N)` for every module pattern from `PythonHandler().get_import_patterns(name)` (names from the default YAML), N = 10^4 and 10^5 (spaces at 10^6 only if each 10^5 run is under 5 s). Record quadratic growth for spaces and linear for U+0001.

### Task 2: Located violation type, canonical text and locator helpers

**Files:**
- Create: `CE/security_violation.py`
- Test: `T/test_security_violation.py`

Test-first: yes — `test_security_violation.py` fails on import until `security_violation.py` exists, then on the exact message and clipping assertions.

**Interfaces:**
- Produces: `class LocatedViolation(SecurityPattern)` with `fragment: str = ""`, `line: int = 0`, `column: int = 0`; `canonicalize(code: str) -> str`; `line_starts(text: str) -> list[int]`; `offset_to_line_col(starts: list[int], offset: int) -> tuple[int, int]`; `clip_fragment(text: str) -> str` (80 chars, control characters and U+2028/2029 escaped as `\xNN`/`\uNNNN`); `format_violation(v) -> str`; `format_policy_denial(violations) -> str`.

- [ ] Write tests: `LocatedViolation(pattern="p", description="d", severity=HIGH, fragment="f", line=2, column=3)` constructs and is a `SecurityPattern`; `canonicalize("a\r\nb\rc") == "a\nb\nc"`; `line_starts("a\x0cb\nc")` has two entries; `format_violation` yields `[HIGH] d at line 2, column 3 (rendered code): f`; a bare `MagicMock()` violation with only `.severity.name` and `.description` set formats as the old `[HIGH] d` bullet (so `format_violation` must test `isinstance(v, LocatedViolation)`, because a bare MagicMock returns a MagicMock for `.line`); `clip_fragment("x"*200)` is at most 80 characters and `"a\nb"` has no raw newline.
- [ ] Run `poetry run pytest T/test_security_violation.py -v`; expect FAIL (module missing).
- [ ] Implement. If pydantic rejects the extra fields, fall back to a plain duck-typed class with the same attributes and say so in the module docstring. `format_policy_denial` keeps the header "Code failed security validation (N violation(s) detected):" and footer "Please review your code and remove any restricted operations." exactly as in `code_executor_tool.py:688-693`.
- [ ] Run the tests; expect PASS.

### Task 3: Masker with fail-closed contract

**Files:**
- Create: `CE/code_masker.py`
- Test: `T/test_code_masker.py`

Test-first: yes — a form-feed, U+2028 or `x = "#"` case followed by a real `os.system("ls")` fails until the masker keeps the real call visible and blanks only the data.

**Interfaces:**
- Consumes: Task 2 `line_starts`, `offset_to_line_col`.
- Produces: `MAX_VALIDATED_CODE_CHARS`; `@dataclass(frozen=True) MaskedViews(check_text: str, regex_view: str, masked: bool, reason: str | None)`; `mask_code(canonical: str) -> MaskedViews`.

- [ ] Write tests, each as `code = <case>\nos.system("ls")` asserting the regex view still contains `os.system(` while the data text is absent: `\x0c`, `\x85`, U+2028 (in a string and in a comment), non-ASCII and astral characters before the string, tabs, backslash line continuation inside a single-quoted string, f-string `{{ data }}` and `}}` (literal text blanked, `{expr}` kept as code), `x = "#"`, a comment containing quotes, prefixed (`rb`, `r`, `u`) and triple-quoted strings. Assert `len(regex_view) == len(canonical)` and `masked is True`.
- [ ] Write fallback tests (each returns the unmasked canonical as `regex_view`, `masked is False`, `reason` set, WARNING logged without the code): `tokenize` raising (patch `tokenize.generate_tokens`), an unknown token type (fake token named `TSTRING_MIDDLE`), a length mismatch (patch the blanking step), masked text that fails `ast.parse`, and a STRING token with an f prefix on 3.12+. Use 3.12-only (nested same-quote f-string) and 3.13-only constructs only where `sys.version_info` allows (`skipUnless`).
- [ ] Run the tests; expect FAIL.
- [ ] Implement `mask_code`: one `tokenize.generate_tokens` pass on canonical text; blank content of STRING (between prefix plus quote and closing quote), COMMENT and FSTRING_MIDDLE tokens, using tokenizer positions converted via the line table (never AST offsets). Use the Task 1 result for FSTRING_MIDDLE end and character-vs-byte columns. Accept only when both views have canonical length, `ast.parse(check_text)` succeeds, and re-tokenizing `check_text` yields the same token types and start positions (end positions not compared); otherwise fall back per Global Constraints. Put the Task 1 findings in the module docstring.
- [ ] Run the tests; expect PASS.

### Task 4: Structural (AST) layer with locations and fail-closed errors

**Files:**
- Modify: `CE/ast_security_checker.py:34-176`
- Test: `T/test_ast_security_checker.py` (extend; keep existing assertions on `description`/`severity`)

Test-first: yes — `globals().get("__builtins__")` currently passes the AST layer, a non-ASCII-prefixed `exec(` reports no column, and a deep expression raises `RecursionError`.

**Interfaces:**
- Consumes: Task 2 `LocatedViolation`, `line_starts`.
- Produces: `check_code_with_ast(code: str, severity_threshold) -> tuple[bool, list[LocatedViolation]]` (same signature; `pattern` stays the node type name).

- [ ] Write tests: violations carry `line`, character `column` (non-ASCII prefix on the line so a byte offset would differ) and `fragment`; a syntax error is HIGH with line and column; `"a" + "+a" * 100000` returns a HIGH violation instead of raising `RecursionError`; a `MemoryError` patched into `ast.parse` is HIGH; a string constant exactly `__builtins__` is HIGH in a call argument, dict key, subscript, `globals().get("__builtins__")` and assignment, while `"see __builtins__ docs"` and a JSON blob containing the word are not flagged; the literal `"__import__"` is not flagged; `visit_Call` still flags `exec`, `eval`, `compile`, `__import__()`, `getattr(__builtins__, ..)`, `__builtins__.x`, including inside an f-string expression; `test_known_miss_comma_import` asserts `import os, subprocess` is not an AST violation.
- [ ] Run; expect FAIL.
- [ ] Implement: replace the `SecurityViolation` dataclass with `LocatedViolation` built in `_add_violation`, converting `col_offset` bytes to a character column from the line text; add `visit_Constant` for the whole-value `__builtins__` rule; catch `SyntaxError`, `ValueError` (null bytes), `RecursionError`, `MemoryError` around parse and visit. Update the module docstring header to list every place that decides the escape set (YAML patterns, YAML modules, this visitor).
- [ ] Run the module's tests; expect PASS.

### Task 5: `check_security_policy` on masked views

**Files:**
- Modify: `CE/security_policies.py:305-375`
- Test: `T/test_security_config.py` (add class `TestMaskedPolicyCheck`; do not edit existing classes)

Test-first: yes — `json.loads(r"""..subprocess.run("ls")..""")` is rejected by the current `check_security_policy`, and its violations have no line, column or fragment.

**Interfaces:**
- Consumes: Tasks 2-4.
- Produces: `check_security_policy(policy, code) -> tuple[bool, list[SecurityPattern]]` (signature unchanged) returning `LocatedViolation` items.

- [ ] Write tests with the real policy (`get_codemie_security_policy(SecurityIssueSeverity.X)`): for LOW, MEDIUM, HIGH, the ticket text (`subprocess.run("ls")`, `eval(`, `exec(`, `os.environ[`, `requests.get`, `__builtins__`) inside a `json.loads(r"""...""")` literal is safe; real `subprocess.run("ls")` and `import subprocess` are blocked at the thresholds that blocked them before (expected values taken from running the old code on the same input before editing); at NONE, `exec(` and a syntax error are still rejected by the AST layer; `x = "#"; os.system("ls")` is blocked; violation `line`, `column` and `fragment` are exact; first match per pattern only; a custom spanning pattern such as `.*token.*` yields a fragment clipped to the match; `exec("...")` and a restricted call inside an f-string expression are blocked; code of `MAX_VALIDATED_CODE_CHARS + 1` characters returns a HIGH "Code too large to validate"; `len(policy.patterns)` is unchanged after repeated calls.
- [ ] Run; expect FAIL.
- [ ] Implement per spec sections 1-5 and D14: canonicalize; size cap; Layer 1 on canonical text with its early return; then `mask_code`, and `re.search` of each default, module and custom pattern on `regex_view`, mapping the match start to canonical line and column and taking the fragment from the canonical text clipped to the match. Drop `filter_comments`. Keep the `SAFE < threshold <= severity` early-exit rule and the `re.error` handling unchanged.
- [ ] Run `poetry run pytest T/test_security_config.py T/test_ast_security_checker.py -v`; expect PASS.

### Task 6: JOBS message formatter and SHARED-unchanged regression

**Files:**
- Modify: `CE/code_executor_tool.py:682-699` (`_validate_code_security_policy` only)
- Test (new): `T/test_jobs_validation_message.py`, `T/test_shared_mode_unchanged.py`

Test-first: yes — a real-policy JOBS rejection must say `(rendered code)` and `line 2, column 1`, which the current bullet format fails; the SHARED test passes before and after and pins the untouched path.

**Interfaces:**
- Consumes: Task 5 `check_security_policy`, Task 2 `format_policy_denial`.
- Produces: no new public names. `_validate_code_security_policy(self, code: str) -> None` keeps its signature and `security_policy is None` early return.

- [ ] Write JOBS tests (build the tool as `test_sandbox_dispatch.py:_make_tool(SandboxMode.JOBS)` does, with the real policy at HIGH): `import os\nos.system("ls")` raises `SandboxFailure` with `outcome == POLICY_DENIED` and a message containing `line 2, column 1` and `(rendered code)`; the WARNING log contains `created_by_env=`, the description and `2:1`, and not the fragment; `security_policy=None` returns without raising.
- [ ] Write SHARED tests (new file, no edit to existing ones): `CodeExecutorTool._validate_code_security(session, "import os", user_id="u", creator_env="codemie")` with `session.is_safe` returning `(False, [violation])` raises with message `  • [HIGH] blocked import` (old bullet, no `(rendered code)`); `session.is_safe` is called once; `check_security_policy` patched in `codemie_tools.data_management.code_executor.code_executor_tool` is never called; the same with `(True, [])` returns `None` and a syntax-invalid string is not rejected locally.
- [ ] Run; expect FAIL for the JOBS tests only.
- [ ] Implement: in `_validate_code_security_policy` build the message via `format_policy_denial(violations)` and log description plus `line:col` of the first three violations (non-located doubles log description only), keeping the `code_execution_blocked` key set and `created_by_env`. Do not touch `:650-680`, `execute`, or `workspace_script_runner.py`.
- [ ] Run `poetry run pytest T tests/codemie_tools/data_management/workspace tests/codemie/workflows/test_tool_node_script_step.py -q`; expect PASS with no existing test edited (`git diff --stat` must show only new test files besides Tasks 2-5 edits). The bare `MagicMock` violations at `test_sandbox_dispatch.py:293-324` and `:653` must pass unmodified.

### Task 7: Custom YAML warning and documentation

**Files:**
- Modify: `CE/security_policies.py:232-237`; `CE/README.md:46-53,436,466-492`; `CE/models.py:192-196`; `CE/default_security_policies.yaml:17-21` (comment lines only)
- Test: `T/test_security_config.py` (new class)

Test-first: yes — a `caplog` test that `get_codemie_security_policy(HIGH, yaml_config_path=<tmp yaml>)` logs exactly one WARNING naming masked string and comment content fails until the warning exists; the default policy logs none.

- [ ] Write the caplog test; run; expect FAIL; add the WARNING in the custom-path branch; run; expect PASS.
- [ ] Docs (spec D17, section 7): correct README `:49` and `models.py:195` (SHARED is not the default; `sandbox-jobs` is). Keep "SHARED validates through `session.is_safe`, regex-only, no AST layer". Add: JOBS validates with masking, AST layer and located violations; in SHARED the JSON false positive and missing location remain (known limitation, follow-up ticket, owner to be named by the requester); custom YAML patterns are matched on masked code in JOBS only; `x = "#"; os.system("ls")` is now blocked in JOBS; `import os, subprocess` remains a known miss; line and column refer to rendered code; the image Python precondition with the Task 1 result (or "unverified, assumed"). Mirror the first two points in `models.py` and the YAML header. Docs only, no YAML rule changes.

### Task 8: JOBS acceptance matrix, Jinja render, performance

**Files:**
- Test: `T/test_validation_acceptance.py` (new)

Test-first: no — acceptance tests over behavior built in Tasks 2-6; the AC1 cases already failed in Task 5 before its implementation, so these pin integration only.

- [ ] Matrix over JOBS threshold (NONE, LOW, MEDIUM, HIGH) with the real default policy: the ticket node renders through `jinja2.Template` with `tojson` for each of the six restricted-looking strings and is accepted at LOW-HIGH (and NONE); real `subprocess.run("ls")`, `os.system("ls")` and `import subprocess` expectations per threshold equal the pre-change results (NONE: AST escapes only).
- [ ] Add AC8 cases not already in Task 3 or 5: unrendered `{{ data | tojson }}` inside a triple-quoted string passes; a payload with `"""` that escapes the literal and then calls `os.system("ls")` is blocked and, if it stops parsing, is a syntax-error violation; `import os, subprocess` known-miss; each fallback case (tokenizer raising, mismatch, masked-parse failure) blocks a real call while the old false positive returns.
- [ ] Performance with the real default policy through `check_security_policy`: 100 KB and 1 MB `tojson` literals, and a 1 MB `" "` run inside a string. Assert `t(1 MB) < 25 * t(100 KB)` and an absolute bound (about 10 s). Measure time and peak memory of a 4 Mi-character input once and record the numbers in the test docstring; if it exceeds about 30 s lower `MAX_VALIDATED_CODE_CHARS` and report the change. Assert code over the cap is rejected.
