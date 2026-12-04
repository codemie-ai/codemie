# Technical Research

**Task**: marketplace cleanup similarity audit
**Generated**: 2026-11-24
**Research path**: filesystem

---

## 1. Original Context

Jira EPMCDME-17169 (Bug) — Marketplace Cleanup queue shows similarity as PASSED despite exceeding the Critical threshold.

The similarity check in Marketplace Management's assistant Cleanup queue details shows `PASSED` even when the displayed overlap exceeds the displayed Critical threshold. Example: 86% overlap with "Team 016- S&H Gap Analysis Coordinator", while the same view shows Optional >=55%, Critical >=70%, and a green `PASSED` badge.

Expected: A score at or above the displayed Critical threshold is identified as Critical, not PASSED. Badge, score, and thresholds agree.
Actual: 86% overlap against Critical >=70% threshold, but result is PASSED.
Affected areas: Marketplace Management -> assistant Cleanup queue details; similarity result presentation and its underlying result mapping.

Acceptance criteria:
1. A similarity score at or above the effective Critical threshold is not shown as PASSED in Cleanup queue details.
2. The displayed badge agrees with the score, displayed thresholds, and underlying audit result.
3. Tests cover scores below, at, and above the Optional and Critical threshold boundaries.

Repo root: C:/Codemie_repos/codemie-17169 (backend; UI may live elsewhere).

---

## 2. Codebase Findings

### Existing Implementations
- `src/codemie/rest_api/routers/marketplace_management.py:2013` `_similarity_failed(similar, verdict_kind)` — the backend computes the pass/fail verdict served as `similarity_failed: bool` (field at :1902, set at :2270 in the review-detail response). It returns False (UI renders PASSED) when:
  1. `similar` is missing or `b_name is None` (matched assistant deleted; LEFT JOIN);
  2. `similar["reason"] == "es_knn"` — ES vector neighbours are never failing "by design" (docstring);
  3. `combined < get_marketplace_management_config("assistants").similarity.critical_threshold`;
  4. the matched assistant is itself `CANDIDATE_FOR_CLEANUP` while this entity is not.
  It does NOT use `severity`, and the response carries no verdict/severity-derived badge beyond that boolean.
- `src/codemie/service/marketplace_management/audit_service.py:1838-1905` `_similarity_values`, `_pair_row`, `_neighbour_row` — persist up to 10 rows per entity into `mm_audit_similarity`. Structural pairs first (rank by combined desc), then ES neighbours. ES rows are written with `severity=None`, `reason="es_knn"`, `source="ES"`, `combined=cosine` clamped to [0,1], `signals={"cosine":...}`. So an ES neighbour with cosine 0.86 is stored with no severity and is never CRITICAL.
- `src/codemie/service/marketplace_management/audit_read_repository.py:284` `top_similarity_for` — selects `rank = 1` row per assistant (joins `assistants` for name, `mm_audit_verdict` for `b_verdict_kind`). Rank 1 is by insertion order (engine pairs before ES), not by max score, so a lower-scoring structural pair can outrank a higher ES neighbour, and vice versa.
- `src/codemie/service/marketplace_management/validator/similarity.py:151` `score_pair` — structural verdict: CRITICAL if `combined >= thresholds.critical` or exact name; OPTIONAL if `>= thresholds.optional` (both inclusive, `>=`); clone-edge pin to 1.0 only when already >= critical. Backend severity is correct at boundaries.
- `_cleanup_row` (router :936) returns `top_similar` (includes `severity`, `reason`, `combined`) for the Cleanup table; no verdict boolean there.
- Thresholds: `src/codemie/configs/marketplace_management.py:63-65` defaults critical 0.70, optional 0.55, report 0.40 (matches the ticket's displayed values); overridable via customer config `marketplaceSimilarity` (criticalThreshold/optionalThreshold/reportThreshold, :253-258). `validator/config.py:643-654` has separate in-code fallback defaults 0.92/0.80/0.55 (different values; a possible source of threshold disagreement if that path is used).
- UI: no frontend code in this repo (Glob for marketplace tsx/ts/vue found none). The badge/threshold text rendering is in another repo (not accessible here); backend does compute the pass/fail boolean (`similarity_failed`), and the UI likely maps it to PASSED/FAILED and shows thresholds from config endpoints.

### Architecture and Layers Affected
Router (FastAPI response mapping) -> read repository (raw SQL) -> persistence/service (`audit_service`) -> validator engine (`similarity.py`, `config.py`) -> config layer.

### Integration Points
- ES kNN (`es_similarity.py`) feeds `purpose_neighbors` -> `_neighbour_row`.
- Customer config (`DynamicConfigService`) -> `get_marketplace_management_config`.
- Cleanup list endpoint (~router :902-932) and review detail (~:2217-2270) both use `top_similarity_for`.

### Patterns and Conventions
Raw-SQL read repo returning dicts; router-level helper functions; Pydantic response models (`SimilarPair` imported from rest_api models).

---

## 3. Documentation Findings

### Guides and Architecture Docs
`.ai-run/guides/` exists (API, testing, error handling per AGENTS.md); not individually read beyond index. `docs/marketplace-audit-20260820/CHANGE-BRAINSTORM.md` referenced in similarity.py docstring (decision D3b).

### Architectural Decisions
Docstring of `_similarity_failed` and `similarity.py` record: ES vector matches carry no severity (ES `_score` is (1+cos)/2, cosine rescale/threshold recalibration deferred — F-28/F-71). `tests/.../test_es_score_is_a_cosine.py` covers the ES score semantics.

### Derived Conventions
Thresholds inclusive (`>=`); severity persisted as string on `mm_audit_similarity`.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/marketplace_management/test_similarity_config.py`, `test_es_score_is_a_cosine.py`, `tests/codemie/service/test_marketplace_threshold_consumption.py` — config and threshold consumption.
- `tests/codemie/rest_api/routers/test_marketplace_management_router.py` — has a fake `top_similarity_for` (:339) but only one reference to similarity_failed/top_similar; `_similarity_failed` has no direct boundary tests.

### Testing Framework and Patterns
pytest, `@patch(f"{_MM_CFG_MOD}.get_marketplace_management_config")` for config; fake audit-read class in the router test.

### Coverage Gaps
`_similarity_failed` boundary cases (below/at/above optional and critical), es_knn reason, deleted match, matched_flagged rule; ES neighbour ranking vs structural.

---

## 5. Configuration and Environment

### Environment Variables
None identified specific to this.

### Configuration Files
`src/codemie/configs/marketplace_management.py` (defaults + DB overrides), `validator/config.py` (`SimilarityConfig`, validate()), customer config key `marketplaceSimilarity`.

### Feature Flags and Deployment Concerns
No flags. Thresholds are runtime-editable, so "effective" threshold = DB override over default.

---

## 6. Risk Indicators

- Likely cause (inference from code, unverified against the reporter's data): the 86% match is an ES row (`reason="es_knn"`, severity None) or a case-4 exclusion, so `_similarity_failed` returns False while the UI displays score and thresholds. A reproduction on the real data is needed to confirm which branch.
- Product ambiguity: ES cosine/(1+cos)/2 score semantics vs structural thresholds (F-28); treating ES matches as Critical against 0.70 may produce many new failures. Speculative: a decision is needed on whether ES rows get a severity or the UI should not display Critical thresholds against ES scores.
- Case 4 (matched side already flagged) deliberately yields PASSED at high score; the UI must explain or the badge looks contradictory (AC2).
- Rank-1 selection is by insertion order, not by max score or severity.
- Two threshold default sets (0.70/0.55 vs 0.92/0.80 in validator/config.py) — verify which feeds the read path.
- Frontend repo not available; badge mapping can't be verified or changed here.
- Speculative: the fix may require adding a severity/verdict field to the API response so the UI doesn't recompute.

---

## 7. Summary for Complexity Assessment

Layers: FastAPI router mapping (`_similarity_failed`, response model), raw-SQL read repository, and potentially the persistence of ES neighbour rows (`audit_service._neighbour_row`). The core verdict logic is one ~12-line helper in `marketplace_management.py`; the structural scorer is already boundary-correct and inclusive. Change surface is probably 1-3 backend files plus tests, with a possible cross-repo UI change.

Novelty is low, but the semantic question (how ES cosine matches and the "weaker side goes" rule relate to the Critical threshold) is a product decision recorded only in docstrings. The root cause is a probable inference; reproduction is needed.

Test posture: config tests exist; `_similarity_failed` has no dedicated tests, so AC3 needs new parametrized boundary tests (below/at/above optional and critical) using the router test's config-patch pattern.

---

## 8. External References

None named by the task. (The UI repo was mentioned but no path was given; not found in this repo.)
