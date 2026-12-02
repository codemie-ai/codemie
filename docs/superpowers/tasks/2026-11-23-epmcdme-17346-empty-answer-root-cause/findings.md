# Findings: empty assistant answers (EPMCDME-17346, for EPMCDME-12260)

Item numbers follow the origin map in `technical-analysis.md`. Statuses cover only what the tests support.

| # | Cause | Evidence | Status |
|---|---|---|---|
| 1 | Provider returns empty content, `finish_reason=stop`, no tool calls | `test_provider_empty_content_with_finish_reason_stop_stays_empty` (characterization) | Not fixed: empty is the faithful result. Cannot tell a provider fault from a filter without EPMCDME-17344 logs. |
| 2 | List content whose first block is thinking/tool_use gave `""` | `test_extract_text_multi_block`, `test_list_of_dicts` (`test_core_utils.py`); `test_generate_and_process_output_agree_on_multi_block_output` (`test_generate_with_background_task.py`); `test_multi_block_final_message_yields_text` | Fixed. `extract_text_from_llm_output` joins all text blocks, and `AIToolsAgent.generate` now uses it. A thinking-only list stays `""` (`test_thinking_only_content_stays_empty`). |
| 3 | Final AIMessage has `tool_calls`, so no later text | `test_tool_call_ending_final_message_stays_empty_despite_earlier_preamble` | Not fixed, by design (NG4). Earlier preamble is not recovered. Stays empty pending EPMCDME-17344. |
| 4 | Output-token truncation with no text | No new test (out of scope, NG5) | Unconfirmed. Text-only truncation is still kept. |
| 5 | Structured response falsy or non-string | `test_structured_response_passes_through_and_falsy_is_ignored_by_updater` | Characterized, unchanged. A falsy structured response is ignored and the previous message is kept. |
| 6 | Supervisor empty final turn | Existing `test_stream_graph_falls_back_to_subassistant_answer_when_primary_is_empty`; new `test_stream_graph_stays_empty_when_primary_and_subassistant_answer_are_empty` | Characterized, unchanged. A sub-agent answer is used when one exists. Otherwise the result is empty. |
| 7 | Quiet exits (`StreamAbortedException`, closed generator) | No reproduction | Unchanged (NG6). Needs 17344 logs. |
| 8 | Callback exceptions logged, not raised | No reproduction | Unconfirmed. |
| 9 | Empty turn persisted, then dropped at replay | No reproduction | Unconfirmed (NG7). Not touched. |

## Open items: needs 17344 logs

- Items 1, 3, 4, 7, 8: no signal separates a genuine empty provider reply from a dropped or aborted one.
- "Empty after N turns": whether an empty turn persists and changes later requests (item 9) cannot be settled without per-turn logs.
- Whether real traffic is dominated by multi-block content (fixed here) or by tool-call-ending turns (item 3).

## CDK

Could not be examined here; owner of `codemie-ai/codemie-cdk` needed (nothing in `codemie` references CDK).
