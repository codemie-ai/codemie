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

from langchain_core.documents import Document

from codemie.service.search_and_rerank.rrf import filter_duplicates, sort_routed_docs


def _doc(source, chunk=None, page=None):
    metadata = {"source": source}
    if chunk is not None:
        metadata["chunk_num"] = chunk
    if page is not None:
        metadata["page"] = page
    return Document(page_content=f"{source}-{chunk}", metadata=metadata)


def test_filter_duplicates_dedups_by_source_and_chunk_across_ids():
    first, repeat = _doc("a", 1), _doc("a", 1)
    results = {"id1": [0.5, first], "id2": [0.4, repeat], "id3": [0.3, _doc("a", 2)]}

    filtered = filter_duplicates(results, "source", "chunk_num")

    assert filtered == [first, results["id3"][1]]


def test_filter_duplicates_falls_back_to_id_when_chunk_is_none():
    results = {"id1": [0.5, _doc("a")], "id2": [0.4, _doc("a")]}

    assert len(filter_duplicates(results, "source", "chunk_num")) == 2


def test_filter_duplicates_accepts_bare_documents_as_values():
    doc = _doc("a", 1)

    assert filter_duplicates({"id1": doc}, "source", "chunk_num") == [doc]


def test_sort_routed_docs_orders_by_source_page_chunk():
    docs = [_doc("b", 1, 0), _doc("a", 2, 1), _doc("a", 1, 1), _doc("a", 5, 0)]

    ordered = sort_routed_docs(docs, "source", "chunk_num")

    assert [(d.metadata["source"], d.metadata.get("page", 0), d.metadata["chunk_num"]) for d in ordered] == [
        ("a", 0, 5),
        ("a", 1, 1),
        ("a", 1, 2),
        ("b", 0, 1),
    ]
