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

"""Read-only check of the Confluence search clauses against a real index.

Skipped unless ES_CONFLUENCE_CHECK_URL and ES_CONFLUENCE_CHECK_INDEX are set. Only issues searches.
"""

import os
from unittest.mock import MagicMock

import pytest

from codemie.service.search_and_rerank.confluence import SearchAndRerankConfluence

ES_URL = os.environ.get("ES_CONFLUENCE_CHECK_URL")
ES_INDEX = os.environ.get("ES_CONFLUENCE_CHECK_INDEX")

pytestmark = pytest.mark.skipif(
    not (ES_URL and ES_INDEX), reason="ES_CONFLUENCE_CHECK_URL / ES_CONFLUENCE_CHECK_INDEX not set"
)


@pytest.fixture(scope="module")
def es():
    from elasticsearch import Elasticsearch

    return Elasticsearch(ES_URL)


def _clauses(query):
    kb_index = MagicMock()
    kb_index.repo_name = kb_index.project_name = kb_index.full_name = "x"
    kb_index.embeddings_model = "e"
    kb = SearchAndRerankConfluence(query=query, kb_index=kb_index, llm_model="m", top_k=10, request_id="1")
    return kb._extra_text_clauses()


def _search(es, clauses):
    return es.search(index=ES_INDEX, query={"bool": {"minimum_should_match": 1, "should": clauses}}, size=10)


def test_title_and_header_clauses_run_without_error(es):
    clauses = [c for c in _clauses("Marmot Long Reference Manual") if "metadata.tags" not in c["match"]]
    _search(es, clauses)


def test_tags_clause_does_not_raise_on_unmapped_field(es):
    tags = [c for c in _clauses("release") if "metadata.tags" in c["match"]]
    result = _search(es, tags)
    assert "hits" in result  # unmapped field: no hits expected, but no error


def test_title_query_ranks_target_page_in_top_10(es):
    result = _search(es, _clauses("Marmot Long Reference Manual"))
    titles = [h["_source"].get("metadata", {}).get("title") for h in result["hits"]["hits"]]
    assert "Marmot Long Reference Manual" in titles, f"observed order: {titles}"


def _top_titles(es, query):
    result = _search(es, _clauses(query))
    return [h["_source"].get("metadata", {}).get("title") for h in result["hits"]["hits"]]


def test_title_query_with_extra_words_finds_the_page(es):
    titles = _top_titles(es, "show me the Marmot Long Reference Manual page")
    assert "Marmot Long Reference Manual" in titles, f"observed order: {titles}"


def test_label_query_with_extra_words_finds_the_page_when_index_has_tags(es):
    mapping = es.indices.get_mapping(index=ES_INDEX)
    props = next(iter(mapping.values()))["mappings"]["properties"]["metadata"]["properties"]
    if "tags" not in props:
        pytest.skip("index has no metadata.tags yet (indexed before the label change)")
    titles = _top_titles(es, "find the page labelled qx7-vermilion")
    assert titles and titles[0] == "Platypus Architecture Overview", f"observed order: {titles}"


def test_second_heading_of_a_page_is_found_with_extra_query_words(es):
    """Needs an index reindexed with the all-headings `header`; set ES_CONFLUENCE_HEADING_QUERY to a token that
    occurs only in a later heading of a window and ES_CONFLUENCE_HEADING_PAGE to that page's title."""
    token = os.environ.get("ES_CONFLUENCE_HEADING_QUERY")
    page = os.environ.get("ES_CONFLUENCE_HEADING_PAGE")
    if not (token and page):
        pytest.skip("ES_CONFLUENCE_HEADING_QUERY / ES_CONFLUENCE_HEADING_PAGE not set")
    titles = _top_titles(es, f"find {token} quarterly plan document")
    assert page in titles, f"observed order: {titles}"
