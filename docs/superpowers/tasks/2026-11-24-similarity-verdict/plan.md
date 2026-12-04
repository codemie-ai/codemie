# Similarity Verdict Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans. Steps use checkbox syntax.

**Goal:** The Cleanup review detail reports a similarity verdict derived only from score and configured thresholds, so 86% against Critical 0.70 is never PASSED.

**Architecture:** Replace `_similarity_failed` in the router with a pure verdict helper that reads the same `get_marketplace_management_config("assistants").similarity` thresholds. Expose `similarity_verdict` and `similarity_match_flagged` on the review-detail response, and keep `similarity_failed` derived from the verdict.

**Tech Stack:** FastAPI, Pydantic, pytest.

**Spec:** `docs/superpowers/tasks/2026-11-24-similarity-verdict/spec.md`

Commit per task using the repository's existing convention.

## Global Constraints

- Thresholds are inclusive (`>=`). `failed` if score >= critical; `warning` if optional <= score < critical; else `passed`.
- No match, or a deleted match (`b_name is None`), gives `passed`.
- Applies identically to structural and `reason == "es_knn"` rows.
- No change to `score_pair`, `audit_service._neighbour_row`, `top_similarity_for`, the `top_similar` payload, or the UI.
- Negative constraints: the "weaker side goes" rule is removed from the verdict only, and Task 1 handles it. The other non-goals are honored because no task touches those files.

## Review Focus

- Custom config thresholds (e.g. critical 0.9) are honored, not the 0.70 default. Pinned in Task 1.
- `combined` arriving as a string or int is handled via `float()`. Pinned in Task 1.
- A matched-flagged partner with this entity also flagged gives `match_flagged` True and does not change the verdict. Pinned in Task 1.

---

### Task 1: Verdict helper and response fields

**Files:**
- Modify: `src/codemie/rest_api/routers/marketplace_management.py:1902` (response model), `:2013-2025` (helper), `:2270` (construction)
- Test: `tests/codemie/rest_api/routers/test_marketplace_management_router.py` (new class `TestSimilarityVerdict`, after `TestReviewPolishChecks`)

**Interfaces:**
- Produces: `_similarity_verdict(similar: Optional[dict[str, Any]]) -> Literal["passed", "warning", "failed"]`.
- Produces: `_similarity_match_flagged(similar: Optional[dict[str, Any]]) -> bool`, True when `similar.get("b_verdict_kind") == "CANDIDATE_FOR_CLEANUP"` and there is a non-deleted match.
- Produces: response fields `similarity_verdict: str = "passed"`, `similarity_match_flagged: bool = False`, and the existing `similarity_failed: bool`.

- [ ] **Step 1: Write failing tests.** The router imports the config function at module level, so patch `f"{_MOD}.get_marketplace_management_config"`. The mock returns an object whose `.similarity` has `critical_threshold=0.70` and `optional_threshold=0.55`. Add `@pytest.mark.parametrize` over reason in (`"structural"`, `"es_knn"`) and combined in (0.54, 0.55, 0.69, 0.70, 0.86), expecting passed, warning, warning, failed, failed. Further tests, each with an assertion on the verdict and on `similarity_failed == (verdict == "failed")`:
  - no match (`None`) and `b_name=None` both give `passed`;
  - regression: `reason="es_knn"`, `combined=0.86`, `b_verdict_kind="CANDIDATE_FOR_CLEANUP"` gives `failed` and `match_flagged` True;
  - custom thresholds (critical 0.90, optional 0.80): 0.86 gives `warning`;
  - one test building the review-detail response (follow how `TestEntityReviewDetailNewFields` builds it, ~line 1169) asserts the three fields are populated.

- [ ] **Step 2: Run `pytest tests/codemie/rest_api/routers/test_marketplace_management_router.py -k SimilarityVerdict -v`.** Expected: FAIL, helpers undefined.

- [ ] **Step 3: Implement.** Replace `_similarity_failed` with the two helpers above. The verdict helper reads `get_marketplace_management_config("assistants").similarity` once and compares `float(similar["combined"])`. Add the two model fields next to `similarity_failed` at :1902. At :2270 set `similarity_verdict=verdict_str`, `similarity_failed=(verdict_str == "failed")` and `similarity_match_flagged=_similarity_match_flagged(similar)`. Update the helper docstrings to state the new rule, and remove the now-unused `verdict_kind` parameter use.

- [ ] **Step 4: Run the same command.** Expected: PASS. Then run the whole file to confirm no regression.

Test-first: yes — parametrized boundary test fails because `_similarity_verdict` does not exist, and the es_knn 0.86 matched-flagged regression returned PASSED under the old helper.
