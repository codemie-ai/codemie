---
schema: sdlc-factory/code-review@1
decision: approve
reviewed_head: afd30941e0a24ab6206f41ab532acb5cfd7b1407
---

# Code review — 2026-10-27-brand-name-thoughts-label-backend

**Decision:** approve (check round, confidence final high · check high)  
**Reviewed head:** `afd3094` · **Rounds:** final → check

**Closed:** 3 fixed · 0 moot · 0 decided

All 3 prior blocking findings (CR-001..CR-003, missing Apache 2.0 headers) are resolved: each file in changed_files now starts with the license header in current source. No defer findings re-checked; standards and business reviews carried forward from the prior verdict (the prior code-quality fail is addressed by this fix).

## Open — 0

## Pre-existing (not blocking) — 1

- **Cross-brand replay of old generic thoughts** — `src/codemie/service/conversation/history_projection_service.py:223-234` — A chat stored under brand A and replayed under brand B (or after brand removal) may replay old generic thoughts as tool calls. Pre-existing/accepted: the original task and spec accept this risk; only the legacy and current labels are recognized.

## Coverage

Graded at the final round; the check round re-verified the findings, not these rows — Open and Closed above are current.

| Acceptance criterion | Status | Notes |
|---|---|---|
| AC1 valid brand uses Acme Thoughts in callbacks and langgraph_agent | pass | Callbacks use generic_thoughts_label. |
| AC2 no brand file gives CodeMie Thoughts | pass | Tested. |
| AC3 invalid brand or loader raise returns legacy, no raise | pass | Broad except with fallback; tested. |
| AC4 projection marks CodeMie Thoughts generic with and without brand | pass | Parametrized test. |
| AC5 projection marks Acme Thoughts generic under brand Acme | pass | Parametrized test. |
| AC6 existing GENERIC_TOOL_NAME tests pass without edits | pending-stage-7 | Attribute kept; needs test run. |
| AC7 unit tests cover AC1-AC5 | pass | Tests added. |

Standards: commit-format pass · code-quality fail (final round) · security pass
