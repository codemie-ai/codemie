# Technical Research (slice: codemie, backend)

Sliced from the parent `technical-analysis.md`. Story: `child-2-codemie.md`. Rule: default stays "CodeMie"; label becomes "{product name} Thoughts"; old label stays accepted.

## Codebase Findings

- `src/codemie/agents/callbacks/agent_streaming_callback.py:107` `GENERIC_TOOL_NAME = "CodeMie Thoughts"` (class attr; used at lines 156, 196, 282).
- `src/codemie/agents/callbacks/agent_invoke_callback.py:51` same constant (used 227, 235, 264).
- `src/codemie/agents/langgraph_agent.py:1605` reads `AgentStreamingCallback.GENERIC_TOOL_NAME` (third consumer, not in the story).
- `src/codemie/service/conversation/history_projection_service.py:42-43` `GENERIC_THOUGHT_NAMES = {"CodeMie Thoughts"}` (exact match, line 232) and `NORMALIZED_GENERIC_THOUGHT_NAMES = {"codemie_thoughts"}` (line 223, after `_normalize_tool_name`). A brand label "Acme Thoughts" matches neither set.
- `src/codemie/service/conversation/export_utils.py:198` docstring only; logic ~225 is `'thoughts' in author_name.lower()`, so no code change.
- Brand loader: `src/codemie/service/email_brand/loader.py`. `load_email_brand()` reads `identity.productName`, raises `BrandConfigError` on any invalid part. Cached by `get_email_brand()` (module `_cache` + lock). Startup validation in `rest_api/main.py:~843`. Consumer today: `service/email_service.py:50`.
- `customer_config_service.py` has a lenient reader (`_load_brand_links`) that returns empty when unreadable: the existing "no failure path" pattern.

## Testing

- `tests/codemie/agents/test_langgraph_multi_assistant_supervisor.py:866` uses `AgentStreamingCallback.GENERIC_TOOL_NAME` (symbol must stay).
- `tests/codemie/service/conversation/test_history_projection_service.py`; `test_message_exporter.py:868`; `tests/codemie/core/test_thread.py:53` (comment).
- pytest. No tests for the callback label with a brand set.

## Configuration

`BRAND_CONFIG_PATH`, `/etc/codemie/brand.yaml`; brand change needs an API restart (cache).

## Risk Indicators

- `get_email_brand()` raises on an invalid file; an unguarded run-time call would add a second failure path and break chats. Needs a guarded read with "CodeMie" fallback.
- Exact-set and normalized matches in history projection do not cover a brand label; brand thoughts would be treated as replayable tools.
- `codemie-sdk` harness hard-codes "Codemie Thoughts" (mixed case) in several helpers; default runs unaffected.

## Summary

4 source files change (2 callbacks, langgraph_agent, history projection), 2-3 test files. One failure-safe label source on top of the email brand loader; old label kept in generic sets. Suggested size S.
