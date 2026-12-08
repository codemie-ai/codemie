# EPMCDME-9553 Confluence Data Source: missed search by metadata

Backend only (`codemie`). Size M.

## Problem

Searching a Confluence data source by page title, section header or label misses pages.
- Routing shows a per-source `summary` only when a chunk has one (kb.py:257-261). Confluence writes none.
- Text search covers only `text` and `metadata.source` (kb.py:309-321). It does not cover title, header or labels.
- Labels are never fetched. The loader supports them (`confluence_loader.py:127-209`), but `_initialize_confluence_loader` (confluence_datasource_processor.py:376-422) never enables them.

## Verified library behavior

Read in the installed `langchain_community/document_loaders/confluence.py` (`.venv`):
- `include_labels` defaults to `False` (line 175).
- When enabled, the page `metadata` gets the key `labels`, a list of label name strings (lines 629-641). The project loader passes the flag through and adds `metadata.labels` to `expand` (`confluence_loader.py:180,204`).
- The loader sets `labels` only when `include_labels` is true. Without the flag, the key is absent, so the flag must be set for any label to arrive.

## Approach

1. **Indexing.**
   - The processor always sets `include_labels` on the loader.
   - One function builds `tags` and `summary` from a page's title and `labels`. The processor calls it once per page and writes the result to every chunk through the existing propagation (processor:269-274). Keeping it in one function lets a later backfill reuse it.
   - Chunk metadata gets page-level `tags` (a list of strings) and `summary`. The `labels` key is removed from chunk metadata, so each fact is stored once, as `tags`.
   - `summary` is "[title]. Tags: [tags]", or "[title]." with no tags. The header stays in `metadata.header` only.
   - Bounds on the summary: the title is cut to 200 characters, at most 20 tags are kept, each cut to 50 characters, and the whole summary is cut to 500 characters. Control characters are replaced by spaces, and `<` and `>` are removed so page text cannot close or open the routing tags. Bounds are class constants. `tags` itself keeps all labels, cleaned the same way and cut to 50 characters each.
   - The summary is written in the processor because it composes fields the processor already assigns (`title`, `header`). The ADO loaders write theirs in the loader because the loader owns their fields.
2. **Search seam.**
   - `SearchAndRerankKB` gets an overridable method that returns extra text-search should-clauses. The base returns an empty list, so the query is unchanged for other types.
   - The Confluence subclass returns a `match` clause on each of `metadata.title`, `metadata.header` and `metadata.tags`. Each field gets two clauses: a strict `operator: and` clause (all query words must appear in that field) and a lenient `operator: or` clause at 0.25 of the strict boost, so extra query words still match. Boost constants: title 0.6, tags 0.6, header 0.3. Body-text clauses keep their current boost. The values are constants and can be tuned.
   - `agents/tools/kb/search_kb.py` selects the subclass through a map from index type to search class. `knowledge_base_confluence` identifies Confluence indexes. Marketplace and all other types keep the current class and clauses.
3. **Routing.**
   - The existing routing reads `summary`, so Confluence pages get context with no routing code change.
   - The 20-chunk cap (kb.py:226) stays. Pages with more than 20 chunks are not in the routing list and are found through the metadata text search only.

## Assumptions

- A full reindex re-fetches labels. This follows from the loader behavior above and was not run against a live Confluence.
- Incremental indexing is watermark-based and does not backfill old chunks (Jira comment, not re-verified).
- Plan-time verification on the real index `admin@codemie.ai-confl-search-test` (http://localhost:9200, read-only, 26 chunks, including a 20-chunk page "Marmot Long Reference Manual"). It currently has no `tags` or `summary` fields, and `title` and `header` are mapped as text plus keyword. `tags` will be dynamically mapped on reindex. The plan must check that a `match` on these fields runs on a mapped index, because a failing text search is swallowed and returns nothing. It must also check ranking for the long page against this index (a reindexed copy, or query-only for title and header).

## Acceptance criteria

- AC1: For a page that has labels (for example "release" and "howto"), indexing produces `metadata.tags == ["release", "howto"]` on every chunk of the page, with `labels` absent. A test feeds the loader's real output shape (`metadata.labels` as a list of strings) and fails if tags come out empty. A second test fails if the processor does not set `include_labels` on the loader.
- AC2: Every Confluence chunk has a `metadata.summary` equal to "[title]. Tags: [tags]" within the bounds above. A page with no labels gets "[title].".
- AC3: Given an index where a long page (more than 20 chunks) is titled "Quarterly Budget Plan" and other pages hold the word "budget" in their body, a query "quarterly budget plan" returns at least one chunk of that page in the top 10 of the text leg. The same holds for a query that equals one of its labels. Verified at query-construction level and with unit tests on the text-search leg. End-to-end ranking after fusion is not verifiable without a real Elasticsearch and is out of this spec's tests.
- AC4: The built Confluence query contains the metadata clauses (a strict `and` and a lenient `or` clause per field) with the boost constants above, and the body-text clause keeps its current boost.
- AC5: LLM routing shows the Confluence summary for each source of 20 chunks or fewer.
- AC6: Text-search queries for non-Confluence types and marketplace are identical to before. Existing tests for them pass unchanged.
- AC7: Existing result fields keep their shape. Confluence hits gain the additive metadata keys `tags` and `summary`, which are returned like any other metadata and are not stripped. `labels` does not appear. The API models and the IaC export are unchanged.
- AC8: Release notes state that existing Confluence data sources need a full reindex to benefit.

## Non-goals

- No user-facing `include_labels` option, and no change to `ConfluenceIndexInfo`, the router or the IaC export.
- No change to how results are displayed (no title or labels shown in results).
- No change to the 20-chunk routing cap or the marketplace override.
- No change to text search for other datasource types, marketplace or `SearchAndRerankTool`.
- No change to RRF fusion logic or to the routing prompt template. (superseded by EPMCDME-18122 for Confluence)
- No backfill of existing indexes. A full reindex is the path.
- No use of the unmerged branches beyond reference.

## Decisions

- Labels always fetched, no user-facing flag (rejected: new include_labels option + IaC export) — user
- Change limited to search and routing over also showing title and labels in results — user
- Keep the 20-chunk routing cap, with long pages found through metadata text search — user
- Confluence subclass with an overridable extra-clauses method over adding clauses to all types — user
- Stored summary is page-level "[title]. Tags: [tags]" over including the header, because the header varies per chunk and routing reads one arbitrary chunk
- Word-by-word `match` with `operator: and` plus a lenient `operator: or` clause, and boost constants over whole-query `match_phrase` for the new fields
- Header clause boost 0.3, title and tags 0.6, over equal boosts, because the header is per chunk and would favor many chunks of one page
- Page-level title and tags repeated on every chunk of a page accepted, with the boosts above kept, over de-duplicating per page or lowering the boosts further. The existing `metadata.source` clause already has the same property (same value on every chunk of a page), so this is not new behaviour. The header is per section and not duplicated. Crowding of top_k by a long page is an accepted, documented risk — user (superseded by EPMCDME-18122 for Confluence)
- Labels stored under `tags` and `labels` removed from chunks over keeping both, because one fact should have one key
- `tags` and `summary` returned in results unchanged over stripping them, because callers already receive all metadata
- Summary bounded and sanitized in the processor over passing page text through, because editors can write titles and labels
- Subclass chosen by a type-to-class map over an if-chain in `search_kb.py`
- Full reindex with release note over a backfill migration

## Risks

- Raw text score enters RRF fusion (rrf.py:82-83), so the boosts shift ranking. There is no real-ES test, and the boost values are a first estimate.
- Title and tags are identical on each chunk of a page, so a long page can fill several of the top results. Accepted by the user, as the `source` clause already behaves this way.
- `tags` has no mapping until a reindex (dynamic mapping). Title and header mappings are known from the test index and are not checked on other existing indexes.
- Routing prompt size with the new summaries is not measured. The bounds cap each summary at 500 characters.
