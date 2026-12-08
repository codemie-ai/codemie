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

"""Confluence per-leg rank fusion (EPMCDME-18122). Fixed scores, real LegRRF, no Elasticsearch."""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.documents import Document

from codemie.service.search_and_rerank import confluence as confluence_module
from codemie.service.search_and_rerank.confluence import SearchAndRerankConfluence
from codemie.service.search_and_rerank.kb import SearchAndRerankKB

TOP_K = 10


def _entry(source, chunk, score):
    doc = Document(page_content=f"{source}-{chunk}", metadata={"source": source, "chunk_num": chunk})
    return [doc, score, f"{source}#{chunk}"]


def _page(source, chunks, score, step=0.0):
    return [_entry(source, i, score - i * step) for i in range(chunks)]


def _make(top_k=TOP_K, query="find quenvarth quarterly plan document"):
    kb_index = MagicMock()
    kb_index.repo_name = "repo"
    kb_index.project_name = "proj"
    kb_index.full_name = "repo"
    kb_index.embeddings_model = "emb"
    kb_index.get_index_identifier.return_value = "proj-repo"
    es = MagicMock()
    es.indices.exists.return_value = True
    with patch("codemie.service.search_and_rerank.base.ElasticSearchClient.get_client", return_value=es):
        return SearchAndRerankConfluence(query=query, kb_index=kb_index, llm_model="m", top_k=top_k, request_id="1")


def _sources(docs):
    return [d.metadata["source"] for d in docs]


def _filler_vector(chunks=30):
    return _page("filler", chunks, 0.9, step=0.005)


def test_lenient_clause_is_present_and_the_fixtures_depend_on_it():
    """The text leg of the long-page cases holds the target only through the lenient clause.

    It also pins the boosts and the lenient factor. If this fails because they changed, `GUARD_MIN_RATIO` was
    measured against them: re-measure it (see the comment on the constant) before updating the numbers here.
    """
    clauses = _make()._extra_text_clauses()
    lenient = [c["match"] for c in clauses if next(iter(c["match"].values()))["operator"] == "or"]

    assert {next(iter(m)) for m in lenient} == {"metadata.title", "metadata.tags", "metadata.header"}
    assert all(next(iter(m.values()))["boost"] == pytest.approx(b * 0.25) for m, b in zip(lenient, (0.6, 0.6, 0.15)))


def test_default_path_loses_the_long_page_target_but_confluence_path_finds_it():
    kb = _make()
    knn = _filler_vector()
    text = _page("target", 30, 0.17)

    default_docs = SearchAndRerankKB._fuse(kb, list(knn), list(text), [])
    docs = kb._fuse(list(knn), list(text), [])

    assert "target" not in _sources(default_docs)
    assert "target" in _sources(docs)


@pytest.mark.parametrize(
    "query,target_chunks,text_score",
    [
        ("title token with extra words", 30, 0.17),
        ("label token with extra words", 30, 0.17),
        ("heading token with extra words", 3, 0.08),
    ],
    ids=["AC1-title-long-page", "AC2-label", "AC3-heading-short-page"],
)
def test_target_found_with_extra_query_words(query, target_chunks, text_score):
    kb = _make(query=query)

    docs = kb._fuse(_filler_vector(), _page("target", target_chunks, text_score), [])

    assert "target" in _sources(docs[:TOP_K])


def test_second_heading_query_has_a_header_clause_that_reads_the_joined_value():
    """A later heading of a window is searchable through the same strict and lenient `header` clauses."""
    clauses = _make(query="find zorblax quarterly plan document")._extra_text_clauses()
    header = [c["match"]["metadata.header"] for c in clauses if "metadata.header" in c["match"]]

    assert {m["operator"] for m in header} == {"and", "or"}
    assert all(m["query"] == "find zorblax quarterly plan document" for m in header)


def test_target_found_through_a_second_heading_with_extra_query_words():
    kb = _make(query="find zorblax quarterly plan document")

    docs = kb._fuse(_filler_vector(), _page("target", 3, 0.08), [])

    assert "target" in _sources(docs[:TOP_K])


@pytest.mark.parametrize("mode", ["confluence", "default"])
@pytest.mark.parametrize("kind", ["title", "label"])
def test_short_page_found_by_plain_title_and_plain_label(mode, kind):
    kb = _make(query="quenvarth")
    if kind == "title":
        # a title match scores high in the text leg and the page is also a vector hit
        knn = [_entry("target", 0, 0.8)] + _filler_vector()
        text = [_entry("target", 0, 6.0), _entry("target", 1, 5.9), _entry("target", 2, 5.8)]
    else:
        # a label match scores lower and the page is not a vector hit at all
        knn = _filler_vector()
        text = [_entry("target", 0, 3.0), _entry("target", 1, 2.9), _entry("target", 2, 2.8)]
    fuse = kb._fuse if mode == "confluence" else (lambda *a: SearchAndRerankKB._fuse(kb, *a))

    docs = fuse(knn, text, [])

    assert _sources(docs)[0] == "target"


@pytest.mark.parametrize("other_pages", [1, 2])
@pytest.mark.parametrize("filler_chunks", [5, 10, 25])
def test_crowding_target_stays_in_top_k_with_one_and_two_filler_pages(filler_chunks, other_pages):
    kb = _make()
    per_page = filler_chunks // other_pages
    knn = []
    text = []
    for index in range(other_pages):
        name = f"filler{index}"
        knn += _page(name, per_page, 0.9 - index * 0.1, step=0.001)
        text += _page(name, per_page, 0.6 - index * 0.05, step=0.001)
    text += _page("target", 4, 0.17)

    docs = kb._fuse(knn, text, [])

    assert "target" in _sources(docs[:TOP_K])


def test_pages_of_20_chunks_are_routed_and_21_chunks_are_found_through_the_text_leg():
    kb = _make()
    knn = _filler_vector()
    routed = _page("page20", 20, 13.5, step=0.01)
    long_page = _page("page21", 21, 0.17)

    docs = kb._fuse(list(knn), routed + long_page, ["page20"])

    assert _sources(docs[:20]) == ["page20"] * 20
    assert "page21" in _sources(docs[20 : 20 + TOP_K])


def test_routed_pages_come_first_and_are_not_displaced():
    kb = _make()
    knn = _filler_vector() + _page("routed", 3, 0.95)
    text = _page("routed", 3, 13.5) + _page("target", 5, 0.17)

    docs = kb._fuse(knn, text, ["routed"])

    assert _sources(docs)[:3] == ["routed"] * 3
    assert _sources(docs).count("routed") == 3
    assert "target" in _sources(docs[3:])


def test_empty_text_leg_falls_back_to_vector_ranking():
    docs = _make()._fuse(_filler_vector(5), [], [])

    assert _sources(docs) == ["filler"] * 5


def test_vector_list_is_not_mutated():
    kb = _make()
    knn = _filler_vector()
    snapshot = list(knn)

    kb._fuse(knn, _page("target", 5, 0.17), [])

    assert knn == snapshot
    assert len(knn) == 30


def test_only_the_confluence_class_overrides_fuse():
    assert "_fuse" in vars(SearchAndRerankConfluence)
    assert "_fuse" in vars(SearchAndRerankKB)
    assert SearchAndRerankConfluence.GUARD_PAGES == 3
    assert SearchAndRerankConfluence.PER_PAGE_CHUNKS == 2
    assert SearchAndRerankConfluence.TOP_PAGE_CHUNKS == 5


def _load_with_recording_observe(recorded):
    """Load a private copy of the confluence module whose `observe` records span names."""

    def observe(name=None):
        def decorator(fn):
            def wrapper(*args, **kwargs):
                recorded.append(name)
                return fn(*args, **kwargs)

            return wrapper

        return decorator

    spec = importlib.util.spec_from_file_location("confluence_span_probe", Path(confluence_module.__file__))
    module = importlib.util.module_from_spec(spec)
    with patch("codemie.service.search_and_rerank.kb.observe", observe):
        sys.modules["confluence_span_probe"] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop("confluence_span_probe", None)
    return module


def test_confluence_path_records_one_rrf_fusion_span():
    recorded = []
    probe = _load_with_recording_observe(recorded)
    kb = _make()
    kb.__class__ = probe.SearchAndRerankConfluence

    with patch.object(SearchAndRerankKB, "_rrf_fusion") as default_fusion:
        kb._fuse(_filler_vector(5), _page("target", 2, 0.17), [])

    assert recorded == ["rrf_fusion"]
    default_fusion.assert_not_called()


def test_default_path_calls_the_decorated_rrf_fusion_once():
    kb = _make()
    with patch.object(SearchAndRerankKB, "_rrf_fusion", return_value=["x"]) as default_fusion:
        result = SearchAndRerankKB._fuse(kb, _filler_vector(2), [], [])

    assert result == ["x"]
    default_fusion.assert_called_once()


def test_execute_reaches_the_confluence_fusion_with_separate_legs():
    kb = _make()
    knn = _filler_vector()
    text = _page("target", 30, 0.17)
    kb._knn_vector_search = MagicMock(return_value=knn)
    kb._text_search = MagicMock(return_value=text)
    kb._get_llm_sources = MagicMock(return_value=[])

    with patch.object(SearchAndRerankConfluence, "_fuse", return_value=["fused"]) as fuse:
        docs, doc_paths = kb.execute()

    assert docs == ["fused"]
    assert doc_paths == []
    fuse.assert_called_once_with(knn, text, [])


def test_execute_finds_a_text_leg_only_long_page_through_the_confluence_fusion():
    kb = _make()
    kb._knn_vector_search = MagicMock(return_value=_filler_vector())
    kb._text_search = MagicMock(return_value=_page("target", 30, 0.17))
    kb._get_llm_sources = MagicMock(return_value=[])

    docs, _ = kb.execute()

    assert "target" in _sources(docs[:TOP_K])


def test_confluence_passes_the_guard_settings_to_leg_rrf():
    kb = _make()
    with patch.object(confluence_module, "LegRRF", wraps=confluence_module.LegRRF) as leg_rrf:
        kb._fuse(_filler_vector(5), _page("target", 2, 0.17), [])

    kwargs = leg_rrf.call_args.kwargs
    assert kwargs["guard_pages"] == 3
    assert kwargs["guard_min_ratio"] == SearchAndRerankConfluence.GUARD_MIN_RATIO
    assert kwargs["per_page_chunks"] == 2
    assert kwargs["top_page_chunks"] == 5


def test_target_survives_through_the_guard_when_both_legs_agree_on_other_pages():
    """Three pages found by both legs outscore the text-only target in plain fusion; the guard lists it first."""
    kb = _make(top_k=3)
    knn = [_entry(f"both{i}", 0, 0.9 - i * 0.1) for i in range(3)]
    text = [_entry("target", 0, 0.5)] + [_entry(f"both{i}", 0, 0.4 - i * 0.1) for i in range(3)]

    docs = kb._fuse(knn, text, [])

    assert _sources(docs)[0] == "target"
    assert len(docs) == 3
