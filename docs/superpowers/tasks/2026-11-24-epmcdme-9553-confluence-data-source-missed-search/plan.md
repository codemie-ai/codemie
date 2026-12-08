# EPMCDME-9553 Confluence metadata search Implementation Plan

**Goal:** Confluence pages are found by title, header and label, and routing shows a per-page summary.
**Spec:** `spec.md` in this folder. Commit per task using the repository's existing convention (ticket ref EPMCDME-9553).
**Guides:** `.ai-run/guides/testing/testing-patterns.md`, `.ai-run/guides/data/elasticsearch-integration.md`.

## Task 1: Page-level tags and summary at indexing

**Files:** `src/codemie/datasource/confluence_datasource_processor.py`; test `tests/codemie/datasource/test_confluence_datasource_processor.py`.
**Test-first:** yes — a page doc with `metadata.labels=["release","howto"]` (the library's real shape) must yield `tags == ["release","howto"]`, `summary == "Title. Tags: release, howto"` on every chunk and no `labels` key; a no-label page yields "Title."; a second test fails unless `_initialize_confluence_loader` (~l.376-422, next to `keep_newlines` at l.418) sets `loader.include_labels = True`.

- [ ] Add class constants (title 200, tags 20, tag 50, summary 500) and one static method `_build_tags_and_summary(source_doc) -> tuple[list[str], str]`. Sanitize: control chars to spaces, strip `<` and `>`; `tags` keeps all labels cleaned and cut to 50; summary cut to 500.
- [ ] Call it once per page in `_propagate_metadata` (l.269-274), after `chunk.metadata.update(source_doc.metadata)`: write `tags` and `summary`, pop `labels`. Do not touch header handling.
- [ ] Set `loader.include_labels = True` in `_initialize_confluence_loader`.
- [ ] Add tests for bounds (long title, 30 tags, `<`/`>`, newline) and for an empty or missing `labels`.

## Task 2: Overridable extra text-search clauses in the KB search

**Files:** `src/codemie/service/search_and_rerank/kb.py`; test `tests/codemie/service/search_and_rerank/test_kb.py`.
**Test-first:** yes — a subclass overriding the new method has its clauses appear in the `should` list passed to `es.search`; the base class query equals today's query exactly (AC6); the failure path logs the clause set.

- [ ] Add `_extra_text_clauses(self) -> list[dict]` returning `[]` on `SearchAndRerankKB`; extend `should_clauses` with it in `_text_search` (kb.py:309-321) before the doc-path clauses.
- [ ] In the `except` at kb.py:336-338, include the clause count/fields in the error log (plan note: a failed text search is swallowed).

## Task 3: Confluence search subclass and type-to-class map

**Files:** new `src/codemie/service/search_and_rerank/confluence.py`; `src/codemie/agents/tools/kb/search_kb.py:182-185`; tests `tests/codemie/service/search_and_rerank/test_confluence.py`, `tests/codemie/agents/tools/kb/test_search_kb.py`.
**Test-first:** yes — the built Confluence query contains `match` clauses (a strict `operator: and` clause plus a lenient `operator: or` clause at 0.25 of the boost) on `metadata.title` (boost 0.6), `metadata.tags` (0.6), `metadata.header` (0.3) and the body `match_phrase` on `text` keeps its current boost (AC4); `search_kb` picks the Confluence class for `knowledge_base_confluence`, Marketplace for the platform assistant type, and `SearchAndRerankKB` for others (AC6).

- [ ] New symbol, `SearchAndRerankConfluence(SearchAndRerankKB)`, with boost `ClassVar` constants and the override:

```python
def _extra_text_clauses(self) -> list[dict]:
    clauses = []
    for f, b in (("title", self.TITLE_BOOST), ("tags", self.TAGS_BOOST), ("header", self.HEADER_BOOST)):
        for operator, factor in (("and", 1.0), ("or", self.LENIENT_FACTOR)):
            clauses.append({"match": {f"metadata.{f}": {"query": self.query, "operator": operator, "boost": b * factor}}})
    return clauses
```

- [ ] In `search_kb.py` replace the if/else at l.182-185 with a module-level map `{PLATFORM_ASSISTANT: SearchAndRerankMarketplace, "knowledge_base_confluence": SearchAndRerankConfluence}` and `SearchAndRerankKB` as the `.get` default. Keep the 20-chunk constant untouched.
- [ ] Add a routing test: a Confluence source (<= 20 chunks) with `metadata.summary` renders `<summary>` in `_format_hit` output (AC5); a >20-chunk source stays excluded.
- [ ] Add a test for AC3 at query level: for a title query "quarterly budget plan" and for a query equal to a label, the clause set targets title/tags with an `operator: and` clause plus a lenient `operator: or` clause, so a chunk of a >20-chunk page matches on metadata alone.

## Task 4: Real-index mapping and ranking check (read-only)

**Files:** `tests/codemie/service/search_and_rerank/test_confluence_es_integration.py`.
**Test-first:** no — verification against the existing index; skipped unless `ES_CONFLUENCE_CHECK_URL` and `ES_CONFLUENCE_CHECK_INDEX` are set (use `http://localhost:9200`, `admin@codemie.ai-confl-search-test`).

- [ ] Search-only test (no writes, no index changes): execute the Task 3 clauses for `title` and `header` against the index and assert no ES error (mapped as text plus keyword). Assert a title query for "Marmot Long Reference Manual" returns a chunk of that 20-chunk page within the first 10 text hits. `tags` is unmapped on this index until a reindex, so only assert it does not raise (a `match` on an unmapped field returns no hits) and record it.
- [ ] If the ranking assertion fails, report the observed order in the digest rather than tuning boosts silently.

## Task 5: Changelog entry

**Files:** `CHANGELOG.md` (Unreleased list).
**Test-first:** no — documentation only.

- [ ] Add one line for EPMCDME-9553 stating that existing Confluence data sources need a full reindex to benefit from title, header and label search (AC8).

## Negative-constraint pass

- No user-facing `include_labels` / no model, router or IaC change: Task 1 sets the flag in the processor only; no task touches `index.py`, `kb_atlassian.py` or the exporter.
- No display change: no task edits `format_response`.
- 20-chunk cap and marketplace unchanged: Task 3 leaves the constants alone.
- No change for other types or `SearchAndRerankTool`: Task 2 default returns `[]`; Task 3 map keeps other types on the base class.
- No RRF or prompt change: untouched. No backfill: Task 5 documents the reindex.
- `labels` must not appear in results: Task 1 pops it.
