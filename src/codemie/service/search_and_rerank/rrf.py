# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

from typing import Any, List
from langchain_core.documents import Document

# One search hit: (document, raw score, id)
ScoredEntry = tuple[Document, Any, Any]


def chunk_key(doc: Document, doc_id: Any, source_field: str, chunk_field: str) -> str:
    """
    Identity of a chunk: its source plus its chunk number.

    Documents indexed before chunk numbering was enforced carry no chunk number; for those the Elasticsearch
    document id is used instead, so their chunks stay distinct.
    """
    source = doc.metadata[source_field]
    chunk = doc.metadata.get(chunk_field)
    return f"{source}-{chunk}" if chunk is not None else f"{source}-id:{doc_id}"


def filter_duplicates(results: dict, source_field: str, chunk_field: str) -> list:
    """
    Filter out duplicate documents.

    A chunk is identified by its source plus its chunk number. Documents indexed before
    chunk numbering was enforced carry no chunk number; for those the Elasticsearch
    document id is used instead, so their chunks stay distinct rather than collapsing
    into a single surviving entry.
    """
    seen_sources = set()
    filtered_results = []

    for doc_id, value in results.items():
        try:
            _, doc = value
        except ValueError:
            doc = value

        key = chunk_key(doc, doc_id, source_field, chunk_field)

        if key not in seen_sources:
            filtered_results.append(doc)
            seen_sources.add(key)

    return filtered_results


def sort_routed_docs(docs: list[Document], source_field: str, chunk_field: str) -> list[Document]:
    """Sort routed documents by source, then page, then chunk number."""
    return sorted(
        docs,
        key=lambda doc: (
            doc.metadata.get(source_field, ""),
            doc.metadata.get("page", 0),
            doc.metadata.get(chunk_field, 0),
        ),
    )


class RRF:
    """
    The Reciprocal Rank Fusion (RRF) is an advanced
    algorithmic technique designed to amalgamate multiple result sets,
    each having distinct relevance indicators, into a unified result set.
    https://plg.uwaterloo.ca/~gvcormac/cormacksigir09-rrf.pdf
    magic_number = 60 - Number takes from above paper
    The default path is seeded with the raw ES score.
    """

    MAGIC_NUMBER = 60

    def __init__(
        self,
        search_results: list[tuple],
        doc_paths: list[str],
        top_k: int,
        exact_match_field: str,
        source_field: str,
        chunk_field: str,
    ):
        self.search_results = search_results
        self.doc_paths = doc_paths
        self.exact_match_field = exact_match_field
        self.source_field = source_field
        self.chunk_field = chunk_field
        self.top_k = top_k

    def execute(self) -> List[Document]:
        """
        Execute the RRF algorithm and return top K documents.
        """
        exact_path_match_docs, fused_scores = self._preprocess_documents()

        reranked_results = self._filter_duplicates(self._rank_documents(fused_scores))
        exact_path_match_docs = self._filter_duplicates(exact_path_match_docs)

        # Sort exact matches by source, then page, then chunk_num
        exact_path_match_docs = sort_routed_docs(exact_path_match_docs, self.source_field, self.chunk_field)

        docs = exact_path_match_docs + reranked_results[: self.top_k]

        return docs

    def _preprocess_documents(self):
        """
        Preprocess documents into exact matches and others.
        """
        exact_path_match_docs = {}
        fused_scores = {}

        sorted_doc_scores = sorted(self.search_results, key=lambda x: x[1], reverse=True)

        for rank, (doc, _score, _id) in enumerate(sorted_doc_scores):
            if doc.metadata[self.exact_match_field] in self.doc_paths:
                exact_path_match_docs[_id] = doc
                continue

            fused_scores.setdefault(_id, [_score, doc])
            fused_scores[_id][0] += 1 / (rank + self.MAGIC_NUMBER)

        return exact_path_match_docs, fused_scores

    def _rank_documents(self, fused_scores: dict) -> dict:
        """
        Rank documents based on the preprocessed scores.
        """
        sorted_fused_scores = sorted(fused_scores.items(), key=lambda x: x[1][0], reverse=True)

        return dict(sorted_fused_scores)

    def _filter_duplicates(self, results: dict) -> list:
        """Filter out duplicate documents (see module-level `filter_duplicates`)."""
        return filter_duplicates(results, self.source_field, self.chunk_field)


class LegRRF:
    """
    Reciprocal rank fusion that takes the two search legs (vector and text) separately.

    Unlike `RRF`, which seeds every chunk with its raw Elasticsearch score, each leg is ranked 0-based by its own
    raw score and a chunk scores the sum of 1/(MAGIC_NUMBER + rank) over the legs it appears in. Raw scores only
    order chunks inside one leg, so a text score of about 0.17 is not drowned by a vector score of about 0.9.

    Pipeline:
        1. split routed hits out of both legs; they come first, sorted and unbounded;
        2. collapse the non-routed text leg: dedup by source and chunk, keep at most `per_page_chunks` chunks per
           page and `top_page_chunks` for the best-ranked page;
        3. rank each leg and fuse;
        4. text-leg guard (see `_guard_docs`): the best chunk of the first few distinct pages of the collapsed
           text leg goes first, counted inside `top_k`.

    Input lists are never mutated. Entries are read by index: [0] document, [1] raw score, [2] id.
    """

    MAGIC_NUMBER = RRF.MAGIC_NUMBER

    def __init__(  # noqa: PLR0913 - the two legs plus the field names and caps that RRF already takes separately
        self,
        knn: list[ScoredEntry],
        text: list[ScoredEntry],
        doc_paths: list[str],
        top_k: int,
        exact_match_field: str,
        source_field: str,
        chunk_field: str,
        per_page_chunks: int,
        top_page_chunks: int,
        guard_pages: int = 0,
        guard_min_ratio: float = 0.0,
    ):
        self.knn = knn
        self.text = text
        self.doc_paths = doc_paths
        self.top_k = top_k
        self.exact_match_field = exact_match_field
        self.source_field = source_field
        self.chunk_field = chunk_field
        self.per_page_chunks = per_page_chunks
        self.top_page_chunks = top_page_chunks
        self.guard_pages = guard_pages
        self.guard_min_ratio = guard_min_ratio

    def execute(self) -> list[Document]:
        """Run the pipeline and return routed documents followed by up to `top_k` fused documents."""
        routed_docs, knn, text = self._split_routed()

        knn_sorted = sorted(knn, key=lambda entry: entry[1], reverse=True)
        text_sorted = sorted(text, key=lambda entry: entry[1], reverse=True)
        text_collapsed = self._collapse(text_sorted)

        fused = self._fuse_legs(knn_sorted, text_collapsed)
        guard = self._guard_entries(text_collapsed)

        guard_ids = {entry[2] for entry in guard}
        ordered = {entry[2]: [0.0, entry[0]] for entry in guard}
        ordered.update({doc_id: value for doc_id, value in fused.items() if doc_id not in guard_ids})
        ranked = filter_duplicates(ordered, self.source_field, self.chunk_field)

        return routed_docs + ranked[: self.top_k]

    def _is_routed(self, entry: ScoredEntry) -> bool:
        return entry[0].metadata[self.exact_match_field] in self.doc_paths

    def _split_routed(self) -> tuple[list[Document], list[ScoredEntry], list[ScoredEntry]]:
        routed: dict[Any, Document] = {}
        legs: list[list[ScoredEntry]] = []
        for leg in (self.text, self.knn):
            kept: list[ScoredEntry] = []
            for entry in leg:
                if self._is_routed(entry):
                    routed.setdefault(entry[2], entry[0])
                else:
                    kept.append(entry)
            legs.append(kept)
        routed_docs = filter_duplicates(routed, self.source_field, self.chunk_field)
        routed_docs = sort_routed_docs(routed_docs, self.source_field, self.chunk_field)
        return routed_docs, legs[1], legs[0]

    def _chunk_key(self, entry: ScoredEntry) -> str:
        return chunk_key(entry[0], entry[2], self.source_field, self.chunk_field)

    def _collapse(self, text_sorted: list[ScoredEntry]) -> list[ScoredEntry]:
        """Dedup the text leg and cap the chunks kept per page, walking in raw-score order."""
        seen_chunks: set[str] = set()
        per_page: dict[str, int] = {}
        best_page = None
        collapsed: list[ScoredEntry] = []
        for entry in text_sorted:
            key = self._chunk_key(entry)
            if key in seen_chunks:
                continue
            seen_chunks.add(key)

            page = entry[0].metadata[self.source_field]
            if best_page is None:
                best_page = page
            limit = self.top_page_chunks if page == best_page else self.per_page_chunks
            if per_page.get(page, 0) >= limit:
                continue
            per_page[page] = per_page.get(page, 0) + 1
            collapsed.append(entry)
        return collapsed

    def _fuse_legs(self, knn_sorted: list[ScoredEntry], text_collapsed: list[ScoredEntry]) -> dict[Any, list[Any]]:
        scores: dict[Any, float] = {}
        docs: dict[Any, Document] = {}
        for leg in (knn_sorted, text_collapsed):
            seen_ids: set[Any] = set()
            rank = 0
            for entry in leg:
                doc_id = entry[2]
                if doc_id in seen_ids:
                    continue
                seen_ids.add(doc_id)
                scores[doc_id] = scores.get(doc_id, 0.0) + 1 / (self.MAGIC_NUMBER + rank)
                docs.setdefault(doc_id, entry[0])
                rank += 1
        ordered = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        return {doc_id: [score, docs[doc_id]] for doc_id, score in ordered}

    def _guard_entries(self, text_collapsed: list[ScoredEntry]) -> list[ScoredEntry]:
        """
        Text-leg guard: the best chunk of each of the first G distinct pages of the collapsed non-routed text leg.

        G = min(guard_pages, top_k // 3). A candidate must score at least `guard_min_ratio` of the best raw score
        of the non-routed text leg; the floor and the pages come from that leg only, because a routed page's path
        match scores far above a metadata match and would otherwise push the target under the floor. Fewer
        candidates mean fewer guard hits, with no padding.
        """
        budget = min(self.guard_pages, self.top_k // 3)
        if budget <= 0 or not text_collapsed:
            return []

        floor = self.guard_min_ratio * text_collapsed[0][1]
        guard: list[ScoredEntry] = []
        seen_pages: set[str] = set()
        for entry in text_collapsed:
            if len(guard) >= budget or entry[1] < floor:
                break
            page = entry[0].metadata[self.source_field]
            if page in seen_pages:
                continue
            seen_pages.add(page)
            guard.append(entry)
        return guard
