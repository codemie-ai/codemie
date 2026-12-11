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

"""The CodeMinion ``/messages`` stream's decision reader: none."""

from __future__ import annotations

import time
from datetime import datetime

from codemie.service.conversation.decisions import OpenItems, PendingDecision
from codemie.service.conversation.feed_sources import FeedConversation, FeedReader


class NoDecisions:
    """A DecisionReader with no decisions: the CodeMinion /messages stream reads only its own feed."""

    # Protocol signature
    def open_items(self, conversation: FeedConversation, reader: FeedReader) -> OpenItems:  # noqa: ARG002  # NOSONAR(S1172)
        return OpenItems([], db_now=None, read_at=time.monotonic())

    # Protocol signature
    def closed_since(
        self,
        conversation: FeedConversation,  # noqa: ARG002  # NOSONAR(S1172)
        reader: FeedReader,  # noqa: ARG002  # NOSONAR(S1172)
        seen_ids: set[str],  # noqa: ARG002  # NOSONAR(S1172)
        db_now: datetime | None = None,  # noqa: ARG002  # NOSONAR(S1172)
    ) -> list[PendingDecision]:
        return []
