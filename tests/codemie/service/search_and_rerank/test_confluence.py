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

from unittest.mock import MagicMock

import pytest

from codemie.service.search_and_rerank.confluence import SearchAndRerankConfluence


@pytest.fixture
def kb_index_mock():
    mock = MagicMock()
    mock.repo_name = 'r'
    mock.project_name = 'p'
    mock.full_name = 'r'
    mock.embeddings_model = 'e'
    return mock


def _make(kb_index_mock, query):
    return SearchAndRerankConfluence(query=query, kb_index=kb_index_mock, llm_model="m", top_k=10, request_id="1")


def _should(mocker, instance):
    es_mock = mocker.patch('codemie.service.search_and_rerank.SearchAndRerankBase.es', new_callable=mocker.PropertyMock)
    es_mock.return_value.search.return_value = {"hits": {"hits": []}}
    instance._text_search()
    return es_mock.return_value.search.call_args[1]["query"]["bool"]["should"]


def _match(should, field, operator):
    found = [
        c["match"][field]
        for c in should
        if "match" in c and field in c["match"] and c["match"][field]["operator"] == operator
    ]
    assert len(found) == 1
    return found[0]


def test_confluence_query_has_metadata_clauses_and_keeps_body_phrase(mocker, kb_index_mock):
    kb = _make(kb_index_mock, "quarterly budget plan")
    should = _should(mocker, kb)
    assert {"match_phrase": {"text": "quarterly budget plan"}} in should
    for field, boost in (("title", 0.6), ("tags", 0.6), ("header", 0.15)):
        strict = _match(should, f"metadata.{field}", "and")
        lenient = _match(should, f"metadata.{field}", "or")
        assert strict == {"query": "quarterly budget plan", "operator": "and", "boost": boost}
        assert lenient["query"] == "quarterly budget plan"
        assert lenient["boost"] == pytest.approx(boost * 0.25)


def test_metadata_boosts_stay_below_body_text_boost(mocker, kb_index_mock):
    should = _should(mocker, _make(kb_index_mock, "release"))
    boosts = [c["match"][f]["boost"] for c in should if "match" in c for f in c["match"]]
    assert boosts and all(boost < 1.0 for boost in boosts)


def test_query_with_extra_words_is_matched_by_lenient_clause(mocker, kb_index_mock):
    should = _should(mocker, _make(kb_index_mock, "find quarterly budget plan"))
    lenient = _match(should, "metadata.title", "or")
    # "or" lets "Quarterly Budget Plan" match although "find" is not in the title.
    assert lenient["query"] == "find quarterly budget plan"
    assert "minimum_should_match" not in lenient


def test_summary_rendered_for_small_confluence_source_and_large_excluded(mocker, kb_index_mock):
    kb = _make(kb_index_mock, "q")
    es_mock = mocker.patch('codemie.service.search_and_rerank.SearchAndRerankBase.es', new_callable=mocker.PropertyMock)

    def bucket(key, count):
        return {
            "key": key,
            "doc_count": count,
            "source_metadata": {
                "hits": {"hits": [{"_source": {"metadata": {"source": key, "summary": f"Sum of {key}. Tags: a"}}}]}
            },
        }

    es_mock.return_value.search.return_value = {
        "aggregations": {"unique_sources": {"buckets": [bucket("small", 5), bucket("big", 21)]}}
    }
    sources = kb._fetch_unique_sources("summary")
    assert sources == ["<source>small</source><summary>Sum of small. Tags: a</summary>"]
