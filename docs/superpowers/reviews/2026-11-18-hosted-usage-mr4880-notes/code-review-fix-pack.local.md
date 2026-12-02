# Fix pack — 2026-11-18-hosted-usage-mr4880-notes

Snapshot at reviewed_head: re-read each file before editing. Ids and scope come from
code-review-final.json; this file never overrides it.

## CR-001 · code · major — Unbounded terms size on deep pages
Location: `src/codemie/service/hosted_applications/usage_service.py:694`
Recommendation: Cap size with a MAX_RANK_BUCKETS constant, and return an empty page when page*per_page >= total.
Window read (`src/codemie/service/analytics/handlers/hosted_usage_handler.py` lines 89-119): the `ranked` method builds the terms aggregation with `"size": size` directly.
Also checked: `hosted_usage_handler.py:98` — only size <= 0 is guarded.
Tests: none found
