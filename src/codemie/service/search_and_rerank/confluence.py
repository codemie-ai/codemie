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

from typing import ClassVar

from codemie.service.search_and_rerank.kb import SearchAndRerankKB


class SearchAndRerankConfluence(SearchAndRerankKB):
    """KB search that also matches Confluence page title, labels (tags) and header."""

    # Metadata fields repeat on every chunk of a page and score high in short fields, so the boosts sit below
    # the body-text clauses (implicit boost 1.0).
    TITLE_BOOST: ClassVar[float] = 0.6
    TAGS_BOOST: ClassVar[float] = 0.6
    HEADER_BOOST: ClassVar[float] = 0.3
    # The lenient clause tolerates extra query words ("find quarterly budget plan"); it weighs less than the
    # strict clause, which needs every query word in the field.
    LENIENT_FACTOR: ClassVar[float] = 0.25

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
