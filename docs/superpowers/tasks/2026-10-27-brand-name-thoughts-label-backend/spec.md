# Spec: generic thought label follows the brand name (EPMCDME-16332, backend)

Repo: `codemie`. Branch `EPMCDME-15168_white-label-theming`, MR !4474. Size S (14/36).

## Problem

The generic chat thought label is hard-coded as "CodeMie Thoughts" in several places. An operator with a brand file sees the wrong product name in chat.

## Behavior

1. With a brand file that has `identity.productName`, the generic label is "{productName} Thoughts".
2. With no brand file, or with any brand read problem, the label is "CodeMie Thoughts".
3. One failure-safe source gives the label. These consumers use it:
   - `src/codemie/agents/callbacks/agent_streaming_callback.py:107` (uses at ~156, 196, 282)
   - `src/codemie/agents/callbacks/agent_invoke_callback.py:51` (uses at ~227, 235, 264)
   - `src/codemie/agents/langgraph_agent.py:1605`
   - `src/codemie/service/conversation/history_projection_service.py:42-43, 223, 232`
4. The source reads the product name through the existing cached brand loader (`src/codemie/service/email_brand/loader.py`, `get_email_brand()`). It catches any error, including `BrandConfigError`, and returns "CodeMie". It follows the pattern of `_load_brand_links` in `customer_config_service.py`. It adds no new config key and no new package field. The startup validation in `rest_api/main.py` stays the only failure path.
5. History projection treats a thought as generic if its name is the old label "CodeMie Thoughts" or the current label. The match uses the exact set and the normalized set (`_normalize_tool_name`). The old label is always accepted, with or without a brand.
6. Export (`export_utils.py`, `'thoughts' in author_name.lower()`) needs no logic change. At most, update the docstring at ~198.
7. The `GENERIC_TOOL_NAME` class attribute stays on `AgentStreamingCallback` (and on the invoke callback) because `tests/codemie/agents/test_langgraph_multi_assistant_supervisor.py:866` uses it. It must give the current label. The history projection module constant `GENERIC_THOUGHT_NAMES` stays a name that holds at least the old label.
8. A brand change needs an API restart (the loader cache). This is not changed.

## Acceptance criteria

- AC1: With a valid brand file (productName "Acme"), both callbacks and `langgraph_agent.py` use "Acme Thoughts".
- AC2: With no brand file, they use "CodeMie Thoughts".
- AC3: With an invalid brand file, or a loader that raises, the label source returns "CodeMie Thoughts" and does not raise.
- AC4: History projection marks thoughts named "CodeMie Thoughts" as generic with no brand and with brand "Acme".
- AC5: History projection marks thoughts named "Acme Thoughts" as generic when brand "Acme" is set.
- AC6: The existing tests that use `GENERIC_TOOL_NAME` pass without edits.
- AC7: Unit tests cover AC1 to AC5 (callbacks, label source, projection).

## Non-goals

- Pre-built assistant templates (descriptions, system prompts), and assistants that users already created.
- Katas, categories, leaderboard text, index dumps.
- UI changes, including the case mismatch in the UI list.
- Changes in `codemie-sdk` or the test-harness (it hard-codes "Codemie Thoughts"; default runs are not affected).
- A new brand package field, a new env var, or run-time brand reload.
- Rewriting stored chat history.
- Changes to the brand loader or to its startup validation.
- Logic changes in the export code.

## Risks

- A stored chat made under brand A, read under brand B, does not match "A Thoughts" in projection. Only the old label and the current label are accepted. This is accepted by D3.
- The harness may fail on a branded deployment. It asserts the mixed-case label already; out of scope here.
