# EPMCDME-18122 Confluence KB per-leg rank fusion Implementation Plan

**Goal:** Confluence search puts a long-page or heading match in `top_k` by fusing the two legs by per-leg rank, collapsing the text leg per page and adding a text-leg guard. Spec: `spec.md` (approved). Research: `technical-analysis.md`.

**Conventions:** Commit per task using the repository's existing convention, with an `EPMCDME-18122` reference. Apache license header on every new Python file. Tests mirror `src/` under `tests/codemie/service/search_and_rerank/`. Existing test files stay unchanged; new tests go in new files. Run the narrowest scope: `poetry run pytest tests/codemie/service/search_and_rerank/<file> -q`. Tests use fixed scores and no ES. Read each leg entry by index (`[0]` doc, `[1]` score, `[2]` id), never by tuple unpacking, because fixtures use lists.

Plan note (premise check): the assignee measured the root cause and the live run is dev work after implementation, so nothing here re-measures it. The lenient-only pin test in Task 4 is what keeps the premise settled.

## Task 1: Extract shared routed-sort and dedup in rrf.py

**Files:** `src/codemie/service/search_and_rerank/rrf.py`; new `tests/codemie/service/search_and_rerank/test_rrf_helpers.py`.
**Test-first:** yes — importing module-level `filter_duplicates(results, source_field, chunk_field)` and `sort_routed_docs(docs, source_field, chunk_field)` fails today; the tests pin dedup by source+chunk (id fallback when chunk is None) and the sort by (source, `page`, chunk).

- [ ] Move the bodies of `_filter_duplicates` (rrf.py:95-121) and the inline routed sort (rrf.py:55-62) into those two module-level functions. `RRF._filter_duplicates` and `RRF.execute` delegate to them. Add one docstring line on `RRF`: the default path is seeded with the raw ES score. `test_rrf.py` must pass unchanged.

## Task 2: LegRRF core (routed split, dedup, collapse, per-leg rank)

**Files:** `src/codemie/service/search_and_rerank/rrf.py`; new `tests/codemie/service/search_and_rerank/test_leg_rrf.py`.
**Test-first:** yes — `LegRRF` does not exist. Tests: a text-leg target with raw score 0.17 beats vector-only filler at 0.9 once ranks are per leg; ties go to first appearance; a chunk in both legs sums two terms; routed hits are removed from both legs before ranking and returned first, sorted, unbounded; a chunk repeated with the same source and chunk number but a different `_id` counts once against `per_page_chunks`; at most `per_page_chunks` chunks per page, `top_page_chunks` for the best-ranked page; a routed page does not take the best-page slot; empty text leg; input lists are not mutated.

- [ ] New standalone class (not a subclass of `RRF`) `LegRRF(knn, text, doc_paths, top_k, exact_match_field, source_field, chunk_field, per_page_chunks, top_page_chunks, guard_pages=0, guard_min_ratio=0.0)` with `execute() -> list[Document]`, reusing `RRF.MAGIC_NUMBER` and the Task 1 functions. Order inside `execute`: split routed hits out of both legs, dedup and collapse the non-routed text leg in raw-score order, rank each leg 0-based by raw score, score = sum of 1/(60+rank), return routed + `ranked[:top_k]` deduped. Guard is added in Task 3; defaults leave it off.

## Task 3: Text-leg guard in LegRRF

**Files:** `src/codemie/service/search_and_rerank/rrf.py`; `tests/codemie/service/search_and_rerank/test_leg_rrf.py`.
**Test-first:** yes — tests fail because the guard is off. Cases: a strong text-only hit with heavy leg overlap stays in the top 10 only with the guard; guard hits are counted inside `top_k` and placed after routed pages and before fused hits; distinct pages count toward the budget; G = `min(guard_pages, top_k // 3)` gives 0, 0, 1, 3 at `top_k` 1, 2, 3, 10; the floor is `guard_min_ratio` times the best raw score of the non-routed text leg, so a page whose only text hit is a weak lenient hit gets no slot; a routed page scoring about 13.5 beside a target at about 0.16 does not remove the target's slot; no padding when candidates are fewer; mixed query (one non-routed body-phrase hit plus a lenient-only target) records the outcome in the test docstring for the live ratio choice.

- [ ] Implement as step 4 of the spec pipeline: the best chunk of each of the first G distinct pages of the collapsed non-routed text leg goes first in the non-routed slice, then the remaining slots fill from the fused ranking without the guard chunks.

## Task 4: `_fuse` hook default in kb.py and default-mode regression pins

**Files:** `src/codemie/service/search_and_rerank/kb.py:144-148`; new `tests/codemie/service/search_and_rerank/test_kb_fuse.py`.
**Test-first:** no — a refactor that must keep today's behaviour. The characterization tests (written first, passing before and after) pin: `execute` calls `_text_search(doc_paths)` once and `kb.RRF` once with the flat list `[knn..., text...]` and the same kwargs as `test_kb.py:240-283`; Marketplace and base KB results equal today's for the same inputs; `code.py` and `tool.py` still call their own `RRF`; only `SearchAndRerankConfluence` defines `_fuse` (check `"_fuse" in vars(cls)` over the KB subclasses).

- [ ] Add a protected `_fuse(self, knn_results, text_results, doc_paths) -> list[Document]` whose body is today's `extend` then `self._rrf_fusion(...)`, and make `execute` call it. Do not rename `_rrf_fusion`; the span `rrf_fusion` stays on it.

## Task 5: Confluence override, constants and fusion tests

**Files:** `src/codemie/service/search_and_rerank/confluence.py`; new `tests/codemie/service/search_and_rerank/test_confluence_fusion.py`.
**Test-first:** yes — `SearchAndRerankConfluence._fuse` does not exist, so the filler page wins. Tests (fixed scores, using the real `LegRRF`): AC1 long-page title query (text 0.17, 30 filler chunks in the vector leg); AC2 label; AC3 heading on a short page; AC4 short page by plain title and plain label, in both modes; lenient pin (the text leg holds the target only via the lenient clause, and the test fails if `_extra_text_clauses` loses its `or` clause); crowding with 5, 10 and 25 filler chunks and 1 and 2 filler pages asserting the target in `top_k` (the 3 and 4 page case is not asserted); pages of exactly 20 and 21 chunks; routed pages first and not displaced; the vector list is not mutated; one `rrf_fusion` span per path (patch the module-level `observe` wrapper).

- [ ] Add `ClassVar`s `PER_PAGE_CHUNKS=2`, `TOP_PAGE_CHUNKS=5`, `GUARD_PAGES=3`, `GUARD_MIN_RATIO`. `GUARD_MIN_RATIO` started at 0.1 as a provisional value; the assignee measured and set it to 0.02 (see the MR description, !5028). Comment its coupling to `LENIENT_FACTOR` and the boosts. Override `_fuse` to call a new `@observe(name="rrf_fusion")` method (import `observe` from `kb`) that builds `LegRRF` from the ClassVars and the `self.*_field` attributes. Comment on `LENIENT_FACTOR` and on `_fuse` that fusion depends on the lenient hit existing. Do not change boosts, `_extra_text_clauses`, `top_k` or routing.

## Task 6: Align the 9553 docs and write MR notes

**Files:** `docs/superpowers/tasks/2026-11-24-epmcdme-9553-confluence-data-source-missed-search/spec.md`, `.../plan.md`; the MR description (!5028).
**Test-first:** no — documentation only.

- [ ] 9553 `spec.md`: line 30 gets 0.6/0.6/0.3 and the lenient `or` clause at 0.25 per field; line 71 gets title 0.6, tags 0.6, header 0.3 (the header boost is 0.15 after Task 7); line 47 and line 70 get wording only (an `and` plus a lenient `or` clause per field; no values added). Lines 59 and 72 get "superseded by EPMCDME-18122 for Confluence" and are not rewritten. Line 81 is not edited.
- [ ] 9553 `plan.md`: line 28 gets the values and the lenient clause; lines 30-36 get wording only (clause shape); line 50 is not edited.
- [ ] The MR description with the spec's "MR notes (required)": QA's three strict-xfail tests (codemie-test-harness PR #173) will XPASS-fail by design; the lenient clause is load-bearing; the supported bound is 2 other pages (the ticket's "two or more filler pages" is partly met) and the collapse trade-off; follow-up (a) is open with the PO; page authors can influence ranking through title and labels; record the chosen `GUARD_MIN_RATIO` and the live measurements once the assignee has them.

## Task 7: Put every heading of a window in `metadata.header` (part 2)

**Files:** `src/codemie/datasource/confluence_datasource_processor.py` (`join_docs_window`); `tests/codemie/datasource/test_confluence_datasource_processor.py`; `CHANGELOG.md`.
**Test-first:** yes — an intro paragraph followed by `## X` gives one chunk with `header == "X"`; today it gives `header == ""`. A window of three headed sections gives `header == "First Second Third"`.

- [ ] `join_docs_window`: `header` is the distinct non-empty headings of the window's sections, in order, joined by a space (`" ".join(dict.fromkeys(...))`). Keep the metadata copy and the `Header N` filtering as they are; `reference` and `instructions` still come from the first section. `HEADER_BOOST` goes from 0.3 to 0.15 in `confluence.py`, and the boost pins in `test_confluence.py` and `test_confluence_fusion.py` follow.
- [ ] Tests: intro then `## X`; a window gives all its headings in order; empty values are skipped; a repeated heading is listed once; a short page is found by its second heading; a page with no headings gives `header == ""`.
- [ ] Existing pinned values: `test_join_markdown_by_chunks` and `test_parse_with_window_joining` assert full metadata equality, so `test_join_markdown_by_chunks` gains `header: ""` where no section has one. No assertion is loosened. `test_split_documents` compares only listed keys and is unchanged.
- [ ] `CHANGELOG.md` under `[Unreleased]`: an EPMCDME-18122 entry that says existing Confluence data sources need a full reindex for the heading case.
- [ ] Leave alone: `rrf.py`, `kb.py`, `git_faq_datasource_processor.py`.

## Negative-constraint pass

- No change to boosts, lenient factor, routing limit (kb.py:226), `top_k`, summary format, indexing, API: no task edits them; Task 5 only adds ClassVars and `_fuse`.
- No change to `RRF` behaviour: Task 1 delegates only, `test_rrf.py` untouched; Task 4 pins the default path.
- Base KB, Marketplace, code, tool unchanged: Task 4 regression pins.
- No `minimum_should_match`: Task 5 comment only.
- Vector list not mutated on the Confluence path: Tasks 2 and 5 tests.
- Guard not padded and not above `top_k`: Task 3.
- 9553 line 81 and `plan.md:50` untouched: Task 6.
- No new settings, flags or migrations: none planned.
