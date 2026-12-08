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

"""Tests for LegRRF: per-leg rank fusion with routed split, text-leg collapse and text-leg guard.

Legs are lists of [Document, raw_score, es_id]; entries are read by index, never unpacked.
"""

from langchain_core.documents import Document

from codemie.service.search_and_rerank.rrf import LegRRF


def _entry(source, chunk, score, doc_id=None):
    doc = Document(page_content=f"{source}-{chunk}", metadata={"source": source, "chunk_num": chunk})
    return [doc, score, doc_id or f"{source}#{chunk}"]


def _fuse(knn, text, doc_paths=None, top_k=10, per_page=2, top_page=5, guard_pages=0, guard_min_ratio=0.0):
    return LegRRF(
        knn,
        text,
        doc_paths=doc_paths or [],
        top_k=top_k,
        exact_match_field="source",
        source_field="source",
        chunk_field="chunk_num",
        per_page_chunks=per_page,
        top_page_chunks=top_page,
        guard_pages=guard_pages,
        guard_min_ratio=guard_min_ratio,
    ).execute()


def _sources(docs):
    return [d.metadata["source"] for d in docs]


def _filler_knn(n=30, source="filler"):
    return [_entry(source, i, 0.9 - i * 0.01) for i in range(n)]


def test_text_leg_target_beats_vector_only_filler_with_per_leg_ranks():
    knn = _filler_knn()
    text = [_entry("target", 0, 0.17)]

    docs = _fuse(knn, text, top_k=3)

    assert "target" in _sources(docs)


def test_ties_go_to_first_appearance():
    knn = [_entry("a", 0, 0.9)]
    text = [_entry("b", 0, 0.1)]

    docs = _fuse(knn, text, top_k=2)

    assert _sources(docs) == ["a", "b"]


def test_chunk_in_both_legs_sums_two_terms():
    both_knn = _entry("both", 0, 0.5, "both#0")
    both_text = _entry("both", 0, 0.1, "both#0")
    knn = [_entry("v", 0, 0.9), both_knn, _entry("v", 1, 0.4)]
    text = [_entry("t", 0, 0.9), both_text]

    docs = _fuse(knn, text, top_k=4, per_page=5)

    # both: 1/61 + 1/61 beats v#0 (1/60) and t#0 (1/60)
    assert docs[0].metadata["source"] == "both"


def test_routed_hits_removed_from_both_legs_and_returned_first_sorted_unbounded():
    knn = [_entry("other", 0, 0.9), _entry("r2", 1, 0.8), _entry("r1", 3, 0.7)]
    text = [_entry("r1", 2, 13.5), _entry("r1", 1, 13.0), _entry("r2", 2, 12.0), _entry("other", 1, 0.2)]

    docs = _fuse(knn, text, doc_paths=["r1", "r2"], top_k=1, per_page=1)

    ids = [(d.metadata["source"], d.metadata["chunk_num"]) for d in docs]
    assert ids[:5] == [("r1", 1), ("r1", 2), ("r1", 3), ("r2", 1), ("r2", 2)]
    assert len(ids) == 5 + 1
    assert ids[5][0] == "other"


def test_repeated_chunk_with_different_id_counts_once_against_page_cap():
    text = [
        _entry("p", 0, 0.9, "id-a"),
        _entry("p", 0, 0.8, "id-b"),
        _entry("p", 1, 0.7, "id-c"),
        _entry("p", 2, 0.6, "id-d"),
    ]

    docs = _fuse([], text, top_k=10, per_page=2, top_page=2)

    assert [d.metadata["chunk_num"] for d in docs] == [0, 1]


def test_page_cap_and_best_page_allowance():
    text = [_entry("best", i, 1.0 - i * 0.01) for i in range(8)] + [
        _entry("other", i, 0.5 - i * 0.01) for i in range(8)
    ]

    docs = _fuse([], text, top_k=50, per_page=2, top_page=5)

    sources = _sources(docs)
    assert sources.count("best") == 5
    assert sources.count("other") == 2


def test_routed_page_does_not_take_best_page_slot():
    text = [_entry("routed", i, 13.0 - i * 0.1) for i in range(6)] + [_entry("t", i, 0.5 - i * 0.01) for i in range(6)]

    docs = _fuse([], text, doc_paths=["routed"], top_k=50, per_page=2, top_page=5)

    assert _sources(docs).count("t") == 5
    assert _sources(docs).count("routed") == 6


def test_empty_text_leg_returns_vector_ranking():
    knn = [_entry("a", 0, 0.9), _entry("b", 0, 0.8)]

    docs = _fuse(knn, [], top_k=5)

    assert _sources(docs) == ["a", "b"]


def test_input_lists_are_not_mutated():
    knn = _filler_knn(5)
    text = [_entry("t", 0, 0.1), _entry("t", 1, 0.3), _entry("t", 2, 0.2)]
    knn_before, text_before = list(knn), list(text)
    knn_scores = [e[1] for e in knn]
    text_scores = [e[1] for e in text]

    _fuse(knn, text, guard_pages=3)

    assert knn == knn_before and text == text_before
    assert [e[1] for e in knn] == knn_scores
    assert [e[1] for e in text] == text_scores


# ---- text-leg guard -------------------------------------------------------------------------------------------


def _overlap_fixture():
    """Ten chunks of other pages sit in both legs; a strong text-only page ranks below them in the fusion."""
    shared_knn = [_entry(f"s{i}", 0, 0.9 - i * 0.01) for i in range(10)]
    shared_text = [_entry(f"s{i}", 0, 0.5 - i * 0.01) for i in range(10)]
    target_text = _entry("target", 0, 0.6)
    return shared_knn, shared_text + [target_text]


def test_guard_keeps_strong_text_only_hit_in_top_10_only_with_guard():
    knn, text = _overlap_fixture()

    without = _fuse(knn, text, top_k=10, guard_pages=0)
    with_guard = _fuse(knn, text, top_k=10, guard_pages=3, guard_min_ratio=0.1)

    assert "target" not in _sources(without)
    assert "target" in _sources(with_guard)
    assert len(with_guard) == 10


def test_guard_hits_follow_routed_pages_and_precede_fused_hits():
    knn = [_entry("v", 0, 0.9)]
    text = [_entry("routed", 0, 13.5), _entry("g", 0, 0.3), _entry("v", 0, 0.1)]

    docs = _fuse(knn, text, doc_paths=["routed"], top_k=10, guard_pages=3, guard_min_ratio=0.1)

    assert _sources(docs) == ["routed", "g", "v"]


def test_distinct_pages_count_toward_the_guard_budget():
    text = [_entry("a", 0, 0.9), _entry("a", 1, 0.8), _entry("b", 0, 0.7), _entry("c", 0, 0.6), _entry("d", 0, 0.5)]
    knn = [_entry(f"k{i}", 0, 0.9) for i in range(10)]

    docs = _fuse(knn, text, top_k=10, guard_pages=3, guard_min_ratio=0.0)

    assert _sources(docs)[:3] == ["a", "b", "c"]


def test_guard_page_budget_values_by_top_k():
    # Text-only pages t0..t5 lead the text leg; ten pages shared by both legs outrank them in the fusion,
    # so t pages reach top_k only through the guard: G = min(3, top_k // 3) = 0, 0, 1, 3.
    knn = [_entry(f"s{i}", 0, 0.9 - i * 0.01) for i in range(30)]
    text = [_entry(f"t{i}", 0, 5.0 - i * 0.1) for i in range(6)]
    text += [_entry(f"s{i}", 0, 0.5 - i * 0.01) for i in range(10)]

    def guarded(top_k):
        docs = _fuse(knn, text, top_k=top_k, guard_pages=3, guard_min_ratio=0.0, per_page=1)
        return sum(1 for d in docs if d.metadata["source"].startswith("t"))

    assert [guarded(k) for k in (1, 2, 3, 10)] == [0, 0, 1, 3]


def test_floor_excludes_page_with_only_a_weak_lenient_hit():
    text = [_entry("body", 0, 2.0), _entry("lenient", 0, 0.1)]
    knn = [_entry(f"k{i}", 0, 0.9 - i * 0.01) for i in range(10)]
    text = [_entry(f"k{i}", 0, 0.9 - i * 0.01) for i in range(10)] + text

    docs = _fuse(knn, text, top_k=3, guard_pages=3, guard_min_ratio=0.1, per_page=1)

    assert "lenient" not in _sources(docs)
    assert "body" in _sources(docs)


def test_routed_page_score_does_not_set_the_floor():
    # The target leads the non-routed text leg (0.16) but loses the fusion to three pages present in both legs.
    knn = [_entry(f"k{i}", 0, 0.9 - i * 0.01) for i in range(30)]
    text = [_entry("routed", 0, 13.5), _entry("target", 0, 0.16)]
    text += [_entry(f"k{i}", 0, 0.15 - i * 0.01) for i in range(3)]

    docs = _fuse(knn, text, doc_paths=["routed"], top_k=3, guard_pages=3, guard_min_ratio=0.1, per_page=1)

    # floor = 0.1 * 0.16 from the non-routed leg; a floor from the mixed leg would be 1.35 and drop the target.
    assert "target" in _sources(docs)
    assert _sources(docs)[0] == "routed"


def test_guard_does_not_pad_when_candidates_are_fewer():
    knn = [_entry(f"k{i}", 0, 0.9 - i * 0.01) for i in range(20)]
    text = [_entry("only", 0, 0.5)]

    docs = _fuse(knn, text, top_k=9, guard_pages=3, guard_min_ratio=0.0)

    assert len(docs) == 9
    assert _sources(docs).count("only") == 1


def test_mixed_query_body_phrase_hit_versus_lenient_only_target():
    """Mixed query: one non-routed body-phrase hit (raw 3.0) plus a lenient-only target (raw 0.17).

    Recorded outcome for the live GUARD_MIN_RATIO choice: the body-phrase hit sets the best text score, so
    a ratio of 0.1 puts the floor at 0.3 and the lenient-only target (ratio 0.057) gets no guard slot and
    drops out of top_k when other pages outrank it in the fusion; a ratio of 0.05 puts the floor at 0.15
    and the target keeps its slot. The ratio has to sit below target/body-phrase for such queries.
    """
    knn = [_entry(f"s{i}", 0, 0.9 - i * 0.01) for i in range(10)]
    text = [_entry("body", 0, 3.0), _entry("target", 0, 0.17)]
    text += [_entry(f"s{i}", 0, 0.1 - i * 0.001) for i in range(10)]

    strict_floor = _fuse(knn, text, top_k=9, guard_pages=3, guard_min_ratio=0.1, per_page=1)
    loose_floor = _fuse(knn, text, top_k=9, guard_pages=3, guard_min_ratio=0.05, per_page=1)

    assert "body" in _sources(strict_floor)
    assert "target" not in _sources(strict_floor)
    assert "target" in _sources(loose_floor)


def test_shipped_guard_ratio_keeps_a_lenient_only_target_behind_a_body_phrase_hit():
    """The ratio Confluence ships must sit below the lenient-only target / body-phrase ratio.

    Measured ratios of a lenient-only target to a strong body-phrase hit: 0.027 with one strong page ahead and
    0.032 with three ahead. The shipped ratio has to stay under both.
    """
    from codemie.service.search_and_rerank.confluence import SearchAndRerankConfluence

    ratio = SearchAndRerankConfluence.GUARD_MIN_RATIO
    knn = [_entry(f"s{i}", 0, 0.9 - i * 0.01) for i in range(10)]
    text = [_entry("body", 0, 6.0), _entry("target", 0, 0.162)]  # target / body = 0.027
    text += [_entry(f"s{i}", 0, 0.1 - i * 0.001) for i in range(10)]

    docs = _fuse(knn, text, top_k=9, guard_pages=3, guard_min_ratio=ratio, per_page=1)

    assert ratio < 0.027
    assert "target" in _sources(docs)
