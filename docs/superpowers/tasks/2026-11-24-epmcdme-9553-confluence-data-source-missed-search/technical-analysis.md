# Technical Research

**Task**: confluence datasource kb search metadata (EPMCDME-9553)
**Generated**: 2026-11-24
**Research path**: filesystem

---

## 1. Original Context

EPMCDME-9553 Confluence Data Source - Missed Search by Metadata Issue (Bug). Also consider attached files and comments (summarized below).

DESCRIPTION:
The Confluence Data Source misses relevant documents when users search by page title, section header, tags/labels, or other Confluence-specific metadata.
Root Causes:
1. The SearchAndRerankKB class expects a summary metadata field for LLM source routing. Currently, only the URL is available.
2. Text search is limited to the metadata.source field, not considering metadata.title, metadata.header, or metadata.tags.
3. Tags/labels are not extracted from Confluence pages or stored in metadata, making it impossible to search or display labels.
Impact: Search by title, header, or tag yields no results despite existing matches; LLM routing lacks useful summary context.
Steps to reproduce: search by page title / section header / tag/label (no results); invoke LLM-based source routing (no summary context).
Expected: Metadata extraction and search support title, header, tags/labels, and source URL. Each chunk has a summary field composed from title, tags, header for LLM routing. Search returns matching documents by all relevant metadata.
Affected areas: confluence_datasource_processor.py (metadata propagation, tags extraction, summary); confluence_loader.py (labels from API); kb.py (search logic).
Acceptance Criteria:
- During indexing, extract Confluence labels/tags and store in chunk.metadata.tags.
- For each chunk, create a summary field such as "[title]. Tags: [tags]. Section: [header]" (with fallback as needed).
- Search logic matches queries against metadata.title, metadata.header, metadata.tags in addition to source.
- LLM uses the summary field for context-rich routing.
- Update loader/API integration to ensure labels are fetched.
- No regressions to unrelated features.

COMMENT (Jira, prior analysis - verify against code, do not trust):
- Root causes 1 and 2 confirmed: routing shows summary only if chunk has `summary` field, Confluence sets none (kb.py:257-261); text search covers only chunk text and metadata.source (kb.py:309-321).
- Root cause 3 partly wrong: loader already supports labels (include_labels) but processor never enables it (confluence_datasource_processor.py:376-422); the library stores them as `labels`, not `tags`. Title is already in chunk text via "Page title:" prefix.
- kb.py SearchAndRerankKB is shared by every data source type and marketplace. Routing is also a retrieval path (rrf.py:56-64) and raw text score is added into fusion (rrf.py:82-83), so clause weights shift ranking. Sources >20 chunks are excluded from routing (kb.py:226).
- Existing indexes need full reindex (incremental is watermark-based). Related unmerged branches (reference only): origin/search-by-metadata-title-for-confluence-datasource, origin/kb-search-improvements-2.2.31, origin/debug-kb-search-endpoint.
- PO decisions: title/header/label matching word-by-word with lower weight than body text; page found within top_k incl. pages >20 chunks; full reindex required with release note; stored summary is page-level "[title]. Tags: [tags]" (header stays in chunk metadata); new matching applies to Confluence only via the existing extra-search-fields hook or a Confluence override; other datasource types and marketplace keep same clauses.
- Open points: should enabling labels be a user-facing config option (and IaC export) or always on? Should results display title/labels? Keep >20-chunk routing exclusion?
- Related pattern: ADO loaders write metadata.summary.
- Attachments (story, technical analysis, complexity 19/36 M) were on the ticket; summarized above. Repository: codemie backend only.

---

## 2. Codebase Findings

### Existing Implementations

Purpose A: make a Confluence page findable by title / header / label.
- Title in chunk text: `confluence_datasource_processor.py:318-333` `_process_chunk` prefixes "Page title: {title}.", "Source: {url}." and optionally headers (`add_header_to_chunks`) to chunk text. So `match_phrase` on `text` (kb.py:310) and the embedding already see title.
- Title/header in chunk metadata: `_assign_chunk_title_and_header` (processor:223-230) sets `metadata.title` and `metadata.header` (innermost "Header N", "" if none). Called from `_propagate_metadata` (processor:269-274), which also does `chunk.metadata.update(source_doc.metadata)`, so any loader-produced metadata key (e.g. labels) is copied to every chunk.
- Text search: `kb.py:296-338` `_text_search`: should-clauses are `match_phrase` on `text`, `metadata.{exact_match_field}`, `metadata.{source_field}` (both resolve to `source`, kb.py:117), plus `metadata.source` per routed doc path. Phrase matching on the whole query. `minimum_should_match: 1`, size 100. No title/header/tags clause. No "extra-search-fields hook" exists in kb.py or base.py (grep `extra_search|search_fields` in `src/codemie/service/search_and_rerank`: none); the only overridable hook is the static `_get_meta_search_fields()` (kb.py:108-117) returning (exact_match_field, source_field, chunk field).
- Labels: `confluence_loader.py:127-209` `ConfluenceDatasourceLoader.lazy_load` adds `metadata.labels` to `expand` when `self.include_labels` is truthy and passes `include_labels` through `process_pages` to the upstream `process_page`. `_initialize_confluence_loader` (processor:376-422) never sets `loader.include_labels`; it sets max_pages, limit, include_archived/comments/attachments/restricted, keep_newlines, timeout. `include_labels` default comes from the upstream langchain `ConfluenceLoader` (not read; see Section 8/6). Nothing in `src/codemie` writes `metadata.tags` or reads labels for Confluence (grep `labels` in `src/codemie/datasource`: loader lines only).

Purpose B: give LLM source routing a per-source summary.
- `kb.py:162-261`: `_get_llm_sources` -> `_fetch_unique_sources` (terms agg on `metadata.source.keyword`, size 1000, top_hits size 1 `_source: ["metadata"]`; only buckets with chunk count <= `MAX_CHUNKS_FOR_SINGLE_DOCUMENT` = 20 are kept, kb.py:226) -> `_format_hit` emits `<source>url</source><summary>X</summary>` only if `metadata[routing_field_name]` exists, else `<source>url</source>` (kb.py:257-261). Routing field defaults to `"summary"` (kb.py:90, 131). Top_hits picks one arbitrary chunk per source, so summary is whichever chunk is returned first.
- `_llm_routing` (kb.py:263-294) sends the joined list to `KB_SOURCES_SELECTOR_PROMPT` with structured output; errors return [].
- Sources that exceed 20 chunks are skipped from routing but their chunk totals are still recorded in `source_chunk_totals` (kb.py:223).
- Existing writers of `metadata.summary`: `azure_devops_wiki_loader.py:490` (comment "Add summary for LLM routing"), `azure_devops_work_item_loader.py:357,462`. Confluence writes none.

Purpose C: how routed sources and text hits are ranked.
- `rrf.py:46-85`: routed doc paths whose `metadata[exact_match_field]` is in `doc_paths` become "exact path match" docs, taken first, sorted by source/page/chunk_num (rrf.py:55-64), then `reranked_results[:top_k]`; so top_k limits only non-routed hits. Others get `[raw ES score] + 1/(rank+MAGIC_NUMBER)` (rrf.py:82-83): raw text score from `_text_search` is mixed with KNN score, so clause boosts change ranking. Text search results and KNN results are concatenated in `execute` (kb.py:139-148).

Purpose D: Confluence feature flags exposed to users.
- `ConfluenceIndexInfo` (`rest_api/models/index.py:130-141`): cql, include_restricted_content, include_archived_content, include_attachments, include_comments, keep_markdown_format, keep_newlines, max_pages, pages_per_request. No include_labels. A second declaration with `include_comments` exists at `index.py:1470` (request-side model). Flow-through: `rest_api/routers/index/kb_atlassian.py:82`; processor config conversion `confluence_datasource_processor.py:57-84` (`to_confluence_index_info` / `from_confluence_index_info`); IaC export `service/iac_export/exporters/datasource/confluence.py:25-52` (`_FLAGS` tuple + `ConfluenceSpec`).

Other touched code:
- `agents/tools/kb/search_kb.py:160-215`: the single caller choosing `SearchAndRerankMarketplace` (platform assistant index) vs `SearchAndRerankKB` (all else) with `top_k=10` hard-coded; it never sees datasource type. `search_class(...)` has no per-datasource-type dispatch today.
- `service/search_and_rerank/marketplace.py:28-70`: subclass of `SearchAndRerankKB`, overrides `MAX_CHUNKS_FOR_SINGLE_DOCUMENT = 10_000`, `execute()`; inherits `_text_search`.
- `service/search_and_rerank/tool.py:165,241`: separate `SearchAndRerankTool` with its own text search (not KB).

### Decisions Already in the Code
- Routing-field convention: `summary` metadata key, "convention" set by ADO loaders (`azure_devops_wiki_loader.py:490`); kb.py:90 default. Stored at chunk level; read via one arbitrary chunk per source (top_hits size 1).
- Text search is phrase-based (`match_phrase`), not term/word-based (kb.py:310-312). Alternative `match` per word; reason none found.
- Chunk-count cap of 20 for routing (kb.py:89, 226); marketplace overrides to 10_000 (marketplace.py:44, comment gives reason). Reason for 20 on KB: none found.
- Header stored as innermost header only (`_assign_chunk_title_and_header`), so header varies per chunk while title/labels are page-level. Per-source routing summary taken from one arbitrary chunk -> a header in the summary would be nondeterministic across chunks of a page.
- Metadata copy: `_propagate_metadata` copies all source-doc metadata into every chunk (processor:271), so a labels list from the loader reaches chunk metadata without extra code; key would be whatever upstream names it.
- Incremental indexing is watermark-based (per Jira comment; not re-verified in code here), so existing chunks lack new metadata until a full reindex.
- Config convention for new loader flags: add to `ConfluenceIndexInfo`, processor config class, `_initialize_confluence_loader`, and IaC `_FLAGS`/`ConfluenceSpec` (see Purpose D).

### Task Statements Checked Against the Code
- "SearchAndRerankKB expects a summary field; only URL available": holds (kb.py:257-261; no Confluence writer).
- "Text search limited to metadata.source": holds in effect, plus `text` (kb.py:309-313). Text already includes "Page title:" so title phrase matches in text already occur when the query is a substring of the title (processor:322).
- "Tags/labels not extracted": partly contradicted. Loader supports labels (confluence_loader.py:133,180,204); processor leaves them off (processor:411-419). Key name `labels` (upstream) vs `tags` (AC): unverified here, upstream package source not read (search for `langchain_community` confluence.py did not finish; would settle it).
- "Update loader/API integration so labels are fetched": loader side already exists; API-model side (`ConfluenceIndexInfo`, kb_atlassian router) has no label flag.
- "new matching applies to Confluence only via the existing extra-search-fields hook": contradicted; no such hook found. Closest: `_get_meta_search_fields()` (kb.py:108) which returns three field names only, and `search_kb.py:185` class selection.
- "kb.py shared by every data source type and marketplace": holds (search_kb.py:185; marketplace.py:28).
- "Routing is a retrieval path / text score added into fusion": holds (rrf.py:56-64, 82-83).
- "Sources >20 chunks excluded from routing": holds (kb.py:226). PO decision "page found within top_k incl. pages >20 chunks" therefore keeps the >20 exclusion in place; marketplace override is the only precedent to lift it (marketplace.py:44). Consumers of the 20 limit: kb.py:226, search_kb.py:~205 (`full_retrieval_chunk_limit` read from the class constant for coverage claims), marketplace.py:44.
- "ADO loaders write metadata.summary": holds (see above).
- "Related unmerged branches": `origin/search-by-metadata-title-for-confluence-datasource` exists (tip `08fe8cbdbb feat: implement two-stage search with hybrid pipeline and token optimization`); diff vs main is huge (8072 files; stale base), not inspected in depth.

### Consumers of Changed Contracts
- `metadata.summary` / routing field: read at kb.py:131,257 (all KB sources), marketplace via `execute(routing_field_name)` (marketplace.py:56-69). Any datasource type with `summary` metadata gets it shown; adding a Confluence summary affects only Confluence indexes.
- `_text_search` should-clauses: called only from `SearchAndRerankKB.execute` (kb.py:145), inherited by `SearchAndRerankMarketplace`; scores feed rrf.py:82. Tests: `tests/codemie/service/search_and_rerank/test_kb.py` (30 tests).
- `ConfluenceIndexInfo`/`ConfluenceConfig` fields: `index.py:130`, processor:57-84, `kb_atlassian.py:82`, IaC exporter confluence.py:25-52; tests `tests/codemie/datasource/test_confluence_datasource_processor.py` (28), `loader/test_confluence_loader.py` (47), `rest_api/routers/test_index.py`, `triggers/actors/test_actor_datasource.py`.
- Chunk metadata keys (`title`, `header`, `source`): read by `format_response` in search_kb.py and rrf.py (`source`, `page`, `chunk_num`). A new `tags`/`labels` key would be stored in ES `metadata` (`ES_SOURCE_FIELDS = ["text","metadata"]`, base.py:49) and returned to callers.

### Architecture and Layers Affected
- Datasource processing (`codemie/datasource/confluence_datasource_processor.py`, `loader/confluence_loader.py`), search service (`service/search_and_rerank/kb.py`, possibly `marketplace.py`), agent tool (`agents/tools/kb/search_kb.py` only if class dispatch changes), REST/model layer (`rest_api/models/index.py`, `routers/index/kb_atlassian.py`) and IaC export only if a user-facing flag is added.

### Integration Points
- Confluence REST via upstream `ConfluenceLoader` (`expand=...metadata.labels`), Elasticsearch (text query, terms agg), LLM routing chain (`KBSourcesSelectorChain`, `KB_SOURCES_SELECTOR_PROMPT`), Postgres IndexInfo JSON (`confluence` block).

### Patterns and Conventions
- Processor subclasses `BaseDatasourceProcessor`; static/class-method helpers tested directly. Search classes are dataclasses with `ClassVar` constants; subclass override pattern shown by `SearchAndRerankMarketplace`.
- Loader flags set as instance attributes after construction (processor:412-419).

---

## 3. Documentation Findings

### Guides and Architecture Docs
- `.ai-run/guides/data/elasticsearch-integration.md`, `.ai-run/guides/architecture/service-layer-patterns.md`, `.ai-run/guides/testing/testing-patterns.md` apply (not read in depth). No guide covers KB search / Confluence metadata specifically (`docs/` has none).

### Architectural Decisions
- None recorded for text-search clauses or the 20-chunk cap; only the marketplace comment (marketplace.py:44).

### Derived Conventions
- Per-source routing summary lives in chunk metadata `summary` (ADO wiki loader). Config flags mirrored across model, processor config, IaC.

---

## 4. Testing Landscape

### Existing Coverage
- `tests/codemie/service/search_and_rerank/test_kb.py`, `tests/codemie/datasource/test_confluence_datasource_processor.py`, `tests/codemie/datasource/loader/test_confluence_loader.py`, `tests/codemie/agents/tools/kb/test_search_kb.py`, `tests/codemie/rest_api/routers/test_index.py`.

### Testing Framework and Patterns
- pytest; mocks of ES client and LLM; Documents built inline (not inspected in detail).

### Coverage Gaps
- No test found referencing `include_labels` outside loader tests, nor any Confluence `summary`/`tags` metadata (grep over src and tests for `include_labels` outside the loader: none). No real-ES integration test of text-search ranking.

---

## 5. Configuration and Environment

### Environment Variables
- `CONFLUENCE_CONFIG.loader_max_pages`, `loader_pages_per_request` (index.py:139-140) are the only Confluence loader config defaults seen.

### Configuration Files
- None specific to KB search. Search constants are class constants in kb.py:85-90.

### Feature Flags and Deployment Concerns
- No flag governs KB search clauses. Reindex of existing Confluence datasources is needed for new chunk metadata (per Jira comment). IaC export lists flags by name (confluence.py:25-34).

---

## 6. Risk Indicators

- kb.py `_text_search` is shared by all datasource types and marketplace; no per-type hook exists, so Confluence-only clauses need a new seam (Speculative: subclass or overridable method), and `search_kb.py:185` selects class without datasource type.
- Task statement "existing extra-search-fields hook" is contradicted (see Section 2); keeps `_get_meta_search_fields` / phrase-matching mechanisms in place.
- Raw ES text score flows into RRF fusion (rrf.py:82-83): added clauses change ranking for all hits, not only metadata matches; weight/boost behaviour has no test coverage in real ES.
- The 20-chunk routing cap (kb.py:226) is kept by the PO decision of "found within top_k incl. >20 chunk pages" only if another path covers them (text search not routed via this cap); consumers of the cap: kb.py:226, search_kb.py coverage claims, marketplace.py:44.
- Routing summary is read from one arbitrary chunk per source (top_hits size 1); a header-bearing summary would vary; page-level summary decided by PO avoids this.
- Label key mismatch: upstream `labels` vs AC `tags`; upstream library behaviour unverified here.
- Full reindex of existing indexes required; incremental indexing will not backfill metadata.
- Open: user-facing `include_labels` flag implies edits across `ConfluenceIndexInfo`, request model (index.py:1470 region), processor config conversion, router and IaC exporter (4+ files); always-on avoids these.
- Branch `origin/search-by-metadata-title-for-confluence-datasource` is based on a stale main (8072-file diff); reference only.

---

## 7. Summary for Complexity Assessment

The change spans two layers in the backend only: datasource processing (processor `_initialize_confluence_loader`, `_propagate_metadata`/chunk metadata, optionally loader) and the shared search service (`SearchAndRerankKB._text_search`, `_format_hit`/routing). If labels become a user-facing option it also touches the index models, router, processor config conversion and IaC exporter. Core file surface is 2-3 source files, up to ~7 with the flag.

Novelty is moderate. The loader already fetches labels when `include_labels` is set, `title`/`header` already exist in chunk metadata, and ADO loaders set the `summary` precedent. What does not exist is a per-datasource-type seam in the shared KB search; the "extra-search-fields hook" named in the PO decisions was not found. The ranking effect of new clauses is nontrivial because raw text scores enter RRF fusion.

Test posture: existing unit tests for kb.py (30), the processor (28) and the loader (47) provide patterns; no tests cover labels, Confluence summary or metadata clauses, and ranking behaviour against real Elasticsearch is untested. Key risks: shared-code regression for other datasource types and marketplace, ranking shifts, reindex requirement, label key naming.

---

## 8. External References

None named by the task. (Jira attachments were summarized in the task; not available as files. The upstream `langchain_community` `ConfluenceLoader` source that defines the label metadata key was not located in the environment, so `labels` key name and `include_labels` default are unverified.)
