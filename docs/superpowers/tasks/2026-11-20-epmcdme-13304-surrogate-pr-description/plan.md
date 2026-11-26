# EPMCDME-13304 Sanitize surrogates produced by workflow input parsing — Implementation Plan

**Goal:** Escaped emoji pairs in workflow input are re-paired, lone surrogates become U+FFFD, and no parsed value fails `.encode("utf-8")`.

**Conventions:** Commit per task using the repository's existing convention. Stage only the task's own files by explicit path. Never use `git add -A` or `git commit -a`. Never commit `.ai-run/sdlc-factory/doctor.json` or `.codemie/codemie-cli.config.json` (local modifications unrelated to this task). Follow `.ai-run/guides/development/error-handling.md` and `testing/testing-patterns.md`.

**Test constants (use in every test file below).** This plan is deliberately free of real emoji and U+FFFD characters. Define them in the tests as:
- `BOOK = chr(0x1F4DA)` — the valid emoji, used only on the expected side and in the "stays intact" control.
- `REPL = chr(0xFFFD)` — the replacement character.
- `HI = r"\ud83d"` and `LO = r"\udcda"` — raw strings holding the literal characters backslash, u, d, 8, 3, d (and the low half). A valid escaped pair is `HI + LO`. A lone escape is `HI` alone. Inputs are always built by concatenating these with `+`, never typed as one adjacent pair, so the file keeps the backslashes.
- For plain-str helper tests, a lone surrogate is `chr(0xD83D)` and a valid surrogate pair is `chr(0xD83D) + chr(0xDCDA)`.

## Root cause (verified in source)
`workflow.py:1123` and `:1208` call `parse_from_string_representation(self.user_input)` (`workflows/utils/utils.py:112`), which calls `extract_json_content` (`:58`) and then `_is_valid_json` (`:100-109`). That function tries `ast.literal_eval` and falls back to `json.loads`. `ast.literal_eval` does not re-pair an escaped surrogate pair, so input text with the escape characters `HI + LO` yields a str with two lone surrogates. `json.loads` re-pairs valid pairs but leaves a lone `HI` as a lone surrogate. `convert_value` (`:154-165`) has the same `ast.literal_eval` exposure. A real emoji character in the input parses fine today, so it is not a valid regression input except as the "stays intact" control. Surrogates appear on the user input and on later node-output passes through these functions, so the fix belongs here and not at the request model.

## Assumptions (recorded)
- The request-model boundary is NOT used: surrogates are created by parsing, after the model. Raw `user_input` is not rewritten.
- The exact failing encode site (no stack trace in the ticket) is assumed to be a sink consuming the parsed values. The parse-level fix is assumed to cover it. The ticket's escape level is uncertain (Jira markup), but both escape levels end in `_is_valid_json`.
- Out of scope: callers that bypass parsing (`sub_workflow_node.py:115`, `workflow_evaluation_service.py:143`, `workflow.py:1241`), a generic sweep of API fields, and Philips-environment verification. Parse order (ast, then json) does not change.

## Task 1 — Shared helper
- Create `src/codemie/core/unicode_utils.py` with `replace_lone_surrogates(text: str) -> str`, using `text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")`. It re-pairs valid pairs and turns lone ones into U+FFFD. Skip the round trip when `text.encode("utf-8")` succeeds. Add `sanitize_surrogates(value: Any) -> Any`, which recurses over `dict` values only (keys are left as is), `list`, `tuple` and `str`, and returns other types unchanged.
- Modify `src/codemie/repository/cli_analytics/postgres/otlp.py:425-429` (`clean`) to call `replace_lone_surrogates` for its surrogate step. NUL dropping stays. Behavior is unchanged.
- Test-first: yes — `tests/codemie/core/test_unicode_utils.py`, using the constants above. Cases: `"a" + chr(0xD83D) + "b"` becomes `"a" + REPL + "b"`. `chr(0xD83D) + chr(0xDCDA)` becomes `BOOK`. `BOOK` is unchanged. `sanitize_surrogates({"k": [chr(0xD83D), 1, None]})` becomes `{"k": [REPL, 1, None]}`. A dict key holding a lone surrogate is not touched. Every result asserts `.encode("utf-8")`.
- RED step (mandatory, before implementing): create `unicode_utils.py` first with identity stubs (`replace_lone_surrogates` and `sanitize_surrogates` both return their input), then run the new tests. Every lone-surrogate and pair case must fail at the `.encode("utf-8")` assertion with `surrogates not allowed`; the `BOOK` control passes. Record the output. A test that fails for another reason (import error, wrong expectation) must be rewritten, not skipped. Then replace the stubs with the real implementation.

## Task 2 — Apply in the parsing utilities
- In `src/codemie/workflows/utils/utils.py`, wrap the parsed result with `sanitize_surrogates` in both branches of `_is_valid_json` (`:102-103` literal_eval, `:106-107` json.loads). Do the same for the `ast.literal_eval` result in `convert_value` (`:162`). Do not reorder the ast then json attempts.
- Test-first: yes — `tests/codemie/workflows/utils/test_utils_surrogates.py` (add to an existing utils test module if one exists). Build each input by concatenating the constants, for example `'{"pr_description": "' + HI + LO + '"}'`. Each case asserts `.encode("utf-8")` on the result (recursively for containers) before comparing. Cases:
  - ast branch, valid escaped pair: `'{"pr_description": "' + HI + LO + '"}'` gives `BOOK`.
  - ast branch, lone escape: `'{"pr_description": "x ' + HI + ' y"}'` gives `"x " + REPL + " y"`.
  - json branch (ast cannot parse because of `true` and `null`), valid pair: `'{"pr_description": "' + HI + LO + '", "ok": true, "n": null}'` gives `BOOK`.
  - json branch, lone escape: `'{"pr_description": "x ' + HI + ' y", "ok": true, "n": null}'` gives `"x " + REPL + " y"`.
  - `convert_value` on a quoted-string literal and on a dict literal, each carrying a valid pair and a lone escape.
  - Control (passes before and after): `BOOK` placed directly in the input stays `BOOK`.
- RED step (mandatory, before implementing): first check which cases CAN fail on the unchanged code, on the project's Python (3.12/3.13), not by assumption. Known: `json.loads` re-pairs a valid escaped pair, so the json-branch valid-pair case passes before the fix — it is a control, not a RED case. Whether `ast.literal_eval` re-pairs a valid escaped pair depends on the Python version (it did on 3.14; the ticket reporter's 3.12 check says it does not) — run it and classify the ast valid-pair and `convert_value` valid-pair cases from the observed result. Lone-surrogate cases (json and ast branches, `convert_value`) must fail at the `.encode("utf-8")` assertion with `surrogates not allowed`. Record the failure output for each RED case. A case expected to pass before the fix is marked and kept as a control; do not rewrite it until it fails. Rewrite only a case that fails for a reason other than `surrogates not allowed`. Confirm the json-branch inputs really bypass ast (they contain `true`/`null`).

## Negative-constraint pass
- negative-constraints: do not reject (sanitize); keep valid emoji intact; no router tests with a mocked service; no request-model validators; no guide note; parse order unchanged; do not commit the two local config files; no dict-key sanitizing; out of scope are the generic sweep and Philips verification.
  - Sanitize and never raise: Tasks 1-2.
  - Emoji intact: the pair-to-emoji cases and the control cases.
  - Router tests, validators, guide note: no task has them.
  - Parse order: Task 2 only wraps results.
  - Config files and `git add -A`: forbidden in the Conventions line.
  - Keys: Task 1 recursion covers values only.
  - No whole-suite, lint or manual-verification task is present.
