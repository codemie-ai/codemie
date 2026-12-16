---
schema: sdlc-factory/code-review@1
decision: approve
reviewed_head: cb421be00bd99327a3fdf4a48051ddd9f70ec4a3
---

# Code review — 2026-11-27-epmcdme-17254-category-usage-count

**Decision:** approve (check round, confidence final high · check high)  
**Reviewed head:** `cb421be` · **Rounds:** final → check

**Closed:** 1 fixed · 0 moot · 0 decided

CR-001 resolved: category_usage.py now has the future import, builtin generics and annotated _grouped_counts. Targeted verification only; no new findings discovered.

## Open — 0

## Coverage

Graded at the final round; the check round re-verified the findings, not these rows — Open and Closed above are current.

| Acceptance criterion | Status | Notes |
|---|---|---|
| Usage = Assistant, WorkflowConfig and HostedApplications rows whose categories contain the id | pass | count_category_usage covers all three models |
| Hosted apps with deleted_at set never counted on any path | pass | live_only filter |
| AC1: correct marketplace/project counts and totalUsageCount | pass | shared helper |
| AC2: soft-deleted hosted app not counted | pass | live_only |
| AC3: list, stats and delete guard agree | pass | all use count_category_usage |
| AC4: existing assistant count fields unchanged | pass | aliases untouched |
| AC5: delete 409 message format unchanged | pass | format retained |
| AC6: OpenAPI baseline updated | pass | five properties added |
| AC7: docstrings name assistants, workflows, hosted apps | pass | updated |

Standards: commit-format pass · code-quality partial (final round) · security pass
