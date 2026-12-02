# Spec: Backend root-cause fixes for empty assistant answers (EPMCDME-17346 / EPMCDME-12260)

Size M (20/36). Scope: `codemie` backend only. The sibling EPMCDME-17344 (`empty-answer-error-failed-turn-contract`) is NOT landed and not started. Nothing in this spec depends on its `success=False` contract, log or counter.

## Problem

Valid user messages sometimes get an empty assistant reply. The backend currently ends such turns as success (`langgraph_agent.py:930-943`). This story removes the causes that tests or a reproduction can support. It does not change how an empty turn is reported.

## Approach

1. **Multi-block content (fix).** `extract_text_from_llm_output` (`core/utils.py:78-114`) reads only block 0 of list content, so a leading thinking or tool_use block yields `""`. For list content it must concatenate, in order, the text of every block of `type=text` and skip all other block types. Plain-string behaviour is unchanged. The same extraction applies to the legacy `AIToolsAgent.generate` and `process_output` (`assistant_agent.py:~616, 748-752`), by reusing the util rather than reimplementing it.
2. **Tool-call-ending final message (no recovery, no new signal).** A final AIMessage with `tool_calls` and no later text remains an empty answer (parent D5; EPMCDME-14859; EPMCDME-17344 AC4). The code must not fall back to earlier preamble text. This story only documents the shape in `findings.md` and adds a test that pins today's behaviour (the final text is empty).
3. **Other candidates.** Audit the remaining origins in the technical analysis map (structured-response falsy value, supervisor empty turn, provider empty content). Confirm a cause by reproduction or tests only, and fix only confirmed ones. Sibling logs do not exist yet, so anything that needs them is not fixed. It is listed in `findings.md` as an open item "needs 17344 logs".
4. **Findings note (deliverable).** Write `<task_dir>/findings.md` for the human to post on EPMCDME-12260. It lists each cause with its evidence (test or reproduction). Each cause is marked fixed, not fixed or unconfirmed, and open items are marked "needs 17344 logs". The CDK verdict reads "could not be examined here; owner of `codemie-ai/codemie-cdk` needed" unless evidence proves otherwise. Nothing in `codemie` references CDK. The note does not claim a verdict it cannot support.

## Acceptance criteria

- AC1: List content `[thinking, text]` or `[tool_use, text, text]` returns the joined text, so the turn is not empty. The util, `AIToolsAgent.generate` and `process_output` agree.
- AC2: Every cause confirmed by reproduction or test and fixed has a regression test. The chat keeps answering later valid messages.
- AC3: `findings.md` lists each cause with its evidence, and lists the items that need 17344 logs.
- AC4: `findings.md` states the CDK verdict as confirmed or ruled out with evidence, or as "could not be examined" with the owner named.
- AC5: Turns that still end empty (including a tool-call-ending final message, a thinking-only list or an empty list) are not changed by this story. They stay empty with no recovery. The failed-turn behaviour is delivered by EPMCDME-17344 and is marked blocked here.
- AC6: Turns with normal answers (string content, single text block) keep identical text, status and history.

An edge-case test table in `tests/codemie/core/test_core_utils.py` and the agent tests covers: non-first text block, multiple text blocks, thinking-only, tool-call-ending (pins empty text), empty list, a block without a `text` key, and plain string.

## Non-goals

- NG1: Changes to the CDK repository.
- NG2: The failed-turn record, `success=False` contract, log and counter (EPMCDME-17344), and the chat screen (UI sibling).
- NG3: EPMCDME-10568 and EPMCDME-8794 cases.
- NG4: Recovering text from an earlier AIMessage when the final message ends in tool calls.
- NG5: Changing text-only truncation handling ("kept", EPMCDME-15787).
- NG6: Changing the quiet exits on `StreamAbortedException` (EPMCDME-16233).
- NG7: The drainer path saving SUCCESS despite `success=False` (`assistant_handlers.py:1087-1135`).
- NG8: Changes to terminal-chunk or `ConversationStatus` semantics, history replay or compaction.
- NG9: Any new log, counter or success flag for empty turns.

## Risks

- `extract_text_from_llm_output` is shared. Only list-content behaviour changes, and tests must pin every caller's expectations.
- Causes behind "empty after N turns" stay unverified until a reproduction exists or 17344 logs are available.
