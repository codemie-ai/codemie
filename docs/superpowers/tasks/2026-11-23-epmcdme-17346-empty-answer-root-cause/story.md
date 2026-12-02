---
schema_version: 1
id: empty-answer-root-cause-root-cause-fixes
parent: empty-ai-replies-after-successful-turns
repository: codemie
depends_on: [empty-answer-error-failed-turn-contract]
---
# Backend: Find and Fix Causes of Empty Answers — Story

**Date**: 2026-11-17
**Status**: Approved
**Ticket**: EPMCDME-12260
**Parent**: ../../story.md
**Feature**: empty-answer-root-cause

---

## Context

- The reason answers come back empty is not established from the code. Candidates: the answer text sits in a block other than the first one the system reads (for example a reasoning block), the final message ends in tool calls, a text-only answer is cut off at the output limit, or the empty history shape after a failed turn makes the next turn fail the same way.
- The ticket suggests the problem may follow a redeploy of the agent with the CDK. The CDK is a separate repository outside the workspace and nothing in this repository refers to it.
- The related tickets EPMCDME-10568 and EPMCDME-8794 could not be read.
- After the sibling child `empty-answer-error-failed-turn-contract`, each empty answer is logged and counted with the model name, content kind and finish reason, which is the evidence needed to rank causes.

---

## Complexity

**Size**: M (20/36) · **Recommended flow**: sdlc-standard

Backend investigation and fixes; requirements are open-ended because the causes are not yet known, and it needs logs or a reproduction.

---

## Story

**As a** user chatting with an assistant, **I want** the assistant to keep answering my valid messages **so that** a chat that worked does not turn into a string of errors.

---

## Background

Showing an error for every empty answer makes the problem visible but leaves the chat unusable if the cause stays. The ticket asks that the agent keeps responding to valid prompts and that deployment impacts are understood. This child finds the causes using the new logs, counts and a reproduction, fixes what it finds, and records the result on the ticket.

---

## Acceptance Criteria

- [ ] AC1: Given the model returns its answer in several content blocks with a non-text block first, when the turn finishes, then the text of the answer is shown and the turn is not treated as empty.
- [ ] AC2: Given a chat that was working and then starts returning empty answers because of a cause found by the investigation, when the cause is fixed, then the assistant keeps answering the user's valid messages for the rest of the chat.
- [ ] AC3: Given the investigation is finished, when the story is closed, then the ticket lists each cause found with the log, counter or reproduction evidence behind it.
- [ ] AC4: Given the CDK redeploy hypothesis, when the investigation is finished, then the ticket states whether the link was confirmed or ruled out and the evidence, or states that it could not be examined and who can.
- [ ] AC5: Given a turn that still ends empty for a cause not fixed here, when it finishes, then it is still reported as a failed turn (behavior of the sibling child) and is not shown as an answer.
- [ ] AC6: Given turns that return normal answers, when they finish, then their text, status and history are unchanged.

---

## Out of Scope

- NG1: Changes to the CDK itself (separate repository; a CDK fix is a separate ticket).
- NG2: The failed-turn record, log and counter (sibling child `empty-answer-error-failed-turn-contract`) and the chat screen (sibling child `empty-answer-error-error-and-retry-ui`).
- NG3: The adjacent cases in EPMCDME-10568 and EPMCDME-8794.

---

## Decisions

- D1: See the parent story, D9: root cause is in scope — user.

---

## Open Questions

- None

---

## Constraints

- Depends on `empty-answer-error-failed-turn-contract` landing first (its log and counter labels are the evidence).
- Needs logs from affected chats or a reproduction against a model that returns empty content; CDK evidence must come from its owners.
