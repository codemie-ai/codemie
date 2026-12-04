# Spec: Cleanup review-detail similarity verdict (EPMCDME-17169)

## Problem
In the Marketplace Cleanup review detail, the similarity check shows PASSED while the score (86%) exceeds the Critical threshold (70%). Confirmed by code: `_similarity_failed` (`src/codemie/rest_api/routers/marketplace_management.py:2013-2025`) returns False for every `reason == "es_knn"` row and for a match whose own verdict is CANDIDATE_FOR_CLEANUP while this entity's is not. Either case gives PASSED at any score. The UI renders PASSED from the boolean `similarity_failed` (field at :1902, set at :2270).

## Effective thresholds
The read path uses `get_marketplace_management_config("assistants").similarity` (defaults critical 0.70, optional 0.55 in `src/codemie/configs/marketplace_management.py:63-64`, overridable by customer config `marketplaceSimilarity`). The 0.92/0.80 in `validator/config.py:643-654` are in-code fallbacks only. `validator/config.py:485-486` builds the engine thresholds from the same config, so the read path and the engine agree. The verdict uses the same config source and inclusive `>=`.

## Behavior
- New response field `similarity_verdict`: `"passed" | "warning" | "failed"`, computed from the top similar row's `combined` score:
  - `failed` if score >= critical.
  - `warning` if optional <= score < critical.
  - `passed` otherwise, including no match and a deleted match (`b_name is None`).
  - Applies identically to structural and `es_knn` rows.
- The "weaker side goes" rule (matched assistant already flagged) is removed from the verdict.
- `similarity_failed` is kept for compatibility, with `similarity_failed == (similarity_verdict == "failed")`.
- New separate field exposing the cleanup-candidate reason, set when the matched assistant is itself CANDIDATE_FOR_CLEANUP. It is informational only and never changes the verdict. Name and shape follow the response-model conventions (e.g. `similarity_match_flagged: bool`).
- Badge, score and thresholds agree by construction, because one helper derives the verdict from the same config the thresholds come from.

## Acceptance criteria
1. A score >= effective Critical threshold gives `similarity_verdict == "failed"` and `similarity_failed == True`, for structural and ES rows, including when the matched assistant is a cleanup candidate.
2. Optional <= score < Critical gives `warning`. Below Optional, no match, or a deleted match gives `passed`.
3. `similarity_failed` always equals `similarity_verdict == "failed"`. The cleanup-candidate reason is returned in its own field.
4. The verdict follows the config thresholds (custom values from config are honored).
5. Parametrized tests cover below, at and above the Optional and Critical boundaries, for structural and es_knn rows. They include a regression test for the reported case (es_knn, 0.86, critical 0.70, matched-flagged partner) and the matched-flagged case. They follow the router test's config-patch pattern in `tests/codemie/rest_api/routers/test_marketplace_management_router.py`.

## Non-goals
- No change to the audit verdict, buckets, or which assistants enter the cleanup queue.
- No change to `score_pair`, ES row persistence (`audit_service._neighbour_row`), or stored severity.
- No change to rank-1 selection in `top_similarity_for`.
- No ES score recalibration (F-28/F-71).
- No change to the UI in this repo. The UI moves to `similarity_verdict` in the follow-up codemie-ui run (MR 2339).
- No change to the Cleanup table `top_similar` payload.

## Risks
- More assistants will show as failing in the review detail (every ES match >= 0.70). The ES score semantics are not recalibrated, and the user accepted this.
- Until the UI migrates, it keeps reading `similarity_failed`, which is now fixed.
