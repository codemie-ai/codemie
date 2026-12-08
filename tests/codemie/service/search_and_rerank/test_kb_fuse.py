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

"""Regression pins for the default (raw-score seeded) fusion path of the KB searches.

These characterization tests pass before and after the `_fuse` hook is introduced: the default path must keep
calling `kb.RRF` once with the flat list `[knn..., text...]` and the same keyword arguments.
"""

from unittest.mock import MagicMock, patch

from langchain_core.documents import Document

from codemie.core.models import CodeFields, CodeIndexType
from codemie.service.search_and_rerank import confluence, marketplace  # noqa: F401  (registers the subclasses)
from codemie.service.search_and_rerank.code import SearchAndRerankCode
from codemie.service.search_and_rerank.kb import SearchAndRerankKB
from codemie.service.search_and_rerank.marketplace import SearchAndRerankMarketplace
from codemie.service.search_and_rerank.rrf import RRF
from codemie.service.search_and_rerank.tool import SearchAndRerankTool


def _entry(source, chunk, score, doc_id, **extra):
    metadata = {"source": source, "chunk_num": chunk, **extra}
    return (Document(page_content=f"{source}-{chunk}", metadata=metadata), score, doc_id)


KNN = [_entry("a", 0, 0.9, "a0"), _entry("b", 0, 0.8, "b0"), _entry("c", 0, 0.7, "c0")]
TEXT = [_entry("c", 0, 3.0, "c0"), _entry("d", 0, 1.0, "d0"), _entry("e", 0, 0.2, "e0")]


def _kb_index():
    mock = MagicMock()
    mock.repo_name = "repo"
    mock.project_name = "proj"
    mock.full_name = "repo"
    mock.embeddings_model = "emb"
    mock.get_index_identifier.return_value = "proj-repo"
    return mock


def _make(cls, top_k=10):
    es = MagicMock()
    es.indices.exists.return_value = True
    with patch("codemie.service.search_and_rerank.base.ElasticSearchClient.get_client", return_value=es):
        return cls(query="q", kb_index=_kb_index(), llm_model="m", top_k=top_k, request_id="1")


def _stub_searches(mocker, doc_paths=("p",)):
    mocker.patch.object(SearchAndRerankKB, "_knn_vector_search", side_effect=lambda: list(KNN))
    text_search = mocker.patch.object(SearchAndRerankKB, "_text_search", return_value=list(TEXT))
    mocker.patch.object(SearchAndRerankKB, "_get_llm_sources", return_value=list(doc_paths))
    return text_search


def _expected_with_raw_rrf(top_k=10, doc_paths=("p",)):
    return RRF(
        list(KNN) + list(TEXT),
        doc_paths=list(doc_paths),
        top_k=top_k,
        exact_match_field="source",
        source_field="source",
        chunk_field="chunk_num",
    ).execute()


def test_default_execute_calls_text_search_once_and_rrf_once_with_flat_list(mocker):
    text_search = _stub_searches(mocker)
    rrf_mock = mocker.patch("codemie.service.search_and_rerank.kb.RRF")
    rrf_mock.return_value.execute.return_value = ["sentinel"]

    docs, doc_paths = _make(SearchAndRerankKB).execute()

    assert docs == ["sentinel"]
    assert doc_paths == ["p"]
    text_search.assert_called_once_with(["p"])
    rrf_mock.assert_called_once_with(
        list(KNN) + list(TEXT),
        doc_paths=["p"],
        top_k=10,
        exact_match_field="source",
        source_field="source",
        chunk_field="chunk_num",
    )


def test_base_kb_results_equal_raw_score_rrf(mocker):
    _stub_searches(mocker)

    docs, _ = _make(SearchAndRerankKB).execute()

    assert docs == _expected_with_raw_rrf()
    assert [d.metadata["source"] for d in docs] == ["c", "d", "a", "b", "e"]


def test_marketplace_results_equal_raw_score_rrf_with_popularity_order(mocker):
    _stub_searches(mocker)
    expected = _expected_with_raw_rrf(top_k=30)

    docs = _make(SearchAndRerankMarketplace).execute()

    # No popularity metadata: every score is 0.0, the stable sort keeps the raw-score RRF order.
    assert docs == expected


def test_code_search_still_calls_its_own_rrf():
    with (
        patch("codemie.service.search_and_rerank.code.RRF") as rrf_mock,
        patch.object(SearchAndRerankCode, "_get_index_name", return_value="idx"),
    ):
        rrf_mock.return_value.execute.return_value = ["code"]
        instance = SearchAndRerankCode(
            query="q",
            keywords_list=[],
            file_path=["/p"],
            code_fields=CodeFields(app_name="a", repo_name="r", index_type=CodeIndexType.CODE),
            top_k=3,
        )
        assert instance._rrf_fusion(list(KNN)) == ["code"]

    rrf_mock.assert_called_once()
    assert rrf_mock.call_args.args[0] == list(KNN)


def test_tool_search_still_calls_its_own_rrf():
    with patch("codemie.service.search_and_rerank.tool.RRF") as rrf_mock:
        rrf_mock.return_value.execute.return_value = ["tool"]
        instance = SearchAndRerankTool(query="q", top_k=3, index_name="tools")
        assert instance._rrf_fusion(list(KNN)) == ["tool"]

    rrf_mock.assert_called_once()
    assert rrf_mock.call_args.kwargs["search_results"] == list(KNN)


def test_no_kb_subclass_but_confluence_defines_fuse():
    overriding = {cls.__name__ for cls in SearchAndRerankKB.__subclasses__() if "_fuse" in vars(cls)}

    assert overriding <= {"SearchAndRerankConfluence"}
    assert SearchAndRerankMarketplace.__name__ not in overriding
