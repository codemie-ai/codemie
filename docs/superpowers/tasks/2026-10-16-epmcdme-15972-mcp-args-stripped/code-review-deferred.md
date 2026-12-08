# Deferred from code review — 2026-10-16-epmcdme-15972-mcp-args-stripped (2026-10-16)

- **Fallback schema exposes no parameters to LLM** — `src/codemie/service/mcp/toolkit.py:632-640` — when json_schema_to_model fails, the fallback args model has zero declared fields, so the LLM does not see which args to send (args are still forwarded via extra="allow"). Pre-existing: the zero-field fallback existed before this change; the commit only added extra="allow".
