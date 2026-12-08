# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from typing import Any, ClassVar

from langchain_core.documents import Document

from codemie.service.search_and_rerank.kb import SearchAndRerankKB, observe
from codemie.service.search_and_rerank.rrf import LegRRF


class SearchAndRerankConfluence(SearchAndRerankKB):
    """KB search that also matches Confluence page title, labels (tags) and the headings of the chunk (header)."""

    # Metadata fields repeat on every chunk of a page and score high in short fields, so the boosts sit below
    # the body-text clauses (implicit boost 1.0).
    TITLE_BOOST: ClassVar[float] = 0.6
    TAGS_BOOST: ClassVar[float] = 0.6
    # `header` holds every heading of the chunk's window, so it matches more often than title or tags: a lower boost.
    HEADER_BOOST: ClassVar[float] = 0.15
    # The lenient clause tolerates extra query words ("find quarterly budget plan"); it weighs less than the
    # strict clause, which needs every query word in the field. Fusion depends on it: for queries with extra words
    # the strict clauses return nothing, so the lenient hit is the only text hit the target has to rank. Do not
    # remove it or add `minimum_should_match` without revisiting `_fuse`.
    LENIENT_FACTOR: ClassVar[float] = 0.25

    # Per-leg rank fusion (see `LegRRF`): at most PER_PAGE_CHUNKS text-leg chunks per page, TOP_PAGE_CHUNKS for the
    # best-ranked page, and a text-leg guard of up to GUARD_PAGES pages counted inside top_k.
    PER_PAGE_CHUNKS: ClassVar[int] = 2
    TOP_PAGE_CHUNKS: ClassVar[int] = 5
    GUARD_PAGES: ClassVar[int] = 3
    # A guard candidate must score at least this share of the best raw text score of the non-routed text leg. Measured
    # on synthetic indexes (72 and 188 chunks): a lenient-only target scores 0.027 (one strong body-phrase page
    # ahead) to 0.032 (three ahead) of the best score, so the ratio has to stay below that. Unrelated chunks that
    # enter through a common word in a header or title sit at 0.011 to 0.024. 0.02 excludes the first and keeps the
    # targets; it does not exclude the 0.024 case, which costs one slot. It is coupled to LENIENT_FACTOR and the
    # boosts above: if they change, measure again (the fixtures to revisit are in `test_confluence_fusion.py` and
    # `test_leg_rrf.py`, notably `test_shipped_guard_ratio_keeps_a_lenient_only_target_behind_a_body_phrase_hit`).
    # Measured again with HEADER_BOOST 0.15 and the all-headings `header`: a 0 to 0.3 sweep on both indexes drops no
    # target at 0.02, 0.03 or 0.057; the first change is at 0.07 on the first index (one query loses a chunk of one
    # page) and none up to 0.3 on the second. Ratios from real traffic are not known.
    GUARD_MIN_RATIO: ClassVar[float] = 0.02

    def _extra_text_clauses(self) -> list[dict]:
        clauses = []
        for field, boost in (("title", self.TITLE_BOOST), ("tags", self.TAGS_BOOST), ("header", self.HEADER_BOOST)):
            for operator, factor in (("and", 1.0), ("or", self.LENIENT_FACTOR)):
                clauses.append(
                    {
                        "match": {
                            f"metadata.{field}": {"query": self.query, "operator": operator, "boost": boost * factor}
                        }
                    }
                )
        return clauses

    def _fuse(
        self,
        knn_results: list[tuple[Document, Any, Any]],
        text_results: list[tuple[Document, Any, Any]],
        doc_paths: list[str],
    ) -> list[Document]:
        """
        Fuse the two legs by per-leg rank instead of the raw-score seeding of the default path.

        A raw text score of about 0.17 never beats a vector score of about 0.9 on the default path, so a long page
        or a heading match falls out of top_k. This depends on the lenient clause in `_extra_text_clauses`: it is
        the only text hit the target has for queries with extra words. The vector list is not mutated.
        """
        return self._leg_rrf_fusion(knn_results, text_results, doc_paths)

    @observe(name="rrf_fusion")
    def _leg_rrf_fusion(
        self,
        knn_results: list[tuple[Document, Any, Any]],
        text_results: list[tuple[Document, Any, Any]],
        doc_paths: list[str],
    ) -> list[Document]:
        """Execute per-leg RRF. Extracted to allow LangFuse span instrumentation."""
        return LegRRF(
            knn_results,
            text_results,
            doc_paths=doc_paths,
            top_k=self.top_k,
            exact_match_field=self.exact_match_field,
            source_field=self.source_field,
            chunk_field=self.source_chunk_file,
            per_page_chunks=self.PER_PAGE_CHUNKS,
            top_page_chunks=self.TOP_PAGE_CHUNKS,
            guard_pages=self.GUARD_PAGES,
            guard_min_ratio=self.GUARD_MIN_RATIO,
        ).execute()
