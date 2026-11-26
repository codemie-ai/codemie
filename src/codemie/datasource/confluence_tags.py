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


"""Page-level tags and summary derived from Confluence metadata."""

import re

from langchain_core.documents import Document

MAX_TITLE_LENGTH = 200
# Summary projection (routing prompt) bounds.
MAX_TAGS = 20
MAX_TAG_LENGTH = 50
# Safety bounds for the stored, searchable tags: far above any real label set, so no label is lost to search.
MAX_STORED_TAGS = 200
MAX_STORED_TAG_LENGTH = 255
MAX_SUMMARY_LENGTH = 500


def clean_text(value: object) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]", " ", str(value))
    return text.replace("<", "").replace(">", "").strip()


def build_tags_and_summary(source_doc: Document) -> tuple[list[str], str]:
    """Build page-level tags (from Confluence labels) and a one-line summary."""
    raw_labels = source_doc.metadata.get("labels") or []
    tags = [cleaned[:MAX_STORED_TAG_LENGTH] for label in raw_labels if (cleaned := clean_text(label))]
    tags = tags[:MAX_STORED_TAGS]
    title = clean_text(source_doc.metadata.get("title") or "")[:MAX_TITLE_LENGTH]
    summary = f"{title}." if title else ""
    summary_tags = [tag[:MAX_TAG_LENGTH] for tag in tags[:MAX_TAGS]]
    if summary_tags:
        summary = f"{summary} Tags: {', '.join(summary_tags)}".strip()
    return tags, summary[:MAX_SUMMARY_LENGTH]
