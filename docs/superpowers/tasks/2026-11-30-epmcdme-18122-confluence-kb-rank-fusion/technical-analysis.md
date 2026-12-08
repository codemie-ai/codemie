# Technical Research

> **Superseded in parts (2026-11-30).** This analysis was written before the design settled. Where it differs, `spec.md` and the code win: `LegRRF` is a standalone class, not `LegRRF(RRF)`; the guard is the "text-leg guard", not an "exact-match guard", and its floor comes from the non-routed text leg; the supported bound is 2 other pages (not "roughly 3"); and indexing does change (part 2: `join_docs_window` stores `header` as all distinct non-empty headings of the window joined by a space, and `HEADER_BOOST` is 0.15). Line numbers below are from the start of the run and have shifted.

**Task**: confluence kb search rrf fusion (EPMCDME-18122)
**Generated**: 2026-11-30
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-18122 — Confluence KB search: long page or header match missing from top_k results (Bug, Major).
Ticket: search over a Confluence data source (knowledge_base_confluence) does not return the target page in the first top_k results when (1) a query by title or label of a page with >20 chunks, (2) a query by a heading of a short page; the query has extra words, e.g. "<token> quarterly plan document". Remaining gap in AC-3 of EPMCDME-9553 ("a query by title, header or label with extra words finds the page within the first top_k results, including a page of more than 20 chunks"). Preconditions: short page with unique title/label/heading tokens; page of >20 chunks with unique title and label tokens; filler page of 30+ chunks whose text contains "quarterly plan document"; no token in any page text. Actual: only filler page comes back (10 of 45 parts). Works: short pages by title or label; search after full reindex.
Ticket ACs: 1 title-token query on >20-chunk page returns page URL within top_k; 2 same for label; 3 heading-token query on short page; 4 short pages still found by title/label; 5 search after full reindex still works; 6 triage records decision on code weights (0.6/0.6/0.3) vs AC-3 wording/spec weights (1.0/1.0/0.5).

HANDOFF (assignee decisions; ticket not updated):
- Scope: Confluence search only, backend repo codemie.
- Keep code weights 0.6/0.6/0.3, lenient factor 0.25 and the AC-3 wording. The 9553 spec weights 1.0/1.0/0.5 are stale (commit a2a59f60f3 lowered them on purpose). Align the 9553 spec doc with the code in the same MR.
- Root cause MEASURED; do not re-measure first. rrf.py:82-83 seeds each chunk with its raw _score, so a text score ~0.17 loses to a vector score ~0.9. The text leg itself returns the target page (it fills the top of that leg). Second cause: ranking unit is the chunk; title, tags, header repeat on every chunk.
- Fix = per-leg rank-based fusion + page-level collapse of the text leg + exact-match guard, Confluence only.
- No change to boosts, routing, the 20-chunk cap (kb.py:226), summary format, indexing or the API.
- Follow-ups NOT ticketed (PO decides): (a) widen rank-based fusion to base KB, Marketplace, code search, toolkit lookup; (b) flip QA's three strict-xfail tests (codemie-test-harness PR #173) — they will XPASS-fail by design once this lands. Say so in the MR description.
LENIENT CLAUSE (confluence.py:30, `or` match at x0.25 on title/tags/header): the fix depends on it; for the ticket's three queries the strict `and` clauses return NO hits (extra words kill them); only the lenient clause gives the target page a text hit. Removing it later would leave rank-based fusion with nothing to rank — say in MR notes. It is also the new risk: raw-score merge hides its noise; rank-only gives those hits real weight. On one descriptive query ("how to read the reference manual") rank-only brought in 2 more chunks of a page through lenient hits only; relevance not judged. Do not change the factor or add minimum_should_match; list as an option if comparison shows noise.
DESIGN: (1) Keep RRF unchanged; add separate class LegRRF(RRF) reusing _filter_duplicates and the routed-pages sort; one docstring line in RRF saying default path is raw-score seeded. (2) Protected hook SearchAndRerankKB._fuse(knn, text, ...) whose default does today's extend + _rrf_fusion; only SearchAndRerankConfluence overrides it and owns the constants; base KB, Marketplace, code.py, tool.py unchanged; do not reuse the in-place extend at kb.py:145; keep the vector list unmutated. (3) Text-leg collapse: walk leg in raw-score order, at most PER_PAGE_CHUNKS=2 chunks per page; best-ranked page up to TOP_PAGE_CHUNKS=5; ClassVars. (4) Ranking: 0-based rank per leg, routed hits removed before ranking, score = sum 1/(60+rank) over legs; raw scores order only within a leg; ties by first appearance. (5) Exact-match guard: best chunk of each of first GUARD_PAGES=3 distinct pages of the collapsed text leg goes first, counted inside top_k; candidate must score >= GUARD_MIN_RATIO (to be measured) of text leg best; no padding; routed pages stay first and unbounded; drop guard if it never changes top 10. (6) Supported bound: target found while among roughly top 3 pages of text leg; not guaranteed with 4+ other pages outranking it.
(Review/replay findings, TESTS list, HOW TO TEST and OPEN RISKS as in the handoff; not repeated here.)

---

## 2. Codebase Findings

### Existing Implementations

**Purpose: fuse the vector leg and text leg into the final top_k (what exists today).**

- `src/codemie/service/search_and_rerank/rrf.py:19` `class RRF`, `MAGIC_NUMBER = 60`; `__init__(self, search_results: list[tuple], doc_paths, top_k, exact_match_field, source_field, chunk_field)`; `execute() -> List[Document]`.
  - `_preprocess_documents` (rrf.py:68-85; merged sort at :75, loop at :77, seed at :82, rank term at :83): sorts the concatenated list `(Document, score, _id)` by raw score descending, **both legs together**. For `rank, (doc, _score, _id)` in that order (0-based): if `doc.metadata[exact_match_field] in doc_paths` it goes to `exact_path_match_docs[_id]` and `continue`s (but the position still consumed a `rank`); else `fused_scores.setdefault(_id, [_score, doc])` then `fused_scores[_id][0] += 1/(rank + 60)`. So a chunk is seeded with its **raw ES score** plus a rank term of at most 1/60 = 0.0167. A chunk in both legs (same `_id`) is seeded once (first = higher-scored occurrence) and gets two rank terms. The rank is the position in the merged, score-sorted list, not a per-leg rank. This is the measured root cause (rrf.py:82-83): vector scores (~0.9, cosine-normalised) dominate BM25 (~0.17 with boosts), so rank is nearly irrelevant.
  - `_rank_documents`: sort by fused score desc.
  - `_filter_duplicates(results: dict) -> list`: accepts `{id: (score, doc)}` or `{id: doc}`; key `f"{source}-{chunk}"` when chunk is not None else `f"{source}-id:{doc_id}"`; keeps first. Reusable by a subclass as-is.
  - `execute` (rrf.py:46-66): `exact_path_match_docs` deduped (:53), sorted at :56-63 by `(source_field, "page", chunk_field)`, returned **before** `reranked_results[:top_k]`. So routed pages are not counted in top_k and are unbounded: result length can exceed top_k (test_rrf.py `test_exact_match_handling` pins 3 results for top_k=2).
  - Docstring has no note on raw-score seeding yet (design adds one line).
- `src/codemie/service/search_and_rerank/kb.py`
  - `class SearchAndRerankKB(SearchAndRerankBase)` is a `@dataclass` (kb.py:57-82): fields `query, kb_index, llm_model, top_k, request_id, routing_config`. ClassVars at 85-90: `DEFAULT_SEARCH_SIZE=100`, `KNN_CANDIDATES_MULTIPLIER=3`, `MAX_CHUNKS_FOR_SINGLE_DOCUMENT=20`, `ROUTING_FIELD_NAME_DEFAULT="summary"`. `__post_init__` sets `index_name`, `exact_match_field/source_field/source_chunk_file` = `'source','source','chunk_num'` (`_get_meta_search_fields`, kb.py:109-117).
  - `execute(routing_field_name=None) -> tuple[list[Document], list[str]]` (kb.py:119-148): `search_results = self._knn_vector_search()` (inside `spend_origin(SEARCH_EMBEDDING)`), `doc_paths = self._get_llm_sources(...)`, **`search_results.extend(self._text_search(doc_paths))` at kb.py:145 (mutates the vector list)**, `return self._rrf_fusion(search_results, doc_paths), doc_paths`.
  - `@observe(name="rrf_fusion") _rrf_fusion(self, search_results, doc_paths) -> list[Document]` (kb.py:150-160): `RRF(search_results, doc_paths=doc_paths, top_k=self.top_k, exact_match_field=self.exact_match_field, source_field=self.source_field, chunk_field=self.source_chunk_file).execute()`. `RRF` is imported into the kb module namespace (kb.py:33), which tests patch.
  - KNN leg (`_knn_vector_search`, kb.py:349-398): `knn_top_k = top_k*3` (30 at top_k=10), `num_candidates = min(3*knn_top_k, 10_000)`, size `knn_top_k`; errors return `[]`. Text leg (`_text_search(doc_paths)`, kb.py:300-347): `bool.should` = `match_phrase` on `text`, `metadata.source` (exact_match_field and source_field are both `source`, so two identical clauses), then `_extra_text_clauses()` (kb.py:296-298, base returns `[]`), then one `match_phrase metadata.source` per routed path; `minimum_should_match 1`, `size=DEFAULT_SEARCH_SIZE` (100); errors return `[]`. Both legs go through `es_response_to_document` (base.py:57) -> `(Document(page_content=text, metadata), hit["_score"], hit["_id"])`.
  - Routing: `_get_llm_sources` -> `_fetch_unique_sources` terms agg on `metadata.source.keyword` (size 1000); `source_chunk_totals[key] = doc_count` for every source; **only sources with `doc_count <= MAX_CHUNKS_FOR_SINGLE_DOCUMENT` (kb.py:226, `<=`) are offered to the LLM**; `_llm_routing` returns `[]` on any error. Routed paths feed both the text-leg path clauses and RRF `doc_paths`.
- `src/codemie/service/search_and_rerank/confluence.py:20` `class SearchAndRerankConfluence(SearchAndRerankKB)` (not re-decorated with `@dataclass`; inherits `__init__`). ClassVars `TITLE_BOOST=0.6`, `TAGS_BOOST=0.6`, `HEADER_BOOST=0.3`, `LENIENT_FACTOR=0.25` (confluence.py:24-30). `_extra_text_clauses` (confluence.py:32-43) emits, for title, tags, header, in that order, two `match` clauses on `metadata.<field>`: `operator "and"` at `boost*1.0`, then `operator "or"` at `boost*0.25` (the lenient clause), i.e. 6 clauses. No override of `_rrf_fusion`/`execute` today. Selected by `search_kb.py:57-61` `_search_class_for("knowledge_base_confluence")`.
- `src/codemie/service/search_and_rerank/marketplace.py:28` `SearchAndRerankMarketplace(SearchAndRerankKB)` (`@dataclass`): `MAX_CHUNKS_FOR_SINGLE_DOCUMENT=10_000`, `DEDUP_OVERFETCH_FACTOR=3`; `execute` temporarily sets `top_k*3`, calls `super().execute`, then `_best_chunk_per_assistant`, popularity sort. Inherits kb.py:145 extend and `_rrf_fusion` unchanged.
- `src/codemie/service/search_and_rerank/code.py:26` `SearchAndRerankCode(SearchAndRerankBase)`, not a KB subclass; own `execute` (code.py:78-97: knn list, `.extend(self._text_search(...))`, `_rrf_fusion(search_results)`) and own `@observe _rrf_fusion` (code.py:99-109) -> `RRF(..., doc_paths=self.file_path, exact_match_field='file_path', source_field='source', chunk_field='chunk_num')`.
- `src/codemie/service/search_and_rerank/tool.py` `SearchAndRerankTool` (not a KB subclass): `all_results = knn_results + text_results` (new list, tool.py:~104), own `@observe _rrf_fusion` (tool.py:116-125) -> `RRF(search_results=..., doc_paths=[], exact_match_field='name', source_field='toolkit', chunk_field='name')`.
- Callers: `src/codemie/agents/tools/kb/search_kb.py:~185-205` constructs the class with `top_k=10` (hard-coded, TODO), calls `search.execute()`, reads `source_chunk_totals` and `MAX_CHUNKS_FOR_SINGLE_DOCUMENT` via `getattr`; `format_response` accepts either a list or the `(docs, doc_paths)` tuple and prints a per-source coverage line from `source_chunk_totals`.

**Purpose: make title/label/header searchable (what already serves it).** Indexing: `src/codemie/datasource/confluence_datasource_processor.py` `_assign_chunk_title_and_header` (title and `header` per chunk, header `""` when none), tags/summary propagation at lines ~269-277 from `src/codemie/datasource/confluence_tags.py:37` `build_tags_and_summary` (stored as chunk `metadata.tags` list and `metadata.summary`). `chunk_num` assigned by `base_datasource_processor.py:663-718` (`_next_chunk_num`). Page identity for collapse is `metadata.source` (page URL), which equals `source_field` in the KB classes. `tags` exists only on indexes reindexed after 9553.

**Other touched code**: `docs/superpowers/tasks/2026-11-24-epmcdme-9553-confluence-data-source-missed-search/spec.md` (git-tracked) is the spec to align; stale values at line 30 ("title 1.0, tags 1.0, header 0.5"), line 47 AC4, lines 71-72 (Decisions: "Header clause boost 0.5, title and tags 1.0"), line 81 (Risks) and plan.md:28. Also states "no change to RRF fusion logic" (Non-goals) and omits the lenient clause. The code and `mr-body.md:9,16` already describe 0.6/0.6/0.3 with lenient x0.25; `a2a59f60f3` (EPMCDME-9553: "Match extra query words and keep all labels searchable") changed confluence.py, confluence_tags.py and tests, but did not touch the spec.

### Decisions Already in the Code

- Routed ("exact path match") hits bypass fusion and are returned first, unbounded, sorted by source/page/chunk_num (rrf.py `execute`). Routing is a retrieval path of its own, limited to sources of <= 20 chunks (kb.py:226).
- Duplicate identity is source + chunk number, falling back to ES `_id` (rrf.py `_filter_duplicates`, EPMCDME-12768); reuse as-is.
- Raw ES scores are summed with a rank term (rrf.py:82-83); not recorded anywhere as a decision. Alternative (per-leg rank only) is standard RRF per the cited paper; reason for raw seeding: "none found".
- Metadata boosts deliberately below the body-text clause (implicit 1.0), with the comment at confluence.py:21-22; header lowest "because per chunk"; lenient clause is a quarter of the strict one (confluence.py:27-29). test_confluence.py pins 0.6/0.6/0.3 and x0.25 and "all boosts < 1.0".
- Hook pattern for subclass-specific behaviour: `_extra_text_clauses()` in kb.py:296 (base returns `[]`, overridden only by Confluence). A `_fuse` hook follows the same convention. Subclasses of the dataclass keep ClassVar constants for tunables (Confluence, Marketplace).
- Each search class has its own `@observe(name="rrf_fusion")` wrapper method named `_rrf_fusion`; observability spans are on the wrapper, not on RRF.
- Data stored for another direction: `tags`/`title` are page-level but copied onto every chunk, so a chunk-level ranking multiplies a page's metadata hit by its chunk count (the 9553 spec recorded this as accepted "crowding", spec.md:72). A page-level view must be derived at query time from `metadata.source`.
- Results may exceed `top_k` when routed hits exist (return = routed + `[:top_k]`). A guard "counted inside top_k" is therefore counted within the `reranked[:top_k]` part only.

### Task Statements Checked Against the Code

- "rrf.py:82-83 seeds each chunk with its raw `_score`": **holds** (`fused_scores.setdefault(_id, [_score, doc])` then `+= 1/(rank+60)`; confirmed at rrf.py:82-83).
- "kb.py:145 extend mutates the vector list": **holds** (`search_results.extend(...)` on the list returned by `_knn_vector_search`). Code (code.py:92) does the same; tool.py builds a new list.
- "20-chunk cap at kb.py:226": **holds** (`chunks_count <= self.MAX_CHUNKS_FOR_SINGLE_DOCUMENT`; 20 routable, 21 not).
- "lenient clause confluence.py:30": **partly off**: `LENIENT_FACTOR` is defined at confluence.py:30; the `or` clause is built by the loop at confluence.py:35.
- "Only Confluence overrides `_fuse`; base KB, Marketplace, code.py and tool.py unchanged": **holds as designed**. Marketplace inherits `execute` (calls `super().execute`), so a default `_fuse` that equals today's extend + `_rrf_fusion` keeps it identical. Code and Tool do not inherit from `SearchAndRerankKB`, so they cannot be affected by the hook; they use `RRF` directly.
- "Keep RRF unchanged": **holds** for the algorithm; but `_filter_duplicates` and sorting live in `execute`, so `LegRRF` must override `execute` or `_preprocess_documents`/`_rank_documents` (the sort in `execute` is inline, not a method; reusing "the routed-pages sort" means copying or extracting it, an edit to rrf.py).
- "Keep weights 0.6/0.6/0.3, spec 1.0/1.0/0.5 stale": **holds** (spec.md:30,47,71 say 1.0/1.0/0.5; code/tests/mr-body say 0.6/0.6/0.3; AC6 of the ticket).
- "existing tests unchanged: test_kb call pins": **keeps a mechanism in place**: `test_execute_full_flow` (test_kb.py:240-283) patches `kb.RRF` and asserts `rrf_mock.assert_called_once_with([knn_doc, text_doc], doc_paths=['test_source'], top_k=10, exact_match_field='source', source_field='source', chunk_field='chunk_num')`; `_knn_vector_search`/`_text_search` are patched to return **bare Documents, not tuples**. A default `_fuse` must therefore pass a list equal to `knn + text` (not a copy transformed into tuples) to `_rrf_fusion`, and `execute` must still call `_text_search(doc_paths)` once and `_get_llm_sources`. `test_rrf_fusion_*` (test_kb.py:920-960) pin `_rrf_fusion(search_results, doc_paths)` signature and the `RRF(...)` kwargs. Do not rename `_rrf_fusion`.
- "Labels exist only after reindex; title/heading cases work without one": **holds** for code (tags from 9553 processor); the test_confluence_es_integration label test self-skips when the mapping has no `tags` (test_confluence_es_integration.py:79-87).
- "Text leg returns the target page; strict clauses return nothing with extra words": **unverified** here (ES behaviour measured by the assignee; code shows the `and` clauses require all query words in the field and the `or` clauses are the only ones tolerating extra words).
- "Rank-only behaviour/replay numbers, 72-chunk index": **unverified** (outside the repository; `/tmp/probe` not inspected; handoff says do not re-measure).
- 9553 spec says "No change to RRF fusion logic" (spec.md Non-goals): scoped to 9553; this ticket changes fusion for Confluence only via a new class.

### Consumers of Changed Contracts

- `SearchAndRerankKB.execute` return shape `(docs, doc_paths)` and `_rrf_fusion(search_results, doc_paths)`: consumers `search_kb.py` (~line 201), `SearchAndRerankMarketplace.execute` (`results, _ = super().execute(...)`), tests in test_kb.py, test_marketplace.py. A new `_fuse(knn, text, doc_paths)` hook is internal.
- `RRF` constructor and `execute`: consumers kb.py:153, code.py:102, tool.py:119; tests patch `codemie.service.search_and_rerank.{kb,code,tool}.RRF`. Any edit to `RRF` internals is visible to all four; test_rrf.py (275 lines) pins `_preprocess_documents()` returning `(exact, fused_scores)` with `fused_scores[_id][0]` and the dedup/exact-match behaviour. Extracting the routed-pages sort from `execute` must not change any of these.
- `format_response` / coverage lines in search_kb.py depend on the result `Document.metadata["source"]` and `source_chunk_totals`: collapse of text-leg chunks changes which chunks of a long page reach the coverage count (e.g. 2-5 chunks of a >20-chunk page instead of up to 10); the coverage notice (`INCOMPLETE_NOTICE`) is generated from `source_chunk_totals`, which is unaffected.
- Observability: `@observe(name="rrf_fusion")` span exists on `_rrf_fusion`; a new Confluence `_fuse` path using `LegRRF` should keep a span of the same name (Langfuse dashboards; not verified).
- QA tests outside this repo (codemie-test-harness PR #173, three strict-xfail tests): consumers of the behaviour; not inspectable from here.

### Architecture and Layers Affected

Service layer only: `service/search_and_rerank/` (rrf.py, kb.py, confluence.py). Entry point `agents/tools/kb/search_kb.py` (unchanged). No REST, repository, migration, indexing or SDK surface. Docs layer: 9553 spec/plan.

### Integration Points

Elasticsearch via `ElasticSearchClient` (`SearchAndRerankBase.es`); LLM source routing (`KBSourcesSelectorChain`/`get_llm_by_credentials`); embeddings. No new external client.

### Patterns and Conventions

- Hook methods on `SearchAndRerankKB` overridden by subclasses with ClassVar constants (`_extra_text_clauses`, ClassVars in Confluence/Marketplace).
- `@observe(name=...)` on search steps; module-level `observe` captured at import (kb.py:38-41 NOTE: tests that switch providers must do so before import).
- Apache license header required on every Python file (`make license-check`); Ruff via `make ruff` (`.ai-run/guides/quality-gates.md`); standards in `.ai-run/guides/standards/code-quality.md`.
- Conventional naming `Mock via mocker.patch('codemie.service.search_and_rerank.SearchAndRerankBase.es', new_callable=mocker.PropertyMock)` for ES.

---

## 3. Documentation Findings

### Guides and Architecture Docs

`.ai-run/guides/` present. Relevant: `architecture/layered-architecture.md`, `architecture/service-layer-patterns.md`, `data/elasticsearch-integration.md`, `testing/testing-patterns.md` (place tests mirroring `src/` under `tests/codemie/...`, run the narrowest scope, state exact command, mock provider boundaries), `testing/testing-service-patterns.md`, `standards/code-quality.md`, `quality-gates.md` (make ruff, license-check, test), `testing/local-verification.md` (harness sanity/live API checks before an MR), `standards/git-workflow.md` (ticket-prefixed branch/commit; current branch `EPMCDME-18122_confluence-kb-rank-only-rrf`). AGENTS.md: tests and git operations only when asked; MR touching security/dependency requires `/sanity` (not triggered here).

### Architectural Decisions

No ADR on fusion. The 9553 task folder (spec.md, plan.md, technical-analysis.md, mr-body.md) is the record: spec.md:72 accepts page-level crowding; mr-body.md:16 records raw score entering fusion and the lenient clause noise as accepted.

### Derived Conventions

Ranking changes are isolated behind subclasses/hooks; shared `RRF` stays stable under 4 callers; docs for a task live in `docs/superpowers/tasks/<date>-<ticket>-<slug>/` and are committed.

---

## 4. Testing Landscape

### Existing Coverage

All under `tests/codemie/service/search_and_rerank/`:
- `test_rrf.py` (275): `TestRRF`, direct `RRF(...)` with `[Document, score, uuid]` lists (lists, not tuples) and `metadata` keys `source`, `exact_match_field`, `chunk_num`; covers basic order, dedup, exact-match first, score seeding (`_preprocess_documents`), chunk-number and legacy-id dedup.
- `test_kb.py` (1272): `TestSearchAndRerankKB` (fixtures `kb_index_mock` with `get_index_identifier`, `kb_instance` top_k=10), RRF patched at `codemie.service.search_and_rerank.kb.RRF`; `TestSearchAndRerankKBSpendOrigin`; `TestExtraTextClauses` (base unchanged, subclass clauses before doc_paths, failure log `should_clauses_count=4`).
- `test_confluence.py` (96): clause shape and boosts (0.6/0.6/0.3, lenient 0.25), `boosts < 1.0`, lenient clause with extra words, summary routing for <=20 chunks (21 excluded).
- `test_confluence_es_integration.py` (87): read-only against a real ES, skipped unless `ES_CONFLUENCE_CHECK_URL` and `ES_CONFLUENCE_CHECK_INDEX` set; queries the text leg only, not fusion.
- `test_marketplace.py` (159): dedup per assistant, popularity sort; `test_code.py` (485) `_rrf_fusion` pin at :209-230 with `code.RRF` patched; `test_search_and_rerank_tool.py` (783) patches `tool.RRF`; `test_base.py` (336).

### Testing Framework and Patterns

pytest + pytest-mock (`mocker`), `MagicMock` index info, `PropertyMock` on `SearchAndRerankBase.es`. Unit tests with fixed scores and no ES fit the existing style. Datasource tests: `tests/codemie/datasource/test_confluence_datasource_processor.py`.

### Coverage Gaps

- No test exercises `SearchAndRerankConfluence.execute()` or any fusion with real-shaped Confluence data; no end-to-end ranking test (9553 spec AC3 explicitly "not verifiable").
- No per-source-type regression test that pins today's default-mode final order (base KB, Marketplace, code, tool all mock RRF).
- No test pins that the vector list is not mutated or that Confluence is the only `_fuse` override.
- No test around chunk-count 20 vs 21 at routing for Confluence in fusion context (only `_fetch_unique_sources`).

---

## 5. Configuration and Environment

### Environment Variables

None used by the feature. Test-only: `ES_CONFLUENCE_CHECK_URL`, `ES_CONFLUENCE_CHECK_INDEX` (integration test skip switch). Live dev check (per handoff): ES `localhost:9200`, index user `admin@codemie.ai-confl-bug-test`.

### Configuration Files

No config governs search weights; all constants are class attributes (confluence.py, kb.py). `top_k=10` hard-coded at search_kb.py (~line 190).

### Feature Flags and Deployment Concerns

None found for search. No new settings, flags, migrations or deployment changes required by the stated design. `tags` mapping appears only after a full reindex (dynamic mapping).

---

## 6. Risk Indicators

- Lenient clause (confluence.py:32-43, `LENIENT_FACTOR`) is kept in place and the fix depends on it; rank-only fusion gives its noisy hits equal rank weight (noise seen on one query). See "Task Statements Checked Against the Code".
- Existing mechanism kept in place: raw-score-seeded `RRF` (rrf.py end of `_preprocess_documents`) remains the path for base KB, Marketplace, code, tool and toolkit lookup (consumers listed above); the same crowding/scale bug stays there (handoff follow-up (a)).
- `_fuse` default must reproduce kb.py:145-148 exactly, including passing the same list object content to `_rrf_fusion`; test_kb.py:240-283 pins bare `[knn_doc, text_doc]` lists and `assert_called_once_with`. Mixed list/tuple inputs: test fixtures use lists `[doc, score, id]` while ES path yields tuples, so new code must index positions `[0]/[1]/[2]` rather than unpack tuple types.
- Extracting the routed-pages sort from `RRF.execute` (inline code) touches shared rrf.py; any change risks the four consumers and test_rrf.py. Copying instead of extracting duplicates ~10 lines.
- Routed hits are unbounded and outside top_k (result may exceed 10); guard "counted inside top_k" has to be defined relative to the non-routed slice, and routed pages may already occupy the pages the guard would add.
- Routing boundary `<= 20` (kb.py:226): a 20-chunk page may be LLM-routed (first, unbounded) while a 21-chunk page is not; the ticket's long-page case is exactly the non-routed side. LLM routing errors silently return `[]`, so results differ run to run.
- Text-leg collapse limits chunks per page in the returned result (2, or 5 for the top page), changing what the agent sees of long pages and the coverage line in search_kb.py; supported bound only about 3 filler pages (handoff item 6): 4+ outranking pages still miss.
- Text leg is capped at 100 hits and the vector leg at 30 (3x top_k); ranks beyond those are unknowable; the collapse is applied after the ES size limit, so a very long filler page can fill all 100 text hits and push the target out before collapse (not measured; Speculative).
- Speculative: with lenient hits, `GUARD_MIN_RATIO` needs a measured value; too low admits noise into top 10, too high drops the target whose text score is low (~0.17 raw).
- Speculative: if both legs return the same chunk, summed leg ranks double count (intended); identical chunks across legs are keyed by `_id`, while dedup keys use source+chunk, so a ranking keyed on `_id` and a dedup on source+chunk could disagree on re-indexed duplicates.
- Stale documentation: 9553 spec.md (lines 30, 47, 71-72, 81) and plan.md:28 still list 1.0/1.0/0.5 and no lenient clause; ticket AC6 requires the decision recorded.
- Thin live evidence: numbers from one 72-chunk local index; `/tmp/probe` temporary; no automated end-to-end ES ranking test exists.
- Downstream: QA's three strict-xfail tests (codemie-test-harness PR #173) will XPASS-fail by design; MR description must say so.

---

## 7. Summary for Complexity Assessment

The change sits in the service layer of the backend only: `service/search_and_rerank/` (a new `LegRRF` in rrf.py plus at most a small extraction of the routed-pages sort, a protected `_fuse` hook in kb.py whose default is the current extend + `_rrf_fusion` at kb.py:145-148, and a Confluence override with new ClassVars), plus doc alignment in the 9553 spec/plan. No API, schema, migration, config, indexing or SDK/UI surface changes. Realistic file surface: 3 source files, 2-3 test files (new `LegRRF` tests, Confluence fusion tests, regression pins), and 2 docs.

Technical novelty is moderate: the algorithm (per-leg rank fusion, page collapse, page-level guard with score floor) is new to this codebase, but the seam pattern (subclass hook, ClassVars) is established by `_extra_text_clauses`. The shared `RRF` has four consumers (kb, code, tool; Marketplace via kb) so rrf.py edits should stay additive. Several existing tests pin exact call shapes (test_kb.py `kb.RRF` patches, `_rrf_fusion` signature) that constrain the hook's default path.

Test posture: good unit coverage of the clause builder and RRF mechanics, but nothing exercises Confluence fusion end to end, and per-source-type default-order regressions are missing. The planned tests are pure unit tests with fixed scores. Main risks are lenient-clause noise under rank-only weighting, an unmeasured guard threshold, a bounded (roughly top 3 pages) guarantee, routed hits being unbounded relative to top_k, and a thin (one 72-chunk index) measurement base.

---

## 8. External References

Handoff-named inputs, all read: `/tmp/epmcdme-18122-attachments/sdlc-story-story.md`, `sdlc-analysis-technical-analysis.md`, `sdlc-complexity-complexity-assessment.json` (resolved; earlier PO analysis, treated as possibly stale; the complexity JSON scores L/21 with technical_risk XL and says "Root cause unconfirmed" and "weights aligned to the 9553 spec", both superseded by the handoff). `/tmp/probe` (local repro index) and codemie-test-harness PR #173 were not accessed (outside this repository, temporary or remote); their content is unverified here. The plugin reference `facts.md` named in the agent prompt was not re-read for this document beyond its structure.

## Facts Added by Review

Researched for the names the spec relies on, after the analysis above was written. Read like the facts layer; where a line here contradicts one above, this one was read later.

- `ConfluenceDatasourceProcessor._propagate_metadata` — `src/codemie/datasource/confluence_datasource_processor.py:274-283` (classmethod; introduced in `afc61fa125`, tags/summary lines added by `b64a3d7207`, EPMCDME-9553)
- `tags` = `list(tags)` and `summary`, from `build_tags_and_summary(source_doc)` (`src/codemie/datasource/confluence_tags.py:37`) (:278-279)
- Other callers: none in `src`. Tests: `tests/codemie/datasource/test_confluence_datasource_processor.py:565` (`TestConfluenceTagsAndSummary._propagate`).
- `git_faq` has no `_propagate_metadata` (searched `src`, `tests`). It uses an inline `chunk.metadata.update(doc.metadata)` plus `_assign_chunk_title_and_header` in `_parse_faq_docs` (`git_faq_datasource_processor.py:239-241`).
- `ConfluenceDatasourceProcessor.join_docs_window` — `confluence_datasource_processor.py:139-152` (classmethod)
- After windowing, `BaseDatasourceProcessor._split_documents` (`src/codemie/datasource/base_datasource_processor.py:678-735`) text-splits each window. It does `chunk_metadata = document.metadata.copy()` (:719), so every text sub-chunk carries the window's `header`. Confluence's `_process_chunk` (:327-342) passes `chunk_metadata` through unchanged (no whitelist). The `chunk_num` re-apply at :726 is the base contract.
- Query-time consumers of `header`: `SearchAndRerankConfluence` (`src/codemie/service/search_and_rerank/confluence.py:50`) iterates `(("title", TITLE_BOOST), ("tags", TAGS_BOOST), ("header", HEADER_BOOST=0.3))` and builds `metadata.{field}` match clauses with boost. The class is selected for index type `"knowledge_base_confluence"` in `src/codemie/agents/tools/kb/search_kb.py:56-61` (`_search_class_for`); other types fall back to `SearchAndRerankKB`.
- `header` is not read anywhere else in `src` (grep `"header"` / `.get("header")` hits: the two processors and `confluence.py:50`; the rest are HTTP-header hits).
- `GitFaqDatasourceProcessor.join_docs_window` — `src/codemie/datasource/git_faq/git_faq_datasource_processor.py:158-168` (classmethod; added in `5a8727708d`, EPMCDME-11696; class at :42, INDEX_TYPE `FullDatasourceTypes.GIT_FAQ.value` = `"knowledge_base_git_faq"`, `src/codemie/service/constants.py:26`)
- Consumers of the Git FAQ processor (instantiation): `src/codemie/rest_api/routers/index/kb_git_faq.py:68,99`; `src/codemie/triggers/actors/datasource.py:34,408`. Trigger wiring: `triggers/bindings/cron.py:993`, `webhook.py:698`, `utils.py:77,93`.
- Tests: `tests/codemie/datasource/git_faq/test_git_faq_datasource_processor.py`. `TestParseFaqDocs` (:156 onward) covers header-in-content, metadata propagation, the deepest-header assignment (:184-197) and `header == ""` for a headerless article (:205). Tests that mention GIT_FAQ elsewhere (`test_search_kb.py:759-764`, router/trigger/export tests) do not exercise `join_docs_window`.
- Guide: `.ai-run/guides/integration/faq-git-integration.md:53` ("Split each article at Markdown H1, H2, and H3 headings while retaining header metadata"). No guide mentions `join_docs_window` or `_propagate_metadata`.
- Confluence and Git FAQ duplicate the windowing code. The comment at `git_faq_datasource_processor.py:54-56` says "mirroring ConfluenceDatasourceProcessor". It is a convention that a change in one is not automatically in the other; `git log` shows the Confluence file changed in `b64a3d7207`/EPMCDME-9553 without a matching Git FAQ change.
- Query-time boosting of `header` exists only for `knowledge_base_confluence` (`search_kb.py:56-61`); there is no per-type search class for Git FAQ.
- "`header` is its first non-empty heading": holds (`confluence_datasource_processor.py:150`).
- `header` reader: `src/codemie/service/search_and_rerank/confluence.py:50` (`metadata.header` match, boost 0.3). Still receives a string; for windows starting with an empty-header section it now gets the first non-empty heading instead of `""`.
- Tests asserting the full metadata dict: `tests/codemie/datasource/test_confluence_datasource_processor.py:171,176,264`.
