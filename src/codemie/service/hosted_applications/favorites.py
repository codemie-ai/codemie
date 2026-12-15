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

"""Normalising a user's stored hosted-application favorite ids."""

from __future__ import annotations

from collections.abc import Iterable
from itertools import islice
from uuid import UUID

# The ids go into one IN clause on the small hosted pool, so only the first ones stored are read.
MAX_FAVORITE_IDS = 500


def favorite_uuids(raw_ids: Iterable[object]) -> list[UUID]:
    """The first ``MAX_FAVORITE_IDS`` stored favorite ids that are UUIDs, in stored order and without repeats."""
    seen: dict[UUID, None] = {}
    for raw in islice(raw_ids, MAX_FAVORITE_IDS):
        try:
            seen[UUID(str(raw))] = None
        except ValueError:
            continue
    return list(seen)
