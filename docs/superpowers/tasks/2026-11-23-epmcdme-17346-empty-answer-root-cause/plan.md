# Empty Answer Root-Cause Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Remove confirmed backend causes of empty assistant answers (multi-block list content) and record findings for EPMCDME-12260.

**Architecture:** Fix the shared `extract_text_from_llm_output` for list content and make the legacy `AIToolsAgent` reuse it. Pin the tool-call-ending behaviour with a test only. Audit other origins by tests; fix only what a test confirms.

**Tech Stack:** Python, pytest. Commit per task using the repository's existing convention.

**Spec:** `docs/superpowers/tasks/2026-11-23-epmcdme-17346-empty-answer-root-cause/spec.md`

## Global Constraints

- No new log, counter, `success=False` or status semantics for empty turns (NG8, NG9). Nothing depends on EPMCDME-17344.
- No recovery of earlier preamble text when the final AIMessage has `tool_calls` (NG4). Text-only truncation stays "kept" (NG5). Quiet exits unchanged (NG6).
- String content and single-text-block output stay byte-identical (AC6).

## Review Focus

- List with a leading thinking/tool_use block then text: joined text, not empty.
- Thinking-only list, empty list, block without `text` key: stay `""`, no exception.
- Bare `{"text": ...}` blocks with no `type` key (Bedrock style) still return their text.
- List of non-dict items: keeps today's `str(list)` fallback.

---

### Task 1: Multi-block extraction in the shared util

**Files:**
- Modify: `src/codemie/core/utils.py:79-115` (`extract_text_from_llm_output`)
- Test: `tests/codemie/core/test_core_utils.py`

**Interfaces:**
- Produces: unchanged signature `extract_text_from_llm_output(llm_output: Any, return_last: bool = False) -> str`.

Test-first: yes — a parametrized edge-case table fails today because `[{"type":"thinking",...},{"type":"text","text":"hi"}]` returns `""`.

- [ ] Add a parametrized test for: non-first text block, `[tool_use, text, text]` joined in order, thinking-only -> `""`, `[]` -> `""`, dict without `text` key -> `""`, `[{"text":"hello"}]` -> `"hello"`, plain string, list of non-dicts -> `str(list)`.
- [ ] Run `pytest tests/codemie/core/test_core_utils.py -k extract_text` and confirm the new cases fail.
- [ ] For list content, concatenate in order the `text` of every dict block whose `type` is `"text"` or absent, skipping other types and blocks without `text`. Keep the string, empty-list and non-dict fallbacks. Keep `return_last` accepted (no caller uses it): when true, use only the last block's text under the same rules. Update the docstring.
- [ ] Re-run the same command; expect PASS, including all pre-existing cases.

### Task 2: Legacy AIToolsAgent uses the util

**Files:**
- Modify: `src/codemie/agents/assistant_agent.py:624-627` (`generate`); verify `:764` (`process_output`) and `:125` already go through the util.
- Test: `tests/codemie/agents/test_assistant_agent/` (existing generate/process_output test module)

**Interfaces:**
- Consumes: Task 1 `extract_text_from_llm_output`.

Test-first: yes — `generate` with `output=[{"type":"thinking"},{"type":"text","text":"ans"}]` currently returns `""`; expect `"ans"`. Add the same input to `process_output` and assert both agree.

- [ ] Write the failing tests (generate and process_output with the multi-block input; plus string output unchanged).
- [ ] Run them and confirm the generate test fails.
- [ ] Replace the `output[0].get('text','')` branch with a call to the util; drop the now-stale Bedrock comment's "first dict item" wording.
- [ ] Run the module and expect PASS.

### Task 3: Pin tool-call-ending final message

**Files:**
- Test: `tests/codemie/agents/test_langgraph_truncation.py` (or the nearest existing `LangGraphAgent` final-message test module)

Test-first: no — characterization test of existing behaviour (AC5, NG4); passes immediately.

- [ ] Add a test that feeds `_get_last_ai_message_content` (`langgraph_agent.py:1549-1566`) an update whose last "agent" message has `tool_calls` and earlier messages hold preamble text, and asserts the result is `""`. Run it and expect PASS. No production change.

### Task 4: Audit remaining empty-answer origins

**Files:**
- Test: same agent test modules as Tasks 2-3
- Modify: only the production code a failing test proves wrong

Test-first: yes — for each candidate, write a test of the expected non-empty outcome and see it fail before touching code. If it passes, or the expected outcome needs 17344 signals, record it instead of fixing.

- [ ] Candidates (analysis map items 1, 5, 6): provider empty content with `finish_reason=stop` (expected `""`, characterization only); structured response falsy or non-string at `langgraph_agent.py:1563-1565`; supervisor empty final turn with and without a sub-agent answer (`:1172-1178`).
- [ ] For each, write the test, run it, and note one of: confirmed and fixed (keep the regression test), characterized and unchanged, or "needs 17344 logs". Keep a short list of these outcomes for Task 5.

### Task 5: Write findings.md

**Files:**
- Create: `docs/superpowers/tasks/2026-11-23-epmcdme-17346-empty-answer-root-cause/findings.md`

Test-first: no — documentation deliverable for the human to post on EPMCDME-12260.

- [ ] Write one entry per cause (analysis map items 1-9), each with its evidence (test name or "no reproduction") and status fixed, not fixed or unconfirmed. The multi-block cause cites the Task 1 and 2 tests; the tool-call-ending shape cites the Task 3 test and states it stays empty pending EPMCDME-17344.
- [ ] Add an "Open items — needs 17344 logs" list, including the "empty after N turns" persistence question.
- [ ] State the CDK verdict as: "could not be examined here; owner of `codemie-ai/codemie-cdk` needed" (nothing in `codemie` references CDK).
- [ ] Do not claim any verdict the tests do not support.

## Negative-constraint pass

NG1 CDK: Task 5 only reports. NG2/NG9 no new signals: no task adds any. NG3 out of scope: untouched. NG4: Task 3 pins empty. NG5/NG6/NG7/NG8: no task touches truncation, quiet exits, drainer, chunk/status semantics, replay or compaction. Task 4 forbids fixes needing 17344 signals.
